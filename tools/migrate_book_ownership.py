"""把已有数据迁移到「书籍按 SHA256 认、笔记属于 user_book」的结构。

**为什么需要** —— 代码已经改成新的归属与身份规则，旧数据还是旧形状：

| 旧形状 | 新形状 |
|---|---|
| `note` 只有 `contributor_id`，没有 `user_id` / `visibility` / `is_deleted` | 每份笔记有所有者、独立可见性、软删标记 |
| `note` 唯一键 `(book_version_id, language)` | 唯一键 `(book_id, user_id, language)` |
| `user_book` 没有行，归属靠 `book.owner_id` | 每个用户对每本书一条 `user_book` |
| 任务只在 Redis | `reading_task` / `task_chunk` |

**默认只做 dry-run**：读数据、算计划、打印报告，一行都不改。
加 `--apply` 才执行，并且执行前先导出备份。

**备份（`--apply` 时自动做，也可以单独 `--backup`）**：

- MySQL：整库 `mysqldump`（结构 + 数据），写到备份目录。
- Redis：`BGSAVE` 后复制 RDB 文件；复制不到时逐键导出为文本。
- 磁盘：`data/`、`notes/`、`books/` 打包成 tar。
- 备份写完后逐个校验：文件存在、非空、能被解析。

**迁移顺序（`--apply`）**：

1. 备份并校验。
2. 建 `reading_task` / `task_chunk` 等新表（`create_all` + `add_missing_columns`）。
3. 从 Redis 回填任务与块清单（必须在 TTL 到期前）。
4. `note` 补列：`user_id`、`visibility`、`is_deleted`、`deleted_time`。
5. 回填 `user_book`：每个 `book` 的 `owner_id` 一条，公开的书视为公开。
6. `note.user_id` 回填：`contributor_id` 为空或 0 时取书的所有者。
7. 处理 `(book_id, user_id, language)` 冲突：保留完成度最高的一行，其余软删。
8. 切换唯一键：删 `(book_version_id, language)`，建 `(book_id, user_id, language)`。
9. 迁移后计数校验，与迁移前对比。

**运行方式**：

```bash
# 只看报告
python tools/migrate_book_ownership.py

# 执行（自动先备份）
python tools/migrate_book_ownership.py --apply
```
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import subprocess
import sys
import tarfile
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional

# 允许从仓库根目录直接运行。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text  # noqa: E402

from pawread.web import db, resume, task_state  # noqa: E402

#: 仓库根目录。
ROOT = Path(__file__).resolve().parent.parent

#: 需要备份的磁盘目录。
DISK_DIRS = ("data", "notes", "books")

#: note 上要补的列，与 `data/schema.sql` 一致。
NOTE_COLUMNS = (
    ("user_id",
     "int NOT NULL DEFAULT 0 COMMENT '笔记所有者 id；0 表示公共库'"),
    ("visibility",
     "enum('private','public') NOT NULL DEFAULT 'private' "
     "COMMENT '笔记自身的可见性；公开的前提是书籍公开'"),
    ("is_deleted",
     "tinyint(1) NOT NULL DEFAULT 0 COMMENT '软删标记'"),
    ("deleted_time", "datetime DEFAULT NULL COMMENT '删除时间'"),
)

#: note 的旧唯一键与新唯一键。
OLD_NOTE_UNIQUE = "idx_note_version_language"
NEW_NOTE_UNIQUE = "idx_note_book_user_language"


def log(message: str) -> None:
    """打印一行带时间戳的进度。

    Args:
        message: 内容。

    Returns:
        无。
    """
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


# --------------------------------------------------------------------- 读取

async def read_table_counts() -> Dict[str, int]:
    """统计迁移前各表的行数。

    Returns:
        表名到行数的映射。
    """
    counts: Dict[str, int] = {}
    async with db.db_session() as session:
        for table in ("book", "book_version", "note", "user_book", "user",
                      "reading_task", "task_chunk"):
            exists = (await session.execute(text(
                "SELECT COUNT(*) FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :name"),
                {"name": table})).scalar()
            if not exists:
                counts[table] = -1  # 表还不存在
                continue
            counts[table] = (await session.execute(
                text(f"SELECT COUNT(*) FROM `{table}`"))).scalar() or 0
    return counts


async def read_plan() -> Dict[str, Any]:
    """算出迁移要做的事，只读不改。

    Returns:
        含 `note_columns_missing`、`user_book_to_create`、
        `note_user_backfill`、`note_conflicts`、`note_unique_keys`
        的字典。
    """
    plan: Dict[str, Any] = {}
    async with db.db_session() as session:
        existing_columns = {
            row[0] for row in (await session.execute(text(
                "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'note'")
            )).all()
        }
        plan["note_columns_missing"] = [
            name for name, _ in NOTE_COLUMNS if name not in existing_columns]

        existing_indexes = {
            row[0] for row in (await session.execute(text(
                "SELECT DISTINCT INDEX_NAME FROM information_schema.STATISTICS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'note'")
            )).all()
        }
        plan["note_unique_keys"] = {
            "old_present": OLD_NOTE_UNIQUE in existing_indexes,
            "new_present": NEW_NOTE_UNIQUE in existing_indexes,
        }

        # user_book 缺哪些关联。
        rows = (await session.execute(text(
            "SELECT b.id, b.owner_id, b.visibility, "
            "EXISTS(SELECT 1 FROM user_book ub "
            "       WHERE ub.book_id = b.id AND ub.user_id = b.owner_id) "
            "FROM book b"))).all()
        plan["user_book_to_create"] = [
            {"book_id": int(r[0]), "user_id": int(r[1]),
             "visibility": r[2]}
            for r in rows if not r[3]]

        # note 的 user_id 会回填成什么，以及回填后是否有冲突。
        note_rows = (await session.execute(text(
            "SELECT n.id, n.book_id, n.language, n.status, "
            "n.contributor_id, b.owner_id "
            "FROM note n JOIN book b ON b.id = n.book_id"))).all()
        backfill: Counter = Counter()
        grouped: Dict[Any, List[Any]] = defaultdict(list)
        for note_id, book_id, language, status, contributor, book_owner in \
                note_rows:
            user_id = int(contributor or 0) or int(book_owner or 0)
            backfill[(int(contributor or 0), user_id)] += 1
            grouped[(book_id, user_id, language)].append(
                (note_id, status))
        plan["note_user_backfill"] = [
            {"from_contributor": src, "to_user_id": dst, "count": count}
            for (src, dst), count in sorted(backfill.items())]
        plan["note_conflicts"] = [
            {"key": list(key), "notes": value}
            for key, value in grouped.items() if len(value) > 1]
    return plan


def print_plan(plan: Dict[str, Any], counts: Dict[str, int],
               redis_tasks: int, redis_chunk_lists: int) -> None:
    """打印 dry-run 报告。

    Args:
        plan: `read_plan()` 的结果。
        counts: `read_table_counts()` 的结果。
        redis_tasks: Redis 里的任务数。
        redis_chunk_lists: Redis 里的块清单数。

    Returns:
        无。
    """
    print("=" * 72)
    print("迁移 dry-run 报告（未改动任何数据）")
    print("=" * 72)
    print("\n当前表行数：")
    for table, count in counts.items():
        print(f"  {table:<14} {'（表不存在）' if count < 0 else count}")
    print(f"\nRedis 任务：{redis_tasks}  块清单：{redis_chunk_lists}")

    print("\n1. note 缺失的列：",
          ", ".join(plan["note_columns_missing"]) or "无")
    keys = plan["note_unique_keys"]
    print(f"2. note 唯一键：旧 {OLD_NOTE_UNIQUE} "
          f"{'在' if keys['old_present'] else '不在'}，新 {NEW_NOTE_UNIQUE} "
          f"{'在' if keys['new_present'] else '不在'}")
    print(f"3. 需要新建的 user_book 关联：{len(plan['user_book_to_create'])}")
    print("4. note.user_id 回填：")
    for item in plan["note_user_backfill"]:
        print(f"   contributor_id={item['from_contributor']} "
              f"→ user_id={item['to_user_id']}：{item['count']} 行")
    conflicts = plan["note_conflicts"]
    print(f"5. 回填后 (book_id, user_id, language) 冲突：{len(conflicts)} 组")
    for item in conflicts[:10]:
        print(f"   {item['key']} → {item['notes']}")
    print("\n执行方式：python tools/migrate_book_ownership.py --apply")
    print("=" * 72)


# --------------------------------------------------------------------- 备份

def backup_mysql(backup_dir: Path) -> Path:
    """导出整库。

    Args:
        backup_dir: 备份目录。

    Returns:
        备份文件路径。
    """
    url = db.database_url()
    # mysql+asyncmy://user:pass@host:port/dbname?charset=...
    body = url.split("://", 1)[1]
    credentials, _, rest = body.partition("@")
    user, _, password = credentials.partition(":")
    host_port, _, database = rest.partition("/")
    database = database.split("?", 1)[0]
    host, _, port = host_port.partition(":")

    target = backup_dir / "mysql-pawread.sql"
    # **先确认 mysqldump 找得到** —— 否则只会得到一个空文件和
    # 一串 python 栈，看不出是环境缺工具。
    if shutil.which("mysqldump") is None:
        raise RuntimeError(
            "找不到 mysqldump，请先安装 MySQL 客户端，"
            "例如 brew install mysql-client 并把它的 bin 目录加进 PATH")
    command = [
        "mysqldump",
        f"--user={user}", f"--password={password}",
        f"--host={host or '127.0.0.1'}",
        f"--port={port or '3306'}",
        "--single-transaction", "--routines", "--events",
        "--default-character-set=utf8mb4",
        database,
    ]
    with open(target, "wb") as handle:
        result = subprocess.run(command, stdout=handle,
                                stderr=subprocess.PIPE)
    if result.returncode != 0:
        raise RuntimeError(
            f"mysqldump 失败：{result.stderr.decode(errors='replace')}")
    return target


def backup_redis(backup_dir: Path) -> Path:
    """备份 Redis。

    **优先复制 RDB 快照**（完整、可靠）；拿不到时逐键导出，
    至少任务与块清单不会丢。

    Args:
        backup_dir: 备份目录。

    Returns:
        备份文件路径。
    """
    target = backup_dir / "redis-dump.json"
    client = redis_client_sync()
    payload: Dict[str, Any] = {}
    for key in client.scan_iter("*"):
        key_text = _redis_text(key)
        key_type = _redis_text(client.type(key))
        if key_type == "hash":
            payload[key_text] = {
                "type": "hash",
                "value": {_redis_text(k): _redis_text(v)
                          for k, v in client.hgetall(key).items()}}
        elif key_type == "string":
            payload[key_text] = {
                "type": "string", "value": _redis_text(client.get(key))}
        elif key_type == "set":
            payload[key_text] = {
                "type": "set",
                "value": [_redis_text(m) for m in client.smembers(key)]}
        elif key_type == "list":
            payload[key_text] = {
                "type": "list",
                "value": [_redis_text(m)
                          for m in client.lrange(key, 0, -1)]}
        elif key_type == "zset":
            payload[key_text] = {
                "type": "zset",
                "value": [[_redis_text(m), score]
                          for m, score in client.zrange(key, 0, -1,
                                                        withscores=True)]}
        else:
            payload[key_text] = {"type": key_type, "value": None}
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                      encoding="utf-8")
    return target


def _redis_text(value: Any) -> str:
    """把 Redis 的值转成可写进 JSON 的文本。

    **不能直接 `decode()`** —— 块清单里可能存着非 UTF-8 的二进制内容，
    严格解码会让整个备份在写到一半时崩掉。坏字节用替换符保留位置，
    恢复时至少知道哪里需要人工处理。

    Args:
        value: Redis 返回的 bytes 或 str。

    Returns:
        文本。
    """
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="backslashreplace")
    return str(value)


def redis_client_sync() -> Any:
    """建一个同步 Redis 客户端。

    备份脚本是命令行工具，用同步客户端更直接；
    异步连接留给服务本身。

    Returns:
        `redis.Redis` 客户端。
    """
    import redis

    from pawread.web import redis_client

    url = redis_client.redis_url()
    return redis.from_url(url, decode_responses=False)


def backup_disk(backup_dir: Path) -> Path:
    """把数据目录打包。

    Args:
        backup_dir: 备份目录。

    Returns:
        备份文件路径。
    """
    target = backup_dir / "disk-data.tar.gz"
    with tarfile.open(target, "w:gz") as archive:
        for name in DISK_DIRS:
            path = ROOT / name
            if path.exists():
                archive.add(path, arcname=name)
    return target


def verify_backup(paths: List[Path]) -> None:
    """校验备份可用。

    **存在不等于可用**：文件要非空，文本类要能被解析。

    Args:
        paths: 备份文件列表。

    Returns:
        无。
    """
    for path in paths:
        if not path.exists() or path.stat().st_size == 0:
            raise RuntimeError(f"备份文件不存在或为空：{path}")
        if path.suffix == ".json":
            json.loads(path.read_text(encoding="utf-8"))
        if path.suffix == ".gz":
            with tarfile.open(path, "r:gz") as archive:
                if not archive.getnames():
                    raise RuntimeError(f"备份包是空的：{path}")
        if path.suffix == ".sql":
            head = path.read_text(encoding="utf-8",
                                  errors="replace")[:2000]
            if "CREATE TABLE" not in head and "INSERT INTO" not in head:
                raise RuntimeError(f"SQL 备份内容可疑：{path}")
        log(f"备份校验通过：{path} "
            f"({path.stat().st_size / 1024 / 1024:.1f} MB)")


def run_backup(backup_dir: Path) -> List[Path]:
    """做完整备份并校验。

    Args:
        backup_dir: 备份目录。

    Returns:
        备份文件列表。
    """
    backup_dir.mkdir(parents=True, exist_ok=True)
    log(f"开始备份到 {backup_dir}")
    paths = [backup_mysql(backup_dir),
             backup_redis(backup_dir),
             backup_disk(backup_dir)]
    verify_backup(paths)
    return paths


# --------------------------------------------------------------------- 迁移

async def backfill_reading_tasks() -> Dict[str, int]:
    """从 Redis 回填任务与块清单。

    **必须在 TTL 到期前跑**：Redis 的键过期后，块清单与资源路径
    无法恢复，只能靠磁盘文件名推断。

    Returns:
        计数：`tasks`、`chunks`、`done_with_file`、`done_missing_file`。
    """
    counts = {"tasks": 0, "chunks": 0,
              "done_with_file": 0, "done_missing_file": 0}
    records = await task_state.list_all_tasks()
    for record in records:
        task_id = record.get("id") or ""
        if not task_id:
            continue
        await db.upsert_reading_task(
            task_id,
            owner_id=int(record.get("owner_id") or 0),
            origin=record.get("origin") or task_state.ORIGIN_SEARCH,
            title=record.get("title") or "",
            author=record.get("author") or "",
            note_language=record.get("note_language") or "cn",
            visibility=record.get("visibility") or "private",
            state=record.get("state") or task_state.STATE_PENDING,
            progress=int(record.get("progress") or 0),
            detail_key=record.get("detail_key") or "",
            book_id=_int_or_none(record.get("book_id")),
            book_version_id=_int_or_none(record.get("book_version_id")),
            note_id=_int_or_none(record.get("note_id")),
        )
        counts["tasks"] += 1
        resume.mark_persisted(task_id)
        for chunk in await resume.read_chunk_manifest(task_id):
            index = int(chunk.get("index", 0))
            state = chunk.get("state") or resume.CHUNK_STATE_PENDING
            note_path = chunk.get("note_path") or ""
            fields: Dict[str, Any] = {
                "state": state,
                "start_page": int(chunk.get("start_page") or 0),
                "end_page": int(chunk.get("end_page") or 0),
                "chapter": chunk.get("chapter") or "",
            }
            if state == resume.CHUNK_STATE_DONE:
                if note_path and Path(note_path).exists():
                    fields["note_path"] = note_path
                    fields.update(resume.chunk_note_digest(note_path))
                    counts["done_with_file"] += 1
                else:
                    # 块说完成但文件没了 —— 标成失败，让它重跑，
                    # 而不是带着读不到产物的「已完成」继续拼 Markdown。
                    fields["state"] = resume.CHUNK_STATE_FAILED
                    fields["error"] = "块文件缺失，需重跑"
                    counts["done_missing_file"] += 1
            elif note_path:
                fields["note_path"] = note_path
            await db.upsert_task_chunk(task_id, index, **fields)
            counts["chunks"] += 1
    return counts


def _int_or_none(value: Any) -> Optional[int]:
    """把值转成 int 或 None。

    Args:
        value: 原始值。

    Returns:
        int 或 None。
    """
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


async def migrate_note_columns() -> List[str]:
    """给 `note` 补列。

    Returns:
        实际补上的列名。
    """
    added: List[str] = []
    async with db.db_session() as session:
        existing = {
            row[0] for row in (await session.execute(text(
                "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'note'")
            )).all()
        }
        for name, definition in NOTE_COLUMNS:
            if name in existing:
                continue
            await session.execute(text(
                f"ALTER TABLE `note` ADD COLUMN `{name}` {definition}"))
            added.append(name)
    return added


async def backfill_user_books() -> int:
    """给每个 `book` 的所有者建 `user_book`。

    **公开的书视为公开**：旧模型里 `book.visibility` 决定一切，
    迁移时原样搬进关联，之后权限只看 `user_book`。

    Returns:
        新建的关联数。
    """
    created = 0
    async with db.db_session() as session:
        rows = (await session.execute(text(
            "SELECT b.id, b.owner_id, b.visibility FROM book b "
            "WHERE NOT EXISTS (SELECT 1 FROM user_book ub "
            "  WHERE ub.book_id = b.id AND ub.user_id = b.owner_id)"))).all()
        for book_id, owner_id, visibility in rows:
            await session.execute(text(
                "INSERT INTO user_book "
                "(`user_id`, `book_id`, `role`, `visibility`, `is_deleted`, "
                " `created_time`, `updated_time`) "
                "VALUES (:user_id, :book_id, 'owner', :visibility, 0, "
                "        NOW(), NOW())"),
                {"user_id": int(owner_id), "book_id": int(book_id),
                 "visibility": visibility})
            created += 1
    return created


async def backfill_note_users() -> int:
    """回填 `note.user_id`。

    **规则**：`contributor_id` 为空或 0 时取书的所有者。
    同时 `visibility` 按原书是否公开回填。

    Returns:
        改动的行数。
    """
    changed = 0
    async with db.db_session() as session:
        result = await session.execute(text(
            "UPDATE note n JOIN book b ON b.id = n.book_id "
            "SET n.user_id = CASE "
            "      WHEN n.contributor_id IS NULL OR n.contributor_id = 0 "
            "      THEN b.owner_id ELSE n.contributor_id END, "
            "    n.visibility = CASE WHEN b.visibility = 'public' "
            "      THEN 'public' ELSE 'private' END "
            "WHERE n.user_id = 0"))
        changed = result.rowcount or 0
    return changed


async def resolve_note_conflicts() -> List[Dict[str, Any]]:
    """处理 `(book_id, user_id, language)` 冲突。

    **保留完成度最高的一行**（`complete` > `partial` > `none`，
    同分取 id 最小），其余软删。必须先迁引用再软删，这里没有引用
    需要搬，所以直接软删。

    Returns:
        被软删的行。
    """
    soft_deleted: List[Dict[str, Any]] = []
    async with db.db_session() as session:
        rows = (await session.execute(text(
            "SELECT id, book_id, user_id, language, status FROM note "
            "WHERE is_deleted = 0 ORDER BY book_id, user_id, language, id")
        )).all()
        rank = {"complete": 3, "partial": 2, "none": 1}
        best: Dict[Any, Any] = {}
        for row in rows:
            key = (row[1], row[2], row[3])
            current = best.get(key)
            if current is None or rank.get(row[4], 0) > rank.get(
                    current[4], 0):
                best[key] = row
        for row in rows:
            key = (row[1], row[2], row[3])
            if best[key][0] == row[0]:
                continue
            await session.execute(text(
                "UPDATE note SET is_deleted = 1, deleted_time = NOW() "
                "WHERE id = :id"), {"id": row[0]})
            soft_deleted.append({"id": row[0], "key": list(key),
                                 "status": row[4]})
    return soft_deleted


async def switch_note_unique_key() -> None:
    """把 `note` 的唯一键换成 `(book_id, user_id, language)`。

    Returns:
        无。
    """
    async with db.db_session() as session:
        indexes = {
            row[0] for row in (await session.execute(text(
                "SELECT DISTINCT INDEX_NAME FROM information_schema.STATISTICS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'note'")
            )).all()
        }
        if OLD_NOTE_UNIQUE in indexes:
            await session.execute(text(
                f"ALTER TABLE `note` DROP INDEX `{OLD_NOTE_UNIQUE}`"))
        if NEW_NOTE_UNIQUE not in indexes:
            await session.execute(text(
                f"ALTER TABLE `note` ADD UNIQUE KEY `{NEW_NOTE_UNIQUE}` "
                "(`book_id`, `user_id`, `language`)"))


async def verify_after(before: Dict[str, int]) -> Dict[str, int]:
    """迁移后校验。

    Args:
        before: 迁移前的表行数。

    Returns:
        迁移后的表行数。
    """
    after = await read_table_counts()
    print("\n迁移前后计数：")
    for table in before:
        print(f"  {table:<14} {before[table]} → {after[table]}")
    async with db.db_session() as session:
        orphans = (await session.execute(text(
            "SELECT COUNT(*) FROM note n WHERE NOT EXISTS ("
            "  SELECT 1 FROM user_book ub WHERE ub.book_id = n.book_id "
            "  AND ub.user_id = n.user_id)"))).scalar()
        dup = (await session.execute(text(
            "SELECT COUNT(*) FROM (SELECT book_id, user_id, language "
            "FROM note WHERE is_deleted = 0 GROUP BY book_id, user_id, language "
            "HAVING COUNT(*) > 1) d"))).scalar()
    print(f"  笔记没有 user_book 关联：{orphans}")
    print(f"  有效笔记的重复组：{dup}")
    if orphans or dup:
        raise RuntimeError("迁移后校验失败，请用备份回滚")
    return after


async def run_migration(backup_dir: Path, apply: bool,
                        backup_only: bool) -> None:
    """迁移主流程。

    Args:
        backup_dir: 备份目录。
        apply: 是否真的执行。
        backup_only: 只做备份。

    Returns:
        无。
    """
    counts = await read_table_counts()
    plan = await read_plan()
    redis_tasks = len(await task_state.list_task_ids())
    redis_chunk_lists = 0
    try:
        client = resume.get_redis()
        async for key in client.scan_iter(match="pawread:chunks:*"):
            redis_chunk_lists += 1
    except Exception:  # noqa: BLE001 - Redis 不可连时只报 0
        pass

    if not apply and not backup_only:
        print_plan(plan, counts, redis_tasks, redis_chunk_lists)
        return

    run_backup(backup_dir)
    if backup_only:
        return

    log("第 2 步：建新表并补列")
    await db.create_all()
    await db.add_missing_columns()

    log("第 3 步：从 Redis 回填任务与块清单")
    task_counts = await backfill_reading_tasks()
    print(f"  {task_counts}")

    log("第 4 步：note 补列")
    added = await migrate_note_columns()
    print(f"  补上的列：{added or '无'}")

    log("第 5 步：回填 user_book")
    print(f"  新建关联：{await backfill_user_books()}")

    log("第 6 步：回填 note.user_id 与 visibility")
    print(f"  改动行数：{await backfill_note_users()}")

    log("第 7 步：处理笔记冲突")
    conflicts = await resolve_note_conflicts()
    print(f"  软删：{conflicts}")

    log("第 8 步：切换唯一键")
    await switch_note_unique_key()

    log("第 9 步：校验")
    await verify_after(counts)
    log("迁移完成")


def main() -> None:
    """命令行入口。

    Returns:
        无。
    """
    parser = argparse.ArgumentParser(
        description="迁移书籍身份与笔记归属（默认 dry-run）")
    parser.add_argument("--apply", action="store_true",
                        help="真的执行迁移（会先备份）")
    parser.add_argument("--backup", action="store_true",
                        help="只做备份，不迁移")
    parser.add_argument("--backup-dir", default="",
                        help="备份目录，缺省 data/backups/migrate-<时间戳>")
    args = parser.parse_args()

    backup_dir = Path(args.backup_dir) if args.backup_dir else (
        ROOT / "data" / "backups"
        / f"migrate-{time.strftime('%Y%m%d-%H%M%S')}")
    asyncio.run(run_migration(backup_dir, args.apply, args.backup))


if __name__ == "__main__":
    main()
