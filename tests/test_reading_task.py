"""任务持久化与启动对账的测试。

**测什么**：
- `reading_task` / `task_chunk` 的读写：upsert 只覆盖传入字段，软删只置位。
- 启动对账：MySQL 里的中间态任务恢复成 `interrupted`，不会自动重跑。
- 块对账：`task_chunk` 说 `done` 但磁盘文件不在时，改回 `failed`。

**测哪个库**：MySQL 的 `pawread_test` 库。
MySQL 不可连时整组跳过。

运行：

```bash
python3 -m pytest tests/test_reading_task.py -v
```
"""

from unittest import mock

from pawread.web import db, resume, task_state
from pawread.web.jobs import JobRunner

from tests.test_db import AsyncTestCase


class ReadingTaskPersistenceTest(AsyncTestCase):
    """任务行的读写与软删。"""

    async def test_upsert_creates_then_patches_fields(self):
        """首次插入，再次调用只覆盖传入的字段。"""
        created = await db.upsert_reading_task(
            "task-persist-1", owner_id=7, title="测试书", state="pending",
            note_language="cn")
        self.assertEqual(created["owner_id"], 7)
        self.assertEqual(created["state"], "pending")

        patched = await db.upsert_reading_task(
            "task-persist-1", state="noting", progress=40)
        self.assertEqual(patched["state"], "noting")
        self.assertEqual(patched["progress"], 40)
        # 没传的字段保持原值。
        self.assertEqual(patched["title"], "测试书")
        self.assertEqual(patched["owner_id"], 7)

    async def test_note_depth_defaults_to_key(self):
        """旧任务没有详细程度时按 key 处理。"""
        created = await db.upsert_reading_task("task-persist-depth", owner_id=1)
        self.assertEqual(created["note_depth"], "key")

    async def test_note_depth_persists(self):
        """Full notes 的详细程度随任务落库。"""
        created = await db.upsert_reading_task(
            "task-persist-depth-full", owner_id=1, note_depth="full")
        self.assertEqual(created["note_depth"], "full")
        fetched = await db.fetch_reading_task("task-persist-depth-full")
        self.assertEqual(fetched["note_depth"], "full")

    async def test_exists_and_fetch(self):
        """查得到、查不到两种结果都要对。"""
        self.assertFalse(await db.reading_task_exists("task-persist-none"))
        await db.upsert_reading_task("task-persist-2", owner_id=1)
        self.assertTrue(await db.reading_task_exists("task-persist-2"))
        self.assertIsNotNone(await db.fetch_reading_task("task-persist-2"))

    async def test_soft_delete_keeps_row(self):
        """软删只置 `is_deleted`，行还在。"""
        await db.upsert_reading_task("task-persist-3", owner_id=1)
        deleted = await db.soft_delete_reading_task("task-persist-3")
        self.assertEqual(deleted["is_deleted"], 1)
        self.assertIsNotNone(await db.fetch_reading_task("task-persist-3"))

    async def test_unfinished_list_excludes_terminal_and_deleted(self):
        """对账只该看到未终结、未删除的任务。"""
        await db.upsert_reading_task("task-persist-run", owner_id=1,
                                     state="noting")
        await db.upsert_reading_task("task-persist-done", owner_id=1,
                                     state="noted")
        await db.upsert_reading_task("task-persist-del", owner_id=1,
                                     state="noting")
        await db.soft_delete_reading_task("task-persist-del")

        unfinished = {row["task_id"]
                      for row in await db.list_unfinished_reading_tasks()}
        self.assertIn("task-persist-run", unfinished)
        self.assertNotIn("task-persist-done", unfinished)
        self.assertNotIn("task-persist-del", unfinished)

    async def test_chunk_upsert_and_count(self):
        """块记录可写可查，完成的块数只算终态。"""
        await db.upsert_reading_task("task-persist-4", owner_id=1)
        await db.upsert_task_chunk("task-persist-4", 0, state="done")
        await db.upsert_task_chunk("task-persist-4", 1, state="pending")
        await db.upsert_task_chunk("task-persist-4", 2, state="skipped")

        rows = await db.list_task_chunks("task-persist-4")
        self.assertEqual([row["chunk_index"] for row in rows], [0, 1, 2])
        self.assertEqual(
            await db.count_finished_task_chunks("task-persist-4"), 2)


class StartupReconcileTest(AsyncTestCase):
    """启动对账：MySQL 为准，Redis 补齐。"""

    async def _clear_jobs(self):
        """清掉测试写进 Redis 的任务键。

        **不用 `delete_task`**：它要多开一个 Redis 连接，
        在测试收尾的事件循环里会出问题。这里直接删键。

        Returns:
            无。
        """
        from pawread.web.redis_client import get_redis
        try:
            await get_redis().delete(task_state.task_key("task-reconcile-run"))
        except Exception:  # noqa: BLE001 - Redis 不可连就跳过
            pass

    async def test_unfinished_task_becomes_interrupted(self):
        """中间态任务恢复成 `interrupted`，且不自动入队。"""
        await db.upsert_reading_task(
            "task-reconcile-run", owner_id=3, title="处理到一半的书",
            state="noting", progress=40)
        self.addAsyncCleanup(self._clear_jobs)

        queue = JobRunner()
        with mock.patch.object(task_state, "list_all_tasks",
                               mock.AsyncMock(return_value=[])):
            restored = await queue.restore_from_redis()

        self.assertGreaterEqual(restored, 1)
        job = queue.get("task-reconcile-run")
        self.assertIsNotNone(job)
        self.assertEqual(job.state, task_state.STATE_INTERRUPTED)
        self.assertEqual(job.progress, 40)
        # 不自动重跑 —— 队列里不该有它。
        self.assertNotIn("task-reconcile-run", list(queue._queue._queue))
        # MySQL 里的状态也更新了。
        row = await db.fetch_reading_task("task-reconcile-run")
        self.assertEqual(row["state"], task_state.STATE_INTERRUPTED)

    async def test_paused_task_stays_paused(self):
        """用户暂停的任务保持 `paused`，不被当成重启打断。"""
        await db.upsert_reading_task(
            "task-reconcile-run", owner_id=3, title="用户暂停的书",
            state="paused", progress=30)
        self.addAsyncCleanup(self._clear_jobs)

        queue = JobRunner()
        with mock.patch.object(task_state, "list_all_tasks",
                               mock.AsyncMock(return_value=[])):
            await queue.restore_from_redis()

        job = queue.get("task-reconcile-run")
        self.assertIsNotNone(job)
        self.assertEqual(job.state, task_state.STATE_PAUSED)

    async def test_missing_chunk_file_is_marked_failed(self):
        """块记录说 done，但文件不在时改回 failed。"""
        await db.upsert_reading_task("task-reconcile-run", owner_id=3)
        await db.upsert_task_chunk(
            "task-reconcile-run", 0, state="done",
            note_path="/nonexistent/chunk-0000.json", note_bytes=10)
        from pawread.web import resume as resume_module
        resume_module.mark_persisted("task-reconcile-run")
        self.addCleanup(resume_module.unmark_persisted, "task-reconcile-run")

        queue = JobRunner()
        counts = await queue._reconcile_chunks("task-reconcile-run")
        self.assertEqual(counts["missing"], 1)
        rows = await db.list_task_chunks("task-reconcile-run")
        self.assertEqual(rows[0]["state"], resume.CHUNK_STATE_FAILED)
