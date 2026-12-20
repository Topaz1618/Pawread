"""免费额度闸门。

**职责**：约束平台 Key 上的免费调用。两条限制同时生效：

1. **全站总预算**（默认 10 元人民币）—— 所有新用户加在一起
   能消耗的平台成本上限。用完之后任何人都不能再走平台 Key。
2. **单用户额度**（默认够处理一个章节）—— 一个新用户能用的
   token 数。它保证一个用户不会把全站预算吃光。

**为什么放在 Redis 里用 Lua 脚本**：一本书的多个块是并发处理的
（`PAWREAD_CHUNKS` 缺省 8），8 个请求会同时来预占额度。
先读余额再扣减的写法在并发下会超发，所以「读 → 判断 → 扣」
必须在 Redis 内部原子完成，Lua 脚本正好提供这个保证。

**预占与回填**：调用前按预估 token 预占，调用后按实际用量回填
（多退少补）。不能只在实际用量出来后扣减 —— 那时并发请求已经
发出去了，超出的部分拦不住。

**单位**：
- 全站预算用「微元人民币」的整数（1 元 = 1,000,000）。
- 单用户额度用 token 的整数。

**上游**：`pawread/llm.py`（每次模型调用）、`pawread/web/api.py`（展示余额）。
**下游**：Redis 的 `pawread:quota:*` 键。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from redis.exceptions import RedisError

from ..env import get_int, get_str
from ..logging_util import log as _log
from .redis_client import KEY_PREFIX, get_redis

#: 全站免费预算的默认值，单位元人民币。
#:
#: **产品决定，不是测量值**：新用户测试功能的平台成本总额
#: 控制在 10 元以内。可以用 `PAWREAD_FREE_QUOTA_CNY` 覆盖。
DEFAULT_FREE_QUOTA_CNY = 10

#: 单个新用户的默认额度，单位 token。
#:
#: **够处理一个章节**：一个章节（一个块）的输入约几万 token、
#: 输出几千 token，还要留出判断与重试的余量。
#: 精确值应由 `PAWREAD_FREE_QUOTA_TOKENS` 按实际测量结果配置，
#: 这里的缺省是一个保守值。
DEFAULT_FREE_QUOTA_TOKENS = 120_000

#: 参考单价，单位「微分美元 / 百万 token」的合计值，用于把 token 折算成成本。
#:
#: **为什么要折算**：全站预算是钱，单用户额度是 token，两者单位不同，
#: 预占时必须换算到同一个单位才能同时判断。
#: 取模型池里主流档位的输入 + 输出单价之和。
DEFAULT_PRICE_MICRO_USD_PER_MTOKEN = int((0.8 + 2.0) * 1_000_000)

#: 美元兑人民币的汇率，单位「微元人民币 / 美元」。
#:
#: 汇率是外部事实，会变，所以做成配置项而不是写死。
DEFAULT_USD_CNY_RATE = 7.2


def free_quota_cny() -> int:
    """取全站免费预算，单位元。

    Returns:
        预算金额，至少为 0。
    """
    return max(0, get_int("PAWREAD_FREE_QUOTA_CNY", DEFAULT_FREE_QUOTA_CNY))


def free_quota_tokens() -> int:
    """取单用户免费额度，单位 token。

    Returns:
        额度，至少为 0。
    """
    return max(0, get_int("PAWREAD_FREE_QUOTA_TOKENS",
                          DEFAULT_FREE_QUOTA_TOKENS))


DEFAULT_FREE_TOKEN_EXPIRE_AT = "2026-12-31T23:59:59+08:00"


def _parse_expire_at(raw: str) -> datetime:
    """解析到期时间，兼容 `2020-1-01` 这类非零填充写法。"""
    normalized = raw.strip().replace(" ", "T")
    try:
        return datetime.fromisoformat(normalized)
    except ValueError:
        match = re.match(
            r"^(\d{4})-(\d{1,2})-(\d{1,2})[T](\d{1,2}):(\d{2}):(\d{2})(.*)$",
            normalized)
        if match:
            padded = (f"{int(match.group(1)):04d}-{int(match.group(2)):02d}"
                      f"-{int(match.group(3)):02d}T{int(match.group(4)):02d}"
                      f":{match.group(5)}:{match.group(6)}{match.group(7)}")
            return datetime.fromisoformat(padded)
        raise


def free_token_expire_at() -> datetime:
    """读取平台免费 token 的统一到期时间。"""
    raw = get_str("PAWREAD_FREE_TOKEN_EXPIRE_AT",
                  DEFAULT_FREE_TOKEN_EXPIRE_AT).strip()
    try:
        parsed = _parse_expire_at(raw)
    except ValueError as exc:
        _log("free_token_expire_parse_failed", raw=raw, error=str(exc))
        parsed = _parse_expire_at(DEFAULT_FREE_TOKEN_EXPIRE_AT)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def free_token_expired() -> bool:
    """判断平台免费 token 是否已过统一到期时间。"""
    now = datetime.now(timezone.utc)
    expire_at = free_token_expire_at()
    expired = now >= expire_at
    _log("free_token_expire_check",
         now_utc=now.isoformat(),
         expire_at_utc=expire_at.isoformat(),
         expired=int(expired))
    return expired


def price_micro_cny_per_mtoken() -> int:
    """取参考单价，单位「微分人民币 / 百万 token」。

    **整数运算**：单价先按「微分人民币 / 百万 token」算好，
    使用时除以 1,000,000。全程用整数，避免浮点误差在大量调用上累积。

    Returns:
        每百万 token 的微分人民币数。
    """
    per_mtok_micro_usd = get_int("PAWREAD_LLM_PRICE_MICRO_USD_PER_MTOKEN",
                                DEFAULT_PRICE_MICRO_USD_PER_MTOKEN)
    rate = get_int("PAWREAD_USD_CNY_RATE_MICRO", DEFAULT_USD_CNY_RATE * 1_000_000)
    # 微美元/百万token × 微元/美元 ÷ 10^6 = 微元/百万token
    return per_mtok_micro_usd * rate // 1_000_000


def tokens_to_micro_cny(tokens: int) -> int:
    """把 token 数折算成成本（微元人民币）。

    Args:
        tokens: token 数。

    Returns:
        成本，单位微元人民币。
    """
    return max(0, tokens) * price_micro_cny_per_mtoken() // 1_000_000


class QuotaExceeded(Exception):
    """免费额度不足。

    字段:
        scope: 是哪一条限制挡住了 —— `global`（全站预算用尽）
            或 `user`（个人额度用尽）。
    """

    def __init__(self, scope: str, message: str = "") -> None:
        super().__init__(message or f"免费额度不足：{scope}")
        self.scope = scope
        self.message = message or f"免费额度不足：{scope}"


@dataclass
class Reservation:
    """一次预占的凭据。

    字段:
        owner_id: 用户 id。
        estimated_tokens: 预占的 token 数。
        estimated_micro_cny: 预占的成本，单位微元人民币。
    """

    owner_id: str
    estimated_tokens: int
    estimated_micro_cny: int


#: 全局预算键。
GLOBAL_KEY = f"{KEY_PREFIX}:quota:global:micro_cny"

#: 单用户额度的键前缀。
USER_KEY_PREFIX = f"{KEY_PREFIX}:quota:user:tokens:"


def user_key(owner_id: Any) -> str:
    """取某个用户的额度键。

    Args:
        owner_id: 用户 id。

    Returns:
        Redis 键名。
    """
    return f"{USER_KEY_PREFIX}{owner_id}"


#: 预占脚本。
#:
#: KEYS[1] 全局预算键，KEYS[2] 用户额度键。
#: ARGV[1] 全局初始值（微元），ARGV[2] 用户初始值（token），
#: ARGV[3] 本次预占的 token 数，ARGV[4] 本次预占的成本（微元）。
#:
#: 返回 0 成功，1 全站预算不足，2 用户额度不足。
#:
#: **初始值由脚本写回**：键不存在时用配置的初值初始化，
#: 这样改配置后在下一轮生效，不用手工灌数据。
_RESERVE_LUA = """
local global_left = math.floor(tonumber(redis.call('GET', KEYS[1]) or ARGV[1]))
local user_left   = math.floor(tonumber(redis.call('GET', KEYS[2]) or ARGV[2]))
local tokens      = math.floor(tonumber(ARGV[3]))
local cost        = math.floor(tonumber(ARGV[4]))
if global_left < cost then return 1 end
if user_left < tokens then return 2 end
redis.call('SET', KEYS[1], global_left - cost)
redis.call('SET', KEYS[2], user_left - tokens)
return 0
"""

#: 回填脚本：预占多了就退，少了就补扣。
#:
#: KEYS[1] 全局预算键，KEYS[2] 用户额度键。
#: ARGV[1] 预占的成本，ARGV[2] 实际成本，
#: ARGV[3] 预占的 token，ARGV[4] 实际 token。
_SETTLE_LUA = """
local refund_cost   = math.floor(tonumber(ARGV[1]) - tonumber(ARGV[2]))
local refund_tokens = math.floor(tonumber(ARGV[3]) - tonumber(ARGV[4]))
if refund_cost ~= 0 then
  redis.call('INCRBY', KEYS[1], refund_cost)
end
if refund_tokens ~= 0 then
  redis.call('INCRBY', KEYS[2], refund_tokens)
end
return 1
"""


class QuotaGate:
    """免费额度闸门。

    **无状态**：所有余额都在 Redis 里，进程重启不丢，
    多进程部署也共享同一份账。
    """

    async def initialize(self, owner_id: Any, token_amount: int) -> bool:
        """只在用户额度键不存在时写入初始额度。

        **不覆盖已有余额**：登录绑定时调用，保证老用户不会因为重新
        领取欢迎礼包而丢失剩余额度。Redis 用 SET NX 保证并发安全。

        Args:
            owner_id: 用户 id。
            token_amount: 初始 token 数。

        Returns:
            本次是否真的初始化了额度键。
        """
        amount = max(0, int(token_amount))
        try:
            return bool(await get_redis().set(
                user_key(owner_id), amount, nx=True))
        except RedisError:
            return False

    async def set_user_tokens(self, owner_id: Any, token_amount: int) -> int:
        """直接设置用户余额，仅用于测试模式。

        Args:
            owner_id: 用户 id。
            token_amount: 要设置的 token 数。

        Returns:
            实际写入的余额。
        """
        amount = max(0, int(token_amount))
        await get_redis().set(user_key(owner_id), amount)
        return amount

    async def reserve(self, owner_id: Any, estimated_tokens: int) -> Reservation:
        """检查并预占额度。

        Args:
            owner_id: 用户 id。
            estimated_tokens: 预估 token 消耗。

        Returns:
            预占凭据，回填时原样传回 `settle`。

        Raises:
            QuotaExceeded: 全站预算、个人额度不足或免费 token 过期时抛出。
            RedisError: Redis 不可用时抛出，调用方按额度不足处理。
        """
        if free_token_expired():
            raise QuotaExceeded("expired")
        tokens = max(1, int(estimated_tokens))
        cost = tokens_to_micro_cny(tokens)
        # Lua 的 tonumber 只认浮点数，整数原样传进去会在比较时变成浮点，
        # 相减后留下 "9838720.0" 这样的值。统一传浮点、命令内取整。
        result = await get_redis().eval(
            _RESERVE_LUA, 2,
            GLOBAL_KEY, user_key(owner_id),
            str(float(free_quota_cny() * 1_000_000)),
            str(float(free_quota_tokens())),
            str(float(tokens)),
            str(float(cost)),
        )
        if int(result) == 1:
            raise QuotaExceeded("global")
        if int(result) == 2:
            raise QuotaExceeded("user")
        return Reservation(owner_id=str(owner_id),
                           estimated_tokens=tokens,
                           estimated_micro_cny=cost)

    async def settle(self, reservation: Reservation,
                     actual_tokens: int) -> None:
        """按实际用量回填。

        **失败不抛异常**：回填发生在调用结束之后，
        这里出错不该把一个已经成功的请求变成失败。
        多扣的部分会在下次预占时自然被抵掉。

        Args:
            reservation: `reserve` 返回的凭据。
            actual_tokens: 实际 token 消耗。

        Returns:
            无。
        """
        actual = max(0, int(actual_tokens))
        try:
            await get_redis().eval(
                _SETTLE_LUA, 2,
                GLOBAL_KEY, user_key(reservation.owner_id),
                str(reservation.estimated_micro_cny),
                str(tokens_to_micro_cny(actual)),
                str(reservation.estimated_tokens),
                str(actual),
            )
        except RedisError:
            pass

    async def remaining(self, owner_id: Any) -> Dict[str, Any]:
        """读剩余额度，供资料页展示。

        Args:
            owner_id: 用户 id。

        Returns:
            含 `global_micro_cny`、`global_cny`、`user_tokens`、
            `user_limit_tokens`、`global_limit_cny` 的字典。
            Redis 不可用时按「满额」返回，页面不会显示成 0。
        """
        global_limit = free_quota_cny() * 1_000_000
        user_limit = free_quota_tokens()
        try:
            client = get_redis()
            pipe = client.pipeline()
            pipe.get(GLOBAL_KEY)
            pipe.get(user_key(owner_id))
            raw_global, raw_user = await pipe.execute()
            global_left = int(raw_global) if raw_global is not None else global_limit
            user_left = int(raw_user) if raw_user is not None else user_limit
        except (RedisError, ValueError):
            global_left = global_limit
            user_left = user_limit
        return {
            "global_micro_cny": max(0, global_left),
            "global_cny": round(max(0, global_left) / 1_000_000, 4),
            "global_limit_cny": free_quota_cny(),
            "user_tokens": max(0, user_left),
            "user_limit_tokens": user_limit,
        }


#: 进程内单例。它无状态，单例只是为了少建对象。
_GATE: Optional[QuotaGate] = None


def quota_gate() -> QuotaGate:
    """取额度闸门。

    Returns:
        进程内单例。
    """
    global _GATE
    if _GATE is None:
        _GATE = QuotaGate()
    return _GATE
