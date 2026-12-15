# -*- coding: utf-8 -*-
"""测试：同一视频的中、英文笔记任务是并行还是串行。

骨架与真实链路一致，不调用真实 LLM：
  真实链路  JobRunner._transcribe（提取锁只保护写字幕 JSONL）
           -> _finish_transcript / _reuse_transcript（标记 complete）
           -> _translate_subtitles（补译文）
           -> _read_video_note（流式生成笔记，逐块发 note_delta）

本脚本只把最后两步换成假实现（sleep + 输出 t1/t2），
其余全部走真实代码：真实的 _reuse_transcript、真实的
_book_lock_key（按所有者+书籍+笔记语言分锁）、真实的两个 Job。

判定标准：
  两个任务的 t1/t2 输出在时间上交错重叠  => 并行
  一个任务全部输出完另一个才开始          => 串行

运行：
  /Users/topaz/Projects/py311/bin/python tools/test_two_languages_parallel.py
"""
import asyncio
import sys
import time

sys.path.insert(0, ".")

from pawread.web.jobs import Job, JobRunner

START = time.monotonic()


def stamp() -> float:
    return time.monotonic() - START


def main_runner() -> JobRunner:
    runner = JobRunner()

    async def fake_set_state(job, state, progress=None, detail="", **kwargs):
        # 真实 _set_state 写 Redis/MySQL 并广播；测试里只记录状态切换时刻。
        print(f"[{stamp():6.2f}s] {job.task_id} lang={job.note_language} "
              f"state={state}", flush=True)

    async def fake_translate_subtitles(job, transcript_id, transcript_path):
        # 真实实现是逐批调 LLM 翻字幕，这里用 sleep 代替，耗时 3 秒。
        print(f"[{stamp():6.2f}s] {job.task_id} lang={job.note_language} "
              f"translate_start", flush=True)
        await asyncio.sleep(3)
        print(f"[{stamp():6.2f}s] {job.task_id} lang={job.note_language} "
              f"translate_done", flush=True)

    async def fake_read_video_note(job, transcript_id):
        # 真实实现是 read_chunks_resumable + on_chunk_delta 流式推送，
        # 这里输出 6 个 tick 模拟流式增量，每个 tick 间隔 0.5 秒。
        print(f"[{stamp():6.2f}s] {job.task_id} lang={job.note_language} "
              f"note_start", flush=True)
        for tick in range(1, 7):
            await asyncio.sleep(0.5)
            print(f"[{stamp():6.2f}s] {job.task_id} lang={job.note_language} "
                  f"t{tick}", flush=True)
        print(f"[{stamp():6.2f}s] {job.task_id} lang={job.note_language} "
              f"note_done", flush=True)

    runner._set_state = fake_set_state
    runner._translate_subtitles = fake_translate_subtitles
    runner._read_video_note = fake_read_video_note
    return runner


async def run_one(runner: JobRunner, job: Job, transcript: dict) -> None:
    # 走真实的 _reuse_transcript（等锁任务字幕完成后复用并生成笔记的路径）。
    await runner._reuse_transcript(job, transcript, "und")


async def main() -> None:
    runner = main_runner()

    job_zh = Job("task-zh", "1213 测试视频", owner_id=1, note_language="zh")
    job_en = Job("task-en", "1213 测试视频", owner_id=1, note_language="en")
    job_zh.video_id = 1
    job_en.video_id = 1

    print("=== 书级锁键（同语言串行、不同语言不同锁） ===")
    print(f"  zh: {runner._book_lock_key(job_zh)}")
    print(f"  en: {runner._book_lock_key(job_en)}")
    print(f"  相同={runner._book_lock_key(job_zh) == runner._book_lock_key(job_en)}"
          "（False 表示两个语言不会互相等锁）")
    print()

    transcript = {"id": 23, "file_path": "/tmp/und.jsonl", "segment_total": 53}

    print("=== 同时启动中文 + 英文两个任务（asyncio.gather 并发） ===")
    started = time.monotonic()
    await asyncio.gather(
        run_one(runner, job_zh, transcript),
        run_one(runner, job_en, transcript),
    )
    total = time.monotonic() - started

    # 每个任务单独跑需要 3 秒翻译 + 6*0.5 秒笔记 = 6 秒；
    # 并行时总耗时约 6 秒，串行时约 12 秒。
    print()
    print(f"=== 总耗时 {total:.2f}s ===")
    print("  单任务耗时 = 3s 翻译 + 3s 笔记 = 6s")
    if total < 8:
        print("  判定：总耗时约等于单任务耗时 => 两个语言并行处理")
    else:
        print("  判定：总耗时约为单任务 2 倍 => 两个语言串行处理")


if __name__ == "__main__":
    asyncio.run(main())
