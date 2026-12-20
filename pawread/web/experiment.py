"""新用户 Welcome 实验分组与埋点。

这个模块只服务于短期 A/B 实验：
- 不写 MySQL，不增加数据库迁移。
- 使用 Redis Stream 保存事件，30 天后过期。
- 使用 Redis Hash 保存 visitor 的 A/B 分组，刷新不换组。

事件写入失败不能影响主流程，所以这里统一吞掉 Redis 异常，
只由调用方决定是否记录普通应用日志。
"""

from __future__ import annotations

import json
import secrets
import time
from typing import Any, Dict, Optional

from redis.exceptions import RedisError

from .redis_client import get_redis

#: Redis 键前缀。
KEY_PREFIX = "pawread:welcome:ab"

#: 事件 Stream。
EVENTS_KEY = f"{KEY_PREFIX}:events"

#: 分组 Hash。
ASSIGNMENTS_KEY = f"{KEY_PREFIX}:assignments"

#: 可选汇总 Hash。
SUMMARY_KEY = f"{KEY_PREFIX}:summary"

#: visitor Cookie 名。
VISITOR_COOKIE = "pawread_visitor_id"

#: 数据保留 30 天。
RETENTION_SECONDS = 30 * 24 * 3600

#: 事件 ID 去重 key 前缀。
EVENT_ID_KEY_PREFIX = f"{KEY_PREFIX}:eventids:"

#: 允许写入 Stream 的事件名。
ALLOWED_EVENTS = frozenset({
    "welcome_page_view",
    "ab_render_start",
    "ab_render_done",
    "claim_click",
    "claim_success",
    "book_section_view",
    "book_card_click",
    "start_creating_notes_click",
    "library_page_view",
    "library_books_loaded",
    "library_target_highlighted",
    "library_target_match_failed",
    "generate_click",
    "login_required_seen",
    "login_redirect",
    "login_success",
    "job_created",
    "job_completed",
    "quota_exhausted",
    "out_of_token_modal_view",
    "out_of_token_modal_close",
    "provider_preference_click",
    "provider_preference_submit",
    "invite_cta_view",
    "invite_click",
})

#: 三个实验的分组字段。
EXPERIMENT_FIELDS = ("countdown", "cta", "login")


def new_visitor_id() -> str:
    """生成不可猜测的匿名访客 id。"""
    return secrets.token_urlsafe(24)


def default_assignment() -> Dict[str, str]:
    """返回开发期默认分组。

    Cookie 未建立或 Redis 不可用时，用同一套默认分组保证页面可用。
    """
    return {"countdown": "A", "cta": "A", "login": "A"}


def parse_assignment(raw: Any) -> Optional[Dict[str, str]]:
    """解析 Redis 中的分组值。"""
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    if any(value.get(field) not in ("A", "B") for field in EXPERIMENT_FIELDS):
        return None
    return {field: value[field] for field in EXPERIMENT_FIELDS}


async def ensure_assignment(visitor_id: str) -> Dict[str, str]:
    """读取或创建 visitor 的三个实验分组。"""
    if not visitor_id:
        return default_assignment()
    client = get_redis()
    try:
        existing = parse_assignment(
            await client.hget(ASSIGNMENTS_KEY, visitor_id))
        if existing:
            return existing
        assignment = {
            field: ("B" if secrets.randbelow(2) else "A")
            for field in EXPERIMENT_FIELDS
        }
        await client.hset(
            ASSIGNMENTS_KEY, visitor_id,
            json.dumps(assignment, separators=(",", ":")))
        # TTL 只在首次创建 key 时设置，后续事件不续期。
        if await client.ttl(ASSIGNMENTS_KEY) < 0:
            await client.expire(ASSIGNMENTS_KEY, RETENTION_SECONDS)
        return assignment
    except RedisError:
        return default_assignment()


async def set_assignment(visitor_id: str,
                         assignment: Dict[str, str]) -> Dict[str, str]:
    """测试专用：直接写入一个访客的分组。

    Args:
        visitor_id: 访客 id。
        assignment: 已校验的分组字典。

    Returns:
        写入的分组。
    """
    client = get_redis()
    await client.hset(
        ASSIGNMENTS_KEY, visitor_id,
        json.dumps(assignment, separators=(",", ":")))
    if await client.ttl(ASSIGNMENTS_KEY) < 0:
        await client.expire(ASSIGNMENTS_KEY, RETENTION_SECONDS)
    return assignment


async def read_assignment(visitor_id: str) -> Dict[str, str]:
    """读取已有分组；不存在时返回默认分组。"""
    if not visitor_id:
        return default_assignment()
    try:
        parsed = parse_assignment(
            await get_redis().hget(ASSIGNMENTS_KEY, visitor_id))
        return parsed or default_assignment()
    except RedisError:
        return default_assignment()


def _flatten(payload: Dict[str, Any]) -> Dict[str, str]:
    """把事件字典转成 Redis Stream 需要的扁平字符串字典。"""
    result: Dict[str, str] = {}
    for key, value in payload.items():
        if isinstance(value, (dict, list)):
            result[key] = json.dumps(value, ensure_ascii=False,
                                     separators=(",", ":"))
        elif value is None:
            result[key] = ""
        else:
            result[key] = str(value)
    return result


async def record_event(payload: Dict[str, Any]) -> bool:
    """写入一条埋点事件。

    Args:
        payload: 已通过前端校验和后端补全的事件字段。

    Returns:
        写入成功返回 True；Redis 异常返回 False。
    """
    event_name = str(payload.get("event_name") or "")
    if event_name not in ALLOWED_EVENTS:
        return False
    event_id = str(payload.get("event_id") or "")
    if not event_id:
        return False
    client = get_redis()
    try:
        dedupe_key = EVENT_ID_KEY_PREFIX + event_id
        created = await client.set(
            dedupe_key, "1", nx=True, ex=RETENTION_SECONDS)
        if not created:
            return True
        await client.xadd(EVENTS_KEY, _flatten(payload))
        if await client.ttl(EVENTS_KEY) < 0:
            await client.expire(EVENTS_KEY, RETENTION_SECONDS)
        return True
    except RedisError:
        return False


async def record_server_event(event_name: str, visitor_id: str = "",
                              extra: Optional[Dict[str, Any]] = None,
                              user_id: int = 0) -> bool:
    """记录服务端关键节点事件。"""
    payload: Dict[str, Any] = {
        "event_id": secrets.token_hex(16),
        "event_name": event_name,
        "visitor_id": visitor_id,
        "user_id": user_id,
        "server_time": int(time.time()),
        "source": "server",
        "extra": extra or {},
    }
    return await record_event(payload)
