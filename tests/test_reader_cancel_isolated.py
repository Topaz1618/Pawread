"""Cancellation regression with synthetic chunks and mocked persistence only."""
import asyncio
import unittest
from unittest import mock

from pawread import llm_tasks, reader
from pawread.extract import TextChunk


class ReaderCancellationTest(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_stops_calls_without_committing_interrupted_chunks(self):
        started = asyncio.Event()
        interrupted = asyncio.Event()

        class Client:
            async def complete_async(self, prompt, **kwargs):
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    interrupted.set()

        chunks = [TextChunk(index=0, text="正文内容" * 100,
                            start_page=1, end_page=1, chapter="章节")]
        task_id = "isolated-reader-cancel"
        llm_tasks.clear(task_id)
        with mock.patch("pawread.web.task_state.is_cancelled", new=mock.AsyncMock(return_value=False)), \
             mock.patch("pawread.web.resume.read_chunk_state", new=mock.AsyncMock(return_value="pending")), \
             mock.patch("pawread.web.resume.update_chunk_state", new=mock.AsyncMock()) as update, \
             mock.patch("pawread.web.resume.save_chunk_note") as save, \
             mock.patch.object(reader, "_log"):
            runner = asyncio.create_task(reader.read_chunks_resumable(
                Client(), "合成测试", chunks, task_id, judge=False))
            try:
                await asyncio.wait_for(started.wait(), 2)
                self.assertEqual(llm_tasks.cancel_all(task_id), 1)
                notes = await asyncio.wait_for(runner, 2)
                self.assertTrue(interrupted.is_set())
                self.assertEqual(notes, [])
                self.assertEqual(llm_tasks.in_flight(task_id), 0)
                save.assert_not_called()
                self.assertEqual(update.await_count, 1)  # Only running; never done/skipped.
            finally:
                runner.cancel()
                await asyncio.gather(runner, return_exceptions=True)
                llm_tasks.clear(task_id)
