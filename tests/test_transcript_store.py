"""字幕分层存储的测试。

**不连 Redis、不连 MySQL**：只验证磁盘写入的缓冲语义、
断点截断、完成校验，以及译文文件的读写。
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from unittest import mock

from pawread.web import transcript_store


class TestTranscriptWriter:
    """JSONL 缓冲写入器。"""

    def test_append_is_buffered_until_flush(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "t.jsonl"
            writer = transcript_store.TranscriptWriter(path)
            writer.append({"segment_index": 0, "end_ms": 1000,
                           "text": "a"})
            #: 未刷盘：文件里什么都看不到。
            assert path.read_bytes() == b""
            writer.flush()
            assert len(transcript_store.read_segments(path)) == 1
            writer.close()

    def test_should_flush_after_count_threshold(self):
        with tempfile.TemporaryDirectory() as directory:
            writer = transcript_store.TranscriptWriter(
                Path(directory) / "t.jsonl")
            for index in range(transcript_store.FLUSH_SEGMENT_COUNT - 1):
                writer.append({"segment_index": index})
            assert not writer.should_flush()
            writer.append({"segment_index": 99})
            assert writer.should_flush()
            writer.close()

    def test_resume_truncates_segments_after_checkpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "t.jsonl"
            first = transcript_store.TranscriptWriter(path)
            for index in range(5):
                first.append({"segment_index": index, "text": f"s{index}"})
            first.close()
            #: 检查点只到第 3 段，第 3、4 段要重做。
            resumed = transcript_store.TranscriptWriter(path, start_index=3)
            resumed.append({"segment_index": 3, "text": "redo"})
            resumed.close()
            rows = transcript_store.read_segments(path)
        assert [r["segment_index"] for r in rows] == [0, 1, 2, 3]
        assert rows[-1]["text"] == "redo"

    def test_finalize_reports_size_sha_and_count(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "t.jsonl"
            writer = transcript_store.TranscriptWriter(path)
            writer.append({"segment_index": 0, "text": "a"})
            writer.append({"segment_index": 1, "text": "b"})
            meta = writer.finalize()
            content = path.read_bytes()
        assert meta["file_path"] == str(path)
        assert meta["segment_total"] == 2
        assert meta["file_bytes"] == len(content)
        assert len(meta["file_sha256"]) == 64

    def test_last_end_ms_tracks_segments(self):
        with tempfile.TemporaryDirectory() as directory:
            writer = transcript_store.TranscriptWriter(
                Path(directory) / "t.jsonl")
            writer.append({"segment_index": 0, "end_ms": 1200})
            writer.append({"segment_index": 1, "end_ms": 2500})
            assert writer.last_end_ms == 2500
            writer.close()


class TestTranslations:
    """译文文件。"""

    def test_append_and_read(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "t.jsonl"
            transcript_store.append_translation(path, "zh", 1, "你好")
            transcript_store.append_translation(path, "zh", 2, "世界")
            assert transcript_store.read_translations(path, "zh") == \
                {1: "你好", 2: "世界"}
            #: 不同语言互不影响。
            assert transcript_store.read_translations(path, "en") == {}

    def test_translation_file_is_not_mistaken_for_transcript(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "t.jsonl"
            transcript_store.append_translation(path, "zh", 0, "你好")
            assert transcript_store.read_segments(path) == []


class TestLoadCachedSegments:
    """Redis 过期后按文件重建。"""

    async def test_rebuilds_redis_from_disk(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "t.jsonl"
            writer = transcript_store.TranscriptWriter(path)
            writer.append({"segment_index": 0, "text": "a"})
            writer.close()
            rebuilt = mock.AsyncMock(return_value=1)
            with mock.patch.object(transcript_store.redis_client,
                                   "read_transcript_segments",
                                   new=mock.AsyncMock(return_value=[])), \
                    mock.patch.object(transcript_store.redis_client,
                                      "rebuild_transcript_cache",
                                      new=rebuilt):
                segments = await transcript_store.load_cached_segments(
                    "t1", path)
        assert [s["text"] for s in segments] == ["a"]
        rebuilt.assert_awaited_once()
        assert json.loads(rebuilt.await_args.args[1][0])["text"] == "a"
