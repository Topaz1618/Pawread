"""断点续传的进度只增不减。

**测什么**：恢复任务时进度回调报的是「全局已完成块数」，
不是「本次运行处理的块数」。否则界面上的百分比会从 24% 掉回 3%。

第一版实现让每个块回调都查一次 MySQL，345 块就是几百次连接池往返，
块一多反而让任务变慢。这里同时守住「不逐块查库」这一点。
"""

import unittest
from unittest import mock

from pawread import reader
from pawread.extract import TextChunk


class _StubClient:
    """每块都直接返回一段笔记的假客户端。"""

    async def complete_async(self, prompt, **kwargs):
        from pawread.llm import LLMUsage
        return "笔记内容", LLMUsage(model="stub")


class ResumeProgressTest(unittest.IsolatedAsyncioTestCase):
    """进度回调以断点为下限。"""

    async def asyncSetUp(self):
        self.task_id = "task-progress-monotonic"
        self.chunks = [
            TextChunk(index=i, text="正文内容" * 50, start_page=i + 1,
                      end_page=i + 2, chapter=f"第 {i + 1} 章")
            for i in range(10)
        ]
        self.progress = []

    def _on_progress(self, finished, total):
        self.progress.append(finished)

    async def test_progress_never_below_breakpoint(self):
        """本轮从断点 5 开始处理，报出的进度不低于 5。"""
        with mock.patch("pawread.web.resume.count_finished_chunks",
                        mock.AsyncMock(return_value=5)) as count, \
             mock.patch("pawread.web.resume.read_chunk_state",
                        mock.AsyncMock(return_value="pending")), \
             mock.patch("pawread.web.resume.update_chunk_state",
                        mock.AsyncMock(return_value=True)), \
             mock.patch("pawread.web.resume.save_chunk_note",
                        mock.Mock(return_value="/tmp/x.json")), \
             mock.patch("pawread.web.task_state.is_cancelled",
                        mock.AsyncMock(return_value=False)), \
             mock.patch.object(reader, "_log"):
            await reader.read_chunks_resumable(
                _StubClient(), "合成测试", self.chunks, self.task_id,
                judge=False, on_progress=self._on_progress)
            # 开头查一次断点；回调里不再查库。
            self.assertEqual(count.await_count, 1,
                             "每个块都查一次 MySQL 会让大书变慢")
        self.assertTrue(self.progress)
        self.assertGreaterEqual(min(self.progress), 5,
                                "进度不能低于断点")
        self.assertEqual(self.progress, sorted(self.progress),
                         "进度必须单调不减")


if __name__ == "__main__":
    unittest.main()
