"""Redis 客户端（异步单例）。

**职责**：提供 Redis 连接、任务状态读写、上传分片登记。

**为什么用 `redis.asyncio` 而不是 `aioredis`**：`aioredis` 在 Python 3.11 上
导入即报错（`duplicate base class TimeoutError` —— 它与 3.11 内置的
`TimeoutError` 冲突）。`redis` 4.2 起自带 `redis.asyncio`，少一个依赖。

**Redis 在本项目里存什么**：
- 任务运行时状态（阶段、进度、错误）—— 高频写
- 上传分片的登记信息

**Redis 不存什么**：笔记正文。笔记是产物，应该在磁盘上 ——
一块笔记几千字，一本书两百块，放内存里既浪费又不便于人工检查。
块级断点载体是 `data/state/notes/{task_id}/chunk-XXXX.json`。

**任务状态的权威来源是 MySQL 的 `task` 表**。Redis 被清空或重启后，
任务状态从 MySQL 恢复。这里存的是运行时缓存。

**上游**：`pawread/web/jobs.py`、`pawread/web/api.py`。
**下游**：本机 Redis 实例。
"""

from __future__ import annotations

import asyncio
import weakref
from typing import Any, Dict, List, Optional

from redis.asyncio import Redis
from redis.exceptions import RedisError

from ..env import get_int, get_str

#: Redis 默认地址。
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 6379

#: 键前缀。所有键都带这个前缀，避免与同机其他项目冲突。
KEY_PREFIX = "pawread"

#: 任务状态的存活时间（秒）。7 天。
TASK_TTL = 7 * 24 * 3600

#: 任务进度字段的存活时间（秒）。1 小时。
#:
#: 进度是高频写字段，任务结束后没人会读它。
#: 任务活跃时每次写状态都会刷新这个 TTL。
PROGRESS_TTL = 3600

#: 上传分片登记的存活时间（秒）。24 小时。
#:
#: 用户可能隔一天再补传中断的那一片。
UPLOAD_TTL = 24 * 3600

#: Redis 客户端单例（无事件循环时使用）。
_redis: Optional[Redis] = None

#: 按事件循环隔离的客户端。redis.asyncio 的连接绑定创建它的事件循环，
#: 跨循环复用会报 “attached to a different loop”（测试里每个用例一个 loop）。
_redis_by_loop: "weakref.WeakKeyDictionary[Any, Redis]" = weakref.WeakKeyDictionary()


def _running_loop() -> Optional[Any]:
    """取当前事件循环。

    Returns:
        正在运行的事件循环；不在异步上下文时返回 None。
    """
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _new_redis_client() -> Redis:
    """构造一个 Redis 客户端。

    Returns:
        Redis 异步客户端。
    """
    return Redis.from_url(
        redis_url(),
        encoding="utf-8",
        decode_responses=True,
        socket_connect_timeout=5,
        socket_timeout=5,
        health_check_interval=30,
    )


def redis_host() -> str:
    """取 Redis 主机。

    Returns:
        主机名或 IP。
    """
    return get_str("PAWREAD_REDIS_HOST", "") or get_str(
        "REDIS_HOST", DEFAULT_HOST)


def redis_port() -> int:
    """取 Redis 端口。

    Returns:
        端口号。
    """
    explicit = get_int("PAWREAD_REDIS_PORT", 0)
    if explicit:
        return explicit
    return get_int("REDIS_PORT", DEFAULT_PORT)


def redis_url() -> str:
    """取 Redis 连接 URL。

    Returns:
        `redis://host:port` 形式的 URL。
    """
    explicit = get_str("PAWREAD_REDIS_URL", "")
    if explicit:
        return explicit
    return f"redis://{redis_host()}:{redis_port()}"


def get_redis() -> Redis:
    """取 Redis 客户端（按事件循环隔离的单例）。

    **懒连接**：这里只构造客户端对象，真正的连接在第一次命令时建立。
    Redis 不可用时不会在导入阶段炸掉。

    **按循环隔离**：redis.asyncio 的连接池绑定首次使用时的事件循环，
    跨越不同循环（每个测试用例一个新循环）复用会抛
    `got Future attached to a different loop`。同一个循环内仍然
    复用同一个客户端。

    Returns:
        Redis 异步客户端。
    """
    loop = _running_loop()
    if loop is None:
        global _redis
        if _redis is None:
            _redis = _new_redis_client()
        return _redis
    client = _redis_by_loop.get(loop)
    if client is None:
        client = _new_redis_client()
        _redis_by_loop[loop] = client
    return client


async def close_redis() -> None:
    """关闭当前事件循环的 Redis 连接。

    **用 `disconnect()` 而不是 `aclose()`** —— `aclose()` 会
    释放连接池里的连接，而释放动作要在事件循环里做。
    事件循环已经关掉时（比如单元测试的 `asyncTearDown`
    跑在循环关闭之后）会抛 `RuntimeError: Event loop is closed`。
    `disconnect()` 直接断连接，不走那条路径。

    Returns:
        无。
    """
    global _redis
    loop = _running_loop()
    client = _redis_by_loop.pop(loop, None) if loop is not None else None
    if client is None:
        client = _redis
        _redis = None
    if client is not None:
        try:
            client.disconnect()
        except Exception:  # noqa: BLE001 - 关连接失败不影响主流程
            pass


async def ping() -> bool:
    """探测 Redis 连通性。

    Returns:
        能连上返回 True。
    """
    try:
        return bool(await get_redis().ping())
    except RedisError:
        return False


# ------------------------------------------------------------------ 键名

def task_key(task_id: str) -> str:
    """任务状态键。

    Args:
        task_id: 任务 id。

    Returns:
        Redis 键名。
    """
    return f"{KEY_PREFIX}:task:{task_id}"


def task_progress_key(task_id: str) -> str:
    """任务进度键。

    Args:
        task_id: 任务 id。

    Returns:
        Redis 键名。
    """
    return f"{KEY_PREFIX}:task:{task_id}:progress"


def stage1_progress_key(task_id: str) -> str:
    """阶段一（获取资源）进度键。

    **两个阶段的进度要分开存** —— 阶段二跑到 30% 时，
    阶段一早已是 100%。共用一个键的话，卡片上两条进度条
    会显示同一个数字。

    Args:
        task_id: 任务 id。

    Returns:
        Redis 键名。
    """
    return f"{KEY_PREFIX}:task:{task_id}:stage1_progress"


def stage2_progress_key(task_id: str) -> str:
    """阶段二（生成笔记）进度键。

    Args:
        task_id: 任务 id。

    Returns:
        Redis 键名。
    """
    return f"{KEY_PREFIX}:task:{task_id}:stage2_progress"


def stage3_progress_key(task_id: str) -> str:
    """阶段三（字幕生成笔记）进度键。

    **视频任务多一个「提取字幕」阶段**，进度必须单独存。
    书籍任务不使用这个键。

    Args:
        task_id: 任务 id。

    Returns:
        Redis 键名。
    """
    return f"{KEY_PREFIX}:task:{task_id}:stage3_progress"


def cancel_key(task_id: str) -> str:
    """任务中止标记键。

    **单独一个键** —— 正在跑的 worker 每次处理一块前查这个键，
    有标记就停下来。放 Redis 而不是内存，
    是为了让中止请求在进程重启后依然有效。

    Args:
        task_id: 任务 id。

    Returns:
        Redis 键名。
    """
    return f"{KEY_PREFIX}:task:{task_id}:cancel"


def transcribe_lock_key(video_id: Any, language: str) -> str:
    """字幕提取锁键。

    **一把锁对应「一个视频的一种语言」**：同语言重复提取会写同一个
    JSONL 文件，必须串行；不同语言是不同文件，可以并行。

    Args:
        video_id: 视频 id。
        language: 字幕/音轨语言。

    Returns:
        Redis 键名。
    """
    return f"{KEY_PREFIX}:lock:transcribe:{video_id}:{language or 'und'}"


#: 释放锁的脚本：只有持有者（token 相同）才能删。
#:
#: **不用 `GET` 再 `DEL`**：两步之间锁可能过期并被别人拿走，
#: 那样会删掉别人的锁。Lua 在 Redis 里原子执行，没有这个窗口。
_RELEASE_LOCK_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
"""

#: 续期的脚本：持有者还在跑就延长 TTL。
_RENEW_LOCK_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('pexpire', KEYS[1], ARGV[2])
end
return 0
"""


async def acquire_lock(key: str, token: str, ttl_ms: int) -> bool:
    """尝试拿一把 Redis 锁（不等待）。

    Args:
        key: 锁键。
        token: 持有者标识，释放时用它校验。
        ttl_ms: 锁的存活时间，毫秒。

    Returns:
        拿到返回 True；已被别人持有返回 False。
    """
    try:
        return bool(await get_redis().set(key, token, nx=True, px=ttl_ms))
    except RedisError:
        # **Redis 不可用时不加锁**：放行比让整条流水线停摆更可接受，
        # 锁保护的是效率与文件完整，最终的一致性靠唯一索引与文件截断。
        return True


async def renew_lock(key: str, token: str, ttl_ms: int) -> bool:
    """给仍在持有的锁续期。

    Args:
        key: 锁键。
        token: 持有者标识。
        ttl_ms: 新的存活时间，毫秒。

    Returns:
        续期成功（仍持有）返回 True。
    """
    try:
        return bool(await get_redis().eval(_RENEW_LOCK_SCRIPT, 1,
                                           key, token, ttl_ms))
    except RedisError:
        return True


async def release_lock(key: str, token: str) -> bool:
    """释放锁（仅当自己仍是持有者）。

    Args:
        key: 锁键。
        token: 持有者标识。

    Returns:
        真的删掉了返回 True。
    """
    try:
        return bool(await get_redis().eval(_RELEASE_LOCK_SCRIPT, 1,
                                           key, token))
    except RedisError:
        return False


def upload_key(upload_id: str) -> str:
    """上传登记键。

    Args:
        upload_id: 上传 id。

    Returns:
        Redis 键名。
    """
    return f"{KEY_PREFIX}:upload:{upload_id}"


def upload_slices_key(upload_id: str) -> str:
    """上传分片索引键。

    Args:
        upload_id: 上传 id。

    Returns:
        Redis 键名。
    """
    return f"{KEY_PREFIX}:upload:{upload_id}:slices"


def pending_queue_key() -> str:
    """待处理任务队列键。

    Returns:
        Redis 键名。
    """
    return f"{KEY_PREFIX}:queue:pending"


def transcript_progress_key(video_id: Any, language: str) -> str:
    """共享字幕提取进度键。

    **按「视频 + 源语言」共享，跨笔记语言**：同一视频的中文任务在
    提取字幕时，英文任务等锁期间读到的就是这个值，两边进度一致。

    Args:
        video_id: 视频 id。
        language: 字幕源语言。

    Returns:
        Redis 键名。
    """
    return f"{KEY_PREFIX}:transcript_progress:{video_id}:{language or 'und'}"


def transcript_buffer_key(task_id: str) -> str:
    """字幕实时缓存的键。

    **为什么在 Redis 里缓存**：前端播放同步要按段号快速取字幕，
    每次都读磁盘 JSONL 太慢；磁盘才是权威副本，Redis 只是缓存，
    过期后可以按 MySQL 里记的文件路径重建。

    Args:
        task_id: 任务 id。

    Returns:
        Redis 键名。
    """
    return f"{KEY_PREFIX}:task:{task_id}:segments"


#: 字幕缓冲的存活时间（秒）。1 天。
TRANSCRIPT_BUFFER_TTL = 24 * 3600


#: 共享字幕提取进度的存活时间（秒）。1 天。
TRANSCRIPT_PROGRESS_TTL = 24 * 3600


async def write_transcript_progress(video_id: Any, language: str,
                                    percent: int) -> bool:
    """写入共享字幕提取进度（百分比）。

    Args:
        video_id: 视频 id。
        language: 字幕源语言。
        percent: 进度百分比。

    Returns:
        写入成功返回 True。
    """
    try:
        client = get_redis()
        value = max(0, min(100, int(percent)))
        await client.set(transcript_progress_key(video_id, language),
                         str(value))
        await client.expire(
            transcript_progress_key(video_id, language),
            TRANSCRIPT_PROGRESS_TTL)
        return True
    except (RedisError, TypeError, ValueError):
        return False


async def read_transcript_progress(video_id: Any,
                                   language: str) -> Optional[int]:
    """读取共享字幕提取进度。

    Args:
        video_id: 视频 id。
        language: 字幕源语言。

    Returns:
        百分比；没有记录返回 None。
    """
    try:
        raw = await get_redis().get(
            transcript_progress_key(video_id, language))
        return int(raw) if raw is not None else None
    except (RedisError, ValueError):
        return None


# -------------------------------------------------------------- 任务状态

async def write_task_state(task_id: str, fields: Dict[str, Any]) -> bool:
    """写任务状态。

    同时刷新存活时间 —— 任务在跑的时候状态不该过期。

    Args:
        task_id: 任务 id。
        fields: 要写的字段。

    Returns:
        写入成功返回 True；Redis 不可用返回 False。
    """
    if not fields:
        return False
    try:
        client = get_redis()
        key = task_key(task_id)
        await client.hset(key, mapping={
            k: ("" if v is None else str(v)) for k, v in fields.items()
        })
        await client.expire(key, TASK_TTL)
        return True
    except RedisError:
        return False


async def read_task_state(task_id: str) -> Optional[Dict[str, str]]:
    """读任务状态。

    Args:
        task_id: 任务 id。

    Returns:
        字段字典；任务不存在或 Redis 不可用时返回 None。
    """
    try:
        data = await get_redis().hgetall(task_key(task_id))
        return data or None
    except RedisError:
        return None


async def write_task_progress(task_id: str, progress: int) -> bool:
    """写任务进度。

    进度是高频写字段，单独放一个键 —— 更新它不会牵动其他字段。

    Args:
        task_id: 任务 id。
        progress: 进度百分比，0 到 100。

    Returns:
        写入成功返回 True；Redis 不可用返回 False。
    """
    try:
        client = get_redis()
        key = task_progress_key(task_id)
        await client.set(key, str(max(0, min(100, int(progress)))))
        await client.expire(key, PROGRESS_TTL)
        return True
    except RedisError:
        return False


async def read_task_progress(task_id: str) -> Optional[int]:
    """读任务进度。

    Args:
        task_id: 任务 id。

    Returns:
        进度百分比；没有记录时返回 None。
    """
    try:
        raw = await get_redis().get(task_progress_key(task_id))
        return int(raw) if raw is not None else None
    except (RedisError, ValueError):
        return None


async def delete_task_state(task_id: str) -> None:
    """删除任务状态。

    Args:
        task_id: 任务 id。

    Returns:
        无。
    """
    try:
        client = get_redis()
        await client.delete(task_key(task_id),
                           task_progress_key(task_id))
    except RedisError:
        pass


# ---------------------------------------------------------------- 队列

async def enqueue_task(task_id: str) -> bool:
    """把任务放进待处理队列。

    用 `LPUSH` + `BRPOP` —— 先进先出。

    Args:
        task_id: 任务 id。

    Returns:
        入队成功返回 True。
    """
    try:
        await get_redis().lpush(pending_queue_key(), task_id)
        return True
    except RedisError:
        return False


async def dequeue_task(timeout: int = 0) -> Optional[str]:
    """从队列取一个任务。

    Args:
        timeout: 阻塞等待秒数。`0` 表示一直等。

    Returns:
        任务 id；超时或队列为空时返回 None。
    """
    try:
        result = await get_redis().brpop(pending_queue_key(), timeout=timeout)
        return result[1] if result else None
    except RedisError:
        return None


async def queue_length() -> int:
    """队列里待处理的任务数。

    Returns:
        队列长度；Redis 不可用时返回 0。
    """
    try:
        return int(await get_redis().llen(pending_queue_key()))
    except RedisError:
        return 0


async def list_pending_task_ids() -> List[str]:
    """列出队列里全部待处理的任务 id。

    Args:
        无。

    Returns:
        任务 id 列表；Redis 不可用时返回空列表。
    """
    try:
        return await get_redis().lrange(pending_queue_key(), 0, -1)
    except RedisError:
        return []


# ------------------------------------------------------------ 字幕缓冲

async def buffer_transcript_segment(task_id: str,
                                   segment_json: str) -> bool:
    """把一条字幕塞进缓冲列表。

    Args:
        task_id: 任务 id。
        segment_json: 已序列化的字幕段（`json.dumps` 的结果）。

    Returns:
        写入成功返回 True；Redis 不可用时返回 False。
    """
    try:
        key = transcript_buffer_key(task_id)
        await get_redis().rpush(key, segment_json)
        await get_redis().expire(key, TRANSCRIPT_BUFFER_TTL)
        return True
    except RedisError:
        return False


async def drain_transcript_buffer(task_id: str) -> List[str]:
    """取出并清空缓冲区。

    **用管道一次完成 `LRANGE` + `DEL`**：先读后删之间若有新条目
    写入，那两个条目会留在下一轮，不会被丢掉。

    Args:
        task_id: 任务 id。

    Returns:
        字幕段的 JSON 字符串列表；Redis 不可用时返回空列表。
    """
    key = transcript_buffer_key(task_id)
    try:
        client = get_redis()
        async with client.pipeline(transaction=True) as pipe:
            pipe.lrange(key, 0, -1)
            pipe.delete(key)
            items, _deleted = await pipe.execute()
        return list(items or [])
    except RedisError:
        return []


async def read_transcript_segments(task_id: str) -> List[str]:
    """读出当前缓存的全部字幕段。

    Args:
        task_id: 任务 id。

    Returns:
        字幕段的 JSON 字符串列表；Redis 不可用时返回空列表。
    """
    try:
        return list(
            await get_redis().lrange(transcript_buffer_key(task_id), 0, -1))
    except RedisError:
        return []


async def rebuild_transcript_cache(task_id: str,
                                   segment_json_items: List[str]) -> int:
    """用磁盘上的完整字幕重建 Redis 缓存。

    **先删后写，再设 TTL**：重复重建只会得到同一份内容；
    整批一次 `RPUSH` 而不是逐条往返。

    Args:
        task_id: 任务 id。
        segment_json_items: 已序列化的字幕段。

    Returns:
        写入的条目数。
    """
    if not segment_json_items:
        return 0
    key = transcript_buffer_key(task_id)
    try:
        client = get_redis()
        async with client.pipeline(transaction=True) as pipe:
            pipe.delete(key)
            pipe.rpush(key, *segment_json_items)
            pipe.expire(key, TRANSCRIPT_BUFFER_TTL)
            results = await pipe.execute()
        return int(results[1] or 0)
    except RedisError:
        return 0


async def transcript_buffer_length(task_id: str) -> int:
    """缓冲区里当前有多少条。

    Args:
        task_id: 任务 id。

    Returns:
        条目数；Redis 不可用时返回 0。
    """
    try:
        return int(await get_redis().llen(transcript_buffer_key(task_id)))
    except RedisError:
        return 0


# ------------------------------------------------------------ 上传登记

async def write_upload_state(upload_id: str,
                             fields: Dict[str, Any]) -> bool:
    """写上传登记信息。

    Args:
        upload_id: 上传 id。
        fields: 要写的字段。

    Returns:
        写入成功返回 True。
    """
    try:
        client = get_redis()
        key = upload_key(upload_id)
        await client.hset(key, mapping={
            k: ("" if v is None else str(v)) for k, v in fields.items()
        })
        await client.expire(key, UPLOAD_TTL)
        return True
    except RedisError:
        return False


async def read_upload_state(upload_id: str) -> Optional[Dict[str, str]]:
    """读上传登记信息。

    Args:
        upload_id: 上传 id。

    Returns:
        字段字典；不存在时返回 None。
    """
    try:
        data = await get_redis().hgetall(upload_key(upload_id))
        return data or None
    except RedisError:
        return None


async def mark_upload_slice(upload_id: str, slice_index: int) -> None:
    """登记一个已收到的分片。

    Args:
        upload_id: 上传 id。
        slice_index: 分片序号。

    Returns:
        无。
    """
    try:
        client = get_redis()
        key = upload_slices_key(upload_id)
        await client.sadd(key, str(slice_index))
        await client.expire(key, UPLOAD_TTL)
    except RedisError:
        pass


async def list_upload_slices(upload_id: str) -> List[int]:
    """列出已收到的分片序号。

    Args:
        upload_id: 上传 id。

    Returns:
        升序的分片序号列表。
    """
    try:
        raw = await get_redis().smembers(upload_slices_key(upload_id))
        return sorted(int(item) for item in raw)
    except (RedisError, ValueError):
        return []


async def clear_upload_state(upload_id: str) -> None:
    """清掉上传登记信息。

    Args:
        upload_id: 上传 id。

    Returns:
        无。
    """
    try:
        client = get_redis()
        await client.delete(upload_key(upload_id),
                           upload_slices_key(upload_id))
    except RedisError:
        pass
