"""新用户欢迎额度领取流程。

这个模块只管理未登录阶段的领取凭证和待执行动作：
它不创建 MySQL 用户，不创建任务，也不直接消耗大模型额度。
真正的额度写入发生在登录回调里，由 `pawread/web/handlers.py`
调用 `bind_claim_to_user()` 完成。
"""

from __future__ import annotations

import json
import secrets
import time
from typing import Any, Dict, Optional

from redis.exceptions import RedisError

from ..env import get_int, get_str
from .quota import QuotaGate, free_token_expire_at

#: 领取凭证 Cookie 名。
CLAIM_COOKIE = "pawread_welcome_grant"

#: Redis 键前缀。
CLAIM_KEY_PREFIX = "pawread:welcome:claim:"

#: 领取页默认展示额度。测试环境可用 PAWREAD_WELCOME_TOKEN_AMOUNT 覆盖。
DEFAULT_WELCOME_TOKEN_AMOUNT = 20_000

#: 领取页倒计时默认秒数：01:00:00。
DEFAULT_COUNTDOWN_SECONDS = 3600

#: 领取后 token 可用天数。
DEFAULT_USABLE_DAYS = 7

#: 凭证 TTL，留出 1 天缓冲，保证 7 天有效期内可读。
_CLAIM_TTL_SECONDS = (DEFAULT_USABLE_DAYS + 1) * 24 * 3600


def welcome_token_amount() -> int:
    """读取本次发放的欢迎额度。"""
    return max(0, get_int("PAWREAD_WELCOME_TOKEN_AMOUNT",
                          DEFAULT_WELCOME_TOKEN_AMOUNT))


def countdown_seconds() -> int:
    """读取领取页倒计时秒数。"""
    return max(0, get_int("PAWREAD_WELCOME_COUNTDOWN_SECONDS",
                          DEFAULT_COUNTDOWN_SECONDS))


def usable_days() -> int:
    """读取领取后额度可用天数。"""
    return max(1, get_int("PAWREAD_WELCOME_USABLE_DAYS",
                          DEFAULT_USABLE_DAYS))


def claim_key(claim_id: str) -> str:
    """构造领取凭证的 Redis key。"""
    return f"{CLAIM_KEY_PREFIX}{claim_id}"


def new_claim_id() -> str:
    """生成不可猜测的领取凭证 id。"""
    return secrets.token_urlsafe(32)


async def create_or_get_claim(claim_id: str,
                              gate: Optional[QuotaGate] = None) -> Dict[str, Any]:
    """创建或读取匿名领取凭证。

    同一个 claim_id 重复领取不会增加额度：额度只在登录绑定时写入。
    """
    from .redis_client import get_redis

    if not claim_id:
        claim_id = new_claim_id()
    key = claim_key(claim_id)
    client = get_redis()
    raw = await client.hgetall(key)
    if raw and raw.get("status") == "claimed":
        return _claim_payload(claim_id, raw)

    now = int(time.time())
    amount = welcome_token_amount()
    expires_at = int(free_token_expire_at().timestamp())
    mapping = {
        "status": "claimed",
        "claim_id": claim_id,
        "token_amount": str(amount),
        "created_at": str(now),
        "expires_at": str(expires_at),
        "usable_days": str(usable_days()),
        "bound_user_id": "",
        "pending_action_json": "",
    }
    try:
        await client.hset(key, mapping=mapping)
        await client.expire(key, _CLAIM_TTL_SECONDS)
    except RedisError:
        # Redis 异常时仍让页面完成领取动画，但返回当前配置值。
        pass
    return _claim_payload(claim_id, mapping)


async def read_claim(claim_id: str) -> Optional[Dict[str, Any]]:
    """读取领取凭证；不存在返回 None。"""
    if not claim_id:
        return None
    from .redis_client import get_redis

    raw = await get_redis().hgetall(claim_key(claim_id))
    if not raw or raw.get("status") != "claimed":
        return None
    return _claim_payload(claim_id, raw)


async def save_pending_action(claim_id: str, action: Dict[str, Any]) -> None:
    """保存未登录用户的生成意图。

    action 里只允许保存可 JSON 序列化的字典，不创建任务。
    """
    if not claim_id:
        return
    from .redis_client import get_redis

    try:
        await get_redis().hset(
            claim_key(claim_id),
            "pending_action_json",
            json.dumps(action, ensure_ascii=False),
        )
    except RedisError:
        pass


async def consume_pending_action(claim_id: str) -> Optional[Dict[str, Any]]:
    """读取并消费待执行动作。

    消费采用字段标记而不是删除凭证：不删除任何已有数据。
    """
    if not claim_id:
        return None
    from .redis_client import get_redis

    key = claim_key(claim_id)
    client = get_redis()
    raw = await client.hgetall(key)
    if not raw or raw.get("pending_consumed") == "1":
        return None
    text = raw.get("pending_action_json") or ""
    if not text:
        return None
    try:
        action = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(action, dict):
        return None
    try:
        await client.hset(key, "pending_consumed", "1")
    except RedisError:
        pass
    return action


async def bind_claim_to_user(claim_id: str, user_id: int,
                             gate: QuotaGate) -> bool:
    """登录成功后把领取凭证绑定到用户，并初始化额度。

    返回 True 表示本次绑定实际发放了额度；False 表示凭证不存在、
    已过期、已绑定其他用户，或该用户已有余额（不覆盖老用户）。
    """
    claim = await read_claim(claim_id)
    if claim is None:
        return False
    if int(claim.get("expires_at") or 0) < int(time.time()):
        return False
    bound = int(claim.get("bound_user_id") or 0)
    if bound and bound != int(user_id):
        return False
    if bound == int(user_id):
        return False

    initialized = await gate.initialize(user_id,
                                        int(claim.get("token_amount") or 0))
    if not initialized:
        return False
    from .redis_client import get_redis

    try:
        await get_redis().hset(claim_key(claim_id), {
            "bound_user_id": str(user_id),
            "bound_at": str(int(time.time())),
        })
    except RedisError:
        pass
    return True


def _claim_payload(claim_id: str,
                   raw: Dict[str, Any]) -> Dict[str, Any]:
    """把 Redis HASH 转成接口响应字典。"""
    try:
        amount = int(raw.get("token_amount") or welcome_token_amount())
    except (TypeError, ValueError):
        amount = welcome_token_amount()
    try:
        expires_at = int(raw.get("expires_at") or 0)
    except (TypeError, ValueError):
        expires_at = 0
    try:
        bound_user_id = int(raw.get("bound_user_id") or 0)
    except (TypeError, ValueError):
        bound_user_id = 0
    return {
        "claim_id": claim_id,
        "claim_state": "claimed",
        "token_amount": amount,
        "expires_at": expires_at,
        "usable_days": int(raw.get("usable_days") or usable_days()),
        "bound_user_id": bound_user_id,
        "has_pending_action": bool(raw.get("pending_action_json")),
    }


async def set_claim_for_test(claim_id: str, status: str = "claimed",
                             expires_at: Optional[int] = None,
                             token_amount: Optional[int] = None,
                             bound_user_id: int = 0,
                             usable_days: Optional[int] = None
                             ) -> Dict[str, Any]:
    """测试专用：直接改写一条领取凭证的状态。

    **只用于本地测试**：接口层已用 `test_mode_enabled()` 把关。
    只改调用者自己 Cookie 里的那一条凭证，不触碰其他凭证。

    Args:
        claim_id: 领取凭证 id。
        status: `claimed` / `expired` / `unclaimed`。
        expires_at: 过期时间戳；不传保留原值。
        token_amount: 额度；不传保留原值。
        bound_user_id: 绑定的用户 id。
        usable_days: 可用天数；不传保留原值。

    Raises:
        ValueError: claim_id 为空或 status 非法。

    Returns:
        改后的凭证字典。
    """
    from .redis_client import get_redis

    if not claim_id:
        raise ValueError("claim_id required")
    if status not in ("claimed", "expired", "unclaimed"):
        raise ValueError("invalid status")

    key = claim_key(claim_id)
    client = get_redis()
    raw = await client.hgetall(key) or {}
    now = int(time.time())
    if status == "expired":
        # 过期态用过去的时间戳表达，读取方按时间判断即可。
        expires_at = expires_at if expires_at is not None else now - 1
    elif expires_at is None:
        expires_at = int(free_token_expire_at().timestamp())
    mapping = {
        "status": "claimed" if status != "unclaimed" else "unclaimed",
        "claim_id": claim_id,
        "token_amount": str(token_amount if token_amount is not None
                            else raw.get("token_amount")
                            or welcome_token_amount()),
        "created_at": raw.get("created_at") or str(now),
        "expires_at": str(expires_at),
        "usable_days": str(usable_days if usable_days is not None
                           else raw.get("usable_days") or usable_days()),
        "bound_user_id": str(bound_user_id or raw.get("bound_user_id") or ""),
        "pending_action_json": raw.get("pending_action_json") or "",
    }
    await client.hset(key, mapping=mapping)
    await client.expire(key, _CLAIM_TTL_SECONDS)
    payload = _claim_payload(claim_id, mapping)
    payload["claim_state"] = status
    return payload


def test_mode_enabled() -> bool:
    """测试接口是否开启。"""
    return get_str("PAWREAD_TEST_MODE", "") == "1" or \
        get_str("PAWREAD_ENV", "") == "test"
