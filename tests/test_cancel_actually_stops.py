"""真中止的测试。

**测什么**：
中止一个正在跑模型调用的任务时，在飞的那几个调用**真的被打断**
（`CancelledError` 抛出），而不是跑完才停。

**为什么单独测这个** —— 之前的中止只写 Redis 标记，
worker 在**下一块开始前**才看标记。在飞的那 8 个模型调用
照样会跑完（每个 4 到 10 秒），用户点完中止还要等十几秒
卡片才停下来。

**测哪个库**：不碰数据库；Redis 用真实 Redis，键名带测试前缀。

运行：

```bash
python3 -m pytest tests/test_cancel_actually_stops.py -v
```
"""

import asyncio
import os
import shutil
import unittest
import uuid
from unittest import mock

from pawread import llm_tasks
from pawread.extract import TextChunk
from pawread.reader import ChunkNote, read_chunks_resumable
from pawread.web import resume, task_state
from pawread.web.redis_client import close_redis, get_redis


class SlowClient:
    """会睡很久的假客户端。

    **模拟真实的慢模型** —— 每次调用等 30 秒，
    中止时应该立刻被 `CancelledError` 打断。
    """

    def __init__(self):
        """初始化。

        Returns:
            无。
        """
        self.started = []
        self.cancelled = 0

    async def complete_async(self, prompt, task_id="", **kwargs):
        """睡 30 秒后返回。

        Args:
            prompt: 提示词。
            task_id: 任务 id。
            **kwargs: 其他参数。

        Returns:
            `(文本, None)` 二元组。

        Raises:
            asyncio.CancelledError: 被中止打断时抛出。
        """
        self.started.append(task_id)
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        return "正文", None

    def summary(self):
        """用量汇总。

        Returns:
            用量字典。
        """
        return {"pool": {"total_tokens": 0}}


class CancelStopsInflightTest(unittest.IsolatedAsyncioTestCase):
    """在飞的模型调用被真中止打断。"""

    async def asyncSetUp(self):
        """准备环境。

        Returns:
            无。
        """
        await close_redis()
        try:
            await get_redis().ping()
        except Exception as exc:  # noqa: BLE001 - Redis 不可连就跳过
            self.skipTest(f"Redis 不可连：{exc}")
        llm_tasks.clear_all()
        self.task_id = f"test-stop-{uuid.uuid4().hex[:8]}"
        self.chunks = [
            TextChunk(index=i, text="正文内容" * 100, start_page=i + 1,
                      end_page=i + 2, chapter=f"第 {i + 1} 章")
            for i in range(6)
        ]
        self._chunks_env = os.environ.get("PAWREAD_CHUNKS")
        os.environ["PAWREAD_CHUNKS"] = "4"

    async def asyncTearDown(self):
        """清理。

        Returns:
            无。
        """
        await task_state.delete_task(self.task_id)
        await resume.clear_chunk_manifest(self.task_id)
        shutil.rmtree(resume.note_dir(self.task_id), ignore_errors=True)
        llm_tasks.clear_all()
        if self._chunks_env is None:
            os.environ.pop("PAWREAD_CHUNKS", None)
        else:
            os.environ["PAWREAD_CHUNKS"] = self._chunks_env
        await close_redis()

    async def test_cancel_breaks_inflight_llm_calls(self):
        """中止后，在飞的模型调用被 `CancelledError` 打断。

        **这是「真停」的核心断言** —— 不是等它跑完，
        而是立刻打断。
        """
        await resume.write_chunk_manifest(self.task_id, self.chunks)
        client = SlowClient()

        # ★ 跑块循环，但不 await 它 ——
        # ★ 要在它跑着的时候从外面发起中止。
        runner = asyncio.create_task(read_chunks_resumable(
            client, "测试书", self.chunks, self.task_id))

        # 等调用真的发出去了。
        for _ in range(100):
            if client.started:
                break
            await asyncio.sleep(0.05)
        self.assertTrue(client.started, "模型调用没有启动")
        self.assertGreaterEqual(llm_tasks.in_flight(self.task_id), 1)

        # ★ 中止 —— 这一步要打断在飞的调用。
        cancelled = llm_tasks.cancel_all(self.task_id)
        self.assertGreaterEqual(cancelled, 1)

        # ★ 给取消一点时间传下去。
        await asyncio.sleep(0.5)
        self.assertGreaterEqual(client.cancelled, 1,
                                "在飞的模型调用没有被 CancelledError 打断")

        # ★ 块循环要能正常收尾，不能把取消抛到调用方。
        notes = await asyncio.wait_for(runner, timeout=10)
        self.assertEqual(len(notes), 0)

    async def test_registry_empties_after_cancel(self):
        """中止之后登记表要清空。

        **不清理的后果** —— 之后 `cancel_all` 会去取消
        一个已完成的 Task，计数也会不准。
        """
        await resume.write_chunk_manifest(self.task_id, self.chunks)
        client = SlowClient()

        runner = asyncio.create_task(read_chunks_resumable(
            client, "测试书", self.chunks, self.task_id))
        for _ in range(100):
            if client.started:
                break
            await asyncio.sleep(0.05)

        llm_tasks.cancel_all(self.task_id)
        await asyncio.wait_for(runner, timeout=10)

        # ★ 等 worker 把 finally 里的注销跑完。
        for _ in range(100):
            if llm_tasks.in_flight(self.task_id) == 0:
                break
            await asyncio.sleep(0.05)
        self.assertEqual(llm_tasks.in_flight(self.task_id), 0)

    async def test_cancel_does_not_touch_other_tasks(self):
        """中止一个任务不能连带停掉另一个任务的调用。

        **按 `task_id` 分组就是这个用途** ——
        别的书还在正常跑，不能被连带停掉。
        """
        other_id = f"test-other-{uuid.uuid4().hex[:8]}"
        try:
            await resume.write_chunk_manifest(self.task_id, self.chunks)

            client = SlowClient()
            runner = asyncio.create_task(read_chunks_resumable(
                client, "测试书", self.chunks, self.task_id))
            for _ in range(100):
                if client.started:
                    break
                await asyncio.sleep(0.05)

            # ★ 假装另一个任务有一个在飞的调用 ——
            # ★ 直接在登记表里放一个占位 Task。
            placeholder = asyncio.create_task(asyncio.sleep(30))
            llm_tasks.register(other_id, placeholder)
            try:
                llm_tasks.cancel_all(self.task_id)
                await asyncio.sleep(0.2)
                # ★ 另一个任务的调用不该被动到。
                self.assertFalse(placeholder.done())
            finally:
                placeholder.cancel()
                llm_tasks.clear(other_id)
                await asyncio.wait_for(runner, timeout=10)
        finally:
            await task_state.delete_task(other_id)
            await resume.clear_chunk_manifest(other_id)


class LLMTasksRegistryTest(unittest.IsolatedAsyncioTestCase):
    """登记表本身的行为。"""

    async def asyncSetUp(self):
        """清空登记表。

        Returns:
            无。
        """
        llm_tasks.clear_all()

    async def asyncTearDown(self):
        """清空登记表。

        Returns:
            无。
        """
        llm_tasks.clear_all()

    async def test_register_and_count(self):
        """登记之后能数出来。

        Returns:
            无。
        """
        task = asyncio.create_task(asyncio.sleep(10))
        try:
            llm_tasks.register("t1", task)
            self.assertEqual(llm_tasks.in_flight("t1"), 1)
        finally:
            task.cancel()

    async def test_unregister_removes(self):
        """注销之后数不到。

        Returns:
            无。
        """
        task = asyncio.create_task(asyncio.sleep(10))
        try:
            llm_tasks.register("t1", task)
            llm_tasks.unregister("t1", task)
            self.assertEqual(llm_tasks.in_flight("t1"), 0)
        finally:
            task.cancel()

    async def test_cancel_all_returns_count(self):
        """取消返回被取消的 Task 数。

        Returns:
            无。
        """
        tasks = [asyncio.create_task(asyncio.sleep(10)) for _ in range(3)]
        try:
            for task in tasks:
                llm_tasks.register("t1", task)
            count = llm_tasks.cancel_all("t1")
            self.assertEqual(count, 3)
            await asyncio.sleep(0.1)
            self.assertTrue(all(task.cancelled() for task in tasks))
        finally:
            for task in tasks:
                task.cancel()

    async def test_cancel_all_on_empty_returns_zero(self):
        """没有登记时返回 0，不报错。

        Returns:
            无。
        """
        self.assertEqual(llm_tasks.cancel_all("not-exist"), 0)

    async def test_clear_removes_bucket(self):
        """清掉之后数不到。

        Returns:
            无。
        """
        task = asyncio.create_task(asyncio.sleep(10))
        try:
            llm_tasks.register("t1", task)
            llm_tasks.clear("t1")
            self.assertEqual(llm_tasks.in_flight("t1"), 0)
        finally:
            task.cancel()

    async def test_empty_task_id_is_ignored(self):
        """空任务 id 不登记。

        Returns:
            无。
        """
        task = asyncio.create_task(asyncio.sleep(10))
        try:
            llm_tasks.register("", task)
            self.assertEqual(llm_tasks.in_flight(""), 0)
        finally:
            task.cancel()


if __name__ == "__main__":
    unittest.main()
