"""Pawread LLM 客户端。

**职责**：封装百炼（DashScope）模型调用，负责

1. 模型池与按模型维度的额度记账；
2. 额度用尽时自动切换到下一个模型（用尽即停）；
3. 原生端点调用，**搜索能力只在原生端点生效**；
4. 模型不支持原生端点时自动改走兼容端点；
5. 结构化 JSON 输出与用量记录。

**上游**：`pipeline.py` 的规范化、站点建议、总结三个阶段。
**下游**：`pipeline.py` 的各阶段返回值。

**两个端点的分工**（实测 2026-12-05，195 个模型全量探测）：

| 端点 | 可调用模型数 | 联网搜索 | 协议 |
|---|---|---|---|
| 原生 | 39 | 支持 | 百炼自有格式 |
| 兼容 | 86（含原生那 39 个） | **不支持** | OpenAI Chat Completions |

**为什么不用 compatible-mode 单独跑**：实测 `extra_body.enable_search` 在
compatible-mode 端点被静默忽略 —— 不报错，但模型会自称不做实时搜索，
且 `usage.plugins.search` 缺失。原生端点
`/api/v1/services/aigc/text-generation/generation` 才返回
`usage.plugins.search.count`。详见 `docs/MODELS.md`。

**为什么仍要保留兼容端点**：新一批模型（`qwen4-max`、`qwen3.7-plus`、
`qwen3.5-plus`）在原生端点直接返回 `400 url error`，只有兼容端点能调通，
而它们的免费额度是每模型 1M token。原生端点报 `url error` 时自动回退到
兼容端点，即可把可用模型从 39 个扩到 86 个。

**关于联网搜索**：全项目没有任何调用方传 `search=True`
（`grep 'search=True'` 无结果）—— 读书、书名规范化、笔记合并全部
处理本地内容，不需要外部信息。因此兼容端点「不支持搜索」这一限制
目前不构成阻碍。

**免费额度**：按模型各 1M token 计（实测数据，见 `data/model_pool.json`）。
本模块不使用任何付费 API。

**并发契约**（本次改造新增）：

`LLMClient` 是全项目唯一的模型调用入口，同时提供同步与异步两套 API：

| 方法 | 用途 | 并发安全保证 |
|---|---|---|
| `complete_async()` | **主路径** —— 事件循环内调用 | 协程安全（同一 loop 内共享） |
| `complete()` | 兼容层 —— 同步代码与 CLI 用 | 线程安全（`threading.RLock` 保护状态） |

**三类安全性分开处理**：

1. **状态安全** —— `usages` 列表与 `ModelPool` 的额度记账由
   `self._state_lock`（`threading.RLock`）保护。**锁只在修改状态时持有，
   网络请求期间绝不持锁** —— 否则并发请求会被重新串行化。
2. **连接安全** —— 长生命周期的 `httpx.AsyncClient` 由**一个事件循环**拥有，
   在该 loop 内被多个协程共享。**不跨线程、不跨 loop 使用。**
   同步路径用独立的 `httpx.Client`，两者共用同一套限流额度。
3. **限流安全** —— 全局 `asyncio.Semaphore`（`PAWREAD_LLM_CONCURRENCY`）
   是**进程内单例**，所有书、所有块、所有合并请求共享它。

**为什么主路径改成异步 HTTP**：`urllib.request.urlopen` 是同步阻塞的，
只能靠 `to_thread` 丢进线程池 —— **线程数就成了并发上限**。
`httpx.AsyncClient` 在等响应时不占线程，并发数与线程数解耦。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import httpx

from .env import get_int, get_str, load_env
from .logging_util import log as _log

#: 项目根目录。
ROOT = Path(__file__).resolve().parent.parent

#: 模型池配置文件。
MODEL_POOL_PATH = Path(__file__).resolve().parent.parent / "data" / "model_pool.json"

#: 百炼原生端点。搜索能力只在这里生效。
NATIVE_ENDPOINT = ("https://dashscope.aliyuncs.com/api/v1/services/"
                   "aigc/text-generation/generation")

#: 百炼兼容端点（OpenAI Chat Completions 协议）。
#:
#: 新一批模型（`qwen4-max`、`qwen3.7-plus`、`qwen3.5-plus` 等）在原生端点
#: 返回 `400 url error`，只有这个端点能调通。实测 2026-12-05：
#: 原生端点可调用 39 个模型，兼容端点额外可用 47 个。
COMPAT_ENDPOINT = ("https://dashscope.aliyuncs.com/compatible-mode/v1/"
                   "chat/completions")

#: 原生端点报这个错时，改走兼容端点。
#:
#: 百炼对「模型不支持该端点」统一返回 `url error`，与网络无关。
ENDPOINT_UNSUPPORTED_MARKERS = (
    "url error",
    "model not exist",
)

#: 全局 LLM 并发上限的缺省值。
#:
#: **这是所有书、所有块、所有合并请求共享的上限** —— 不是每本书一个。
#: 16 本书 × 8 块 = 128 个潜在请求，但全局只有这么多个能在飞，
#: 其余在信号量上排队。这样「并发度」由一个数字控制，
#: 不会因为书变多而失控。
DEFAULT_LLM_CONCURRENCY = 96

#: HTTP 连接池的连接数上限。
#:
#: **要 ≥ 全局信号量** —— 否则信号量放行 96 个请求，
#: 连接池只有 32 条连接，多出来的会卡在 httpx 内部排队，
#: 信号量的数字就名不副实。
DEFAULT_MAX_CONNECTIONS = 128

#: HTTP 连接池的 keep-alive 连接数。
#:
#: **复用连接省掉每次请求的 TLS 握手** —— 实测新建连接比复用慢 3–5 倍。
DEFAULT_MAX_KEEPALIVE = 96


def llm_concurrency() -> int:
    """取全局 LLM 并发上限。

    **这是模型请求速率的唯一闸门** —— 进程内单例信号量，
    所有调用方共享。

    环境变量 `PAWREAD_LLM_CONCURRENCY` 可以覆盖，缺省 96。
    小于 1 的值按 1 处理。

    Returns:
        并发上限，至少为 1。
    """
    return max(1, get_int("PAWREAD_LLM_CONCURRENCY",
                          DEFAULT_LLM_CONCURRENCY))


class _ConcurrencyGate:
    """全局 LLM 请求闸门。

    **为什么不用 `asyncio.Semaphore` 直接做** —— 同步路径
    （`complete()`）跑在普通线程里，没有事件循环，
    `asyncio.Semaphore` 在那里用不了。

    **这个实现两边都能用** —— 异步路径用 `async with`，
    同步路径用普通 `with`。两者共用同一个计数，
    所以「同步 + 异步」的合计并发数也被同一个上限管住。

    **不持锁跨越 IO** —— 计数修改在锁内，网络等待在锁外。
    否则并发请求会被这把锁重新串行化。
    """

    def __init__(self, limit: int) -> None:
        """初始化闸门。

        Args:
            limit: 最大并发数。
        """
        self._limit = limit
        self._active = 0
        self._lock = threading.Lock()
        #: 等待者计数 —— 只用于观测。
        self._waiting = 0
        #: 异步路径的等待事件。`None` 表示还没有异步调用方。
        self._async_event: Optional[asyncio.Event] = None
        #: 异步等待事件归属的事件循环。
        #:
        #: **必须单独记** —— `asyncio.Event.get_loop()` 在 Python 3.10
        #: 被移除了（3.8–3.9 有，3.10+ 只有 `get_running_loop()`）。
        #: 跨线程唤醒要用 `call_soon_threadsafe`，那就必须知道是哪个 loop。
        self._async_loop: Optional[asyncio.AbstractEventLoop] = None

    @property
    def limit(self) -> int:
        """并发上限。

        Returns:
            最大并发数。
        """
        return self._limit

    @property
    def active(self) -> int:
        """当前在飞的数量。

        Returns:
            在飞请求数。
        """
        with self._lock:
            return self._active

    def try_acquire(self) -> bool:
        """尝试占一个名额，不等待。

        Args:
            无。

        Returns:
            拿到名额返回 True；已达上限返回 False。
        """
        with self._lock:
            if self._active >= self._limit:
                return False
            self._active += 1
            return True

    def release(self) -> None:
        """释放一个名额。

        Args:
            无。

        Returns:
            无。
        """
        with self._lock:
            if self._active > 0:
                self._active -= 1
        self._wake_async_waiters()

    def _wake_async_waiters(self) -> None:
        """唤醒异步等待者。

        **跨线程安全** —— 释放可能发生在别的线程（同步路径），
        所以用 `call_soon_threadsafe` 而不是直接 `event.set()`。

        Args:
            无。

        Returns:
            无。
        """
        event = self._async_event
        loop = self._async_loop
        if event is None or loop is None:
            return
        if loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:
            # loop 已经关了 —— 没有等待者可唤醒。
            pass

    def acquire_sync(self, timeout: Optional[float] = None) -> bool:
        """同步占用一个名额。

        **同步路径用这个** —— 在普通线程里等条件变量。

        Args:
            timeout: 最长等待秒数。`None` 表示无限等。

        Returns:
            拿到名额返回 True；超时返回 False。
        """
        with self._lock:
            if self._active < self._limit:
                self._active += 1
                return True
            self._waiting += 1
        deadline = None if timeout is None else (time.monotonic() + timeout)
        while True:
            with self._lock:
                if self._active < self._limit:
                    self._active += 1
                    self._waiting -= 1
                    return True
            if deadline is not None and time.monotonic() >= deadline:
                with self._lock:
                    self._waiting -= 1
                return False
            # 短睡轮询 —— 释放方会 `call_soon_threadsafe` 唤醒异步方，
            # 同步方这里只能轮询。粒度够细，代价可以忽略。
            time.sleep(0.01)

    async def acquire_async(self) -> None:
        """异步占用一个名额。

        **不忙等** —— 用 `asyncio.Event` 等释放通知。

        **名额不会泄漏** —— 等待期间被取消时，本协程并没有占住
        名额（名额是拿到时才 +1 的），所以取消时**不能**调用
        `release()` —— 那会把别人的名额减掉，让并发数虚高。

        竞态处理：取消与「拿到名额」同时发生时，`acquire` 内部
        已经把计数 +1 了但协程被取消。这种情况下名额确实泄漏了。
        所以这里用 `acquired` 标志区分两种情况。

        Args:
            无。

        Returns:
            无。
        """
        acquired = False
        try:
            while True:
                with self._lock:
                    if self._active < self._limit:
                        self._active += 1
                        acquired = True
                        return
                event = self._async_event
                if event is None:
                    event = asyncio.Event()
                    self._async_event = event
                    self._async_loop = asyncio.get_running_loop()
                else:
                    self._async_loop = asyncio.get_running_loop()
                try:
                    event.clear()
                    await event.wait()
                except asyncio.CancelledError:
                    raise
            # 只有真的拿到名额才需要归还。
        except asyncio.CancelledError:
            # ★ 拿到名额之后被取消 —— 名额要还回去。
            # ★ 没拿到就还 —— 那会把别人的名额减掉。
            if acquired:
                self.release()
            raise

    def stats(self) -> Dict[str, int]:
        """取闸门状态。

        Returns:
            含 `limit`、`active`、`waiting` 的字典。
        """
        with self._lock:
            return {
                "limit": self._limit,
                "active": self._active,
                "waiting": self._waiting,
            }


#: 进程内全局闸门。**所有 LLMClient 实例共用这一个** ——
#: 否则每本书建一个客户端就等于绕过限流。
_GATE = _ConcurrencyGate(llm_concurrency())


def global_gate() -> _ConcurrencyGate:
    """取全局 LLM 闸门。

    Returns:
        进程内单例的闸门。
    """
    return _GATE


def reset_global_gate(limit: Optional[int] = None) -> _ConcurrencyGate:
    """重建全局闸门 —— 供测试用。

    Args:
        limit: 新上限。`None` 表示按环境变量重算。

    Returns:
        新的全局闸门。
    """
    global _GATE
    _GATE = _ConcurrencyGate(limit if limit is not None
                              else llm_concurrency())
    return _GATE


class LLMError(RuntimeError):
    """LLM 调用失败。

    字段:
        status: HTTP 状态码，0 表示网络层失败。
        error_type: 百炼返回的错误码，无则为 None。
        message: 错误消息。
    """

    def __init__(self, message: str, status: int = 0,
                 error_type: Optional[str] = None) -> None:
        super().__init__(message)
        self.status = status
        self.error_type = error_type
        self.message = message


class QuotaExhaustedError(LLMError):
    """免费额度耗尽。

    **是 `LLMError` 的子类**：调用方现有的错误处理不用改，
    只有需要区分「额度用尽」与「别的失败」的地方额外判断。

    字段:
        scope: `global`（全站预算用尽）或 `user`（个人额度用尽）。
    """

    def __init__(self, scope: str, message: str = "") -> None:
        super().__init__(message or f"免费额度已耗尽：{scope}",
                         status=0, error_type="quota_exhausted")
        self.scope = scope


@dataclass
class LLMUsage:
    """一次 LLM 调用的用量记录。

    字段:
        model: 实际使用的模型。
        prompt_tokens: 输入 token 数。
        completion_tokens: 输出 token 数。
        total_tokens: 总 token 数。
        search_count: 触发的搜索次数，0 表示未联网。
        latency_ms: 耗时毫秒。
        error: 失败时的错误消息，成功时为空串。
    """

    model: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    search_count: int = 0
    latency_ms: int = 0
    error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        """转为可 JSON 序列化的字典。

        Returns:
            用量字典。
        """
        return {
            "model": self.model,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "search_count": self.search_count,
            "latency_ms": self.latency_ms,
            "error": self.error,
        }


@dataclass
class ModelBudget:
    """单个模型的额度记账。

    字段:
        model: 模型名。
        limit: 额度上限（token）。0 表示不限。
        used: 已消耗 token。
        calls: 调用次数。
        exhausted: 额度是否已用尽。
    """

    model: str
    limit: int = 0
    used: int = 0
    calls: int = 0
    exhausted: bool = False

    @property
    def remaining(self) -> int:
        """剩余额度。limit 为 0 时返回无限大的整数。

        Returns:
            剩余 token 数。
        """
        if self.limit <= 0:
            return 2 ** 62
        return max(0, self.limit - self.used)

    def can_afford(self, estimated: int) -> bool:
        """判断剩余额度是否够一次预估消耗的调用。

        额度已耗尽的模型一律不可用。注意 `estimated` 为 0 时
        仍要求剩余额度大于 0 —— 否则额度刚好用尽的模型会被反复选中。

        Args:
            estimated: 预估 token 消耗。

        Returns:
            够用时返回 True。
        """
        if self.exhausted:
            return False
        if self.limit <= 0:
            return True
        remaining = self.limit - self.used
        return remaining > 0 and remaining >= estimated


class ModelPool:
    """模型池。按档位顺序使用，额度用尽即停并切换下一���。

    档位定义在 `data/model_pool.json` 的 `tiers` 字段，
    每档是模型名列表。测试阶段用 `test` 档（`qwen-flash`）。

    **线程安全** —— 额度记账（`record`）会被并发调用：
    异步路径下多个协程同时记账，同步路径下多个线程同时记账。
    所有对 `_budgets` 的读写都在 `self._lock` 内完成。

    **锁的粒度是「一次记账」** —— 不跨越网络请求。
    """

    def __init__(self, pool_path: Path = MODEL_POOL_PATH,
                 exhausted_path: Optional[Path] = None) -> None:
        """初始化模型池。

        Args:
            pool_path: 模型池配置文件路径。
            exhausted_path: 额度已用尽模型的持久化文件。缺省时落在
                `data/state/model_exhausted.json`（与模型池配置同级的
                `state/` 目录）。空字符串表示不落盘（测试可用）。
        """
        if exhausted_path is None:
            exhausted_path = self._default_exhausted_path(pool_path)
        self._exhausted_path: Optional[Path] = (
            Path(exhausted_path) if str(exhausted_path) else None)
        config = json.loads(pool_path.read_text(encoding="utf-8"))
        self._tiers: Dict[str, List[str]] = {}
        for tier, value in (config.get("tiers") or {}).items():
            if tier.startswith("_"):
                continue
            # 档位结构为 {"_desc": 说明, "models": [模型名, ...]}
            if isinstance(value, dict):
                names = value.get("models") or []
            else:
                names = value
            self._tiers[tier] = [str(m) for m in names
                                 if not str(m).startswith("_")]
        per_model = (config.get("budget") or {}).get("per_model_tokens", 0)
        self._budgets: Dict[str, ModelBudget] = {}
        # ★ 保护 _budgets —— 额度记账会被并发调用：
        # 异步路径下多个协程同时记账，同步路径下多个线程同时记账。
        self._lock = threading.RLock()
        for models in self._tiers.values():
            for name in models:
                self._budgets.setdefault(name, ModelBudget(model=name,
                                                          limit=per_model))
        self._load_persisted_exhausted()

        #: 每个档位的轮转指针。键是档位名，值是下次从第几个模型开始找。
        #:
        #: **必须有** —— 不轮转的话所有流量压在第一个模型上，
        #: 1M 额度用完就废，同档位其它模型白白闲置。
        #: 详见 `pick()`。
        self._rotation: Dict[str, int] = {tier: 0 for tier in self._tiers}

    @staticmethod
    def _default_exhausted_path(pool_path: Path) -> Path:
        """缺省的持久化文件：模型池配置同级目录下的 `state/`。"""
        return Path(pool_path).resolve().parent / "state" / "model_exhausted.json"

    def _load_persisted_exhausted(self) -> None:
        """把磁盘上已用尽的模型标记读回来，重启后继续跳过它们。"""
        if self._exhausted_path is None or not self._exhausted_path.exists():
            return
        try:
            data = json.loads(self._exhausted_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        names = data.get("exhausted") if isinstance(data, dict) else data
        if not isinstance(names, list):
            return
        for name in names:
            budget = self._budgets.get(str(name))
            if budget is None:
                continue
            if budget.limit > 0:
                budget.used = budget.limit
            budget.exhausted = True

    def _persist_exhausted(self) -> None:
        """把当前已用尽的模型写回磁盘。调用方须已持有 `_lock`。"""
        if self._exhausted_path is None:
            return
        names = sorted(b.model for b in self._budgets.values() if b.exhausted)
        try:
            self._exhausted_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self._exhausted_path.with_suffix(".json.tmp")
            tmp_path.write_text(
                json.dumps({"exhausted": names}, ensure_ascii=False, indent=2),
                encoding="utf-8")
            tmp_path.replace(self._exhausted_path)
        except OSError:
            pass

    def clear_exhausted(self, model: str = "") -> None:
        """清除用尽标记（充值或额度恢复后调用），并写回磁盘。

        Args:
            model: 要恢复的模型名；空串表示恢复全部。
        """
        with self._lock:
            for budget in self._budgets.values():
                if model and budget.model != model:
                    continue
                budget.exhausted = False
                if budget.limit > 0 and budget.used >= budget.limit:
                    budget.used = 0
            self._persist_exhausted()

    @property
    def tiers(self) -> Dict[str, List[str]]:
        """可用档位。

        Returns:
            档位名到模型名列表的映射。
        """
        return self._tiers

    def models_for(self, tier: str) -> List[str]:
        """取指定档位的模型列表。

        Args:
            tier: 档位名。

        Returns:
            模型名列表；档位不存在时返回空列表。
        """
        return list(self._tiers.get(tier, []))

    def has_tier(self, tier: str) -> bool:
        """判断档位是否存在且非空。

        **降档逻辑要用它** —— 档位存在但模型列表为空时，
        降过去也调不通。

        Args:
            tier: 档位名。

        Returns:
            档位可用时返回 True。
        """
        return bool(self._tiers.get(tier))

    def budget(self, model: str) -> ModelBudget:
        """取某模型的额度记录。

        **返回的是引用，不是副本** —— 调用方拿到的 `ModelBudget`
        仍然会被并发修改。要读一致的快照用 `snapshot()`。

        Args:
            model: 模型名。

        Returns:
            额度记录；模型不在池内时新建一条不限额记录。
        """
        # ★ 锁住「查不到就新建」这个整体 ——
        # ★ 不加锁时两个线程会各自建一条，后写的覆盖先写的，
        # ★ 先前那条上记的 token 就丢了。
        with self._lock:
            if model not in self._budgets:
                self._budgets[model] = ModelBudget(model=model, limit=0)
            return self._budgets[model]

    def pick(self, tier: str, estimate: int = 0) -> Optional[str]:
        """从档位里挑一个额度够用的模型。

        **轮转挑选，不是固定取第一个。**

        实测（2026-12-07）：档位里有 17 个模型，每个 1M token
        额度，合计 17M。如果每次都取第一个，所有流量都压在
        `qwen-plus-latest` 一个模型上，1M 用完就废，
        后面 16 个模型白白闲置。

        轮转之后，每个模型分摊到 1/17 的流量，
        **整档位的总额度才是 17M 而不是 1M**。

        **轮转指针在锁内自增** —— 保证并发下不会有两个协程
        拿到同一个模型的同一个名额。

        Args:
            tier: 档位名。
            estimate: 预估 token 消耗。

        Returns:
            模型名；档位内所有模型额度都不够时返回 None。
        """
        names = self.models_for(tier)
        if not names:
            return None
        with self._lock:
            # ★ 从轮转指针开始扫一圈 —— 每个模型都有机会被选中。
            start = self._rotation.get(tier, 0) % len(names)
            for offset in range(len(names)):
                name = names[(start + offset) % len(names)]
                budget = self._budgets.get(name)
                # ★ 在锁内判额度 —— 否则读到的 used 是过期值，
                # ★ 可能选中一个其实已经用尽额度的模型。
                if budget is None or budget.can_afford(estimate):
                    # ★ 指针前移 —— 下次从下一个模型开始。
                    self._rotation[tier] = (start + offset + 1) % len(names)
                    return name
        return None

    def record(self, model: str, tokens: int) -> None:
        """记账一次调用的 token 消耗。

        **锁的粒度是「一次记账」** —— 只包住这几行，
        绝不跨越网络请求。否则并发请求会被这把锁重新串行化。

        Args:
            model: 模型名。
            tokens: 本次消耗的 token 数。
        """
        # ★ 读-改-写必须原子 ——
        # ★ `budget.used += tokens` 是三步（读→加→写），
        # ★ 并发时后写的会覆盖先写的，实测 8 线程下丢 30% 的记账。
        with self._lock:
            budget = self.budget(model)
            budget.used += max(0, tokens)
            budget.calls += 1
            if budget.limit > 0 and budget.used >= budget.limit:
                budget.exhausted = True

    def mark_exhausted(self, model: str) -> None:
        """把某个模型标记为额度用尽。

        **为什么必须有这个** —— 百炼返回 `403 Free quota exhausted`
        时，本地的 `used` 计数根本不会增长（请求根本没被处理）。
        所以 `record()` 永远不会把这个模型标成 `exhausted`，
        `pick()` 下一次还会选中它 —— **每个块都要白撞一次 403**。

        实测（2026-12-07）：`standard` 档第一个模型 `qwen-plus`
        额度已用尽，一个块要发 3 个请求才失败：
        `qwen-plus` → `deepseek-v4-flash-0731` → `qwen3.7-max`。
        一本 139 块的书就是 417 次废请求。

        **标记之后** —— `pick()` 会跳过它，同档位的下一个模型
        （如 `qwen-plus-latest`）直接可用，**一个块一次请求就成功**。

        Args:
            model: 模型名。

        Returns:
            无。
        """
        with self._lock:
            in_pool = any(model in names for names in self._tiers.values())
            budget = self.budget(model)
            # ★ `used` 顶到 limit —— 这样 `summary()` 里
            # ★ 「剩 0 / 共 1M」与控制台显示一致。
            if budget.limit > 0:
                budget.used = budget.limit
            budget.exhausted = True
            # ★ 落盘 —— 只记池内模型；用户自带模型不在池里，
            # ★ 不写文件（它们的取舍由用户配置决定）。
            if in_pool:
                self._persist_exhausted()

    def exhausted_models(self) -> List[str]:
        """列出额度用尽的模型。

        Returns:
            用尽的模型名列表。
        """
        with self._lock:
            return [b.model for b in self._budgets.values() if b.exhausted]

    def summary(self) -> Dict[str, Any]:
        """池的用量汇总。

        Returns:
            含总量与逐模型明细的字典。
        """
        # ★ 锁内读全部字段 —— 否则汇总出来的数字是拼凑的快照，
        # ★ 不同字段可能来自不同时刻。
        with self._lock:
            return {
                "total_tokens": sum(b.used for b in self._budgets.values()),
                "total_calls": sum(b.calls for b in self._budgets.values()),
                "exhausted": [b.model for b in self._budgets.values()
                              if b.exhausted],
                "by_model": {
                    b.model: {"used": b.used, "calls": b.calls,
                              "limit": b.limit, "exhausted": b.exhausted}
                    for b in self._budgets.values() if b.calls
                },
            }


class LLMClient:
    """百炼模型客户端。

    用法：
        client = LLMClient(tier="standard")
        text, usage = client.complete("你好")

    **档位会自动往下退** —— 某个档位的额度用尽时
    （百炼返回 `403 Free quota exhausted`），
    自动换到下一个更贵的档位继续跑，而不是整本失败。

    **并发契约**（本次改造的核心）：

    | 方法 | 用途 | 保证 |
    |---|---|---|
    | `complete_async()` | **主路径** —— 事件循环内调用 | 协程安全 |
    | `complete()` | 兼容层 —— CLI 与同步代码用 | 线程安全 |

    **三类安全分开处理**：

    1. **状态安全** —— `self._state_lock`（`threading.RLock`）保护
       `usages` 与额度记账。**锁只在记账那几行持有，
       网络请求期间绝不持锁** —— 否则并发请求会被重新串行化，
       异步改造就白做了。
    2. **连接安全** —— 长生命周期的 `httpx.AsyncClient` 由
       **创建它的那个事件循环**拥有，在该 loop 内被多个协程共享。
       **不跨线程、不跨 loop 使用。** 同步路径用独立的 `httpx.Client`。
    3. **限流安全** —— 全局闸门 `global_gate()` 是进程内单例，
       同步与异步路径**共用同一个额度**。
    """

    #: 额度不足时可以退到的档位，按成本从低到高。
    #: 顺序与 `data/model_pool.json` 的 `tiers` 一致。
    #:
    #: **`compat_only` 与 `other` 不在降档链里** ——
    #: 它们是「原生端点不可用」的模型，不是「更贵」的模型，
    #: 降档到它们没有成本上的意义。它们的用途是**同档位内
    #: 额度用尽时的替补**（`pick()` 会在同档位里轮换）。
    FALLBACK_TIERS = ("test", "standard", "quality", "max")

    #: 单个模型免费额度用尽的错误特征 —— 只影响当前模型，
    #: 标记后换同档下一个模型重试（上限 `MAX_QUOTA_RETRIES` 次）。
    #: `429` 是限流，换模型同样可能避开，并入这一类。
    QUOTA_ERROR_MARKERS = (
        "Free quota exhausted",
        "quota exhausted",
        "ExceedQuota",
        "429",
    )

    #: 账户欠费级错误 —— 换同一账户下任何模型都没用，必须直接失败，
    #: 等充值后才能恢复。**优先级高于单模型额度错误**：
    #: 同时命中两类特征时按欠费处理（见 `_is_quota_error`）。
    ACCOUNT_UNAVAILABLE_MARKERS = (
        "insufficient balance",
        "arrearage",
        "overdue-payment",
        "overdue payment",
        "account is in good standing",
    )

    #: 单模型免费额度用尽后，最多切换下一个模型重试的次数。
    #:
    #: **产品规则（2026-12-11）**：当前模型免费额度用完 → 自动切下个模型，
    #: 最多切 3 次（即一次调用最多试 4 个模型），再失败就明确抛错，
    #: 不无限撞额度。计数按单次调用计、随递归链传递（见 `_quota_retries`
    #: 参数），不按客户端实例计 —— 实例被多个任务/块并发共享，
    #: 按实例计数会让先到的块耗光后面块的重试次数。
    #: 账户欠费不走这条路（见 `ACCOUNT_UNAVAILABLE_MARKERS`）。
    MAX_QUOTA_RETRIES = 3

    def __init__(self, tier: str = "test",
                 pool: Optional[ModelPool] = None,
                 api_key: Optional[str] = None,
                 timeout: int = 180,
                 fallback: bool = True,
                 base_url: str = "",
                 model_chain: Optional[List[str]] = None,
                 quota_gate: Optional[Any] = None,
                 owner_id: str = "",
                 exhausted_path: Optional[Path] = None) -> None:
        """初始化客户端。

        **不创建 HTTP 客户端** —— 异步客户端必须绑定事件循环，
        在 `__init__` 里创建会绑到一个还没启动的 loop 上。
        异步客户端在第一次 `complete_async()` 时惰性创建，
        或由 `initialize()` 显式预热。

        Args:
            tier: 使用的模型档位。默认 `test`（`qwen-flash`）。
            pool: 模型池。缺省时按配置文件新建。
            api_key: API Key。缺省读 `DASHSCOPE_API_KEY` 环境变量。
            timeout: 单次请求超时秒数。
            fallback: 档位额度用尽时是否自动降档。
            base_url: 用户自带的 OpenAI 兼容接口地址。非空时
                **所有请求都发往它**，不走百炼的两个端点。
            model_chain: 用户选定的模型顺序。非空时按它取模型，
                不再走档位轮转；前面的失败才用后面的。
            quota_gate: 免费额度闸门。与 `owner_id` 同时给出时
                每次调用都会预占并回填额度。
            owner_id: 任务所有者 id。空串表示不记额度
                （CLI、脚本、测试都不限额）。
            exhausted_path: 透传给新建 `ModelPool` 的持久化路径。
                传了 `pool` 时忽略。测试传空串禁用落盘。
        """
        self.tier = tier
        self.pool = pool or ModelPool(exhausted_path=exhausted_path)
        self.api_key = api_key or get_str("DASHSCOPE_API_KEY")
        self.timeout = timeout
        self.fallback = fallback
        #: 用户自带的接口地址。非空时改走 OpenAI 兼容协议。
        self.base_url = (base_url or "").rstrip("/")
        #: 用户选定的模型顺序。
        self.model_chain = list(model_chain or [])
        #: 免费额度闸门与归属用户。
        self.quota_gate = quota_gate
        self.owner_id = owner_id or ""
        self.usages: List[LLMUsage] = []
        # ★ 保护 usages 与额度记账。
        # ★ RLock 而不是 Lock —— `record()` 内部会调 `budget()`，
        # ★ 那是同一把锁，必须可重入。
        self._state_lock = threading.RLock()
        # ★ 长生命周期的异步客户端。**惰性创建** ——
        # ★ 必须绑定到真正运行的事件循环上。
        self._async_client: Optional[httpx.AsyncClient] = None
        # ★ 同步路径的客户端。连接池独立，但**闸门是同一个**。
        self._sync_client: Optional[httpx.Client] = None
        # ★ 这个客户端归属的事件循环 —— 用来检测「跨 loop 复用」。
        self._async_loop: Optional[asyncio.AbstractEventLoop] = None
        # ★ 额度重试计数不放实例上 —— 客户端被多个任务/块并发共享，
        # ★ 按实例计数会互相耗光重试次数。计数随单次调用的递归链传递
        # ★ （`complete` / `_complete_async_impl` 的 `quota_retries` 参数）。

    def _is_account_unavailable(self, message: str) -> bool:
        """判断错误是不是账户级不可用。"""
        text = (message or "").lower()
        return any(marker in text for marker in self.ACCOUNT_UNAVAILABLE_MARKERS)

    def _is_quota_error(self, message: str) -> bool:
        """判断错误是不是「额度用尽」。

        **额度问题和网络抖动要分开** —— 额度用尽可以降档重试，
        网络错误重试多少次都没用。

        Args:
            message: 错误信息。

        Returns:
            是额度问题返回 True。
        """
        # ★ 欠费优先 —— 欠费报错里常带概括性的额度词，
        # ★ 若先判单模型额度，就会白白换 3 个模型全撞同一堵墙。
        if self._is_account_unavailable(message):
            return False
        text = (message or "").lower()
        return any(marker.lower() in text
                   for marker in self.QUOTA_ERROR_MARKERS)

    def _next_tier(self) -> Optional[str]:
        """找下一个可降的档位。

        Returns:
            档位名；已经到最贵的一档时返回 None。
        """
        try:
            position = self.FALLBACK_TIERS.index(self.tier)
        except ValueError:
            return None
        for candidate in self.FALLBACK_TIERS[position + 1:]:
            if self.pool.has_tier(candidate):
                return candidate
        return None

    def _retry_after_quota_error(self, target: str, retries: int = 0) -> bool:
        """额度用尽后的重试决策。**返回是否要继续重试。**

        **为什么不降档 —— 降档是错的动作。**

        档位的意思「这个档位里的模型都好用」。额度用尽的是
        **档位里的某一个模型**，不是整个档位。降档等于「为了
        躲开 `qwen-plus`，跑去用最贵的 `qwen3.7-max`」——
        明明 `standard` 档里还有 `qwen-plus-latest` 等 6 个
        可用模型。

        实测（2026-12-07）：`qwen-plus` 额度用尽后，
        `standard` 档还剩 6 个可用模型；而降档会一路退到
        `max` 档（`qwen3.7-max` 也用尽了），最终落在最贵的
        档位上，且**再也回不去** —— `self.tier` 被永久改写。

        **正确做法** —— 把用尽的模型标记掉，让 `pick()`
        在**同一个档位**里选下一个。降档只在「整个档位都
        用尽」时才发生。

        **重试次数有上限** —— 否则「所有模型都用尽」时会
        无限递归下去。`_quota_retries` 每次重试 +1，
        传到上限 `MAX_QUOTA_RETRIES` 就放弃。

        Args:
            target: 撞额度错误的模型名。

        Returns:
            应该重试时返回 True。
        """
        # ★ 重试次数用尽 —— 放弃，不要无限递归。
        # ★ 上限按「模型总数」给：全部模型都撞一遍额度错误，
        # ★ 也没有第二个模型可试了。
        if retries >= self.MAX_QUOTA_RETRIES:
            return False

        # ★ 标记掉这个模型 —— `pick()` 会跳过它。
        self.pool.mark_exhausted(target)

        # ★ 同档位还有可用模型 —— 直接重试，`pick()` 会选新的。
        if self.pool.pick(self.tier) is not None:
            return True

        # ★ 整个档位都废了 —— 这时才降档。
        next_tier = self._next_tier()
        if next_tier:
            self.tier = next_tier
            return True
        return False

    def _load_env(self) -> None:
        """从 `config/env.local` 补齐缺失的环境变量。

        只在变量缺失时写入，不覆盖已有值。

        Returns:
            无。
        """
        load_env()

    def _post(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """向百炼发起一次请求，模型不支持原生端点时自动改走兼容端点。

        Args:
            payload: 请求体（原生端点格式）。

        Returns:
            解析后的响应体。原生端点返回百炼自有结构，
            兼容端点返回 OpenAI 结构。

        Raises:
            LLMError: 缺少凭据或两个端点都失败时抛出。
        """
        if not self.api_key:
            self._load_env()
            self.api_key = get_str("DASHSCOPE_API_KEY")
        if not self.api_key:
            raise LLMError("缺少 DASHSCOPE_API_KEY，无法调用百炼模型")

        try:
            return self._post_native(payload)
        except LLMError as exc:
            if not self._is_endpoint_unsupported(exc.message):
                raise
            # 原生端点不支持这个模型 —— 改走兼容端点。
            return self._post_compat(payload)

    def _post_native(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """向原生端点发起一次请求。

        Args:
            payload: 请求体。

        Returns:
            解析后的响应体。

        Raises:
            LLMError: 请求失败时抛出。
        """
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            NATIVE_ENDPOINT, data=body,
            headers={"Authorization": f"Bearer {self.api_key}",
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = json.loads(exc.read()).get("message", "")
            except Exception:  # noqa: BLE001 - 错误体可能不是 JSON
                detail = ""
            raise LLMError(
                f"{exc.code} {detail or exc.reason}", status=exc.code) from exc
        except urllib.error.URLError as exc:
            raise LLMError(f"网络错误：{exc.reason}") from exc

    def _post_compat(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """向兼容端点发起一次请求。

        **请求体结构与原生端点不同**：

        - 原生端点：正文放在 `input.messages`，参数放在 `parameters`
        - 兼容端点：正文放在 `messages`，参数平铺在顶层

        `enable_search` 在兼容端点被静默忽略，因此不传。

        Args:
            payload: 原生端点格式的请求体。

        Returns:
            解析后的响应体（OpenAI 格式）。

        Raises:
            LLMError: 请求失败时抛出。
        """
        messages = (payload.get("input") or {}).get("messages") or []
        params = payload.get("parameters") or {}
        compat_payload: Dict[str, Any] = {
            "model": payload.get("model", ""),
            "messages": messages,
        }
        for key in ("max_tokens", "temperature", "response_format"):
            if key in params:
                compat_payload[key] = params[key]
        body = json.dumps(compat_payload).encode("utf-8")
        req = urllib.request.Request(
            COMPAT_ENDPOINT, data=body,
            headers={"Authorization": f"Bearer {self.api_key}",
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = json.loads(exc.read()).get("message", "")
            except Exception:  # noqa: BLE001 - 错误体可能不是 JSON
                detail = ""
            raise LLMError(
                f"{exc.code} {detail or exc.reason}", status=exc.code) from exc
        except urllib.error.URLError as exc:
            raise LLMError(f"网络错误：{exc.reason}") from exc

    def _is_endpoint_unsupported(self, message: str) -> bool:
        """判断错误是不是「该模型不支持原生端点」。

        **与额度问题要分开** —— 端点不支持换一条路就能调通，
        额度用尽换端点也没用。

        Args:
            message: 错误消息。

        Returns:
            是端点不支持时返回 True。
        """
        text = (message or "").lower()
        return any(marker in text for marker in ENDPOINT_UNSUPPORTED_MARKERS)

    # ------------------------------------------------------ 异步 HTTP 层

    async def initialize(self) -> None:
        """预热异步客户端。

        **为什么要显式预热** —— 异步客户端必须在**运行中的**
        事件循环里创建。`__init__` 里创建的话，那个 loop 可能
        还没启动，客户端的连接池会绑到一个错的 loop 上。

        **幂等** —— 重复调不会重建连接池。

        Returns:
            无。
        """
        self._get_async_client()

    def _get_async_client(self) -> httpx.AsyncClient:
        """取异步客户端，必要时惰性创建。

        **长生命周期** —— 连接池（keep-alive）跨请求复用，
        省掉每次请求的 TCP + TLS 握手。实测新建连接比复用慢 3–5 倍。

        **单一 loop 拥有** —— `httpx.AsyncClient` 绑定在创建它的
        事件循环上。官方文档明确说明它可以在同一 loop 内的多个
        Task 之间共享，但不应跨线程、跨 loop 使用。

        **跨 loop 检测** —— 如果发现当前 loop 与创建时不是同一个，
        直接报错而不是静默地错乱。这是「连接安全」的边界。

        Returns:
            异步客户端。
        """
        loop = asyncio.get_event_loop()
        if self._async_client is not None:
            # ★ 跨 loop 复用会错乱 —— 连接池里的 socket 归原 loop 所有，
            # ★ 被另一个 loop 的 selector 监听时，读事件投递不到。
            if self._async_loop is not loop:
                raise LLMError(
                    "异步客户端被跨事件循环复用了 —— "
                    "每个事件循环必须有自己的 LLMClient 实例")
            return self._async_client

        # ★ 连接池大小必须 ≥ 全局信号量 ——
        # ★ 否则信号量放行的请求会卡在 httpx 内部的连接池里排队，
        # ★ 信号量的数字就名不副实了。
        limits = httpx.Limits(
            max_connections=max(DEFAULT_MAX_CONNECTIONS,
                                global_gate().limit),
            max_keepalive_connections=DEFAULT_MAX_KEEPALIVE,
            keepalive_expiry=30.0,
        )
        self._async_client = httpx.AsyncClient(
            timeout=httpx.Timeout(self.timeout, connect=30.0),
            limits=limits,
        )
        self._async_loop = loop
        return self._async_client

    async def close(self) -> None:
        """关闭异步客户端。

        **服务退出前必须调** —— 否则连接池里的 keep-alive socket
        不会被正常关闭，进程退出时会留下 TIME_WAIT 堆积。

        Args:
            无。

        Returns:
            无。
        """
        client = self._async_client
        self._async_client = None
        self._async_loop = None
        if client is not None:
            await client.aclose()
        sync_client = self._sync_client
        self._sync_client = None
        if sync_client is not None:
            sync_client.close()

    def _get_sync_client(self) -> httpx.Client:
        """取同步客户端。

        **连接池与异步的那个独立** —— 但**闸门是同一个**，
        所以同步与异步的合计并发数被同一个上限管住。

        Returns:
            同步客户端。
        """
        if self._sync_client is None:
            limits = httpx.Limits(
                max_connections=max(DEFAULT_MAX_CONNECTIONS,
                                    global_gate().limit),
                max_keepalive_connections=DEFAULT_MAX_KEEPALIVE,
                keepalive_expiry=30.0,
            )
            self._sync_client = httpx.Client(
                timeout=httpx.Timeout(self.timeout, connect=30.0),
                limits=limits,
            )
        return self._sync_client

    def _headers(self) -> Dict[str, str]:
        """构造请求头。

        Returns:
            含鉴权与内容类型的字典。
        """
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def _compat_payload(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """把原生端点的请求体转成兼容端点的格式。

        **请求体结构与原生端点不同**：

        - 原生端点：正文放在 `input.messages`，参数放在 `parameters`
        - 兼容端点：正文放在 `messages`，参数平铺在顶层

        `enable_search` 在兼容端点被静默忽略，因此不传。

        Args:
            payload: 原生端点格式的请求体。

        Returns:
            兼容端点格式的请求体。
        """
        messages = (payload.get("input") or {}).get("messages") or []
        params = payload.get("parameters") or {}
        compat_payload: Dict[str, Any] = {
            "model": payload.get("model", ""),
            "messages": messages,
        }
        for key in ("max_tokens", "temperature", "response_format"):
            if key in params:
                compat_payload[key] = params[key]
        # 流式标记必须带过去：原生格式的 stream 在顶层、incremental_output
        # 在 parameters 里，OpenAI 兼容格式只认顶层 `stream: true`
        # （增量本身是协议默认行为，不需要 incremental_output）。
        if payload.get("stream"):
            compat_payload["stream"] = True
            compat_payload["stream_options"] = {"include_usage": True}
        return compat_payload

    def _raise_from_response(self, response: httpx.Response) -> None:
        """把 HTTP 错误响应转成 `LLMError`。

        **百炼的错误体有两种形状** —— 原生端点返回
        `{"message": "..."}`，兼容端点返回 `{"error": {"message": "..."}}`。
        两种都要认，否则额度错误识别不出来。

        Args:
            response: 错误响应。

        Raises:
            LLMError: 总是抛出。
        """
        detail = ""
        try:
            body = response.json()
            detail = (body.get("message")
                      or (body.get("error") or {}).get("message")
                      or "")
        except Exception:  # noqa: BLE001 - 错误体可能不是 JSON
            detail = response.text[:200]
        raise LLMError(
            f"{response.status_code} {detail or response.reason_phrase}",
            status=response.status_code)

    def _post_native(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """向原生端点发起一次同步请求。

        **这是可覆写的接缝** —— 单元测试用它替换网络调用。

        Args:
            payload: 请求体。

        Returns:
            解析后的响应体。

        Raises:
            LLMError: 请求失败时抛出。
        """
        client = self._get_sync_client()
        try:
            response = client.post(NATIVE_ENDPOINT, json=payload,
                                   headers=self._headers())
        except httpx.HTTPError as exc:
            raise LLMError(f"网络错误：{exc}") from exc
        if response.status_code >= 400:
            self._raise_from_response(response)
        return response.json()

    def _post_compat(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """向兼容端点发起一次同步请求。

        **这是可覆写的接缝** —— 单元测试用它替换网络调用。

        Args:
            payload: 原生端点格式的请求体。

        Returns:
            解析后的响应体（OpenAI 格式）。

        Raises:
            LLMError: 请求失败时抛出。
        """
        client = self._get_sync_client()
        try:
            response = client.post(COMPAT_ENDPOINT,
                                   json=self._compat_payload(payload),
                                   headers=self._headers())
        except httpx.HTTPError as exc:
            raise LLMError(f"网络错误：{exc}") from exc
        if response.status_code >= 400:
            self._raise_from_response(response)
        return response.json()

    async def _post_native_async(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """向原生端点发起一次异步请求。

        **这是可覆写的接缝** —— 单元测试用它替换网络调用。

        Args:
            payload: 请求体。

        Returns:
            解析后的响应体。

        Raises:
            LLMError: 请求失败时抛出。
        """
        client = self._get_async_client()
        try:
            response = await client.post(NATIVE_ENDPOINT, json=payload,
                                         headers=self._headers())
        except httpx.HTTPError as exc:
            raise LLMError(f"网络错误：{exc}") from exc
        if response.status_code >= 400:
            self._raise_from_response(response)
        return response.json()

    async def _post_compat_async(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """向兼容端点发起一次异步请求。

        **这是可覆写的接缝** —— 单元测试用它替换网络调用。

        Args:
            payload: 原生端点格式的请求体。

        Returns:
            解析后的响应体（OpenAI 格式）。

        Raises:
            LLMError: 请求失败时抛出。
        """
        client = self._get_async_client()
        try:
            response = await client.post(
                COMPAT_ENDPOINT,
                json=self._compat_payload(payload),
                headers=self._headers())
        except httpx.HTTPError as exc:
            raise LLMError(f"网络错误：{exc}") from exc
        if response.status_code >= 400:
            self._raise_from_response(response)
        return response.json()

    async def _post_async(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """异步发起一次请求，原生端点不支持时自动改走兼容端点。

        **用户自带接口地址时只走那一个**：OpenAI 兼容协议是通用格式，
        不需要在百炼的原生端点之间回退。

        **原生端点优先** —— 联网搜索只在原生端点生效。

        Args:
            payload: 请求体（原生端点格式）。

        Returns:
            解析后的响应体。

        Raises:
            LLMError: 缺少凭据或两个端点都失败时抛出。
        """
        if self.base_url:
            return await self._post_custom_async(payload)
        if not self.api_key:
            self._load_env()
            self.api_key = get_str("DASHSCOPE_API_KEY")
        if not self.api_key:
            raise LLMError("缺少 DASHSCOPE_API_KEY，无法调用百炼模型")

        try:
            return await self._post_native_async(payload)
        except LLMError as exc:
            # 端点不支持这个模型 —— 换兼容端点再试一次。
            if not self._is_endpoint_unsupported(exc.message):
                raise
            return await self._post_compat_async(payload)

    async def _post_custom_async(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """向用户自带的 OpenAI 兼容接口发一次请求。

        Args:
            payload: 原生端点格式的请求体，内部会转成兼容格式。

        Returns:
            解析后的响应体（OpenAI 格式）。

        Raises:
            LLMError: 请求失败时抛出。
        """
        client = self._get_async_client()
        url = f"{self.base_url}/chat/completions"
        try:
            response = await client.post(url,
                                         json=self._compat_payload(payload),
                                         headers=self._headers())
        except httpx.HTTPError as exc:
            raise LLMError(f"网络错误：{exc}") from exc
        if response.status_code >= 400:
            self._raise_from_response(response)
        return response.json()

    async def list_models(self) -> List[str]:
        """列出接口可用的模型。

        **只对用户自带的接口有意义**：百炼的模型清单在
        `data/model_pool.json` 里，不需要在线查。

        Args:
            无。

        Returns:
            模型名列表；接口不支持或请求失败时返回空列表。
        """
        if not self.base_url:
            return []
        client = self._get_async_client()
        try:
            response = await client.get(f"{self.base_url}/models",
                                        headers=self._headers())
        except httpx.HTTPError as exc:
            raise LLMError(f"网络错误：{exc}") from exc
        if response.status_code >= 400:
            self._raise_from_response(response)
        try:
            body = response.json()
        except ValueError:
            return []
        items = body.get("data") if isinstance(body, dict) else None
        if not isinstance(items, list):
            return []
        return [str(item.get("id")) for item in items
                if isinstance(item, dict) and item.get("id")]

    def next_model(self, failed: str) -> Optional[str]:
        """取模型顺序里失败模型的下一个。

        Args:
            failed: 刚失败的模型名。

        Returns:
            下一个模型名；已是最后一个时返回 None。
        """
        if not self.model_chain or failed not in self.model_chain:
            return None
        index = self.model_chain.index(failed)
        if index + 1 < len(self.model_chain):
            return self.model_chain[index + 1]
        return None

    def _post(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """向百炼发起一次同步请求，原生端点不支持时自动改走兼容端点。

        **同步兼容层** —— CLI 与旧的同步代码走这条。
        连接池与异步的那个独立，但**闸门是同一个**。

        Args:
            payload: 请求体（原生端点格式）。

        Returns:
            解析后的响应体。原生端点返回百炼自有结构，
            兼容端点返回 OpenAI 结构。

        Raises:
            LLMError: 缺少凭据或两个端点都失败时抛出。
        """
        if not self.api_key:
            self._load_env()
            self.api_key = get_str("DASHSCOPE_API_KEY")
        if not self.api_key:
            raise LLMError("缺少 DASHSCOPE_API_KEY，无法调用百炼模型")

        try:
            return self._post_native(payload)
        except LLMError as exc:
            # 端点不支持这个模型 —— 换兼容端点再试一次。
            if not self._is_endpoint_unsupported(exc.message):
                raise
            return self._post_compat(payload)

    def _build_payload(self, prompt: str, model: Optional[str],
                       search: bool, json_output: bool,
                       max_tokens: int, temperature: float,
                       estimate: int) -> tuple:
        """选模型并构造请求体。

        **与同步/异步共用** —— 两者的请求体必须完全一致，
        否则同步路径和异步路径的实测结果不可比。

        Args:
            prompt: 用户提示词。
            model: 指定模型。`None` 表示按档位自动挑。
            search: 是否开启联网搜索。
            json_output: 是否要求 JSON 输出。
            max_tokens: 最大输出 token。
            temperature: 采样温度。
            estimate: 预估 token 消耗，用于选模型时判断额度。

        Returns:
            `(模型名, 请求体)` 二元组。

        Raises:
            LLMError: 档位内所有模型额度用尽时抛出。
        """
        target = model
        if target is None and self.model_chain:
            # 用户自带模型顺序 —— 取第一个，失败时由 complete_async 顺延。
            target = self.model_chain[0]
        if target is None:
            target = self.pool.pick(self.tier, estimate)
            if target is None:
                # ★ 整个档位都没额度了 —— 降档再试。
                # ★ 不降档就直接抛错，等于「test 档用尽 ⇒ 整本失败」，
                # ★ 而后面还有 standard / quality / max 可用。
                # ★ 降档链走完还没有能用的，才是真的没救了。
                next_tier = self._next_tier()
                if next_tier:
                    self.tier = next_tier
                    target = self.pool.pick(self.tier, estimate)
                if target is None:
                    raise LLMError(
                        f"档位 {self.tier} 内所有模型额度已用尽："
                        f"{self.pool.exhausted_models()}")

        params: Dict[str, Any] = {
            "result_format": "message",
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if search:
            params["enable_search"] = True
        if json_output:
            params["response_format"] = {"type": "json_object"}

        payload = {
            "model": target,
            "input": {"messages": [{"role": "user", "content": prompt}]},
            "parameters": params,
        }
        return target, payload

    def _record_usage(self, usage: LLMUsage) -> None:
        """线程安全地记录一次调用。

        **锁的粒度是「一次记账」** —— 只包住这两行，
        绝不跨越网络请求。否则并发请求会被这把锁重新串行化，
        异步改造就白做了。

        Args:
            usage: 本次用量记录。

        Returns:
            无。
        """
        with self._state_lock:
            self.usages.append(usage)
            self.pool.record(usage.model, usage.total_tokens)

    def _make_usage(self, target: str, data: Dict[str, Any],
                    latency_ms: int) -> LLMUsage:
        """从响应里组装用量记录。

        Args:
            target: 实际使用的模型名。
            data: 响应体。
            latency_ms: 耗时毫秒。

        Returns:
            用量记录。
        """
        raw_usage = data.get("usage") or {}
        plugins = raw_usage.get("plugins") or {}
        search_count = ((plugins.get("search") or {}).get("count")) or 0
        total = int(raw_usage.get("total_tokens") or 0)
        return LLMUsage(
            model=target,
            prompt_tokens=int(raw_usage.get("input_tokens")
                              or raw_usage.get("prompt_tokens") or 0),
            completion_tokens=int(raw_usage.get("output_tokens")
                                  or raw_usage.get("completion_tokens") or 0),
            total_tokens=total,
            search_count=int(search_count),
            latency_ms=latency_ms,
        )

    def complete(self, prompt: str,
                 model: Optional[str] = None,
                 search: bool = False,
                 json_output: bool = False,
                 max_tokens: int = 2048,
                 temperature: float = 0.3,
                 estimate: int = 0,
                 quota_retries: int = 0) -> tuple:
        """调用模型生成文本。**同步兼容层。**

        额度不足时自动切换到档位内的下一个模型。
        档位内所有模型额度用尽时抛出 `LLMError`。

        **走全局闸门** —— 与异步路径共用同一个并发额度，
        所以「同步 + 异步」的合计并发也被同一个上限管住。

        Args:
            prompt: 用户提示词。
            model: 指定模型。缺省时按档位自动挑选。
            search: 是否开启联网搜索。
            json_output: 是否要求 JSON 输出。
            max_tokens: 最大输出 token。
            temperature: 采样温度。
            estimate: 预估 token 消耗，用于选模型时判断额度。
            quota_retries: 本次调用已因单模型额度用尽切换过几次模型。
                仅递归重试时递增，外部调用不传。

        Returns:
            `(文本, LLMUsage)` 二元组。

        Raises:
            LLMError: 无可用模型或调用失败时抛出。
        """
        started = time.monotonic()
        target, payload = self._build_payload(
            prompt, model, search, json_output, max_tokens,
            temperature, estimate)

        # ★ 占一个全局名额 —— 同步路径在真线程里，
        # ★ 用条件变量等，不占事件循环。
        gate = global_gate()
        if not gate.acquire_sync():
            raise LLMError("等待 LLM 并发名额超时")
        try:
            data = self._post(payload)
        except LLMError as exc:
            usage = LLMUsage(model=target, latency_ms=int(
                (time.monotonic() - started) * 1000), error=exc.message)
            self._record_usage(usage)
            # 额度用尽 —— 换模型重试，而不是整本失败。
            if (self.fallback
                    and not self._is_account_unavailable(exc.message)
                    and self._is_quota_error(exc.message)):
                # ★ 换模型而不是降档 —— 详见 `_retry_after_quota_error`。
                if self._retry_after_quota_error(target, quota_retries):
                    return self.complete(prompt, model=model, search=search,
                                         json_output=json_output,
                                         max_tokens=max_tokens,
                                         temperature=temperature,
                                         estimate=estimate,
                                         quota_retries=quota_retries + 1)
            raise
        finally:
            # ★ 无论成功失败都要放回名额 —— 否则闸门会永久泄漏。
            gate.release()

        latency = int((time.monotonic() - started) * 1000)
        usage = self._make_usage(target, data, latency)
        self._record_usage(usage)

        content = self._extract_content(data)
        if content is None:
            usage.error = "响应结构异常：找不到正文"
            raise LLMError("响应结构异常：找不到正文")
        return content, usage

    async def complete_async(self, prompt: str,
                             model: Optional[str] = None,
                             search: bool = False,
                             json_output: bool = False,
                             max_tokens: int = 2048,
                             temperature: float = 0.3,
                             estimate: int = 0,
                             task_id: str = "") -> tuple:
        """调用模型生成文本。**异步主路径，带免费额度闸门。**

        **额度在调用前预占、调用后回填**：并发块同时请求时，
        只在实际扣减的写法拦不住超发。没有额度闸门或没有
        `owner_id` 时（CLI、脚本、测试）行为与原来完全一致。

        Args:
            prompt: 用户提示词。
            model: 指定模型。缺省时按用户模型顺序或档位挑选。
            search: 是否开启联网搜索。
            json_output: 是否要求 JSON 输出。
            max_tokens: 最大输出 token。
            temperature: 采样温度。
            estimate: 预估 token 消耗。额度预占也用它。
            task_id: 任务 id。**只用于日志**。

        Returns:
            `(文本, LLMUsage)` 二元组。

        Raises:
            QuotaExhaustedError: 免费额度不足时抛出。
            LLMError: 无可用模型或调用失败时抛出。
        """
        reservation = None
        if self.quota_gate is not None and self.owner_id:
            from .web.quota import QuotaExceeded
            try:
                reservation = await self.quota_gate.reserve(
                    self.owner_id, self._estimate_tokens(prompt, max_tokens,
                                                        estimate))
            except QuotaExceeded as exc:
                raise QuotaExhaustedError(exc.scope) from exc
        actual_tokens = 0
        try:
            result = await self._complete_async_impl(
                prompt, model, search, json_output, max_tokens,
                temperature, estimate, task_id)
            actual_tokens = result[1].total_tokens
            return result
        finally:
            if reservation is not None:
                await self.quota_gate.settle(reservation, actual_tokens)

    async def complete_stream_async(self, prompt: str,
                                    on_delta: Callable[[str], None],
                                    model: Optional[str] = None,
                                    search: bool = False,
                                    json_output: bool = False,
                                    max_tokens: int = 2048,
                                    temperature: float = 0.3,
                                    estimate: int = 0,
                                    task_id: str = "") -> tuple:
        """流式调用模型，逐段回调增量文本。**异步路径，带额度闸门。**

        **与 `complete_async` 的唯一区别是拿到正文的方式**：
        这里边收边回调 `on_delta`，返回的仍是 `(完整文本, LLMUsage)`
        二元组，调用方收尾逻辑（清理、重试、落库）完全不用改。

        **失败回退**：流式连接中断、端点不支持流式等情况下，
        退回一次非流式的 `complete_async`，保证笔记不丢。

        Args:
            prompt: 用户提示词。
            on_delta: 收到一段增量文本时回调。
            model: 指定模型。缺省时按用户模型顺序或档位挑选。
            search: 是否开启联网搜索（仅原生端点生效）。
            json_output: 是否要求 JSON 输出。
            max_tokens: 最大输出 token。
            temperature: 采样温度。
            estimate: 预估 token 消耗。额度预占也用它。
            task_id: 任务 id。**只用于日志**。

        Returns:
            `(文本, LLMUsage)` 二元组。

        Raises:
            QuotaExhaustedError: 免费额度不足时抛出。
            LLMError: 无可用模型或调用失败时抛出。
        """
        reservation = None
        if self.quota_gate is not None and self.owner_id:
            from .web.quota import QuotaExceeded
            try:
                reservation = await self.quota_gate.reserve(
                    self.owner_id, self._estimate_tokens(prompt, max_tokens,
                                                        estimate))
            except QuotaExceeded as exc:
                raise QuotaExhaustedError(exc.scope) from exc
        actual_tokens = 0
        try:
            try:
                result = await self._stream_async_impl(
                    prompt, on_delta, model, search, json_output,
                    max_tokens, temperature, estimate, task_id)
            except LLMError as exc:
                # 流式中途失败（连接断了、端点不支持）：
                # 已经回调出去的增量收不回来，但完整结果必须保住。
                _log("llm_stream_fallback", task_id,
                     error=f"{type(exc).__name__}: {exc.message[:80]}")
                result = await self._complete_async_impl(
                    prompt, model, search, json_output, max_tokens,
                    temperature, estimate, task_id)
            actual_tokens = result[1].total_tokens
            return result
        finally:
            if reservation is not None:
                await self.quota_gate.settle(reservation, actual_tokens)

    async def _stream_async_impl(self, prompt: str,
                                 on_delta: Callable[[str], None],
                                 model: Optional[str] = None,
                                 search: bool = False,
                                 json_output: bool = False,
                                 max_tokens: int = 2048,
                                 temperature: float = 0.3,
                                 estimate: int = 0,
                                 task_id: str = "") -> tuple:
        """`complete_stream_async` 的实际实现，不含额度预占。

        与 `_complete_async_impl` 共用模型选择、全局并发闸门
        与额度错误处理；只把「发请求」换成 SSE 流式读取。

        Args:
            prompt: 用户提示词。
            on_delta: 增量回调。
            model: 指定模型。
            search: 是否开启联网搜索。
            json_output: 是否要求 JSON 输出。
            max_tokens: 最大输出 token。
            temperature: 采样温度。
            estimate: 预估 token 消耗。
            task_id: 任务 id。**只用于日志**。

        Returns:
            `(文本, LLMUsage)` 二元组。

        Raises:
            LLMError: 无可用模型或调用失败时抛出。
        """
        started = time.monotonic()
        target, payload = self._build_payload(
            prompt, model, search, json_output, max_tokens,
            temperature, estimate)
        payload["stream"] = True
        payload.setdefault("parameters", {})["incremental_output"] = True

        gate = global_gate()
        await gate.acquire_async()
        gate_wait_ms = int((time.monotonic() - started) * 1000)
        try:
            try:
                content, raw_usage = await self._stream_text(payload, on_delta)
            except LLMError as exc:
                _log("llm_stream_error", task_id, model=target,
                     error=exc.message[:120])
                # 额度错误/端点不支持交给外层的回退与换模型逻辑。
                raise
        finally:
            gate.release()

        latency = int((time.monotonic() - started) * 1000)
        usage = LLMUsage(
            model=target,
            prompt_tokens=int(raw_usage.get("input_tokens")
                              or raw_usage.get("prompt_tokens") or 0),
            completion_tokens=int(raw_usage.get("output_tokens")
                                  or raw_usage.get("completion_tokens")
                                  or len(content) // 2),
            total_tokens=int(raw_usage.get("total_tokens") or 0),
            latency_ms=latency,
        )
        if not usage.total_tokens:
            usage.total_tokens = (usage.prompt_tokens
                                  + usage.completion_tokens)
        self._record_usage(usage)
        _log("llm_stream_done", task_id, model=target, latency_ms=latency,
             gate_wait_ms=gate_wait_ms,
             prompt_tokens=usage.prompt_tokens,
             completion_tokens=usage.completion_tokens,
             content_chars=len(content))
        return content, usage

    async def _stream_text(self, payload: Dict[str, Any],
                           on_delta: Callable[[str], None]) -> tuple:
        """发流式请求并逐事件解析，返回 `(全文, 原始 usage)`。

        **两个端点的 SSE 结构不同**：

        - 原生端点：`{"output": {"choices": [{"message": {"content": ...}}]}}`
          （开了 `incremental_output` 后 `content` 是增量）
        - 兼容端点：`{"choices": [{"delta": {"content": ...}}]}`

        缺凭据或端点不支持时抛 `LLMError`，由调用方回退。

        Args:
            payload: 原生端点格式的请求体（已置 `stream=True`）。
            on_delta: 增量回调。

        Returns:
            `(累计全文, usage 字典)` 二元组。

        Raises:
            LLMError: 请求失败时抛出。
        """
        if self.base_url:
            return await self._stream_lines(
                f"{self.base_url}/chat/completions",
                self._compat_payload(payload), on_delta, native=False)
        if not self.api_key:
            self._load_env()
            self.api_key = get_str("DASHSCOPE_API_KEY")
        if not self.api_key:
            raise LLMError("缺少 DASHSCOPE_API_KEY，无法调用百炼模型")
        headers = self._headers()
        # 不加这个头，stream=true 也只返回一次性完整结果。
        headers["X-DashScope-SSE"] = "enable"
        emitted = 0

        def _counting_delta(text: str) -> None:
            nonlocal emitted
            emitted += 1
            on_delta(text)

        try:
            return await self._stream_lines(
                NATIVE_ENDPOINT, payload, _counting_delta, native=True,
                headers=headers)
        except LLMError as exc:
            # 新一批模型（qwen4-max 等）在原生端点直接 400，只有兼容端点能调。
            # 非流式路径在 _post_async 里有同样的端点回退，流式之前漏了，
            # 于是每次都在原生端点 400、整块回退成一次性返回，前端看不到流式。
            # 只在「还没吐出任何增量」时回退，避免重试把半截内容重复一遍。
            if emitted or exc.status not in (400, 404) \
                    or self._is_quota_error(exc.message):
                raise
            return await self._stream_lines(
                COMPAT_ENDPOINT, self._compat_payload(payload), on_delta,
                native=False)

    async def _stream_lines(self, url: str, payload: Dict[str, Any],
                            on_delta: Callable[[str], None],
                            native: bool,
                            headers: Optional[Dict[str, str]] = None
                            ) -> tuple:
        """读取一条 SSE 流，边解析边回调。

        Args:
            url: 请求地址。
            payload: 请求体。
            on_delta: 增量回调。
            native: 是否原生端点结构。
            headers: 请求头；缺省用 `self._headers()`。

        Returns:
            `(累计全文, usage 字典)` 二元组。

        Raises:
            LLMError: 网络错误或服务端返回错误时抛出。
        """
        client = self._get_async_client()
        pieces: List[str] = []
        usage: Dict[str, Any] = {}
        try:
            async with client.stream("POST", url, json=payload,
                                     headers=headers or self._headers()) as response:
                if response.status_code >= 400:
                    await response.aread()
                    self._raise_from_response(response)
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[len("data:"):].strip()
                    if not data or data == "[DONE]":
                        continue
                    try:
                        event = json.loads(data)
                    except ValueError:
                        continue
                    if event.get("usage"):
                        usage = event["usage"]
                    delta = self._extract_delta(event, native)
                    if delta:
                        pieces.append(delta)
                        on_delta(delta)
        except httpx.HTTPError as exc:
            raise LLMError(f"网络错误：{exc}") from exc
        return "".join(pieces), usage

    @staticmethod
    def _extract_delta(event: Dict[str, Any], native: bool) -> str:
        """从一条 SSE 事件里取增量正文。

        Args:
            event: 解析后的事件。
            native: 是否原生端点结构。

        Returns:
            增量文本；没有正文时返回空串。
        """
        if native:
            choices = (event.get("output") or {}).get("choices") or []
            if choices:
                content = (choices[0].get("message") or {}).get("content")
                return content if isinstance(content, str) else ""
            return ""
        choices = event.get("choices") or []
        if choices:
            content = (choices[0].get("delta") or {}).get("content")
            return content if isinstance(content, str) else ""
        return ""

    def _estimate_tokens(self, prompt: str, max_tokens: int,
                         estimate: int) -> int:
        """估算一次调用的 token 消耗。

        **调用方给了 estimate 就用它**；否则按「提示词长度 +
        最大输出」粗估。字符数与 token 数的比例对英文约 4:1、
        对中文约 1.5:1，取保守的 2:1，宁可多占一点。
        """
        if estimate > 0:
            return estimate
        return max(1, len(prompt) // 2 + max_tokens)

    async def _complete_async_impl(self, prompt: str,
                                   model: Optional[str] = None,
                                   search: bool = False,
                                   json_output: bool = False,
                                   max_tokens: int = 2048,
                                   temperature: float = 0.3,
                                   estimate: int = 0,
                                   task_id: str = "",
                                   quota_retries: int = 0) -> tuple:
        """`complete_async` 的实际实现，不含额度预占。

        **为什么必须有这个方法** —— `urllib.request.urlopen` 是同步
        阻塞的，只能靠 `to_thread` 丢进线程池，**线程数就成了并发
        上限**。`httpx.AsyncClient` 在等响应时不占线程，
        并发数与线程数解耦。

        **走全局闸门** —— 与同步路径共用同一个并发额度。

        Args:
            prompt: 用户提示词。
            model: 指定模型。缺省时按档位自动挑选。
            search: 是否开启联网搜索。
            json_output: 是否要求 JSON 输出。
            max_tokens: 最大输出 token。
            temperature: 采样温度。
            estimate: 预估 token 消耗，用于选模型时判断额度。
            task_id: 任务 id。**只用于日志** —— 传了才能把这次
                模型调用挂到具体任务上，看得出是哪本书的哪次调用
                慢、失败了或被降档了。

        Returns:
            `(文本, LLMUsage)` 二元组。

        Raises:
            LLMError: 无可用模型或调用失败时抛出。
        """
        started = time.monotonic()
        target, payload = self._build_payload(
            prompt, model, search, json_output, max_tokens,
            temperature, estimate)

        # ★ 占一个全局名额 —— 异步等待不占线程。
        gate = global_gate()
        await gate.acquire_async()
        # ★ 等闸门等了多久 —— 名额满了的时候模型调用是排在
        # ★ 闸门外的，不记这个就看不出「慢」是在排队还是在等模型。
        gate_wait_ms = int((time.monotonic() - started) * 1000)
        gate_state = gate.stats()
        try:
            data = await self._post_async(payload)
        except LLMError as exc:
            usage = LLMUsage(model=target, latency_ms=int(
                (time.monotonic() - started) * 1000), error=exc.message)
            self._record_usage(usage)
            _log("llm_error", task_id, model=target,
                 latency_ms=usage.latency_ms, gate_wait_ms=gate_wait_ms,
                 gate_active=gate_state["active"], gate_waiting=gate_state["waiting"],
                 error=exc.message[:120])
            # 额度用尽或模型失败 —— 有用户配置的模型顺序时顺延到下一个。
            next_model = self.next_model(target)
            if next_model is not None and self.fallback \
                    and not self._is_account_unavailable(exc.message):
                _log("llm_chain_next", task_id, model=target,
                     next_model=next_model, reason=exc.message[:80])
                return await self._complete_async_impl(
                    prompt, model=next_model, search=search,
                    json_output=json_output, max_tokens=max_tokens,
                    temperature=temperature, estimate=estimate,
                    task_id=task_id, quota_retries=quota_retries)
            # 额度用尽 —— 换模型重试，而不是整本失败。
            if (self.fallback
                    and not self._is_account_unavailable(exc.message)
                    and self._is_quota_error(exc.message)):
                # ★ 换模型而不是降档 —— 详见 `_retry_after_quota_error`。
                if self._retry_after_quota_error(target, quota_retries):
                    _log("llm_fallback", task_id, model=target,
                         reason=exc.message[:80],
                         quota_retries=quota_retries + 1)
                    return await self._complete_async_impl(
                        prompt, model=model, search=search,
                        json_output=json_output, max_tokens=max_tokens,
                        temperature=temperature, estimate=estimate,
                        task_id=task_id,
                        quota_retries=quota_retries + 1)
            raise
        finally:
            # ★ 无论成功失败都要放回名额 —— 否则闸门会永久泄漏。
            gate.release()

        latency = int((time.monotonic() - started) * 1000)
        usage = self._make_usage(target, data, latency)
        self._record_usage(usage)

        content = self._extract_content(data)
        if content is None:
            usage.error = "响应结构异常：找不到正文"
            raise LLMError("响应结构异常：找不到正文")
        _log("llm_done", task_id, model=target, latency_ms=latency,
             gate_wait_ms=gate_wait_ms,
             prompt_tokens=usage.prompt_tokens,
             completion_tokens=usage.completion_tokens,
             content_chars=len(content))
        return content, usage

    def _extract_content(self, data: Dict[str, Any]) -> Optional[str]:
        """从响应里取出正文。

        **两个端点的响应结构不同**：

        - 原生端点：`output.choices[0].message.content`
        - 兼容端点：`choices[0].message.content`

        Args:
            data: 响应体。

        Returns:
            正文；结构不认得时返回 None。
        """
        native = (data.get("output") or {}).get("choices")
        if isinstance(native, list) and native:
            message = native[0].get("message") or {}
            content = message.get("content")
            if isinstance(content, str):
                return content
        compat = data.get("choices")
        if isinstance(compat, list) and compat:
            message = compat[0].get("message") or {}
            content = message.get("content")
            if isinstance(content, str):
                return content
        return None

    def complete_json(self, prompt: str, **kwargs: Any) -> tuple:
        """调用模型并解析 JSON 输出。

        模型可能在 JSON 前后包裹 ```json 标记或解释文字，
        这里做容错提取。

        Args:
            prompt: 用户提示词。
            **kwargs: 透传给 `complete`。

        Returns:
            `(解析后的对象, LLMUsage)` 二元组。

        Raises:
            LLMError: 输出无法解析为 JSON 时抛出。
        """
        kwargs.setdefault("json_output", True)
        content, usage = self.complete(prompt, **kwargs)
        parsed = extract_json(content)
        if parsed is None:
            usage.error = "输出无法解析为 JSON"
            raise LLMError("输出无法解析为 JSON", error_type="parse")
        return parsed, usage

    async def complete_json_async(self, prompt: str, **kwargs: Any) -> tuple:
        """异步调用模型并解析 JSON 输出。

        Args:
            prompt: 用户提示词。
            **kwargs: 透传给 `complete_async`。

        Returns:
            `(解析后的对象, LLMUsage)` 二元组。

        Raises:
            LLMError: 输出无法解析为 JSON 时抛出。
        """
        kwargs.setdefault("json_output", True)
        content, usage = await self.complete_async(prompt, **kwargs)
        parsed = extract_json(content)
        if parsed is None:
            usage.error = "输出无法解析为 JSON"
            raise LLMError("输出无法解析为 JSON", error_type="parse")
        return parsed, usage

    def summary(self) -> Dict[str, Any]:
        """本次会话的用量汇总。

        **锁内取快照** —— `usages` 会被并发追加，
        直接迭代会撞上「列表在迭代中被修改」。

        Returns:
            含池汇总与逐次调用的字典。
        """
        with self._state_lock:
            calls = [u.to_dict() for u in self.usages]
        return {
            "tier": self.tier,
            "pool": self.pool.summary(),
            "calls": calls,
        }


def extract_json(text: str) -> Optional[Any]:
    """从模型输出里提取 JSON。

    容忍 ```json 代码块包裹与前后杂音。

    Args:
        text: 模型原始输出。

    Returns:
        解析出的对象；无法解析时返回 None。
    """
    if not text:
        return None
    cleaned = re.sub(r"```(?:json)?", "", text)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end <= start:
        start = cleaned.find("[")
        end = cleaned.rfind("]")
        if start == -1 or end <= start:
            return None
    try:
        return json.loads(cleaned[start:end + 1])
    except json.JSONDecodeError:
        return None
