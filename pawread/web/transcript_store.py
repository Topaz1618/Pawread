"""字幕分层的落盘与缓存重建。

**为什么要分层**：字幕是边转写边产出的一长串小段，
每段都写一次 MySQL 会把数据库变成瓶颈；只放内存又怕中途挂掉丢字幕。
所以分三层：

| 层 | 存什么 | 生命周期 |
|---|---|---|
| Redis | 最近的实时段，供播放同步与前端查询 | 短期，带 TTL |
| 磁盘 JSONL | 全部已产出段，逐行追加 | 任务期间与完成之后 |
| MySQL | 只有元数据与检查点 | 长期 |

**磁盘写入是缓冲的**：每段都 `write()` 到 Python 文件缓冲区，
但只在累积到一定条数、或隔了一定时间、或暂停/失败/完成时才
`flush()`（必要时 `fsync()`）。这样每段都有一次便宜的写，
真正的磁盘刷写却是批量的。

**Redis 过期之后**：MySQL 里记着 `file_path`，按路径读 JSONL
重新灌回 Redis 即可，字幕不会丢。

**上游**：`pawread/web/jobs.py`（转录任务读写字幕）。
**下游**：`pawread/web/db.py`（元数据）、`pawread/web/redis_client.py`（缓存）。
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from . import redis_client

#: 累积多少段就刷一次盘。太小则刷写频繁，太大则崩溃时丢得多。
FLUSH_SEGMENT_COUNT = 50

#: 距上次刷盘多少秒也要刷一次。慢速视频靠这条保证字幕不长时间留在缓冲区。
FLUSH_INTERVAL_SECONDS = 2.0


def _to_segment(raw: Any) -> Optional[Dict[str, Any]]:
    """把一行 JSONL 解析成字幕段。

    Args:
        raw: 原文或已解析的对象。

    Returns:
        字幕段字典；无法解析时返回 None。
    """
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


class TranscriptWriter:
    """一个字幕文件的有缓冲写入器。

    **不是线程安全的**，只在事件循环里用（ASR 线程通过队列把段交回来）。

    Attributes:
        path: 目标 JSONL 路径。
        written: 本次打开以来写入的段数。
    """

    def __init__(self, path: Path, start_index: int = 0) -> None:
        """打开文件并定位到断点之后。

        **断点续传时截掉多余的段**：磁盘上可能比检查点写得更远
        （检查点只定期更新），重跑从 `start_index` 开始，
        后面的行必须删掉，否则同一段序号会出现两次。

        Args:
            path: JSONL 路径。不存在时创建。
            start_index: 从第几段开始重新产出。
        """
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        existing = self._read_all()
        kept = [s for s in existing
                if int(s.get("segment_index") or 0) < start_index]
        if len(kept) != len(existing):
            self._rewrite(kept)
        # 以追加模式打开，缓冲区交给操作系统与 Python 管理。
        self._file = open(self.path, "a", encoding="utf-8")
        self.written = 0
        self.since_flush = 0
        #: 最后一段的结束时间，进度估算用。
        self.last_end_ms = int(kept[-1].get("end_ms") or 0) if kept else 0

    # ------------------------------------------------------------ 读

    def _read_all(self) -> List[Dict[str, Any]]:
        """读出文件里已有的全部段。

        Returns:
            段列表，按文件顺序。
        """
        segments: List[Dict[str, Any]] = []
        if not self.path.exists():
            return segments
        with open(self.path, "r", encoding="utf-8") as handle:
            for line in handle:
                segment = _to_segment(line.strip())
                if segment is not None:
                    segments.append(segment)
        return segments

    def _rewrite(self, segments: Iterable[Dict[str, Any]]) -> None:
        """用给定内容整体重写文件（用于截断）。

        Args:
            segments: 保留的段。
        """
        temp = self.path.with_name(f".{self.path.name}.rewrite.tmp")
        with open(temp, "w", encoding="utf-8") as handle:
            for segment in segments:
                handle.write(json.dumps(segment, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, self.path)

    # ------------------------------------------------------------ 写

    def append(self, segment: Dict[str, Any]) -> None:
        """追加一段到缓冲区。

        Args:
            segment: 字幕段。
        """
        self._file.write(json.dumps(segment, ensure_ascii=False) + "\n")
        self.written += 1
        self.since_flush += 1
        self.last_end_ms = int(segment.get("end_ms") or self.last_end_ms)

    def should_flush(self) -> bool:
        """是否满足刷盘条件（条数阈值）。

        Returns:
            累积条数达到阈值返回 True。
        """
        return self.since_flush >= FLUSH_SEGMENT_COUNT

    def flush(self, sync: bool = False) -> None:
        """把缓冲区刷到磁盘。

        Args:
            sync: 是否再执行 `fsync()`（暂停、失败、完成时用，
                过程之中只用 `flush()`）。
        """
        if self._file.closed:
            return
        self._file.flush()
        if sync:
            os.fsync(self._file.fileno())
        self.since_flush = 0

    def close(self, sync: bool = True) -> None:
        """刷盘并关闭。

        Args:
            sync: 关闭前是否 `fsync()`。
        """
        if self._file.closed:
            return
        self.flush(sync=sync)
        self._file.close()

    # ------------------------------------------------------------ 校验

    def finalize(self) -> Dict[str, Any]:
        """完成文件校验并返回元数据。

        **先刷盘并关闭再计算**，否则算到的是旧内容。

        Returns:
            含 `file_path`、`file_bytes`、`file_sha256`、`segment_total`
            的字典。
        """
        self.close(sync=True)
        segments = self._read_all()
        digest = hashlib.sha256()
        with open(self.path, "rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        return {
            "file_path": str(self.path),
            "file_bytes": self.path.stat().st_size,
            "file_sha256": digest.hexdigest(),
            "segment_total": len(segments),
        }


def read_segments(path: Path) -> List[Dict[str, Any]]:
    """读出一个 JSONL 文件里的全部字幕段。

    Args:
        path: JSONL 路径。

    Returns:
        段列表；文件不存在时为空。
    """
    if not path.exists():
        return []
    segments: List[Dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            segment = _to_segment(line.strip())
            if segment is not None:
                segments.append(segment)
    return segments


async def load_cached_segments(task_id: str, path: Path
                               ) -> List[Dict[str, Any]]:
    """取字幕段：Redis 有就用 Redis，没有就从磁盘重建。

    **Redis 过期不是丢数据**：MySQL 记着文件路径，读回来再灌回
    Redis，下次播放同步又走缓存。

    Args:
        task_id: 任务 id（Redis 键的一部分）。
        path: JSONL 路径。

    Returns:
        字幕段列表。
    """
    cached = await redis_client.read_transcript_segments(task_id)
    if cached:
        return [s for raw in cached if (s := _to_segment(raw)) is not None]
    segments = read_segments(path)
    if segments:
        await redis_client.rebuild_transcript_cache(
            task_id,
            [json.dumps(s, ensure_ascii=False) for s in segments])
    return segments


async def segments_for_transcript(transcript: Dict[str, Any]
                                  ) -> List[Dict[str, Any]]:
    """按转录记录取出它的全部字幕段。

    新链路以磁盘 JSONL 为准（`file_path`）；旧任务只把段写进了
    MySQL，`file_path` 为空时回退到 `video_segment` 表，两种数据都
    能读出来。

    Args:
        transcript: `video_transcript` 记录。

    Returns:
        字幕段列表，按段序号升序。
    """
    from . import db

    file_path = (transcript.get("file_path") or "").strip()
    if file_path:
        return read_segments(Path(file_path))
    return await db.list_video_segments(int(transcript["id"]))


def _translation_path(transcript_path: Path, language: str) -> Path:
    """译文文件的路径：与字幕同目录，后缀换成目标语言。

    Args:
        transcript_path: 字幕 JSONL 路径。
        language: 目标语言。

    Returns:
        译文 JSONL 路径。
    """
    return transcript_path.parent / f".{transcript_path.stem}.{language}.translations.jsonl"


def read_translations(transcript_path: Path,
                      language: str) -> Dict[int, str]:
    """读出已有的译文。

    Args:
        transcript_path: 字幕 JSONL 路径。
        language: 目标语言。

    Returns:
        `{段序号: 译文}`。
    """
    path = _translation_path(transcript_path, language)
    result: Dict[int, str] = {}
    for entry in read_segments(path):
        try:
            result[int(entry["segment_index"])] = str(entry["text"] or "")
        except (KeyError, TypeError, ValueError):
            continue
    return result


def append_translation(transcript_path: Path, language: str,
                       segment_index: int, text: str) -> None:
    """追加一条译文并立即刷盘。

    **逐条刷盘是有意的**：翻译批次之间有长时间等待，
    不刷盘的话这一行会留在缓冲区里直到进程退出。

    Args:
        transcript_path: 字幕 JSONL 路径。
        language: 目标语言。
        segment_index: 段序号。
        text: 译文。
    """
    path = _translation_path(transcript_path, language)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"segment_index": segment_index,
                                 "text": text}, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
