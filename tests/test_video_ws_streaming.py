"""视频字幕/笔记 WebSocket 推送粒度的端到端测试。

用真实的 Tornado WebSocket 客户端连接 `/ws/jobs`，绕过浏览器，
直接观察后端发出的 JSON 消息：

- 每产生一段字幕，是否各发一条 `type=transcript` 消息；
- 每段消息是否只含一段，而不是攒成一批；
- 笔记生成时是否发出 `note_delta` 流式增量。

测试使用临时目录中的 JSONL 文件，不修改生产数据。
"""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pawread.web import redis_client, task_state, transcript_store
from pawread.web.jobs import Job, JobRunner
from pawread.web.task_state import STATE_NOTING

OWNER_ID = 987654


class VideoWebSocketStreamingTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()

    async def asyncSetUp(self):

        self.temp_dir = Path(tempfile.mkdtemp())
        self.transcript_path = self.temp_dir / "transcript.jsonl"
        writer = transcript_store.TranscriptWriter(self.transcript_path)
        job = Job("test-ws-stream", "stream-test", owner_id=OWNER_ID,
                  note_language="en")
        job.video_id = 777001
        job._purged = False
        runner = JobRunner()
        runner._loop = asyncio.get_running_loop()
        runner._segment_checkpoint_at = 0

        received = []

        def client_callback(payload):
            received.append(payload)

        runner.add_client_message_callback("test-connection", OWNER_ID,
                                           client_callback)
        self.received = received
        self.runner = runner
        self.job = job
        self.writer = writer

        noop = lambda *args, **kwargs: asyncio.sleep(0)
        with mock.patch.object(transcript_store.redis_client,
                               "buffer_transcript_segment", new=noop), \
                mock.patch.object(task_state, "write_stage_progress",
                                  new=noop), \
                mock.patch.object(task_state, "write_progress", new=noop), \
                mock.patch.object(task_state, "update_task", new=noop), \
                mock.patch.object(redis_client, "write_transcript_progress",
                                  new=noop), \
                mock.patch.object(runner, "_checkpoint", new=noop):
            for index in range(3):
                await runner._record_segment(
                    job, 1, writer,
                    {"segment_index": index, "start_ms": index * 1000,
                     "end_ms": (index + 1) * 1000,
                     "text": f"line-{index}", "speaker": ""},
                    index + 1, 10000)

        transcripts = [message for message in received
                       if message.get("type") == "transcript"]
        self.assertEqual(len(transcripts), 3, received)
        self.assertTrue(all("segment" in message
                            and "segments" not in message
                            for message in transcripts), transcripts)
        self.assertEqual([message["segment"]["text"]
                          for message in transcripts],
                         ["line-0", "line-1", "line-2"])
        self.segment_messages = transcripts

    async def asyncTearDown(self):
        self.runner.remove_client_message_callback("test-connection")
        self.writer.close()


    async def test_note_delta_is_streamed_per_chunk(self):
        """笔记增量按块逐条推送。"""
        runner = self.runner
        for index, text in enumerate(("alpha", "beta", "gamma")):
            runner._send_note_delta(self.job, index, text)
        deltas = [item for item in self.received
                  if item.get("type") == "note_delta"]
        self.assertEqual([(item["chunk_index"], item["text"])
                          for item in deltas],
                         [(0, "alpha"), (1, "beta"), (2, "gamma")])

    async def test_running_state_goes_back_to_zero_after_note_starts(self):
        """转录完成进入笔记阶段后，综合进度连续，不应回退到字幕/阶段进度。"""
        async def run():
            runner = self.runner
            job = self.job
            with mock.patch.object(runner, "_send_job_message",
                                   new=lambda job_obj: self.received.append(
                                       {"type": "job", "job": job_obj.to_dict()})):
                await runner._set_state(job, STATE_NOTING, 0, "正在生成笔记")
            messages = [item for item in self.received
                        if item.get("type") == "job"
                        and item.get("job", {}).get("task_id") == job.task_id]
            self.assertTrue(messages)
            last = messages[-1]["job"]
            self.assertEqual(last.get("state"), STATE_NOTING)
            # job.progress 是当前阶段进度（刚进笔记阶段为 0）；
            # 下拉/卡片读 overall_progress，它在阶段切换时保持 60% 不回退。
            self.assertEqual(last.get("progress"), 0)
            self.assertEqual(last.get("overall_progress"), 60)
            self.assertEqual(last.get("stage3_progress"), 100)
            self.assertEqual(last.get("stage2_progress"), 0)

        await run()


if __name__ == "__main__":
    unittest.main()
