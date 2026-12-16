"""定期巡检：回收软删后无人引用的磁盘文件。

**为什么需要它** —— 删除已经改成软删（`note.is_deleted`、
`user_book.is_deleted`、`reading_task.is_deleted`），行与文件都保留。
好处是数据不会丢，代价是磁盘永远不会自己回收。这个模块就是那个
「确认没有引用之后再删」的执行者。

**只删满足全部条件的文件**：

1. 它属于一个已软删的对象（笔记 / 任务），或是一个没有主人的任务目录；
2. 磁盘上没有其它**有效**记录还指向它（同路径的文件被别的行引用、
   或正式存储区 `data/all_books/` 下的内容仍被某个 `book_version` 引用）。

**默认只读** —— `run_patrol` 不带 `apply=True` 时只返回计划，
不改磁盘。要真正清理必须显式传 `apply=True`。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Dict, List, Optional

from sqlalchemy import select

from . import db
from .orm import BookVersion, Note, ReadingTask, TaskChunk
from .resume import note_dir
from .storage import BLOCK_BYTES, STORAGE_DIR, is_official


def _file_sha256(path: Path) -> str:
    """算一个文件的 SHA-256。

    Args:
        path: 文件路径。

    Returns:
        十六进制小写摘要；文件读不到时返回空串。
    """
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            while True:
                block = handle.read(BLOCK_BYTES)
                if not block:
                    break
                digest.update(block)
    except OSError:
        return ""
    return digest.hexdigest()


async def _live_references() -> Dict[str, Any]:
    """收集磁盘上仍被有效记录引用的路径。

    Returns:
        `{"paths": {路径: 引用说明}, "official": {正式存储路径: 期望校验和}}`。
    """
    paths: Dict[str, str] = {}
    official: Dict[str, str] = {}
    async with db.db_session() as session:
        # 未软删的笔记文件。
        rows = await session.execute(
            select(Note.id, Note.file_path).where(
                Note.is_deleted == 0,
                Note.file_path.is_not(None)))
        for note_id, file_path in rows.all():
            if file_path:
                paths[str(Path(file_path))] = f"note {note_id}"
        # 未软删的块文件。
        rows = await session.execute(
            select(TaskChunk.task_id, TaskChunk.note_path).where(
                TaskChunk.note_path != ""))
        live_task_ids = {
            record["task_id"]
            for record in await db.list_unfinished_reading_tasks()
        }
        for task_id, note_path in rows.all():
            if note_path and task_id in live_task_ids:
                paths[str(Path(note_path))] = f"task_chunk {task_id}"
        # 正式存储区的每份文件都按 book_version 的校验和核对。
        rows = await session.execute(
            select(BookVersion.file_path, BookVersion.file_sha256))
        for file_path, sha256 in rows.all():
            if file_path and sha256:
                official[str(Path(file_path))] = sha256
                # 同一份内容可能被多个版本引用，路径就是有效引用。
                paths[str(Path(file_path))] = "book_version"
    return {"paths": paths, "official": official}


async def plan_patrol() -> List[Dict[str, Any]]:
    """算出可以清理的文件，不改磁盘。

    Returns:
        每项含 `path`、`reason`、`bytes`、`sha256_ok`（可为 None）。
    """
    plan: List[Dict[str, Any]] = []
    refs = await _live_references()
    live_paths = refs["paths"]
    official = refs["official"]

    # ---- 1. 已软删任务的块目录 ----
    async with db.db_session() as session:
        rows = await session.execute(
            select(ReadingTask.task_id).where(ReadingTask.is_deleted == 1))
        deleted_task_ids = [task_id for (task_id,) in rows.all()]

    for task_id in deleted_task_ids:
        folder = note_dir(task_id)
        if not folder.exists():
            continue
        # 目录里任何文件仍被有效记录引用就整个跳过。
        if any(str(path) in live_paths for path in folder.rglob("*")
               if path.is_file()):
            continue
        for path in sorted(folder.rglob("*")):
            if not path.is_file():
                continue
            plan.append({
                "path": str(path),
                "reason": f"任务 {task_id} 已软删",
                "bytes": path.stat().st_size,
                "sha256_ok": None,
            })
        plan.append({
            "path": str(folder),
            "reason": f"任务 {task_id} 已软删（空目录）",
            "bytes": 0,
            "sha256_ok": None,
        })

    # ---- 2. 正式存储区：校验文件完整性 ----
    if STORAGE_DIR.exists():
        for path in sorted(STORAGE_DIR.rglob("*")):
            if not path.is_file():
                continue
            expected = official.get(str(path))
            if expected is None:
                plan.append({
                    "path": str(path),
                    "reason": "正式区文件没有任何 book_version 引用",
                    "bytes": path.stat().st_size,
                    "sha256_ok": None,
                })
                continue
            actual = _file_sha256(path)
            if actual != expected:
                plan.append({
                    "path": str(path),
                    "reason": "正式区文件校验和不符，需人工检查",
                    "bytes": path.stat().st_size,
                    "sha256_ok": False,
                })
    return plan


async def run_patrol(apply: bool = False) -> Dict[str, Any]:
    """执行巡检。

    **默认只读**：`apply=False` 只返回计划，不改磁盘。
    `apply=True` 时才删除计划里的文件与空目录。

    Args:
        apply: 是否真的执行清理。

    Returns:
        `{"planned": [...], "deleted": [...], "freed_bytes": int, "apply": bool}`。
    """
    planned = await plan_patrol()
    deleted: List[str] = []
    freed = 0
    if apply:
        for item in planned:
            path = Path(item["path"])
            # 双保险：正式区的文件绝不在这里删。
            if is_official(path):
                continue
            try:
                if path.is_dir():
                    path.rmdir()
                else:
                    freed += path.stat().st_size
                    path.unlink()
                deleted.append(str(path))
            except OSError:
                continue
    return {
        "planned": planned,
        "deleted": deleted,
        "freed_bytes": freed,
        "apply": apply,
    }
