"""下载与读书的任务调度。

**为什么要有调度器**：抓取要走住宅代理，读书要调 LLM，
两边的并发都有上限。调度器把「同时能开几个」这件事显式化，
而不是散落在各处。

**并发度是显式的**：多个 worker 协程从同一个内部队列取任务，
开的数量由 `PAWREAD_WORKERS` 决定（缺省 2）。一个 worker 在处理
一本书时，另一个能接着取下一本 —— 队列里第 N 个任务的等待时间
取决于同时在跑几本，而不是前面排了几本。

**同一本书串行**：落库与写笔记文件这一段按「所有者 + 归一书名」
加锁，同一本书不会被两个 worker 同时处理。不同的书完全并行。

**任务状态全在 Redis**（`pawread/web/task_state.py`）——
发起人、创建时间、阶段、状态、进度、错误是一个整体，不拆到两处。

**状态机**（每本书独立推进，两个阶段各一条独立进度条）：

```
阶段一 acquire —— 获取资源
  pending → searching → downloading → verifying → verified
                                      ↘ unavailable / failed

阶段二 note —— 生成笔记
  noting → noted
```

**实时推送**：状态变化通过 `on_change` 回调广播给 WebSocket 连接。

**落库**：任务完成后把结果写进 MySQL 的
`book` → `book_version` → `note` 三层表。

**上游**：`pawread/web/api.py`。
**下游**：Redis 的 `pawread:task:*` 键、MySQL 的三张表。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .. import logging_util as _logging_util
from ..env import get_int, get_str, load_env
from ..logging_util import log as _log
from . import (db, pipeline, redis_client, storage, task_state,
               transcript_store)
from .quota import tokens_to_micro_cny
from .state import ROOT

#: 书籍文件目录。
BOOKS_DIR = ROOT / "books"

#: 笔记目录。
NOTES_DIR = ROOT / "notes"

#: 单次提交的最大书数。
MAX_BATCH = 100

#: 用户可选的笔记详细程度 → 生成笔记的提示词版本。
NOTE_DEPTH_PROMPTS = {
    "key": "generate_note",
    "full": "generate_note_full",
}
DEFAULT_NOTE_DEPTH = "key"


def normalize_note_depth(raw: Any) -> str:
    """把前端传来的笔记详细程度收敛到受支持的值。

    非法值一律回退到 `key`，避免用户请求落到未经验证的提示词。
    """
    value = str(raw or "").strip().lower()
    return value if value in NOTE_DEPTH_PROMPTS else DEFAULT_NOTE_DEPTH


def note_depth_prompt(note_depth: Any) -> str:
    """取笔记详细程度对应的生成提示词版本。"""
    return NOTE_DEPTH_PROMPTS[normalize_note_depth(note_depth)]


def note_prompt_file(prompt_version: str) -> str:
    """返回提示词的仓库相对路径，供日志核查。"""
    return f"pawread/prompts/reader/{prompt_version}.txt"


# ★ 日志的实现搬到了 `pawread/logging_util.py` ——
# ★ `reader.py` 与 `llm.py` 也要写日志，而它们不能导入 `jobs`
# ★ （`jobs` 已经导入 `reader`，会成环）。
#
# ★ 下面这两个函数是委托 —— 既有代码与测试按 `jobs._log` 调用，
# ★ 保留它们就不用改一处处调用点。
def _log_file_handle():
    """取日志文件句柄（惰性创建）。

    **委托给 `logging_util`** —— 句柄只应有一份，
    否则两个模块各开一个文件，写进去的顺序会乱。

    Returns:
        文件对象；打不开时返回 None。
    """
    return _logging_util._log_file_handle()


def _log(event: str, task_id: str = "", **fields: Any) -> None:
    """写一条任务日志。

    **委托给 `logging_util.log`** —— 那里有时间戳与耗时计算。

    Args:
        event: 事件名。
        task_id: 任务 id。
        **fields: 补充字段。

    Returns:
        无。
    """
    _logging_util.log(event, task_id, **fields)


def _read_optional_int(raw: Any) -> Optional[int]:
    """把 Redis 里读回来的值转成整数，缺失时保持缺失。

    **为什么要区分「0」和「没有」** —— 前端 `stage1Percent()` 的兜底是：

    ```javascript
    if (typeof job.stage1_progress === 'number') return job.stage1_progress;
    if (ACQUIRE_DONE_STATES.indexOf(job.state) >= 0) return 100;
    ```

    早期完成的任务没有 `stage1_progress` 这个字段。
    把它当 0 处理的话，阶段一明明 100% 完成的书会显示 0%。

    Args:
        raw: 原始值（字符串或整数）。

    Returns:
        整数；字段缺失或转换不了时返回 `None`。
    """
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _parse_detail_params(raw: Any) -> Dict[str, Any]:
    """把 Redis 里存的插值参数解析回字典。

    Redis 的 HASH 里所有值都是字符串 —— 参数以 JSON 串存，
    读回来要解一次。

    Args:
        raw: 原始值（JSON 串或已是字典）。

    Returns:
        参数字典；解析不了时返回空字典。
    """
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _optional_int(value: Any) -> Optional[int]:
    """把 Redis 里读到的值转成整数，没有值时返回 None。

    **Redis 的 HASH 里所有值都是字符串** —— `book_id` 这类
    可空字段空的时候是空字符串，不是 None。

    Args:
        value: 原始值。

    Returns:
        整数；没有有效值时返回 None。
    """
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def llm_tier() -> str:
    """取 LLM 档位。

    **默认 `standard`** —— `test` 档的第一个模型 `qwen-flash` 额度已用尽
    （实测 2026-12-05），默认用它等于每次都先撞一次 403 再降档。

    环境变量 `PAWREAD_LLM_TIER` 可以覆盖。

    Returns:
        档位名。
    """
    return get_str("PAWREAD_LLM_TIER", "standard") or "standard"


#: 没有可用 LLM 凭据时抛出。接口层把它转成 400 + 错误码，
#: 而不是建一个注定失败的任务。
class MissingLLMCredentials(Exception):
    """平台和用户都没有配置模型 API Key。"""


class VideoTaskAlreadyExists(Exception):
    """当前用户同视频同语言已有未终结任务。

    接口层返回明确的冲突错误码；不返回旧任务 id、不自动继续、
    不自动切换下拉框。
    """


class VideoNoteAlreadyExists(Exception):
    """同视频同语言已有可读笔记。

    别人的公开笔记与自己的笔记都算：重复生成只会覆盖同一份笔记。
    """


async def has_llm_credentials_async(owner_id: int = 0) -> bool:
    """判断当前有没有可用的 LLM 凭据（含用户自带的 Key）。

    Args:
        owner_id: 用户 id。0 表示未登录（只能用平台 Key）。

    Returns:
        有可用凭据返回 True。
    """
    # 先补齐环境变量：server 启动时可能没带 Key，
    # 但 config/env.local 里可能有。与 LLM 客户端的懒加载一致。
    load_env()
    if get_str("DASHSCOPE_API_KEY", ""):
        return True
    if not owner_id:
        return False
    try:
        from . import user_llm
        config = await user_llm.load_config(owner_id)
        return bool(user_llm.has_own_key(config))
    except Exception:              # noqa: BLE001 - 读配置失败按没有处理
        return False


#: worker 协程数量的缺省值 —— 同时处理几本书。

#: 字幕检查点写 MySQL 的阈值：攒够这么多段就更新一次进度。
SEGMENT_FLUSH_COUNT = 20

#: 字幕检查点的时间上限（秒）：不到阈值也要定期写，
#: 否则慢速视频的进度会长时间停在旧值。
SEGMENT_FLUSH_SECONDS = 2.0
#:
#: **16** —— 这是「书级」并发度，与另外两个闸门独立：
#:
#: | 闸门 | 管什么 | 缺省 |
#: |---|---|---|
#: | 书级 worker 数 | 同时处理几本书 | 16 |
#: | 块级并发 `PAWREAD_CHUNKS` | 一本书内几块并行 | 8 |
#: | 全局 LLM 闸门 | 总共几个请求在飞 | 96 |
#:
#: **16 × 8 = 128 个潜在请求，全局闸门放行 96 个** ——
#: 真正的闸门是全局那个。
#:
#: **为什么书级能开到 16** —— 实测（2026-12-07）：
#: `standard` 档有 17 个可用模型，每个 1M token 额度，
#: 合计 17M；`pick()` 轮转挑选，每个模型分摊 1/17 的流量。
#: 加上其它档位，池里一共 81 个实测可用模型。
#: **模型额度不再是瓶颈。**
#:
#: 书级并发的实际约束是 DB 连接池与代理，不是 LLM。
DEFAULT_WORKERS = 16

#: 下载与校验用的线程池大小。
#:
#: **24** —— 下载是阻塞 IO（`requests` + 文件写入），
#: 必须占住一个线程。16 本书并发 = 16 个下载线程 + 校验线程，
#: 24 够用。**这个池是显式建的**，不再用 `asyncio.to_thread`
#: 的默认池 —— 默认池的 `max_workers = min(32, cpu+4)`
#: 会把 LLM 的等待也算进去，抢走并发额度。
DEFAULT_IO_THREADS = 24

#: 字幕提取（ASR）的线程数。
#:
#: **只有字幕提取被单独限到 2**，其余任务并发仍是 `PAWREAD_WORKERS`
#: （缺省 16）。原因：Whisper 推理是 CPU 密集的，一个模型实例被
#: 太多线程同时调用只会互相抢核，整体更慢；音轨解码还会并发写几百 MB
#: 的临时 WAV，同时开太多路会打满磁盘。2 路在 CPU 上通常就是饱和点。
#:
#: 内嵌字幕的 demux 也走这个池 —— 它虽然很轻，但同样是阻塞调用，
#: 不能留在事件循环里跑。
DEFAULT_ASR_THREADS = 2


def worker_count() -> int:
    """取 worker 协程的数量 —— 同时处理几本书。

    **这是书级并发度的唯一开关** —— 开几个就有几本书同时处理。

    环境变量 `PAWREAD_WORKERS` 可以覆盖，缺省 16。
    小于 1 的值按 1 处理 —— 队列必须至少有一个消费者，
    否则任务会永远停在 pending。

    Returns:
        worker 数量，至少为 1。
    """
    raw = get_int("PAWREAD_WORKERS", DEFAULT_WORKERS)
    return max(1, raw)


def asr_thread_count() -> int:
    """取字幕提取线程池的大小。

    **只有字幕提取用它**：Whisper 推理与音轨解码是 CPU/磁盘密集的，
    并发太高只会互相抢资源。环境变量 `PAWREAD_ASR_THREADS` 覆盖，
    缺省 2。小于 1 按 1 处理。

    Returns:
        线程数，至少为 1。
    """
    return max(1, get_int("PAWREAD_ASR_THREADS", DEFAULT_ASR_THREADS))


def io_thread_count() -> int:
    """取下载/校验线程池的大小。

    **与 LLM 无关** —— LLM 已经改成异步 HTTP，不再占线程。

    环境变量 `PAWREAD_IO_THREADS` 可以覆盖，缺省 24。
    小于 1 的值按 1 处理。

    Returns:
        线程数，至少为 1。
    """
    return max(1, get_int("PAWREAD_IO_THREADS", DEFAULT_IO_THREADS))


class Job:
    """一本书的处理任务。

    **这是内存里的运行时副本**。任务的权威状态在 Redis ——
    这里只保留 worker 推进时需要的字段。

    **资源信息（`file`、`source`、`source_url`、`bytes`、`license`）
    不在这里** —— 它们在 Redis 的 `pawread:task:{task_id}` HASH 里，
    由 `task_state` 读写。worker 线程（下载、校验）写，
    事件循环线程（落库、推送）读。

    字段:
        task_id: 任务 id。
        owner_id: 发起者 id（公共任务为 0）。
        submitted_by: 实际提交人 id；0 时退回 owner_id。
        title: 原书名。
        author: 作者。
        note_language: 笔记输出语言。
        note_depth: 笔记详细程度，`key` 或 `full`。
        visibility: 可见性。
        state: 当前状态。
        detail: 状态说明（失败原因等）。
        error: 异常信息。
        book_id: MySQL `book.id`。
        version_id: MySQL `book_version.id`。
        note_id: MySQL `note.id`。
        upload_filename: 上传路径用的原始文件名。
        upload_bytes: 上传路径用的文件字节数。
        origin: 任务来源 —— `upload`（用户上传）或 `search`（按书名检索）。
    """

    def __init__(self, task_id: str, title: str, owner_id: int = 0,
                 author: str = "", note_language: str = "zh",
                 visibility: str = "private",
                 origin: str = task_state.ORIGIN_SEARCH,
                 submitted_by: int = 0,
                 note_depth: str = DEFAULT_NOTE_DEPTH) -> None:
        self.task_id = task_id
        self.owner_id = owner_id
        self.submitted_by = int(submitted_by or owner_id or 0)
        self.title = title
        self.note_language = ("zh" if str(note_language).lower() == "cn"
                              else note_language)
        self.note_depth = normalize_note_depth(note_depth)
        self.author = author
        self.visibility = visibility
        # ★ 任务来源 —— 决定走上传路径还是检索路径。
        # ★ 它必须跟着任务活过重启（存在 Redis 的任务 HASH 里），
        # ★ 否则上传的任务会在恢复后掉进检索路径。
        self.origin = origin
        self.state = task_state.STATE_PENDING
        self.detail = ""
        self.error = ""
        # 说明文字的翻译键与参数。
        # **后端不写死中文文案** —— 它给出「键 + 参数」，
        # 前端按当前界面语言渲染。`detail` 保留中文原文，
        # 是给日志与不支持翻译的调用方兜底用的。
        self.detail_key = ""
        self.detail_params: Dict[str, Any] = {}
        self.progress = 0
        # 两个阶段各自的进度与说明。
        # **不能共用 `progress` 与 `detail`** —— 阶段二跑到 30% 时，
        # 阶段一早已 100%；共用会让卡片上两条进度条显示同一个数字，
        # 两段说明文字也会一模一样。
        # ★ 初始是 `None`（字段缺失），不是 0 ——
        # ★ 「阶段一还没开始」与「阶段一进度是 0」在展示上不同：
        # ★ 前端靠字段缺失 + 状态来判断阶段一是否已完成。
        self.stage1_progress: Optional[int] = None
        self.stage2_progress: Optional[int] = None
        #: 字幕提取阶段的进度（视频任务专有）。
        #: **不能和 `stage2_progress` 共用**：提取字幕与生成笔记是
        #: 先后独立跑完的两个阶段，共用一个字段会让笔记阶段把字幕
        #: 阶段的数字覆盖掉，前端两条进度条显示同一个值。
        #: 它与 `task_state.STAGE_TRANSCRIBE` 的 Redis 键对应。
        self.stage3_progress: Optional[int] = None
        self.stage1_detail = ""
        self.stage2_detail = ""
        self.stage3_detail = ""
        # 各阶段各自的翻译键与参数。
        self.stage1_detail_key = ""
        self.stage1_detail_params: Dict[str, Any] = {}
        self.stage2_detail_key = ""
        self.stage2_detail_params: Dict[str, Any] = {}
        self.stage3_detail_key = ""
        self.stage3_detail_params: Dict[str, Any] = {}
        #: 视频任务绑定的 `video.id` / `video_note.id`。
        #: 书籍任务两者都是 `None`。
        self.video_id: Optional[int] = None
        self.video_note_id: Optional[int] = None
        #: 字幕源语言（视频音轨/字幕流语言），不是笔记目标语言。
        #: 字幕进度按「视频 + 该语言」共享，检查点与镜像都用它定位同一行、
        #: 同一个 Redis 进度键；笔记语言不同也读同一份。
        self.transcript_language: str = ""
        #: 建任务时命中的已有任务：`""` 表示新建，
        #: `"running"` 表示同语言已有任务在跑，
        #: `"resumable"` 表示同语言有暂停/中断的任务等待用户手动继续。
        #: 接口把它带回前端，让用户知道点按钮之后到底发生了什么。
        self.submit_reused = ""
        self.book_id: Optional[int] = None
        self.version_id: Optional[int] = None
        self.note_id: Optional[int] = None
        #: 阅读页用的标识。
        #: **中文书名 slug 出来是空串** —— `slugify` 遇到中文会
        #: 全部丢掉。所以用 MySQL 的 `book.id` 兜底。
        self.book_slug = ""
        self.upload_filename = ""
        self.upload_bytes = 0
        self.created_at = time.time()

    def get_overall_progress(self) -> int:
        """计算跨阶段连续的综合进度（0–100）。

        下拉框与任务列表显示这个值，不直接显示某一段的阶段进度：
        阶段条各自从 0 走到 100，但阶段切换时综合进度不归零。

        视频任务权重：上传（stage1）0–5、提取字幕（stage3）5–60、
        生成笔记（stage2）60–99，完成为 100（阶段边界连续）。书籍任务：
        获取资源（stage1）0–40、生成笔记（stage2）40–99。
        字幕未完成时 stage3 决定进度；stage3 已到 100 后按笔记进度走。

        Returns:
            综合进度百分比。
        """
        if self.state == task_state.STATE_NOTED:
            return 100
        stage2 = self.stage2_progress or 0
        if getattr(self, "video_id", None):
            stage3 = self.stage3_progress
            noting = (self.state == task_state.STATE_NOTING
                      or stage2 > 0
                      or (stage3 or 0) >= 100)
            if noting and stage3 is not None:
                return min(99, 60 + int(39 * stage2 / 100))
            if stage3 is not None:
                return min(59, 5 + int(55 * stage3 / 100))
            return min(5, int((self.stage1_progress or 0) * 5 / 100))
        # 书籍任务：stage1 获取资源，stage2 生成笔记。
        if self.state == task_state.STATE_NOTING or stage2 > 0 \
                or (self.stage2_progress is not None
                    and (self.stage1_progress or 0) >= 100):
            return min(99, 40 + int(59 * stage2 / 100))
        base = self.stage1_progress
        if base is None:
            base = self.progress or 0
        return min(40, int(base * 40 / 100))

    def to_dict(self, resource: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """转为可 JSON 序列化的字典。

        Args:
            resource: 资源信息（`file`、`source`、`source_url`、
                `bytes`、`license`），从 Redis 读出来。
                `None` 表示没有资源信息。

        Returns:
            任务字典。
        """
        resource = resource or {}
        return {
            "task_id": self.task_id,
            "owner_id": self.owner_id,
            "submitted_by": self.submitted_by,
            "title": self.title,
            "author": self.author,
            "note_language": self.note_language,
            "note_depth": self.note_depth,
            "visibility": self.visibility,
            "state": self.state,
            "detail": self.detail,
            "detail_key": self.detail_key,
            "detail_params": self.detail_params,
            "error": self.error,
            "progress": self.progress,
            # 下拉框显示的综合进度：由各阶段进度按权重组合，
            # 跨阶段连续、单调不回退（见 get_overall_progress）。
            "overall_progress": self.get_overall_progress(),
            # ★ 阶段进度可能是 `None` ——
            # ★ 「字段缺失」与「进度是 0」是两回事。
            # ★ 前端靠这个区分：字段缺失 + 状态已完成阶段一 → 显示 100%。
            "stage1_progress": self.stage1_progress,
            "stage2_progress": self.stage2_progress,
            # 字幕提取阶段。视频任务才用，书籍任务保持 None。
            "stage3_progress": self.stage3_progress,
            "stage1_detail": self.stage1_detail,
            "stage2_detail": self.stage2_detail,
            "stage3_detail": self.stage3_detail,
            "stage1_detail_key": self.stage1_detail_key,
            "stage1_detail_params": self.stage1_detail_params,
            "stage2_detail_key": self.stage2_detail_key,
            "stage2_detail_params": self.stage2_detail_params,
            "stage3_detail_key": self.stage3_detail_key,
            "stage3_detail_params": self.stage3_detail_params,
            # 视频任务的身份。前端据此判断这条任务是不是当前页面的视频。
            "video_id": self.video_id,
            "video_note_id": self.video_note_id,
            "source": resource.get("source", ""),
            "source_url": resource.get("source_url", ""),
            "license": resource.get("license", ""),
            "bytes": int(resource.get("bytes", 0) or 0),
            "book_id": self.book_id,
            "version_id": self.version_id,
            "note_id": self.note_id,
            "book_slug": self.book_slug,
            "upload_filename": self.upload_filename,
            "upload_bytes": self.upload_bytes,
            "origin": self.origin,
            "created_at": self.created_at,
        }



def _job_visible_to(job: "Job", owner_id: Optional[int]) -> bool:
    """登录用户能否看到/操作该任务：认 submitted_by，旧数据退回 owner_id。"""
    submitted = int(getattr(job, "submitted_by", 0) or 0)
    if not owner_id:
        # owner_id=0 是内部快照的旧口径：只含真正的公共任务（无提交人）。
        return int(owner_id or 0) == 0 and int(job.owner_id or 0) == 0 and not submitted
    if submitted:
        return submitted == int(owner_id)
    return int(job.owner_id or 0) == int(owner_id)


class JobRunner:
    """任务调度器。

    **它是主动的调度器，不是被动的队列容器** —— `start()` 拉起一组
    worker 协程，worker 从内部的任务队列取任务推进到终态。
    （命名不叫 `QUEUE`，是为了不和 `asyncio.Queue` 这类第三方库的
    实际导入名撞车 —— 将来引第三方队列库时不会有歧义。）

    **多个 worker 协程并行消费同一个队列** —— 每个 worker 取到一个
    任务就推进到终态，取完再去取下一个。队列里第 N 个任务的等待
    时间因此取决于「同时在跑几本」，而不是「前面还有几本」。

    **并发度来自 `PAWREAD_WORKERS`** —— 缺省 2。

    **同一本书不会被两个 worker 同时处理** —— 落库与写笔记文件
    这一段按「所有者 + 归一书名」加异步锁（见 `_book_locks`）。
    不同的书之间完全并行。

    状态变化通过回调广播，前端用 WebSocket 接收。
    """

    def __init__(self) -> None:
        self._jobs: Dict[str, Job] = {}
        self._order: List[str] = []
        self._queue: "asyncio.Queue[str]" = asyncio.Queue()
        self._lock = threading.RLock()
        # 每个 WebSocket 连接的推送回调 —— 键是连接 id，值含连接信息。
        # 用字典而不是列表：注销时按连接 id 精确删除，
        # 不用依赖回调函数的相等性。
        self._client_message_callbacks: Dict[str, Dict[str, Any]] = {}
        #: 所有 worker 协程。**可以有多个** —— 每个都从同一个
        #: `_queue` 取任务，一个在跑的时候另一个能接着取下一个。
        #:
        #: **用 set 不用 list** —— worker 结束时要能精确移除自己，
        #: set 的 `discard` 是 O(1) 且不会因重复移除而报错。
        self._workers: "set[asyncio.Task]" = set()
        #: 按书串行化的异步锁。键是「所有者 + 归一书名」，
        #: 值是对应的锁。同一把锁保护同一本书的落库与写文件。
        self._book_locks: Dict[str, asyncio.Lock] = {}
        #: 任务入队的时刻。键是 `task_id`。
        #:
        #: **用来算排队时长** —— 队列是并发的，一个任务排在第几
        #: 位、前面堵了多久，光看日志顺序看不出来。
        #: 出队时用 `time.monotonic()` 减它。
        self._enqueued_at: Dict[str, float] = {}
        #: 主事件循环。线程池里的 worker 用它把协程投递回来。
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        #: 服务正在关闭。**关闭期间不再补位** ——
        #: 否则取消 worker 会触发补位，关闭过程永远结束不了。
        self._closing = False
        #: 下载/校验的专用线程池。
        #:
        #: **显式建池，不再用 `asyncio.to_thread` 的默认池** ——
        #: 默认池的 `max_workers = min(32, cpu+4)` 是给「所有阻塞
        #: 调用」共用的，LLM 的等待也会占掉它的名额。
        #: LLM 已经改成异步 HTTP 不占线程，这个池可以只服务下载与校验。
        self._io_pool = ThreadPoolExecutor(
            max_workers=io_thread_count(),
            thread_name_prefix="pawread-io",
        )
        #: 字幕提取专用的线程池。
        #:
        #: **单独一个池，只有 2 个线程**（`PAWREAD_ASR_THREADS` 可调）：
        #: Whisper 推理和音轨解码是 CPU/磁盘密集的，放进共享的 24 线程
        #: `_io_pool` 会和下载、切块抢额度，同时跑太多路也会互相拖慢。
        #: 其余任务（下载、校验、切块、笔记）仍然用 `_io_pool`，
        #: 书级并发度不变。
        self._asr_pool = ThreadPoolExecutor(
            max_workers=asr_thread_count(),
            thread_name_prefix="pawread-asr",
        )
        #: 全项目共享的 LLM 客户端。
        #:
        #: **必须共享，不能每本书建一个** ——
        #:
        #: 1. **连接池** —— `httpx.AsyncClient` 的 keep-alive 连接
        #:    跨请求复用。每本书一个客户端 = 8 个连接池，
        #:    TCP + TLS 握手要重复 8 倍。
        #: 2. **额度记账** —— `ModelPool` 记的是「这个模型一共用了
        #:    多少 token」。每本书一个池 = 每本书都能用满 1M，
        #:    总额度变成 8M。额度用尽即停的机制就失效了。
        #: 3. **事件循环归属** —— 异步客户端绑定事件循环，
        #:    共享一个客户端就只有一个归属，不会跨 loop。
        #:
        #: **它在事件循环里创建** —— `JobRunner` 由 `app.py` 在
        #: 事件循环启动后构造，归属的 loop 就是主 loop。
        self._llm_client: Optional[Any] = None

    def _get_llm_client(self, client_class: Any) -> Any:
        """取共享的 LLM 客户端。

        **为什么共享** —— 三个理由都在 `__init__` 的注释里：
        连接池复用、额度记账全局一致、事件循环归属唯一。

        **惰性创建** —— 客户端必须在**运行中的**事件循环里创建
        （异步 HTTP 客户端绑定事件循环）。`JobRunner` 在
        `app.py` 启动循环后才被用到，所以第一次调用时 loop 已经在跑。

        **档位降级是共享的** —— 某个档位额度用尽时，
        `client.tier` 会往下退。这个降级对所有书生效，
        这正是想要的：额度是全局的，不该一本书降档另一本还撞墙。

        Args:
            client_class: `LLMClient` 类。

        Returns:
            共享的 LLM 客户端。
        """
        if self._llm_client is None:
            self._llm_client = client_class(tier=llm_tier())
            _log("llm_client_shared", tier=llm_tier())
        return self._llm_client

    # ------------------------------------------------------ WebSocket 客户端

    def add_client_message_callback(
            self, connection_id: str, owner_id: int,
            callback: Callable[[Dict[str, Any]], None]) -> None:
        """登记一个 WebSocket 客户端的推送回调。

        WebSocket 连接建立时调用 —— 之后每次任务状态变化，
        这个回调都会被调用一次，把状态消息写进该连接。

        Args:
            connection_id: 连接标识符，唯一。
            owner_id: 该连接登录的用户 id，未登录为 0。
            callback: 客户端的推送回调，参数是任务状态字典。
        """
        with self._lock:
            # **连接标识只存一份** —— 它是外层字典的键。
            # 内层再存一份就是重复数据，两个来源容易漂移。
            self._client_message_callbacks[connection_id] = {
                "owner_id": owner_id,
                "callback": callback,
            }

    def remove_client_message_callback(self, connection_id: str) -> None:
        """注销一个 WebSocket 客户端的推送回调。

        WebSocket 连接断开时调用 —— 之后状态变化不再推给它。

        Args:
            connection_id: 连接标识符。
        """
        with self._lock:
            self._client_message_callbacks.pop(connection_id, None)

    def send_job_message(self, job: Job) -> None:
        """把任务状态消息推给该看的客户端。

        **给 API 层用** —— 任务在 API 层被创建或修改后，
        要让已经连着的 WebSocket 客户端立刻看到。

        Args:
            job: 任务。
        """
        self._send_job_message(job)

    def _send_job_message(self, job: Job) -> None:
        """把任务状态消息推给该看的客户端。

        **推送范围：只有任务所有者能看到。** 任务进度是私有的 ——
        上传进度、下载进度、笔记生成进度都只推给发起人。
        书籍本身可以是公共的，但那是完成之后的事，
        不影响处理过程状态的可见性。

        **必须在事件循环线程执行。** WebSocket 的 `write_message`
        只能在该连接所属的 IOLoop 线程调用，否则抛 `RuntimeError`。
        worker 线程（外网检索、下载、校验、LLM 调用）调用本方法时，
        用 `call_soon_threadsafe` 把实际推送投递回事件循环线程。

        **资源信息从 Redis 读。** `file`、`source`、`source_url`、
        `bytes`、`license` 不在 `Job` 对象里 —— 权威数据在 Redis，
        推送前读一次 Redis 拼进消息。

        Args:
            job: 状态变化的任务。
        """
        with self._lock:                      # 持锁 —— 复制一份再遍历
            # 快照保留键与值 —— 键就是连接标识，日志要用它。
            clients = [(cid, c) for cid, c in
                       self._client_message_callbacks.items()]

        # 只推给任务所有者 —— 其他用户的连接看不到这个任务。
        targets = [(cid, c) for cid, c in clients if c["owner_id"] and _job_visible_to(job, c["owner_id"])]
        if not targets:
            return

        def deliver(payload: Dict[str, Any]) -> None:
            """挨个调用客户端的推送回调（在事件循环线程里跑）。"""
            for connection_id, client in targets:  # 遍历本次快照，避免回调期间字典变动
                callback = client["callback"]
                try:
                    callback(payload)         # 写进这个 WebSocket 连接的 socket
                except Exception as exc:      # noqa: BLE001 - 一个连接出错不影响其他
                    # 不吞异常 —— 推送失败必须可观测，否则静默丢消息。
                    print(f"[pawread] 推送任务状态失败 "
                          f"task={job.task_id} "
                          f"connection={connection_id}: "
                          f"{type(exc).__name__}: {exc}",
                          flush=True)

        loop = self._loop                    # 主事件循环，start() 时保存
        if loop is None or loop.is_closed():
            # 事件循环还没启动（start() 没调过）—— 直接推，
            # 否则 API 层刚创建的任务永远推不出去。
            #
            # **这条路径的资源信息是空的，是有意为之** ——
            # 消息的键集合与下面的正常路径完全相同
            # （`to_dict()` 无论有没有 resource 参数都返回同一组键），
            # 只是 `source`、`source_url`、`bytes`、`license`
            # 取不到真实值。状态更新比资源信息重要，
            # 拿不到资源信息也不能丢消息。
            #
            # **生产路径上到不了这里** —— `app.py` 先调
            # `JOB_RUNNER.start()` 再 `app.listen()`，服务一旦开始接收请求，
            # 事件循环就一定已经就绪。这个分支服务的是
            # 单元测试与独立脚本这类没有事件循环的场景。
            deliver(job.to_dict())
            return

        # 跨线程调用 —— 投递回事件循环线程执行。
        # 同线程调用时这行依然安全，只是多一次调度延迟。
        async def send() -> None:
            """读资源信息后推送（在事件循环线程里跑）。

            读不到资源信息也要推 —— 状态更新比资源信息重要，
            不能因为 Redis 读失败就丢掉整个推送。
            """
            try:
                resource = await task_state.read_resource(job.task_id)
            except Exception as exc:      # noqa: BLE001 - 读失败按没有资源处理
                print(f"[pawread] 读任务资源信息失败 task={job.task_id}: "
                      f"{type(exc).__name__}: {exc}", flush=True)
                resource = {}
            deliver(job.to_dict(resource))

        asyncio.run_coroutine_threadsafe(send(), loop)

    # ---------------------------------------------------------------- 查询

    def snapshot(self, owner_id: Optional[int] = None) -> List[Dict[str, Any]]:
        """取任务快照（不含资源信息）。

        **资源信息不在这里** —— `file`、`source`、`source_url`、
        `bytes`、`license` 在 Redis 里，要用 `snapshot_async` 才能拿到。

        Args:
            owner_id: 只返回该用户的任务；`None` 表示返回全部。

        Returns:
            任务字典列表，按提交顺序。
        """
        with self._lock:
            return [self._jobs[tid].to_dict() for tid in self._order
                    if tid in self._jobs
                    and (owner_id is None
                         or _job_visible_to(self._jobs[tid], owner_id))]

    async def snapshot_async(self, owner_id: Optional[int] = None
                             ) -> List[Dict[str, Any]]:
        """取任务快照，含资源信息。

        **资源信息批量读** —— 逐个读的话，任务列表页要发 N 次
        Redis 请求。实测（2026-12-07）30 多个任务时，
        `GET /api/jobs` 要 3.4 秒才响应 —— 页面在这 3.4 秒里
        是完全卡住的，任务卡片的进度条也不刷新。

        Args:
            owner_id: 只返回该用户的任务；`None` 表示返回全部。

        Returns:
            任务字典列表，按提交顺序。
        """
        with self._lock:
            jobs = [self._jobs[tid] for tid in self._order
                    if tid in self._jobs
                    and (owner_id is None
                         or _job_visible_to(self._jobs[tid], owner_id))]
        if not jobs:
            return []
        # 一次 pipeline 读全部资源 —— 只等一个来回。
        resources = await task_state.read_resources(
            [job.task_id for job in jobs])
        return [job.to_dict(resources.get(job.task_id, {}))
                for job in jobs]

    def get(self, task_id: str) -> Optional[Job]:
        """按 id 取任务。

        Args:
            task_id: 任务 id。

        Returns:
            任务；不存在时返回 None。
        """
        with self._lock:
            return self._jobs.get(task_id)

    async def find_by_book(self, book_id: int, owner_id: int
                           ) -> Optional[Dict[str, Any]]:
        """找某个书对应的已完成任务。

        Args:
            book_id: MySQL `book.id`。
            owner_id: 发起者 id。

        Returns:
            任务字段字典；没有时返回 None。
        """
        with self._lock:
            candidates = [job for job in
                          (self._jobs.get(tid) for tid in self._order)
                          if job is not None
                          and job.book_id == book_id
                          and job.owner_id == owner_id
                          and job.state == task_state.STATE_NOTED]
        if not candidates:
            return None
        job = candidates[0]
        resource = await task_state.read_resource(job.task_id)
        return job.to_dict(resource)

    def find_duplicate(self, title: str, owner_id: int,
                       note_language: str,
                       submitted_by: Optional[int] = None) -> Optional[Job]:
        """找同一用户同一本书同一语言已有的任务。

        **一个用户一本书一种语言只允许一个任务**，已终结的也算：
        同一份笔记只有一个文件、一行 `note` 记录，两个任务同时跑
        就是两个线程写同一份笔记。笔记详细程度只决定生成时用哪个
        prompt，不参与判重。

        重复提交时这里返回已有的那个，由调用方跳过并提示用户：
        「已有处理中的任务（暂停中的也算），请先删除或继续」。
        不同用户、不同语言互不影响。

        Args:
            title: 书名。
            owner_id: 发起者 id。
            note_language: 笔记语言。
            submitted_by: 实际提交人。

        Returns:
            已有任务；没有时返回 None。
        """
        normalized = pipeline.normalize_title(title)
        with self._lock:
            for task_id in self._order:
                job = self._jobs.get(task_id)
                if job is None:
                    continue
                if submitted_by is not None:
                    if not _job_visible_to(job, submitted_by):
                        continue
                elif job.owner_id != owner_id:
                    continue
                if job.note_language != note_language:
                    continue
                if pipeline.normalize_title(job.title) != normalized:
                    continue
                return job
        return None

    # ---------------------------------------------------------------- 提交

    def submit(self, titles: List[str],
               authors: Optional[List[str]] = None,
               owner_id: int = 0,
               note_language: str = "zh",
               visibility: str = "private",
               skipped: Optional[List[Dict[str, Any]]] = None,
               submitted_by: int = 0,
               note_depth: str = DEFAULT_NOTE_DEPTH) -> List[Job]:
        """提交一批书名。

        Args:
            titles: 书名列表。
            authors: 与书名一一对应的作者，可缺省。
            owner_id: 发起者 id。
            note_language: 笔记输出语言。
            note_depth: 笔记详细程度，`key` 或 `full`。
            visibility: 可见性。
            skipped: 可选。重复被跳过的条目会追加到这里，
                每项含 `title`、`task_id`、`state`。

        Returns:
            创建的任务列表。超过上限时只取前 `MAX_BATCH` 个。
        """
        created: List[Job] = []
        for i, title in enumerate(titles[:MAX_BATCH]):
            title = title.strip()
            if not title:
                continue
            author = authors[i] if authors and i < len(authors) else ""
            # 同一用户同一本书同一语言只留一个任务。
            # 有进行中的就是「正在处理」，有已完成的版本就是「已有版本」。
            note_depth = normalize_note_depth(note_depth)
            duplicate = self.find_duplicate(
                title, owner_id, note_language,
                submitted_by=submitted_by or None)
            if duplicate is not None:
                _log("task_duplicate", task_id="", title=title,
                     owner=owner_id, note_language=note_language,
                     note_depth=note_depth,
                     existing=duplicate.task_id, state=duplicate.state)
                if skipped is not None:
                    skipped.append({"title": title,
                                    "task_id": duplicate.task_id,
                                    "state": duplicate.state,
                                    "note_language": note_language,
                                    "note_depth": note_depth})
                continue
            task_id = task_state.new_task_id()
            job = Job(task_id, title, owner_id=owner_id, author=author,
                      note_language=note_language, visibility=visibility,
                      submitted_by=submitted_by, note_depth=note_depth)
            with self._lock:
                self._jobs[task_id] = job
                self._order.append(task_id)
            created.append(job)
            self._enqueue(task_id, job, "书单检索")
        return created

    async def register_task(self, job: Job) -> None:
        """把一个新任务登记进 MySQL 的 `reading_task`。

        **由异步调用方在任务创建后立刻调用**（`api.py` 的提交接口）。
        worker 出队时 `_set_state` 会更新这一行；行还没写到时
        `_set_state` 的 upsert 会补上，不会丢状态。

        Args:
            job: 任务。

        Returns:
            无。
        """
        await db.upsert_reading_task(
            job.task_id,
            owner_id=job.owner_id,
            submitted_by=int(getattr(job, 'submitted_by', 0) or job.owner_id or 0),
            origin=job.origin,
            title=job.title,
            author=job.author,
            note_language=job.note_language,
            note_depth=job.note_depth,
            visibility=job.visibility,
            upload_filename=job.upload_filename or "",
            upload_bytes=job.upload_bytes or 0,
            video_id=getattr(job, "video_id", 0) or 0,
            video_note_id=getattr(job, "video_note_id", 0) or 0,
            state=job.state,
        )
        # 行写成功之后才登记 —— `_set_state` 据此决定要不要写库。
        from . import resume
        resume.mark_persisted(job.task_id)
        # **MySQL 里的关联字段同步进 Redis** —— 阅读页的版本下拉框读的是
        # Redis 的任务记录，只写库不写缓存的话，按 book_id 找不到任务，
        # 正在跑的任务在下拉框里显示成「等待中」且没有 task id。
        if job.book_id is not None:
            fields = {"book_id": job.book_id}
            if job.version_id is not None:
                fields["book_version_id"] = job.version_id
            if job.note_id is not None:
                fields["note_id"] = job.note_id
            if job.book_slug:
                fields["book_slug"] = job.book_slug
            await task_state.update_task(job.task_id, **fields)

    def _enqueue(self, task_id: str, job: Job, source: str,
                 **fields: Any) -> None:
        """把任务放进队列，并记下入队时刻。

        **入队时刻要记** —— 队列是并发的，一个任务排在第几位、
        前面堵了多久，光看日志的先后顺序看不出来。出队时用
        `time.monotonic()` 减它，得到 `waited_ms`。

        Args:
            task_id: 任务 id。
            job: 任务对象。
            source: 来源描述，写进日志。
            **fields: 补充字段，写进日志。

        Returns:
            无。
        """
        # 入队本身不代表任务已经登记进 MySQL —— 登记由
        # `register_task()` 在真正写库之后完成。测试里直接构造的任务
        # 不入库，`_set_state` 也就不该带着它们去连 MySQL。
        self._queue.put_nowait(task_id)
        with self._lock:
            self._enqueued_at[task_id] = time.monotonic()
        prompt_version = note_depth_prompt(job.note_depth)
        _log("enqueue", task_id, title=job.title, owner=job.owner_id,
             source=source, note_depth=job.note_depth,
             prompt_version=prompt_version,
             prompt_file=note_prompt_file(prompt_version), **fields)

    def submit_uploads(self, files: List[Dict[str, Any]],
                       owner_id: int = 0,
                       note_language: str = "cn",
                       visibility: str = "private",
                       skipped: Optional[List[Dict[str, Any]]] = None,
                       submitted_by: int = 0,
                       note_depth: str = DEFAULT_NOTE_DEPTH) -> List[Job]:
        """为一批待上传的文件创建任务。

        **任务先建，文件后传** —— 用户点「确认开始」的那一刻
        任务就出现在列表里，状态是 `uploading`。上传失败就是
        任务失败，用户能在任务列表里看到，而不是上传面板里
        一条孤零零的错误提示。

        **任务不进 worker 队列** —— 文件还没到，等
        `attach_uploaded_file` 调进来才入队。

        Args:
            files: 每项含 `filename` 与 `file_bytes` 的字典列表。
            owner_id: 发起者 id。
            note_language: 笔记输出语言。
            note_depth: 笔记详细程度，`key` 或 `full`。
            visibility: 可见性。

        Returns:
            创建的任务列表。超过上限时只取前 `MAX_BATCH` 个。
        """
        created: List[Job] = []
        for item in files[:MAX_BATCH]:
            filename = str(item.get("filename", "")).strip()
            if not filename:
                continue
            try:
                file_bytes = int(item.get("file_bytes", 0) or 0)
            except (TypeError, ValueError):
                file_bytes = 0
            task_id = task_state.new_task_id()
            # 标题用文件名去掉扩展名 —— PDF 里没书名时用户也能认出来。
            title = Path(filename).stem
            # 同一用户同一本书同一语言只留一个任务 —— 已有任务就跳过
            # 这个文件，不新建。否则同一份笔记会有两个任务在写。
            note_depth = normalize_note_depth(note_depth)
            duplicate = self.find_duplicate(
                title, owner_id, note_language,
                submitted_by=submitted_by or None)
            if duplicate is not None:
                _log("task_duplicate", task_id, title=title, owner=owner_id,
                     note_language=note_language, note_depth=note_depth,
                     filename=filename,
                     existing=duplicate.task_id, state=duplicate.state)
                if skipped is not None:
                    skipped.append({"title": title,
                                    "task_id": duplicate.task_id,
                                    "state": duplicate.state,
                                    "note_language": note_language,
                                    "note_depth": note_depth})
                continue
            job = Job(task_id, title, owner_id=owner_id,
                      note_language=note_language, visibility=visibility,
                      origin=task_state.ORIGIN_UPLOAD,
                      submitted_by=submitted_by, note_depth=note_depth)
            job.upload_filename = filename
            job.upload_bytes = file_bytes
            job.state = task_state.STATE_UPLOADING
            with self._lock:
                self._jobs[task_id] = job
                self._order.append(task_id)
            created.append(job)
            _log("task_created", task_id, title=job.title, owner=owner_id,
                 filename=filename, bytes=file_bytes,
                 note_language=job.note_language,
                 note_depth=job.note_depth,
                 state=job.state)
        return created

    async def attach_uploaded_file(self, task_id: str, file_path: str,
                                   file_bytes: int = 0,
                                   checksum: str = "",
                                   filename: str = "") -> bool:
        """把上传完成的文件挂到任务上并入队。

        **上传成功就直接开始生成笔记** —— 用户主动上传文件
        本身就是明确的意图，不需要再点一次「✓ 确认」。
        （检索路径不一样 —— 那里可能找错书，要用户把关。）

        **失败与中止的任务也能重新挂** —— 用户上传失败或中途
        取消后，重新上传的同一个文件要挂回同一个任务，不是新建
        一个任务。新建的话，同一本书在任务列表里会有两张卡片，
        用户不知道该点哪一张。

        **只有上传来源的任务能这样** —— 检索的任务走到 `failed`
        是检索失败，重新传文件跟它没关系，不该被这条路径接住。

        Args:
            task_id: 任务 id。
            file_path: 文件磁盘路径。
            file_bytes: 文件字节数。
            checksum: 合并分片时已经算好的 SHA-256。传了就不再重读文件。

        Returns:
            成功返回 True；任务不存在或状态不对时返回 False。
        """
        job = self.get(task_id)
        if job is None:
            return False
        allowed = (task_state.STATE_UPLOADING, task_state.STATE_PENDING)
        if job.origin == task_state.ORIGIN_UPLOAD:
            # 上传来源的任务 —— 失败、暂停、打断都能重新挂文件。
            allowed = allowed + (task_state.STATE_FAILED,
                                 task_state.STATE_PAUSED,
                                 task_state.STATE_INTERRUPTED,
                                 task_state.STATE_CANCELLED,
                                 task_state.STATE_UNAVAILABLE)
        if job.state not in allowed:
            return False

        # 字节数：调用方给了就用给的，没给就量文件。
        if file_bytes:
            byte_count = file_bytes
        elif Path(file_path).exists():
            byte_count = Path(file_path).stat().st_size
        else:
            byte_count = 0

        # 视频上传：先落 `video` 表并绑到任务上 —— worker 靠
        # `job.video_id` 分写到字幕提取那条路，而不是书籍落库那条路。
        # 文件名优先用登记时的原始名（带正确扩展名）；`file_path` 是
        # CAS 路径，扩展名一样可用作兜底。
        from .upload import is_video_filename
        is_video = is_video_filename(filename or job.upload_filename or file_path)
        if is_video:
            video = await db.upsert_video(
                owner_id=job.owner_id,
                title=Path(filename or job.upload_filename or job.title).stem,
                file_path=file_path,
                file_bytes=byte_count,
                file_sha256=checksum or None,
                file_format=Path(file_path).suffix.lstrip(".").lower(),
                uploader_id=job.owner_id,
            )
            await db.link_user_video(job.owner_id, int(video["id"]),
                                     role="owner",
                                     visibility=job.visibility or "private")
            job.video_id = int(video["id"])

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
            "detail": "",
            "error": "",
            "created_time": int(job.created_at),
            "origin": job.origin,
            "upload_filename": job.upload_filename,
            "upload_bytes": job.upload_bytes,
            "video_id": job.video_id or "",
            "video_note_id": job.video_note_id or "",
        })
        # 资源信息写进 Redis —— `Job` 对象不持有这些字段。
        # **校验和一起写** —— 落库阶段直接用它，不再重读文件计算。
        resource_fields: Dict[str, Any] = {
            "file": file_path,
            "bytes": byte_count,
            "source": "用户上传",
        }
        if checksum:
            resource_fields["sha256"] = checksum
        await task_state.write_resource(job.task_id, **resource_fields)
        # 视频任务上传完成即 100%（阶段一），书籍任务沿用 0 起步。
        await self._set_state(job, task_state.STATE_PENDING,
                              100 if is_video else 0,
                              "上传完成，准备生成笔记",
                              detail_key="job.detail.uploadReady")
        self._enqueue(task_id, job, "用户上传", bytes=byte_count)
        return True

    async def mark_upload_failed(self, task_id: str, reason: str) -> bool:
        """把上传失败的任务标记为失败。

        Args:
            task_id: 任务 id。
            reason: 失败原因。

        Returns:
            成功返回 True；任务不存在时返回 False。
        """
        job = self.get(task_id)
        if job is None:
            return False
        # reason 可能是前端传来的错误码（数字码或旧的成员名）或
        # 旧中文原文。能对上错误码表的按码存，前端再按当前语言翻译；
        # 存中文原文的旧任务由前端 resolveDetail 兜底处理。
        from .errors import ApiErrorCode, resolve_code
        _raw = (reason or "").strip()
        _code = resolve_code(_raw)
        _known = _raw not in ("",) and (
            _raw == str(_code) or _raw.removeprefix("error.") == _code.name)
        job.error = str(_code) if _known else (reason or str(ApiErrorCode.UPLOAD_FAILED))
        await self._set_state(job, task_state.STATE_FAILED, 0, job.error,
                              detail_key="job.detail.uploadFailed",
                              detail_params={"reason": job.error,
                                             "reason_code": job.error})
        return True

    def start(self) -> None:
        """启动 worker 协程池。

        **开几个 worker 就是几本书同时处理** —— 每个 worker 从
        同一个队列取任务，一个在跑的时候另一个能接着取下一个。
        并发度由 `PAWREAD_WORKERS` 决定，缺省 2。

        **幂等** —— 已经达到目标并发度就什么都不做。`api.py` 里有
        3 处调 `start()`，重复调不能开出重复 worker。

        Args:
            无。

        Returns:
            无。
        """
        # ★ 拿事件循环 —— create_task 要用它。
        # ★ 用 get_event_loop() 而不是 get_running_loop() ——
        # ★ start() 可能在 loop.run_forever() 之前被调用
        # ★ （app.py 就是这样），那时没有「running loop」，
        # ★ get_running_loop() 会抛 RuntimeError。
        # ★ 前提是这个 loop 就是当前线程 set_event_loop 的那个 ——
        # ★ app.py 显式建好 loop 并 set_event_loop，
        # ★ 所以这里拿到的一定是对的 loop。
        self._loop = asyncio.get_event_loop()
        # 已有的 worker 数量 —— set 里的都是还活着的
        # （死掉的会被 _on_worker_done 从集合里移除）。
        current = len(self._workers)
        # 达到目标并发度就返回 —— 幂等。
        if current >= worker_count():
            return
        # 补齐到目标并发度。
        for _ in range(worker_count() - current):
            self._create_worker()
        _log("worker_start", loop=id(self._loop), workers=len(self._workers))

    def _create_worker(self) -> None:
        """开一个 worker 协程。

        **worker 序号从集合大小推导** —— 序号只用于日志区分，
        不保证连续，worker 死掉补位时序号可能重复，这不影响任何逻辑。

        Args:
            无。

        Returns:
            无。
        """
        # ★ create_task 把协程包成 Task 挂进 loop 的就绪队列。
        # ★ 引用要存进 self._workers —— 不被持有的 Task 会被 GC 回收。
        worker = self._loop.create_task(self._run(len(self._workers)))
        # 用 set 而不是 list —— 增删是 O(1)，且不会重复。
        self._workers.add(worker)
        # ★ 挂结束回调 —— worker 死了要能被发现并补位。
        worker.add_done_callback(self._on_worker_done)

    def _on_worker_done(self, worker: "asyncio.Task") -> None:
        """worker 协程结束时回调。

        **worker 死了必须让人知道，而且必须补位** —— 它一死，
        队列少一个消费者，并发度静默下降；而如果没人补位，
        再死几个就彻底没人消费，所有任务永远停在 pending。

        Args:
            worker: 结束的 worker 任务。

        Returns:
            无。
        """
        # ★ 从集合里摘掉 —— 无论正常结束还是崩溃。
        self._workers.discard(worker)
        # 被取消 —— 要分两种情况：
        #   · 服务正在关闭（self._closing 为真）—— 不补位，
        #     否则会在关闭过程中不断开出新 worker。
        #   · 单个 worker 被人为取消 —— 补位，保持并发度。
        if worker.cancelled():
            _log("worker_stopped", reason="已取消")
            if not self._closing:
                self._replenish()
            return
        # 取异常 —— 协程正常结束返回 None。
        exc = worker.exception()
        if exc is not None:
            # 崩了 —— 记日志，并且立刻补一个上来。
            _log("worker_died", error=f"{type(exc).__name__}: {exc}")
            self._replenish()
            return
        # 正常结束 —— 不该发生（worker 是死循环），补一个保持并发度。
        _log("worker_stopped", reason="正常结束")
        self._replenish()

    def _replenish(self) -> None:
        """worker 掉了之后补位。

        **只在事件循环线程里调** —— `_on_worker_done` 是 done_callback，
        回调运行在 loop 上。

        Args:
            无。

        Returns:
            无。
        """
        # 没到目标并发度就补 —— 补到刚好够。
        if len(self._workers) < worker_count() and self._loop is not None:
            self._create_worker()
            _log("worker_replenish", workers=len(self._workers))

    async def close(self) -> None:
        """优雅关闭：停掉所有 worker。

        **先置 `_closing`** —— 否则取消 worker 会触发补位，
        关闭过程永远结束不了。

        **不等队列排空** —— 服务退出时可能有正在处理的书，
        那些任务的状态在 Redis 里，下次启动会被恢复。

        Args:
            无。

        Returns:
            无。
        """
        # ★ 先标记 —— 补位逻辑看到它就停手。
        self._closing = True
        # 复制一份 —— cancel 会触发 done_callback 修改集合。
        workers = list(self._workers)
        # 全部取消。
        for worker in workers:
            worker.cancel()
        # 等它们真正结束 —— gather 不会因为 CancelledError 而抛。
        await asyncio.gather(*workers, return_exceptions=True)
        # 清空集合。
        self._workers.clear()
        # ★ 收掉 IO 线程池 —— 不关的话进程退出会挂住，
        # ★ 非守护线程会让 Python 等它们结束。
        self._io_pool.shutdown(wait=False, cancel_futures=True)
        # 字幕线程池同样要收掉。
        self._asr_pool.shutdown(wait=False, cancel_futures=True)
        # ★ 关掉共享的 LLM 客户端 —— keep-alive 连接不关的话
        # ★ 进程退出时会留下 TIME_WAIT 堆积。
        client = self._llm_client
        self._llm_client = None
        if client is not None:
            close_async = getattr(client, "close", None)
            if close_async is not None:
                await close_async()
        _log("worker_closed", count=len(workers))

    async def restore_from_redis(self) -> int:
        """把任务恢复到内存队列，并与 MySQL 对账。

        **MySQL 是任务事实来源，Redis 是运行时缓存**：

        1. 先从 MySQL 读未终结的任务。进程重启后它们对应的 worker
           已经没了，中间态一律改成 `interrupted`（用户暂停的仍是
           `paused`，那是用户自己的选择），并校验块文件。
        2. 再从 Redis 补齐 MySQL 里没有的任务（旧数据、终态任务），
           否则用户刷新页面会看不到自己之前的任务。
        3. MySQL 不可连时只做第 2 步，与旧行为一致。

        **只恢复、不自动重跑**：把任务重新投递会烧 token，
        交给用户在界面上点「继续」。

        Args:
            无。

        Returns:
            恢复的任务数。
        """
        # 进程启动时的中间态 —— 对应的 worker 已经没了。
        interrupted = {
            task_state.STATE_PENDING,
            task_state.STATE_UPLOADING,
            task_state.STATE_SEARCHING,
            task_state.STATE_DOWNLOADING,
            task_state.STATE_VERIFYING,
            task_state.STATE_VERIFIED,
            task_state.STATE_NOTING,
        }

        restored = 0
        restored_ids = set()

        # ---- 第 1 步：MySQL 对账 ----
        try:
            from . import db
            mysql_records = await db.list_unfinished_reading_tasks()
        except Exception as exc:      # noqa: BLE001 - MySQL 不可连不该阻断启动
            print(f"[pawread] 从 MySQL 对账任务失败："
                  f"{type(exc).__name__}: {exc}", flush=True)
            mysql_records = []

        for record in mysql_records:
            task_id = record.get("task_id") or ""
            if not task_id or task_id in self._jobs:
                continue
            state = record.get("state") or task_state.STATE_PENDING
            if state in interrupted:
                # 重启打断了它。先校验块文件，再标记为 `interrupted`。
                # `paused` 不在这里面 —— 那是用户自己的选择，保持原样。
                await self._reconcile_chunks(task_id)
                record = dict(record, state=task_state.STATE_INTERRUPTED,
                              detail="服务重启，任务已中断，可继续")
            job = self._job_from_record(record)
            job.state = record.get("state") or task_state.STATE_PENDING
            job.progress = int(record.get("progress") or 0)
            job.stage1_progress = _read_optional_int(
                record.get("stage1_progress"))
            job.stage2_progress = _read_optional_int(
                record.get("stage2_progress"))
            job.detail_key = record.get("detail_key") or ""
            # **参数也要读回来** —— 只读键不读参数，卡片上就只剩
            # `{finished}/{total}` 两个没填的占位符。
            job.detail_params = _parse_detail_params(
                record.get("detail_params"))
            job.stage1_detail_key = record.get("stage1_detail_key") or ""
            job.stage1_detail_params = _parse_detail_params(
                record.get("stage1_detail_params"))
            job.stage2_detail_key = record.get("stage2_detail_key") or ""
            job.stage2_detail_params = _parse_detail_params(
                record.get("stage2_detail_params"))
            job.book_id = _optional_int(record.get("book_id"))
            job.version_id = _optional_int(record.get("book_version_id"))
            job.note_id = _optional_int(record.get("note_id"))
            self._jobs[task_id] = job
            self._order.append(task_id)
            restored_ids.add(task_id)
            restored += 1
            # MySQL 里有行，块清单以 MySQL 为准。
            from . import resume
            resume.mark_persisted(task_id)
            # **MySQL 的关联字段回填 Redis** —— 旧代码只把 book_id 等
            # 写进库，Redis 的任务记录里没有它们。阅读页的下拉框读 Redis，
            # 于是正在跑的任务显示成「等待中」、没有 task id。
            backfill = {"book_id": job.book_id}
            if job.note_id is not None:
                backfill["note_id"] = job.note_id
            if job.version_id is not None:
                backfill["book_version_id"] = job.version_id
            if job.book_id is not None:
                await task_state.update_task(task_id, **backfill)
            if state in interrupted:
                await task_state.set_state(
                    task_id, task_state.STATE_INTERRUPTED,
                    detail="服务重启，任务已中断，可继续")
                # MySQL 也要改 —— 它才是事实来源，
                # 只改 Redis 的话下次对账又看到 `noting`。
                from . import db
                await db.upsert_reading_task(
                    task_id, state=task_state.STATE_INTERRUPTED,
                    detail_key="job.detail.interrupted")
                _log("restore_interrupted", task_id,
                     title=record.get("title") or "",
                     owner=record.get("owner_id") or 0,
                     old_state=state, state=task_state.STATE_INTERRUPTED)

        # ---- 第 2 步：Redis 补齐 ----
        try:
            records = await task_state.list_all_tasks()
        except Exception as exc:      # noqa: BLE001 - 恢复失败不该阻断启动
            print(f"[pawread] 从 Redis 恢复任务失败："
                  f"{type(exc).__name__}: {exc}", flush=True)
            records = []

        # 局部导入 —— `resume` 依赖 `reader`，模块级导入会成环。
        from . import resume

        with self._lock:
            for record in records:
                task_id = record.get("id") or ""
                if (not task_id or task_id in self._jobs
                        or task_id in restored_ids):
                    continue

                state = record.get("state") or task_state.STATE_PENDING
                if state in interrupted:
                    # 进程重启打断了它 —— 标记为 `interrupted`，
                    # 用户可以点「继续」从断点接着跑。
                    #
                    # **区别于 `paused`** —— 暂停是用户点的，
                    # 打断是服务自己的问题。两者都能继续，但界面文案
                    # 和排查线索不同，不能混成一个状态。
                    #
                    # **写回 Redis** —— `record` 是从 Redis 读出来的
                    # 副本，改它不会写回去。不写的话 Redis 里永远停在
                    # `pending`，而内存里是 `interrupted`，两边不一致：
                    # 页面读 Redis 会显示「排队中」，实际早就没人管了。
                    previous_state = state
                    state = task_state.STATE_INTERRUPTED
                    record["state"] = state
                    record["detail"] = "服务重启，任务已中断，可继续"
                    await task_state.set_state(
                        task_id, state, detail=record["detail"])
                    _log("restore_interrupted", task_id,
                         title=record.get("title") or "",
                         owner=record.get("owner_id") or 0,
                         old_state=previous_state, state=state)

                job = self._job_from_record(record)
                job.state = state
                job.progress = int(record.get("progress") or 0)
                # 两段进度与说明从 Redis 读回来 —— 重启后卡片上
                # 的两条进度条要显示重启前的样子。
                #
                # ★ 字段缺失要保持缺失（`None`）——
                # ★ 前端 `stage1Percent()` 的兜底是
                # ★ 「字段缺失 + 状态已完成阶段一 → 100%」。
                # ★ 一律当 0 的话，早期完成的任务会显示阶段一 0%。
                job.stage1_progress = _read_optional_int(
                    record.get("stage1_progress"))
                job.stage2_progress = _read_optional_int(
                    record.get("stage2_progress"))
                job.stage3_progress = _read_optional_int(
                    record.get("stage3_progress"))
                job.stage1_detail = record.get("stage1_detail") or ""
                job.stage2_detail = record.get("stage2_detail") or ""
                # 翻译键与参数也从 Redis 读回来 —— 重启后
                # 卡片上的说明文字要按当前语言渲染。
                job.detail_key = record.get("detail_key") or ""
                job.detail_params = _parse_detail_params(
                    record.get("detail_params"))
                job.stage1_detail_key = record.get("stage1_detail_key") or ""
                job.stage2_detail_key = record.get("stage2_detail_key") or ""
                job.stage1_detail_params = _parse_detail_params(
                    record.get("stage1_detail_params"))
                job.stage2_detail_params = _parse_detail_params(
                    record.get("stage2_detail_params"))
                job.book_id = _optional_int(record.get("book_id"))
                job.book_slug = record.get("book_slug") or (
                    str(job.book_id) if job.book_id else "")
                job.version_id = _optional_int(record.get("book_version_id"))
                job.note_id = _optional_int(record.get("note_id"))
                # **视频任务的身份要读回来**：重启后 `_jobs` 是空的，
                # 不恢复 `video_id` 的话同视频同语言的去重查不到它，
                # 用户能再建一个一模一样的任务；下拉框也认不出它属于哪个视频。
                job.video_id = _optional_int(record.get("video_id"))
                job.video_note_id = _optional_int(record.get("video_note_id"))
                job.upload_filename = record.get("upload_filename") or ""
                job.upload_bytes = int(record.get("upload_bytes") or 0)
                try:
                    job.created_time = float(record.get("created_time") or 0)
                except (TypeError, ValueError):
                    job.created_time = 0.0
                job.created_at = job.created_time or time.time()

                self._jobs[task_id] = job
                self._order.append(task_id)
                # MySQL 里有行才登记；没有的话 `resume` 退回只写 Redis。
                if await db.reading_task_exists(task_id):
                    resume.mark_persisted(task_id)
                restored += 1

        if restored:
            print(f"[pawread] 恢复 {restored} 个任务", flush=True)
        return restored

    def _job_from_record(self, record: Dict[str, Any]) -> Job:
        """把一条任务记录（MySQL 行或 Redis HASH）转成 `Job`。

        **两处共用同一个转换**：启动对账读 MySQL，Redis 补齐读 HASH，
        字段名一致（MySQL 的 `task_id` 在这里映射成 `id`），
        转换写两遍迟早会漂移。

        Args:
            record: 任务记录。

        Returns:
            任务对象。
        """
        return Job(
            task_id=record.get("id") or record.get("task_id") or "",
            title=record.get("title") or "",
            owner_id=int(record.get("owner_id") or 0),
            submitted_by=int(record.get("submitted_by") or 0),
            author=record.get("author") or "",
            note_language=record.get("note_language") or "cn",
            note_depth=record.get("note_depth") or DEFAULT_NOTE_DEPTH,
            visibility=record.get("visibility") or "private",
            # ★ 来源要读回来 —— 重启后内存里的全没了。
            # ★ 不读的话上传的任务会被当成检索任务，
            # ★ 掉进 `_lookup`，命中库里同一本书，
            # ★ 变成「用这一本」而不是直接处理上传的文件。
            origin=record.get("origin") or task_state.ORIGIN_SEARCH,
        )

    def _hydrate_from_record(self, job: Job,
                             record: Dict[str, Any]) -> None:
        """把任务记录里的视频相关字段补到 `Job` 上。

        `_job_from_record` 只负责通用字段；视频任务还需要 `video_id`、
        `video_note_id`、`note_id` 和进度，缺任何一个前端都找不到
        它属于哪个视频、该显示多少进度。

        Args:
            job: 由记录转换出的任务。
            record: 任务记录（MySQL 行或 Redis HASH）。

        Returns:
            无。
        """
        job.video_id = _optional_int(record.get("video_id"))
        job.video_note_id = _optional_int(record.get("video_note_id"))
        job.note_id = _optional_int(record.get("note_id"))
        job.state = record.get("state") or job.state
        job.progress = int(record.get("progress") or 0)
        job.stage1_progress = _read_optional_int(record.get("stage1_progress"))
        job.stage2_progress = _read_optional_int(record.get("stage2_progress"))
        job.stage3_progress = _read_optional_int(record.get("stage3_progress"))
        job.transcript_language = record.get("transcript_language") or ""

    async def _reconcile_chunks(self, task_id: str) -> Dict[str, int]:
        """核对一个任务的块记录与磁盘文件是否一致。

        **磁盘是块笔记的事实来源**：`task_chunk` 说 `done` 但文件
        不在（或大小不符），就把这块改回 `failed`，让它重跑，
        而不是带着一个读不到产物的「已完成」继续拼最终 Markdown。

        **停在 `running` 的块也要改回 `pending`**：暂停时在飞的块
        被取消，但取消路径不写块状态，它们会永远停在 `running`。
        `running` 不是终态，`find_resume_index` 会把断点算到这种块上，
        计数和进度都跟着错位。

        Args:
            task_id: 任务 id。

        Returns:
            计数：`checked`、`missing`、`repaired`。
        """
        from . import db, resume

        counts = {"checked": 0, "missing": 0, "repaired": 0,
                  "reset_running": 0}
        rows = await db.list_task_chunks(task_id)
        for row in rows:
            if row.get("state") == resume.CHUNK_STATE_RUNNING:
                # 进程重启或暂停之后它不可能还在跑。
                await resume.update_chunk_state(
                    task_id, int(row["chunk_index"]),
                    resume.CHUNK_STATE_PENDING)
                counts["reset_running"] += 1
                continue
            if row.get("state") not in resume.TERMINAL_CHUNK_STATES:
                continue
            counts["checked"] += 1
            path_text = row.get("note_path") or ""
            path = Path(path_text) if path_text else resume.note_path(
                task_id, int(row["chunk_index"]))
            expected_bytes = int(row.get("note_bytes") or 0)
            if not path.exists() or (
                    expected_bytes and path.stat().st_size != expected_bytes):
                counts["missing"] += 1
                await resume.update_chunk_state(
                    task_id, int(row["chunk_index"]),
                    resume.CHUNK_STATE_FAILED,
                    error="块文件缺失或大小不符，需重跑")
                counts["repaired"] += 1
        if counts["repaired"] or counts["reset_running"]:
            _log("reconcile_chunks", task_id, **counts)
        return counts

    def requeue(self, task_id: str) -> bool:
        """把任务重新塞回队列。

        用户点「✓」确认使用已命中的书时调用 ——
        任务状态从 `available` 回到 `pending`，重新走一遍。

        Args:
            task_id: 任务 id。

        Returns:
            入队成功返回 True。
        """
        job = self.get(task_id)
        if job is None:
            return False
        job.state = task_state.STATE_PENDING
        self._enqueue(task_id, job, "确认命中")
        return True

    async def submit_note_for_book(self, book_id: int, version_id: int,
                                   title: str, note_language: str,
                                   owner_id: int = 0, author: str = "",
                                   book_slug: str = "",
                                   file_path: str = "",
                                   note_depth: str = DEFAULT_NOTE_DEPTH) -> Optional[Job]:
        """为一本已在库里的书生成指定语言的笔记。

        **不检索、不下载** —— 文件已经在 `book_version` 里，
        任务直接从「已确认文件」那条路进入笔记阶段
        （`_persist_note` → `_read`）。

        **资源信息先写进 Redis 再入队** —— worker 处理时
        从 Redis 读文件路径；先入队后写会让它读到空路径。

        Args:
            book_id: MySQL `book.id`。
            version_id: MySQL `book_version.id`。
            title: 书名。
            note_language: 笔记输出语言。
            note_depth: 笔记详细程度，`key` 或 `full`。
            owner_id: 发起者 id。
            author: 作者。
            book_slug: 阅读页标识。
            file_path: 版本的磁盘路径。

        Returns:
            创建的任务；同一用户同一本书同一语言已有在跑的任务时返回 None。
        """
        # **按用户判断**：不同用户的笔记互相独立，同一本书同一语言
        # 也应当能并行。只有同一用户同一本书同一语言需要串行。
        note_depth = normalize_note_depth(note_depth)
        for existing in self._jobs.values():
            if (existing.book_id == book_id
                    and existing.owner_id == owner_id
                    and existing.note_language == note_language
                    and existing.state in task_state.RESUMABLE_STATES):
                return None
        task_id = task_state.new_task_id()
        # 先写资源信息，再入队 —— 顺序不能反。
        await task_state.write_resource(task_id, file=file_path)
        job = Job(task_id, title, owner_id=owner_id, author=author,
                  note_language=note_language, note_depth=note_depth)
        job.book_id = book_id
        job.version_id = version_id
        job.book_slug = book_slug
        with self._lock:
            self._jobs[task_id] = job
            self._order.append(task_id)
        await self.register_task(job)
        self._enqueue(task_id, job, "为已有书籍生成笔记",
                      book_id=book_id, language=note_language,
                      note_depth=job.note_depth)
        return job

    async def submit_video_transcription(self, video: Dict[str, Any],
                                         owner_id: int = 0,
                                         note_language: str = "cn"
                                         ) -> Job:
        """为已有视频创建一个语言笔记任务。

        **这是「新建语言笔记」按钮，不是「开始提取字幕」按钮**：
        字幕提取是任务内部的共享阶段，不能拿字幕状态当建任务依据。

        建任务前置检查按顺序：
        1. LLM 凭据；
        2. 当前用户同视频同语言未终结任务 → 冲突；
        3. 同视频同语言可读笔记（自己的 / 公开的）→ 冲突；
        4. 别人的任务不参与去重（只有别人公开的笔记会拦）；
        5. 加锁后复查再创建，避免并发重复。

        Args:
            video: `video` 表记录（含 `id`、`file_path`、`language`）。
            owner_id: 发起者 id。
            note_language: 笔记输出语言。

        Returns:
            新建的任务。

        Raises:
            MissingLLMCredentials: 没有可用模型凭据。
            VideoTaskAlreadyExists: 当前用户同语言已有未终结任务。
            VideoNoteAlreadyExists: 同语言已有可读笔记。
        """
        video_id = int(video["id"])
        _log("video_submit_received", video_id=video_id, owner=owner_id,
             note_language=note_language, file=video.get("file_path") or "")
        # **缺 Key 就别建任务**：任务一跑就失败、进度条走到 100% 却
        # 没有笔记，用户只会看到一次莫名其妙的失败。在这里提前拦下，
        # 由接口层返回明确的错误。
        if not await has_llm_credentials_async(owner_id):
            _log("video_credential_check", video_id=video_id,
                 owner=owner_id, available=False)
            raise MissingLLMCredentials()
        _log("video_credential_check", video_id=video_id,
             owner=owner_id, available=True)
        # **同一用户同一视频同一语言只留一个未终结任务**：
        # 只按 owner 过滤，别人的任务不拦我；别人的公开笔记另按笔记规则拦。
        # 除了明确删除/取消，所有状态都占着这个语言名额：
        # pending、transcribing、noting、paused、interrupted、noted 等。
        terminal = (task_state.STATE_CANCELLED,)
        for existing in list(self._jobs.values()):
            if (existing.video_id == video_id
                    and existing.owner_id == owner_id
                    and existing.note_language == note_language
                    and existing.state not in terminal):
                _log("video_task_duplicate", video_id=video_id,
                     owner=owner_id, language=note_language,
                     task_id=existing.task_id, state=existing.state,
                     source="memory")
                raise VideoTaskAlreadyExists()
        # **内存里没有不代表没有**：进程重启后 `_jobs` 是空的，
        # MySQL 里的任务还在。这里也只查当前用户的任务。
        recorded = await db.find_running_video_task(video_id, note_language,
                                                    owner_id)
        if recorded is not None:
            _log("video_task_duplicate", video_id=video_id,
                 owner=owner_id, language=note_language,
                 task_id=recorded.get("task_id"), source="mysql")
            raise VideoTaskAlreadyExists()
        # **已有可读笔记就不能再建**：同一用户同一视频同一语言只有一行
        # video_note；别人的公开笔记也已经满足「这个语言已有笔记」。
        for note in await db.list_video_notes(video_id):
            if str(note.get("language") or "") != note_language:
                continue
            note_owner = int(note.get("user_id") or 0)
            if note_owner == owner_id or note.get("visibility") == "public":
                _log("video_note_duplicate", video_id=video_id,
                     owner=owner_id, language=note_language,
                     note_id=note.get("id"), note_owner=note_owner,
                     visibility=note.get("visibility") or "")
                raise VideoNoteAlreadyExists()
        task_id = task_state.new_task_id()
        _log("video_submit_checks_passed", video_id=video_id,
             owner=owner_id, note_language=note_language, task_id=task_id)
        # 资源信息先写 Redis 再入队 —— 与书籍路径同样的顺序要求：
        # worker 处理时从 Redis 读文件路径，先入队后写会读到空路径。
        await task_state.write_resource(task_id,
                                        file=video.get("file_path") or "")
        job = Job(task_id, video.get("title") or f"video-{video_id}",
                  owner_id=owner_id, note_language=note_language,
                  origin=task_state.ORIGIN_UPLOAD)
        job.video_id = video_id
        with self._lock:
            # **锁内复查**：两个并发请求都通过前面的检查后，
            # 只有第一个能把任务写进 `_jobs`；第二个在这里直接冲突。
            for existing in self._jobs.values():
                if (existing.video_id == video_id
                        and existing.owner_id == owner_id
                        and existing.note_language == note_language
                        and existing.state not in terminal):
                    _log("video_task_duplicate", video_id=video_id,
                         owner=owner_id, language=note_language,
                         task_id=existing.task_id, state=existing.state,
                         source="lock")
                    raise VideoTaskAlreadyExists()
            self._jobs[task_id] = job
            self._order.append(task_id)
        await self.register_task(job)
        self._enqueue(task_id, job, "视频字幕提取",
                      video_id=video_id, language=note_language)
        _log("video_submit_enqueued", video_id=video_id, owner=owner_id,
             note_language=note_language, task_id=task_id,
             state=getattr(job, "state", "") or "")
        return job

    async def purge_video_tasks(self, video_id: int) -> int:
        """清掉一个视频在内存与 Redis 里的全部任务记录。

        **只清这一个视频**：按 `video_id` 过滤内存 `_jobs` 与 Redis 的任务
        HASH，逐个删除它的任务键与进度键。别的视频的任务不动。

        **保留中止标记**：正在跑的 worker 每处理一块前读这个标记。
        标记一起删掉的话 worker 会继续跑，并把刚删掉的进度键重新写回来
        （日志里 reset 之后还出现 `segments_checkpoint` 就是这个原因）。
        标记留到 TTL 过期。

        **删完自检**：再列一次该视频的任务，数量必须为 0 才返回。

        Args:
            video_id: 视频 id。

        Returns:
            清掉的任务数量。
        """
        purged_ids: List[str] = []
        _log("video_purge_received", video_id=video_id)
        targets = [job for job in list(self._jobs.values())
                   if int(job.video_id or 0) == video_id]
        for job in targets:
            _log("video_task_purge", task_id=job.task_id, video_id=video_id,
                 state=job.state, progress=job.progress)
            try:
                await task_state.request_cancel(job.task_id)
            except Exception as exc:      # noqa: BLE001 - Redis 不可用不阻断重置
                _log("video_task_purge_cancel_failed", task_id=job.task_id,
                     error=f"{type(exc).__name__}: {exc}")
            job.state = task_state.STATE_CANCELLED
            job._purged = True
            job.detail = "已重置"
            job.detail_key = ""
            job.detail_params = {}
            with self._lock:
                self._jobs.pop(job.task_id, None)
                if job.task_id in self._order:
                    self._order.remove(job.task_id)
                self._enqueued_at.pop(job.task_id, None)
            try:
                await task_state.delete_task(job.task_id, keep_cancel=True)
            except Exception as exc:      # noqa: BLE001 - 同上
                _log("video_task_purge_delete_failed", task_id=job.task_id,
                     error=f"{type(exc).__name__}: {exc}")
            purged_ids.append(job.task_id)
        # **Redis 里还有恢复出来的旧任务**（进程重启后 `_jobs` 可能不含
        # 它们），同样按 video_id 精确删掉。这里只收任务 id，不把
        # 任务字典混进 targets，否则下一轮取 `task_id` 会抛异常、
        # 整个循环中断，剩下的任务一个都删不掉。
        try:
            for task in await task_state.list_all_tasks():
                try:
                    task_video_id = int(task.get("video_id") or 0)
                except (TypeError, ValueError):
                    continue
                task_id = str(task.get("id") or "")
                if task_video_id != video_id or not task_id:
                    continue
                if task_id in purged_ids:
                    continue
                await task_state.request_cancel(task_id)
                await task_state.delete_task(task_id, keep_cancel=True)
                purged_ids.append(task_id)
        except Exception as exc:          # noqa: BLE001 - Redis 不可用不阻断重置
            _log("video_task_purge_list_failed", video_id=video_id,
                 error=f"{type(exc).__name__}: {exc}")
        # **自检**：删完之后该视频在 Redis 里不应该还有任务。
        remaining = 0
        try:
            for task in await task_state.list_all_tasks():
                try:
                    if int(task.get("video_id") or 0) == video_id:
                        remaining += 1
                except (TypeError, ValueError):
                    continue
        except Exception:                 # noqa: BLE001 - 不可用就没法自检
            remaining = -1
        _log("video_task_purge_done", video_id=video_id,
             purged=len(purged_ids), remaining=remaining)
        return len(purged_ids)

    async def cancel(self, task_id: str) -> bool:
        """暂停任务。

        **暂停不是失败** —— 已完成的块保留在 Redis、MySQL 与磁盘上，
        之后可以恢复，从断点接着跑。

        暂停标记写进 Redis，正在跑的 worker 每次处理一块前查一次，
        看到标记就停下。MySQL 里的任务状态记为 `paused`。

        Args:
            task_id: 任务 id。

        Returns:
            暂停成功返回 True；任务不存在或已在终态时返回 False。
        """
        job = self.get(task_id)
        if job is None:
            _log("cancel_rejected", task_id, reason="任务不存在")
            return False
        if job.state not in task_state.PAUSABLE_STATES:
            _log("cancel_rejected", task_id, reason="状态不可暂停",
                 state=job.state)
            return False
        # ★ 中止请求到达 —— 记下中止那一刻的进度。
        # ★ 这条与后面 worker 侧的 `cancel_seen` 配对，
        # ★ 两条之间的时间差就是「中止生效要等多久」。
        _log("cancel_request", task_id, title=job.title, owner=job.owner_id,
             state=job.state, progress=job.progress,
             stage2_progress=job.stage2_progress)
        from .. import llm_tasks
        cancelled_calls = llm_tasks.cancel_all(task_id)
        _log("llm_cancel_requested", task_id, calls=cancelled_calls)
        await task_state.request_cancel(task_id)
        _log("cancel_mark_written", task_id, title=job.title,
             state=job.state, progress=job.progress)
        job.state = task_state.STATE_PAUSED
        job.detail = "已暂停"
        # **保留断点计数** —— 暂停时把「已处理 N/M 块」抹掉，
        # 卡片上就只剩 {finished}/{total} 两个没填的占位符。
        # 计数从块清单读：终态的块算已处理。
        from . import resume
        records = await resume.read_chunk_manifest(task_id)
        total = len(records)
        finished = sum(
            1 for record in records
            if record.get("state") in resume.TERMINAL_CHUNK_STATES)
        if total:
            job.detail_key = "job.detail.pausedWithChunks"
            job.detail_params = {"finished": finished, "total": total}
        else:
            job.detail_key = "job.detail.paused"
            job.detail_params = {}
        progress = await task_state.read_progress(task_id)
        if progress is not None:
            job.progress = progress
        # **两段进度都要留着** —— 暂停不是清零。
        # 阶段一已经拿到的书还在，阶段二已经处理的块也还在，
        # 把它们抹掉会让用户以为白跑了。
        await self._set_state(job, task_state.STATE_PAUSED, job.progress,
                              "已暂停", detail_key=job.detail_key,
                              detail_params=job.detail_params)
        # **翻译键也要写进 Redis** —— 页面刷新后读的是 Redis 里的值，
        # 不写的话前端拿不到键，只能显示中文原文。
        await task_state.update_task(
            job.task_id,
            detail_key=job.detail_key,
            detail_params=json.dumps(job.detail_params, ensure_ascii=False))
        # ★ 阶段进度可能是 `None` —— 那是「这个阶段还没开始」，
        # ★ 不该往 Redis 里写 0。写了就分不清「没开始」和「0%」。
        if job.stage1_progress is not None:
            await task_state.write_stage_progress(
                job.task_id, task_state.STAGE_ACQUIRE, job.stage1_progress)
        if job.stage2_progress is not None:
            await task_state.write_stage_progress(
                job.task_id, task_state.STAGE_NOTE, job.stage2_progress)
        # **阶段二的说明也要标成「已暂停」** —— 卡片上第二段
        # 还写着「正在处理第 N 块」的话，用户会以为还在跑。
        # 有断点计数时用带计数的文案，与顶部说明一致。
        job.stage2_detail = job.detail or "已暂停"
        job.stage2_detail_key = job.detail_key or "job.detail.paused"
        job.stage2_detail_params = dict(job.detail_params)
        await task_state.write_stage_details(
            job.task_id,
            stage1_detail=job.stage1_detail,
            stage2_detail=job.stage2_detail,
            stage2_detail_key=job.stage2_detail_key,
            stage2_detail_params=json.dumps(
                job.stage2_detail_params, ensure_ascii=False))
        self._send_job_message(job)
        _log("cancel_ack", task_id, title=job.title, owner=job.owner_id,
             state=job.state, progress=job.progress,
             note="Redis 标记已写；已请求取消在途异步 LLM 调用")
        return True

    async def resume(self, task_id: str) -> bool:
        """继续一个已暂停、被打断或失败的任务。

        **从断点接着跑** —— 已完成的块不会重跑，
        块状态在 MySQL、Redis 与磁盘上，暂停时没丢。

        Args:
            task_id: 任务 id。

        Returns:
            恢复成功返回 True；任务不存在或不在可恢复状态时返回 False。
        """
        job = self.get(task_id)
        if job is None:
            return False
        if job.state not in task_state.RESUMABLE_FROM:
            return False
        # 先清中止标记 —— 否则 worker 一启动就又停。
        await task_state.clear_cancel(task_id)
        from .. import llm_tasks
        llm_tasks.clear_cancelled(task_id)
        # **暂停时在飞的块要复位**：取消路径不写块状态，
        # 它们会停在 `running`，断点索引和进度计数都跟着错位。
        await self._reconcile_chunks(task_id)
        job.state = task_state.STATE_PENDING
        job.detail = "已恢复"
        job.detail_key = "job.detail.resumed"
        job.detail_params = {}
        job.error = ""
        progress = await task_state.read_progress(task_id)
        await self._set_state(job, task_state.STATE_PENDING, progress,
                              "已恢复", detail_key="job.detail.resumed")
        await task_state.update_task(job.task_id,
                                     detail_key=job.detail_key,
                                     detail_params="{}")
        self._send_job_message(job)
        self._enqueue(task_id, job, "恢复")
        return True

    async def delete(self, task_id: str) -> bool:
        """删除任务。

        **对外不可逆，内部只做软删** —— MySQL 里的任务行与块记录
        置 `is_deleted = 1` 后保留，Redis 的运行时状态清掉，磁盘上的
        块笔记与下载文件留给定期巡检在确认没有引用后再清理。
        用户看到的是任务消失，数据仍可追溯。

        **删完不推那条任务消息** —— 推了的话前端 `upsert()`
        会把它重新塞回列表，卡片又出现了，还带着删之前的进度。
        删除这件事前端自己知道（它点的按钮），不需要后端再通知一次。

        Args:
            task_id: 任务 id。

        Returns:
            删除成功返回 True；任务不存在时返回 False。
        """
        job = self.get(task_id)
        if job is None:
            return False
        with self._lock:
            self._jobs.pop(task_id, None)
            if task_id in self._order:
                self._order.remove(task_id)
        # 局部导入 —— `resume` 依赖 `reader`，模块级导入会成环。
        from . import resume
        from . import upload as upload_module

        # MySQL 先软删：任务行与块记录都保留，磁盘文件由巡检清理。
        # 只有登记过的真实任务才查库；测试里直接构造的任务没有行。
        if resume.is_persisted(task_id):
            await db.soft_delete_reading_task(task_id)
        await task_state.delete_task(task_id)
        # ★ 上传反查索引也要清 ——
        # ★ 不清的话同名任务下次 `init` 会拿到旧的 `upload_id`，
        # ★ 分片续传会接到上一个任务的残留分片上。
        await upload_module.clear_task_upload_index(task_id)
        await resume.clear_chunk_manifest(task_id)
        shutil.rmtree(resume.note_dir(task_id), ignore_errors=True)
        # 下载到任务目录里的文件也要清 —— 任务删了它就是垃圾。
        shutil.rmtree(BOOKS_DIR / task_id, ignore_errors=True)
        _log("task_delete", task_id, title=job.title, owner=job.owner_id,
             state=job.state, progress=job.progress)
        return True

    async def _run(self, worker_index: int = 0) -> None:
        """worker 主循环。

        **可以有多个这样的协程** —— 每个都从同一个 `_queue` 取任务。
        一个 worker 在处理一本书时，另一个能接着取下一本，
        所以队列里第 N 个任务的等待时间取决于同时在跑几本，
        而不是前面排了几本。

        **`await queue.get()` 会让出事件循环** —— 这个循环本身
        不阻塞事件循环。

        **异常必须捕获** —— 未捕获的异常会让这个协程直接死掉，
        队列再没人消费，所有任务永远卡住。而且 asyncio 只在
        stderr 打一句 "Task exception was never retrieved"，
        服务日志里什么都没有（今天早上 worker 启动即崩就是这个原因）。

        Args:
            worker_index: worker 序号，用于日志区分是哪个 worker。

        Returns:
            无。
        """
        while True:
            # ★ 挂起点 —— 队列空时在这里挂起，CPU 零占用。
            task_id = await self._queue.get()
            try:
                job = self.get(task_id)
                if job is not None and job.state == task_state.STATE_PENDING:
                    # ★ 排队时长 —— 从入队到出队过了多久。
                    # ★ 这是「任务卡在排队」的唯一证据。
                    with self._lock:
                        queued_at = self._enqueued_at.pop(task_id, None)
                    waited_ms = int((time.monotonic() - queued_at) * 1000) \
                        if queued_at is not None else -1
                    _log("dequeue", task_id, title=job.title,
                         owner=job.owner_id, worker=worker_index,
                         waited_ms=waited_ms)
                    # ★ 这一行本身不阻塞事件循环 —— 它挂起的是【这个 Task】。
                    # ★ 每个 worker 协程各自执行这一行，各自带一本书。
                    # ★ 改动前全进程只有一个 _run() 协程，所以「同时带一本书的
                    # ★ 数量」是 1 —— 后面的任务全在等。
                    # ★ 并发度 = 同时执行这一行的 Task 数量 = worker 协程数。
                    await self._process(job)
                elif job is None:
                    _log("dequeue_skip", task_id, reason="任务不存在",
                         worker=worker_index)
                else:
                    _log("dequeue_skip", task_id, reason="状态不是 pending",
                         state=job.state, worker=worker_index)
            except Exception as exc:      # noqa: BLE001 - worker 不能死
                # 捕获后写日志并标失败 —— 不能静默吞掉，
                # 否则这个任务永远停在 pending。
                _log("worker_error", task_id,
                     error=f"{type(exc).__name__}: {exc}",
                     worker=worker_index)
                job = self.get(task_id)
                if job is not None:
                    job.error = f"{type(exc).__name__}: {exc}"
                    try:
                        await self._set_state(
                            job, task_state.STATE_FAILED, 0, job.error,
                            detail_key="job.detail.workerError")
                    except Exception as inner:   # noqa: BLE001 - 标记失败也失败
                        _log("worker_error_mark_failed", task_id,
                             error=f"{type(inner).__name__}: {inner}",
                             worker=worker_index)
            finally:
                self._queue.task_done()

    # ---------------------------------------------------------------- 执行

    @staticmethod
    def _overall_progress_for(job: Any) -> int:
        fn = getattr(job, "get_overall_progress", None)
        if callable(fn):
            return fn()
        return int(getattr(job, "progress", 0) or 0)

    async def _set_state(self, job: Job, state: str, progress: Optional[int] = None,
                         detail: str = "", detail_key: str = "",
                         detail_params: Optional[Dict[str, Any]] = None
                         ) -> None:
        """更新任务状态：内存、Redis、广播三处同步。

        **参数顺序是 `(state, progress, detail)`** —— 调用点大量用
        位置参数传进度，`progress` 必须在 `detail` 前面。

        **进度会按状态所属的阶段分开写** —— 状态本身就知道
        它属于阶段一还是阶段二，不用调用点自己判断。
        阶段一的进度到 100% 后就一直停在那儿，阶段二的进度
        从 0 开始 —— 卡片上两条进度条各走各的。

        **`detail_key` 是给界面用的翻译键** —— 后端不写死文案，
        前端按当前语言渲染。`detail` 是中文原文，只做兜底。

        Args:
            job: 任务。
            state: 新状态。
            progress: 进度百分比。`None` 表示用状态的默认值。
            detail: 状态说明（中文原文，兜底用）。
            detail_key: 状态说明的翻译键。
            detail_params: 翻译键的插值参数。
        """
        # **已重置的任务不再写回**：reset 会从 `_jobs` 移除任务并删掉
        # 它的 Redis 键与 MySQL 行，被中止的 worker 若在收尾时继续
        # `_set_state`，会把刚清掉的任务记录和进度重新写出来。
        # 测试里会直接构造没有登记到队列的 Job；只在任务原先登记过、
        # 现在被 reset 移除时才跳过，`_set_state` 自身仍可推进裸 Job。
        if getattr(job, "_purged", False):
            _log("state_skipped", job.task_id, state=state,
                 reason="taskPurged")
            return
        job.state = state
        if detail:
            job.detail = detail
        if detail_key:
            job.detail_key = detail_key
        if detail_params:
            job.detail_params = detail_params
        if progress is not None:
            job.progress = progress
        else:
            # 进度没给就用状态的默认值 —— 与 Redis 里的规则一致，
            # 否则内存和 Redis 会显示不同的进度。
            job.progress = task_state.STATE_DEFAULT_PROGRESS.get(state, 0)
        # 状态变化统一在这里记 —— 阶段切换、终态、失败都走这一条路，
        # 所以日志里能完整看到每个任务的状态轨迹。
        _log("state", job.task_id, state=state,
             progress=job.progress, owner=job.owner_id,
             title=job.title, detail=detail_key or detail)
        # **先写 MySQL，再更新 Redis 缓存**：MySQL 是持久化事实，
        # 反过来写的话，进程在两次写之间挂掉，Redis 说完成了、
        # MySQL 里却还是旧状态，对账时会把它当成未完成重跑。
        #
        # 只写已登记的任务 —— 单元测试会直接构造 `JobRunner` 与
        # `Job` 调这个方法，它们没有 `reading_task` 行，也不该依赖
        # 数据库。真实任务都经过 `_enqueue` / `register_task` /
        # `restore_from_redis`，一定有记录。
        from . import resume
        if resume.is_persisted(job.task_id):
            await db.upsert_reading_task(
                job.task_id,
                owner_id=job.owner_id,
                origin=getattr(job, "origin", task_state.ORIGIN_SEARCH),
                title=job.title,
                author=job.author,
                note_language=job.note_language,
                note_depth=job.note_depth,
                visibility=job.visibility,
                book_id=job.book_id,
                book_version_id=job.version_id,
                note_id=job.note_id,
                video_id=getattr(job, "video_id", 0) or 0,
                video_note_id=getattr(job, "video_note_id", 0) or 0,
                state=state,
                progress=self._overall_progress_for(job),
                error=job.error or "",
            )
        # Redis/下拉框读的 progress 是综合进度：阶段进度只写各自阶段键。
        # 这样进笔记阶段 stage2=0 时，下拉不再从字幕进度掉回 0%。
        await task_state.set_state(job.task_id, state, detail=detail,
                                   progress=self._overall_progress_for(job),
                                   error=job.error)
        await task_state.update_task(
            job.task_id,
            detail_key=job.detail_key,
            detail_params=json.dumps(job.detail_params, ensure_ascii=False))

        # 进度与说明按阶段分开存。
        #
        # ★ 终态不改写已经走完的阶段 ——
        # ★ `failed` 在 `STATE_STAGE` 里被归到
        # ★ `acquire`，但任务可能是在阶段二（生成笔记）失败的。
        # ★ 无条件写 `stage1_progress = 0` 会把「资源已拿到」的
        # ★ 100% 抹掉，卡片上「获取资源」那一条退回 0%，
        # ★ 看着像连书都没拿到 —— 实测（2026-12-07）：
        # ★ 一本书生成完 206 块后报 `noNotes`，
        # ★ 阶段一进度从 100% 掉到 0%。
        # ★ 失败时保留已完成的阶段，只更新失败那一段的说明。
        # **失败也写回笔记阶段**：`_set_state` 会把失败的进度记在
        # `stage2_progress`（笔记阶段），前端 Stage 3 的进度与说明
        # 才来自这里，否则 Stage 3 永远停在 0% 而 Stage 2 却写着 100%。
        if state in (task_state.STATE_FAILED, task_state.STATE_PAUSED,
                     task_state.STATE_INTERRUPTED,
                     task_state.STATE_CANCELLED):
            # 视频任务在提取字幕阶段失败/暂停时，失败段是字幕阶段，
            # 不是上传阶段 —— 选错段会把已完成的上传进度清零。
            if (getattr(job, "video_id", None)
                    and (job.stage2_progress or 0) == 0
                    and (getattr(job, "stage3_progress", None) is not None
                         or (job.stage1_progress or 0) >= 100)):
                stage = task_state.STAGE_TRANSCRIBE
            else:
                stage = (task_state.STAGE_NOTE
                         if (job.stage2_progress or 0) > 0
                         else task_state.STAGE_ACQUIRE)
        else:
            stage = task_state.STATE_STAGE.get(state)

        if stage == task_state.STAGE_ACQUIRE:
            job.stage1_progress = job.progress
            job.stage1_detail = detail or job.stage1_detail
            job.stage1_detail_key = detail_key or job.stage1_detail_key
            job.stage1_detail_params = detail_params or job.stage1_detail_params
            await task_state.write_stage_progress(
                job.task_id, task_state.STAGE_ACQUIRE, job.stage1_progress)
            await task_state.write_stage_details(
                job.task_id, stage1_detail=job.stage1_detail,
                stage1_detail_key=job.stage1_detail_key,
                stage1_detail_params=json.dumps(
                    job.stage1_detail_params, ensure_ascii=False))
        elif stage == task_state.STAGE_TRANSCRIBE:
            # 字幕提取阶段（视频任务专有）。
            # 进入这里说明资源已经到手，阶段一必须显示 100%。
            if (job.stage1_progress or 0) < 100:
                job.stage1_progress = 100
                await task_state.write_stage_progress(
                    job.task_id, task_state.STAGE_ACQUIRE, 100)
            # 失败/暂停/中断时不清零 —— 已提取的段落都已落库。
            if state not in (task_state.STATE_FAILED,
                             task_state.STATE_PAUSED,
                             task_state.STATE_INTERRUPTED,
                             task_state.STATE_CANCELLED):
                job.stage3_progress = job.progress
            job.stage3_detail = detail or job.stage3_detail
            job.stage3_detail_key = detail_key or job.stage3_detail_key
            job.stage3_detail_params = (detail_params
                                        or job.stage3_detail_params)
            await task_state.write_stage_progress(
                job.task_id, task_state.STAGE_TRANSCRIBE,
                job.stage3_progress or 0)
            await task_state.write_stage_details(
                job.task_id, stage3_detail=job.stage3_detail,
                stage3_detail_key=job.stage3_detail_key,
                stage3_detail_params=json.dumps(
                    job.stage3_detail_params, ensure_ascii=False))
        elif stage == task_state.STAGE_NOTE:
            # **进入阶段三说明前两个阶段都成功了**。
            if (job.stage1_progress or 0) < 100:
                job.stage1_progress = 100
                await task_state.write_stage_progress(
                    job.task_id, task_state.STAGE_ACQUIRE, 100)
            # 视频任务：字幕阶段已完成，它的进度条走到 100%。
            if (getattr(job, "video_id", None)
                    and getattr(job, "stage3_progress", None) is not None
                    and job.stage3_progress < 100 and state not in (
                        task_state.STATE_FAILED, task_state.STATE_PAUSED,
                        task_state.STATE_INTERRUPTED,
                        task_state.STATE_CANCELLED)):
                job.stage3_progress = 100
                await task_state.write_stage_progress(
                    job.task_id, task_state.STAGE_TRANSCRIBE, 100)
            # **进入阶段二说明阶段一成功了** —— 资源已经拿到手。
            # 阶段一的进度条要走到 100%，不然它会停在
            # 「正在检索资源」的 10% 上，看着像还没拿到书。
            if (job.stage1_progress or 0) < 100:
                job.stage1_progress = 100
                await task_state.write_stage_progress(
                    job.task_id, task_state.STAGE_ACQUIRE, 100)
            # ★ 失败、暂停与中断不清零阶段二的进度 ——
            # ★ 已经处理完的块没丢，进度要停在它停下的地方。
            if state not in (task_state.STATE_FAILED,
                             task_state.STATE_PAUSED,
                             task_state.STATE_INTERRUPTED,
                             task_state.STATE_CANCELLED):
                job.stage2_progress = job.progress
            job.stage2_detail = detail or job.stage2_detail
            job.stage2_detail_key = detail_key or job.stage2_detail_key
            job.stage2_detail_params = detail_params or job.stage2_detail_params
            await task_state.write_stage_progress(
                job.task_id, task_state.STAGE_NOTE, job.stage2_progress)
            await task_state.write_stage_details(
                job.task_id, stage2_detail=job.stage2_detail,
                stage2_detail_key=job.stage2_detail_key,
                stage2_detail_params=json.dumps(
                    job.stage2_detail_params, ensure_ascii=False))

        # 阶段字段已更新后，再把综合进度回写 Redis 与任务 HASH，
        # 保证 _set_state 入口先写的旧综合进度被最新值覆盖。
        # 注意：job.progress 保持本阶段进度（identity 侧契约），
        # 综合进度只写 Redis/MySQL 的 progress 键供下拉框读取，
        # 不回写 job.progress，否则 to_dict()["progress"] 会被
        # 折算值覆盖、与阶段进度混为一谈。
        await task_state.set_state(job.task_id, state, detail=detail,
                                   progress=self._overall_progress_for(job),
                                   error=job.error)
        # 阶段进度、阶段与说明一并落库 —— 重启后从 MySQL 恢复时
        # 卡片上两条进度条要显示重启前的样子。
        if resume.is_persisted(job.task_id):
            await db.upsert_reading_task(
                job.task_id,
                stage=task_state.STATE_STAGE.get(
                    state, task_state.STAGE_ACQUIRE),
                progress=self._overall_progress_for(job),
                stage1_progress=job.stage1_progress or 0,
                stage2_progress=job.stage2_progress or 0,
                stage3_progress=job.stage3_progress or 0,
                detail_key=job.detail_key or "",
                detail_params=json.dumps(
                    job.detail_params, ensure_ascii=False)
                if job.detail_params else "",
            )
        self._send_job_message(job)

    def _book_lock_key(self, job: Job) -> str:
        """取这个任务的串行化锁键。

        **键是「笔记所有者 + 书籍 id + 笔记语言」**，书籍 id 未知时退回书名。

        **为什么带所有者** —— 笔记属于用户自己的 `user_book`：
        同一本书同一语言，两个用户各写各的 `note` 行、各写各的
        Markdown 文件，互不相干，必须能并行。私密笔记也不占别人的名额。
        带所有者才不影响这一点。

        **为什么要锁** —— 同一用户、同一本书、同一语言的两个任务
        会写同一行 `note` 和同一个 Markdown 文件，必须串行。
        不同语言是不同行、不同文件，可以并行。

        书层的唯一约束（`book_version.file_sha256`）由写库处的
        唯一索引兜底，不靠这把锁。

        Args:
            job: 任务。

        Returns:
            锁键字符串。
        """
        identity = (f"book-{job.book_id}" if job.book_id
                    else pipeline.normalize_title(job.title))
        return f"{job.owner_id}:{identity}:{job.note_language}"

    def _book_lock(self, key: str) -> asyncio.Lock:
        """取这本书的锁，没有就建一把。

        **锁本身不会被回收** —— 任务数量有限，锁的总量也就有限；
        回收锁要处理「等锁期间锁被删掉」的竞态，收益为零。

        Args:
            key: 锁键。

        Returns:
            该书的异步锁。
        """
        lock = self._book_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._book_locks[key] = lock
        return lock

    async def _process(self, job: Job) -> None:
        """处理一本书：落库 → 检索 → 下载 → 校验 → 读书。

        阻塞的 IO 放到线程池里跑，不阻塞事件循环 ——
        否则 WebSocket 推送会被下载卡住。

        **用户确认过的任务**（Redis 里已有 `file` 且之前命中过库）
        直接从笔记阶段开始，不重复走外网检索。

        **同一本书同一语言串行处理** —— 整段流程都在那把锁里。
        落库（`book` / `book_version` / `note` 三张表的唯一键）
        与写笔记 Markdown 文件都是「查不到就插入 / 覆盖」，
        两个 worker 同时做同一本书同一语言会撞唯一键、也会把同一个
        `.md` 文件写花。不同的书、不同的用户、同一本书的不同语言
        之间完全并行。

        Args:
            job: 任务。
        """
        loop = asyncio.get_event_loop()
        lock_key = self._book_lock_key(job)
        lock = self._book_lock(lock_key)
        # ★ 锁是不是已经被别人占着 —— 占着就说明这个任务在等。
        # ★ 同一本书的第二个任务（换个语言重跑）会卡在这里。
        contended = lock.locked()
        if contended:
            _log("book_lock_wait", job.task_id, title=job.title,
                 owner=job.owner_id, lock_key=lock_key)
        async with lock:
            if contended:
                # ★ 等到了 —— 记等了多久。
                _log("book_lock_acquired", job.task_id, title=job.title,
                     owner=job.owner_id, lock_key=lock_key)
            _log("process_start", job.task_id, title=job.title,
                 owner=job.owner_id, state=job.state,
                 note_language=job.note_language,
                 note_depth=job.note_depth)
            await self._process_locked(job, loop)

    async def _process_locked(self, job: Job, loop: asyncio.AbstractEventLoop) -> None:
        """在书的锁内推进任务。

        Args:
            job: 任务。
            loop: 事件循环。
        """
        from ..llm import QuotaExhaustedError
        try:
            # 任务信息一次性写进 Redis —— 发起人、创建时间、书名都在这。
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
                "detail": "",
                "error": "",
                "created_time": int(job.created_at),
                # ★ 来源也要写 —— 它决定走哪条路，重启后靠它
                # ★ 才知道这是上传的任务还是检索的任务。
                "origin": job.origin,
                "upload_filename": job.upload_filename,
                "upload_bytes": job.upload_bytes,
                # 视频任务的身份 —— 重启后靠它知道这条任务是哪个视频的。
                "video_id": job.video_id or "",
                "video_note_id": job.video_note_id or "",
            })

            # 资源信息在 Redis —— 读一次判断走哪条路。
            resource = await task_state.read_resource(job.task_id)
            file_path = resource.get("file", "")

            # ★ 视频任务单独一条路 ——
            # ★ 文件已经在 CAS 里，不检索、不下载：
            # ★ 提取字幕，再进入共用的笔记阶段生成视频笔记。
            if job.video_id:
                await self._transcribe(job)
                return

            # ★ 上传的任务先分流 ——
            # ★ 它不能掉进检索路径。掉进去的后果是：在库里命中
            # ★ 同一本书，任务停在 `available` 等用户点「用这一本」，
            # ★ 而用户上传的文件其实还没传完。上传的任务有三种
            # ★ 情况，各走各的路。
            if job.origin == task_state.ORIGIN_UPLOAD:
                # 情况一：文件已经在了 —— 直接落库、生成笔记，
                # 不走外网检索。
                if file_path and Path(file_path).exists():
                    await self._set_state(job, task_state.STATE_VERIFIED, 100,
                                          "上传完成，资源已就位",
                                          detail_key="job.detail.uploadVerified")
                    await self._persist_book(job)
                    await self._set_state(job, task_state.STATE_NOTING, 0,
                                          "正在生成笔记",
                                          detail_key="job.detail.noting")
                    await self._read(job)
                    return

                # 情况二：文件没在位 —— 上传还没传完，或传失败了。
                #
                # ★ 先查上传登记 —— 登记还在就说明分片还在磁盘上，
                # ★ 用户可以断点续传，状态退回 `uploading`，
                # ★ 前端重新拿起这个任务继续传。
                # ★ 登记没了（过期 24 小时，或被清掉）就只剩
                # ★ 重传一条路，状态置 `unavailable`，
                # ★ 卡片上给「手动上传」按钮。
                await self._resume_upload(job)
                return

            # 用户上传的文件 —— 文件已经在了，直接落库、生成笔记，
            # 不走外网检索。
            if file_path and not job.version_id:
                await self._set_state(job, task_state.STATE_VERIFIED, 100,
                                      "上传完成，资源已就位",
                                      detail_key="job.detail.uploadVerified")
                await self._persist_book(job)
                await self._set_state(job, task_state.STATE_NOTING, 0,
                                      "正在生成笔记",
                                      detail_key="job.detail.noting")
                await self._read(job)
                return

            # 已经确认过并且文件在位 —— 直接进笔记阶段。
            if file_path and job.version_id:
                await self._set_state(job, task_state.STATE_VERIFIED, 100,
                                      "使用已确认的文件",
                                      detail_key="job.detail.usingConfirmed")
                await self._persist_note(job)
                await self._set_state(job, task_state.STATE_NOTING, 0,
                                      "正在生成笔记",
                                      detail_key="job.detail.noting")
                await self._read(job)
                return

            await self._set_state(job, task_state.STATE_SEARCHING, 10,
                                  "正在检索资源",
                                  detail_key="job.detail.searching")

            # 先查库 —— 公共库命中就不用走外网。
            hit = await self._lookup(job)
            if hit is not None:
                return

            # ★ 走专用的 IO 线程池 —— 不再用默认池。
            # ★ 默认池的 max_workers = min(32, cpu+4) 是所有阻塞调用
            # ★ 共用的；下载要占住线程整个时长，多个 worker 同时下载
            # ★ 时会互相抢名额。
            await loop.run_in_executor(self._io_pool,
                                       self._discover_and_download, job)
            if job.state in (task_state.STATE_UNAVAILABLE,
                             task_state.STATE_FAILED):
                return

            await self._set_state(job, task_state.STATE_VERIFYING, 60,
                                  "正在校验内容",
                                  detail_key="job.detail.verifying")
            await loop.run_in_executor(self._io_pool, self._verify, job)
            if job.state == task_state.STATE_FAILED:
                return

            await self._set_state(job, task_state.STATE_VERIFIED, 100,
                                  "校验通过，资源已就位",
                                  detail_key="job.detail.verified")
            await self._persist_book(job)

            await self._set_state(job, task_state.STATE_NOTING, 0,
                                  "正在生成笔记",
                                  detail_key="job.detail.noting")
            await self._read(job)
        except db.NoteQuotaError:
            # 笔记名额被占：同一视频同一语言的公开笔记名额已经用掉。
            # 复用字幕不会绕过这条规则，必须给用户明确的说明。
            await self._set_state(
                job, task_state.STATE_FAILED, 0,
                "该视频此语言的笔记名额已被占用",
                detail_key="job.detail.noteQuota")
        except QuotaExhaustedError:
            # 免费额度用尽不是故障，是产品提示 —— 引导用户配自己的 Key。
            await self._set_state(
                job, task_state.STATE_FAILED, 0,
                "免费测试额度已耗尽，请配置自己的 API Key 后继续",
                detail_key="job.detail.freeQuotaExhausted")
        except Exception as exc:  # noqa: BLE001 - 单本失败不阻断队列
            # **原始异常只进日志与 `error` 列，不进界面文案** ——
            # 界面显示的是翻译键，用户不该看到 SQLAlchemy 的堆栈信息。
            job.error = f"{type(exc).__name__}: {exc}"
            _log("task_error", job.task_id, error=job.error,
                 state=job.state)
            await self._set_state(job, task_state.STATE_FAILED, 0,
                                  "处理时出错",
                                  detail_key="job.detail.workerError")

    async def _resume_upload(self, job: Job) -> None:
        """恢复一个上传任务 —— 文件还没到位的那些。

        **上传的任务有两条恢复路，取决于分片还在不在**：

        | 情况 | 上传登记 | 结果 |
        |---|---|---|
        | 传了一半 | 还在（24 小时 TTL） | 状态退回 `uploading`，用户断点续传 |
        | 传失败或过期 | 没了 | 状态置 `unavailable`，用户重新上传 |

        **为什么不能掉进检索路径** —— 那是上一个 bug 的根因。
        上传的任务掉进 `searching` → `_lookup`，会在公共库里
        命中同一本书，任务停在 `available` 等用户点「用这一本」。
        用户明明上传了文件，却要他在一个他没上传的候选上做选择，
        而且点下去也不会处理他上传的文件。

        **重新上传挂回同一个任务** —— 用户点「手动上传」时，
        前端带着这个 `task_id` 重新走上传流程，`attach_uploaded_file`
        把文件挂回这个任务，任务卡片还是那一张。不新建任务 ——
        新建会让同一本书在列表里出现两张卡片，用户不知道该看哪张。

        Args:
            job: 任务。
        """
        from . import upload

        pending = await upload.find_upload_by_task(job.task_id)
        if pending is not None:
            # 分片还在磁盘上 —— 用户可以接着传。
            # 状态退回 `uploading`，前端看到这个状态就知道
            # 该继续传，而不是等一个不会来的进度。
            received = len(pending.get("received_slices") or [])
            total = int(pending.get("total_slices") or 0)
            await self._set_state(
                job, task_state.STATE_UPLOADING, 0,
                f"上传未完成，已收到 {received}/{total} 片，可继续上传",
                detail_key="job.detail.uploadIncomplete",
                detail_params={"received": received, "total": total})
            _log("upload_resume", job.task_id,
                 upload_id=pending.get("upload_id", ""),
                 received=received, total=total)
            return

        # 登记没了 —— 只能整个重传。
        await self._set_state(
            job, task_state.STATE_UNAVAILABLE, 0,
            "上传已中断，请重新上传文件",
            detail_key="job.detail.uploadNeedReupload")
        _log("upload_need_reupload", job.task_id, title=job.title)

    def _set_book_slug(self, job: Job) -> None:
        """设置阅读页用的书籍标识。

        **规则与 `pipeline.book_reference` 一致** —— 现在一律用
        `book.id`。以前英文书名用 slug，但 slug 不唯一：
        `The Art of Strategy` 与 `The_Art_of_Strategy` 生成同一个
        slug，链接无法区分两条 book，反查时只能打分猜一条 ——
        猜错就打开另一本书，那本书上挂的笔记看不到。

        **只有一处定规则** —— 侧边栏链接与任务卡片上的「查看笔记」
        必须指向同一个地址，规则写在两处就会漂移。

        Args:
            job: 任务。

        Returns:
            无。
        """
        job.book_slug = pipeline.book_reference({
            "id": job.book_id,
            "title": job.title,
        })
        if job.book_slug:
            asyncio.ensure_future(task_state.update_task(
                job.task_id, book_slug=job.book_slug))

    async def _persist_note(self, job: Job) -> None:
        """确保 `note` 记录存在。

        用户确认使用已命中的书时走的路径 ——
        `book` 与 `book_version` 已经在库里了，
        这里只需要把 `note` 记录准备好（`status = none`）。

        Args:
            job: 任务。
        """
        if not job.book_id or not job.version_id:
            return
        note = await pipeline.ensure_note(
            book_version_id=job.version_id,
            book_id=job.book_id,
            language=job.note_language,
            note_depth=job.note_depth,
            contributor_id=job.owner_id or None,
        )
        job.note_id = note["id"]
        await task_state.update_task(job.task_id, note_id=job.note_id)

    async def _lookup(self, job: Job) -> Optional[Dict[str, Any]]:
        """查库：公共库优先，其次用户自己的书。

        **命中且当前语言的笔记已完成 → 直接复用，不调 LLM。**

        命中但没有可用笔记 → 状态置 `available`，等用户确认。
        命中可用笔记 → 状态置 `noted`，直接展示。

        Args:
            job: 任务。

        Returns:
            命中并处理完时返回字典；未命中返回 None（继续走外网检索）。
        """
        public = await pipeline.find_public_book(job.title)
        own = await pipeline.find_own_book(job.title, job.owner_id)
        target = public or own
        if target is None:
            return None

        job.book_id = target["id"]
        self._set_book_slug(job)
        await task_state.update_task(job.task_id, book_id=target["id"])

        reusable = await pipeline.find_reusable_note(
            target["id"], job.note_language, job.owner_id)
        if reusable is not None:
            # 已有完成笔记 —— 直接复用。
            job.version_id = reusable["version"]["id"]
            job.note_id = reusable["note"]["id"]
            await task_state.write_resource(
                job.task_id,
                file=reusable["version"].get("file_path") or "",
            )
            await task_state.update_task(
                job.task_id,
                book_version_id=job.version_id,
                note_id=job.note_id,
                reused=True,
            )
            await self._set_state(job, task_state.STATE_NOTED, 100,
                                  "已复用现有笔记",
                                  detail_key="job.detail.reused")
            return {"reused": True}

        # 命中书但没有可用笔记 —— 文件已就位，等用户确认。
        versions = await db.list_book_versions(target["id"])
        if versions:
            job.version_id = versions[0]["id"]
            await task_state.write_resource(
                job.task_id, file=versions[0].get("file_path") or "")
            await task_state.update_task(job.task_id,
                                         book_version_id=job.version_id)
        await self._set_state(job, task_state.STATE_AVAILABLE, 100,
                              "找到这本书，点击确认后生成笔记",
                              detail_key="job.detail.available")
        return {"available": True}

    async def _persist_book(self, job: Job) -> None:
        """把文件落进 MySQL 三层表。

        **上传的文件与检索下载的文件来源不同** —— 上传的是
        `uploaded`，检索下载的是 `downloaded`。

        Args:
            job: 任务。
        """
        resource = await task_state.read_resource(job.task_id)
        file_path = resource.get("file", "")
        if not file_path:
            return
        uploaded = resource.get("source", "") == "用户上传"

        # **先按文件内容认书** —— 同一份文件全系统只有一个版本，
        # 命中就是同一本书，直接复用它的 `book_id`，不再按书名新建。
        # 按书名判重会把两本同名书合并、把同一本书拆开（业务逻辑第 3、4 条）。
        checksum = resource.get("sha256", "")
        existing_version = (await db.find_version_by_sha256(checksum)
                            if checksum else None)
        book = None
        if existing_version is not None:
            book = await db.fetch_book(int(existing_version["book_id"]))
        if book is None:
            book = await pipeline.ensure_book(
                owner_id=job.owner_id,
                title=job.title,
                author=job.author,
                visibility=job.visibility,
            )
        else:
            await db.link_user_book(job.owner_id, int(book["id"]),
                                    role="owner", visibility=job.visibility)
        job.book_id = book["id"]
        self._set_book_slug(job)

        # **版本语言取书自身的语言** —— 旧实现写的是
        # `job.author and "en" or "cn"`，用「有没有作者」推断语言：
        # 有作者就当英文版，没作者就当中文版。中文书的作者字段
        # 一旦填上就被标成英文版。
        version_language = book.get("book_language") or "cn"

        version = await pipeline.ensure_version(
            book_id=book["id"],
            owner_id=job.owner_id,
            file_path=file_path,
            language=version_language,
            # 版本标识跟着实际语言走 —— 旧实现硬编码 `"en"`，
            # 中文书的版本标签也写成「原始文件（英文）」。
            version_label=pipeline.version_label_for(
                version_language, uploaded=uploaded),
            source_type="uploaded" if uploaded else "downloaded",
            source=resource.get("source", ""),
            source_url=resource.get("source_url", ""),
            license=resource.get("license", ""),
            uploader_id=job.owner_id,
            # 上传链路已边写边算过 —— 不再重读文件。
            checksum=resource.get("sha256", ""),
        )
        job.version_id = version["id"]

        note = await pipeline.ensure_note(
            book_version_id=version["id"],
            book_id=book["id"],
            language=job.note_language,
            note_depth=job.note_depth,
            contributor_id=job.owner_id or None,
        )
        job.note_id = note["id"]

        await task_state.update_task(
            job.task_id,
            book_id=job.book_id,
            book_version_id=job.version_id,
            note_id=job.note_id,
        )

    def _discover_and_download(self, job: Job) -> None:
        """检索并下载。

        **资源信息写进 Redis** —— `file`、`source`、`source_url`、
        `bytes` 不在 `Job` 对象里。写完再读回来给后面的阶段用。

        Args:
            job: 任务。
        """
        from ..discover import discover
        from ..fetcher import download, make_session
        from ..pipeline import download_candidate, find_existing_file

        session = make_session()
        existing = find_existing_file(job.title)
        if existing:
            # 等写入落地 —— 下一阶段要读这个路径。
            pending = self._write_resource_async(
                job.task_id,
                file=str(existing),
                source="本地已有",
                bytes=existing.stat().st_size,
            )
            if pending is not None:
                pending.result(timeout=10)
            return

        found = discover(session, job.title, job.author, "")
        candidates = found.get("candidates", [])
        if not candidates:
            job.detail = "未找到可下载的完整文件"
            self._set_state_sync(job, task_state.STATE_UNAVAILABLE, 0,
                                 job.detail,
                                 detail_key="job.detail.noCandidate")
            return

        from ..logging_setup import RunLogger
        logger = RunLogger()
        # **下载到任务自己的目录** —— 不同用户处理同一本书时
        # 各自下载同一个文件名，共用一个目录会互相覆盖，
        # 一个任务失败时的清理还会删掉另一个任务正在读的文件。
        dest_dir = BOOKS_DIR / job.task_id
        for index, cand in enumerate(candidates[:3]):
            # 下载阶段 20-55% —— 按候选逐个推进。
            progress = 20 + int(35 * (index + 1) / 3)
            self._set_state_sync(job, task_state.STATE_DOWNLOADING, progress,
                                 f"正在下载候选 {index + 1}/{min(3, len(candidates))}",
                                 detail_key="job.detail.downloadingCandidate",
                                 detail_params={
                                     "index": index + 1,
                                     "total": min(3, len(candidates)),
                                 })
            got = download_candidate(session, cand, job.title, job.author,
                                     dest_dir, logger)
            if got:
                # **下载到的文件迁进正式存储区** —— 它现在躺在
                # `books/{task_id}/` 里，删任务时会被整目录 rmtree。
                # 按内容寻址迁移后，同一份内容不会因为两个任务
                # 各下载一次而存两份。
                #
                # 迁移失败不阻断流程 —— 退回临时路径，落库那边
                # 仍能算校验和，只是文件暂时不在正式区。
                file_path = got.get("path", "")
                checksum = str(got.get("sha256") or "")
                if file_path and checksum:
                    try:
                        official = storage.promote(
                            Path(file_path), checksum,
                            Path(file_path).suffix.lower())
                        file_path = str(official)
                    except OSError:
                        pass
                # 等写入落地 —— 下一阶段（校验、落库）要读这些字段。
                pending = self._write_resource_async(
                    job.task_id,
                    file=file_path,
                    source=got.get("source", ""),
                    source_url=got.get("source_url", ""),
                    bytes=int(got.get("bytes", 0) or 0),
                    sha256=checksum,
                )
                if pending is not None:
                    pending.result(timeout=10)
                return
        job.detail = "所有候选都下载或校验失败"
        self._set_state_sync(job, task_state.STATE_UNAVAILABLE, 0, job.detail,
                             detail_key="job.detail.allCandidatesFailed")

    def _verify(self, job: Job) -> None:
        """校验已下载的文件。

        Args:
            job: 任务。
        """
        from ..fetcher import verify_file
        resource = self._read_resource_sync(job.task_id)
        file_path = resource.get("file", "")
        if not file_path:
            job.detail = "没有文件可校验"
            self._set_state_sync(job, task_state.STATE_FAILED, 0, job.detail,
                                 detail_key="job.detail.noFileToVerify")
            return
        path = Path(file_path)
        result = verify_file(path, {"title": job.title,
                                    "author": job.author})
        status = result.get("status", "")
        if status not in ("ok", "correct", "match"):
            job.detail = result.get("detail", "内容校验不通过")
            self._set_state_sync(job, task_state.STATE_FAILED, 0, job.detail,
                                 detail_key="job.detail.verifyFailed")
            return
        # 等写入落地 —— 落库阶段要读 `license`。
        pending = self._write_resource_async(
            job.task_id, license=result.get("license", ""))
        if pending is not None:
            pending.result(timeout=10)

    # ------------------------------------------------------------------ 视频

    async def _transcribe(self, job: Job) -> None:
        """视频任务：提取字幕（内嵌字幕优先，其次 ASR），然后生成笔记。

        **线程边界**：PyAV 解码与 Whisper 推理都是阻塞的，
        全部丢进只有 2 个线程的 `_asr_pool`；每段字幕的落库与广播
        必须回到事件循环，否则 WebSocket 的 `write_message`
        会在错误的线程上执行。

        **断点续传**：`video_transcript.segment_done` 记录已落库段数。
        重跑时从这一段之后继续，已有段落不重复写。

        Args:
            job: 视频任务。

        Returns:
            无。
        """
        from . import transcribe

        self._segment_checkpoint_at = time.monotonic()
        # 锁的续期信息：拿到锁后填，提取结束清空。先置空，
        # 复用路径与提前失败时 `_renew_transcribe_lock` 是空操作。
        self._current_transcribe_lock = None
        resource = await task_state.read_resource(job.task_id)
        file_path = Path(resource.get("file", ""))
        if not file_path or not file_path.exists():
            await self._set_state(job, task_state.STATE_FAILED, 0,
                                  "视频文件不存在",
                                  detail_key="job.detail.noReadableFile")
            return

        await self._set_state(job, task_state.STATE_TRANSCRIBING, 0,
                              "正在探测字幕流",
                              detail_key="job.detail.probing")
        _log("video_transcribe_start", job.task_id, video_id=job.video_id,
             owner=job.owner_id, language=job.note_language,
             file=str(file_path), bytes=file_path.stat().st_size)
        loop = asyncio.get_running_loop()
        try:
            streams = await loop.run_in_executor(
                self._asr_pool, transcribe.probe_subtitle_streams, file_path)
        except transcribe.TranscriptionUnavailable as exc:
            # 缺可选依赖是环境问题，说明里要能指导用户装什么。
            await self._set_state(job, task_state.STATE_FAILED, 0, str(exc),
                                  detail_key="job.detail.asrUnavailable")
            return
        except Exception as exc:      # noqa: BLE001 - 损坏文件也是失败
            _log("video_unreadable", job.task_id,
                 error=f"{type(exc).__name__}: {exc}")
            await self._set_state(job, task_state.STATE_FAILED, 0,
                                  "无法读取视频",
                                  detail_key="job.detail.videoUnreadable")
            return

        # 视频基本信息：语言、时长。时长用来估算进度。
        try:
            media = await loop.run_in_executor(
                self._asr_pool, transcribe.probe_media_info, file_path)
        except Exception:             # noqa: BLE001 - 信息缺失不影响转录
            media = {"duration_ms": 0, "language": "und"}

        # 内嵌字幕优先匹配视频自身的语言，再退到笔记语言。
        stream = transcribe.choose_subtitle_stream(
            streams, [media.get("language") or "", job.note_language or ""])

        # **记录的是字幕/音轨的语言，不是笔记语言**：转录文本本身
        # 是什么语言由视频说了算；`note_language` 只是笔记与译文的
        # 目标语言，拿它当转录语言会让中文字幕挂上 en 的标签。
        source_language = ((stream or {}).get("language")
                           or media.get("language") or "und")
        job.transcript_language = source_language

        # **同一视频同一语言只允许一个提取者**：两把任务同时写同一个
        # JSONL 会交错损坏，断点截断还会删掉对方的段。锁按
        # 「视频 + 源语言」而不是按用户 —— 字幕是内容层，全局共享。
        lock_key = redis_client.transcribe_lock_key(job.video_id,
                                                    source_language)
        lock_token = f"{job.task_id}:{uuid.uuid4().hex}"
        lock_ttl_ms = 10 * 60 * 1000
        waited = False
        while not await redis_client.acquire_lock(lock_key, lock_token,
                                                 lock_ttl_ms):
            # **先看对方是不是已经提取完**：完整字幕可以被并发只读复用，
            # 不必继续等锁走一遍翻译与笔记。
            if await self._reuse_transcript_if_complete(job, source_language):
                return
            if not waited:
                waited = True
                _log("transcribe_lock_wait", job.task_id,
                     video_id=job.video_id, language=source_language,
                     lock_key=lock_key)
                await self._set_state(job, task_state.STATE_TRANSCRIBING, 0,
                                      "等待同一视频的字幕提取",
                                      detail_key="job.detail.waitingLock")
            # **复用持锁者的进度**：字幕是只读共享的内容，
            # 等锁的任务没必要显示 0%，把对方已经落盘的进度显示出来。
            await self._mirror_transcript_progress(job, source_language)
            if await task_state.is_cancelled(job.task_id):
                _log("transcribe_lock_cancelled", job.task_id,
                     lock_key=lock_key)
                return
            await asyncio.sleep(1.0)
        _log("transcribe_lock_acquired", job.task_id,
             video_id=job.video_id, language=source_language,
             waited=waited)
        # 锁的续期信息挂在实例上，提取过程中每段检查点时续期一次。
        self._current_transcribe_lock = {
            "key": lock_key, "token": lock_token,
            "ttl_ms": lock_ttl_ms, "last_renew": time.monotonic(),
        }
        try:
            await self._transcribe_locked(
                job, file_path=file_path, stream=stream, media=media,
                source_language=source_language, streams=streams)
        finally:
            self._current_transcribe_lock = None
            await redis_client.release_lock(lock_key, lock_token)

    async def _renew_transcribe_lock(self) -> None:
        """续期当前任务持有的字幕锁。

        **长视频的 ASR 远超锁的 TTL**：不续期的话锁会在识别中途过期，
        第二个任务拿到锁并截断同一个 JSONL。续期只在持有者仍是自己时
        生效（Lua 比较 token），所以过期被抢走后不会误续。

        Returns:
            无。
        """
        current = getattr(self, "_current_transcribe_lock", None)
        if not current or not current.get("key"):
            return
        now = time.monotonic()
        # 每 TTL 的三分之一续一次就够，不必每次检查点都发命令。
        if now - current["last_renew"] < current["ttl_ms"] / 1000 / 3:
            return
        renewed = await redis_client.renew_lock(current["key"],
                                                current["token"],
                                                current["ttl_ms"])
        current["last_renew"] = now
        if not renewed:
            _log("transcribe_lock_lost", current["key"])

    async def _mirror_transcript_progress(self, job: Job,
                                         source_language: str) -> None:
        """等锁期间显示持锁任务的共享字幕进度。

        **读「视频+源语言」的共享进度键**：持锁任务每段都写同一份，
        与笔记语言无关，等锁任务不管中文还是英文都读到同一个百分比。
        读不到时保持「等待」说明不变。

        Args:
            job: 等待中的任务。
            source_language: 字幕/音轨语言。

        Returns:
            无。
        """
        job.transcript_language = source_language
        percent = await redis_client.read_transcript_progress(
            job.video_id, source_language)
        if percent is None:
            return
        percent = min(99, max(1, percent))
        if job.stage3_progress == percent and job.state == task_state.STATE_TRANSCRIBING:
            return
        await self._set_state(job, task_state.STATE_TRANSCRIBING, percent,
                              f"已提取 {percent}% 字幕")

    async def _reuse_transcript_if_complete(self, job: Job,
                                            source_language: str) -> bool:
        """等锁期间：完整字幕已存在时直接复用，不再等锁。

        **字幕是只读共享的内容**：持锁者写完最后一段并标记 complete 后，
        等锁的任务没有任何理由继续排队，直接走翻译与笔记。

        Args:
            job: 等待中的任务。
            source_language: 字幕/音轨语言。

        Returns:
            已复用返回 True；还没有完整字幕返回 False。
        """
        transcript = await self._find_complete_transcript(
            job.video_id, source_language)
        if transcript is None:
            return False
        await self._reuse_transcript(job, transcript, source_language)
        return True

    async def _reuse_transcript(self, job: Job, transcript: Dict[str, Any],
                                source_language: str) -> None:
        """复用一条已完成的转录：广播状态、补译文、生成笔记。

        Args:
            job: 任务。
            transcript: `video_transcript` 记录。
            source_language: 字幕/音轨语言。

        Returns:
            无。
        """
        transcript_id = int(transcript["id"])
        transcript_path = Path(transcript.get("file_path") or "")
        _log("transcript_reused", job.task_id,
             transcript_id=transcript_id, language=source_language,
             segments=transcript.get("segment_total") or 0,
             file=str(transcript_path))
        await self._set_state(job, task_state.STATE_TRANSCRIBED, 100,
                              "复用已有字幕",
                              detail_key="job.detail.transcriptReused")
        # 字幕翻译默认不自动执行：`_translate_subtitles` 只留作接口，
        # 任务链路不再调用它，正常流程只产出原文字幕与笔记。
        await self._read_video_note(job, transcript_id)

    async def _transcribe_locked(self, job: Job, *,
                                 file_path: Path,
                                 stream: Optional[Dict[str, Any]],
                                 media: Dict[str, Any],
                                 source_language: str,
                                 streams: List[Dict[str, Any]]) -> None:
        """拿到字幕提取锁之后真正干活。

        **进锁后重新读一次转录记录**：等锁期间别的任务可能已经提取完，
        这时直接复用，不再重复解码。

        Args:
            job: 任务。
            file_path: 视频文件路径。
            stream: 选中的内嵌字幕流；没有时为 None。
            media: 媒体信息（语言、时长）。
            source_language: 字幕/音轨语言。
            streams: 探测到的全部字幕流（只用于日志）。

        Returns:
            无。
        """
        from . import transcribe

        loop = asyncio.get_running_loop()
        transcript = await self._find_complete_transcript(
            job.video_id, source_language)
        if transcript is not None:
            await self._reuse_transcript(job, transcript, source_language)
            return

        transcript = await db.upsert_video_transcript(
            job.video_id, language=source_language,
            source="asr", status="partial",
            contributor_id=job.owner_id or None)
        transcript_id = int(transcript["id"])
        # **旧记录里的段数不可信**：字幕文件可能已被删掉或换了位置，
        # 断点续传只能基于磁盘上真实存在的段数。
        transcript_path = self._video_transcript_path(job, source_language)
        start_index = min(int(transcript.get("segment_done") or 0),
                          len(transcript_store.read_segments(
                              transcript_path)))
        # **字幕的权威副本在磁盘**：一条 JSONL 一行一段，MySQL 只记
        # 元数据与检查点。路径先落下，Redis 过期后也能按它重建缓存。
        writer = transcript_store.TranscriptWriter(transcript_path,
                                                  start_index)
        await db.upsert_video_transcript(
            job.video_id, language=source_language,
            file_path=str(transcript_path), segment_done=start_index)

        _log("video_probe", job.task_id, streams=len(streams),
             chosen=(stream or {}).get("index", ""),
             codec=(stream or {}).get("codec", ""),
             language=(stream or {}).get("language", ""),
             duration_ms=media.get("duration_ms", 0),
             transcript_id=transcript_id, resume_from=start_index)
        if stream is not None:
            await self._set_state(job, task_state.STATE_TRANSCRIBING, 5,
                                  "发现内嵌字幕，正在提取",
                                  detail_key="job.detail.extractEmbedded")
            source = "embedded_subtitle"
            if await task_state.is_cancelled(job.task_id):
                # 暂停在提取前：不启动解码，保持 partial 等下次续跑。
                _log("transcribe_cancelled_before_decode", job.task_id)
                return
            try:
                # **不在事件循环里直接解码**：PyAV demux 是阻塞的。
                # `extract_embedded_subtitles` 返回异步流：每段在线程池
                # 解出后，`_consume_segments` 用 `async for` 取到这一段，
                # 处理完才取下一段；段与段之间检查取消标记。
                # 续传时跳过已落盘的段，序号从 `start_index` 接着数。
                segments = transcribe.extract_embedded_subtitles(
                    file_path, stream["index"], skip_segments=start_index,
                    executor=self._asr_pool)
            except Exception as exc:  # noqa: BLE001 - 损坏的字幕流
                _log("embedded_subtitle_failed", job.task_id,
                     error=f"{type(exc).__name__}: {exc}")
                await self._set_state(job, task_state.STATE_FAILED, 0,
                                      "字幕流无法解码",
                                      detail_key="job.detail.videoUnreadable")
                return
            await self._consume_segments(
                job, transcript_id, segments, start_index,
                duration_ms=int(media.get("duration_ms") or 0),
                writer=writer)
        else:
            await self._set_state(job, task_state.STATE_TRANSCRIBING, 3,
                                  "未发现内嵌字幕，正在解码音轨",
                                  detail_key="job.detail.extractAudio")
            audio_path = await loop.run_in_executor(
                self._asr_pool, self._asr_temp_path, job)
            _log("video_audio_extract_start", job.task_id,
                 target=str(audio_path))
            audio_ms = await loop.run_in_executor(
                self._asr_pool, transcribe.extract_audio_track,
                file_path, audio_path)
            _log("video_audio_extract_done", job.task_id,
                 audio_ms=audio_ms,
                 bytes=(audio_path.stat().st_size
                        if audio_path.exists() else 0))
            if audio_ms <= 0:
                await self._set_state(job, task_state.STATE_FAILED, 0,
                                      "视频没有音轨，也没有字幕",
                                      detail_key="job.detail.noAudio")
                return
            source = "asr"
            if not await self._consume_asr(job, transcript_id, audio_path,
                                           audio_ms, start_index,
                                           writer=writer,
                                           source_language=media.get(
                                               "language") or ""):
                return

        # **被中止（暂停或重置）就别标记完成、也别进笔记阶段**：
        # 半截字幕标成 complete 会让下一个任务直接复用残缺结果，
        # 重置掉的任务更不该继续生成笔记。
        if await task_state.is_cancelled(job.task_id):
            _log("transcribe_cancelled_before_finish", job.task_id,
                 source=source)
            return
        await self._finish_transcript(job, transcript_id, transcript_path,
                                      writer, source)

    async def _finish_transcript(self, job: Job, transcript_id: int,
                                 transcript_path: Path,
                                 writer: transcript_store.TranscriptWriter,
                                 source: str) -> None:
        """收尾：校验字幕文件、写回 MySQL、翻译、进入笔记阶段。

        Args:
            job: 任务。
            transcript_id: 转录 id。
            transcript_path: 字幕 JSONL 路径。
            writer: 字幕写入器。
            source: 字幕来源（`asr` / `embedded_subtitle`）。

        Returns:
            无。
        """
        # **完成即校验**：文件刷盘、计算大小与 SHA256、数出总段数，
        # 一并写回 MySQL。此后字幕只从文件读。
        metadata = writer.finalize()
        await db.upsert_video_transcript(
            job.video_id, language=job.transcript_language or "und",
            source=source, status="complete",
            segment_done=metadata["segment_total"],
            completed_time=datetime.now(), **metadata)
        await redis_client.write_transcript_progress(
            job.video_id, job.transcript_language or "und", 100)
        await self._set_state(job, task_state.STATE_TRANSCRIBED, 100,
                              "字幕提取完成",
                              detail_key="job.detail.transcribed")

        # 字幕翻译默认不自动执行：`_translate_subtitles` 只留作接口，
        # 任务链路不再调用它，正常流程只产出原文字幕与笔记。

        # 转录完成后接着走笔记阶段 —— 后端自己推进，不用前端再触发。
        await self._read_video_note(job, transcript_id)

    async def _translate_subtitles(self, job: Job, transcript_id: int,
                                   transcript_path: Path) -> None:
        """给字幕补译文，写进译文 JSONL（仅预留接口，任务链路不自动调用）。

        需要双语字幕时由调用方显式触发；默认任务流程在字幕提取完成后
        直接进入笔记阶段，不翻译、不烧 LLM 额度。

        Args:
            job: 任务。
            transcript_id: 转录 id。
            transcript_path: 字幕 JSONL 路径。
        """
        target = (job.note_language or "").strip()
        if not target or self._llm_client is None:
            return
        if await task_state.is_cancelled(job.task_id):
            _log("subtitle_translate_skipped", job.task_id,
                 reason="cancelled")
            return
        from . import subtitle_translate
        try:
            written = await subtitle_translate.translate_segments(
                self._llm_client, transcript_path, target,
                # 每批译文写入前检查一次暂停：翻译会调几十次 LLM，
                # 不检查的话「暂停」之后还会继续烧额度。
                should_stop=lambda: self._is_cancelled_sync(job.task_id),
                send_translation=lambda index, translation:
                self._send_translation_segment(job, index, translation))
        except Exception as exc:  # noqa: BLE001 - 翻译失败不该拖垮任务
            _log("subtitle_translate_failed", job.task_id,
                 error=f"{type(exc).__name__}: {exc}")
            return
        _log("subtitle_translate_done", job.task_id,
             language=target, segments=written)

    async def _consume_segments(self, job: Job, transcript_id: int,
                                segments, start_index: int,
                                duration_ms: int,
                                writer: transcript_store.TranscriptWriter
                                ) -> None:
        """用 `async for` 逐段消费内嵌字幕异步流并落库。

        每段的流向是确定的、单个的：
        线程池解出这一段 -> `async for` 取到这一段 -> `_record_segment`
        写盘并经 `_send_transcript_segment` 推给任务所有者的浏览器连接
        -> 回到循环取下一段。没有先攒列表再推送的步骤。

        `segments` 既可是 `transcribe.extract_embedded_subtitles(...)`
        返回的异步流，也可是测试传入的普通可迭代对象（列表）；
        后者包成异步流统一走同一条逐段路径。

        Args:
            job: 任务。
            transcript_id: 转录 id。
            segments: 内嵌字幕异步流（或测试用可迭代对象）。
            start_index: 起始段序号（断点续传）。
            duration_ms: 视频总时长，用于估算进度；0 表示未知。
            writer: 字幕文件的缓冲写入器。

        Returns:
            无。
        """
        index = start_index
        _log("segments_consume_start", job.task_id,
             transcript_id=transcript_id, from_index=start_index,
             duration_ms=duration_ms)

        class _IterableStream:
            """把测试传入的普通可迭代对象包成异步流（逐个交给 async for）。"""

            def __init__(self, source):
                self._iterator = iter(source)

            def __aiter__(self):
                return self

            async def __anext__(self):
                try:
                    return next(self._iterator)
                except StopIteration:
                    raise StopAsyncIteration

        if hasattr(segments, "__aiter__"):
            segment_stream = segments
        else:
            segment_stream = _IterableStream(segments)
        try:
            async for segment in segment_stream:
                if await task_state.is_cancelled(job.task_id):
                    break
                await self._record_segment(
                    job, transcript_id, writer, {
                        "segment_index": index,
                        "start_ms": segment.start_ms,
                        "end_ms": segment.end_ms,
                        "text": segment.text,
                        "speaker": segment.speaker,
                    }, index + 1, duration_ms)
                index += 1
        finally:
            # 提前停下时关掉底层容器/工作线程，再把已产出的字幕刷到磁盘。
            aclose = getattr(segment_stream, "aclose", None)
            if aclose is not None:
                await aclose()
            writer.flush(sync=True)
            await self._checkpoint(job, transcript_id, index)
        _log("segments_consume_done", job.task_id,
             segments=index - start_index, total=index)

    async def _record_segment(self, job: Job, transcript_id: int,
                              writer: transcript_store.TranscriptWriter,
                              segment: Dict[str, Any], index: int,
                              duration_ms: int) -> None:
        """记下一段字幕：缓存、写盘、推给所有者连接、推进度。

        **三件事的粒度不同，不要混在一起**：

        - 推送与进度：**每段都做**。用户要看到字幕一条条出现、
          进度条连续前进，攒批只会让人觉得卡死。
        - 磁盘刷写：**批量**。每段都 `write()` 进文件缓冲区，
          但只在累积约 50 段或距上次 1～2 秒时 `flush()`。
        - MySQL 检查点：**批量**。它只是断点续传的依据，
          每段都写等于把数据库变成瓶颈。

        Args:
            job: 任务。
            transcript_id: 转录 id。
            writer: 字幕文件的缓冲写入器。
            segment: 字幕段。
            index: 已处理的段数（含本段）。
            duration_ms: 视频总时长。

        Returns:
            无。
        """
        raw = json.dumps(segment, ensure_ascii=False)
        await redis_client.buffer_transcript_segment(job.task_id, raw)
        writer.append(segment)
        # 一条字幕只写一条 WS 消息：传单个 dict，禁止再包成列表。
        self._send_transcript_segment(job, segment)
        await self._advance_progress(job, index, duration_ms, writer)
        if (writer.should_flush()
                or time.monotonic() - self._segment_checkpoint_at
                >= SEGMENT_FLUSH_SECONDS):
            writer.flush()
            await self._checkpoint(job, transcript_id, index)

    async def _advance_progress(self, job: Job, index: int,
                                duration_ms: int,
                                writer: transcript_store.TranscriptWriter
                                ) -> None:
        """每段都推进前端进度条（只写 Redis，不写 MySQL）。

        Args:
            job: 任务。
            index: 已处理的段数。
            duration_ms: 视频总时长。
            writer: 字幕写入器（提供最后一段的结束时间）。

        Returns:
            无。
        """
        if duration_ms > 0:
            percent = min(99, max(1, int(100 * writer.last_end_ms
                                       / duration_ms)))
        else:
            percent = min(99, 5 + index)
        job.state = task_state.STATE_TRANSCRIBING
        job.stage3_progress = percent
        job.progress = percent
        job.stage3_detail = f"已提取 {index} 段字幕"
        job.stage3_detail_key = "job.detail.transcribingSegments"
        job.stage3_detail_params = {"count": index}
        await task_state.write_stage_progress(
            job.task_id, task_state.STAGE_TRANSCRIBE, percent)
        # 综合进度同步进任务总进度键（下拉/重连快照读它）
        await task_state.write_progress(
            job.task_id, job.get_overall_progress())
        await task_state.update_task(
            job.task_id, progress=job.get_overall_progress(),
            stage3_progress=percent)
        # 共享字幕进度：同视频所有语言的任务等锁时读这份
        language = job.transcript_language or "und"
        await redis_client.write_transcript_progress(
            job.video_id, language, percent)
        self._send_job_message(job)

    async def _checkpoint(self, job: Job, transcript_id: int,
                          index: int) -> None:
        """把进度检查点写回 MySQL（批量，不逐段）。

        **只写计数**，不逐段插入：`segment_done` 是断点续传的依据，
        字幕正文在磁盘文件里。

        Args:
            job: 任务。
            transcript_id: 转录 id。
            index: 已处理的段数。

        Returns:
            无。
        """
        self._segment_checkpoint_at = time.monotonic()
        # **任务已被重置就不要再写**：reset 会从 `_jobs` 移除任务并删掉
        # 进度键，worker 若在收尾时仍写检查点，等于把刚删的记录复活。
        if self.get(job.task_id) is not job:
            _log("segments_checkpoint_skipped", job.task_id,
                 reason="taskPurged", upto_index=index)
            return
        # 提取还在继续，顺手给字幕锁续期，防止长视频中途锁过期。
        await self._renew_transcribe_lock()
        await db.upsert_video_transcript(
            job.video_id, language=job.transcript_language or "und",
            segment_done=index)
        _log("segments_checkpoint", job.task_id,
             transcript_id=transcript_id, upto_index=index)

    async def _consume_asr(self, job: Job, transcript_id: int,
                           audio_path: Path, audio_ms: int,
                           start_index: int,
                           writer: transcript_store.TranscriptWriter,
                           source_language: str = "") -> bool:
        """用 `async for` 逐段消费 ASR 异步流并落库。

        每段的流向是确定的、单个的：
        工作线程识别出这一段 -> 经队列交回事件循环 -> `transcribe_speech`
        的 `async for` 取到这一段 -> `_record_segment` 写盘并推送
        -> 回到循环取下一段。

        队列在这里只做线程到事件循环的逐段交接（线程不能直接
        `await` 事件循环里的落库代码），它不是攒批缓存：
        线程放入一段，事件循环立刻取走处理。

        Args:
            job: 任务。
            transcript_id: 转录 id。
            audio_path: 16k 单声道 WAV。
            audio_ms: 音频时长。
            start_index: 起始段序号。
            writer: 字幕文件的缓冲写入器。
            source_language: 音轨的语言（来自容器元数据）。给了就按它
                转写；空串表示交给模型自动判定。

        Returns:
            正常跑完返回 True；识别失败返回 False（状态已置为失败）。
        """
        from . import transcribe

        def handle_asr_info(info: Dict[str, Any]) -> None:
            """在事件循环里记录 ASR 元信息（语言、置信度、时长等）。"""
            if "raw" in info:
                # 裸数据至少一条（第一段），带模型给的原始字段。
                _log("asr_segment_raw", job.task_id,
                     json=json.dumps(info["raw"], ensure_ascii=False))
            else:
                _log("asr_info", job.task_id, **info)

        _log("asr_start", job.task_id, transcript_id=transcript_id,
             audio_ms=audio_ms, from_index=start_index,
             file=str(audio_path))
        index = start_index
        speech_stream = None
        try:
            speech_stream = transcribe.transcribe_speech(
                    audio_path, source_language,
                    should_stop=lambda: self._is_cancelled_sync(job.task_id),
                    handle_info=handle_asr_info,
                    skip_segments=start_index,
                    executor=self._asr_pool)
            async for segment in speech_stream:
                await self._record_segment(
                    job, transcript_id, writer, {
                        "segment_index": index,
                        "start_ms": segment.start_ms,
                        "end_ms": segment.end_ms,
                        "text": segment.text,
                        "speaker": segment.speaker,
                    }, index + 1, audio_ms)
                index += 1
        except Exception as exc:  # noqa: BLE001 - 识别失败状态在任务层呈现
            _log("asr_failed", job.task_id,
                 error=f"{type(exc).__name__}: {exc}")
            # 失败也保留已产出的字幕：刷盘并记下检查点。
            if speech_stream is not None:
                await speech_stream.aclose()
            writer.flush(sync=True)
            await self._checkpoint(job, transcript_id, index)
            await self._set_state(job, task_state.STATE_FAILED, 0,
                                  "字幕识别失败",
                                  detail_key="job.detail.asrFailed")
            return False
        if speech_stream is not None:
            await speech_stream.aclose()
        writer.flush(sync=True)
        await self._checkpoint(job, transcript_id, index)
        _log("asr_done", job.task_id, segments=index - start_index,
             total=index)
        # 临时 WAV 用完即删。
        try:
            audio_path.unlink(missing_ok=True)
        except OSError:
            pass
        return True

    def _asr_temp_path(self, job: Job) -> Path:
        """音轨临时文件路径。

        Args:
            job: 任务。

        Returns:
            路径（目录不存在时创建）。
        """
        from . import resume
        directory = resume.NOTES_STATE_DIR / job.task_id
        directory.mkdir(parents=True, exist_ok=True)
        return directory / "audio.wav"

    def _is_cancelled_sync(self, task_id: str) -> bool:
        """同步查暂停标记（字幕线程里调用）。

        **线程里不能 await 异步 Redis 客户端**，所以用同步连接
        直接读 `cancel_key`。标记由 `cancel()` 通过
        `task_state.request_cancel` 写入 Redis，这里读的是同一份事实，
        不存在内存副本不同步的问题。

        **Redis 不可读时按「未暂停」处理**：读失败就停下会让一个
        网络抖动直接吞掉整段转录；暂停按钮本来就允许延迟生效。

        Args:
            task_id: 任务 id。

        Returns:
            已请求暂停返回 True。
        """
        from redis import Redis

        from .redis_client import cancel_key, redis_host, redis_port
        # 异步客户端背后的连接参数就是这些；同步客户端直接连同一个
        # 实例、读同一个键。不在这里 await 任何东西。
        client = Redis(host=redis_host(), port=redis_port())
        try:
            return bool(client.exists(cancel_key(task_id)))
        except Exception:              # noqa: BLE001 - 读失败不阻断转录
            return False
        finally:
            client.close()

    def _send_transcript_segment(self, job: Job, segment: Dict[str, Any]
                              ) -> None:
        """把一条新字幕写进任务所有者的浏览器 WebSocket 连接（服务端单向推送）。

        **强制单条语义**：参数是单个 segment，payload 用 `segment` 字段，
        不再提供 `segments` 数组。一次 WebSocket 写入只携带一条字幕。

        Args:
            job: 任务。
            segment: 这一条字幕，含 `segment_index` / `start_ms` / `text`。

        Returns:
            无。
        """
        payload = {
            "type": "transcript",
            "task_id": job.task_id,
            "video_id": job.video_id,
            # 单条字幕对象，不是数组。
            "segment": segment,
        }
        _log("ws_transcript_segment_sent", job.task_id,
             task=job.task_id,
             video_id=job.video_id,
             segment_index=segment.get("segment_index"))
        with self._lock:
            clients = [(cid, c) for cid, c in
                       self._client_message_callbacks.items()]
        for _connection_id, client in clients:
            if not client["owner_id"] or not _job_visible_to(job, client["owner_id"]):
                continue
            try:
                client["callback"](payload)
            except Exception as exc:  # noqa: BLE001 - 一个连接出错不影响其他
                print(f"[pawread] 推送字幕失败 "
                      f"task={job.task_id}: "
                      f"{type(exc).__name__}: {exc}", flush=True)

    def _send_note_delta(self, job: Job, chunk_index: int,
                              text: str) -> None:
        """把一条笔记增量写进任务所有者的浏览器 WebSocket 连接（服务端单向推送）。

        与 `_send_transcript_segment` 同一条 WebSocket 连接、同一种
        客户端注册表，只是消息类型不同：

            {"type": "note_delta", "task_id": ..., "chunk_index": 0,
             "text": "增量片段"}

        **按 `chunk_index` 分流**：块是并发跑的，多个块的增量会交错
        到达，前端必须按块归位，不能当成一条连续文本。

        Args:
            job: 任务。
            chunk_index: 块序号。
            text: 增量文本。

        Returns:
            无。
        """
        if not text:
            return
        payload = {
            "type": "note_delta",
            "task_id": job.task_id,
            "video_id": job.video_id,
            "chunk_index": chunk_index,
            "text": text,
        }
        with self._lock:
            clients = [(cid, c) for cid, c in
                       self._client_message_callbacks.items()]
        for _connection_id, client in clients:
            if not client["owner_id"] or not _job_visible_to(job, client["owner_id"]):
                continue
            try:
                client["callback"](payload)
            except Exception as exc:  # noqa: BLE001 - 一个连接出错不影响其他
                print(f"[pawread] 推送笔记增量失败 "
                      f"task={job.task_id}: "
                      f"{type(exc).__name__}: {exc}", flush=True)

    def _send_translation_segment(self, job: Job, segment_index: int,
                               translated_text: str) -> None:
        """把一条字幕译文推给任务所有者。

        **与 `_send_transcript_segment` 同一条连接、同一种消息类型**：
        前端按 `segment_index` 找到已有卡片补第二行，不新建卡片。

        Args:
            job: 任务。
            segment_index: 段序号。
            translated_text: 译文。

        Returns:
            无。
        """
        payload = {
            "type": "transcript",
            "task_id": job.task_id,
            "video_id": job.video_id,
            # 译文同样一次只推送一条，禁止 translations 数组。
            "translation": {"segment_index": segment_index,
                            "translated_text": translated_text},
        }
        with self._lock:
            clients = [(cid, c) for cid, c in
                       self._client_message_callbacks.items()]
        for _connection_id, client in clients:
            if not client["owner_id"] or not _job_visible_to(job, client["owner_id"]):
                continue
            try:
                client["callback"](payload)
            except Exception as exc:  # noqa: BLE001 - 一个连接出错不影响其他
                print(f"[pawread] 推送译文失败 "
                      f"task={job.task_id}: "
                      f"{type(exc).__name__}: {exc}", flush=True)

    async def _read_video_note(self, job: Job, transcript_id: int) -> None:
        """把转录文本交给 LLM 生成视频笔记。

        **复用书籍的块级并发与断点续传**：字幕按段聚合成章节，
        再走 `read_chunks_resumable`（块级 worker 协程 + 全局 LLM 闸门）。
        差别只在输入是字幕而不是书页，输出写进 `video_note`。

        Args:
            job: 任务。
            transcript_id: 转录 id。

        Returns:
            无。
        """
        from ..extract import TextChunk
        from ..reader import BookNotes, read_chunks_resumable
        from . import resume, user_llm

        transcript = next(
            (row for row in await db.list_video_transcripts(job.video_id)
             if int(row["id"]) == transcript_id), {})
        segments = await transcript_store.segments_for_transcript(transcript)
        if not segments:
            await self._set_state(job, task_state.STATE_FAILED, 0,
                                  "没有可用的字幕文本",
                                  detail_key="job.detail.noText")
            return

        chunks = self._segments_to_chunks(segments, job.note_language)
        await resume.write_chunk_manifest(job.task_id, chunks)
        client = await user_llm.client_for_user(job.owner_id, llm_tier())
        self._llm_client = client

        # **同语言已完成就直接复用这一行**：唯一键
        # `(video_id, user_id, language)` 决定同一用户同语言只有一行，
        # 先走 `claim_video_note` 的名额校验只会让用户先删再建。
        note = await db.find_completed_video_note(
            job.video_id, job.note_language, job.owner_id or 0)
        if note is None:
            # 没有已完成的行，再按名额规则占用/新建。
            note = await db.claim_video_note(
                job.video_id, job.owner_id or 0,
                transcript_id=transcript_id, language=job.note_language)
        else:
            _log("video_note_reused", job.task_id, video_id=job.video_id,
                 note_id=note.get("id"), language=job.note_language)
        job.video_note_id = int(note["id"])
        job.note_id = job.video_note_id
        await db.update_video_note(job.video_note_id, status="partial")
        # **note_id 与 video_note_id 都写**：下拉框要靠 note_id 知道
        # 正在跑的任务对应哪份笔记，只写 video_note_id 的话前端只能
        # 看到一个没有 id 的进度条目。
        await task_state.update_task(job.task_id,
                                     video_note_id=job.video_note_id,
                                     note_id=job.video_note_id)

        await self._set_state(job, task_state.STATE_NOTING, 0,
                              "正在生成笔记",
                              detail_key="job.detail.noting")

        def report_progress(finished: int, total: int) -> None:
            percent = int(100 * finished / total) if total else 100
            job.stage2_progress = percent
            job.progress = percent
            # 暂停之后不要抢说明文字，否则卡片看着像还在跑。
            if job.state not in (task_state.STATE_PAUSED,
                                 task_state.STATE_INTERRUPTED,
                                 task_state.STATE_CANCELLED):
                job.stage2_detail = f"正在处理第 {finished}/{total} 块"
                job.stage2_detail_key = "job.detail.chunkProgress"
                job.stage2_detail_params = {"finished": finished,
                                            "total": total}
            self._send_job_message(job)

        # 流式增量的节流状态：键是块序号，值是 [上次发送时间, 未发的缓冲]。
        # **按块分别记**：块是并发跑的，共用一个时间戳会让慢块被快块饿死。
        stream_state: Dict[int, list] = {}

        def on_chunk_delta(chunk_index: int, delta: str) -> None:
            """块级增量：节流后推给前端。在事件循环线程里被调用。"""
            state = stream_state.setdefault(chunk_index, [0.0, ""])
            state[1] += delta
            now = time.monotonic()
            # 150ms 或攒够 80 字符才推一次 —— 每个 token 一条消息
            # 会把 WebSocket 和前端重渲染都压垮。
            if now - state[0] >= 0.15 or len(state[1]) >= 80:
                state[0] = now
                text, state[1] = state[1], ""
                self._send_note_delta(job, chunk_index, text)

        notes = await read_chunks_resumable(
            client, job.title, chunks, job.task_id,
            # 视频专用提示词：不要求模型判断是否值得记，也不会输出 SKIP。
            prompt_version="video_generate_note",
            # 关掉 judge-v1：字幕笔记路径注释说「不要求模型判断是否值得记」，
            # 但此前漏传 judge=False，默认开的 judge 会对短字幕空返回
            # 并被判成 SKIP，整块被跳过、任务报 No notes。
            judge=False,
            # **不认生成阶段的 SKIP**：字幕已单独判过一次，
            # 模型对口语内容误判 SKIP 会让整块没有产出。
            accept_skip=False,
            on_progress=report_progress,
            on_chunk_delta=on_chunk_delta,
            note_language=job.note_language)

        written = [n for n in notes if not n.skipped and n.note]
        if not written:
            # **不写 `status="failed"`** —— `video_note.status` 是完成度枚举
            # （none / partial / complete），没有 failed。硬写会触发
            # MySQL 的 `Data truncated for column 'status'`，把真正的失败
            # 原因（没有产出笔记）盖成一条数据库错误。失败事实由
            # `reading_task.state = failed` 记录，这里保持 partial
            # （笔记行已占，之后可续跑）。
            await self._set_state(job, task_state.STATE_FAILED, 0,
                                  "没有产出任何笔记",
                                  detail_key="job.detail.noNotes")
            return

        book_notes = BookNotes(title=job.title, chunks=notes, stats={
            "skipped": sum(1 for n in notes if n.skipped),
            "total_tokens": client.summary()["pool"]["total_tokens"],
        })
        markdown = book_notes.render_markdown(str(job.video_id),
                                             lang=job.note_language)
        out = self._video_note_path(job)
        out.parent.mkdir(parents=True, exist_ok=True)
        # 写临时文件再原子替换，读端不会看到半截内容。
        temp_out = out.with_name(f".{out.name}.{job.task_id}.tmp")
        temp_out.write_text(markdown, encoding="utf-8")
        os.replace(temp_out, out)

        total = len(chunks)
        finished = len(written)
        await db.update_video_note(
            job.video_note_id, status="complete", file_path=str(out),
            file_bytes=out.stat().st_size, chunk_total=total,
            chunk_done=finished, contributor_id=job.owner_id or None)
        await self._set_state(job, task_state.STATE_NOTED, 100, "已完成",
                              detail_key="job.detail.completed")
        # 用量记账失败不影响已完成的笔记（与书籍完成路径一致）；
        # 此前调用不存在的 _record_usage 会把 noted 又打回 failed。
        try:
            usage = self._collect_usage(job, client)
            if usage is not None:
                await db.add_usage_log(
                    usage["user_id"], usage["task_id"], usage["title"],
                    usage["language"], usage["models"],
                    usage["prompt_tokens"], usage["completion_tokens"],
                    usage["total_tokens"], usage["cost_micro_cny"],
                    duration_ms=usage["duration_ms"],
                    book_id=usage.get("book_id"),
                    used_own_key=usage["used_own_key"])
        except Exception as exc:  # noqa: BLE001 - 记账失败不拖垮成品
            _log("video_usage_failed", job.task_id,
                 error=f"{type(exc).__name__}: {exc}")
        _log("finished", job.task_id, title=job.title, owner=job.owner_id,
             video_id=job.video_id, video_note_id=job.video_note_id,
             chunks=f"{finished}/{total}")

    @staticmethod
    def _segments_to_chunks(segments: List[Dict[str, Any]], note_language: str = "zh") -> List[Any]:
        """把字幕段聚合成 LLM 文本块。

        **按字符数聚合而不是一段一块**：ASR 的一段常常只有十几个字，
        一段一块会让块数上千、LLM 调用次数爆炸。按
        `MAX_CHARS_PER_CHUNK` 聚成块，与书籍的块大小一致，
        并发和提示词都不用特殊处理。

        Args:
            segments: 按时间升序的字幕段。

        Returns:
            `TextChunk` 列表。
        """
        from .. import language
        from ..extract import MAX_CHARS_PER_CHUNK, TextChunk

        chunks: List[Any] = []
        buffer: List[str] = []
        size = 0
        for segment in segments:
            text = (segment.get("text") or "").strip()
            if not text:
                continue
            buffer.append(text)
            size += len(text)
            if size >= MAX_CHARS_PER_CHUNK:
                chunks.append(TextChunk(
                    index=len(chunks), start_page=0, end_page=0,
                    text=" ".join(buffer),
                    chapter=language.segment_label(note_language, len(chunks) + 1),
                    approx_chars=size))
                buffer, size = [], 0
        if buffer:
            chunks.append(TextChunk(
                index=len(chunks), start_page=0, end_page=0,
                text=" ".join(buffer),
                chapter=language.segment_label(note_language, len(chunks) + 1),
                approx_chars=size))
        return chunks

    @staticmethod
    async def _find_complete_transcript(video_id: int, language: str
                                        ) -> Optional[Dict[str, Any]]:
        """找一个视频某种语言的完整字幕记录。

        **字幕是内容层，全局共享**：同一条视频的字幕只提取一次，
        别人换语言写笔记时直接复用，不必重跑 ASR。

        **先精确匹配语言，再退到段数最多的完整转录**：ASR 判定的
        语言码可能与容器元数据不一致（`zh` / `cmn` / `und`），
        精确匹配不到时，如果这个视频只有一种语言的完整字幕，
        复用它对用户是安全的；有多种时宁可重跑也不要拿错语言的字幕
        去生成另一种语言的笔记。

        Args:
            video_id: 视频 id。
            language: 期望的语言代码。

        Returns:
            转录记录字典；没有可用字幕时返回 None。
        """
        transcripts = await db.list_video_transcripts(video_id)
        complete = [t for t in transcripts
                    if t.get("status") == "complete"
                    and (t.get("file_path") or "")]
        exact = next((t for t in complete
                      if (t.get("language") or "") == language), None)
        if exact is not None:
            return exact
        if len(complete) == 1:
            _log("transcript_reuse_fallback", video_id=video_id,
                 wanted=language,
                 found=complete[0].get("language") or "")
            return complete[0]
        return None

    @staticmethod
    def _video_transcript_path(job: Job, language: str) -> Path:
        """字幕 JSONL 的落盘路径。

        **按「视频 + 语言」分目录，不带所有者**：字幕是内容层，
        与笔记（按所有者区分）不同。带所有者的话同一视频每个用户
        都要重提一遍字幕，锁也锁不到一起。

        Args:
            job: 任务。
            language: 字幕/音轨语言。

        Returns:
            文件路径。
        """
        from . import resume
        return (resume.NOTES_STATE_DIR.parent / "video_transcripts"
                / str(job.video_id) / f"{language or 'und'}.jsonl")

    @staticmethod
    def _video_note_path(job: Job) -> Path:
        """视频笔记 Markdown 的落盘路径。

        与书籍笔记一样按「所有者 + 标识 + 语言」分目录，
        不同用户、不同语言的笔记不会互相覆盖。

        Args:
            job: 任务。

        Returns:
            笔记文件路径。
        """
        from . import resume
        owner = job.owner_id or 0
        return (resume.NOTES_STATE_DIR.parent / "video_notes"
                / str(owner) / str(job.video_id)
                / f"{job.note_language or 'und'}.md")

    async def _read(self, job: Job) -> None:
        """生成笔记。

        走断点续传的路径 —— 切片信息存 Redis，笔记落磁盘，
        每处理完一块就更新一次 Redis 里的块状态。

        **按任务所有者选客户端**：用户配置了自己的模型就用它，
        否则用平台客户端并受免费额度约束。额度耗尽时任务停在
        `failed`，说明里引导用户去配置自己的 Key。

        Args:
            job: 任务。
        """
        from ..extract import build_chunks
        from ..llm import LLMClient, QuotaExhaustedError
        from ..reader import BookNotes, read_chunks_resumable
        from . import resume, user_llm

        resource = await task_state.read_resource(job.task_id)
        file_path = resource.get("file", "")
        if not file_path:
            await self._set_state(job, task_state.STATE_FAILED, 0,
                                  "没有文件可读书",
                                  detail_key="job.detail.noReadableFile")
            return

        path = Path(file_path)
        _log("chunking_start", job.task_id, title=job.title,
             file=path.name, exists=path.exists(),
             file_bytes=path.stat().st_size if path.exists() else 0)
        chunking_started = time.monotonic()
        # ★ 切块必须放到线程池里跑 ——
        # ★ `build_chunks` 对 PDF 逐页调 `pdftotext` 子进程，
        # ★ 一本 206 页的书实测阻塞 **42.8 秒**。
        # ★ 直接在事件循环里调，整个进程这 42.8 秒内
        # ★ 一条 HTTP 请求都响应不了 —— 页面表现为「全卡住了」。
        # ★ 这就是「任务卡在 0%」的第二个原因。
        chunks = await asyncio.get_running_loop().run_in_executor(
            self._io_pool, build_chunks, path)
        chunking_ms = int((time.monotonic() - chunking_started) * 1000)
        _log("chunking_done", job.task_id, title=job.title,
             chunk_count=len(chunks), chunking_ms=chunking_ms)
        if not chunks:
            # 区分两种失败：文件在但抽不出文字，或文件本身读不到。
            # 之前这里只说 noText，导致 pdftotext 缺失 / 文件丢失都看不出原因。
            reason = "no_text" if path.exists() else "file_missing"
            _log("chunking_failed", job.task_id, title=job.title,
                 reason=reason, exists=path.exists(),
                 file_bytes=path.stat().st_size if path.exists() else 0,
                 pdftotext=(shutil.which("pdftotext") or "") if path.suffix.lower() == ".pdf" else "")
            await self._set_state(job, task_state.STATE_FAILED, 0,
                                  "文件里没有可读的文字",
                                  detail_key="job.detail.noText")
            return

        # 切片信息写 Redis —— 这是断点的依据。
        # **已有的块状态要保留**：恢复任务时重新切块，已完成的块
        # 不能被打回 pending。
        await resume.write_chunk_manifest(job.task_id, chunks)

        # 进度从断点算起，不从 0 开始。
        # 恢复的任务里已完成的块直接读回磁盘，不重跑；
        # 进度要是从 0 起，界面上看着就像之前的进度丢了。
        finished_before = await resume.count_finished_chunks(job.task_id)
        if finished_before:
            percent_before = int(100 * finished_before / len(chunks))
            job.stage2_progress = percent_before
            job.progress = percent_before
            await task_state.write_stage_progress(
                job.task_id, task_state.STAGE_NOTE, percent_before)
            _log("resume_from_breakpoint", job.task_id,
                 finished=finished_before, total=len(chunks),
                 percent=percent_before)

        # ★ 按任务所有者选客户端：
        # ★ 用户配了自己的 Key → 用他的，不占免费额度；
        # ★ 没配 → 平台客户端 + 免费额度闸门。
        client = await user_llm.client_for_user(job.owner_id, llm_tier())
        self._llm_client = client

        # 块级进度回调 —— 每处理完一块就广播一次。
        # 不这样的话，前端在整个处理期间只能看到一个不动的百分比
        # （实测：一本 142 块的书，处理期间 WebSocket 一条推送都没有）。
        #
        # **这里只动阶段二的进度** —— 阶段一（获取资源）在进入
        # `_read` 之前就已经完成了。
        #
        # ★ 在飞块数 —— 中止之后它不降下来，就说明在飞的 LLM 请求
        # ★ 还在跑，中止没有真正生效。
        in_flight = {"count": 0}

        #: 进度写入通道 —— 只允许一个写任务在跑，且只写最新值。
        #:
        #: **为什么不能直接 `ensure_future`**：回调是同步函数，
        #: 每块都排一个独立任务，事件循环按调度顺序执行，
        #: 旧的百分比可能在后一次写之后才落地，进度条就会回退。
        #: 这里把「待写值」存起来，由唯一的排空任务按顺序写，
        #: 并在写入期间合并掉中间值。
        pending_write: Dict[str, Any] = {"payload": None, "task": None}

        async def _drain_progress_writes() -> None:
            while pending_write["payload"] is not None:
                payload = pending_write["payload"]
                pending_write["payload"] = None
                await task_state.set_state(
                    job.task_id, task_state.STATE_NOTING,
                    detail=payload["detail"],
                    progress=job.get_overall_progress())
                await task_state.write_stage_progress(
                    job.task_id, task_state.STAGE_NOTE, payload["percent"])
                await task_state.write_stage_details(
                    job.task_id, stage2_detail=payload["detail"],
                    stage2_detail_key=payload["detail_key"],
                    stage2_detail_params=json.dumps(
                        payload["detail_params"], ensure_ascii=False))

        def queue_progress_write(percent: int) -> None:
            pending_write["payload"] = {
                "percent": percent,
                "detail": job.detail,
                "detail_key": job.stage2_detail_key,
                "detail_params": job.stage2_detail_params,
            }
            task = pending_write["task"]
            if task is None or task.done():
                pending_write["task"] = asyncio.ensure_future(
                    _drain_progress_writes())

        def report_progress(finished: int, total: int) -> None:
            percent = int(100 * finished / total) if total else 100
            job.progress = percent
            # 每块进度都记一条 —— 140 块的书跑十几分钟，
            # 没有这条日志就看不出它是在推进还是卡住。
            _log("chunk", job.task_id, finished=finished, total=total,
                 percent=percent, in_flight=in_flight["count"])
            # **暂停之后不要再抢说明文字** —— 用户点「暂停」时
            # `cancel()` 已经写了「已暂停」，这里再覆盖回去
            # 会让卡片显示「正在处理第 N 块」，看着像还在跑。
            if job.state not in (task_state.STATE_PAUSED,
                                 task_state.STATE_INTERRUPTED,
                                 task_state.STATE_CANCELLED):
                job.detail = f"正在处理第 {finished}/{total} 块"
                job.detail_key = "job.detail.chunkProgress"
                job.detail_params = {"finished": finished, "total": total}
                job.stage2_detail = job.detail
                job.stage2_detail_key = job.detail_key
                job.stage2_detail_params = job.detail_params
            job.stage2_progress = percent
            self._send_job_message(job)
            # 进度也写进 Redis —— 页面刷新后要能看到当前进度，
            # 不能只靠 WebSocket 那一路。
            #
            # **这里是同步回调，不能 await** —— 它在 reader 的普通函数
            # 回调里执行。写入交给单个排空任务按顺序完成，
            # 后写的旧进度不会覆盖新进度。
            #
            # **状态不回退** —— 暂停之后状态还是 `paused`，
            # 这里再写回 `noting` 会让「继续」按钮消失。
            if job.state not in (task_state.STATE_PAUSED,
                                 task_state.STATE_INTERRUPTED,
                                 task_state.STATE_CANCELLED):
                queue_progress_write(percent)
            else:
                # 暂停之后只更新进度数字，不改状态与说明。
                asyncio.ensure_future(task_state.write_stage_progress(
                    job.task_id, task_state.STAGE_NOTE, percent))

        prompt_version = note_depth_prompt(job.note_depth)
        _log("note_prompt_selected", job.task_id, title=job.title,
             note_depth=job.note_depth, prompt_version=prompt_version,
             prompt_file=note_prompt_file(prompt_version))
        notes = await read_chunks_resumable(
            client, job.title, chunks, job.task_id,
            on_progress=report_progress,
            prompt_version=prompt_version,
            # ★ 笔记语言由用户在界面上选 ——
            # ★ 提示词里的 `{note_language}` 靠它填。
            # ★ 原文语言不传，由 `reader` 按块自动识别。
            note_language=job.note_language)
        # 等进度写入排空，再做后续的状态迁移 ——
        # 否则排空任务可能在后一次写之后把旧进度盖回去。
        drain = pending_write["task"]
        if drain is not None:
            await drain
        finished = await resume.count_finished_chunks(job.task_id)
        total = len(chunks)
        progress = int(100 * finished / total) if total else 100

        # 用户暂停了 —— 停在这里，不算失败。
        # 已完成的块留在 MySQL、Redis 与磁盘上，之后可以恢复。
        #
        # **阶段二的进度要保留** —— 已处理的块没丢，
        # 把进度清零会让用户以为白跑了。
        if await task_state.is_cancelled(job.task_id):
            job.state = task_state.STATE_PAUSED
            job.detail = f"已暂停（已处理 {finished}/{total} 块）"
            job.detail_key = "job.detail.pausedWithChunks"
            job.detail_params = {"finished": finished, "total": total}
            job.stage2_progress = progress
            job.stage2_detail = job.detail
            job.stage2_detail_key = job.detail_key
            job.stage2_detail_params = job.detail_params
            await self._set_state(job, task_state.STATE_PAUSED, progress,
                                  job.detail,
                                  detail_key="job.detail.pausedWithChunks",
                                  detail_params=job.detail_params)
            await task_state.update_task(
                job.task_id,
                detail_key=job.detail_key,
                detail_params=json.dumps(job.detail_params, ensure_ascii=False))
            await task_state.write_stage_progress(
                job.task_id, task_state.STAGE_NOTE, progress)
            await task_state.write_stage_details(
                job.task_id, stage2_detail=job.stage2_detail,
                stage2_detail_key=job.stage2_detail_key,
                stage2_detail_params=json.dumps(
                    job.stage2_detail_params, ensure_ascii=False))
            self._send_job_message(job)
            _log("cancelled_stop", job.task_id, title=job.title,
                 finished=finished, total=total, progress=progress,
                 note="暂停已生效；剩余块未处理")
            return

        await self._set_state(job, task_state.STATE_NOTING, progress,
                              f"已处理 {finished}/{total} 块",
                              detail_key="job.detail.chunksDone",
                              detail_params={"finished": finished,
                                             "total": total})

        written = [n for n in notes if not n.skipped and n.note]
        if not written:
            # ★ 把跳过原因带到任务级别 ——
            # ★ 「没有产出任何笔记」只说明结果，不说明原因。
            # ★ 模型调不通（欠费、鉴权失败、网络不通）时，
            # ★ 每块都是「判断调用失败：...」，
            # ★ 但任务上只显示「没有产出任何笔记」，
            # ★ 用户完全看不出是模型的问题还是书的问题。
            # ★ 先看有没有服务层失败 —— 一本书里第 0 块常因正文太短
            # ★ 被判「低于最小可总结长度」，若按块序取第一个原因，
            # ★ 整本失败会被误报成「某块太短」，真正的额度/欠费/限流
            # ★ 原因反而被埋掉（实测 149 块中 131 块是服务失败却报了
            # ★ 首块的 83 字符）。
            # ★ 界面文案一律按结构化 `skip_code` 取 `i18n.js` 的键 ——
            # ★ 后端中文 `skip_reason` 只进日志，禁止插值进用户界面，
            # ★ 否则英文用户会看到「No notes...: 正文仅 103 字符…」。
            _service_note = next(
                (n for n in notes if n.skipped and (
                    getattr(n, "skip_code", "") == "service_unavailable"
                    or n.error)), None)
            _representative = _service_note or next(
                (n for n in notes if n.skipped), None)
            _code = getattr(_representative, "skip_code", "") if _representative else ""
            detail = "没有产出任何笔记"
            detail_key = "job.detail.noNotes"
            detail_params: Dict[str, Any] = {}
            if _code == "service_unavailable":
                detail = "笔记生成服务暂不可用，请稍后重试或联系 support。"
                detail_key = "job.detail.noteServiceUnavailable"
            elif _code == "insufficient":
                detail = "没有产出任何笔记：正文长度不足"
                detail_key = "job.detail.noNotesTooShort"
                detail_params = {"chars": int(getattr(_representative, "skip_chars", 0) or 0)}
            elif _code == "decorative":
                detail = "没有产出任何笔记：内容被判定为装饰性内容"
                detail_key = "job.detail.noNotesDecorative"
            elif _code == "empty_body":
                detail = "没有产出任何笔记：模型未产出正文"
                detail_key = "job.detail.noNotesEmpty"
            await self._set_state(job, task_state.STATE_FAILED, 0,
                                  detail, detail_key=detail_key,
                                  detail_params=detail_params)
            return

        book_notes = BookNotes(
            title=job.title, chunks=notes,
            stats={
                "skipped": sum(1 for n in notes if n.skipped),
                "total_tokens": client.summary()["pool"]["total_tokens"],
            })

        # **笔记路径带书 id、用户 id 与版本 id** —— `note` 表的唯一键是
        # `(book_id, user_id, language)`，路径必须表达同一件事。
        # 少了用户这一层，两个用户给同一本书同一语言各写一份笔记时
        # 会写到同一个文件，后写覆盖先写。
        # 没拿到 id 时（理论上不会发生）退回旧路径。
        owner_id = job.owner_id or pipeline.PUBLIC_OWNER_ID
        normalized = pipeline.normalize_title(job.title)
        out = pipeline.notes_markdown_path(
            owner_id, normalized, job.note_language,
            book_id=job.book_id, version_id=job.version_id,
            user_id=owner_id)
        out.parent.mkdir(parents=True, exist_ok=True)
        # **写临时文件再原子替换** —— `write_text` 是「先截断再写」，
        # 写到一半被另一个 worker 或前端读到这个文件就会看到半截内容。
        # `os.replace` 在同一文件系统内是原子的，读者只会看到
        # 完整的新内容或完整的旧内容。
        temp_out = out.with_name(f".{out.name}.{job.task_id}.tmp")
        with temp_out.open("w", encoding="utf-8") as handle:
            handle.write(book_notes.render_markdown(file_path, lang=job.note_language))
            # **落盘必须 fsync** —— `os.replace` 只保证目录项原子替换，
            # 不保证文件内容已经写进磁盘。断电时可能留下一个
            # 名字正确、内容为空的文件。
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_out, out)

        # **完成状态与用量在同一个 MySQL 事务里写** ——
        # 分开写的话，中途崩溃会出现「笔记完成了、任务没完成」
        # 或「任务完成了、用量没记」的半截状态。
        # 磁盘文件已经先落好（规则 2：先文件后数据库）。
        usage = self._collect_usage(job, client)
        try:
            if job.note_id:
                await db.finalize_note_and_task(
                    job.note_id,
                    task_id=job.task_id,
                    file_path=str(out),
                    file_bytes=out.stat().st_size,
                    chunk_total=total,
                    chunk_done=finished,
                    contributor_id=job.owner_id or None,
                    usage=usage,
                )
        except Exception as exc:  # noqa: BLE001 - 记账失败不影响笔记产出
            # 笔记文件已经落盘，用户的成果不丢。这里只记日志，
            # 不让整个任务因为记账失败被判成失败。
            _log("finalize_failed", job.task_id, note_id=job.note_id,
                 error=f"{type(exc).__name__}: {exc}")

        await self._set_state(job, task_state.STATE_NOTED, 100, "已完成",
                              detail_key="job.detail.completed")
        _log("finished", job.task_id, title=job.title, owner=job.owner_id,
             note_id=job.note_id, book_id=job.book_id,
             note_depth=job.note_depth,
             prompt_version=note_depth_prompt(job.note_depth),
             prompt_file=note_prompt_file(note_depth_prompt(job.note_depth)),
             chunks=f"{finished}/{total}",
             tokens=client.summary()["pool"]["total_tokens"])

    def _collect_usage(self, job: Job, client: Any) -> Optional[Dict[str, Any]]:
        """汇总这次任务的用量，供完成事务一起写。

        **只返回数据，不写库** —— 完成状态与用量必须在同一个
        事务里落，写库交给 `db.finalize_note_and_task`。

        **只记有主人的任务**：未登录任务（`owner_id = 0`）没有对应的
        用户行，写进 `usage_log` 反而会污染统计。

        Args:
            job: 任务。
            client: 本次使用的 LLM 客户端。

        Returns:
            用量字典；没有主人时返回 None。
        """
        if not job.owner_id:
            return None
        summary = client.summary() if hasattr(client, "summary") else {}
        calls = summary.get("calls") or []
        prompt_tokens = sum(int(c.get("prompt_tokens") or 0) for c in calls)
        completion_tokens = sum(int(c.get("completion_tokens") or 0)
                                for c in calls)
        # 逐次调用求和 —— 池汇总的口径与它不同（含失败的调用），
        # 资料页展示的应当是真实消耗。
        total_tokens = prompt_tokens + completion_tokens
        models = sorted({str(c.get("model") or "") for c in calls
                         if c.get("model")})
        used_own_key = bool(getattr(client, "base_url", ""))
        # 平台额度不花钱，成本只对自带 Key 有意义；
        # 但用量本身两种模式都记，资料页要显示。
        cost = 0 if used_own_key else tokens_to_micro_cny(total_tokens)
        return {
            "user_id": job.owner_id,
            "task_id": job.task_id,
            "title": job.title,
            "language": job.note_language,
            "note_depth": job.note_depth,
            "models": ",".join(models),
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "cost_micro_cny": cost,
            "duration_ms": int((time.time() - job.created_at) * 1000),
            "book_id": job.book_id,
            "used_own_key": used_own_key,
        }

    def _set_state_sync(self, job: Job, state: str, progress: int = 0,
                         detail: str = "", detail_key: str = "",
                         detail_params: Optional[Dict[str, Any]] = None
                         ) -> None:
        """在同步上下文（线程池里）更新状态。

        **线程池里不能 `await`**，所以用 `asyncio.run_coroutine_threadsafe`
        把 Redis 写入投递回事件循环执行 —— 状态不会丢。

        Args:
            job: 任务。
            state: 新状态。
            progress: 进度百分比。
            detail: 状态说明（中文原文，兜底用）。
            detail_key: 状态说明的翻译键。
            detail_params: 翻译键的插值参数。
        """
        job.state = state
        job.progress = progress
        if detail:
            job.detail = detail
        if detail_key:
            job.detail_key = detail_key
        if detail_params:
            job.detail_params = detail_params
        # 同步路径（线程池里）也要记 —— 下载、校验阶段的
        # 状态变化都走这里，不记就看不到中间过程。
        _log("state", job.task_id, state=state, progress=job.progress,
             owner=job.owner_id, title=job.title,
             detail=detail_key or detail, thread="pool")
        self._write_state_async(job, state, job.get_overall_progress(), detail)
        self._send_job_message(job)

    def _write_state_async(self, job: Job, state: str, progress: int,
                           detail: str) -> None:
        """把状态写入投递到事件循环。

        线程池里的 worker 不是事件循环线程，
        `asyncio.get_running_loop()` 在那里拿到的是线程自己的循环
        （甚至直接抛 `RuntimeError`）—— 必须用主循环。

        Args:
            job: 任务。
            state: 新状态。
            progress: 进度百分比。
            detail: 状态说明。

        Returns:
            无。
        """
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        coroutine = task_state.set_state(
            job.task_id, state, detail=detail, progress=progress,
            error=job.error)
        asyncio.run_coroutine_threadsafe(coroutine, loop)

    def _write_resource_async(self, task_id: str, **fields: Any
                              ) -> Optional[Any]:
        """把资源信息写入投递到事件循环。

        线程池里的 worker 不是事件循环线程，不能 `await` ——
        用 `asyncio.run_coroutine_threadsafe` 投递回事件循环执行。
        资源信息（`file`、`source`、`source_url`、`bytes`、`license`）
        的权威数据在 Redis，`Job` 对象不持有副本。

        **返回 future 供调用方等待** —— 写入是异步投递的，
        后续阶段要读这些字段时必须等写入落地，否则会读到旧值。

        Args:
            task_id: 任务 id。
            **fields: 要写的资源字段。

        Returns:
            写入完成的 future；事件循环不可用时返回 None。
        """
        loop = self._loop
        if loop is None or loop.is_closed():
            return None
        coroutine = task_state.write_resource(task_id, **fields)
        return asyncio.run_coroutine_threadsafe(coroutine, loop)

    def _read_resource_sync(self, task_id: str) -> Dict[str, Any]:
        """在同步上下文（线程池里）读资源信息。

        线程池里不能 `await` —— 用 `asyncio.run_coroutine_threadsafe`
        投递回事件循环读 Redis，并等结果返回。

        Args:
            task_id: 任务 id。

        Returns:
            含 `file`、`source`、`source_url`、`bytes`、`license` 的字典。
            读失败时各项为空值。
        """
        loop = self._loop
        if loop is None or loop.is_closed():
            return {"file": "", "source": "", "source_url": "",
                    "bytes": 0, "license": ""}
        future = asyncio.run_coroutine_threadsafe(
            task_state.read_resource(task_id), loop)
        try:
            return future.result(timeout=10)
        except Exception as exc:      # noqa: BLE001 - 读不到就按没有资源处理
            print(f"[pawread] 读任务资源信息失败 task={task_id}: "
                  f"{type(exc).__name__}: {exc}", flush=True)
            return {"file": "", "source": "", "source_url": "",
                    "bytes": 0, "license": ""}


#: 全局任务调度器。
#:
#: **进程内单例** —— worker 协程、WebSocket 推送回调、任务内存索引
#: 都在这一个实例上。
JOB_RUNNER = JobRunner()
