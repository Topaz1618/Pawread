"""验证上传任务能从 `uploading` 走到 `pending`。

**这个脚本验证的是什么** —— 用户报告的现象：
卡片一直显示「Uploading the file」，进度 0%。

`submit_uploads` 建的任务状态是 `uploading`，只有
`attach_uploaded_file` 被调用后才会转成 `pending` 并入队。
前端分片上传完成后调 `/api/upload/complete`，由它触发 attach。

**运行**：

```bash
/Users/topaz/Projects/py311/bin/python tools/verify_upload_state_flow.py
```
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pawread.web import task_state  # noqa: E402
from pawread.web.jobs import JOB_RUNNER  # noqa: E402
from pawread.web.redis_client import close_redis  # noqa: E402


async def main() -> int:
    """跑一遍验证。

    Returns:
        退出码。0 表示通过，1 表示失败。
    """
    await close_redis()

    jobs = JOB_RUNNER.submit_uploads([{"filename": "验证书.pdf",
                                       "file_bytes": 1024}],
                                     owner_id=9999)
    if not jobs:
        print("建任务失败")
        return 1
    job = jobs[0]
    print(f"--- 建任务 {job.task_id}  状态 = {job.state}  (期望 uploading)")

    # 上传的文件要真的在磁盘上，否则 attach 会算不出字节数。
    temp_file = Path("/tmp/pawread-verify-upload.pdf")
    temp_file.write_bytes(b"x" * 1024)

    attached = await JOB_RUNNER.attach_uploaded_file(
        job.task_id, str(temp_file), 1024)
    print(f"--- attach_uploaded_file → {attached}  (期望 True)")
    print(f"    内存里的状态 = {JOB_RUNNER.get(job.task_id).state}  (期望 pending)")

    redis_state = (await task_state.read_task(job.task_id) or {}).get("state")
    print(f"    Redis 里的状态 = {redis_state}  (期望 pending)")

    temp_file.unlink(missing_ok=True)
    await task_state.delete_task(job.task_id)
    await close_redis()

    ok = (attached and redis_state == task_state.STATE_PENDING)
    print()
    print("验证结果：", "通过" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
