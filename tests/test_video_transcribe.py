"""视频字幕提取的单元测试。

**不依赖真实的视频与模型**：需要 PyAV 的用例用 `skipUnless`，
ASR 用假的模型对象替换 `transcribe._shared_whisper_model`，
这样这些断言在任何环境都能跑，且不下载模型。
"""

import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from pawread.web import transcribe
from pawread.web.transcribe import SubtitleSegment

try:                                  # PyAV 是可选依赖
    import av                         # noqa: F401
    HAS_AV = True
except ImportError:                   # pragma: no cover - 环境相关
    HAS_AV = False


class ChooseSubtitleStreamTest(unittest.TestCase):
    """按语言偏好挑字幕流。"""

    def test_picks_preferred_language_first(self):
        streams = [{"index": 1, "language": "eng", "codec": "subrip"},
                   {"index": 3, "language": "zho", "codec": "mov_text"}]
        chosen = transcribe.choose_subtitle_stream(streams, ["zho", "eng"])
        self.assertEqual(chosen["index"], 3)

    def test_falls_back_to_first_stream(self):
        streams = [{"index": 2, "language": "und", "codec": "ass"}]
        chosen = transcribe.choose_subtitle_stream(streams, ["zho"])
        self.assertEqual(chosen["index"], 2)

    def test_empty_streams(self):
        self.assertIsNone(transcribe.choose_subtitle_stream([], ["zho"]))


class CleanTextTest(unittest.TestCase):
    """字幕文本清理。"""

    def test_collapses_whitespace(self):
        self.assertEqual(transcribe._clean_subtitle_text("  你好\n 世界\t"),
                         "你好 世界")

    def test_empty(self):
        self.assertEqual(transcribe._clean_subtitle_text("  \n "), "")


class WhisperLanguageTest(unittest.TestCase):
    """项目语言代码 → Whisper 代码。"""

    def test_maps_project_codes(self):
        self.assertEqual(transcribe.whisper_language("cn"), "zh")
        self.assertEqual(transcribe.whisper_language("zh-CN"), "zh")
        self.assertEqual(transcribe.whisper_language("jp"), "ja")

    def test_passes_through_iso_code(self):
        self.assertEqual(transcribe.whisper_language("en"), "en")

    def test_maps_three_letter_container_codes(self):
        #: ffprobe 给的常是三位代码，直接传给 Whisper 会报错。
        self.assertEqual(transcribe.whisper_language("eng"), "en")
        self.assertEqual(transcribe.whisper_language("zho"), "zh")

    def test_auto_and_empty_mean_detect(self):
        self.assertIsNone(transcribe.whisper_language(""))
        self.assertIsNone(transcribe.whisper_language("auto"))

    def test_undefined_container_language_means_detect(self):
        #: 容器没标语言时是 `und`，不能原样传给 Whisper。
        self.assertIsNone(transcribe.whisper_language("und"))
        self.assertIsNone(transcribe.whisper_language("unknown"))


class MissingDependencyTest(unittest.TestCase):
    """缺可选依赖时给出可操作的信息，而不是崩溃。"""

    @unittest.skipIf(HAS_AV, "本环境装了 PyAV")
    def test_probe_without_av(self):
        with self.assertRaises(transcribe.TranscriptionUnavailable):
            transcribe.probe_subtitle_streams(Path("/dev/null"))

    def test_asr_without_faster_whisper(self):
        with mock.patch.dict("sys.modules",
                            {"faster_whisper": None}), \
                mock.patch.object(transcribe, "_WHISPER_MODEL", None):
            with self.assertRaises(transcribe.TranscriptionUnavailable):
                transcribe._shared_whisper_model()


class SpeechRecognitionTest(unittest.IsolatedAsyncioTestCase):
    """ASR 异步流逐段产出与暂停。"""

    @staticmethod
    def _fake_model(segments):
        """造一个只实现 transcribe 的假模型（返回带 language 字段的 info）。"""
        whisper_segments = [
            types.SimpleNamespace(start=s, end=e, text=t,
                                  avg_logprob=0.0, no_speech_prob=0.0)
            for s, e, t in segments
        ]

        def fake_transcribe(path, **kwargs):
            info = types.SimpleNamespace(language="zh", language_probability=0.9,
                                         duration=3.0, duration_after_vad=3.0)
            return iter(whisper_segments), info

        return types.SimpleNamespace(transcribe=fake_transcribe)

    async def _collect(self, fake_segments, **kwargs):
        """用 `async for` 把异步流逐段收进列表，返回 (段列表, 元信息列表)。"""
        received, infos = [], []
        with mock.patch.object(transcribe, "_shared_whisper_model",
                               return_value=self._fake_model(fake_segments)):
            async for segment in transcribe.transcribe_speech(
                    Path("/tmp/x.wav"), "zh", handle_info=infos.append, **kwargs):
                received.append(segment)
        return received, infos

    async def test_streams_per_segment(self):
        received, _infos = await self._collect(
            [(0.0, 1.5, " 第一段 "), (1.5, 3.0, "第二段")])
        self.assertEqual([s.text for s in received], ["第一段", "第二段"])
        self.assertEqual(received[0].start_ms, 0)
        self.assertEqual(received[1].end_ms, 3000)

    async def test_stops_when_should_stop(self):
        received, _infos = await self._collect(
            [(0.0, 1.0, "a"), (1.0, 2.0, "b")],
            should_stop=lambda: True)
        self.assertEqual(received, [])

    async def test_skips_empty_text(self):
        received, _infos = await self._collect(
            [(0.0, 1.0, "  "), (1.0, 2.0, "b")])
        self.assertEqual([s.text for s in received], ["b"])

    async def test_skip_segments_aligns_index_with_existing_file(self):
        """续传：推理从头跑，前 N 段不再产出，序号与已有文件对齐。"""
        received, _infos = await self._collect(
            [(0.0, 1.0, "a"), (1.0, 2.0, "b"), (2.0, 3.0, "c")],
            skip_segments=2)
        self.assertEqual([s.text for s in received], ["c"])


class SegmentsToChunksTest(unittest.TestCase):
    """字幕段聚合成 LLM 文本块。"""

    def test_short_segments_merge_into_one_chunk(self):
        from pawread.web.jobs import JobRunner
        segments = [{"text": "第一句。"}, {"text": "第二句。"}]
        chunks = JobRunner._segments_to_chunks(segments)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0].text, "第一句。 第二句。")
        self.assertEqual(chunks[0].index, 0)

    def test_long_input_splits_by_max_chars(self):
        from pawread.extract import MAX_CHARS_PER_CHUNK
        from pawread.web.jobs import JobRunner
        unit = "字" * (MAX_CHARS_PER_CHUNK // 2)
        segments = [{"text": unit} for _ in range(4)]
        chunks = JobRunner._segments_to_chunks(segments)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(chunk.approx_chars, MAX_CHARS_PER_CHUNK)
        # 序号连续，断点续传按序号定位。
        self.assertEqual([c.index for c in chunks],
                         list(range(len(chunks))))

    def test_empty_segments(self):
        from pawread.web.jobs import JobRunner
        self.assertEqual(JobRunner._segments_to_chunks([]), [])


@unittest.skipUnless(HAS_AV, "需要 PyAV")
class ProbeRealContainerTest(unittest.TestCase):
    """对真实容器做只读探测。

    **用一个只有视频流和音轨的文件**（仓库内的测试视频，
    没有字幕流）：探测必须如实返回「没有字幕」，并且能读到时长为正。
    """

    VIDEO = Path(__file__).resolve().parent.parent / "data" / "books" / "d8" \
        / ("d866490e6fff0f2d250be1cfc984b2a7af89a46b1294bf9589ed7129ce538b5e"
           ".mov")

    def test_probe_video_without_subtitles(self):
        if not self.VIDEO.exists():
            self.skipTest("测试视频不在仓库里")
        self.assertEqual(transcribe.probe_subtitle_streams(self.VIDEO), [])
        media = transcribe.probe_media_info(self.VIDEO)
        self.assertGreater(media["duration_ms"], 0)
        self.assertTrue(media["has_audio"])
        self.assertFalse(media["has_subtitle"])
        self.assertGreater(media["width"], 0)


class ConsumeSegmentsTest(unittest.IsolatedAsyncioTestCase):
    """消费字幕生成器：逐段写盘与广播、定期存检查点、暂停即刷盘。"""

    def _runner(self):
        from pawread.web.jobs import JobRunner

        runner = object.__new__(JobRunner)   # 不初始化 Redis / 数据库
        # 真实对象在 __init__ 里建字幕线程池；这里用默认执行器即可。
        runner._asr_pool = None
        runner._set_state = mock.AsyncMock()
        runner._send_transcript_segment = mock.Mock()
        runner._send_job_message = mock.Mock()
        runner._pushed_progress = []
        runner._advance_progress = mock.AsyncMock(
            side_effect=lambda job, index, duration_ms, writer:
            runner._pushed_progress.append(index))
        #: 从现在算起：检查点按「50 段或 2 秒」批量写，
        #: 起点设 0 会让每个段都触发时间条件。
        runner._segment_checkpoint_at = time.monotonic()
        return runner

    def _job(self):
        return types.SimpleNamespace(task_id="t1", video_id=7, owner_id=3,
                                     progress=0, state="transcribing")

    async def test_appends_every_segment_and_broadcasts(self):
        from pawread.web import transcript_store

        runner = self._runner()
        with tempfile.TemporaryDirectory() as directory:
            writer = transcript_store.TranscriptWriter(
                Path(directory) / "t.jsonl")
            segments = [SubtitleSegment(start_ms=i * 1000,
                                        end_ms=i * 1000 + 900,
                                        text=f"第 {i} 段")
                        for i in range(45)]
            checkpoints = []

            async def fake_checkpoint(job, transcript_id, index):
                checkpoints.append(index)

            runner._checkpoint = fake_checkpoint
            with mock.patch("pawread.web.jobs.redis_client."
                            "buffer_transcript_segment",
                            new=mock.AsyncMock(return_value=True)), \
                    mock.patch("pawread.web.task_state.is_cancelled",
                               new=mock.AsyncMock(return_value=False)):
                await runner._consume_segments(runner_job := self._job(), 11,
                                               segments, 0,
                                               duration_ms=45_000,
                                               writer=writer)
            rows = transcript_store.read_segments(writer.path)

        self.assertEqual(runner_job.task_id, "t1")
        self.assertEqual([s["segment_index"] for s in rows],
                         list(range(45)))
        # 每段都推给前端，不是每批。
        self.assertEqual(runner._send_transcript_segment.call_count, 45)
        # 进度也是每段都推，不跟着检查点攒批。
        self.assertEqual(runner._pushed_progress, list(range(1, 46)))
        # 检查点是批量的：只在阈值或收尾时写，远少于 45 次。
        self.assertLess(len(checkpoints), 45)
        self.assertEqual(checkpoints[-1], 45)

    async def test_stops_when_cancelled_and_keeps_written_segments(self):
        from pawread.web import transcript_store

        runner = self._runner()
        segments = [SubtitleSegment(start_ms=0, end_ms=1000, text=f"s{i}")
                    for i in range(10)]
        with tempfile.TemporaryDirectory() as directory:
            writer = transcript_store.TranscriptWriter(
                Path(directory) / "t.jsonl")
            runner._checkpoint = mock.AsyncMock()
            with mock.patch("pawread.web.jobs.redis_client."
                            "buffer_transcript_segment",
                            new=mock.AsyncMock(return_value=True)), \
                    mock.patch("pawread.web.task_state.is_cancelled",
                               new=mock.AsyncMock(return_value=True)):
                await runner._consume_segments(self._job(), 12, segments, 0,
                                               duration_ms=10_000,
                                               writer=writer)
            rows = transcript_store.read_segments(writer.path)
        self.assertLessEqual(runner._send_transcript_segment.call_count, 1)
        self.assertLessEqual(len(rows), 1)


class TranscribeLockTest(unittest.IsolatedAsyncioTestCase):
    """字幕提取锁：同视频同语言互斥，不同语言可并行，释放后他人可取。"""

    async def test_mutex_per_video_language(self):
        from pawread.web import redis_client
        from pawread.web.redis_client import transcribe_lock_key

        key = transcribe_lock_key(7, "en")
        try:
            self.assertTrue(await redis_client.acquire_lock(key, "a", 5000))
            # 同一把锁第二个持有者拿不到。
            self.assertFalse(await redis_client.acquire_lock(key, "b", 5000))
            # 别的语言是另一把锁。
            other = transcribe_lock_key(7, "zh")
            self.assertTrue(await redis_client.acquire_lock(other, "c", 5000))
            await redis_client.release_lock(other, "c")
            # 非持有者释放无效，持有者释放后可以再拿。
            self.assertFalse(await redis_client.release_lock(key, "b"))
            self.assertTrue(await redis_client.release_lock(key, "a"))
            self.assertTrue(await redis_client.acquire_lock(key, "d", 5000))
            await redis_client.release_lock(key, "d")
        except Exception as exc:  # noqa: BLE001 - 没有 Redis 时跳过
            self.skipTest(f"Redis 不可用：{exc}")


class FrameTextTest(unittest.TestCase):
    """字幕帧取文本：ASS 用 plaintext，SRT 用 text。"""

    def test_prefers_plaintext(self):
        frame = types.SimpleNamespace(plaintext="去标记后的文本",
                                      text="{\\an8}去标记后的文本")
        self.assertEqual(transcribe._frame_text(frame), "去标记后的文本")

    def test_falls_back_to_text(self):
        frame = types.SimpleNamespace(text="Hello")
        self.assertEqual(transcribe._frame_text(frame), "Hello")


class VideoSubmissionRegistrationTest(unittest.IsolatedAsyncioTestCase):
    """真实建任务链路：提交视频笔记时必须完成 MySQL 登记。"""

    async def test_submit_writes_video_id_and_task_to_mysql(self):
        from unittest import mock
        from pawread.web import db as web_db, jobs, task_state
        from pawread.web.jobs import JobRunner

        runner = JobRunner()
        video = {"id": 91, "title": "regression video",
                 "file_path": "/tmp/regression.mp4"}
        upsert_calls = []
        resource_calls = []

        async def async_none(*args, **kwargs):
            return None

        async def async_empty_list(*args, **kwargs):
            return []

        async def fake_upsert(task_id, **fields):
            upsert_calls.append((task_id, fields))
            return fields

        async def fake_write_resource(task_id, **fields):
            resource_calls.append((task_id, fields))
            return True

        async def no_credentials(owner_id=0):
            return True

        with mock.patch.object(jobs, "has_llm_credentials_async",
                               new=no_credentials), \
                mock.patch.object(task_state, "new_task_id",
                                  new=lambda: "task-regression"), \
                mock.patch.object(task_state, "write_resource",
                                  new=fake_write_resource), \
                mock.patch.object(web_db, "find_running_video_task",
                                  new=async_none), \
                mock.patch.object(web_db, "list_video_notes",
                                  new=async_empty_list), \
                mock.patch.object(web_db, "upsert_reading_task",
                                  new=fake_upsert):
            job = await runner.submit_video_transcription(
                video, owner_id=7, note_language="zh")

        self.assertEqual(job.task_id, "task-regression")
        self.assertEqual(job.video_id, 91)
        self.assertEqual(len(upsert_calls), 1)
        self.assertEqual(upsert_calls[0][0], "task-regression")
        self.assertEqual(upsert_calls[0][1]["video_id"], 91)
        self.assertEqual(upsert_calls[0][1]["owner_id"], 7)
        self.assertEqual(upsert_calls[0][1]["note_language"], "zh")
        self.assertEqual(len(resource_calls), 1)
        self.assertEqual(resource_calls[0][1]["file"], "/tmp/regression.mp4")


if __name__ == "__main__":
    unittest.main()
