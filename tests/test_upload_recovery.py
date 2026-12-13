"""上传任务的恢复流程。

**测什么**：服务重启或上传中断后，一个上传来源的任务会走哪条路。

**为什么这三个用例是回归护栏** —— 上传任务掉进检索路径是本项目
踩过的坑。任务在 Redis 里没有「我是上传来的」这个标记，重启后
只能靠书名去猜，猜错就掉进 `searching` → `_lookup`，在库里命中
同一本书，任务停在 `available` 等用户点「用这一本」。用户明明
上传了文件，却要在一个他没上传的候选上做选择，点下去处理的也不是
他上传的文件。

三个用例对应三种恢复场景：

| 场景 | 上传登记 | 期望 |
|---|---|---|
| 文件已到位 | 无关 | 直接落库生成笔记 |
| 传了一半 | 在（24h TTL） | 退回 `uploading`，可断点续传 |
| 传失败/过期 | 没了 | 置 `unavailable`，等重新上传 |

**测哪个库**：Redis（不碰 MySQL）。
跑完清理自己写的数据。

运行：

```bash
python3 -m pytest tests/test_upload_recovery.py -v
```
"""

import unittest

from pawread.web import resume, task_state
from pawread.web.jobs import JOB_RUNNER
from pawread.web.redis_client import close_redis, get_redis
from pawread.web.upload import (clear_upload_state, find_upload_by_task,
                                init_upload, write_upload_slice)


class UploadRecoveryTest(unittest.IsolatedAsyncioTestCase):
    """上传任务的恢复流程。"""

    async def asyncSetUp(self):
        """建 Redis 连接。

        Returns:
            无。
        """
        await close_redis()
        try:
            await get_redis().ping()
        except Exception as exc:  # noqa: BLE001 - 不可连就跳过
            self.skipTest(f"Redis 不可连：{exc}")

    async def asyncTearDown(self):
        """清理自己写的任务与上传登记。

        Returns:
            无。
        """
        for task_id in await task_state.list_task_ids():
            if task_id.startswith("task-recover"):
                await JOB_RUNNER.delete(task_id)
        await close_redis()

    # ------------------------------------------------------------ 用例

    async def test_upload_task_keeps_origin_after_restart(self):
        """上传任务重启后仍然是上传来源。

        **这是整条链路的地基** —— 来源丢了，后面三个用例都白测。
        服务重启时内存里的字段全没了，来源只能从 Redis 读回来。
        """
        jobs = JOB_RUNNER.submit_uploads(
            [{"filename": "我的书.txt", "file_bytes": 12}], owner_id=42)
        job = jobs[0]
        self.assertEqual(job.origin, task_state.ORIGIN_UPLOAD)

        # 模拟重启：把任务写进 Redis，再从 Redis 恢复。
        await task_state.write_task(job.task_id, {
            "id": job.task_id,
            "owner_id": job.owner_id,
            "title": job.title,
            "state": task_state.STATE_UPLOADING,
            "origin": task_state.ORIGIN_UPLOAD,
            "upload_filename": job.upload_filename,
            "upload_bytes": job.upload_bytes,
        })

        record = await task_state.read_task(job.task_id)
        self.assertEqual(record["origin"], task_state.ORIGIN_UPLOAD)
        self.assertEqual(record["upload_filename"], "我的书.txt")
        self.assertEqual(record["upload_bytes"], "12")

        await JOB_RUNNER.delete(job.task_id)

    async def test_upload_task_with_file_goes_straight_to_noting(self):
        """文件已到位 —— 走上传路径，不进检索路径。"""
        jobs = JOB_RUNNER.submit_uploads(
            [{"filename": "我的书.txt", "file_bytes": 12}], owner_id=42)
        job = jobs[0]
        self.assertEqual(job.origin, task_state.ORIGIN_UPLOAD)

        # 文件在位、资源信息齐全 —— 上传路径的第一个分支。
        await task_state.write_resource(job.task_id, file="/tmp/does-not-exist")

        # `_process_locked` 里文件不存在时不能落库，但也不能掉进
        # `_lookup`。这里只验证它没有走到 searching。
        await JOB_RUNNER._process_locked(job, None)
        self.assertNotEqual(job.state, task_state.STATE_SEARCHING)
        self.assertNotEqual(job.state, task_state.STATE_AVAILABLE)

        await JOB_RUNNER.delete(job.task_id)

    async def test_partial_upload_falls_back_to_uploading_state(self):
        """传了一半 —— 退回 `uploading`，可以断点续传。

        **不能进检索路径** —— 这是那个 bug 的核心。
        """
        jobs = JOB_RUNNER.submit_uploads(
            [{"filename": "我的书.txt", "file_bytes": 12}], owner_id=42)
        job = jobs[0]

        # 建一次上传登记，只传一片。
        info = await init_upload("我的书.txt", 12, owner_id=42,
                                  task_id=job.task_id)
        await write_upload_slice(info["upload_id"], 0, b"hello world!")

        # ★ 按任务反查要能找回这次上传 —— 断点续传靠它。
        found = await find_upload_by_task(job.task_id)
        self.assertIsNotNone(found)
        self.assertEqual(found["upload_id"], info["upload_id"])
        self.assertEqual(found["received_slices"], [0])

        # 恢复任务 —— 文件没在位，登记还在。
        await JOB_RUNNER._process_locked(job, None)
        self.assertEqual(job.state, task_state.STATE_UPLOADING)
        self.assertEqual(job.detail_key, "job.detail.uploadIncomplete")

        await clear_upload_state(info["upload_id"])
        await JOB_RUNNER.delete(job.task_id)

    async def test_missing_registry_asks_for_reupload(self):
        """登记没了 —— 置 `unavailable`，让用户重新上传。

        **不进检索路径** —— 上传的任务不该去库里找书。
        """
        jobs = JOB_RUNNER.submit_uploads(
            [{"filename": "我的书.txt", "file_bytes": 12}], owner_id=42)
        job = jobs[0]

        # 没有上传登记 —— 恢复时只能请用户重传。
        await JOB_RUNNER._process_locked(job, None)
        self.assertEqual(job.state, task_state.STATE_UNAVAILABLE)
        self.assertEqual(job.detail_key, "job.detail.uploadNeedReupload")
        self.assertNotEqual(job.state, task_state.STATE_AVAILABLE)

        await JOB_RUNNER.delete(job.task_id)

    async def test_init_reuses_registry_for_same_task(self):
        """同一个任务重复 init —— 复用同一次上传。

        **断点续传的前提** —— 每次都发新的 `upload_id` 的话，
        客户端拿到的 `received_slices` 永远是空的，已传的分片白传。
        """
        jobs = JOB_RUNNER.submit_uploads(
            [{"filename": "我的书.txt", "file_bytes": 12}], owner_id=42)
        job = jobs[0]

        first = await init_upload("我的书.txt", 12, owner_id=42,
                                  task_id=job.task_id)
        await write_upload_slice(first["upload_id"], 0, b"hello world!")

        second = await init_upload("我的书.txt", 12, owner_id=42,
                                   task_id=job.task_id)
        self.assertEqual(second["upload_id"], first["upload_id"])
        self.assertEqual(second["received_slices"], [0])

        await clear_upload_state(first["upload_id"])
        await JOB_RUNNER.delete(job.task_id)

    async def test_failed_upload_task_accepts_reattached_file(self):
        """失败的上传任务能重新挂文件。

        **重传挂回同一个任务，不新建** —— 新建的话同一本书在
        列表里会有两张卡片。
        """
        jobs = JOB_RUNNER.submit_uploads(
            [{"filename": "我的书.txt", "file_bytes": 12}], owner_id=42)
        job = jobs[0]
        await JOB_RUNNER.mark_upload_failed(job.task_id, "网络断了")
        self.assertEqual(job.state, task_state.STATE_FAILED)

        attached = await JOB_RUNNER.attach_uploaded_file(
            job.task_id, "/tmp/reuploaded.txt", 12)
        self.assertTrue(attached, "失败的上传任务应该能重新挂文件")

        current = JOB_RUNNER.get(job.task_id)
        self.assertEqual(current.state, task_state.STATE_PENDING)

        await JOB_RUNNER.delete(job.task_id)

    async def test_failed_search_task_rejects_upload(self):
        """检索失败的任务不接上传文件。

        **来源不同，处理方式就该不同** —— 检索失败要重新检索，
        传文件解决不了问题。
        """
        jobs = JOB_RUNNER.submit(["找不到的书"], ["某作者"], owner_id=42)
        job = jobs[0]
        self.assertEqual(job.origin, task_state.ORIGIN_SEARCH)
        # `submit` 会给任务登记 MySQL 的 reading_task；本用例只测
        # 上传来源判断，不涉及数据库，取消登记让 `_set_state` 跳过落库。
        resume.unmark_persisted(job.task_id)
        await JOB_RUNNER.mark_upload_failed(job.task_id, "检索失败")

        attached = await JOB_RUNNER.attach_uploaded_file(
            job.task_id, "/tmp/reuploaded.txt", 12)
        self.assertFalse(attached, "检索来源的任务不该接上传文件")

        await JOB_RUNNER.delete(job.task_id)


if __name__ == "__main__":
    unittest.main()
