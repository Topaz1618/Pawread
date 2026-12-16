"""断点续传：切片信息存 Redis，笔记存磁盘。

**流程**：
1. 切文章 → `TextChunk` 列表
2. 切片信息存 Redis
3. 按切片信息逐块开始 LLM 处理
4. 处理完一片，更新一次 Redis 里那片的信息
5. 笔记保存磁盘

**Redis 存什么**：切片信息。
- `pawread:task:{task_id}:chunks` —— HASH，块序号 → 切片信息 JSON
- `pawread:task:{task_id}:chunk_total` —— STRING，总块数

切片信息带原文的位置（序号、页码、章节名）—— 这是断点的依据。
磁盘上只有笔记正文，**从笔记本身找不到原文在哪**，
所以「进行到第几块、这一块对应原文哪里」必须由 Redis 里的清单回答。

**Redis 不存什么**：笔记正文。正文落磁盘，一块一个文件。

**块状态**：
- `pending`  —— 还没处理
- `running` —— LLM 调用中
- `done`    —— 笔记已生成
- `skipped` —— 内容不足，或模型判定为装饰性内容
- `failed`  —— 调用失败

**恢复时**：读 Redis 清单，找第一个状态不是 `done` 也不是 `skipped` 的切片，
从它继续。`running` 的块要重跑 —— 上次调用可能在中途被杀。

**上游**：`pawread/web/jobs.py`、`pawread/reader.py`。
**下游**：Redis 的 `pawread:task:*` 键、磁盘的 `data/state/notes/`。
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from redis.exceptions import RedisError

from ..extract import TextChunk
from ..reader import ChunkNote
from .redis_client import TASK_TTL, get_redis

#: 任务状态目录。块笔记落在这里。
NOTES_STATE_DIR = Path(__file__).resolve().parent.parent.parent / \
    "data" / "state" / "notes"

#: 块状态：还没处理。
CHUNK_STATE_PENDING = "pending"

#: 块状态：LLM 调用中。
CHUNK_STATE_RUNNING = "running"

#: 块状态：笔记已生成。
CHUNK_STATE_DONE = "done"

#: 块状态：内容不足或模型判定为装饰性内容。
CHUNK_STATE_SKIPPED = "skipped"

#: 块状态：调用失败。
CHUNK_STATE_FAILED = "failed"

#: 这些状态表示该块已终态，不需要重跑。
TERMINAL_CHUNK_STATES = (CHUNK_STATE_DONE, CHUNK_STATE_SKIPPED)


def chunks_key(task_id: str) -> str:
    """切片清单键。

    Args:
        task_id: 任务 id。

    Returns:
        Redis 键名。
    """
    return f"pawread:task:{task_id}:chunks"


def chunk_total_key(task_id: str) -> str:
    """总块数键。

    Args:
        task_id: 任务 id。

    Returns:
        Redis 键名。
    """
    return f"pawread:task:{task_id}:chunk_total"


def chunk_record(chunk: TextChunk, state: str = CHUNK_STATE_PENDING,
                 note_path: str = "", error: str = "") -> Dict[str, Any]:
    """构造切片信息。

    Args:
        chunk: 文本块。
        state: 块状态。
        note_path: 已生成笔记的文件路径。
        error: 错误信息。

    Returns:
        可序列化成 JSON 的字典。
    """
    return {
        "index": chunk.index,
        "start_page": chunk.start_page,
        "end_page": chunk.end_page,
        "chapter": chunk.chapter,
        "approx_chars": chunk.approx_chars,
        "state": state,
        "note_path": note_path,
        "error": error,
    }


def note_dir(task_id: str) -> Path:
    """取任务的笔记目录。

    Args:
        task_id: 任务 id。

    Returns:
        目录路径。
    """
    return NOTES_STATE_DIR / task_id


def note_path(task_id: str, chunk_index: int) -> Path:
    """取某块笔记的文件路径。

    Args:
        task_id: 任务 id。
        chunk_index: 块序号。

    Returns:
        文件路径。
    """
    return note_dir(task_id) / f"chunk-{chunk_index:04d}.json"


def save_chunk_note(task_id: str, chunk_index: int, note: ChunkNote) -> str:
    """把一块的笔记落盘，并确保内容真的写进了磁盘。

    **这一步是断点续传的关键** —— 每生成一块立刻写文件，
    不等整本书跑完。进程被杀时已经写好的块不会丢。

    **写文件不等于落盘**：`write_text` 只把内容交给操作系统
    的页缓存，进程或机器掉电时可能什么都没留下。写完要
    `flush` + `fsync`，调用方才能把这个块标成 `done`。

    Args:
        task_id: 任务 id。
        chunk_index: 块序号。
        note: 笔记记录。

    Returns:
        笔记文件路径（字符串）。
    """
    path = note_path(task_id, chunk_index)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "chunk_index": note.chunk_index,
        "start_page": note.start_page,
        "end_page": note.end_page,
        "chapter": note.chapter,
        "chapter_title": note.chapter_title,
        "chapter_title_zh": note.chapter_title_zh,
        "note": note.note,
        "skipped": note.skipped,
        "skip_reason": note.skip_reason,
        "skip_code": getattr(note, "skip_code", ""),
        "skip_chars": getattr(note, "skip_chars", 0),
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    return str(path)


def chunk_note_digest(path_text: str) -> Dict[str, Any]:
    """读回一个块笔记文件，算出字节数与 SHA256。

    **标 `done` 之前必须校验**：文件可能写了半截，或者
    根本不在。返回空字典表示这个文件不可用。

    Args:
        path_text: 文件路径。

    Returns:
        含 `note_bytes` 与 `note_sha256` 的字典；文件不可读时为空。
    """
    if not path_text:
        return {}
    path = Path(path_text)
    if not path.exists():
        return {}
    try:
        data = path.read_bytes()
    except OSError:
        return {}
    if not data:
        return {}
    return {
        "note_bytes": len(data),
        "note_sha256": hashlib.sha256(data).hexdigest(),
    }


def load_chunk_note(task_id: str, chunk_index: int) -> Optional[Dict[str, Any]]:
    """读一块已落盘的笔记。

    Args:
        task_id: 任务 id。
        chunk_index: 块序号。

    Returns:
        笔记字典；文件不存在时返回 None。
    """
    path = note_path(task_id, chunk_index)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


#: 已经登记进 MySQL 的任务 id。
#:
#: **为什么不查库判断**：`resume` 会在很多不连数据库的场合被调用
#: （单元测试、工具脚本），每次探一次库既慢又会在不同事件循环里
#: 复用连接池而出错。登记发生在任务真正建立或从 MySQL 恢复时，
#: 由 `jobs.py` 与启动对账调用 `mark_persisted`。
_PERSISTED_TASKS: set = set()


def mark_persisted(task_id: str) -> None:
    """登记一个在 MySQL 里有记录的任务。

    Args:
        task_id: 任务 id。

    Returns:
        无。
    """
    if task_id:
        _PERSISTED_TASKS.add(task_id)


def is_persisted(task_id: str) -> bool:
    """这个任务在 MySQL 里有没有持久记录。

    Args:
        task_id: 任务 id。

    Returns:
        登记过返回 True。
    """
    return task_id in _PERSISTED_TASKS


def unmark_persisted(task_id: str) -> None:
    """撤销登记。

    **给不连数据库的测试用**：它们直接构造任务验证内存行为，
    不该被 `_set_state` 带着去连 MySQL。

    Args:
        task_id: 任务 id。

    Returns:
        无。
    """
    _PERSISTED_TASKS.discard(task_id)


async def _persisted_task(task_id: str) -> bool:
    """这个任务是否需要同步写 `task_chunk`。

    Args:
        task_id: 任务 id。

    Returns:
        需要返回 True。
    """
    return is_persisted(task_id)


async def write_chunk_manifest(task_id: str,
                               chunks: List[TextChunk]) -> bool:
    """把切片信息写进 Redis（MySQL 有任务记录时同时落库）。

    切完立刻调用 —— 这是「进程死后知道进行到哪」的前提。
    清单一旦写入，后续每块的状态都在这份清单上更新。

    **MySQL 是持久化事实，Redis 是缓存**：任务在 `reading_task`
    里有一行时，块清单同步写进 `task_chunk`；Redis 过期之后
    仍能从 MySQL 恢复。

    Args:
        task_id: 任务 id。
        chunks: 文本块列表。

    Returns:
        写入成功返回 True；Redis 不可用返回 False。
    """
    if not chunks:
        return False
    if await _persisted_task(task_id):
        from . import db
        existing_rows = {int(row["chunk_index"]): row
                         for row in await db.list_task_chunks(task_id)}
        for chunk in chunks:
            if int(chunk.index) in existing_rows:
                continue
            await db.upsert_task_chunk(
                task_id, int(chunk.index),
                state=CHUNK_STATE_PENDING,
                start_page=chunk.start_page,
                end_page=chunk.end_page,
                chapter=chunk.chapter,
            )
    try:
        client = get_redis()
        key = chunks_key(task_id)
        # **已存在的块记录要保留** —— 恢复任务时会重新切块并再调一次
        # 这个函数。整份覆盖会把断点清单里的 done / skipped 状态和
        # note_path 全部改回 pending，已完成的块被当成没跑过，
        # 进度也从 0 开始。只补清单里还没有的块。
        existing = await client.hkeys(key)
        existing_keys = {k.decode() if isinstance(k, bytes) else str(k)
                         for k in existing}
        mapping = {
            str(chunk.index): json.dumps(
                chunk_record(chunk), ensure_ascii=False)
            for chunk in chunks
            if str(chunk.index) not in existing_keys
        }
        if mapping:
            await client.hset(key, mapping=mapping)
        # **块清单也要过期** —— 它是缓存，不是事实。
        # 原来这里不设 TTL，任务 hash 7 天后过期、块清单却永远留着，
        # 实测有 1178 个孤儿清单键再也不会被读到。TTL 比任务长一点：
        # 任务还在时清单必须能读到。
        await client.expire(key, TASK_TTL)
        await client.set(chunk_total_key(task_id), str(len(chunks)),
                         ex=TASK_TTL)
        return True
    except RedisError:
        return False


async def read_chunk_manifest(task_id: str) -> List[Dict[str, Any]]:
    """读回切片清单。

    **MySQL 有任务记录时以它为准**，Redis 只作为兜底缓存：
    Redis 的键带 TTL，过期之后块清单就没了，而 `task_chunk`
    不会。读的顺序反过来，断点续传会在 Redis 过期后从头开始。

    Args:
        task_id: 任务 id。

    Returns:
        按序号升序的切片信息列表；没有清单时返回空列表。
    """
    if await _persisted_task(task_id):
        from . import db
        rows = await db.list_task_chunks(task_id)
        if rows:
            return [
                {
                    "index": int(row["chunk_index"]),
                    "state": row.get("state") or CHUNK_STATE_PENDING,
                    "start_page": row.get("start_page") or 0,
                    "end_page": row.get("end_page") or 0,
                    "chapter": row.get("chapter") or "",
                    "note_path": row.get("note_path") or "",
                    "error": row.get("error") or "",
                }
                for row in rows
            ]
    try:
        data = await get_redis().hgetall(chunks_key(task_id))
    except RedisError:
        return []
    records = []
    for raw in data.values():
        try:
            records.append(json.loads(raw))
        except ValueError:
            continue
    records.sort(key=lambda item: item.get("index", 0))
    return records


async def update_chunk_state(task_id: str, chunk_index: int, state: str,
                             note_path: str = "", error: str = "") -> bool:
    """更新某一块的状态。

    处理完一片就调一次 —— 这是断点能被记录下来的时刻。

    Args:
        task_id: 任务 id。
        chunk_index: 块序号。
        state: 新状态。
        note_path: 笔记文件路径。
        error: 错误信息。

    Returns:
        更新成功返回 True；Redis 不可用或块不在清单里返回 False。
    """
    # **先写 MySQL**：块笔记已落盘并校验过，这里记下产物。
    # 只有 done / skipped 会带上 note_path，running / failed 没有产物。
    if await _persisted_task(task_id):
        from . import db
        fields: Dict[str, Any] = {"state": state}
        if note_path:
            fields["note_path"] = note_path
            fields.update(chunk_note_digest(note_path))
        if error:
            fields["error"] = error
        await db.upsert_task_chunk(task_id, int(chunk_index), **fields)
    try:
        client = get_redis()
        key = chunks_key(task_id)
        raw = await client.hget(key, str(chunk_index))
        if raw is None:
            return False
        try:
            record = json.loads(raw)
        except ValueError:
            return False
        record["state"] = state
        if note_path:
            record["note_path"] = note_path
        if error:
            record["error"] = error
        await client.hset(key, str(chunk_index),
                          json.dumps(record, ensure_ascii=False))
        return True
    except RedisError:
        return False


async def read_chunk_state(task_id: str, chunk_index: int) -> str:
    """读某一块的状态。

    **MySQL 有任务记录时以它为准**，Redis 只作为兜底缓存。

    Args:
        task_id: 任务 id。
        chunk_index: 块序号。

    Returns:
        状态字符串；块不存在时返回 `pending`。
    """
    if await _persisted_task(task_id):
        from . import db
        for row in await db.list_task_chunks(task_id):
            if int(row["chunk_index"]) == int(chunk_index):
                return row.get("state") or CHUNK_STATE_PENDING
    try:
        raw = await get_redis().hget(chunks_key(task_id), str(chunk_index))
    except RedisError:
        return CHUNK_STATE_PENDING
    if raw is None:
        return CHUNK_STATE_PENDING
    try:
        return json.loads(raw).get("state", CHUNK_STATE_PENDING)
    except ValueError:
        return CHUNK_STATE_PENDING


async def count_finished_chunks(task_id: str) -> int:
    """数已终态的块数。

    进度分母固定为总块数，被跳过的块也占位 —— 进度条能走满。

    Args:
        task_id: 任务 id。

    Returns:
        已完成（done 或 skipped）的块数。
    """
    # MySQL 有记录就以它为准 —— Redis 只是缓存，过期后块状态就没了。
    if await _persisted_task(task_id):
        from . import db
        return await db.count_finished_task_chunks(task_id)
    records = await read_chunk_manifest(task_id)
    return sum(1 for r in records
               if r.get("state") in TERMINAL_CHUNK_STATES)


async def find_resume_index(task_id: str) -> Optional[int]:
    """找断点位置。

    第一个状态不是终态的切片就是断点。

    Args:
        task_id: 任务 id。

    Returns:
        断点块序号；没有清单时返回 None。
    """
    # MySQL 有记录时以它为准 —— 它不会过期。
    if await _persisted_task(task_id):
        from . import db
        for row in await db.list_task_chunks(task_id):
            if row.get("state") not in TERMINAL_CHUNK_STATES:
                return int(row["chunk_index"])
        return None
    records = await read_chunk_manifest(task_id)
    for record in records:
        if record.get("state") not in TERMINAL_CHUNK_STATES:
            return int(record.get("index", 0))
    return None


async def clear_chunk_manifest(task_id: str) -> None:
    """清掉切片清单。

    任务完成后调用。

    Args:
        task_id: 任务 id。

    Returns:
        无。
    """
    try:
        client = get_redis()
        await client.delete(chunks_key(task_id), chunk_total_key(task_id))
    except RedisError:
        pass


async def read_partial_markdown(task_id: str,
                               title: str = "") -> Dict[str, Any]:
    """读出已生成部分的笔记。

    **整本书的 Markdown 要等全部块跑完才写盘** —— 但用户在
    生成过程中就想看已经写出来的部分。每一块的笔记在
    `chunk-XXXX.json` 里落盘了，这里把它们按顺序拼起来。

    Args:
        task_id: 任务 id。
        title: 书名。写进抬头。

    Returns:
        含 `markdown`、`finished`、`total`、`complete` 的字典。
        `complete` 表示整本书是否已经跑完。
    """
    records = await read_chunk_manifest(task_id)
    total = len(records)

    finished = 0
    lines: List[str] = []
    if title:
        lines.extend([f"# {title}", ""])

    for record in records:
        state = record.get("state", CHUNK_STATE_PENDING)
        if state == CHUNK_STATE_SKIPPED:
            finished += 1
            continue
        if state != CHUNK_STATE_DONE:
            # 这一块还在跑或还没开始 —— 后面的块也没有。
            continue
        finished += 1
        note = load_chunk_note(task_id, int(record.get("index", 0)))
        if note is None:
            continue
        chapter = (note.get("chapter_title_zh") or note.get("chapter") or "").strip()
        body = (note.get("note") or "").strip()
        if not body:
            continue
        if chapter:
            lines.append(f"## {chapter}")
            lines.append("")
        lines.append(body)
        lines.append("")

    complete = bool(records) and finished >= total
    return {
        "markdown": "\n".join(lines).strip(),
        "finished": finished,
        "total": total,
        "complete": complete,
    }
