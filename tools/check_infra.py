"""验证异步数据库层与 Redis 客户端能连上真实服务。

不是单元测试 —— 是一次性连通性检查。
运行：`/Users/Topaz/Projects/py311/bin/python tools/check_infra.py`
"""

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pawread.web import db, redis_client  # noqa: E402


async def main() -> int:
    """依次检查 MySQL 与 Redis。

    Returns:
        全部通过返回 0，有失败返回 1。
    """
    failures = 0

    print("=== MySQL ===")
    print(f"URL: {db.database_url()}")
    if await db.ping():
        print("  连通 OK")
    else:
        print("  连通 失败")
        failures += 1

    try:
        await db.create_all()
        print("  建表 OK")
    except Exception as exc:
        print(f"  建表 失败: {type(exc).__name__}: {exc}")
        failures += 1

    # 读回来看看表结构对不对
    try:
        async with db.db_session() as session:
            from sqlalchemy import text
            rows = await session.execute(text("SHOW TABLES"))
            tables = [r[0] for r in rows]
        print(f"  表: {tables}")
        for name in ("user", "book", "task"):
            if name not in tables:
                print(f"  缺表 {name}")
                failures += 1
    except Exception as exc:
        print(f"  列表失败: {type(exc).__name__}: {exc}")
        failures += 1

    print("=== Redis ===")
    print(f"URL: {redis_client.redis_url()}")
    if await redis_client.ping():
        print("  连通 OK")
    else:
        print("  连通 失败")
        failures += 1

    try:
        await redis_client.write_task_state("check-task", {
            "task_id": "check-task", "state": "pending", "progress": 0,
        })
        await redis_client.write_task_progress("check-task", 42)
        state = await redis_client.read_task_state("check-task")
        progress = await redis_client.read_task_progress("check-task")
        print(f"  写读状态 OK: state={state.get('state')} progress={progress}")
        if progress != 42:
            print("  进度值不对")
            failures += 1
        await redis_client.delete_task_state("check-task")
    except Exception as exc:
        print(f"  读写失败: {type(exc).__name__}: {exc}")
        failures += 1

    await redis_client.close_redis()
    print("=== 结果 ===")
    print("全部通过" if not failures else f"{failures} 项失败")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
