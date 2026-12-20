"""测试阶段：导出指定用户在 MySQL 与 Redis 的全部相关状态。

**只读**，不修改任何数据。用于重置前检查状态、重置后再检查一次做对比。

## MySQL

按用户 id 精确查询以下表：

| 表 | 匹配字段 |
|---|---|
| `user` | `id` |
| `note` | `user_id` |
| `book_favorite` | `user_id` |
| `user_book` | `user_id` |
| `user_usage` | `user_id` |
| `usage_log` | `user_id` |
| `reading_task` | `owner_id` 或 `submitted_by` |
| `task_chunk` | 上面任务的 `task_id` |
| `user_video` | `user_id` |
| `video_note` | `user_id` |
| `book` | `owner_id`（只统计，不列出全书） |

## Redis

| 内容 | key |
|---|---|
| token 余额 | `pawread:quota:user:tokens:{user_id}` |
| A/B 分组 | `pawread:welcome:ab:assignments` 中该访客的字段 |
| 领取凭证 | `pawread:welcome:claim:*` 中 `bound_user_id` 等于该用户，或传入 `--claim-id` 指定的那条 |

## 运行

```bash
python tools/inspect_test_user.py --user-id 10
python tools/inspect_test_user.py --user-id 10 --visitor-id <visitor_id>
python tools/inspect_test_user.py --user-id 10 --claim-id <claim_id>
python tools/inspect_test_user.py --user-id 10 --json > before.json
```

加 `--json` 输出纯 JSON，便于保存为 `before.json` / `after.json` 后对比。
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
from sqlalchemy import or_, select  # noqa: E402

#: 单表最多列出的行数，避免输出过大；总数始终完整统计。
ROW_LIMIT = 50


def _row(model) -> Dict[str, Any]:
    """把 ORM 行转成可序列化字典。"""
    return model.to_dict() if hasattr(model, "to_dict") else {
        column.name: getattr(model, column.name)
        for column in model.__table__.columns
    }


async def collect_mysql(user_id: int) -> Dict[str, Any]:
    """只读收集该用户在 MySQL 中的数据。"""
    result: Dict[str, Any] = {}
    async with db.db_session() as session:
        user = (await session.execute(
            select(User).where(User.id == user_id))).scalars().first()
        result["user"] = _row(user) if user else None

        for name, model, column in (
            ("note", Note, Note.user_id),
            ("book_favorite", BookFavorite, BookFavorite.user_id),
            ("user_book", UserBook, UserBook.user_id),
            ("user_usage", UserUsage, UserUsage.user_id),
            ("usage_log", UsageLog, UsageLog.user_id),
            ("user_video", UserVideo, UserVideo.user_id),
            ("video_note", VideoNote, VideoNote.user_id),
        ):
            rows = (await session.execute(
                select(model).where(column == user_id).limit(ROW_LIMIT)
            )).scalars().all()
            total = (await session.execute(
                select(model.id).where(column == user_id))).all() \
                if hasattr(model, "id") else rows
            result[name] = {"count": len(total), "rows": [_row(r) for r in rows]}

        tasks = (await session.execute(
            select(ReadingTask).where(or_(
                ReadingTask.owner_id == user_id,
                ReadingTask.submitted_by == user_id,
            )).limit(ROW_LIMIT))).scalars().all()
        task_ids: List[str] = [t.task_id for t in tasks]
        chunks = []
        if task_ids:
            chunks = (await session.execute(
                select(TaskChunk).where(TaskChunk.task_id.in_(task_ids))
                .limit(ROW_LIMIT))).scalars().all()
        result["reading_task"] = {
            "count": len(tasks), "rows": [_row(t) for t in tasks]}
        result["task_chunk"] = {
            "count": len(chunks), "rows": [_row(c) for c in chunks]}

        owned = (await session.execute(
            select(Book.id).where(Book.owner_id == user_id))).all()
        result["book_owned"] = {"count": len(owned), "ids": [r[0] for r in owned]}
    return result


async def collect_redis(user_id: int, visitor_id: str,
                        claim_id: str) -> Dict[str, Any]:
    """只读收集该用户在 Redis 中的数据。"""
    client = get_redis()
    result: Dict[str, Any] = {
        "quota": {"key": user_key(user_id),
                  "value": await client.get(user_key(user_id))},
    }
    if visitor_id:
        result["assignment"] = {
            "key": "pawread:welcome:ab:assignments",
            "field": visitor_id,
            "value": await client.hget(
                "pawread:welcome:ab:assignments", visitor_id),
        }
    claims: List[Dict[str, Any]] = []
    all_claims: List[Dict[str, Any]] = []
    if claim_id:
        key = CLAIM_KEY_PREFIX + claim_id
        claims.append({"key": key, "data": await client.hgetall(key)})
    else:
        # 扫描全部领取凭证：既列出生成的 all_claims，也挑出绑定该用户的。
        async for key in client.scan_iter(match=CLAIM_KEY_PREFIX + "*", count=200):
            data = await client.hgetall(key)
            entry = {"key": key, "claim_id": key[len(CLAIM_KEY_PREFIX):],
                     "bound_user_id": data.get("bound_user_id", ""),
                     "status": data.get("status", "")}
            all_claims.append(entry)
            if str(data.get("bound_user_id") or "") == str(user_id):
                claims.append({"key": key, "data": data})
    result["claims"] = claims
    result["all_claims"] = all_claims
    return result


def _dump(value: Any, as_json: bool) -> str:
    """序列化输出，default=str 处理时间等不可直接序列化的值。"""
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user-id", type=int, required=True)
    parser.add_argument("--visitor-id", default="")
    parser.add_argument("--claim-id", default="")
    parser.add_argument("--json", action="store_true",
                        help="只输出纯 JSON，便于保存后对比")
    args = parser.parse_args()

    snapshot = {
        "user_id": args.user_id,
        "mysql": await collect_mysql(args.user_id),
        "redis": await collect_redis(args.user_id, args.visitor_id,
                                     args.claim_id),
    }
    if args.json:
        print(_dump(snapshot, True))
        return
    print("=== MySQL ===")
    print(_dump(snapshot["mysql"], False))
    print("\n=== Redis ===")
    print(_dump(snapshot["redis"], False))


if __name__ == "__main__":
    asyncio.run(main())
