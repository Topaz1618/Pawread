"""分片上传。

**为什么要分片**：单个文件最大 200MB，一次性 POST 失败就没了，
重传要从头开始。分片上传每片 20MB，某片失败只补那一片。

**三段式接口**：

```
POST /api/upload/init      → 返回 upload_id 与已收到的分片
POST /api/upload/chunk     → 传一片
POST /api/upload/complete  → 合并并入库
```

**分片是独立文件不是 append** —— 补传某片时直接写那一个文件，
不用先读出已有内容再拼接。

**大小限制**（三层防护）：

| 层 | 作用点 |
|---|---|
| Tornado `max_body_size` | 读请求体**之前**掐断，防谎报 Content-Length |
| `Content-Length` 检查 | 快速拒绝 |
| 分片实际字节计数 | 防分片超限 |

**上游**：`pawread/web/api.py`。
**下游**：磁盘的 `data/uploads/`、MySQL 的三张表。
"""

from __future__ import annotations

import hashlib
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from redis.exceptions import RedisError

from . import storage
from .redis_client import get_redis

#: 上传文件目录。
UPLOAD_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "uploads"

#: 书籍单文件最大字节数。200 MB。
MAX_UPLOAD_BYTES = 200 * 1024 * 1024

#: 视频单文件最大字节数。500 MB。书籍仍走上面的 200 MB，
#: 分片仍是 20 MB 一片 —— 只是放开总字节上限。
MAX_VIDEO_UPLOAD_BYTES = 500 * 1024 * 1024

#: 单片最大字节数。20 MB。
SLICE_BYTES = 20 * 1024 * 1024

#: 单次上传的最大文件数。
MAX_UPLOAD_FILES = 10

#: 视频文件扩展名。首页上传视频与书籍走同一套分片上传，
#: 合并后按扩展名分流到视频任务（`video` 表 + 字幕提取）。
VIDEO_EXTENSIONS = {".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v"}

#: 允许的文件扩展名。书籍类由 `extract.py` 支持；视频类走字幕提取。
ALLOWED_EXTENSIONS = {".pdf", ".epub", ".txt", ".text", ".md"} | VIDEO_EXTENSIONS


def is_video_filename(filename: str) -> bool:
    """判断文件名是不是视频文件。

    Args:
        filename: 原始文件名。

    Returns:
        扩展名在 `VIDEO_EXTENSIONS` 里返回 True。
    """
    return Path(filename or "").suffix.lower() in VIDEO_EXTENSIONS


def max_upload_bytes_for_filename(filename: str) -> int:
    """按文件名取单文件上限：视频 500 MB，书籍 200 MB。

    Args:
        filename: 原始文件名。

    Returns:
        该文件允许的最大字节数。
    """
    if is_video_filename(filename):
        return MAX_VIDEO_UPLOAD_BYTES
    return MAX_UPLOAD_BYTES

#: 上传登记的存活时间。24 小时。
UPLOAD_TTL = 24 * 3600


def _upload_key(upload_id: str) -> str:
    """上传登记键。

    Args:
        upload_id: 上传 id。

    Returns:
        Redis 键名。
    """
    return f"pawread:upload:{upload_id}"


def _slices_key(upload_id: str) -> str:
    """已收分片的集合键。

    Args:
        upload_id: 上传 id。

    Returns:
        Redis 键名。
    """
    return f"pawread:upload:{upload_id}:slices"


def _task_index_key(task_id: str) -> str:
    """任务到上传 id 的反查键。

    **为什么需要反查** —— 断点续传时，浏览器只手里有 `task_id`
    （任务卡片上的那个），不知道上次的 `upload_id`。没有这张索引，
    后端就没法回答「这个任务上次传到第几片了」，分片续传只能
    整个重来。

    Args:
        task_id: 任务 id。

    Returns:
        Redis 键名。
    """
    return f"pawread:upload:task:{task_id}"


def upload_dir(upload_id: str) -> Path:
    """取上传的临时目录。

    Args:
        upload_id: 上传 id。

    Returns:
        目录路径。
    """
    return UPLOAD_DIR / upload_id


def slice_path(upload_id: str, slice_index: int) -> Path:
    """取某片的磁盘路径。

    Args:
        upload_id: 上传 id。
        slice_index: 片序号。

    Returns:
        文件路径。
    """
    return upload_dir(upload_id) / f"part-{slice_index:04d}.bin"


async def init_upload(filename: str, file_bytes: int,
                      owner_id: int = 0,
                      task_id: str = "") -> Dict[str, Any]:
    """初始化一次上传。

    **返回已收到的分片** —— 客户端据此补传断掉的那片。
    上传 id 带时间戳前缀，按字典序排序即时间序。

    **任务 id 记在登记里** —— 上传完成时要靠它把文件挂回任务。

    **同一个任务复用同一次上传** —— 断点续传时浏览器手里只有
    `task_id`，不知道上次的 `upload_id`。这里按任务反查，
    找到还没过期的登记就继续用它，把已收到的分片原样返回，
    客户端跳过这些片只补缺的那几片。找不到才新建登记。

    Args:
        filename: 原始文件名。
        file_bytes: 文件总字节数。
        owner_id: 上传者 id。
        task_id: 任务 id。空字符串表示不用任务关联。

    Returns:
        含 `upload_id`、`slice_bytes`、`total_slices`、
        `received_slices` 的字典。
    """
    # ★ 先按任务反查 —— 有活的登记就续用，别另起炉灶。
    if task_id:
        existing = await find_upload_by_task(task_id)
        if existing is not None:
            return {
                "upload_id": existing["upload_id"],
                "slice_bytes": SLICE_BYTES,
                "total_slices": existing["total_slices"],
                "received_slices": existing["received_slices"],
            }

    upload_id = f"upload-{int(time.time()):x}-{uuid.uuid4().hex[:8]}"
    total_slices = max(1, (file_bytes + SLICE_BYTES - 1) // SLICE_BYTES)

    folder = upload_dir(upload_id)
    folder.mkdir(parents=True, exist_ok=True)

    fields = {
        "upload_id": upload_id,
        "filename": filename,
        "file_bytes": file_bytes,
        "total_slices": total_slices,
        "owner_id": owner_id,
        "task_id": task_id,
        "created_time": int(time.time()),
    }
    try:
        client = get_redis()
        await client.hset(_upload_key(upload_id), mapping={
            k: str(v) for k, v in fields.items()
        })
        await client.expire(_upload_key(upload_id), UPLOAD_TTL)
        # ★ 反查索引也要设 TTL —— 否则任务删了索引还留着。
        if task_id:
            await client.set(_task_index_key(task_id), upload_id,
                             ex=UPLOAD_TTL)
    except RedisError:
        pass

    return {
        "upload_id": upload_id,
        "slice_bytes": SLICE_BYTES,
        "total_slices": total_slices,
        "received_slices": [],
    }


async def find_upload_by_task(task_id: str) -> Optional[Dict[str, Any]]:
    """按任务反查还没过期的上传登记。

    **这是断点续传的后端依据** —— 浏览器只手里有 `task_id`，
    通过它找回上次的 `upload_id` 与已收到的分片。

    **登记过期或被清掉就返回 None** —— 那时只能整个重传。

    Args:
        task_id: 任务 id。

    Returns:
        含 `upload_id`、`total_slices`、`received_slices` 的字典；
        没有活的登记时返回 None。
    """
    if not task_id:
        return None
    try:
        client = get_redis()
        upload_id = await client.get(_task_index_key(task_id))
        if not upload_id:
            return None
        if isinstance(upload_id, bytes):
            upload_id = upload_id.decode("utf-8")
        state = await read_upload_state(upload_id)
        if state is None:
            # 登记没了，索引也清掉 —— 留着会一直指向空的东西。
            await client.delete(_task_index_key(task_id))
            return None
        try:
            total_slices = int(state.get("total_slices", "0"))
        except ValueError:
            total_slices = 0
        received = await list_received_slices(upload_id)
        return {
            "upload_id": upload_id,
            "total_slices": total_slices,
            "received_slices": received,
        }
    except RedisError:
        return None


async def read_upload_state(upload_id: str) -> Optional[Dict[str, str]]:
    """读上传登记信息。

    Args:
        upload_id: 上传 id。

    Returns:
        字段字典；不存在或 Redis 不可用时返回 None。
    """
    try:
        data = await get_redis().hgetall(_upload_key(upload_id))
        return data or None
    except RedisError:
        return None


async def write_upload_slice(upload_id: str, slice_index: int,
                             data: bytes) -> bool:
    """写入一个分片。

    **分片是独立文件** —— 补传某片直接覆盖那一个文件。

    Args:
        upload_id: 上传 id。
        slice_index: 片序号。
        data: 分片内容。

    Returns:
        写入成功返回 True；失败返回 False。
    """
    if not data:
        return False
    path = slice_path(upload_id, slice_index)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    except OSError:
        return False

    try:
        client = get_redis()
        await client.sadd(_slices_key(upload_id), str(slice_index))
        await client.expire(_slices_key(upload_id), UPLOAD_TTL)
        await client.expire(_upload_key(upload_id), UPLOAD_TTL)
    except RedisError:
        pass
    return True


async def list_received_slices(upload_id: str) -> List[int]:
    """列出已收到的分片。

    Args:
        upload_id: 上传 id。

    Returns:
        升序的分片序号列表。
    """
    try:
        raw = await get_redis().smembers(_slices_key(upload_id))
        return sorted(int(item) for item in raw)
    except (RedisError, ValueError):
        return []


async def clear_upload_state(upload_id: str) -> None:
    """清掉上传登记信息。

    **连任务反查索引一起清** —— 索引指向一个已经不存在的
    登记，留着只会让下次 `init` 拿到空壳。

    Args:
        upload_id: 上传 id。

    Returns:
        无。
    """
    try:
        client = get_redis()
        state = await read_upload_state(upload_id)
        task_id = (state or {}).get("task_id", "")
        keys = [_upload_key(upload_id), _slices_key(upload_id)]
        if task_id:
            keys.append(_task_index_key(task_id))
        await client.delete(*keys)
    except RedisError:
        pass


async def clear_task_upload_index(task_id: str) -> None:
    """清掉某个任务的上传反查索引。

    **删任务时要用** —— 索引键 `pawread:upload:task:{task_id}`
    指向那个任务的上传登记。任务删了索引还在的话，
    下次同名任务会拿到旧的上传 id，分片续传会接错文件。

    Args:
        task_id: 任务 id。

    Returns:
        无。
    """
    try:
        await get_redis().delete(_task_index_key(task_id))
    except RedisError:
        pass


async def complete_upload(upload_id: str, owner_id: int = 0,
                          visibility: str = "private",
                          note_language: str = "cn",
                          note_depth: str = "key") -> Optional[Dict[str, Any]]:
    """合并分片并把文件挂到任务上。

    **合并前先核对分片是否齐全** —— 缺片就不能合并，
    否则会得到一个残缺的文件。

    **任务才是入口** —— 合并完不直接写 MySQL 三层表，而是把文件
    路径交给任务。任务由 worker 统一推进：落库、生成笔记。
    这样「上传成功 → 生成笔记」是一条链，中间没有第二个写入方。

    Args:
        upload_id: 上传 id。
        owner_id: 所有者 id。`0` 表示公共库。
        visibility: `private` 或 `public`。
        note_language: 笔记输出语言。
        note_depth: 笔记详细程度。

    Returns:
        含 `file_path`、`file_bytes`、`task_id` 的字典；
        分片不全时返回 None。
    """
    from .jobs import JOB_RUNNER

    state = await read_upload_state(upload_id)
    if state is None:
        return None

    try:
        total_slices = int(state.get("total_slices", "0"))
    except ValueError:
        total_slices = 0
    received = await list_received_slices(upload_id)
    if total_slices <= 0 or len(received) < total_slices:
        return None

    filename = state.get("filename", "upload.bin")
    suffix = Path(filename).suffix.lower()

    # 合并到临时位置。文件名带上传 id —— 这里只是过渡，
    # 合并完立刻按内容迁进正式存储区，不会留在这里。
    target_dir = UPLOAD_DIR.parent / "uploads" / "final"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{upload_id}{suffix}"

    # **边写边算校验和** —— 合并要读一遍所有分片，摘要顺手在这遍
    # 里算。事后再调 `file_sha256` 会把文件整个再读一遍，200MB 的
    # 文件等于多花一倍 IO，而且那一次是在事件循环上同步执行的。
    digest = hashlib.sha256()
    total_bytes = 0
    try:
        with target.open("wb") as output:
            for index in range(total_slices):
                part = slice_path(upload_id, index)
                if not part.exists():
                    return None
                with part.open("rb") as source:
                    while True:
                        block = source.read(storage.BLOCK_BYTES)
                        if not block:
                            break
                        digest.update(block)
                        output.write(block)
                        total_bytes += len(block)
    except OSError:
        return None

    checksum = digest.hexdigest()

    # **迁进内容寻址的正式存储区** —— 同一份内容只会有一个文件。
    # 之前这里是「合并完就停在 `uploads/final/`」，数据库把那个
    # 路径记进 `book_version.file_path`，文件永远留在临时区：
    # 同一本书传 11 次就是 11 份一样的文件，实测占到 200MB 以上。
    try:
        official = storage.promote(target, checksum, suffix)
    except OSError:
        return None

    file_bytes = official.stat().st_size
    task_id = state.get("task_id", "") or ""

    # 把文件挂到任务上 —— 由 worker 接着落库、生成笔记。
    attached = False
    if task_id:
        attached = await JOB_RUNNER.attach_uploaded_file(
            task_id, str(official), file_bytes, checksum=checksum,
            filename=filename)
        if not attached:
            # 任务不在了（删了或终态）—— 不要挂到别的任务上。
            # 但正式存储区的文件**不删**：它的位置由内容决定，
            # 别的任务随时可能引用同一份内容。
            return {
                "ok": False,
                "upload_id": upload_id,
                "task_id": task_id,
                "file_path": str(official),
                "file_bytes": file_bytes,
                "file_sha256": checksum,
                "error_code": "uploadTaskInvalid",
            }

    # 清理临时分片。
    shutil.rmtree(upload_dir(upload_id), ignore_errors=True)
    await clear_upload_state(upload_id)

    return {
        "ok": True,
        "upload_id": upload_id,
        "task_id": task_id,
        "file_path": str(official),
        "file_bytes": file_bytes,
        "file_sha256": checksum,
    }
