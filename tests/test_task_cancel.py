"""任务中止、恢复、删除的测试。

**测什么**：
- `request_cancel()` / `is_cancelled()` / `clear_cancel()` 三个中止标记函数。
- `JobRunner.cancel()` 把任务置为 `cancelled`，并写中止标记。
- `JobRunner.resume()` 清中止标记、重新入队。
- `JobRunner.delete()` 清 Redis 键与磁盘上的块笔记。
- `read_chunks_resumable()` 看到中止标记就停下，已完成的块不丢。
- 中止后恢复，已完成的块不会重跑（不重复调 LLM）。

**测哪个库**：本机 Redis（用真实 Redis，但键名带测试前缀，跑完清理）。

运行：

```bash
python3 -m pytest tests/test_task_cancel.py -v
```
"""

import asyncio
import os
import shutil
import unittest
import uuid
from unittest import mock

from pawread.extract import TextChunk
from pawread.reader import ChunkNote, read_chunks_resumable
from pawread.web import resume, task_state
from pawread.web.redis_client import close_redis, get_redis
from pawread.web.task_state import STATE_INTERRUPTED, STATE_PAUSED, STATE_PENDING


class CancelFlagTest(unittest.IsolatedAsyncioTestCase):
    """中止标记的读写。"""

    async def asyncSetUp(self):
        """准备环境。"""
        await close_redis()
        try:
            await get_redis().ping()
        except Exception as exc:  # noqa: BLE001 - Redis 不可连就跳过
            self.skipTest(f"Redis 不可连：{exc}")
        self.task_id = f"test-cancel-{uuid.uuid4().hex[:8]}"

    async def asyncTearDown(self):
        """清理。"""
        await task_state.delete_task(self.task_id)
        await close_redis()

    async def test_flag_not_set_by_default(self):
        """默认没有中止标记。"""
        self.assertFalse(await task_state.is_cancelled(self.task_id))

    async def test_request_then_detect(self):
        """请求中止后能查到。"""
        self.assertTrue(await task_state.request_cancel(self.task_id))
        self.assertTrue(await task_state.is_cancelled(self.task_id))

    async def test_clear_removes_flag(self):
        """清掉标记后查不到 —— 恢复任务前必须做这一步。"""
        await task_state.request_cancel(self.task_id)
        await task_state.clear_cancel(self.task_id)
        self.assertFalse(await task_state.is_cancelled(self.task_id))

    async def test_delete_task_removes_flag(self):
        """删任务会把中止标记一起清掉。"""
        await task_state.request_cancel(self.task_id)
        await task_state.delete_task(self.task_id)
        self.assertFalse(await task_state.is_cancelled(self.task_id))

    async def test_paused_state_is_known(self):
        """`paused` 是合法状态，且可以继续。"""
        self.assertIn(STATE_PAUSED, task_state.ALL_STATES)
        self.assertIn(STATE_PAUSED, task_state.RESUMABLE_FROM)
        self.assertIn(STATE_INTERRUPTED, task_state.RESUMABLE_FROM)


class FakeLLMClient:
    """假客户端。

    记录每次调用 —— 用来验证恢复时不会重跑已完成的块。
    """

    def __init__(self, output="这是这一块的笔记正文。"):
        """初始化。

        Args:
            output: 每次调用返回的文本。
        """
        self.output = output
        self.calls = []

    async def complete(self, prompt, **kwargs):
        """模拟一次调用。

        Args:
            prompt: 提示词。
            **kwargs: 其他参数。

        Returns:
            `(文本, None)` 二元组。
        """
        self.calls.append(prompt)
        return self.output, None

    def summary(self):
        """用量汇总。

        Returns:
            用量字典。
        """
        return {"pool": {"total_tokens": 0}}


class ChunkLoopCancelTest(unittest.IsolatedAsyncioTestCase):
    """块循环里的中止与恢复。"""

    async def asyncSetUp(self):
        """准备环境。"""
        await close_redis()
        try:
            await get_redis().ping()
        except Exception as exc:  # noqa: BLE001 - Redis 不可连就跳过
            self.skipTest(f"Redis 不可连：{exc}")
        self.task_id = f"test-loop-{uuid.uuid4().hex[:8]}"
        self.chunks = [
            TextChunk(index=i, text="正文内容" * 100, start_page=i + 1,
                      end_page=i + 2, chapter=f"第 {i + 1} 章")
            for i in range(5)
        ]

    async def asyncTearDown(self):
        """清理。"""
        await task_state.delete_task(self.task_id)
        await resume.clear_chunk_manifest(self.task_id)
        shutil.rmtree(resume.note_dir(self.task_id), ignore_errors=True)
        await close_redis()

    async def test_loop_stops_at_cancel_flag(self):
        """有中止标记时，块循环提前停下。"""
        await resume.write_chunk_manifest(self.task_id, self.chunks)
        await task_state.request_cancel(self.task_id)

        client = FakeLLMClient()
        with mock.patch("pawread.reader._read_one_chunk",
                        new=_fake_read_one_chunk):
            notes = await read_chunks_resumable(
                client, "测试书", self.chunks, self.task_id)

        # 一块都没做 —— 标记在循环开头就生效了。
        self.assertEqual(len(notes), 0)
        self.assertEqual(len(client.calls), 0)

    async def test_cancel_midway_keeps_finished_chunks(self):
        """跑到一半中止 —— 已完成的块留在 Redis 与磁盘上。

        **串行模式**（块并发=1）—— 中止标记在下一块开始前
        生效，所以只做完前两块。
        """
        await resume.write_chunk_manifest(self.task_id, self.chunks)

        # 处理到第 3 块时发出中止请求。
        async def cancel_after_two(client, title, chunk, *args, **kwargs):
            """处理两块之后请求中止。

            Args:
                client: 客户端。
                title: 书名。
                chunk: 当前块。
                *args: 其他参数。
                **kwargs: 其他参数。

            Returns:
                块笔记。
            """
            if chunk.index >= 1:
                await task_state.request_cancel(self.task_id)
            return ChunkNote(chunk_index=chunk.index, start_page=chunk.start_page,
                             end_page=chunk.end_page, chapter=chunk.chapter,
                             note="这一块的笔记", skipped=False)

        client = FakeLLMClient()
        original = os.environ.get("PAWREAD_CHUNKS")
        try:
            # ★ 块并发降到 1 —— 串行语义下中止才会在块边界生效。
            os.environ["PAWREAD_CHUNKS"] = "1"
            with mock.patch("pawread.reader._read_one_chunk",
                            new=cancel_after_two):
                notes = await read_chunks_resumable(
                    client, "测试书", self.chunks, self.task_id)
        finally:
            if original is None:
                os.environ.pop("PAWREAD_CHUNKS", None)
            else:
                os.environ["PAWREAD_CHUNKS"] = original

        # 第 0、1 块做完，第 2 块开始前发现标记，停下。
        self.assertEqual(len(notes), 2)
        self.assertTrue(all(not n.skipped for n in notes))

        # 已完成的块状态在 Redis 里。
        self.assertEqual(
            await resume.read_chunk_state(self.task_id, 0),
            resume.CHUNK_STATE_DONE)
        self.assertEqual(
            await resume.read_chunk_state(self.task_id, 1),
            resume.CHUNK_STATE_DONE)

        # 磁盘上有块笔记。
        saved = resume.load_chunk_note(self.task_id, 0)
        self.assertIsNotNone(saved)
        self.assertTrue(saved["note"])

    async def test_concurrent_cancel_keeps_inflight_chunks(self):
        """并发模式下的中止 —— 在飞的块跑完就停。

        **并发改变了中止的时机** —— 串行时中止在块边界生效，
        并发时已经在飞的那几块会跑完（它们的 LLM 请求已经发出去了，
        杀掉反而浪费）。之后的块不再启动。

        **已完成的块一个都不能丢** —— 这是中止的底线。
        """
        await resume.write_chunk_manifest(self.task_id, self.chunks)

        started = []

        async def cancel_on_first(client, title, chunk, *args, **kwargs):
            """第一块开始时请求中止。

            Args:
                client: 客户端。
                title: 书名。
                chunk: 当前块。
                *args: 其他参数。
                **kwargs: 其他参数。

            Returns:
                块笔记。
            """
            started.append(chunk.index)
            if chunk.index == 0:
                await task_state.request_cancel(self.task_id)
            return ChunkNote(chunk_index=chunk.index, start_page=chunk.start_page,
                             end_page=chunk.end_page, chapter=chunk.chapter,
                             note="这一块的笔记", skipped=False)

        client = FakeLLMClient()
        original = os.environ.get("PAWREAD_CHUNKS")
        try:
            os.environ["PAWREAD_CHUNKS"] = "2"
            with mock.patch("pawread.reader._read_one_chunk",
                            new=cancel_on_first):
                notes = await read_chunks_resumable(
                    client, "测试书", self.chunks, self.task_id)
        finally:
            if original is None:
                os.environ.pop("PAWREAD_CHUNKS", None)
            else:
                os.environ["PAWREAD_CHUNKS"] = original

        # 已完成的块都在 —— 中止没有丢数据。
        self.assertTrue(notes)
        self.assertTrue(all(not n.skipped for n in notes))
        # 中止后不再启动新的块 —— 5 块不会全部跑完。
        self.assertLess(len(started), len(self.chunks))
        # 每块的状态都是终态（done 或 skipped），不留 running。
        for index in range(len(self.chunks)):
            state = await resume.read_chunk_state(self.task_id, index)
            self.assertIn(state, (resume.CHUNK_STATE_DONE,
                                  resume.CHUNK_STATE_SKIPPED,
                                  resume.CHUNK_STATE_PENDING))

    async def test_resume_does_not_rerun_finished_chunks(self):
        """恢复后已完成的块不重跑。"""
        await resume.write_chunk_manifest(self.task_id, self.chunks)

        # 记录哪些块真的被处理了。
        processed = []

        async def record(client, title, chunk, *args, **kwargs):
            """记录被处理的块。

            Args:
                client: 客户端。
                title: 书名。
                chunk: 当前块。
                *args: 其他参数。
                **kwargs: 其他参数。

            Returns:
                块笔记。
            """
            processed.append(chunk.index)
            return ChunkNote(chunk_index=chunk.index, start_page=chunk.start_page,
                             end_page=chunk.end_page, chapter=chunk.chapter,
                             note="这一块的笔记", skipped=False)

        # 先做前两块。
        client = FakeLLMClient()
        with mock.patch("pawread.reader._read_one_chunk", new=record):
            await read_chunks_resumable(
                client, "测试书", self.chunks[:2], self.task_id)

        self.assertEqual(processed, [0, 1])

        # 恢复 —— 清掉中止标记，跑全部 5 块。
        processed.clear()
        await task_state.clear_cancel(self.task_id)
        client2 = FakeLLMClient()
        with mock.patch("pawread.reader._read_one_chunk", new=record):
            notes = await read_chunks_resumable(
                client2, "测试书", self.chunks, self.task_id)

        # 前两块从磁盘读回，不重跑；后 3 块才处理。
        self.assertEqual(len(notes), 5)
        # ★ 只断言集合，不断言顺序 —— 块 worker 是并发的，
        # ★ 完成顺序由调度决定，不是按块号递增。
        # ★ 早先写死 `[2, 3, 4]` 是并发改造之前的断言，
        # ★ 现在偶发失败（实测 5 次里挂 1 次）。
        self.assertEqual(sorted(processed), [2, 3, 4])


async def _fake_read_one_chunk(client, title, chunk, *args, **kwargs):
    """假的单块处理。

    Args:
        client: 客户端。
        title: 书名。
        chunk: 当前块。
        *args: 其他参数。
        **kwargs: 其他参数。

    Returns:
        块笔记。
    """
    return ChunkNote(chunk_index=chunk.index, start_page=chunk.start_page,
                     end_page=chunk.end_page, chapter=chunk.chapter,
                     note="正文", skipped=False)


class QueueCancelTest(unittest.IsolatedAsyncioTestCase):
    """队列层的中止、恢复、删除。"""

    async def asyncSetUp(self):
        """准备环境。"""
        await close_redis()
        try:
            await get_redis().ping()
        except Exception as exc:  # noqa: BLE001 - Redis 不可连就跳过
            self.skipTest(f"Redis 不可连：{exc}")
        from pawread.web.jobs import JobRunner
        self.queue = JobRunner()
        self.task_id = f"test-queue-{uuid.uuid4().hex[:8]}"
        self.job = self.queue.submit(["测试书"], owner_id=1)[0]
        self.job.task_id = self.task_id
        self.queue._jobs[self.task_id] = self.job
        self.queue._order.append(self.task_id)

    async def asyncTearDown(self):
        """清理。"""
        await task_state.delete_task(self.task_id)
        await resume.clear_chunk_manifest(self.task_id)
        shutil.rmtree(resume.note_dir(self.task_id), ignore_errors=True)
        await close_redis()

    async def test_cancel_sets_state_and_flag(self):
        """暂停后状态变 `paused`，并写暂停标记。"""
        self.job.state = "noting"
        ok = await self.queue.cancel(self.task_id)
        self.assertTrue(ok)
        self.assertEqual(self.job.state, STATE_PAUSED)
        self.assertTrue(await task_state.is_cancelled(self.task_id))

    async def test_cancel_rejects_terminal_state(self):
        """终态任务不能中止。"""
        self.job.state = "noted"
        ok = await self.queue.cancel(self.task_id)
        self.assertFalse(ok)

    async def test_resume_clears_flag_and_requeues(self):
        """恢复清掉中止标记并重新入队。"""
        self.job.state = "noting"
        await self.queue.cancel(self.task_id)

        ok = await self.queue.resume(self.task_id)
        self.assertTrue(ok)
        self.assertEqual(self.job.state, STATE_PENDING)
        self.assertFalse(await task_state.is_cancelled(self.task_id))
        # `submit()` 时已经入队过一次，所以是 2。
        self.assertEqual(self.queue._queue.qsize(), 2)

    async def test_resume_requires_cancelled_state(self):
        """只有被中止的任务能恢复。"""
        self.job.state = "noting"
        ok = await self.queue.resume(self.task_id)
        self.assertFalse(ok)

    async def test_delete_clears_redis_and_disk(self):
        """删除清掉 Redis 键与磁盘上的块笔记。"""
        from pawread.web import resume as resume_module
        await task_state.update_task(self.task_id, title="测试书")
        await resume_module.write_chunk_manifest(self.task_id, [])
        note_dir = resume_module.note_dir(self.task_id)
        note_dir.mkdir(parents=True, exist_ok=True)
        (note_dir / "chunk-0000.json").write_text(
            '{"note": "x"}', encoding="utf-8")

        ok = await self.queue.delete(self.task_id)
        self.assertTrue(ok)
        self.assertIsNone(self.queue.get(self.task_id))
        self.assertIsNone(await task_state.read_task(self.task_id))
        self.assertFalse(note_dir.exists())

    async def test_delete_unknown_task(self):
        """删不存在的任务返回 False。"""
        ok = await self.queue.delete("test-does-not-exist")
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
