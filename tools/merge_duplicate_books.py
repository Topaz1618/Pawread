"""把被拆开的重复 `book` 行合并成一部作品，并把归属搬进 `user_book`。

**问题** —— 旧的书名归一规则保留了下划线、删掉了连字符，于是
`The Art of Strategy` 与 `The_Art_of_Strategy` 归一结果不同，
同一部作品在 `book` 表里被建成两条记录。表现：

- 书库列表里同一本书出现两次；
- 阅读页的版本下拉只显示其中一条 book 的笔记，另一条整条消失。

**旧版脚本的做法是错的** —— 它直接删掉多余 `book` 行。`book` 表里
唯一能表达归属的字段就是 `owner_id`，删掉那行等于让那个用户失去这本书。
正确做法是把每个原所有者写进 `user_book`，一行一个人：

- 同一部作品合并成一条 `book` 行；
- 原来每个拥有这本书的用户（含公共库 `user_id = 0`）各得到一条
  `user_book` 记录，保留他自己的可见性与历史时间；
- 谁也没丢书，谁的处置也互不影响。

**合并规则** —— 每组里保留「持有版本」的那条 book（都持有或都不持有时
取 id 最小的），把其余行上的版本、笔记改指过来，再把归属搬进
`user_book`，最后才删掉多余的空壳 `book` 行。磁盘文件完全不动。

**运行方式**：

```bash
# 只看报告，不改任何东西
python tools/merge_duplicate_books.py

# 先导出备份再执行
python tools/merge_duplicate_books.py --apply \
    --backup-dir data/backups/books-$(date +%Y%m%d-%H%M%S)
```

**这是破坏性操作** —— `--apply` 会删除多余 `book` 行，并改动
`book` 表上的索引。脚本在执行前会把受影响的整行数据写成 JSON 备份，
执行后逐项校验：每组只剩一条 book、每个原所有者都有一条 `user_book`、
所有笔记都指向保留行。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List

# 允许从仓库根目录直接运行。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pawread.web import db, pipeline  # noqa: E402
from pawread.web.orm import Book, BookVersion, Note, UserBook  # noqa: E402
from sqlalchemy import select, text  # noqa: E402


async def collect_groups() -> List[Dict[str, Any]]:
    """按现行归一规则找出所有被拆开的书。

    Returns:
        每项含 `key`、`keep`（保留的 book 行）、`merge`（要删的行）、
        `owners`（要写进 `user_book` 的归属）、`notes` 与 `versions`
        （需要改指的行）的字典列表。
    """
    async with db.db_session() as session:
        books = [
            row.to_dict()
            for row in (await session.execute(
                select(Book).order_by(Book.id))).scalars().all()
        ]

    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for book in books:
        key = pipeline.normalize_title(book.get("title") or "")
        grouped[key].append(book)

    groups: List[Dict[str, Any]] = []
    for key, rows in sorted(grouped.items()):
        if len(rows) < 2:
            continue

        # 保留行 = 持有版本的优先；都持有时取 id 最小的。
        enriched = []
        for book in rows:
            versions = await db.list_book_versions(book["id"])
            notes = await db.list_notes_for_book(book["id"])
            links = await db.list_book_user_books(book["id"],
                                                  include_deleted=True)
            enriched.append({"book": book, "versions": versions,
                             "notes": notes, "links": links})

        enriched.sort(key=lambda item: (
            0 if item["versions"] else 1,
            int(item["book"]["id"]),
        ))
        keep = enriched[0]
        merge_items = enriched[1:]

        movable_notes = []
        movable_versions = []
        for item in merge_items:
            for note in item["notes"]:
                movable_notes.append({"note": note,
                                      "from_book": item["book"]["id"]})
            for version in item["versions"]:
                movable_versions.append({"version": version,
                                         "from_book": item["book"]["id"]})

        groups.append({
            "key": key,
            "keep": keep["book"],
            "keep_versions": [v["id"] for v in keep["versions"]],
            "keep_links": keep["links"],
            "merge": [item["book"] for item in merge_items],
            "merge_items": merge_items,
            "notes": movable_notes,
            "versions": movable_versions,
            "owners": collect_owners(key, enriched,
                                     keep_book_id=int(keep["book"]["id"])),
        })
    return groups


def collect_owners(key: str, enriched: List[Dict[str, Any]],
                   keep_book_id: int) -> List[Dict[str, Any]]:
    """汇总这一组里所有的归属，作为要写进 `user_book` 的行。

    **归属有三个来源，一个都不能漏**：

    1. 已有的 `user_book` 行（脚本重跑时）；
    2. `book.owner_id` —— 旧实现里表达归属的那一列；
    3. 同名组里多个 book 行各自的 `owner_id`。

    可见性取 `book.visibility`（旧实现的公开/私密标记）。
    同一个人出现多次时保留最早的时间，可见性取「公开优先」——
    他公开过就仍然是公开，不因为另一条记录是私密就收回。

    **`role` 只有一个人是 `creator`** —— 合并后只剩一条 `book` 行，
    它的建立者才是 `creator`；其余人都是「后来关联进来的」`owner`。
    给所有人都标 `creator` 会让「谁建立了这条记录」失去意义。

    Args:
        key: 归一后的书名。
        enriched: 组内每本书的 `book` / `versions` / `notes` / `links`。
        keep_book_id: 合并后保留的书籍 id。

    Returns:
        每项含 `user_id`、`role`、`visibility`、`created_time`。
    """
    owners: Dict[int, Dict[str, Any]] = {}

    def add(user_id: int, role: str, visibility: str,
            created_time: Any = None) -> None:
        user_id = int(user_id or 0)
        current = owners.get(user_id)
        if current is None:
            owners[user_id] = {
                "user_id": user_id,
                "role": role,
                "visibility": visibility or "private",
                "created_time": created_time or None,
            }
            return
        if role == "creator":
            current["role"] = "creator"
        if (visibility or "private") == "public":
            current["visibility"] = "public"
        if created_time and not current["created_time"]:
            current["created_time"] = created_time

    for item in enriched:
        book = item["book"]
        book_owner = int(book.get("owner_id") or 0)
        visibility = book.get("visibility") or "private"
        # 只有保留行的建立者算 creator，其余人算 owner。
        book_role = ("creator" if int(book["id"]) == keep_book_id
                     else "owner")
        add(book_owner, book_role, visibility, book.get("created_time"))
        # 旧实现里 `owner_id = 0` 就是公共库 —— 任何人都能看的那条。
        if book_owner == 0:
            add(0, book_role, "public", book.get("created_time"))
        for link in item["links"]:
            add(int(link["user_id"]), link.get("role") or "owner",
                link.get("visibility") or visibility,
                link.get("created_time"))

    # 公共库那条永远是公开的 —— 它是「系统收录」而不是某个人的私藏。
    if 0 in owners:
        owners[0]["visibility"] = "public"
    return list(owners.values())


def describe(groups: List[Dict[str, Any]]) -> None:
    """把合并计划打印成可复核的文本。

    Args:
        groups: `collect_groups` 的结果。

    Returns:
        无。
    """
    total_notes = sum(len(g["notes"]) for g in groups)
    total_versions = sum(len(g["versions"]) for g in groups)
    total_owners = sum(len(g["owners"]) for g in groups)
    total_merge = sum(len(g["merge"]) for g in groups)
    print(f"重复组 {len(groups)} 组，待删 book 行 {total_merge} 行，"
          f"待改指 note {total_notes} 条、version {total_versions} 条，"
          f"待写 user_book {total_owners} 行\n")
    for g in groups:
        keep = g["keep"]
        print(f"== {g['key']}")
        print(f"   保留 book {keep['id']}  creator={keep['owner_id']} "
              f"title={keep['title']!r} 版本={g['keep_versions']}")
        for book in g["merge"]:
            print(f"   删除 book {book['id']}  creator={book['owner_id']} "
                  f"title={book['title']!r}")
        print("   书架条目（user_book）：")
        for owner in g["owners"]:
            print(f"      user {owner['user_id']}  role={owner['role']} "
                  f"visibility={owner['visibility']}")
        for item in g["versions"]:
            print(f"      version {item['version']['id']} "
                  f"book {item['from_book']} -> {keep['id']}")
        for item in g["notes"]:
            note = item["note"]
            print(f"      note {note['id']}  book {item['from_book']} -> "
                  f"{keep['id']}  lang={note['language']} "
                  f"version={note['book_version_id']} status={note['status']}")
        print()


def export_backup(groups: List[Dict[str, Any]], backup_dir: Path) -> Path:
    """把受影响的整行数据写成 JSON，供需要时手工恢复。

    Args:
        groups: `collect_groups` 的结果。
        backup_dir: 备份目录。

    Returns:
        备份文件路径。
    """
    backup_dir.mkdir(parents=True, exist_ok=True)
    payload = []
    for g in groups:
        payload.append({
            "key": g["key"],
            "keep": g["keep"],
            "delete": g["merge"],
            "owners": g["owners"],
            "notes": [item["note"] for item in g["notes"]],
            "versions": [item["version"] for item in g["versions"]],
        })
    target = backup_dir / "duplicate_books.json"
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                      encoding="utf-8")
    return target


async def apply(groups: List[Dict[str, Any]]) -> None:
    """执行合并。

    **做四件事**，顺序不能换：

    1. 把多余 `book` 行上的版本与笔记改指到保留行；
    2. 为组内每个原所有者写一条 `user_book` 记录（保留可见性与时间）；
    3. 把保留行的 `normalized_title` 校正成现行规则的值；
    4. 删除多余 `book` 行。

    **为什么要先写关联再删行** —— 关联写失败了还能重跑，
    行删了归属就再也找不回来了。

    Args:
        groups: `collect_groups` 的结果。

    Returns:
        无。
    """
    async with db.db_session() as session:
        for g in groups:
            keep_id = int(g["keep"]["id"])
            merge_ids = [int(book["id"]) for book in g["merge"]]

            # 1) 版本与笔记改指。
            for item in g["versions"]:
                row = (await session.execute(
                    select(BookVersion).where(
                        BookVersion.id == int(item["version"]["id"])))
                ).scalars().first()
                if row is not None:
                    row.book_id = keep_id

            for item in g["notes"]:
                note_id = int(item["note"]["id"])
                row = (await session.execute(
                    select(Note).where(Note.id == note_id))).scalars().first()
                if row is None:
                    continue
                row.book_id = keep_id

            # 2) 归属搬进 user_book。
            for owner in g["owners"]:
                await session.flush()
                await _upsert_link(session, owner, keep_id)

            # 3) 校正保留行的归一键。
            keep_row = (await session.execute(
                select(Book).where(Book.id == keep_id))).scalars().first()
            if keep_row is not None:
                keep_row.normalized_title = g["key"]

            # 4) 删除多余行 —— 先 flush，避免同一 owner 下
            #    旧键与新键在唯一索引上短暂冲突。
            await session.flush()
            for book_id in merge_ids:
                row = (await session.execute(
                    select(Book).where(Book.id == book_id))).scalars().first()
                if row is not None:
                    await session.delete(row)
            await session.flush()
        await session.commit()


async def _upsert_link(session, owner: Dict[str, Any], book_id: int) -> None:
    """写入或更新一条 `user_book`。

    Args:
        session: 数据库会话。
        owner: `collect_owners` 的条目。
        book_id: 合并后保留的书籍 id。

    Returns:
        无。
    """
    row = await session.execute(
        select(UserBook).where(
            UserBook.user_id == int(owner["user_id"]),
            UserBook.book_id == book_id,
        ).limit(1))
    record = row.scalars().first()
    if record is None:
        record = UserBook(
            user_id=int(owner["user_id"]),
            book_id=book_id,
            role=owner.get("role") or "owner",
            visibility=owner.get("visibility") or "private",
            is_deleted=0,
        )
        if owner.get("created_time"):
            record.created_time = owner["created_time"]
        session.add(record)
    else:
        record.visibility = owner.get("visibility") or record.visibility
        if owner.get("role") == "creator":
            record.role = "creator"


async def ensure_unique_title_index() -> List[str]:
    """把 `book` 的唯一键改成「归一标题全局唯一」。

    **为什么必须改** —— 旧唯一键是 `(owner_id, normalized_title)`，
    它允许两个人各建一条同名记录，正是这次重复书的根源。
    改成只对 `normalized_title` 唯一之后，一部作品在库层面
    就只可能有一行。

    **必须在合并之后执行** —— 还有重复行时加唯一索引会失败。

    Returns:
        实际执行的 DDL 语句列表；已经改过时返回空列表。
    """
    executed: List[str] = []
    async with db.db_session() as session:
        rows = (await session.execute(text(
            "SELECT INDEX_NAME, NON_UNIQUE, GROUP_CONCAT(COLUMN_NAME "
            "ORDER BY SEQ_IN_INDEX) AS cols "
            "FROM information_schema.STATISTICS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'book' "
            "GROUP BY INDEX_NAME, NON_UNIQUE"))).all()
        indexes = {row[0]: (int(row[1]), row[2]) for row in rows}

        if "idx_book_normalized_title" not in indexes:
            await session.execute(text(
                "ALTER TABLE `book` "
                "ADD UNIQUE KEY `idx_book_normalized_title` "
                "(`normalized_title`)"))
            executed.append("ADD UNIQUE KEY idx_book_normalized_title")

        for name in ("owner_title", "idx_visibility_title"):
            if name in indexes:
                await session.execute(text(
                    f"ALTER TABLE `book` DROP INDEX `{name}`"))
                executed.append(f"DROP INDEX {name}")

        await session.commit()
    return executed


async def verify(groups: List[Dict[str, Any]]) -> bool:
    """执行后核对：每组只剩一条 book，归属与笔记都指向它。

    Args:
        groups: 执行前的合并计划。

    Returns:
        全部符合预期返回 True。
    """
    ok = True
    for g in groups:
        keep_id = int(g["keep"]["id"])
        remaining = await db.list_books_by_title(pipeline.title_keys(g["key"]))
        ids = sorted(int(r["id"]) for r in remaining)
        if ids != [keep_id]:
            print(f"   ✗ {g['key']}: 剩余 book {ids}，期望 [{keep_id}]")
            ok = False
            continue

        book = remaining[0]
        if book.get("normalized_title") != g["key"]:
            print(f"   ✗ {g['key']}: 归一键仍是 "
                  f"{book.get('normalized_title')!r}")
            ok = False
            continue

        # 每个原所有者都要有一条关联，一条都不能少。
        links = await db.list_book_user_books(keep_id)
        link_users = sorted(int(link["user_id"]) for link in links)
        expected_users = sorted(int(owner["user_id"]) for owner in g["owners"])
        if link_users != expected_users:
            print(f"   ✗ {g['key']}: user_book 覆盖 {link_users}，"
                  f"期望 {expected_users}")
            ok = False
            continue

        notes = await db.list_notes_for_book(keep_id)
        wrong = [n["id"] for n in notes
                 if int(n.get("book_id") or 0) != keep_id]
        versions = await db.list_book_versions(keep_id)
        langs = sorted({n["language"] for n in notes})
        if wrong:
            print(f"   ✗ {g['key']}: note {wrong} 仍指向别的 book")
            ok = False
        else:
            print(f"   ✓ {g['key']}: book {keep_id}，"
                  f"书架条目 {len(links)} 条（{link_users}），"
                  f"版本 {len(versions)} 条，笔记 {len(notes)} 条，"
                  f"语言 {langs}")
    return ok


async def main() -> int:
    """入口。

    Returns:
        进程退出码。
    """
    parser = argparse.ArgumentParser(
        description="合并被拆开的重复 book 行（默认只读）")
    parser.add_argument("--apply", action="store_true",
                        help="真正执行合并。不加时只打印计划。")
    parser.add_argument("--backup-dir", default="",
                        help="把受影响的整行数据导出到这个目录")
    args = parser.parse_args()

    groups = await collect_groups()
    if not groups:
        print("没有发现重复的 book 行。")
        if args.apply:
            executed = await ensure_unique_title_index()
            for statement in executed:
                print(f"   已执行 {statement}")
        return 0

    describe(groups)

    if args.backup_dir:
        path = export_backup(groups, Path(args.backup_dir))
        size = path.stat().st_size
        print(f"备份已写入 {path}（{size} 字节）\n")

    if not args.apply:
        print("只读模式 —— 未修改任何数据。确认无误后加 --apply 执行。")
        return 0

    if not args.backup_dir:
        print("拒绝执行：--apply 必须同时给 --backup-dir，先留一份可恢复的数据。")
        return 2

    print("开始合并……")
    await apply(groups)
    print("\n调整唯一键：")
    for statement in await ensure_unique_title_index():
        print(f"   已执行 {statement}")
    print("\n执行后核对：")
    ok = await verify(groups)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
