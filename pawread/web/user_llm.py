"""按用户决定用哪个 LLM 客户端。

**职责**：把「这个任务该用谁的 Key」这件事收在一处。

两种模式：

1. **平台模式**（用户没配自己的 Key）—— 用全站共享的百炼客户端，
   每次调用都经过免费额度闸门。
2. **自带模式**（用户配了 Base URL 与 Key）—— 用该用户自己的
   OpenAI 兼容接口与模型顺序，**不占免费额度**，也不进全局共享客户端。

**为什么不能把所有客户端都共享成一个**：平台客户端的额度记账是全局的，
而自带 Key 的请求不该扣平台的额度。两种模式的客户端必须分开。
用户客户端按 `user_id` 缓存，配置一变就销毁重建。

**上游**：`pawread/web/jobs.py`。
**下游**：`pawread/llm.py`、`pawread/web/security.py`、`pawread/web/quota.py`。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from ..env import get_str
from ..llm import LLMClient
from . import db
from .quota import quota_gate
from .security import decrypt_api_key


def parse_models(raw: str) -> List[str]:
    """把库里存的模型 JSON 解析成列表。

    坏数据不让整个请求失败 —— 解析不了就当没配。

    Args:
        raw: `user.llm_models` 的内容。

    Returns:
        模型名列表。
    """
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item) for item in parsed if str(item).strip()]


async def load_config(user_id: int) -> Dict[str, Any]:
    """读用户的模型配置并解密 Key。

    Args:
        user_id: 用户 id。

    Returns:
        含 `provider`、`base_url`、`api_key`、`models`（列表）
        的字典。用户没配置时各项为空。
    """
    record = await db.fetch_user_record(user_id)
    if record is None:
        return {"provider": "", "base_url": "", "api_key": "", "models": [],
                "role": 0, "email": ""}
    return {
        "role": int(record.get("role") or 0),
        "email": record.get("email") or "",
        "provider": record.get("llm_provider") or "",
        "base_url": record.get("llm_base_url") or "",
        "api_key": decrypt_api_key(record.get("llm_api_key") or ""),
        "models": parse_models(record.get("llm_models") or ""),
    }


def admin_emails() -> set:
    """取管理员邮箱集合（小写）。

    配置项 `PAWREAD_ADMIN_EMAILS`，逗号分隔。管理员判定：
    `user.role != 0` **或** 邮箱在该集合内。库里 `role` 字段
    目前没人维护（两名管理员的 `role` 都是 0），故以邮箱名单为准。
    """
    raw = get_str("PAWREAD_ADMIN_EMAILS", "")
    return {part.strip().lower() for part in raw.split(",") if part.strip()}


def is_admin(config: Dict[str, Any]) -> bool:
    """判断该用户配置是不是管理员。管理员不走平台免费额度闸门。"""
    if int(config.get("role") or 0) != 0:
        return True
    return (config.get("email") or "").strip().lower() in admin_emails()


def has_own_key(config: Dict[str, Any]) -> bool:
    """判断这份配置算不算「自带 Key」。

    Base URL 与 Key 缺一不可 —— 只有 Key 不知道往哪发，
    只有地址没有鉴权也调不通。

    Args:
        config: `load_config` 的返回值。

    Returns:
        两项都齐时返回 True。
    """
    return bool(config.get("base_url") and config.get("api_key"))


def build_client(config: Dict[str, Any], owner_id: int,
                 tier: str = "standard") -> LLMClient:
    """按配置构造一个客户端。

    **平台模式带额度闸门**：`owner_id` 非空时才限额，
    CLI 与脚本传 0，保持不限额。

    Args:
        config: `load_config` 的返回值。
        owner_id: 用户 id；`0` 表示未登录或不限额。
        tier: 平台模式的模型档位。

    Returns:
        LLM 客户端。
    """
    if has_own_key(config):
        return LLMClient(
            tier=tier,
            api_key=config["api_key"],
            base_url=config["base_url"],
            model_chain=config["models"],
        )
    # ★ 管理员不走免费额度闸门 —— 用平台 Key 但不限额
    # ★ （上游欠费/单模型额度错误仍由 `llm.py` 按分类处理）。
    if owner_id and is_admin(config):
        return LLMClient(tier=tier)
    return LLMClient(
        tier=tier,
        quota_gate=quota_gate() if owner_id else None,
        owner_id=str(owner_id) if owner_id else "",
    )


#: 用户客户端的缓存。键是用户 id，值是 `(配置指纹, 客户端)`。
_CLIENTS: Dict[int, tuple] = {}


def _fingerprint(config: Dict[str, Any]) -> str:
    """配置指纹。配置变了就重建客户端。"""
    return json.dumps({
        "base_url": config.get("base_url", ""),
        "api_key": config.get("api_key", ""),
        "models": config.get("models", []),
    }, sort_keys=True, ensure_ascii=False)


async def client_for_user(user_id: int, tier: str = "standard") -> LLMClient:
    """取某个用户这次任务该用的客户端。

    **自带 Key 的客户端按用户缓存**：配置没变就复用，连接池也就复用。
    **平台模式的客户端不缓存**：它足够轻（状态在全局闸门与模型池里），
    缓存反而要处理额度闸门归属的问题。

    Args:
        user_id: 用户 id；`0` 表示未登录。
        tier: 平台模式的模型档位。

    Returns:
        LLM 客户端。
    """
    config = await load_config(user_id) if user_id else {
        "provider": "", "base_url": "", "api_key": "", "models": [],
        "role": 0, "email": ""}
    if not has_own_key(config):
        return build_client(config, user_id, tier)

    fingerprint = _fingerprint(config)
    cached = _CLIENTS.get(user_id)
    if cached is not None and cached[0] == fingerprint:
        return cached[1]
    client = build_client(config, user_id, tier)
    _CLIENTS[user_id] = (fingerprint, client)
    return client


def invalidate(user_id: int) -> None:
    """丢掉某个用户的缓存客户端。

    **保存新配置后调用**：不丢的话下一次任务还是用旧 Key。

    Args:
        user_id: 用户 id。

    Returns:
        无。
    """
    _CLIENTS.pop(user_id, None)


async def close_all() -> None:
    """关闭所有缓存的客户端。

    服务退出时调用，免得 keep-alive 连接留下 TIME_WAIT。

    Returns:
        无。
    """
    clients = [item[1] for item in _CLIENTS.values()]
    _CLIENTS.clear()
    for client in clients:
        try:
            await client.close()
        except Exception:  # noqa: BLE001 - 关闭失败不影响退出
            pass
