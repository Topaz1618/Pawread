# -*- coding: utf-8 -*-
"""完全独立的字幕提取 demo（单文件，不 import 本项目任何模块）。

异步链路（没有同步 yield 生成器喂回调）：
1. 内嵌字幕：同步 demux 仍在线程池逐段 `next()`，事件循环用
   `async for` 逐段消费，每段 `await` 到后才处理下一段；
2. ASR：工作线程迭代 faster-whisper 生成器，用
   `call_soon_threadsafe` 把每段投进队列，事件循环 `await queue.get()`
   逐段取到，再由 `async for` 产出（`async def` + `yield` 的异步生成器）。

依赖：
    pip install av faster-whisper

用法：
    python demo_extract_subtitles_standalone.py 视频.mp4 --limit 20
    python demo_extract_subtitles_standalone.py 视频.mp4 --output out.jsonl
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import AsyncIterator, Callable, List, Optional


@dataclasses.dataclass
class Segment:
    """一条字幕：毫秒起止时间 + 文本。"""
    start_ms: int
    end_ms: int
    text: str


def probe_subtitle_streams(file_path: Path) -> List[dict]:
    """列出容器里的字幕流（只读元信息，不解码）。同步函数，由调用方丢线程池。"""
    import av
    streams = []
    with av.open(str(file_path)) as container:
        for stream in container.streams:
            if stream.type != "subtitle":
                continue
            metadata = stream.metadata or {}
            streams.append({
                "language": metadata.get("language", "und") or "und",
                "codec": stream.codec_context.name or "",
                "index": stream.index,
            })
    return streams


def probe_media_info(file_path: Path) -> dict:
    """读时长/语言/有无音轨字幕轨。同步函数，由调用方丢线程池。"""
    import av
    info = {"duration_ms": 0, "width": 0, "height": 0,
            "has_audio": False, "has_subtitle": False, "language": "und"}
    with av.open(str(file_path)) as container:
        if container.duration:
            info["duration_ms"] = int(container.duration / 1000)
        for stream in container.streams:
            if stream.type == "video" and not info["width"]:
                info["width"] = int(stream.codec_context.width or 0)
                info["height"] = int(stream.codec_context.height or 0)
            elif stream.type == "audio":
                info["has_audio"] = True
                language = (stream.metadata or {}).get("language", "")
                if language and info["language"] == "und":
                    info["language"] = language
            elif stream.type == "subtitle":
                info["has_subtitle"] = True
    return info


def choose_subtitle_stream(streams: List[dict],
                           preferred_languages: List[str]) -> Optional[dict]:
    """按语言偏好选一条字幕流；都没有时用第一条。"""
    if not streams:
        return None
    for language in preferred_languages:
        if not language:
            continue
        for stream in streams:
            if stream["language"].startswith(language):
                return stream
    return streams[0]


def clean_text(text: str) -> str:
    """去换行、压缩空白。"""
    return " ".join((text or "").split())


def frame_text(frame) -> str:
    """取字幕帧正文：ASS/SSA 用 plaintext，SRT/mov_text 用 text。"""
    plain = getattr(frame, "plaintext", None)
    if plain:
        return str(plain)
    return str(getattr(frame, "text", "") or "")


def _sync_extract_embedded(file_path: Path, stream_index: int):
    """同步逐段产出内嵌字幕的内部生成器（只能在工作线程里 next()）。"""
    import av
    with av.open(str(file_path)) as container:
        stream = container.streams[stream_index]
        for packet in container.demux(stream):
            for frame in packet.decode():
                start_s = (frame.pts or 0) * float(frame.time_base or 1)
                end_s = start_s + float(frame.duration or 0) * float(frame.time_base or 1)
                text = clean_text(frame_text(frame))
                if not text:
                    continue
                yield Segment(int(start_s * 1000),
                              int(end_s * 1000) or int(start_s * 1000), text)


async def extract_embedded(file_path: Path, stream_index: int) -> AsyncIterator[Segment]:
    """异步生成器：每段先 `await` 线程池取一段，再 yield 给 `async for`。

    同步解码留在工作线程，事件循环只在等下一段时挂起，不会被卡住。
    """
    iterator = iter(_sync_extract_embedded(file_path, stream_index))

    def next_segment() -> Optional[Segment]:
        """在工作线程里取一段；取完返回 None。"""
        try:
            return next(iterator)
        except StopIteration:
            return None

    try:
        while True:
            segment = await asyncio.to_thread(next_segment)
            if segment is None:
                break
            yield segment
    finally:
        close = getattr(iterator, "close", None)
        if close is not None:
            close()


def extract_audio_sync(file_path: Path, target: Path, sample_rate: int = 16000) -> int:
    """解出 16kHz 单声道 WAV，返回时长毫秒；无音轨返回 0。同步，由调用方丢线程池。"""
    import av
    written_ms = 0
    with av.open(str(file_path)) as container:
        audio = next((s for s in container.streams if s.type == "audio"), None)
        if audio is None:
            return 0
        output = av.open(str(target), mode="w", format="wav")
        out_stream = output.add_stream("pcm_s16le", rate=sample_rate)
        out_stream.layout = "mono"
        resampler = av.AudioResampler(format="s16", layout="mono", rate=sample_rate)
        for frame in container.decode(audio):
            for converted in resampler.resample(frame):
                for packet in out_stream.encode(converted):
                    output.mux(packet)
            written_ms += int(float(frame.duration or 0) * float(frame.time_base or 0) * 1000)
        for packet in out_stream.encode(None):
            output.mux(packet)
        output.close()
    return written_ms


LANGUAGE_ALIASES = {
    "cn": "zh", "zh-cn": "zh", "zh-hans": "zh", "zh-hant": "zh",
    "tw": "zh", "jp": "ja", "kr": "ko", "eng": "en", "zho": "zh",
    "chi": "zh", "jpn": "ja", "kor": "ko",
}


def whisper_language(language: str) -> Optional[str]:
    """把项目语言代码折成 Whisper 只认的代码；auto/空返回 None。"""
    code = (language or "").strip().lower()
    if not code or code in ("auto", "und", "unknown", "mul", "zxx"):
        return None
    return LANGUAGE_ALIASES.get(code, code).split("-")[0]


_MODEL = None
_MODEL_LOCK = threading.Lock()


def load_model():
    """线程安全地加载一次共享 Whisper 模型。同步，由调用方丢线程池。"""
    global _MODEL
    from faster_whisper import WhisperModel
    with _MODEL_LOCK:
        if _MODEL is None:
            _MODEL = WhisperModel(
                os.environ.get("PAWREAD_ASR_MODEL", "small"),
                device=os.environ.get("PAWREAD_ASR_DEVICE", "cpu"),
                compute_type=os.environ.get("PAWREAD_ASR_COMPUTE_TYPE", "int8"),
            )
    return _MODEL


def _transcribe_worker(audio_path: Path, language: str,
                       queue: asyncio.Queue,
                       loop: asyncio.AbstractEventLoop,
                       should_stop: Optional[Callable[[], bool]]) -> None:
    """在工作线程里迭代 faster-whisper 生成器，逐段投回事件循环队列。"""
    def put(item) -> None:
        """队列不是线程安全的，必须经 call_soon_threadsafe 转交。"""
        loop.call_soon_threadsafe(queue.put_nowait, item)

    try:
        model = load_model()
        segments, _info = model.transcribe(
            str(audio_path), language=whisper_language(language),
            beam_size=5, vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 500})
        for seg in segments:
            if should_stop is not None and should_stop():
                break
            text = (seg.text or "").strip()
            if not text:
                continue
            put(("segment",
                 Segment(int(seg.start * 1000), int(seg.end * 1000), text)))
        put(("done", None))
    except BaseException as exc:  # noqa: BLE001 - 异常也要跨线程传回事件循环
        put(("error", exc))


async def transcribe_stream(audio_path: Path, language: str,
                            should_stop: Optional[Callable[[], bool]] = None,
                            ) -> AsyncIterator[Segment]:
    """异步生成器：`await queue.get()` 取到一段才 yield 一段。"""
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()
    worker = loop.run_in_executor(
        None, _transcribe_worker, audio_path, language, queue, loop, should_stop)
    try:
        while True:
            kind, payload = await queue.get()
            if kind == "segment":
                yield payload
            elif kind == "done":
                break
            else:
                raise payload
    finally:
        await worker


async def main_async() -> int:
    """命令行入口：探测 -> 内嵌优先，否则解音轨走 ASR -> async for 逐段处理。"""
    parser = argparse.ArgumentParser(description="独立字幕提取 demo（单文件，异步链路）")
    parser.add_argument("video", help="视频文件路径")
    parser.add_argument("--language", default="", help="ASR 语言，如 zh/en；空=自动")
    parser.add_argument("--limit", type=int, default=0, help="只取前 N 段，0=全部")
    parser.add_argument("--output", default="", help="可选 JSONL 输出路径")
    args = parser.parse_args()

    video = Path(args.video)
    if not video.is_file():
        print(f"错误：文件不存在：{video}", file=sys.stderr)
        return 2

    started = time.monotonic()
    handle = open(args.output, "w", encoding="utf-8") if args.output else None
    count = 0

    def emit(segment: Segment) -> None:
        """段到达即打印一行，并可同步写入 JSONL。一次只收单个 Segment。"""
        nonlocal count
        print(f"[{count}] {segment.start_ms}-{segment.end_ms} {segment.text}", flush=True)
        if handle is not None:
            handle.write(json.dumps({
                "segment_index": count, "start_ms": segment.start_ms,
                "end_ms": segment.end_ms, "text": segment.text,
            }, ensure_ascii=False) + "\n")
            handle.flush()
        count += 1

    def reached_limit() -> bool:
        """达到 --limit 段数（0 表示不限）。"""
        return bool(args.limit and count >= args.limit)

    try:
        media = await asyncio.to_thread(probe_media_info, video)
        streams = await asyncio.to_thread(probe_subtitle_streams, video)
        print(f"媒体信息：{media}")
        print(f"内嵌字幕流：{streams}")
        stream = choose_subtitle_stream(
            streams, [args.language or media.get("language") or "", args.language])

        if stream is not None:
            print(f"使用内嵌字幕流 index={stream['index']} language={stream['language']}")
            async for segment in extract_embedded(video, stream["index"]):
                emit(segment)
                if reached_limit():
                    break
        else:
            print("没有内嵌字幕，改走 ASR")
            with tempfile.TemporaryDirectory() as tmp:
                audio_path = Path(tmp) / "audio.wav"
                audio_ms = await asyncio.to_thread(
                    extract_audio_sync, video, audio_path)
                if audio_ms <= 0:
                    print("错误：视频没有音轨，也没有字幕", file=sys.stderr)
                    return 1
                async for segment in transcribe_stream(
                        audio_path, args.language, should_stop=reached_limit):
                    emit(segment)
                    if reached_limit():
                        break
        print(f"完成：共 {count} 段，用时 {round(time.monotonic() - started, 2)} 秒")
        return 0
    finally:
        if handle is not None:
            handle.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main_async()))
