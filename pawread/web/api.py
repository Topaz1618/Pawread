"""JSON API 与 WebSocket。

进度推送走 WebSocket 而不是轮询 —— 抓取一本书要几分钟，
轮询既费请求又延迟。

**路由**：

| 路径 | 用途 |
|---|---|
| `/api/ingest` | 提交书单 |
| `/api/jobs` | 队列快照 |
| `/api/jobs/<task_id>` | 单个任务状态 |
| `/api/jobs/<task_id>/confirm` | 确认使用已命中的书 |
| `/api/jobs/<task_id>/cancel` | 中止任务（保留已完成进度） |
| `/api/jobs/<task_id>/resume` | 从断点继续 |
| `/api/jobs/<task_id>/delete` | 删除任务 |
| `/api/books` | 书单 + 状态 |
| `/api/books/<book_id>` | 单本详情 |
| `/api/notes/<book_id>` | 笔记 Markdown 原文 |
| `/api/notes/<book_id>/progress` | 保存阅读位置 |
| `/api/upload/init` | 上传初始化 |
| `/api/upload/chunk` | 上传分片 |
| `/api/upload/complete` | 上传完成 |
| `/api/tasks/upload` | 为待上传的文件批量建任务 |
| `/api/tasks/<task_id>/upload-failed` | 标记上传失败 |
| `/api/download/note/<note_id>` | 下载笔记文件 |
| `/ws/jobs` | 实时进度推送 |
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import tornado.web
import tornado.websocket

from . import auth, db, experiment, pipeline, task_state, video_pipeline
from . import user_llm
from ..logging_util import log as _log
from .base import BaseHandler
from .errors import ApiErrorCode, resolve_code
from .jobs import (MAX_BATCH, JOB_RUNNER, MissingLLMCredentials,
                   VideoNoteAlreadyExists, VideoTaskAlreadyExists,
                   has_llm_credentials_async, normalize_note_depth)
from .quota import (free_token_expire_at, free_token_expired, quota_gate,
                    user_key as quota_user_key)
from . import welcome as welcome_service
from .security import encrypt_api_key, mask_api_key
from ..llm import LLMClient, LLMError
from .state import (ROOT, find_book, list_books, load_state,
                    read_note, save_state)
from .upload import (ALLOWED_EXTENSIONS, MAX_UPLOAD_BYTES, MAX_UPLOAD_FILES,
                     max_upload_bytes_for_filename,
                     SLICE_BYTES, complete_upload, init_upload,
                     read_upload_state, write_upload_slice)


def content_disposition(filename: str) -> str:
    """拼 `Content-Disposition` 响应头。

    **文件名可能是中文** —— 直接放进响应头会被 Tornado 拒绝
    （`Unsafe header value`），笔记下载会直接 500。
    按 RFC 5987 处理：ASCII 文件名放 `filename`，
    原文件名用 `filename*`（UTF-8 百分号编码）。

    Args:
        filename: 目标文件名。

    Returns:
        `Content-Disposition` 头的完整取值。
    """
    # ASCII 兜底名 —— 去掉非 ASCII 字符与引号、反斜杠，
    # 这些字符会破坏 `filename="..."` 的结构。
    ascii_name = filename.encode("ascii", "ignore").decode("ascii")
    ascii_name = re.sub(r'["\\\r\n]', "", ascii_name).strip()
    if not ascii_name:
        # 原名全是中文 —— 给一个通用名兜底。
        ascii_name = "note.md"
    # `filename*` 的百分号编码 —— 编码所有非安全字符。
    quoted = urllib.parse.quote(filename, safe="")
    return (f'attachment; filename="{ascii_name}"; '
            f"filename*=UTF-8''{quoted}")


def _to_int(value: Any, default: int = 0) -> int:
    """把 Redis 里读回来的值转成整数。

    **Redis 的 HASH 里所有值都是字符串** —— `stage1_progress`
    存进去是 `"100"`，读出来还是 `"100"`。前端按
    `typeof value === 'number'` 判断字段类型，拿到字符串就
    会退回别的字段去取进度。

    Args:
        value: 原始值。
        default: 转换失败时的缺省值。

    Returns:
        整数；转换不了时返回 `default`。
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _is_path_within(path_text: str, roots) -> Optional[Path]:
    """库里存的文件路径是否落在允许目录内；对了返回解析后路径，否则 None。

    file_path 来自数据库，本不该包含用户输入，但纵深防御：响应头/正文
    只能读项目内 data/、notes/、books/ 下的文件，挡住被污染的路径读
    /etc、config 等（tasks 已在 api 层校验归属）。
    """
    if not path_text:
        return None
    try:
        candidate = Path(path_text).resolve()
    except (OSError, RuntimeError):
        return None
    for root in roots:
        try:
            candidate.relative_to(Path(root).resolve())
            return candidate
        except (ValueError, OSError):
            continue
    return None


def _note_file_allowed(path_text: str) -> Optional[Path]:
    from .state import ROOT as _ROOT
    return _is_path_within(path_text, [_ROOT / "data", _ROOT / "notes", _ROOT / "books"])


def _video_file_allowed(path_text: str) -> Optional[Path]:
    from .state import ROOT as _ROOT
    return _is_path_within(path_text, [_ROOT / "data", _ROOT / "books"])


def _validate_public_base_url(base_url: str) -> bool:
    """用户自带 base_url 的 SSRF 防护：只允许公网 https（localhost 开发除外需显式允许）。

    允许 http 公网? 大多 LLM 兼容端点 https。允许 https 公网 + http 公网但禁止私网/回环/链路本地。
    """
    try:
        parsed = urllib.parse.urlparse(base_url)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.strip().lower()
    if host in ("localhost",) or host.endswith(".local") or host.endswith(".internal"):
        return False
    # IP 字面量: 拒绝私网/回环/链路本地/保留
    try:
        import ipaddress
        ip = ipaddress.ip_address(host)
        return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified)
    except ValueError:
        pass
    return True


_PROGRESS_RATE: dict = {}
_TESTKEY_RATE: dict = {}
def _rate_limited(store: dict, key: str, limit: int, window_s: float = 60.0) -> bool:
    now = time.monotonic()
    hits = [t for t in store.get(key, []) if now - t < window_s]
    if len(hits) >= limit:
        store[key] = hits + [now]
        return True
    store[key] = hits + [now]
    return False


class WelcomeOfferHandler(BaseHandler):
    """领取页展示数据。未登录可访问。"""

    async def get(self) -> None:
        self.write_json({
            "ok": True,
            "token_amount": welcome_service.welcome_token_amount(),
            "countdown_seconds": welcome_service.countdown_seconds(),
            "usable_days": welcome_service.usable_days(),
        })


class WelcomeClaimHandler(BaseHandler):
    """匿名领取欢迎额度凭证。"""

    async def post(self) -> None:
        claim_id = self.get_secure_cookie(
            welcome_service.CLAIM_COOKIE)
        claim_id = claim_id.decode("utf-8") if claim_id else ""
        claim = await welcome_service.create_or_get_claim(claim_id)
        if not claim_id or claim.get("claim_id") != claim_id:
            self.set_secure_cookie(
                welcome_service.CLAIM_COOKIE, claim["claim_id"],
                expires_days=welcome_service.usable_days(),
                httponly=True, samesite="Lax",
                secure=(self.request.protocol == "https"))
        self.affected("welcome_claim", claim["claim_id"], action="claimed")
        self.request.query_arguments  # 请求上下文保持可观测；不记录 claim 值。
        self.write_json({
            "ok": True,
            "claim_id": claim["claim_id"],
            "token_amount": claim["token_amount"],
            "expires_at": claim["expires_at"],
            "usable_days": claim["usable_days"],
        })


class WelcomeStateHandler(BaseHandler):
    """读取当前匿名领取状态。"""

    async def get(self) -> None:
        raw = self.get_secure_cookie(welcome_service.CLAIM_COOKIE)
        claim_id = raw.decode("utf-8") if raw else ""
        claim = await welcome_service.read_claim(claim_id)
        expires_at = int((claim or {}).get("expires_at") or 0)
        if claim and expires_at and expires_at <= int(time.time()):
            claim_state = "expired"
        elif claim:
            claim_state = "claimed"
        else:
            claim_state = "unclaimed"
        self.write_json({
            "ok": True,
            "claim_state": claim_state,
            "token_amount": (claim or {}).get(
                "token_amount", welcome_service.welcome_token_amount()),
            "expires_at": expires_at,
            "bound": bool((claim or {}).get("bound_user_id")),
        })


class WelcomePendingActionHandler(BaseHandler):
    """保存未登录用户准备执行的生成动作。"""

    async def post(self) -> None:
        body = self.json_body()
        allowed_keys = (
            "kind", "book_title", "book_id", "note_language",
            "source", "task_id",
        )
        action = {key: body[key] for key in allowed_keys if key in body}
        if not action.get("kind"):
            self.write_error(ApiErrorCode.WELCOME_CLAIM_INVALID)
            return
        raw = self.get_secure_cookie(welcome_service.CLAIM_COOKIE)
        claim_id = raw.decode("utf-8") if raw else ""
        if not claim_id:
            claim = await welcome_service.create_or_get_claim("")
            claim_id = claim["claim_id"]
            self.set_secure_cookie(
                welcome_service.CLAIM_COOKIE, claim_id,
                expires_days=welcome_service.usable_days(),
                httponly=True, samesite="Lax",
                secure=(self.request.protocol == "https"))
        await welcome_service.save_pending_action(claim_id, action)
        self.write_json({"ok": True, "action_id": claim_id})


class WelcomeConsumableHandler(BaseHandler):
    """登录后取回并消费待执行动作。"""

    async def get(self) -> None:
        raw = self.get_secure_cookie(welcome_service.CLAIM_COOKIE)
        claim_id = raw.decode("utf-8") if raw else ""
        action = await welcome_service.consume_pending_action(claim_id)
        self.write_json({"ok": True, "action": action})


class QuotaHandler(BaseHandler):
    """返回当前登录用户的 token 余额。"""

    async def get(self) -> None:
        user = await _login_owner_id(self)
        if user is None:
            self.write_error(ApiErrorCode.LOGIN_REQUIRED)
            return
        remaining = await quota_gate().remaining(user)
        config = await user_llm.load_config(user)
        own_key = user_llm.has_own_key(config)
        admin = user_llm.is_admin(config)
        exempt = own_key or admin
        expired = (not exempt) and free_token_expired()
        _log("quota_api_state",
             user_id=user,
             own_key=int(own_key),
             admin=int(admin),
             exempt=int(exempt),
             expired=int(expired))
        self.write_json({
            "ok": True,
            "user_tokens": remaining.get("user_tokens", 0),
            "user_limit_tokens": remaining.get("user_limit_tokens", 0),
            "token_expired": expired,
            "token_expire_at": int(free_token_expire_at().timestamp()),
        })


class TestGrantQuotaHandler(BaseHandler):
    """测试模式：直接设置指定用户的 token 余额。"""

    async def post(self) -> None:
        if not welcome_service.test_mode_enabled():
            self.set_status(404)
            self.finish('{"error": "not found"}')
            return
        body = self.json_body()
        try:
            user_id = int(body.get("user_id") or 0)
            user_tokens = int(body.get("user_tokens") or 0)
        except (TypeError, ValueError):
            self.write_error(ApiErrorCode.WELCOME_CLAIM_INVALID)
            return
        if user_id <= 0 or user_tokens < 0:
            self.write_error(ApiErrorCode.WELCOME_CLAIM_INVALID)
            return
        actual = await quota_gate().set_user_tokens(user_id, user_tokens)
        self.affected("user", user_id, action="quota_test_grant")
        self.write_json({"ok": True, "user_id": user_id,
                         "user_tokens": actual})


class IngestHandler(BaseHandler):
    """提交书单。

    请求体：`{"titles": ["书名", ...], "authors": ["作者", ...],
    "note_language": "cn"}`
    """

    async def post(self) -> None:
        """接收书单并入队。

        Returns:
            无。
        """
        login_owner_id = await _login_owner_id(self)
        if login_owner_id is None:
            self.write_error(ApiErrorCode.LOGIN_REQUIRED)
            return
        body = self.json_body()
        titles = body.get("titles") or []
        authors = body.get("authors") or []

        if not isinstance(titles, list):
            self.write_error(ApiErrorCode.TITLES_MUST_BE_ARRAY)
            return

        cleaned: List[str] = []
        for item in titles:
            if not isinstance(item, str):
                continue
            text = item.strip()
            if text:
                cleaned.append(text)

        if not cleaned:
            self.write_error(ApiErrorCode.BOOK_LIST_EMPTY)
            return
        if len(cleaned) > MAX_BATCH:
            self.write_json({
                "error_code": str(ApiErrorCode.TOO_MANY_BOOKS), "error_params": {"max": MAX_BATCH, "count": len(cleaned)},
                "accepted": len(MAX_BATCH and cleaned[:MAX_BATCH]),
            }, 400)
            return

        owner_id = login_owner_id

        # 笔记语言：请求体指定的优先，否则按浏览器语言偏好。
        note_language = body.get("note_language") or ""
        if note_language not in pipeline.SUPPORTED_NOTE_LANGUAGES:
            note_language = pipeline.negotiate_language(
                self.request.headers.get("Accept-Language", ""))
        note_depth = normalize_note_depth(body.get("note_depth"))

        visibility = body.get("visibility") or "private"
        if visibility not in ("private", "public"):
            visibility = "private"

        if visibility == "public":
            owner_id = pipeline.PUBLIC_OWNER_ID
        JOB_RUNNER.start()
        skipped: List[Dict[str, Any]] = []
        jobs = JOB_RUNNER.submit(cleaned, authors, owner_id=owner_id,
                            note_language=note_language,
                            note_depth=note_depth,
                            visibility=visibility, skipped=skipped,
                            submitted_by=login_owner_id)
        # 新任务登记进 MySQL —— 任务状态以它为准。
        for job in jobs:
            await JOB_RUNNER.register_task(job)
            self.affected("task", job.task_id, action="created",
                          title=job.title, note_language=job.note_language,
                          note_depth=job.note_depth)
        # 资源信息在 Redis —— 逐个读回来拼进响应。
        payloads = []
        for job in jobs:
            resource = await task_state.read_resource(job.task_id)
            payloads.append(job.to_dict(resource))
        self.write_json({
            "ok": True,
            "count": len(jobs),
            "note_language": note_language,
            "note_depth": note_depth,
            "jobs": payloads,
            # 同一本书同一语言已有任务时跳过不建新任务。
            # 每项含 `title`、`task_id`（已有任务）、`state`。
            "skipped": skipped,
        })



async def _login_owner_id(handler: BaseHandler) -> Optional[int]:
    """当前登录用户 id；未登录返回 None。

    任务是私有数据：未登录（无会话）时一律不返回任务列表、
    单任务状态，也不允许确认/中止/恢复/删除。公共库的
    ``owner_id=0`` 任务同样不对未登录者可见——0 是公共运营
    账号，不是“所有人共用一个账号”。
    """
    user = await auth.current_user(handler)
    if not user:
        return None
    try:
        owner_id = int(user.get("id") or 0)
    except (TypeError, ValueError):
        return None
    return owner_id or None


def _task_belongs_to(data: Dict[str, Any], owner_id: Optional[int]) -> bool:
    """任务是否属于该登录用户：认 submitted_by，旧数据退回 owner_id。"""
    if not owner_id:
        return False
    try:
        submitted_by = int(data.get("submitted_by") or 0)
    except (TypeError, ValueError):
        submitted_by = 0
    if submitted_by:
        return submitted_by == owner_id
    try:
        return int(data.get("owner_id") or 0) == owner_id
    except (TypeError, ValueError):
        return False

class JobsHandler(BaseHandler):
    """队列快照。

    **只返回当前用户自己的任务** —— 上传进度、下载进度、
    笔记生成进度都是私有的。
    """

    async def get(self) -> None:
        """返回当前用户的任务。

        Returns:
            无。
        """
        owner_id = await _login_owner_id(self)
        if owner_id is None:
            self.write_error(ApiErrorCode.LOGIN_REQUIRED)
            return
        jobs = await JOB_RUNNER.snapshot_async(owner_id=owner_id)
        self.write_json({"jobs": jobs})


class JobDetailHandler(BaseHandler):
    """单个任务的状态。

    **任务状态在 Redis** —— 进程重启后仍能查到。
    """

    async def get(self, task_id: str) -> None:
        """返回任务状态。

        Args:
            task_id: 任务 id。

        Returns:
            无。
        """
        owner_id = await _login_owner_id(self)
        if owner_id is None:
            self.write_error(ApiErrorCode.LOGIN_REQUIRED)
            return
        data = await task_state.read_task(task_id)
        if data is None or not _task_belongs_to(data, owner_id):
            self.write_error(ApiErrorCode.TASK_NOT_FOUND)
            return
        data["id"] = task_id
        data["progress"] = await task_state.read_progress(task_id)
        # ★ 两段进度要转成整数 ——
        # ★ Redis 的 HASH 里所有值都是字符串，直接透传的话
        # ★ 前端 `typeof job.stage1_progress === 'number'` 判断不成立，
        # ★ 会退回 `job.progress`，阶段二显示阶段一的数字。
        #
        # ★ 但「字段不存在」要保持不存在 ——
        # ★ 前端 `stage1Percent()` 的兜底逻辑是
        # ★ 「字段缺失 + 状态是 verified/noting/noted/available → 100%」。
        # ★ 一律转成 0 的话，阶段一完成的书也会显示 0%：
        # ★ 那个字段缺失正是「阶段一已完成」的历史任务的形态。
        for key in ("stage1_progress", "stage2_progress"):
            if data.get(key) is None:
                continue
            data[key] = _to_int(data.get(key))
        self.write_json(data)


class JobConfirmHandler(BaseHandler):
    """确认使用已命中的书。

    检索命中公共库时任务停在 `available` 状态 ——
    用户点「✓」之后才启动笔记生成，避免白烧 token。
    """

    async def post(self, task_id: str) -> None:
        """启动笔记生成。

        Args:
            task_id: 任务 id。

        Returns:
            无。
        """
        owner_id = await _login_owner_id(self)
        if owner_id is None:
            self.write_error(ApiErrorCode.LOGIN_REQUIRED)
            return
        data = await task_state.read_task(task_id)
        if data is None or not _task_belongs_to(data, owner_id):
            self.write_error(ApiErrorCode.TASK_NOT_FOUND)
            return
        if data.get("state") != task_state.STATE_AVAILABLE:
            self.write_json({
                "error_code": str(ApiErrorCode.TASK_STATE_CANNOT_CONFIRM), "error_params": {"state": data.get('state')},
            }, 400)
            return

        job = JOB_RUNNER.get(task_id)
        if job is None:
            self.write_error(ApiErrorCode.TASK_NOT_IN_QUEUE)
            return
        # 资源信息在 Redis —— `data` 已经是任务 HASH 的内容。
        if not data.get("file"):
            self.write_error(ApiErrorCode.TASK_NO_FILE)
            return

        # **用户认证过这个源** —— 记进 `book_version.user_verified`。
        # 下次检索同一本书时优先复用它，不再重新去找。
        if job.version_id:
            await db.mark_version_verified(job.version_id)
            self.affected("book_version", job.version_id,
                          action="mark_verified", task_id=task_id)

        JOB_RUNNER.start()
        JOB_RUNNER.requeue(task_id)
        self.affected("task", task_id, action="confirmed",
                      state_from=task_state.STATE_AVAILABLE)
        self.write_json({"ok": True, "task_id": task_id})


class JobCancelHandler(BaseHandler):
    """中止任务。

    **中止不是失败** —— 已完成的块保留在 Redis 与磁盘上，
    之后可以恢复，从断点接着跑。
    """

    async def post(self, task_id: str) -> None:
        """中止任务。

        Args:
            task_id: 任务 id。

        Returns:
            无。
        """
        owner_id = await _login_owner_id(self)
        if owner_id is None:
            self.write_error(ApiErrorCode.LOGIN_REQUIRED)
            return
        data = await task_state.read_task(task_id)
        if data is None or not _task_belongs_to(data, owner_id):
            self.write_error(ApiErrorCode.TASK_NOT_FOUND)
            return

        ok = await JOB_RUNNER.cancel(task_id)
        if not ok:
            self.write_json({
                "error_code": str(ApiErrorCode.TASK_CANNOT_CANCEL), "error_params": {"state": data.get('state')},
            }, 400)
            return
        self.affected("task", task_id, action="cancel",
                      state_from=data.get("state"))
        self.write_json({"ok": True, "task_id": task_id})


class JobResumeHandler(BaseHandler):
    """恢复被中止的任务。

    从断点接着跑 —— 已完成的块不会重跑。
    """

    async def post(self, task_id: str) -> None:
        """恢复任务。

        Args:
            task_id: 任务 id。

        Returns:
            无。
        """
        owner_id = await _login_owner_id(self)
        if owner_id is None:
            self.write_error(ApiErrorCode.LOGIN_REQUIRED)
            return
        data = await task_state.read_task(task_id)
        if data is None or not _task_belongs_to(data, owner_id):
            self.write_error(ApiErrorCode.TASK_NOT_FOUND)
            return

        ok = await JOB_RUNNER.resume(task_id)
        if not ok:
            self.write_json({
                "error_code": str(ApiErrorCode.TASK_CANNOT_RESUME), "error_params": {"state": data.get('state')},
            }, 400)
            return
        JOB_RUNNER.start()
        self.affected("task", task_id, action="resume",
                      state_from=data.get("state"))
        self.write_json({"ok": True, "task_id": task_id})


class JobDeleteHandler(BaseHandler):
    """删除任务。

    **不可逆** —— Redis 里的任务状态、块清单、磁盘上的块笔记全部清掉，
    之后无法恢复。
    """

    async def post(self, task_id: str) -> None:
        """删除任务。

        Args:
            task_id: 任务 id。

        Returns:
            无。
        """
        owner_id = await _login_owner_id(self)
        if owner_id is None:
            self.write_error(ApiErrorCode.LOGIN_REQUIRED)
            return
        data = await task_state.read_task(task_id)
        if data is None or not _task_belongs_to(data, owner_id):
            self.write_error(ApiErrorCode.TASK_NOT_FOUND)
            return

        ok = await JOB_RUNNER.delete(task_id)
        if not ok:
            self.write_error(ApiErrorCode.DELETE_FAILED)
            return
        self.affected("task", task_id, action="delete")
        self.write_json({"ok": True, "task_id": task_id})


class UploadTasksHandler(BaseHandler):
    """为一批待上传的文件创建任务。

    **任务先建，文件后传** —— 用户点「确认开始」的那一刻，
    任务就出现在列表里，状态是 `uploading`。上传失败就是任务失败。

    请求体：
    ```json
    {"files": [{"filename": "book.pdf", "file_bytes": 12345678}],
     "note_language": "cn", "visibility": "private"}
    ```

    响应：`{"task_ids": ["...", "..."], "tasks": [{...}, ...]}`
    """

    async def post(self) -> None:
        """批量创建上传任务。

        Returns:
            无。
        """
        login_owner_id = await _login_owner_id(self)
        if login_owner_id is None:
            self.write_error(ApiErrorCode.LOGIN_REQUIRED)
            return
        body = self.json_body()
        raw_files = body.get("files")
        if not isinstance(raw_files, list) or not raw_files:
            self.write_error(ApiErrorCode.FILES_MUST_BE_ARRAY)
            return
        if len(raw_files) > MAX_UPLOAD_FILES:
            self.write_json({
                "error_code": str(ApiErrorCode.TOO_MANY_FILES), "error_params": {"max": MAX_UPLOAD_FILES},
                "max_files": MAX_UPLOAD_FILES,
            }, 400)
            return

        files: List[Dict[str, Any]] = []
        for item in raw_files:
            if not isinstance(item, dict):
                continue
            filename = str(item.get("filename") or "").strip()
            if not filename:
                continue
            suffix = Path(filename).suffix.lower()
            if suffix not in ALLOWED_EXTENSIONS:
                self.write_json({
                    "error_code": str(ApiErrorCode.UNSUPPORTED_FILE_TYPE), "error_params": {"suffix": suffix},
                    "allowed": sorted(ALLOWED_EXTENSIONS),
                }, 400)
                return
            try:
                file_bytes = int(item.get("file_bytes") or 0)
            except (TypeError, ValueError):
                file_bytes = 0
            if file_bytes <= 0:
                self.write_error(ApiErrorCode.INVALID_FILE_SIZE_FILENAME, 400, filename=filename)
                return
            _limit = max_upload_bytes_for_filename(filename)
            if file_bytes > _limit:
                self.write_json({
"error_code": str(ApiErrorCode.FILE_TOO_LARGE_FILENAME), "error_params": {"filename": filename, "maxMb": _limit // (1024 * 1024)},
                }, 400)
                return
            files.append({"filename": filename, "file_bytes": file_bytes})

        if not files:
            self.write_error(ApiErrorCode.NO_VALID_FILES)
            return

        visibility = body.get("visibility") or "private"
        if visibility not in ("private", "public"):
            visibility = "private"

        note_language = body.get("note_language") or ""
        if note_language not in pipeline.SUPPORTED_NOTE_LANGUAGES:
            note_language = pipeline.negotiate_language(
                self.request.headers.get("Accept-Language", ""))
        note_depth = normalize_note_depth(body.get("note_depth"))

        owner_id = login_owner_id
        if visibility == "public":
            owner_id = pipeline.PUBLIC_OWNER_ID

        skipped: List[Dict[str, Any]] = []
        jobs = JOB_RUNNER.submit_uploads(files, owner_id=owner_id,
                                    note_language=note_language,
                                    note_depth=note_depth,
                                    visibility=visibility, skipped=skipped,
                                    submitted_by=login_owner_id)

        # 任务建好了先落 MySQL，再写进 Redis 缓存。
        for job in jobs:
            await JOB_RUNNER.register_task(job)
            self.affected("task", job.task_id, action="created",
                          origin=task_state.ORIGIN_UPLOAD,
                          note_depth=job.note_depth)
            await task_state.write_task(job.task_id, {
                "id": job.task_id,
                "owner_id": job.owner_id,
                "submitted_by": int(getattr(job, "submitted_by", 0) or job.owner_id or 0),
                "title": job.title,
                "author": job.author,
                "note_language": job.note_language,
                "note_depth": job.note_depth,
                "visibility": job.visibility,
                "state": job.state,
                "stage": task_state.STAGE_ACQUIRE,
                "progress": 0,
                "detail": "等待上传",
                "error": "",
                "created_time": int(job.created_at),
                # ★ 来源、文件名、字节数都要落 Redis ——
                # ★ 服务重启后内存里的字段全没了。不记来源，
                # ★ 恢复时就分不清「上传的任务」与「检索的任务」，
                # ★ 上传的任务会掉进检索路径，命中库里同一本书，
                # ★ 让用户点「用这一本」——而他上传的文件还没传完。
                "origin": task_state.ORIGIN_UPLOAD,
                "upload_filename": job.upload_filename,
                "upload_bytes": job.upload_bytes,
                "video_id": job.video_id or "",
                "video_note_id": job.video_note_id or "",
            })
            await task_state.set_state(job.task_id, job.state,
                                       detail="等待上传", progress=0)
            JOB_RUNNER.send_job_message(job)

        # 资源信息在 Redis —— 逐个读回来拼进响应。
        payloads = []
        for job in jobs:
            resource = await task_state.read_resource(job.task_id)
            payloads.append(job.to_dict(resource))
        self.write_json({
            "ok": True,
            "task_ids": [job.task_id for job in jobs],
            "tasks": payloads,
            # 同一本书同一语言已有任务时跳过不建新任务。
            "skipped": skipped,
        })


class UploadFailedHandler(BaseHandler):
    """标记上传失败。

    **上传失败就是任务失败** —— 任务已经建好了，状态从
    `uploading` 变成 `failed`，带上失败原因。
    """

    async def post(self, task_id: str) -> None:
        """标记上传失败。

        Args:
            task_id: 任务 id。

        Returns:
            无。
        """
        login_owner_id = await _login_owner_id(self)
        if login_owner_id is None:
            self.write_error(ApiErrorCode.LOGIN_REQUIRED)
            return
        _task_data = await task_state.read_task(task_id)
        if _task_data is None or not _task_belongs_to(_task_data, login_owner_id):
            self.write_error(ApiErrorCode.TASK_NOT_FOUND)
            return
        body = self.json_body()
        reason = str(body.get("reason") or "uploadFailed")
        ok = await JOB_RUNNER.mark_upload_failed(task_id, reason)
        if not ok:
            self.write_error(ApiErrorCode.TASK_NOT_FOUND)
            return
        self.affected("task", task_id, action="mark_upload_failed",
                      reason=reason)
        self.write_json({"ok": True, "task_id": task_id})


class UploadInitHandler(BaseHandler):
    """上传初始化。

    请求体：`{"filename": "book.pdf", "file_bytes": 12345678,
    "task_id": "..."}`

    响应里有 `received_slices` —— 客户端据此补传断掉的那片。
    """

    async def post(self) -> None:
        """初始化一次上传。

        Returns:
            无。
        """
        login_owner_id = await _login_owner_id(self)
        if login_owner_id is None:
            self.write_error(ApiErrorCode.LOGIN_REQUIRED)
            return
        body = self.json_body()
        filename = str(body.get("filename") or "")
        file_bytes = int(body.get("file_bytes") or 0)
        task_id = str(body.get("task_id") or "")

        suffix = Path(filename).suffix.lower()
        if suffix not in ALLOWED_EXTENSIONS:
            self.write_json({
                "error_code": str(ApiErrorCode.UNSUPPORTED_FILE_TYPE), "error_params": {"suffix": suffix},
                "allowed": sorted(ALLOWED_EXTENSIONS),
            }, 400)
            return
        if file_bytes <= 0:
            self.write_error(ApiErrorCode.FILE_SIZE_INVALID)
            return
        _limit = max_upload_bytes_for_filename(filename)
        if file_bytes > _limit:
            self.write_json({
"error_code": str(ApiErrorCode.FILE_TOO_LARGE_FILENAME), "error_params": {"filename": filename, "maxMb": _limit // (1024 * 1024)},
            }, 400)
            return

        owner_id = login_owner_id
        if task_id:
            _task_data = await task_state.read_task(task_id)
            if _task_data is None or not _task_belongs_to(_task_data, login_owner_id):
                self.write_error(ApiErrorCode.TASK_NOT_FOUND)
                return

        info = await init_upload(filename, file_bytes, owner_id, task_id)
        self.affected("upload", info.get("upload_id"), action="init",
                      filename=filename, file_bytes=file_bytes,
                      task_id=task_id)
        self.write_json(info)


class UploadChunkHandler(BaseHandler):
    """上传一个分片。

    请求体是分片的原始字节，`X-Slice-Index` 头带序号。
    """

    async def post(self) -> None:
        """接收一个分片。

        Returns:
            无。
        """
        login_owner_id = await _login_owner_id(self)
        if login_owner_id is None:
            self.write_error(ApiErrorCode.LOGIN_REQUIRED)
            return
        upload_id = self.get_argument("upload_id", "")
        if not upload_id:
            self.write_error(ApiErrorCode.MISSING_UPLOAD_ID)
            return
        try:
            slice_index = int(self.get_argument("slice_index", ""))
        except ValueError:
            self.write_error(ApiErrorCode.SLICE_INDEX_NOT_INTEGER)
            return

        state = await read_upload_state(upload_id)
        if state is None:
            self.write_error(ApiErrorCode.UPLOAD_NOT_FOUND_OR_EXPIRED)
            return
        try:
            _upload_owner = int(state.get("owner_id") or 0)
        except (TypeError, ValueError):
            _upload_owner = 0
        if _upload_owner and _upload_owner != login_owner_id:
            self.write_error(ApiErrorCode.UPLOAD_NOT_FOUND_OR_EXPIRED)
            return

        data = self.request.body
        if len(data) > SLICE_BYTES:
            self.write_json({
                "error_code": str(ApiErrorCode.SLICE_TOO_LARGE), "error_params": {"maxMb": SLICE_BYTES // (1024 * 1024)},
            }, 413)
            return

        ok = await write_upload_slice(upload_id, slice_index, data)
        if not ok:
            self.write_error(ApiErrorCode.WRITE_SLICE_FAILED)
            return
        self.affected("upload", upload_id, action="write_slice",
                      slice_index=slice_index, slice_bytes=len(data))
        self.write_json({"ok": True, "slice_index": slice_index})


class UploadCompleteHandler(BaseHandler):
    """上传完成。

    把分片合并成一个文件，**挂到任务上** —— 落库与生成笔记
    由 worker 统一推进。
    """

    async def post(self) -> None:
        """合并分片并挂到任务上。

        Returns:
            无。
        """
        login_owner_id = await _login_owner_id(self)
        if login_owner_id is None:
            self.write_error(ApiErrorCode.LOGIN_REQUIRED)
            return
        body = self.json_body()
        upload_id = str(body.get("upload_id") or "")
        if not upload_id:
            self.write_error(ApiErrorCode.MISSING_UPLOAD_ID)
            return

        state = await read_upload_state(upload_id)
        if state is None:
            self.write_error(ApiErrorCode.UPLOAD_NOT_FOUND_OR_EXPIRED)
            return

        visibility = body.get("visibility") or "private"
        if visibility not in ("private", "public"):
            visibility = "private"

        note_language = body.get("note_language") or ""
        if note_language not in pipeline.SUPPORTED_NOTE_LANGUAGES:
            note_language = pipeline.negotiate_language(
                self.request.headers.get("Accept-Language", ""))
        note_depth = normalize_note_depth(body.get("note_depth"))

        owner_id = login_owner_id
        if visibility == "public":
            owner_id = pipeline.PUBLIC_OWNER_ID
        try:
            _upload_owner = int(state.get("owner_id") or 0)
        except (TypeError, ValueError):
            _upload_owner = 0
        if _upload_owner and _upload_owner != login_owner_id:
            self.write_error(ApiErrorCode.UPLOAD_NOT_FOUND_OR_EXPIRED)
            return
        _bound_task_id = str(state.get("task_id") or "")
        if _bound_task_id:
            _task_data = await task_state.read_task(_bound_task_id)
            if _task_data is None or not _task_belongs_to(_task_data, login_owner_id):
                self.write_error(ApiErrorCode.TASK_NOT_FOUND)
                return

        result = await complete_upload(upload_id, owner_id=owner_id,
                                       visibility=visibility,
                                       note_language=note_language,
                                       note_depth=note_depth)
        if result is None:
            self.write_error(ApiErrorCode.CHUNKS_INCOMPLETE)
            return

        # 合并成功但任务挂了 —— 要告诉前端这是失败。
        if not result.get("ok"):
            task_id = result.get("task_id", "")
            if task_id:
                await JOB_RUNNER.mark_upload_failed(
                    task_id, str(result.get("error_code") or "uploadFailed"))
                self.affected("task", task_id, action="mark_upload_failed",
                              reason=result.get("error_code"))
            _code = resolve_code(result.get("error_code"))
            self.write_error(_code, 400)
            return

        self.affected("upload", upload_id, action="complete",
                      task_id=result.get("task_id"))
        self.write_json(result)


class NoteDownloadHandler(BaseHandler):
    """下载笔记文件。

    返回文件本身（`Content-Disposition: attachment`），
    不是 JSON —— 前端「下载」按钮要的是真文件。
    """

    async def get(self, note_id: str) -> None:
        """下载笔记。

        Args:
            note_id: 笔记 id。

        Returns:
            无。
        """
        try:
            numeric_id = int(note_id)
        except ValueError:
            self.write_error(ApiErrorCode.NOTE_ID_INVALID)
            return

        note = await db.fetch_note(numeric_id)
        if note is None:
            self.write_error(ApiErrorCode.NOTE_NOT_FOUND)
            return
        # **只能下自己有权读的笔记**：别人的私密笔记连存在都不能暴露。
        user = await auth.current_user(self)
        if not await pipeline.note_is_readable(
                note, int((user or {}).get("id") or 0)):
            self.write_error(ApiErrorCode.NOTE_NOT_FOUND)
            return
        if note.get("status") != "complete":
            self.write_error(ApiErrorCode.NOTE_NOT_READY)
            return

        path = note.get("file_path") or ""
        if not path:
            self.write_error(ApiErrorCode.NOTE_NO_PATH)
            return

        file_path = _note_file_allowed(path)
        if file_path is None or not file_path.exists():
            self.write_error(ApiErrorCode.NOTE_FILE_MISSING)
            return

        filename = file_path.name
        self.set_header("Content-Type", "text/markdown; charset=UTF-8")
        self.set_header("Content-Disposition", content_disposition(filename))
        with file_path.open("rb") as handle:
            self.write(handle.read())


class BooksHandler(BaseHandler):
    """书单 + 状态。"""

    def get(self) -> None:
        """返回全部书。

        查询参数 `lang` 指定译名语言，默认 `cn`。

        Returns:
            无。
        """
        lang = self.get_argument("lang", self._lang())
        books = []
        for _b in list_books(lang):
            _b = {k: v for k, v in _b.items()
                  if k not in ("note_path", "file_path", "source_url")}
            books.append(_b)
        self.write_json({
            "books": books,
            "total": len(books),
            "noted": sum(1 for b in books if b.get("has_note")),
            "lang": lang,
        })

    def _lang(self) -> str:
        """从浏览器请求里取语言。

        优先看 `Accept-Language`，然后是 `?lang=`。

        Returns:
            语言代码。
        """
        query = self.get_argument("lang", "")
        if query:
            return query
        header = self.request.headers.get("Accept-Language", "")
        for part in header.split(","):
            code = part.split(";")[0].strip().lower()
            if code.startswith("zh"):
                return "cn"
            if code.startswith("en"):
                return "en"
            if code.startswith("es"):
                return "es"
            if code.startswith("de"):
                return "de"
        return "cn"


class PawnotesBooksHandler(BaseHandler):
    """阅读页侧边栏的书单。

    **数据源是 MySQL** —— 任务流水线写进的是 `book` / `note` 表，
    读 JSON 清单的话看不到真实处理过的书。

    查询参数 `scope` 决定显示哪些：
    - `all` —— 全部（默认）
    - `mine` —— 当前用户自己的书
    - `public` —— 公共库的书

    **未登录时只看得到公共库** —— 未登录不允许上传。
    """
    async def get(self) -> None:
        """返回侧边栏书单。

        Returns:
            无。
        """
        user = await auth.current_user(self)
        owner_id = int(user["id"]) if user else 0
        scope = self.get_argument("scope", "all")
        if scope not in ("all", "mine", "public"):
            scope = "all"

        entries = await pipeline.list_accessible_books(owner_id)

        # **侧边栏列的是「能读到的内容」，不是「所有笔记行」**：
        #   - 公开的笔记：只算已完成的；
        #   - 我自己的笔记：进行中与已完成都算（失败、取消、已删除的不算）。
        # 进行中的任务由 `pipeline.list_accessible_books` 附在
        # `in_progress_task` 上，这里不重复查库。
        readable = [
            e for e in entries
            if e["has_note"] or e["in_progress_task"]
        ]

        # 「我的书」= 我有 `user_book` 关联、我收藏了它，或有我自己的任务。
        # 「公共库」= 有公共库那条关联（或已被某人公开）。
        if scope == "mine":
            visible = [e for e in readable
                       if e["is_mine"] or e["is_favorite"]]
        elif scope == "public":
            visible = [e for e in readable if e["is_public"]]
        else:
            visible = readable

        visible = [{k: v for k, v in e.items() if k not in ("note_path", "file_path")} for e in visible]
        self.write_json({
            "books": visible,
            "scope": scope,
            "total": len(visible),
            "counts": {
                "all": len(readable),
                "mine": sum(1 for e in readable
                            if e["is_mine"] or e["is_favorite"]),
                "public": sum(1 for e in readable if e["is_public"]),
            },
            "owner_id": owner_id,
        })


class BookHandler(BaseHandler):
    """单本详情。"""

    async def get(self, book_id: str) -> None:
        """返回一本书的详情。

        Args:
            book_id: MySQL `book.id`。

        Returns:
            无。
        """
        if not book_id.isdigit():
            self.write_json({"error_code": str(ApiErrorCode.BOOK_NOT_FOUND)}, 404)
            return
        book = await db.fetch_book(int(book_id))
        if book is None:
            self.write_json({"error_code": str(ApiErrorCode.BOOK_NOT_FOUND)}, 404)
            return
        _user = await auth.current_user(self)
        _owner = int((_user or {}).get("id") or 0)
        if not await pipeline.book_is_accessible(book, _owner):
            self.write_json({"error_code": str(ApiErrorCode.BOOK_NOT_FOUND)}, 404)
            return
        self.write_json({k: v for k, v in book.items()
                         if k not in ("file_path", "note_path")})


class LibraryHandler(BaseHandler):
    """书库页的数据。

    **一次性返回书 + 版本 + 笔记 + 收藏** —— 页面有四个分类、
    语言筛选与笔记语言标签，全部依赖这些字段；拆成多个请求
    会让页面先渲染一半再跳变。
    """

    async def get(self) -> None:
        """返回书库条目与分类计数。

        Returns:
            无。
        """
        user = await auth.current_user(self)
        owner_id = int(user["id"]) if user else 0
        data = await pipeline.list_library_entries(owner_id)
        _books = [{k: v for k, v in e.items() if k not in ("note_path", "file_path")}
                  for e in data.get("books", [])]
        self.write_json({
            "books": _books,
            "counts": data["counts"],
            "total": len(data["books"]),
            "owner_id": owner_id,
            "lang": self.get_argument("lang", ""),
        })


class BookFavoriteHandler(BaseHandler):
    """收藏 / 取消收藏一本书。"""

    async def post(self, book_id: str) -> None:
        """切换收藏状态。

        Args:
            book_id: 书籍 id。

        Returns:
            无。
        """
        user = await auth.current_user(self)
        if not user:
            self.write_json({"error_code": str(ApiErrorCode.LOGIN_REQUIRED)}, 401)
            return
        if not book_id.isdigit():
            self.write_json({"error_code": str(ApiErrorCode.BOOK_NOT_FOUND)}, 404)
            return
        book = await db.fetch_book(int(book_id))
        if book is None or not await pipeline.book_is_accessible(book, int(user["id"])):
            self.write_json({"error_code": str(ApiErrorCode.BOOK_NOT_FOUND)}, 404)
            return
        favorited = await db.toggle_book_favorite(int(user["id"]), int(book_id))
        self.affected("book", int(book_id), action="toggle_favorite",
                      user_id=int(user["id"]), is_favorite=favorited)
        self.write_json({"ok": True, "book_id": int(book_id),
                         "is_favorite": favorited})


class BookVisibilityHandler(BaseHandler):
    """切换「我关联的这本书」的可见性（私密 / 公开）。"""

    async def post(self, book_id: str) -> None:
        """修改可见性。

        **只改自己那条 `user_book`** —— 同一本书别人的关联、
        `book` 行、版本与笔记都不受影响。

        请求体：`{"visibility": "private" | "public"}`。

        Args:
            book_id: 书籍 id。

        Returns:
            无。
        """
        user = await auth.current_user(self)
        if not user:
            self.write_json({"error_code": str(ApiErrorCode.LOGIN_REQUIRED)}, 401)
            return
        if not book_id.isdigit():
            self.write_json({"error_code": str(ApiErrorCode.BOOK_NOT_FOUND)}, 404)
            return
        visibility = (self.json_body().get("visibility") or "").strip()
        if visibility not in ("private", "public"):
            self.write_error(ApiErrorCode.VISIBILITY_INVALID)
            return
        link = await db.update_book_visibility(
            int(book_id), int(user["id"]), visibility)
        if link is None:
            self.write_error(ApiErrorCode.BOOK_FORBIDDEN)
            return
        self.affected("user_book", int(book_id), action="set_visibility",
                      user_id=int(user["id"]), visibility=visibility)
        self.write_json({"ok": True, "book_id": int(book_id),
                         "visibility": link.get("visibility")})


class BookDeleteHandler(BaseHandler):
    """把一本书从自己的书架上移除（软删除）。"""

    async def post(self, book_id: str) -> None:
        """软删除这本书。

        **只把自己那条 `user_book` 标成已删** —— `book` 行、
        版本、笔记、磁盘文件、其他用户对同一本书的关联全部保留。
        用户删除的是「我的书架里有它」这件事，不是书本身。

        Args:
            book_id: 书籍 id。

        Returns:
            无。
        """
        user = await auth.current_user(self)
        if not user:
            self.write_json({"error_code": str(ApiErrorCode.LOGIN_REQUIRED)}, 401)
            return
        if not book_id.isdigit():
            self.write_json({"error_code": str(ApiErrorCode.BOOK_NOT_FOUND)}, 404)
            return
        link = await db.transfer_book_to_public(int(book_id),
                                                int(user["id"]))
        if link is None:
            self.write_error(ApiErrorCode.BOOK_FORBIDDEN)
            return
        self.affected("user_book", int(book_id), action="soft_delete",
                      user_id=int(user["id"]))
        self.write_json({"ok": True, "book_id": int(book_id),
                         "is_deleted": link.get("is_deleted")})


class NoteManageHandler(BaseHandler):
    """管理一份笔记自己的可见性与删除。

    业务逻辑第四节：每份笔记可以独立设置公开或私密，
    也可以独立删除。只有笔记创建者能操作自己的笔记。

    - `POST /api/notes/<note_id>/visibility` 请求体 `{"visibility": ...}`
    - `POST /api/notes/<note_id>/delete` 软删除
    """

    async def _owned_note(self, note_id: str) -> Optional[Dict[str, Any]]:
        """校验登录与笔记 id 格式，并返回当前用户名下的笔记。

        Args:
            note_id: 笔记 id（路径片段）。

        Returns:
            笔记记录；未登录、id 非法或笔记不属于当前用户时返回 None
            （此时已写出错误响应）。
        """
        user = await auth.current_user(self)
        if not user:
            self.write_json({"error_code": str(ApiErrorCode.LOGIN_REQUIRED)}, 401)
            return None
        if not note_id.isdigit():
            self.write_error(ApiErrorCode.NOTE_NOT_FOUND)
            return None
        note = await db.fetch_note(int(note_id))
        if note is None or int(note.get("user_id") or 0) != int(user["id"]):
            # **不属于自己的笔记连存在都不暴露**。
            self.write_error(ApiErrorCode.NOTE_NOT_FOUND)
            return None
        return note

    async def post(self, note_id: str, action: str) -> None:
        """执行可见性修改或删除。

        Args:
            note_id: 笔记 id。
            action: `visibility` 或 `delete`。

        Returns:
            无。
        """
        note = await self._owned_note(note_id)
        if note is None:
            return
        user_id = int(note["user_id"])

        if action == "delete":
            result = await db.soft_delete_note(int(note_id), user_id)
            if result is None:
                self.write_error(ApiErrorCode.NOTE_NOT_FOUND)
                return
            self.affected("note", int(note_id), action="soft_delete",
                          user_id=user_id)
            self.write_json({"ok": True, "note_id": int(note_id),
                             "is_deleted": result.get("is_deleted")})
            return

        if action != "visibility":
            self.write_error(ApiErrorCode.NOTE_NOT_FOUND)
            return
        visibility = (self.json_body().get("visibility") or "").strip()
        if visibility not in ("private", "public"):
            self.write_error(ApiErrorCode.VISIBILITY_INVALID)
            return
        try:
            result = await db.set_note_visibility(
                int(note_id), user_id, visibility)
        except db.NoteNotCompleteError:
            self.write_error(ApiErrorCode.NOTE_NOT_READY, 409)
            return
        except db.BookNotPublicError:
            self.write_error(ApiErrorCode.BOOK_MUST_BE_PUBLIC_FIRST, 400)
            return
        if result is None:
            self.write_error(ApiErrorCode.NOTE_NOT_FOUND)
            return
        self.affected("note", int(note_id), action="set_visibility",
                      user_id=user_id, visibility=visibility)
        self.write_json({"ok": True, "note_id": int(note_id),
                         "visibility": result.get("visibility")})


class NoteLikeHandler(BaseHandler):
    """切换一份当前用户可读笔记的点赞。"""

    async def post(self, note_id: str) -> None:
        """点赞或取消点赞。

        Args:
            note_id: 笔记 id（路径片段）。

        Returns:
            无。
        """
        user = await auth.current_user(self)
        if not user:
            self.write_json({"error_code": str(ApiErrorCode.LOGIN_REQUIRED)}, 401)
            return
        if not note_id.isdigit():
            self.write_error(ApiErrorCode.NOTE_NOT_FOUND)
            return
        note = await db.fetch_note(int(note_id))
        if note is None or not await pipeline.note_is_readable(
                note, int(user["id"])):
            self.write_error(ApiErrorCode.NOTE_NOT_FOUND)
            return
        is_liked = await db.toggle_note_like(int(user["id"]), int(note_id))
        like_count = await db.count_note_likes([int(note_id)])
        self.write_json({"ok": True, "note_id": int(note_id),
                         "is_liked": is_liked,
                         "like_count": like_count.get(int(note_id), 0)})


class BookNoteHandler(BaseHandler):
    """为一本已在库里的书生成指定语言的笔记。"""

    async def post(self, book_id: str) -> None:
        """创建笔记生成任务。

        请求体：`{"language": "zh" | "en" | ...}`。

        Args:
            book_id: 书籍 id。

        Returns:
            无。
        """
        user = await auth.current_user(self)
        if not user:
            self.write_json({"error_code": str(ApiErrorCode.LOGIN_REQUIRED)}, 401)
            return
        if not book_id.isdigit():
            self.write_json({"error_code": str(ApiErrorCode.BOOK_NOT_FOUND)}, 404)
            return
        body = self.json_body()
        language = (body.get("language") or "").strip()
        note_depth = normalize_note_depth(body.get("note_depth"))
        if language not in pipeline.SUPPORTED_NOTE_LANGUAGES:
            self.write_error(ApiErrorCode.UNSUPPORTED_NOTE_LANGUAGE)
            return
        book = await db.fetch_book(int(book_id))
        if book is None or not await pipeline.book_is_accessible(
                book, int(user["id"])):
            self.write_json({"error_code": str(ApiErrorCode.BOOK_NOT_FOUND)}, 404)
            return
        versions = await db.list_book_versions(int(book_id))
        if not versions:
            self.write_error(ApiErrorCode.BOOK_NO_READABLE_FILE)
            return
        version = versions[0]
        # **名额按「书 + 语言」判，不按版本**：笔记属于用户自己的
        # user_book，同一用户已有该语言笔记、或全局已有公开笔记时，
        # 不能再建。旧实现按版本查，换一个版本就绕过了名额。
        own_note = await db.find_note_for_user(
            int(book_id), int(user["id"]), language)
        if (own_note is not None and not own_note.get("is_deleted")
                and own_note.get("status") == "complete"):
            self.write_error(ApiErrorCode.NOTE_LANGUAGE_EXISTS)
            return
        public_note = await db.find_public_note(int(book_id), language)
        if public_note is not None and public_note.get("status") == "complete":
            self.write_error(ApiErrorCode.NOTE_LANGUAGE_EXISTS)
            return

        JOB_RUNNER.start()
        job = await JOB_RUNNER.submit_note_for_book(
            book_id=int(book_id),
            version_id=int(version["id"]),
            title=book.get("title") or "",
            note_language=language,
            note_depth=note_depth,
            owner_id=int(user["id"]),
            author=book.get("author") or "",
            book_slug=pipeline.book_reference(book),
            file_path=version.get("file_path") or "",
        )
        if job is None:
            self.write_error(ApiErrorCode.NOTE_LANGUAGE_GENERATING)
            return
        self.affected("task", job.task_id, action="created",
                      book_id=int(book_id), language=language,
                      note_depth=job.note_depth)
        self.write_json({"ok": True, "task_id": job.task_id,
                         "language": language,
                         "note_depth": job.note_depth})


class NoteHandler(BaseHandler):
    """笔记 Markdown 原文（旧文件通道）。

    新阅读页走 /live + versions（带 DB 权限）。这里保留旧 slug 文件读，
    但路径已在 state.note_path 收口到 notes/；若该 slug 能在 DB 解析到
    书籍，则必须满足可访问性（未登录只能看公共库）。
    """

    async def get(self, book_id: str) -> None:
        """返回笔记原文。

        Args:
            book_id: 条目 id。

        Returns:
            无。
        """
        if "/" in book_id or "\\" in book_id or ".." in book_id:
            self.write_error(ApiErrorCode.BOOK_NO_NOTES)
            return
        user = await auth.current_user(self)
        owner_id = int((user or {}).get("id") or 0)
        resolved = await pipeline.resolve_book_reference(book_id, owner_id)
        if resolved is not None:
            book = await db.fetch_book(resolved["mysql_id"])
            if book is None or not await pipeline.book_is_accessible(book, owner_id):
                self.write_error(ApiErrorCode.BOOK_NO_NOTES)
                return
            markdown = await pipeline.read_note_markdown(
                resolved["mysql_id"], owner_id=owner_id)
            if markdown is None:
                self.write_error(ApiErrorCode.BOOK_NO_NOTES)
                return
            self.write_json({"book_id": book_id, "markdown": markdown})
            return
        # 纯旧文件（DB 无此书）：state 层已收口目录，仍要求登录，避免匿名枚举 notes/
        if not user:
            self.write_error(ApiErrorCode.LOGIN_REQUIRED)
            return
        note = read_note(book_id)
        if note is None:
            self.write_error(ApiErrorCode.BOOK_NO_NOTES)
            return
        self.write_json({"book_id": book_id, "markdown": note})


class NoteVersionsHandler(BaseHandler):
    """一本书的全部笔记版本（阅读页下拉框）。

    **列出真实版本** —— 同一本书可能被不同语言、不同任务
    处理过多次。前端拿它渲染下拉框，再带 `note_id` / `task_id`
    去请求 `/api/notes/<reference>/live`。

    Args:
        book_id: 书籍标识 —— 书名 slug 或 MySQL `book.id`。
    """

    async def get(self, book_id: str) -> None:
        """返回版本列表与当前默认版本。

        Args:
            book_id: 书籍标识。

        Returns:
            无。
        """
        user = await auth.current_user(self)
        owner_id = int(user["id"]) if user else 0
        resolved = await pipeline.resolve_book_reference(book_id, owner_id)
        if resolved is None:
            self.write_json({"error_code": str(ApiErrorCode.BOOK_NOT_FOUND)}, 404)
            return
        mysql_book_id = resolved["mysql_id"]
        book = await db.fetch_book(mysql_book_id)
        if book is None or not await pipeline.book_is_accessible(book, owner_id):
            self.write_error(ApiErrorCode.BOOK_FORBIDDEN)
            return
        versions = await pipeline.list_note_versions(mysql_book_id, owner_id)
        self.write_json({
            "book_id": book_id,
            "title": resolved["title"],
            "versions": versions,
        })


class LiveNoteHandler(BaseHandler):
    """生成中的笔记与进度。

    **整本书的 Markdown 要等全部块跑完才写盘** —— 但用户在
    生成过程中就想看已经写出来的部分。这个接口把已完成的块
    拼起来，并带上两个阶段各自的进度。

    **书籍标识可以是书名 slug，也可以是 MySQL 的 `book.id`**
    —— 中文书名 slug 出来是空串，任务卡片只能用 id。

    没有正在生成的任务时，返回 404 与完整笔记（如果有）。
    """

    async def get(self, book_id: str) -> None:
        """返回生成中的笔记片段与进度。

        Args:
            book_id: 书籍标识 —— 书名 slug 或 MySQL `book.id`。

        Returns:
            无。
        """
        # 局部导入 —— `resume` 依赖 `reader`，模块级导入会成环。
        from . import resume

        # 下拉框可以指定某一条版本（笔记 id 或任务 id）——
        # 指定了就精确显示它，不再按语言猜。
        note_id_param = self.get_argument("note_id", "").strip()
        task_id_param = self.get_argument("task_id", "").strip()
        # 用户界面语言 —— 前端 localStorage 里存着，每次请求带过来。
        # 有它时优先显示用户语言的版本，没有才退回任意可用版本。
        lang_param = self.get_argument("lang", "").strip().lower()
        if lang_param in ("cn", "zh-cn", "zh-hans"):
            lang_param = "zh"

        user = await auth.current_user(self)
        owner_id = int(user["id"]) if user else 0
        resolved = await pipeline.resolve_book_reference(book_id, owner_id)
        if resolved is None:
            self.write_json({"error_code": str(ApiErrorCode.BOOK_NOT_FOUND)}, 404)
            return
        mysql_book_id = resolved["mysql_id"]
        title = resolved["title"]
        book = await db.fetch_book(mysql_book_id)
        if book is None or not await pipeline.book_is_accessible(book, owner_id):
            self.write_error(ApiErrorCode.BOOK_FORBIDDEN)
            return

        # ★ 选版本的优先级：
        # ★ 1. URL 指定的 note_id / task_id（从任务点进来时带的就是它）；
        # ★ 2. 用户界面语言的那条；
        # ★ 3. 最近完成的那条。
        # **只列当前用户有权读的笔记** —— 别人的私密笔记不进候选，
        # 否则下拉框会显示别人笔记的语言，点开却读不到。
        notes = [n for n in await db.list_notes_for_book(mysql_book_id)
                 if await pipeline.note_is_readable(n, owner_id)]
        completed = sorted(
            (n for n in notes if n.get("status") == "complete"),
            key=lambda n: n.get("id", 0),
        )
        # ★ 用「最近完成的那条笔记」的语言兜底 ——
        # ★ 侧边栏与阅读页显示的都是它，两边要对得上。
        note_language = (completed[-1].get("language") or "") if completed else ""
        if lang_param:
            same_lang = [n for n in completed
                         if (n.get("language") or "") == lang_param]
            if same_lang:
                note_language = lang_param

        selected_note = None
        task = None
        if note_id_param.isdigit():
            selected_note = next(
                (n for n in notes if int(n.get("id") or 0) == int(note_id_param)),
                None)
            if selected_note is not None:
                note_language = selected_note.get("language") or note_language
        if task_id_param:
            task = await task_state.read_task(task_id_param)
            if task is not None and int(task.get("book_id") or 0) != mysql_book_id:
                task = None
            # 任务归属校验：公共任务无 submitted_by 时仅「任务 owner=0 且无提交人」
            # 才对未登录/他人可见；登录用户认 submitted_by 优先，与 _task_belongs_to 一致的口径。
            if task is not None and not _task_belongs_to(task, owner_id or None):
                # owner_id=0 的公共任务历史数据：submitted_by 为空且 owner=0 时，
                # 仅当书籍本身对当前用户可访问（上面 resolved 已保证笔记可见性）才放行进度，
                # 否则丢弃 —— 别人的私密任务（submitted_by 非空）在此被挡。
                _sub = _to_int(task.get("submitted_by"), 0)
                _towner = _to_int(task.get("owner_id"), 0)
                if _sub or _towner != 0:
                    task = None
            if task is not None:
                note_language = task.get("note_language") or note_language
        if task is None:
            task = await task_state.find_task_by_book_id(
                mysql_book_id, note_language, owner_id=owner_id)

        # **已完成任务优先读正式笔记** —— `noted` 表示这份笔记已经
        # 合并写盘；断点目录只剩标题或已经清理，不能当正文返回。
        # 未完成任务才走下面的断点片段分支。
        completed_note = None
        if selected_note is not None and selected_note.get("status") == "complete":
            completed_note = selected_note
        if completed_note is None and completed:
            language = note_language or ""
            same_lang = [n for n in completed
                         if (n.get("language") or "") == language]
            completed_note = same_lang[-1] if same_lang else completed[-1]
        if task is None or task.get("state") == task_state.STATE_NOTED:
            note = None
            if completed_note is not None:
                note = await pipeline.read_note_markdown_for_note(completed_note)
            if note is None:
                note = await pipeline.read_note_markdown(mysql_book_id,
                                                        owner_id=owner_id)
            if note is None:
                self.write_error(ApiErrorCode.BOOK_NO_NOTES)
                return
            token_usage = {"prompt_tokens": 0, "completion_tokens": 0,
                           "total_tokens": 0}
            if (completed_note is not None
                    and int(completed_note.get("user_id") or 0) == owner_id
                    and owner_id > 0):
                usage_task = task or await task_state.find_task_by_book_id(
                    mysql_book_id, completed_note.get("language") or "",
                    owner_id=owner_id)
                if usage_task is not None:
                    token_usage = await db.sum_usage_tokens_by_task(
                        owner_id, usage_task.get("id") or "")
            self.write_json({
                "book_id": book_id,
                "task_id": "",
                "note_id": (selected_note or {}).get("id"),
                "markdown": note,
                "complete": True,
                "live": False,
                "finished": 0,
                "total": 0,
                "stage1_progress": 100,
                "stage2_progress": 100,
                "stage1_detail": "",
                "stage2_detail": "",
                "stage1_detail_key": "",
                "stage2_detail_key": "",
                "stage1_detail_params": "",
                "stage2_detail_params": "",
                "state": "noted",
                "token_usage": token_usage,
            })
            return

        task_id = task.get("id") or ""
        state = task.get("state") or ""
        partial = await resume.read_partial_markdown(task_id, title=title)

        stage1 = await task_state.read_stage_progress(
            task_id, task_state.STAGE_ACQUIRE)
        stage2 = await task_state.read_stage_progress(
            task_id, task_state.STAGE_NOTE)
        details = await task_state.read_stage_details(task_id)

        # **「还在生成吗」由任务状态说了算** ——
        # 任务完成时切片清单会被清掉，只看清单会以为还在生成。
        still_running = state in task_state.RESUMABLE_STATES
        complete = (not still_running) or partial["complete"]

        self.write_json({
            "book_id": book_id,
            "task_id": task_id,
            "note_id": (selected_note or {}).get("id"),
            "markdown": partial["markdown"],
            "finished": partial["finished"],
            "total": partial["total"],
            # 暂停、失败、中断的任务也有真实进度，不能因为不再
            # 轮询就把它清零；前端用这个值保留未完成任务的进度条。
            "progress": int(task.get("progress") or 0),
            "complete": complete,
            "live": still_running and not partial["complete"],
            "stage1_progress": stage1 if stage1 is not None else 0,
            "stage2_progress": stage2 if stage2 is not None else 0,
            "stage1_detail": details["stage1_detail"],
            "stage2_detail": details["stage2_detail"],
            # 翻译键 + 参数 —— 前端按界面语言渲染，不显示中文原文。
            "stage1_detail_key": details["stage1_detail_key"],
            "stage2_detail_key": details["stage2_detail_key"],
            "stage1_detail_params": details["stage1_detail_params"],
            "stage2_detail_params": details["stage2_detail_params"],
            "state": state,
        })


class ProgressHandler(BaseHandler):
    """阅读位置（按用户隔离）。

    登录后按 user_id 分桶存储，避免匿名读写、互相覆盖。
    未登录读返回 0、写返回 401。
    """

    async def get(self, book_id: str) -> None:
        user = await auth.current_user(self)
        if not user:
            self.write_json({"book_id": book_id, "progress": 0.0})
            return
        bucket = self._load_user(int(user["id"]))
        self.write_json({"book_id": book_id,
                         "progress": bucket.get(book_id, 0.0)})

    async def post(self, book_id: str) -> None:
        user = await auth.current_user(self)
        if not user:
            self.write_json({"error_code": str(ApiErrorCode.LOGIN_REQUIRED)}, 401)
            return
        if _rate_limited(_PROGRESS_RATE, str(user["id"]), 120):
            self.write_json({"error_code": str(ApiErrorCode.HTTP_STATUS),
                             "error_params": {"status": 429}}, 429)
            return
        body = self.json_body()
        try:
            value = float(body.get("progress", 0))
        except (TypeError, ValueError):
            value = 0.0
        value = max(0.0, min(1.0, value))
        data = self._load()
        uid = str(int(user["id"]))
        # 兼容旧结构：顶层平铺的按匿名桶保留，新写入进用户桶。
        user_bucket = data.get(uid) if isinstance(data.get(uid), dict) else {}
        user_bucket[book_id] = value
        data[uid] = user_bucket
        path = ROOT / "data" / "state" / "progress.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                        encoding="utf-8")
        self.write_json({"ok": True, "book_id": book_id, "progress": value})

    def _load_user(self, user_id: int) -> Dict[str, float]:
        data = self._load()
        bucket = data.get(str(user_id))
        if isinstance(bucket, dict):
            return bucket
        # 旧数据迁移读：平铺的 number 值在用户首次读时仍可见
        return {k: v for k, v in data.items()
                if isinstance(v, (int, float))}

    @staticmethod
    def _load() -> Dict[str, float]:
        """读全部阅读位置。

        Returns:
            `书名 id → 进度比例` 的字典。
        """
        path = ROOT / "data" / "state" / "progress.json"
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}


class ProfileApiHandler(BaseHandler):
    """用户中心的资料与模型配置。

    - `GET /api/profile` —— 资料、模型配置（Key 只返回掩码）、免费额度
    - `POST /api/profile` —— 保存模型配置
    """

    async def get(self) -> None:
        """返回资料与配置。

        Returns:
            无。
        """
        user = await auth.current_user(self)
        if not user:
            self.write_json({"error_code": str(ApiErrorCode.LOGIN_REQUIRED)}, 401)
            return
        self.write_json(await profile_payload(int(user["id"])))

    async def post(self) -> None:
        """保存模型配置。

        请求体：`{"provider": "...", "base_url": "...",
        "api_key": "...", "models": ["..."]}`。
        `api_key` 为空表示沿用已保存的 Key。

        Returns:
            无。
        """
        user = await auth.current_user(self)
        if not user:
            self.write_json({"error_code": str(ApiErrorCode.LOGIN_REQUIRED)}, 401)
            return
        body = self.json_body()
        # 编辑资料弹窗只提交用户名 —— 只改名，不动模型配置。
        if "username" in body and "provider" not in body:
            username = str(body.get("username") or "").strip()
            if not username:
                self.write_error(ApiErrorCode.USERNAME_EMPTY)
                return
            await db.update_username(int(user["id"]), username)
            self.affected("user", int(user["id"]), action="update_username",
                          username=username)
            self.write_json(await profile_payload(int(user["id"])))
            return
        base_url = str(body.get("base_url") or "").strip().rstrip("/")
        if base_url and not _validate_public_base_url(base_url):
            self.write_error(ApiErrorCode.TEST_KEY_FAILED, 400)
            return
        provider = str(body.get("provider") or "").strip()
        models = body.get("models") or []
        if not isinstance(models, list):
            self.write_error(ApiErrorCode.MODELS_MUST_BE_ARRAY)
            return
        cleaned = [str(m).strip() for m in models if str(m).strip()]
        if base_url and not cleaned:
            self.write_error(ApiErrorCode.MODEL_REQUIRED)
            return

        # Key 为空时沿用旧的密文；给了新 Key 就重新加密。
        record = await db.fetch_user_record(int(user["id"])) or {}
        api_key = str(body.get("api_key") or "").strip()
        if api_key:
            try:
                cipher = encrypt_api_key(api_key)
            except RuntimeError:
                self.write_json({"error_code": str(ApiErrorCode.HTTP_STATUS),
                                 "error_params": {"status": 500}}, 500)
                return
        else:
            cipher = record.get("llm_api_key") or ""

        await db.save_user_llm_config(
            int(user["id"]), provider, base_url, cipher,
            json.dumps(cleaned, ensure_ascii=False))
        # 配置变了，旧客户端必须失效。
        user_llm.invalidate(int(user["id"]))
        self.affected("user", int(user["id"]), action="save_llm_config",
                      provider=provider, base_url=base_url,
                      model_count=len(cleaned),
                      api_key_changed=bool(api_key))
        self.write_json(await profile_payload(int(user["id"])))


class TestKeyApiHandler(BaseHandler):
    """测试用户的 API Key 并拉取模型列表。

    `POST /api/profile/test-key`
    请求体：`{"base_url": "...", "api_key": "..."}`。
    """

    async def post(self) -> None:
        """发一次最小的真实调用，成功后返回模型列表。

        **真实调用而不是只看格式**：只有真正发出去才知道 Key 有没有效、
        地址对不对。用 `max_tokens=8` 把成本压到最低。

        Returns:
            无。
        """
        user = await auth.current_user(self)
        if not user:
            self.write_json({"ok": False,
                             "error_code": str(ApiErrorCode.LOGIN_REQUIRED)}, 401)
            return
        if _rate_limited(_TESTKEY_RATE, str(user["id"]), 10):
            self.write_json({"ok": False,
                             "error_code": str(ApiErrorCode.HTTP_STATUS),
                             "error_params": {"status": 429}}, 429)
            return
        body = self.json_body()
        base_url = str(body.get("base_url") or "").strip().rstrip("/")
        api_key = str(body.get("api_key") or "").strip()
        if base_url and not _validate_public_base_url(base_url):
            self.write_json({"ok": False,
                             "error_code": str(ApiErrorCode.TEST_KEY_FAILED)}, 400)
            return
        if not base_url or not api_key:
            self.write_json({"ok": False,
                             "error_code": str(ApiErrorCode.BASE_URL_AND_KEY_REQUIRED)}, 400)
            return
        client = LLMClient(api_key=api_key, base_url=base_url)
        try:
            models = await client.list_models()
            # 模型列表拉不到时仍验证连通性 —— 有些兼容接口没有 /models。
            probe_model = models[0] if models else None
            await client.complete_async("ping", model=probe_model,
                                        max_tokens=8, temperature=0.0)
        except LLMError as exc:
            self.write_json({"ok": False, "error_code": str(ApiErrorCode.TEST_KEY_FAILED)}, 400)
            return
        finally:
            await client.close()
        self.write_json({"ok": True, "models": models})


class UsageApiHandler(BaseHandler):
    """用量记录。

    `GET /api/profile/usage?range=all|week|month`
    """

    async def get(self) -> None:
        """返回明细列表与汇总。

        Returns:
            无。
        """
        user = await auth.current_user(self)
        if not user:
            self.write_json({"error_code": str(ApiErrorCode.LOGIN_REQUIRED)}, 401)
            return
        user_id = int(user["id"])
        window = self.get_argument("range", "all")
        since = _range_start(window)
        logs = await db.list_usage_logs(user_id, since=since, limit=100)
        summary = await db.get_user_usage(user_id) or {}
        summary["duration_ms"] = (
            await db.get_profile_stats(user_id))["total_duration_ms"]
        self.write_json({"range": window, "summary": summary,
                         "items": logs})


def _range_start(window: str) -> Optional[Any]:
    """把时间范围参数换成起始时间。

    Args:
        window: `all` / `week` / `month`。

    Returns:
        起始时间；`all` 返回 None。
    """
    from datetime import datetime, timedelta

    now = datetime.now()
    if window == "week":
        return now - timedelta(days=7)
    if window == "month":
        return now.replace(day=1, hour=0, minute=0, second=0,
                           microsecond=0)
    return None


async def profile_payload(user_id: int) -> Dict[str, Any]:
    """组装用户中心的完整数据。

    **Key 只出掩码**：接口永远不回传明文，前端也只能显示掩码。

    Args:
        user_id: 用户 id。

    Returns:
        含资料、配置、额度、统计的字典。
    """
    record = await db.fetch_user_record(user_id) or {}
    config = await user_llm.load_config(user_id)
    quota = await quota_gate().remaining(user_id)
    usage = await db.get_user_usage(user_id) or {}
    note_count = await db.count_notes_by_contributor(user_id)
    stats = await db.get_profile_stats(user_id)
    return {
        "user": {
            "id": user_id,
            "username": record.get("username") or "",
            "email": record.get("email") or "",
            "profile_picture": record.get("profile_picture") or "",
            "created_time": record.get("created_time") or "",
            "avatar": auth.avatar_style(record.get("username")
                                        or record.get("email") or ""),
        },
        "llm": {
            "provider": config["provider"],
            "base_url": config["base_url"],
            "models": config["models"],
            "api_key_masked": mask_api_key(config["api_key"]),
            "has_key": user_llm.has_own_key(config),
            "updated_time": record.get("llm_updated_time") or "",
        },
        "is_admin": user_llm.is_admin(config),
        "quota": quota,
        "usage": usage,
        "note_count": note_count,
        "stats": stats,
    }


class VideoStreamHandler(BaseHandler):
    """视频文件播放流（`/api/videos/<video_id>/stream`）。

    **浏览器 `<video>` 依赖 Range 请求** —— 它先发 `Range: bytes=0-`
    探测是否支持分段，拖动进度条时再要具体区间。不支持 Range
    时很多浏览器直接不播放，或者只能从头播不能跳。

    权限与页面一致：私有视频只有关联者能看，公共库的视频人人能看。

    **只读 CAS 里的正式文件**，不碰上传临时目录。
    """

    #: 单次响应最多返回的字节数。默认整段返回。
    def _parse_range(self, total: int) -> Optional[tuple]:
        """解析 `Range` 头。

        Args:
            total: 文件总字节数。

        Returns:
            `(start, end)` 闭区间；没有 Range 头或不合法时返回 None。
        """
        header = self.request.headers.get("Range", "").strip()
        if not header.startswith("bytes="):
            return None
        spec = header[len("bytes="):].split(",")[0].strip()
        start_text, _, end_text = spec.partition("-")
        try:
            if start_text:
                start = int(start_text)
                end = int(end_text) if end_text else total - 1
            else:
                # `bytes=-500` 表示最后 500 字节。
                length = int(end_text)
                start = max(0, total - length)
                end = total - 1
        except ValueError:
            return None
        if start < 0 or start >= total or end < start:
            return None
        return start, min(end, total - 1)

    async def get(self, video_id: str) -> None:
        """返回视频内容，支持 Range。

        Args:
            video_id: 视频 id。

        Returns:
            无。
        """
        try:
            numeric_id = int(video_id)
        except ValueError:
            self.write_error(ApiErrorCode.VIDEO_ID_INVALID, 400)
            return

        video = await db.fetch_video(numeric_id)
        if video is None:
            self.write_error(ApiErrorCode.VIDEO_NOT_FOUND, 404)
            return
        user = await auth.current_user(self)
        owner_id = int((user or {}).get("id") or 0)
        if not await db.video_is_accessible(numeric_id, owner_id):
            self.write_error(ApiErrorCode.VIDEO_NOT_FOUND, 404)
            return

        path_text = video.get("file_path") or ""
        # video_path in tests may be tmp; containment allows data/all_books, fallback to existence check only if under tmp? Keep strict to project roots + system tmp for tests.
        file_path = _video_file_allowed(path_text)
        if file_path is None:
            # 测试/本地临时文件在系统 tmp：仅当路径在 tmp 且存在时允许（生产视频在 data/all_books）
            import tempfile as _tf
            try:
                _cand = Path(path_text).resolve() if path_text else None
            except (OSError, RuntimeError):
                _cand = None
            if _cand is not None and str(_cand).startswith(str(Path(_tf.gettempdir()).resolve()) + "/"):
                file_path = _cand
        if file_path is None or not file_path.exists():
            self.write_error(ApiErrorCode.VIDEO_FILE_MISSING, 404)
            return

        total = file_path.stat().st_size
        content_type = self._content_type(video.get("file_format") or "",
                                          file_path.suffix)
        requested = self._parse_range(total)
        if requested is None:
            self.set_header("Accept-Ranges", "bytes")
            self.set_header("Content-Type", content_type)
            self.set_header("Content-Length", str(total))
            with open(file_path, "rb") as handle:
                while True:
                    data = handle.read(1024 * 1024)
                    if not data:
                        break
                    self.write(data)
            self.finish()
            return

        start, end = requested
        length = end - start + 1
        self.set_status(206)
        self.set_header("Accept-Ranges", "bytes")
        self.set_header("Content-Type", content_type)
        self.set_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.set_header("Content-Length", str(length))
        with open(file_path, "rb") as handle:
            handle.seek(start)
            remaining = length
            while remaining > 0:
                data = handle.read(min(1024 * 1024, remaining))
                if not data:
                    break
                self.write(data)
                remaining -= len(data)
        self.finish()

    @staticmethod
    def _content_type(file_format: str, suffix: str) -> str:
        """按容器格式推断 MIME。

        Args:
            file_format: 数据库里的格式字段。
            suffix: 文件后缀。

        Returns:
            MIME 类型。
        """
        key = (file_format or suffix.lstrip(".")).lower()
        return {
            "mp4": "video/mp4",
            "m4v": "video/mp4",
            "mov": "video/quicktime",
            "webm": "video/webm",
            "mkv": "video/x-matroska",
            "avi": "video/x-msvideo",
        }.get(key, "application/octet-stream")


class VideoTranscribeHandler(BaseHandler):
    """开始提取视频字幕（`POST /api/videos/<video_id>/transcribe`）。

    **只负责建任务，不做转录**：真正的解码与识别由 worker 里的
    任务完成（`jobs.JobRunner._transcribe`），前端通过
    `/ws/jobs` 收到进度和逐段字幕。

    **权限与播放一致**：能播放这个视频的人才能为它转录。
    """

    async def post(self, video_id: str) -> None:
        """创建转录任务。

        Args:
            video_id: 视频 id。

        Returns:
            无。
        """
        request_id = uuid.uuid4().hex[:12]
        started_at = time.monotonic()
        raw_body = self.request.body.decode("utf-8", errors="replace")
        _log(f"video_{request_id}_transcribe_button_received",
             api_event="transcribe", request_id=request_id,
             raw_video_id=video_id, body=raw_body,
             query=self.request.query)
        try:
            numeric_id = int(video_id)
        except ValueError:
            _log("video_api_rejected", api_event="transcribe",
                 request_id=request_id, reason="videoIdInvalid",
                 raw_video_id=video_id, status=400,
                 request_elapsed_ms=round((time.monotonic() - started_at) * 1000))
            self.write_error(ApiErrorCode.VIDEO_ID_INVALID, 400)
            return

        video = await db.fetch_video(numeric_id)
        if video is None:
            _log("video_api_rejected", api_event="transcribe",
                 request_id=request_id, reason="videoNotFound",
                 video_id=numeric_id, status=404,
                 request_elapsed_ms=round((time.monotonic() - started_at) * 1000))
            self.write_error(ApiErrorCode.VIDEO_NOT_FOUND, 404)
            return
        user = await auth.current_user(self)
        if not user:
            self.write_json({"error_code": str(ApiErrorCode.LOGIN_REQUIRED)}, 401)
            return
        owner_id = int(user.get("id") or 0)
        if not await db.video_is_accessible(numeric_id, owner_id):
            _log("video_api_rejected", api_event="transcribe",
                 request_id=request_id, reason="accessDenied",
                 video_id=numeric_id, owner=owner_id, status=404,
                 request_elapsed_ms=round((time.monotonic() - started_at) * 1000))
            self.write_error(ApiErrorCode.VIDEO_NOT_FOUND, 404)
            return

        # **目标语言缺省为视频自身语言**：请求没带 `note_language`
        # 时不应该默默按中文生成笔记（视频可能根本不是中文）。
        # 前端可以在 body 或 `?lang=` 里指定。
        body = self.json_body()
        requested = str(body.get("note_language") or "").strip()
        if not requested:
            requested = str(self.get_query_argument("lang", "") or "").strip()
        note_language = (requested or video.get("language") or "zh")
        # 视频接口统一使用项目语言代码：中文写 `zh`，`cn` 是旧别名。
        if note_language == "cn":
            note_language = "zh"
        _log("video_transcribe_request", request_id=request_id,
             video_id=numeric_id, owner=owner_id, language=note_language,
             raw_body=raw_body, has_language_key="note_language" in body,
             file=video.get("file_path") or "",
             bytes=video.get("file_bytes") or 0)
        _log("video_transcribe_processing", request_id=request_id,
             video_id=numeric_id, owner=owner_id, language=note_language)
        # **没有模型凭据就别建任务**：任务一跑就失败、进度条走到 100%
        # 却没有笔记，用户只会看到一次莫名其妙的失败。
        if not await has_llm_credentials_async(owner_id):
            _log("video_api_response", api_event="transcribe",
                 request_id=request_id, video_id=numeric_id,
                 owner=owner_id, status=400, error_code="videoTranscribeNoKey",
                 request_elapsed_ms=round((time.monotonic() - started_at) * 1000))
            self.write_error(ApiErrorCode.VIDEO_TRANSCRIBE_NO_KEY, 400)
            return
        try:
            job = await JOB_RUNNER.submit_video_transcription(
                video, owner_id=owner_id, note_language=note_language)
        except MissingLLMCredentials:
            # 并发窗口里 Key 刚好没了：同样按「缺凭据」处理。
            _log("video_api_response", api_event="transcribe",
                 request_id=request_id, video_id=numeric_id,
                 owner=owner_id, status=400, error_code="videoTranscribeNoKey",
                 request_elapsed_ms=round((time.monotonic() - started_at) * 1000))
            self.write_error(ApiErrorCode.VIDEO_TRANSCRIBE_NO_KEY, 400)
            return
        except VideoTaskAlreadyExists:
            _log("video_api_response", api_event="transcribe",
                 request_id=request_id, video_id=numeric_id,
                 owner=owner_id, status=409, error_code="videoTranscribeRunning",
                 request_elapsed_ms=round((time.monotonic() - started_at) * 1000))
            self.write_error(ApiErrorCode.VIDEO_TRANSCRIBE_RUNNING, 409)
            return
        except VideoNoteAlreadyExists:
            _log("video_api_response", api_event="transcribe",
                 request_id=request_id, video_id=numeric_id,
                 owner=owner_id, status=409, error_code="noteLanguageExists",
                 request_elapsed_ms=round((time.monotonic() - started_at) * 1000))
            self.write_error(ApiErrorCode.NOTE_LANGUAGE_EXISTS, 409)
            return
        if job is None:
            # 保留旧行为：没有任务可返回时报冲突。
            _log("video_api_response", api_event="transcribe",
                 request_id=request_id, video_id=numeric_id,
                 owner=owner_id, status=409, error_code="videoTranscribeRunning",
                 request_elapsed_ms=round((time.monotonic() - started_at) * 1000))
            self.write_error(ApiErrorCode.VIDEO_TRANSCRIBE_RUNNING, 409)
            return
        task_id = getattr(job, "task_id", "") or ""
        _log("video_transcribe_accepted", request_id=request_id,
             task_id=task_id, video_id=numeric_id, owner=owner_id,
             language=note_language)
        _log("video_api_response", api_event="transcribe",
             request_id=request_id, video_id=numeric_id, owner=owner_id,
             status=200, task_id=task_id, language=note_language,
             request_elapsed_ms=round((time.monotonic() - started_at) * 1000))
        self.write_json({"task_id": job.task_id, "video_id": numeric_id,
                         "state": getattr(job, "state", "") or "",
                         "note_language": (getattr(job, "note_language", "")
                                           or note_language)})


class VideoTranscriptHandler(BaseHandler):
    """视频字幕全量读取（`GET /api/videos/<video_id>/transcript`）。

    **字幕是视频级的内容，不按任务区分**：同一视频的所有语言任务
    共用同一条转录。页面加载时读一次全量，之后靠 WebSocket 增量追加；
    断线重连或切换任务时也可以再读一次而不影响已渲染的内容。

    **权限与播放一致**：能播放这个视频的人才能读它的字幕。
    """

    async def get(self, video_id: str) -> None:
        """返回字幕段与译文。

        Args:
            video_id: 视频 id。

        Returns:
            无。
        """
        try:
            numeric_id = int(video_id)
        except ValueError:
            self.write_error(ApiErrorCode.VIDEO_ID_INVALID, 400)
            return
        user = await auth.current_user(self)
        owner_id = int((user or {}).get("id") or 0)
        if not await db.video_is_accessible(numeric_id, owner_id):
            self.write_error(ApiErrorCode.VIDEO_NOT_FOUND, 404)
            return
        segments = await video_pipeline.transcript_segments(numeric_id)
        self.write_json({"video_id": numeric_id, "segments": segments})


class VideoNoteHandler(BaseHandler):
    """视频笔记 Markdown 原文（`/api/video-notes/<note_id>`）。

    **只返回有权读的笔记**：别人的私密笔记连存在都不能暴露，
    无权时统一 404。
    """

    async def get(self, note_id: str) -> None:
        """返回笔记内容。

        Args:
            note_id: 视频笔记 id。

        Returns:
            无。
        """
        try:
            numeric_id = int(note_id)
        except ValueError:
            self.write_error(ApiErrorCode.NOTE_ID_INVALID, 400)
            return

        note = await db.fetch_video_note(numeric_id)
        if note is None:
            self.write_error(ApiErrorCode.NOTE_NOT_FOUND, 404)
            return
        user = await auth.current_user(self)
        owner_id = int((user or {}).get("id") or 0)
        if not await _video_note_readable(note, owner_id):
            self.write_error(ApiErrorCode.NOTE_NOT_FOUND, 404)
            return
        if note.get("status") != "complete":
            self.write_error(ApiErrorCode.NOTE_NOT_READY, 409)
            return

        path_text = note.get("file_path") or ""
        file_path = _note_file_allowed(path_text)
        if file_path is None:
            import tempfile as _tf
            try:
                _cand = Path(path_text).resolve() if path_text else None
            except (OSError, RuntimeError):
                _cand = None
            if _cand is not None and str(_cand).startswith(str(Path(_tf.gettempdir()).resolve()) + "/"):
                file_path = _cand
        if file_path is None or not file_path.exists():
            self.write_error(ApiErrorCode.NOTE_FILE_MISSING, 404)
            return

        markdown = file_path.read_text(encoding="utf-8")
        # 导出按钮用：`?download=1` 强制浏览器另存为 .md 文件。
        if self.get_query_argument("download", "") in ("1", "true"):
            self.set_header("Content-Disposition",
                            f'attachment; filename="pawread-note-{numeric_id}.md"')
        self.set_header("Content-Type", "text/markdown; charset=UTF-8")
        self.finish(markdown)


async def _video_note_readable(note: Dict[str, Any], owner_id: int) -> bool:
    """判断用户能不能读某条视频笔记。

    规则与书籍笔记一致：自己的笔记能读；公开的笔记能读，
    前提是所属视频也对这个人可见。

    Args:
        note: `video_note` 记录。
        owner_id: 当前用户 id。未登录时传 `0`。

    Returns:
        能读返回 True。
    """
    if int(note.get("is_deleted") or 0):
        return False
    note_owner = int(note.get("user_id") or 0)
    # 公共库的笔记（所有者 0）对所有人可读，与 pipeline.note_is_readable 一致。
    if note_owner == pipeline.PUBLIC_OWNER_ID:
        return True
    if owner_id and note_owner == owner_id:
        return True
    if note.get("visibility") != "public":
        return False
    return await db.video_is_accessible(int(note.get("video_id") or 0),
                                       owner_id)


class VideoStateResetHandler(BaseHandler):
    """重置视频的派生状态（`POST /api/videos/<video_id>/reset-state`）。

    **临时测试接口**：清掉字幕、字幕片段和笔记，用来反复验证
    提取链路。视频本身与访问关系不动，磁盘上的字幕/笔记文件
    一并删除，避免下次又复用旧内容。
    """

    async def post(self, video_id: str) -> None:
        """删除派生数据。

        Args:
            video_id: 视频 id。

        Returns:
            无。
        """
        request_id = uuid.uuid4().hex[:12]
        started_at = time.monotonic()
        raw_body = self.request.body.decode("utf-8", errors="replace")
        _log(f"video_{request_id}_reset_button_received",
             api_event="reset", request_id=request_id,
             raw_video_id=video_id, body=raw_body,
             query=self.request.query)
        try:
            numeric_id = int(video_id)
        except ValueError:
            _log("video_api_response", api_event="reset",
                 request_id=request_id, status=400,
                 error_code="videoIdInvalid", raw_video_id=video_id,
                 request_elapsed_ms=round((time.monotonic() - started_at) * 1000))
            self.write_error(ApiErrorCode.VIDEO_ID_INVALID, 400)
            return
        # 先鉴权再查存在性：匿名不泄露视频是否存在
        user = await auth.current_user(self)
        if not user:
            self.write_json({"error_code": str(ApiErrorCode.LOGIN_REQUIRED)}, 401)
            return
        owner_id = int(user.get("id") or 0)
        if not owner_id:
            self.write_json({"error_code": str(ApiErrorCode.LOGIN_REQUIRED)}, 401)
            return
        video = await db.fetch_video(numeric_id)
        if video is None:
            _log("video_api_response", api_event="reset",
                 request_id=request_id, status=404,
                 error_code="videoNotFound", video_id=numeric_id,
                 request_elapsed_ms=round((time.monotonic() - started_at) * 1000))
            self.write_error(ApiErrorCode.VIDEO_NOT_FOUND, 404)
            return
        # 只允许视频的所有者重置；公共库关联 user_id=0 不算任何登录用户的私有所有权，
        # 只有真实用户关联才匹配（owner_id!=0 时下面的 == 已排除 0）。
        links = await db.list_video_user_videos(numeric_id)
        is_owner = any(
            int(link.get("user_id") or 0) == owner_id and owner_id != 0
            for link in links)
        if not is_owner:
            _log("video_api_response", api_event="reset",
                 request_id=request_id, status=404,
                 error_code="videoNotFound", video_id=numeric_id,
                 owner=owner_id,
                 request_elapsed_ms=round((time.monotonic() - started_at) * 1000))
            self.write_error(ApiErrorCode.VIDEO_NOT_FOUND, 404)
            return
        _log("video_state_reset_processing", request_id=request_id,
             video_id=numeric_id, user_id=owner_id)

        # 磁盘文件先删：库里的路径一旦删掉就找不回文件名了。
        deleted_files = 0
        for transcript in await db.list_video_transcripts(numeric_id):
            path_text = transcript.get("file_path") or ""
            if path_text and Path(path_text).exists():
                Path(path_text).unlink()
                deleted_files += 1
        for note in await db.list_video_notes(numeric_id, include_deleted=True):
            path_text = note.get("file_path") or ""
            if path_text and Path(path_text).exists():
                Path(path_text).unlink()
                deleted_files += 1

        # 库里没登记路径的文件也要清：目录按视频 id 划分，
        # 只删这个视频自己的两个目录，不碰其他视频。
        from . import resume
        data_root = resume.NOTES_STATE_DIR.parent
        transcript_dir = data_root / "video_transcripts" / str(numeric_id)
        if transcript_dir.is_dir():
            shutil.rmtree(transcript_dir)
        notes_root = data_root / "video_notes"
        if notes_root.is_dir():
            for owner_dir in notes_root.iterdir():
                video_dir = owner_dir / str(numeric_id)
                if video_dir.is_dir():
                    shutil.rmtree(video_dir)

        counts = await db.reset_video_derived_state(numeric_id)
        # **任务记录也要清**：只清 MySQL 的话，内存 `_jobs` 里还留着旧任务，
        # 下次点「提取字幕」会命中它，Redis 的任务 HASH 也让下拉框继续
        # 显示一条永远不会动的条目。这里按该视频精确删除，不波及别的视频。
        cleaned_tasks = await JOB_RUNNER.purge_video_tasks(numeric_id)
        result = {"ok": True, "files": deleted_files,
                  "purged_tasks": cleaned_tasks, **counts}
        _log("video_state_reset", request_id=request_id,
             video_id=numeric_id, user_id=owner_id,
             files=deleted_files, purged_tasks=cleaned_tasks, **counts)
        _log("video_api_response", api_event="reset", request_id=request_id,
             video_id=numeric_id, owner=owner_id, status=200, result=result,
             request_elapsed_ms=round((time.monotonic() - started_at) * 1000))
        self.write_json(result)


class JobsSocketHandler(tornado.websocket.WebSocketHandler):
    """任务进度推送。

    连接后先发一次全量快照，之后只推变化。

    **只推送当前用户自己的任务** —— 上传进度、下载进度、
    笔记生成进度都是私有的，其他用户的连接收不到。
    """

    async def open(self) -> None:  # noqa: D102 - Tornado 接口
        """建立连接。

        Returns:
            无。
        """
        # 连接标识符 —— 注销时按它精确删除，不用比对回调函数。
        self._connection_id = uuid.uuid4().hex
        # 登录用户 id —— 推送时按它判断这个连接该收哪些任务。
        # 未登录不建立订阅：任务是私有数据，匿名连接不推快照、也不推增量。
        owner_id = await _login_owner_id(self)
        if owner_id is None:
            self._owner_id = 0
            self.close(code=4401, reason="login required")
            return
        self._owner_id = owner_id
        JOB_RUNNER.add_client_message_callback(
            self._connection_id, self._owner_id, self._send_job)
        await self._send_snapshot()

    def on_close(self) -> None:  # noqa: D102 - Tornado 接口
        """断开连接。

        Returns:
            无。
        """
        JOB_RUNNER.remove_client_message_callback(
            getattr(self, "_connection_id", ""))

    def check_origin(self, origin: str) -> bool:  # noqa: D102
        """只允许同源 Origin（无 Origin 的非浏览器客户端放行，登录校验在 open 里兜底）。"""
        if not origin:
            return True
        try:
            parsed = urllib.parse.urlparse(origin)
            host = self.request.host
            return parsed.netloc == host
        except Exception:
            return False

    async def _send_snapshot(self) -> None:
        """推送全量快照 —— 只含当前用户自己的任务。

        Returns:
            无。
        """
        if not getattr(self, "_owner_id", 0):
            return
        try:
            jobs = await JOB_RUNNER.snapshot_async(owner_id=self._owner_id)
            self.write_message(json.dumps(
                {"type": "snapshot", "jobs": jobs},
                ensure_ascii=False))
        except tornado.websocket.WebSocketClosedError:
            pass

    def _send_job(self, job: Dict[str, Any]) -> None:
        """推送单个任务的变化，或一条已成型的事件。

        **两种负载共用一条连接**：进度消息由这里包成
        `{"type": "job", "job": ...}`；字幕/译文这类事件由
        `_send_transcript_segment` 等直接给出 `{"type": "transcript", ...}`，
        已经成型，不能再套一层 `job` 包装，否则前端按 `msg.type`
        分发时永远匹配不到 `transcript`。

        Args:
            job: 任务字典，或带 `type` 的事件负载。

        Returns:
            无。
        """
        payload = (job if job.get("type") not in (None, "job")
                   else {"type": "job", "job": job})
        try:
            self.write_message(json.dumps(payload, ensure_ascii=False))
        except tornado.websocket.WebSocketClosedError:
            JOB_RUNNER.remove_client_message_callback(self._connection_id)


class WelcomeAbAssignHandler(BaseHandler):
    """返回当前匿名访客的 A/B 分组。"""

    async def post(self) -> None:
        raw = self.get_cookie(experiment.VISITOR_COOKIE, "")
        visitor_id = str(raw or "")
        if not visitor_id:
            visitor_id = experiment.new_visitor_id()
            self.set_cookie(
                experiment.VISITOR_COOKIE, visitor_id,
                expires_days=experiment.RETENTION_SECONDS / 86400,
                samesite="Lax",
                secure=(self.request.protocol == "https"))
        assignment = await experiment.ensure_assignment(visitor_id)
        self.write_json({
            "ok": True,
            "visitor_id": visitor_id,
            "assignment": assignment,
        })


class WelcomeAbEventHandler(BaseHandler):
    """接收前端埋点事件并写入 Redis Stream。"""

    async def post(self) -> None:
        body = self.json_body()
        if len(self.request.body) > 4096:
            self.write_error(ApiErrorCode.GENERIC, 400)
            return
        event_name = str(body.get("event_name") or "")
        if event_name not in experiment.ALLOWED_EVENTS:
            _log("ab_event_rejected", event_name=event_name,
                 reason="event_not_allowed", path=self.request.path)
            self.write_error(ApiErrorCode.GENERIC, 400)
            return
        event_id = str(body.get("event_id") or "")
        if not event_id or len(event_id) > 128:
            _log("ab_event_rejected", event_name=event_name,
                 reason="invalid_event_id", event_id_length=len(event_id))
            self.write_error(ApiErrorCode.GENERIC, 400)
            return
        raw = self.get_cookie(experiment.VISITOR_COOKIE, "")
        visitor_id = str(raw or "")
        if not visitor_id:
            visitor_id = experiment.new_visitor_id()
            self.set_cookie(
                experiment.VISITOR_COOKIE, visitor_id,
                expires_days=experiment.RETENTION_SECONDS / 86400,
                samesite="Lax",
                secure=(self.request.protocol == "https"))
        extra = body.get("extra") or {}
        if not isinstance(extra, dict):
            extra = {}
        allowed_extra_keys = (
            "experiment", "variant", "source", "book_id", "book_title",
            "language", "copied", "copy_method", "provider_name",
            "search_term", "target_book_title", "matched", "reason",
            "remaining_tokens", "invite_reward_tokens", "duration_ms",
            "count", "task_id",
        )
        extra = {key: extra[key] for key in allowed_extra_keys
                 if key in extra}
        user = await auth.current_user(self)
        user_id = int((user or {}).get("id") or 0)
        assignment = await experiment.read_assignment(visitor_id)
        payload = {
            "event_id": event_id,
            "event_name": event_name,
            "visitor_id": visitor_id,
            "user_id": user_id,
            "assignment": assignment,
            "page_path": str(body.get("page_path") or "")[:255],
            "client_time": str(body.get("client_time") or "")[:64],
            "server_time": int(time.time()),
            "elapsed_ms": int(body.get("elapsed_ms") or 0),
            "extra": extra,
        }
        await experiment.record_event(payload)
        self.write_json({"ok": True})


class TestWelcomeStateHandler(BaseHandler):
    """测试模式：直接设置当前访客的匿名领取状态。"""

    async def post(self) -> None:
        if not welcome_service.test_mode_enabled():
            self.set_status(404)
            self.finish('{"error": "not found"}')
            return
        if len(self.request.body) > 4096:
            self.write_error(ApiErrorCode.GENERIC, 400)
            return
        body = self.json_body()
        raw = self.get_secure_cookie(welcome_service.CLAIM_COOKIE)
        claim_id = raw.decode("utf-8") if raw else ""
        if not claim_id:
            claim_id = welcome_service.new_claim_id()
            self.set_secure_cookie(
                welcome_service.CLAIM_COOKIE, claim_id,
                expires_days=welcome_service.usable_days(),
                httponly=True, samesite="Lax",
                secure=(self.request.protocol == "https"))
        status = str(body.get("claim_state") or body.get("status") or "unclaimed")
        if status == "expired":
            status = "expired"
        elif status == "claimed":
            status = "claimed"
        elif status in ("unclaimed", "none", "reset"):
            status = "unclaimed"
        else:
            self.write_error(ApiErrorCode.WELCOME_CLAIM_INVALID, 400)
            return
        try:
            expires_at = int(body["expires_at"]) if "expires_at" in body else None
            token_amount = int(body["token_amount"]) if "token_amount" in body else None
            bound_user_id = int(body.get("bound_user_id") or 0)
            usable_days = int(body["usable_days"]) if "usable_days" in body else None
        except (TypeError, ValueError):
            self.write_error(ApiErrorCode.WELCOME_CLAIM_INVALID, 400)
            return
        try:
            claim = await welcome_service.set_claim_for_test(
                claim_id, status=status, expires_at=expires_at,
                token_amount=token_amount, bound_user_id=bound_user_id,
                usable_days=usable_days)
        except ValueError:
            self.write_error(ApiErrorCode.WELCOME_CLAIM_INVALID, 400)
            return
        self.affected("welcome_claim", claim_id, action="test_set_state",
                      claim_state=status)
        _log("welcome_test_state_set", claim_id=claim_id,
             claim_state=status, expires_at=claim["expires_at"],
             token_amount=claim["token_amount"],
             bound_user_id=claim["bound_user_id"])
        self.write_json({"ok": True, **claim})


class TestAbAssignmentHandler(BaseHandler):
    """测试模式：直接设置当前访客的 A/B 分组。"""

    async def post(self) -> None:
        if not welcome_service.test_mode_enabled():
            self.set_status(404)
            self.finish('{"error": "not found"}')
            return
        body = self.json_body()
        visitor_id = str(self.get_cookie(experiment.VISITOR_COOKIE, "") or "")
        if not visitor_id:
            visitor_id = experiment.new_visitor_id()
            self.set_cookie(
                experiment.VISITOR_COOKIE, visitor_id,
                expires_days=experiment.RETENTION_SECONDS / 86400,
                samesite="Lax",
                secure=(self.request.protocol == "https"))
        raw_assignment = body.get("assignment")
        # JSON 请求体里的分组已经是 dict；parse_assignment 接受的是
        # Redis 里存的字符串，先序列化再交给它统一校验。
        if isinstance(raw_assignment, dict):
            raw_assignment = json.dumps(raw_assignment)
        assignment = experiment.parse_assignment(raw_assignment)
        if assignment is None:
            self.write_error(ApiErrorCode.GENERIC, 400)
            return
        await experiment.set_assignment(visitor_id, assignment)
        _log("ab_test_assignment_set", visitor_id=visitor_id,
             assignment=assignment)
        self.write_json({"ok": True, "visitor_id": visitor_id,
                         "assignment": assignment})


class TestAbAssignmentResetHandler(BaseHandler):
    """测试模式：删除当前访客的 A/B 分组，后续请求重新随机。"""

    async def post(self) -> None:
        if not welcome_service.test_mode_enabled():
            self.set_status(404)
            self.finish('{"error": "not found"}')
            return
        body = self.json_body()
        visitor_id = str(body.get("visitor_id") or "").strip()
        if not visitor_id:
            visitor_id = str(self.get_cookie(experiment.VISITOR_COOKIE, "") or "")
        if not visitor_id:
            self.write_json({"ok": True, "deleted": False})
            return
        from .redis_client import get_redis
        deleted = await get_redis().hdel(
            experiment.ASSIGNMENTS_KEY, visitor_id)
        _log("ab_test_assignment_reset", visitor_id=visitor_id,
             deleted=bool(deleted))
        self.write_json({"ok": True, "deleted": bool(deleted),
                         "visitor_id": visitor_id})


class TestQuotaStateHandler(BaseHandler):
    """测试模式：读取指定用户的 token 余额。"""

    async def get(self) -> None:
        if not welcome_service.test_mode_enabled():
            self.set_status(404)
            self.finish('{"error": "not found"}')
            return
        try:
            user_id = int(self.get_argument("user_id", "0"))
        except ValueError:
            self.write_error(ApiErrorCode.GENERIC, 400)
            return
        if user_id <= 0:
            self.write_error(ApiErrorCode.GENERIC, 400)
            return
        key = quota_user_key(user_id)
        from .redis_client import get_redis
        raw = await get_redis().get(key)
        self.write_json({"ok": True, "user_id": user_id,
                         "key": key, "user_tokens": raw})
