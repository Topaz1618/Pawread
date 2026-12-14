"""视频笔记的读取链路。

**职责**：把 `video` / `user_video` / `video_transcript` / `video_note`
读成页面需要的条目，并做与书籍完全一致的访问校验。

**权限规则与书籍一致**（docs/book-ownership-business-logic.md）：

- 有一行 `user_id = 公共库`（`0`）且未软删 —— 人人都能看；
- 有一行 `user_id = 当前用户` 且未软删 —— 他自己关联的视频；
- 有一行 `visibility = public` 且未软删 —— 别人公开出来的视频。

笔记的可见性另有一条：公开的前提是所属视频也公开。

**与书籍分开在哪**：书籍的条目来自 `book` / `note`，
这里的条目来自 `video` / `video_note`；两者共享的是
`reading_task` 任务表、CAS 存储和 LLM 引擎，而不是业务行。

**上游**：`pawread/web/handlers.py`、`pawread/web/api.py`。
**下游**：`pawread/web/db.py`。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from . import db, transcript_store
from .orm import PUBLIC_OWNER_ID


async def video_is_accessible(video: Dict[str, Any], owner_id: int) -> bool:
    """判断当前用户能不能看这个视频。

    判据是 `user_video`，不是 `video.owner_id`，与书籍一致。

    Args:
        video: MySQL `video` 表的记录。
        owner_id: 当前用户 id。未登录时传 `0`。

    Returns:
        能看返回 True。
    """
    video_id = int(video.get("id") or 0)
    if not video_id:
        return False
    return await db.video_is_accessible(video_id, owner_id)


async def resolve_accessible_video(reference: str, owner_id: int
                                   ) -> Optional[Dict[str, Any]]:
    """按 URL 标识查视频，并校验当前用户能不能看。

    Args:
        reference: URL 里的视频标识，即 `video.id`。
        owner_id: 当前用户 id。未登录时传 `0`。

    Returns:
        视频条目；解析不了或无权查看时返回 None。
    """
    text = (reference or "").strip()
    if not text.isdigit():
        return None
    video = await db.fetch_video(int(text))
    if video is None:
        return None
    if not await video_is_accessible(video, owner_id):
        return None

    links = await db.list_video_user_videos(int(video["id"]))
    my_link = next((link for link in links
                    if owner_id and int(link["user_id"]) == owner_id), None)
    is_public = any(
        int(link["user_id"]) == PUBLIC_OWNER_ID
        or link.get("visibility") == "public"
        for link in links)

    transcripts = await db.list_video_transcripts(int(video["id"]))
    notes = await db.list_video_notes(int(video["id"]))
    completed = sorted(
        (n for n in notes if n.get("status") == "complete"),
        key=lambda n: n.get("id", 0),
    )
    chosen = completed[-1] if completed else None

    # 字幕片段：优先取已完成的那条转录，否则取最新一条。
    # **没有指定哪一版时取段数最多的那条**：旧任务可能留下只有几段的
    # 半截转录，按 id 取最新会让页面显示一版残缺字幕。
    transcripts_complete = sorted(
        (t for t in transcripts if t.get("status") == "complete"),
        key=lambda t: t.get("id", 0),
    )
    transcript_for_segments = (transcripts_complete[-1] if transcripts_complete
                               else (transcripts[-1] if transcripts else None))
    segments: List[Dict[str, Any]] = []
    if transcript_for_segments is not None:
        segments = await transcript_store.segments_for_transcript(
            transcript_for_segments)
        candidates = transcripts_complete or transcripts
        for other in candidates:
            if int(other["id"]) == int(transcript_for_segments["id"]):
                continue
            other_segments = await transcript_store.segments_for_transcript(
                other)
            if len(other_segments) > len(segments):
                transcript_for_segments, segments = other, other_segments
        segments = _with_translations(segments, transcript_for_segments)

    return {
        "reference": str(video["id"]),
        "mysql_id": int(video["id"]),
        "title": video.get("title") or "",
        "file_format": (video.get("file_format") or "").upper(),
        "file_bytes": int(video.get("file_bytes") or 0),
        "duration_ms": int(video.get("duration_ms") or 0),
        # 元数据胶囊要显示上传日期；没有记录时前端退回「今天」。
        "created_time": str(video.get("created_time") or ""),
        "has_audio": bool(video.get("has_audio")),
        "has_subtitle": bool(video.get("has_subtitle")),
        "is_mine": bool(my_link) and not my_link.get("is_deleted"),
        "is_public": is_public,
        "user_visibility": (my_link or {}).get("visibility") or "private",
        "transcripts": transcripts,
        "segments": segments,
        "notes": notes,
        "has_note": chosen is not None,
        "note_id": (chosen or {}).get("id"),
        "note_language": (chosen or {}).get("language") or "",
        "note_path": (chosen or {}).get("file_path") or "",
    }


async def list_accessible_videos(owner_id: int) -> List[Dict[str, Any]]:
    """列出当前用户可访问的视频。

    Args:
        owner_id: 当前用户 id。未登录时传 `0`。

    Returns:
        视频条目列表，按 id 升序。每条含 `reference`、`title`、
        `is_mine`、`is_public` 与笔记状态。
    """
    videos = await db.list_accessible_videos(owner_id)
    entries: List[Dict[str, Any]] = []
    for video in videos:
        video_id = int(video["id"])
        links = await db.list_video_user_videos(video_id)
        is_mine = any(owner_id and int(link["user_id"]) == owner_id
                      and not link.get("is_deleted") for link in links)
        is_public = any(
            int(link["user_id"]) == PUBLIC_OWNER_ID
            or link.get("visibility") == "public"
            for link in links)
        notes = await db.list_video_notes(video_id)
        completed = sorted(
            (n for n in notes if n.get("status") == "complete"),
            key=lambda n: n.get("id", 0),
        )
        chosen = completed[-1] if completed else None
        entries.append({
            "reference": str(video_id),
            "mysql_id": video_id,
            "title": video.get("title") or "",
            "file_format": (video.get("file_format") or "").upper(),
            "file_bytes": int(video.get("file_bytes") or 0),
            "duration_ms": int(video.get("duration_ms") or 0),
            "created_time": str(video.get("created_time") or ""),
            "is_mine": is_mine,
            "is_public": is_public,
            "has_note": chosen is not None,
            "note_language": (chosen or {}).get("language") or "",
        })
    entries.sort(key=lambda item: item["mysql_id"])
    return entries


def _with_translations(segments: List[Dict[str, Any]],
                       transcript: Dict[str, Any]) -> List[Dict[str, Any]]:
    """把译文并进字幕段，前端每段只读一个结构。

    Args:
        segments: 字幕段列表。
        transcript: 转录记录（含 `file_path` 与语言）。

    Returns:
        带 `translated_text` 的段列表。
    """
    from pathlib import Path

    file_path = (transcript.get("file_path") or "").strip()
    if not file_path:
        return segments
    translations = transcript_store.read_translations(
        Path(file_path), transcript.get("language") or "")
    if not translations:
        return segments
    merged: List[Dict[str, Any]] = []
    for segment in segments:
        item = dict(segment)
        item["translated_text"] = translations.get(
            int(item.get("segment_index") or 0), "")
        merged.append(item)
    return merged
