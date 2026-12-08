"""验证块进度回调能真正把进度写进 Redis。

**这个脚本验证的是什么** —— 用户报告的现象：
前端进度条卡在 0%，任务在后台正常推进。

根因是 `jobs.report_progress` 里 `task_state.set_state` 的位置参数
错位，百分比被当成 detail、说明文字被当成 progress，
`int("正在处理第 21/140 块")` 抛 ValueError 后回落到 0。

**运行**：

```bash
/Users/topaz/Projects/py311/bin/python tools/verify_progress_write.py
```
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pawread.web import task_state  # noqa: E402
from pawread.web.redis_client import close_redis, get_redis  # noqa: E402

TASK_ID = "task-verify-progress-write"


async def main() -> int:
    """跑一遍验证。

    Returns:
        退出码。0 表示通过，1 表示失败。
    """
    await close_redis()
    try:
        await get_redis().ping()
    except Exception as exc:  # noqa: BLE001
        print(f"Redis 不可连：{exc}")
        return 1

    await task_state.write_task(TASK_ID, {"owner_id": 1, "title": "验证书"})

    # ★ 复刻 jobs.report_progress 的旧写法。
    percent = 27
    detail = "正在处理第 21/140 块"
    print(f"--- 旧写法 set_state(task_id, STATE_NOTING, {percent}, {detail!r})")
    await task_state.set_state(TASK_ID, task_state.STATE_NOTING,
                               percent, detail)
    old_progress = await task_state.read_progress(TASK_ID)
    print(f"    读回来的 progress = {old_progress}  (期望 0 —— 这就是 bug)")

    # ★ 新写法。
    print(f"--- 新写法 set_state(task_id, STATE_NOTING, detail=..., progress={percent})")
    await task_state.set_state(TASK_ID, task_state.STATE_NOTING,
                               detail=detail, progress=percent)
    new_progress = await task_state.read_progress(TASK_ID)
    new_detail = (await task_state.read_task(TASK_ID)).get("detail")
    print(f"    读回来的 progress = {new_progress}  (期望 {percent})")
    print(f"    读回来的 detail   = {new_detail!r}")

    await task_state.delete_task(TASK_ID)
    await close_redis()

    ok = old_progress == 0 and new_progress == percent
    print()
    print("验证结果：", "通过" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
