# -*- coding: utf-8 -*-
"""实测：视频任务两个阶段暂停/恢复是否从断点续跑（不重头）。

不调用真实 LLM、不解码真实视频：
- stage2（字幕提取）：真实 JobRunner._consume_segments + 真实
  TranscriptWriter，假字幕流逐段产出；暂停后按真实续跑公式
  start_index = min(检查点段数, 磁盘真实段数) 重开 writer，
  断言恢复后首段序号接着暂停点、最终段序号 0..N 无重复无缺失。
- stage3（笔记生成）：真实 reader.read_chunks_resumable（_read_video_note
  用的同一条块级并发+断点续传链路），假 LLM 记录每一次调用对应的块；
  断言已完成块不重跑、恢复只补剩余块。

真实 Redis 参与（任务键用随机前缀，跑完清理），不写 MySQL、不删任何已有数据。

运行：
  /Users/topaz/Projects/py311/bin/python tools/test_video_pause_resume.py
"""
import asyncio
import os
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["PAWREAD_CHUNKS"] = "1"  # 块级串行，暂停时机确定

from pawread.extract import TextChunk
from pawread.reader import read_chunks_resumable
from pawread.web import resume, task_state, transcript_store
from pawread.web.jobs import JobRunner
from pawread.web.transcribe import SubtitleSegment

RESULTS = []


def check(name: str, condition: bool, detail: str = "") -> None:
    RESULTS.append((name, condition, detail))
    mark = "PASS" if condition else "FAIL"
    print(f"  [{mark}] {name} {detail}", flush=True)


# ---------------------------------------------------------------- stage2

def make_runner():
    runner = object.__new__(JobRunner)  # 不初始化 Redis/DB 连接池
    runner._asr_pool = None
    runner._set_state = mock.AsyncMock()
    runner._send_transcript_segment = mock.Mock()
    runner._send_job_message = mock.Mock()
    runner._pushed_progress = []
    runner._advance_progress = mock.AsyncMock(
        side_effect=lambda job, index, duration_ms, writer:
        runner._pushed_progress.append(index))
    runner._segment_checkpoint_at = time.monotonic()
    return runner


def make_job(task_id):
    return type("J", (), {"task_id": task_id, "video_id": 7, "owner_id": 1})()


def fake_segments(start, stop):
    return [SubtitleSegment(start_ms=i * 1000, end_ms=i * 1000 + 900,
                            text=f"第 {i} 段字幕，这是测试文本用于占位。")
            for i in range(start, stop)]


async def consume(runner, job, segments, start_index, writer, cancel_after):
    """消费一段字幕流：cancel_after 段之后 is_cancelled 返回 True（模拟中途暂停）。"""
    checks = {"n": 0}

    async def fake_is_cancelled(task_id):
        checks["n"] += 1
        return cancel_after is not None and checks["n"] > cancel_after

    checkpoints = []

    async def fake_checkpoint(j, transcript_id, index):
        checkpoints.append(index)

    runner._checkpoint = fake_checkpoint
    with mock.patch("pawread.web.jobs.redis_client.buffer_transcript_segment",
                    new=mock.AsyncMock(return_value=True)), \
            mock.patch("pawread.web.task_state.is_cancelled",
                       new=fake_is_cancelled):
        await runner._consume_segments(job, 99, segments, start_index,
                                       duration_ms=10_000, writer=writer)
    return checkpoints, runner._pushed_progress


async def test_stage2() -> None:
    print("\n=== stage2 字幕提取：暂停后恢复是否续跑（不重头） ===")
    runner = make_runner()
    job = make_job("test-stage2")
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "und.jsonl"

        # 第一跑：产出 5 段后暂停（模拟 cancel 标记在第 6 段前被看到）。
        writer = transcript_store.TranscriptWriter(path, 0)
        checkpoints1, pushed1 = await consume(
            runner, job, fake_segments(0, 10), 0, writer, cancel_after=5)
        writer.flush(sync=True)
        rows1 = transcript_store.read_segments(path)
        seg_done = checkpoints1[-1] if checkpoints1 else len(rows1)
        print(f"  暂停时磁盘段数={len(rows1)} 检查点={seg_done} "
              f"已推进度={pushed1}", flush=True)
        check("stage2 暂停时只落盘前 5 段",
              [s["segment_index"] for s in rows1] == [0, 1, 2, 3, 4])

        # 恢复：真实续跑公式（_transcribe_locked 同款）。
        start_index = min(seg_done, len(rows1))
        runner._pushed_progress = []
        writer2 = transcript_store.TranscriptWriter(path, start_index)
        await consume(runner, job, fake_segments(5, 10), start_index,
                      writer2, cancel_after=None)
        writer2.close(sync=True)
        rows2 = transcript_store.read_segments(path)
        indexes2 = [s["segment_index"] for s in rows2]
        print(f"  恢复后首段={runner._pushed_progress[0] if runner._pushed_progress else '-'} "
              f"最终段序号={indexes2}", flush=True)
        check("stage2 恢复后从第 5 段继续（首段序号=6，即 index 5）",
              runner._pushed_progress and runner._pushed_progress[0] == 6,
              f"pushed={runner._pushed_progress}")
        check("stage2 最终 0..9 无重复、无缺失（不是重头重写）",
              indexes2 == list(range(10)), f"indexes={indexes2}")

        # 检查点滞后场景（进程被杀，未跑 finally 检查点）：
        # 磁盘有 5 段但检查点只到 3，重开 writer 必须截断到 3 再续产。
        path2 = Path(directory) / "lag.jsonl"
        w = transcript_store.TranscriptWriter(path2, 0)
        for seg in fake_segments(0, 5):
            w.append({"segment_index": seg.start_ms // 1000,
                      "start_ms": seg.start_ms, "end_ms": seg.end_ms,
                      "text": seg.text, "speaker": ""})
        w.close(sync=True)
        w2 = transcript_store.TranscriptWriter(path2, 3)
        kept = [s["segment_index"] for s in transcript_store.read_segments(path2)]
        w2.close(sync=True)
        check("stage2 检查点滞后时截断多余段再续跑（防重复序号）",
              kept == [0, 1, 2], f"kept={kept}")


# ---------------------------------------------------------------- stage3

class RecordingLLMClient:
    """假 LLM：记录每次调用，stream 调用按块文本里的标记识别块序号。"""

    def __init__(self):
        self.judge_calls = []
        self.generate_calls = []

    def _marker(self, prompt):
        for i in range(10):
            if f"BLOCKMARK{i}" in prompt:
                return i
        return -1

    async def complete_async(self, prompt, max_tokens=4000, temperature=0.2,
                             task_id=""):
        self.judge_calls.append(self._marker(prompt))
        return "值得记。", None  # judge 判定：不是 SKIP

    async def complete_stream_async(self, prompt, on_delta, max_tokens=4000,
                                    temperature=0.2, task_id=""):
        marker = self._marker(prompt)
        self.generate_calls.append(marker)
        if marker == 1 and task_id:
            # 在第 1 块生成期间就发出真实取消标记（等价于点暂停），
            # 给 Redis 写入留出时间，保证 worker 在取下一块前看到它。
            asyncio.create_task(task_state.request_cancel(task_id))
        await asyncio.sleep(0.3)
        text = f"## 片段 {marker}\n* **要点**：这是第 {marker} 块的测试笔记正文，内容足够长。\n"
        on_delta(text[:10])
        on_delta(text[10:])
        return text, None

    def summary(self):
        return {"pool": {"total_tokens": 0}}


async def test_stage3() -> None:
    print("\n=== stage3 笔记生成：LLM 已完成块是否重跑 ===")
    task_id = f"test-stage3-{uuid.uuid4().hex[:8]}"
    chunks = [
        TextChunk(index=i, text=f"BLOCKMARK{i} " + "这是正文内容。" * 60,
                  start_page=i + 1, end_page=i + 1, chapter=f"片段 {i + 1}",
                  approx_chars=500, insufficient=False)
        for i in range(5)
    ]
    client = RecordingLLMClient()
    try:
        await resume.write_chunk_manifest(task_id, chunks)

        # 第一跑：第 1 块生成期间由假 LLM 写真实取消标记（等价于点暂停，
        # complete_stream_async 里那行 create_task）。on_progress 只记录进度。
        def pause_after_two(finished, total):
            print(f"  on_progress finished={finished}/{total}", flush=True)

        notes1 = await read_chunks_resumable(
            client, "测试视频", chunks, task_id,
            prompt_version="video_generate_note", accept_skip=False,
            on_progress=pause_after_two, on_chunk_delta=lambda i, d: None,
            note_language="zh")
        print(f"  第一跑生成调用块={client.generate_calls} 返回笔记块="
              f"{[n.chunk_index for n in notes1]}", flush=True)
        check("stage3 暂停后停下（只跑完前 2 块）",
              client.generate_calls == [0, 1],
              f"calls={client.generate_calls}")
        check("stage3 已完成块 0、1 笔记已落盘",
              resume.load_chunk_note(task_id, 0) is not None
              and resume.load_chunk_note(task_id, 1) is not None)

        # 恢复：真实 resume() 的前置动作是清标记。
        # 先让第一跑残留的 fire-and-forget 写入任务落地（避免落在清标记之后），
        # 再清标记，并断言标记确实已清。
        await asyncio.sleep(0.5)
        await task_state.clear_cancel(task_id)
        print(f"  清标记后 is_cancelled={await task_state.is_cancelled(task_id)}",
              flush=True)

        def no_pause(finished, total):
            pass

        notes2 = await read_chunks_resumable(
            client, "测试视频", chunks, task_id,
            prompt_version="video_generate_note", accept_skip=False,
            on_progress=no_pause, on_chunk_delta=lambda i, d: None,
            note_language="zh")
        print(f"  恢复后生成调用块={client.generate_calls} 返回笔记块="
              f"{[n.chunk_index for n in notes2]}", flush=True)
        check("stage3 恢复只补未完成块 2、3、4（0、1 不重跑）",
              client.generate_calls == [0, 1, 2, 3, 4],
              f"calls={client.generate_calls}")
        check("stage3 恢复后返回全部 5 块且有序",
              [n.chunk_index for n in notes2] == [0, 1, 2, 3, 4])
    finally:
        await task_state.delete_task(task_id)
        await resume.clear_chunk_manifest(task_id)
        shutil.rmtree(resume.note_dir(task_id), ignore_errors=True)


async def main() -> int:
    await test_stage2()
    await test_stage3()
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n=== 汇总：{len(RESULTS) - len(failed)}/{len(RESULTS)} PASS ===")
    for name, ok, detail in RESULTS:
        print(f"  {'PASS' if ok else 'FAIL'}  {name}  {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
