"""测试阶段：还原指定用户的测试状态。

**只操作显式指定的用户和它自己的数据**，绝不做批量删除或批量更新。
每张表都按 `WHERE 主键 = 指定 id` 逐条删除，删完后逐表核对剩余行数。

默认只预览，不改任何东西；加 `--apply` 才执行。

## 会清理什么

### MySQL（按用户 id 精确匹配）

| 表 | 匹配字段 | 说明 |
|---|---|---|
| `note` | `user_id` | 该用户的笔记 |
| `book_favorite` | `user_id` | 该用户的收藏 |
| `user_book` | `user_id` | 该用户的书籍归属 |
| `user_usage` | `user_id` | 该用户的用量 |
| `usage_log` | `user_id` | 该用户的用量流水 |
| `reading_task` | `owner_id`（可选含 `submitted_by`） | 该用户发起的任务 |
| `task_chunk` | 通过上面任务 id 逐条删除 | 任务的切块 |
| `video_note` / `user_video` | `user_id` | 视频笔记与归属 |
| `user` | `id` | 用户本身（可选，默认不删） |

`book` 与 `book_version` 默认不动：它们可能被其他用户共享。
需要时用 `--delete-owned-books` 显式开启，且只删 `owner_id = 用户` 的行。

### Redis（按 key）

| 用途 | key |
|---|---|
| 用户 token 余额 | `pawread:quota:user:tokens:{user_id}` |
| 访客 A/B 分组 | `pawread:welcome:ab:assignments` 里的 `{visitor_id}` 字段 |
| 领取凭证（按 claim_id） | `pawread:welcome:claim:{claim_id}` |

## 运行示例

```bash
# 1. 先看会删什么（不动数据）
python tools/reset_test_user.py --user-id 10

# 2. 清用户 10 的额度与业务数据（保留 user 行）
python tools/reset_test_user.py --user-id 10 --apply --clear-quota

# 3. 清某条领取凭证
python tools/reset_test_user.py --user-id 10 --apply --claim-id <claim_id>

# 4. 连同 user 行一起删（彻底还原成未注册）
python tools/reset_test_user.py --user-id 10 --apply --delete-user
```
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pawread.web import db  # noqa: E402
from pawread.web.orm import (  # noqa: E402
    Book, BookFavorite, Note, ReadingTask, TaskChunk, UsageLog, User,
    UserBook, UserUsage, UserVideo, VideoNote,
)
from pawread.web.quota import user_key  # noqa: E402
from pawread.web.redis_client import get_redis  # noqa: E402
from pawread.web.welcome import CLAIM_KEY_PREFIX  # noqa: E402
from sqlalchemy import delete, func, select  # noqa: E402


async def _count(session, model, column, value: int) -> int:
    """统计某表中匹配指定值的行数（只读）。"""
    return int((await session.execute(
        select(func.count()).select_from(model).where(column == value)
    )).scalar() or 0)


async def plan_user_data(user_id: int) -> Dict[str, int]:
    """只读统计指定用户在各表的行数。"""
    async with db.db_session() as session:
        task_ids = [row[0] for row in (await session.execute(
            select(ReadingTask.task_id).where(ReadingTask.owner_id == user_id)
        )).all()]
        chunk_count = 0
        if task_ids:
            chunk_count = int((await session.execute(
                select(func.count()).select_from(TaskChunk)
                .where(TaskChunk.task_id.in_(task_ids))
            )).scalar() or 0)
        return {
            "user": await _count(session, User, User.id, user_id),
            "note": await _count(session, Note, Note.user_id, user_id),
            "book_favorite": await _count(
                session, BookFavorite, BookFavorite.user_id, user_id),
            "user_book": await _count(
                session, UserBook, UserBook.user_id, user_id),
            "user_usage": await _count(
                session, UserUsage, UserUsage.user_id, user_id),
            "usage_log": await _count(
                session, UsageLog, UsageLog.user_id, user_id),
            "reading_task": len(task_ids),
            "task_chunk": chunk_count,
            "user_video": await _count(
                session, UserVideo, UserVideo.user_id, user_id),
            "video_note": await _count(
                session, VideoNote, VideoNote.user_id, user_id),
            "book_owned": await _count(session, Book, Book.owner_id, user_id),
        }


async def apply_user_data(args: argparse.Namespace) -> Dict[str, int]:
    """按用户 id 逐条删除数据，返回每张表实际删除的行数。

    全部是 `WHERE 字段 = 指定 id` 的单条件删除，没有批量更新。
    """
    user_id = args.user_id
    deleted: Dict[str, int] = {}
    async with db.db_session() as session:
        task_ids = [row[0] for row in (await session.execute(
            select(ReadingTask.task_id).where(ReadingTask.owner_id == user_id)
        )).all()]
        if task_ids:
            result = await session.execute(
                delete(TaskChunk).where(TaskChunk.task_id.in_(task_ids)))
            deleted["task_chunk"] = result.rowcount or 0
        for name, model, column in (
            ("reading_task", ReadingTask, ReadingTask.owner_id),
            ("note", Note, Note.user_id),
            ("book_favorite", BookFavorite, BookFavorite.user_id),
            ("user_book", UserBook, UserBook.user_id),
            ("user_usage", UserUsage, UserUsage.user_id),
            ("usage_log", UsageLog, UsageLog.user_id),
            ("user_video", UserVideo, UserVideo.user_id),
            ("video_note", VideoNote, VideoNote.user_id),
        ):
            result = await session.execute(delete(model).where(column == user_id))
            deleted[name] = result.rowcount or 0
        if args.delete_owned_books:
            result = await session.execute(
                delete(Book).where(Book.owner_id == user_id))
            deleted["book_owned"] = result.rowcount or 0
        if args.delete_user:
            result = await session.execute(delete(User).where(User.id == user_id))
            deleted["user"] = result.rowcount or 0
        await session.commit()
    return deleted


async def plan_redis(args: argparse.Namespace) -> Dict[str, Any]:
    """只读查看与本次操作相关的 Redis 值。"""
    client = get_redis()
    plan: Dict[str, Any] = {}
    balance = await client.get(user_key(args.user_id))
    plan["quota_key"] = user_key(args.user_id)
    plan["quota_value"] = balance
    if args.visitor_id:
        plan["assignment"] = await client.hget(
            "pawread:welcome:ab:assignments", args.visitor_id)
    if args.claim_id:
        plan["claim_key"] = CLAIM_KEY_PREFIX + args.claim_id
        plan["claim"] = await client.hgetall(plan["claim_key"])
    return plan


async def apply_redis(args: argparse.Namespace) -> Dict[str, Any]:
    """只删除显式指定的单个 key 或字段。"""
    client = get_redis()
    done: Dict[str, Any] = {}
    if args.clear_quota:
        done["quota_deleted"] = await client.delete(user_key(args.user_id))
    if args.visitor_id:
        done["assignment_deleted"] = await client.hdel(
            "pawread:welcome:ab:assignments", args.visitor_id)
    if args.claim_id:
        done["claim_deleted"] = await client.delete(
            CLAIM_KEY_PREFIX + args.claim_id)
    return done


def _print(title: str, value: Any) -> None:
    print(f"\n{title}")
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user-id", type=int, required=True)
    parser.add_argument("--visitor-id", default="")
    parser.add_argument("--claim-id", default="")
    parser.add_argument("--clear-quota", action="store_true")
    parser.add_argument("--delete-owned-books", action="store_true")
    parser.add_argument("--delete-user", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    _print("MySQL 当前行数（只读）", await plan_user_data(args.user_id))
    _print("Redis 当前值（只读）", await plan_redis(args))
    if not args.apply:
        print("\n预览模式：未修改任何数据。确认后加 --apply 执行。")
        return

    _print("MySQL 已删除行数", await apply_user_data(args))
    _print("Redis 已删除", await apply_redis(args))
    _print("MySQL 删除后剩余（应为 0）", await plan_user_data(args.user_id))


if __name__ == "__main__":
    asyncio.run(main())
