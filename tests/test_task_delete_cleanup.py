"""删任务的清理彻底性 + 同书多语言的任务隔离。

**测什么** —— 三个具体缺陷的回归护栏：

| 缺陷 | 现象 | 对应用例 |
|---|---|---|
| 删任务漏删阶段进度键 | 任务卡片删了，进度条还挂着 | `test_delete_task_removes_stage_progress_keys` |
| 删完又把任务广播出去 | 前端 `upsert()` 把卡片加回来 | `test_delete_does_not_broadcast_deleted_task` |
| 阅读页按 `book_id` 找任务 | 中文任务被旧的英文任务顶掉 | `test_find_task_prefers_matching_language` |

**为什么第一个和第二个要一起测** —— 只删 Redis 键不够：
`JobRunner.delete` 原本在删完之后还会 `self._send_job_message(job)`，
把那条任务推给 WebSocket 客户端。前端 `upsert()` 收到就重新塞回
列表，卡片又出现了，还带着删之前的进度。Redis 干净、界面不干净，
这就是「中止的任务删除也不能正常删除，而且还有进度」的确切成因。

**测哪个库**：Redis（不碰 MySQL）。
跑完清理自己写的数据。

运行：

```bash
python3 -m pytest tests/test_task_delete_cleanup.py -v
```
"""

import unittest

from pawread.web import task_state
from pawread.web.jobs import JOB_RUNNER
from pawread.web.redis_client import (close_redis, get_redis,
                                       stage1_progress_key,
                                       stage2_progress_key, task_key,
                                       task_progress_key)
from pawread.web.upload import clear_task_upload_index, init_upload


class TaskDeleteCleanupTest(unittest.IsolatedAsyncioTestCase):
    """删任务的清理彻底性。"""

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
        """清理自己写的任务。

        Returns:
            无。
        """
        for task_id in await task_state.list_task_ids():
            if task_id.startswith("task-del"):
                await JOB_RUNNER.delete(task_id)
        await close_redis()

    # ------------------------------------------------------------ 用例

    async def test_delete_task_removes_stage_progress_keys(self):
        """删任务 —— 阶段一、阶段二的进度键都要没。

        **两个阶段各有自己的键** —— `stage1_progress_key` 与
        `stage2_progress_key`。只删任务 HASH 与总进度键的话，
        那两条进度条的数据还留在 Redis 里。
        """
        task_id = "task-del-stage-progress"
        client = get_redis()

        await client.set(stage1_progress_key(task_id), "70")
        await client.set(stage2_progress_key(task_id), "35")
        await client.set(task_progress_key(task_id), "35")
        await task_state.write_task(task_id, {
            "id": task_id, "owner_id": 42, "title": "测试书",
        })

        await task_state.delete_task(task_id)

        # ★ 三个进度键都要没 ——
        # ★ 留着的话，卡片上的进度条还显示着删之前的数字。
        self.assertEqual(await client.exists(stage1_progress_key(task_id)), 0)
        self.assertEqual(await client.exists(stage2_progress_key(task_id)), 0)
        self.assertEqual(await client.exists(task_progress_key(task_id)), 0)
        self.assertEqual(await client.exists(task_key(task_id)), 0)

    async def test_delete_does_not_broadcast_deleted_task(self):
        """删任务 —— 不要再把这条任务推出去。

        **推了的话卡片会回来** —— 前端 `upsert()` 收到推送就
        把它重新塞回任务列表，用户看到「删了又出现」。
        """
        task_id = "task-del-no-broadcast"
        broadcasts = []

        original = JOB_RUNNER._send_job_message

        def record(job):
            """记录被广播出去的任务。

            Args:
                job: 被推送的任务。

            Returns:
                无。
            """
            broadcasts.append(job.task_id)

        JOB_RUNNER._send_job_message = record
        try:
            await task_state.write_task(task_id, {
                "id": task_id, "owner_id": 42, "title": "测试书",
            })
            await JOB_RUNNER.delete(task_id)
        finally:
            JOB_RUNNER._send_job_message = original

        self.assertNotIn(task_id, broadcasts)

    async def test_delete_clears_upload_index(self):
        """删任务 —— 上传反查索引也要清。

        **索引留着会接错文件** —— `pawread:upload:task:{id}`
        指向那次上传登记。不清的话下次同名任务 `init` 会拿到
        旧的 `upload_id`，分片续传接到上一个任务的残留分片上。
        """
        task_id = "task-del-upload-index"
        info = await init_upload("测试书.pdf", 100, owner_id=42,
                                  task_id=task_id)

        await clear_task_upload_index(task_id)

        client = get_redis()
        self.assertEqual(
            await client.exists(f"pawread:upload:task:{task_id}"), 0)
        # 上传登记本身不该被这次清理动到。
        self.assertEqual(await client.exists(f"pawread:upload:{info['upload_id']}"), 1)

    async def test_find_task_prefers_matching_language(self):
        """同书多语言 —— 按语言找任务，不被别的语言顶掉。

        **这是「新建的中文任务没有进度」的成因** —— 阅读页
        按 `book_id` 找任务、��最近创建的那个，于是旧的英文任务
        把刚建的中文任务顶掉了，页面显示的是旧任务的进度。
        """
        book_id = 9001
        older = "task-del-lang-old-en"
        newer = "task-del-lang-new-zh"

        await task_state.write_task(older, {
            "id": older, "owner_id": 42, "book_id": book_id,
            "note_language": "en", "state": task_state.STATE_NOTING,
            "created_time": 1000,
        })
        await task_state.write_task(newer, {
            "id": newer, "owner_id": 42, "book_id": book_id,
            "note_language": "zh", "state": task_state.STATE_NOTING,
            "created_time": 2000,
        })

        # ★ 给语言就只找那种语言的 ——
        found = await task_state.find_task_by_book_id(book_id, "zh")
        self.assertIsNotNone(found)
        self.assertEqual(found["id"], newer)

        found_en = await task_state.find_task_by_book_id(book_id, "en")
        self.assertIsNotNone(found_en)
        self.assertEqual(found_en["id"], older)

        # 不给语言 —— 退回按创建时间取最新。
        found_any = await task_state.find_task_by_book_id(book_id)
        self.assertIsNotNone(found_any)
        self.assertEqual(found_any["id"], newer)


if __name__ == "__main__":
    unittest.main()
