# -*- coding: utf-8 -*-
"""独立运行的字幕提取 demo：传一个视频文件路径即可提取字幕。

不启动 Web 服务、不连数据库、不连 Redis，直接调用
``pawread/web/transcribe.py`` 的真实提取实现：

1. 先探测视频内嵌字幕流，有则逐段 demux 提取；
2. 没有内嵌字幕时，解出音轨并用 Faster-Whisper 逐段识别；
3. 每提取一段就打印一段，并可写入 JSONL 文件。

用法示例：

```bash
cd /Users/topaz/Projects/Pawread-video-notes

# 提取前 20 段快速验证（内嵌字幕和 ASR 都适用）
/Users/topaz/Projects/py311/bin/python tools/demo_extract_subtitles.py \
    data/books/d8/d866490e6fff0f2d250be1cfc984b2a7af89a46b1294bf9589ed7129ce538b5e.mov \
    --limit 20

# 完整提取并保存为 JSONL（一行一段）
/Users/topaz/Projects/py311/bin/python tools/demo_extract_subtitles.py \
    /path/to/video.mp4 --output subtitles.jsonl

# 强制指定 ASR 语言（只对无内嵌字幕的视频生效）
/Users/topaz/Projects/py311/bin/python tools/demo_extract_subtitles.py \
    /path/to/video.mp4 --language zh
```

每行输出格式：``[序号] start_ms-end_ms text``
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path

# 让脚本从仓库根目录运行时能导入 pawread 包。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pawread.web.transcribe import (  # noqa: E402
    TranscriptionUnavailable,
    choose_subtitle_stream,
    extract_audio_track,
    extract_embedded_subtitles,
    probe_media_info,
    probe_subtitle_streams,
    transcribe_speech,
)


def _print_segment(index: int, segment, output_handle) -> None:
    """打印并保存一段字幕（序号从 0 开始）。"""
    print(f"[{index}] {segment.start_ms}-{segment.end_ms} {segment.text}", flush=True)
    if output_handle is not None:
        output_handle.write(json.dumps({
            "segment_index": index,
            "start_ms": segment.start_ms,
            "end_ms": segment.end_ms,
            "text": segment.text,
            "speaker": segment.speaker,
        }, ensure_ascii=False) + "\n")
        output_handle.flush()


async def main_async() -> int:
    """解析参数并按优先级提取字幕：内嵌字幕优先，其次语音识别。"""
    parser = argparse.ArgumentParser(description="提取视频字幕（独立 demo）")
    parser.add_argument("video", help="视频文件路径，如 .mp4 / .mkv / .mov")
    parser.add_argument("--language", default="",
                        help="ASR 语言代码，如 zh/en/ja；空=按视频语言或自动检测")
    parser.add_argument("--limit", type=int, default=0,
                        help="只提取前 N 段（0=全部），快速验证用")
    parser.add_argument("--output", default="",
                        help="可选：字幕 JSONL 输出路径（一行一段）")
    args = parser.parse_args()

    video_path = Path(args.video)
    if not video_path.is_file():
        print(f"错误：视频文件不存在：{video_path}", file=sys.stderr)
        return 2

    started_at = time.monotonic()
    output_handle = open(args.output, "w", encoding="utf-8") if args.output else None
    try:
        # 第一步：探测字幕流与媒体信息，和正式任务走同一套代码。
        streams = await asyncio.to_thread(probe_subtitle_streams, video_path)
        media = await asyncio.to_thread(probe_media_info, video_path)
        print(f"媒体信息：{media}")
        print(f"内嵌字幕流：{streams}")

        language = args.language or media.get("language") or ""
        stream = choose_subtitle_stream(streams, [language, args.language])
        count = 0

        if stream is not None:
            # 第二步（优先路径）：有内嵌字幕，直接逐段 demux，不用模型。
            print(f"使用内嵌字幕流 index={stream['index']} language={stream['language']}")
            async for segment in extract_embedded_subtitles(video_path, stream["index"]):
                _print_segment(count, segment, output_handle)
                count += 1
                if args.limit and count >= args.limit:
                    break
        else:
            # 第二步（兜底路径）：没有字幕就解音轨，再逐段语音识别。
            print("没有内嵌字幕，改走 ASR 语音识别")
            with tempfile.TemporaryDirectory() as temp_dir:
                audio_path = Path(temp_dir) / "audio.wav"
                await asyncio.to_thread(extract_audio_track, video_path, audio_path)

                def should_stop() -> bool:
                    """达到 --limit 时让识别提前停止。"""
                    return bool(args.limit and count >= args.limit)

                async for segment in transcribe_speech(
                        audio_path, language=args.language,
                        should_stop=should_stop):
                    _print_segment(count, segment, output_handle)
                    count += 1
                    if args.limit and count >= args.limit:
                        break

        elapsed_seconds = round(time.monotonic() - started_at, 2)
        print(f"完成：共 {count} 段，用时 {elapsed_seconds} 秒")
        return 0
    except TranscriptionUnavailable as exc:
        print(f"缺少可选依赖：{exc}", file=sys.stderr)
        return 3
    finally:
        if output_handle is not None:
            output_handle.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main_async()))
