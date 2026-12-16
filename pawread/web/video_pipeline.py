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


def _normalize_language(value: Any) -> str:
    """把旧语言别名统一到项目语言代码 —— `cn` 归一化成 `zh`。"""
    code = str(value or "").strip().lower()
    return "zh" if code in {"cn", "zh-cn", "zh-hans"} else code


async def _merge_running_tasks(video_id: int, owner_id: int,
                               entries: List[Dict[str, Any]]
                               ) -> List[Dict[str, Any]]:
    """把当前用户还在跑的任务并进下拉框条目。

    与 pawnotes 的 `list_note_versions` 一致：**同视频同用户同语言
    只保留一条**。进行中的任务优先，已经完成的笔记作为后备。
    别人的任务不显示；视频级字幕仍然共享，不受这里过滤影响。

    Args:
        video_id: 视频 id。
        owner_id: 当前用户 id；`0` 表示未登录。
        entries: 已有笔记条目。

    Returns:
        按语言去重后的条目列表，进行中的任务排在最前。
    """
    from . import task_state

    # 只有删除/取消释放名额；完成、暂停、失败、中断仍算这一语言的
    # 已存在任务，显示层也要把它们当作一条可切换记录。
    terminal = {"cancelled"}
    running: List[Dict[str, Any]] = []
    try:
        tasks = await task_state.list_all_tasks()
    except Exception:  # noqa: BLE001 - Redis 不可用时只显示已有笔记
        tasks = []
    for task in tasks:
        try:
            if int(task.get("video_id") or 0) != video_id:
                continue
        except (TypeError, ValueError):
            continue
        if task.get("is_deleted") or (task.get("state") or "") in terminal:
            continue
        task_owner = int(task.get("owner_id") or 0)
        # 只列当前用户的任务，和笔记列表的可见性保持一致。
        # 未登录时 owner_id 是 0：只放 owner 0 的任务（与任务列表
        # 接口对匿名请求的口径一致），不能因为未登录就全跳过，
        # 否则视频页初始条目为空、进度卡绑不到任何任务。
        if task_owner != owner_id:
            continue
        note_id = task.get("note_id") or task.get("video_note_id") or ""
        running.append({
            "id": int(note_id) if str(note_id).isdigit() else 0,
            "language": _normalize_language(task.get("note_language")),
            "status": "running",
            "visibility": "private",
            "owner_id": task_owner,
            "is_mine": True,
            "contributor_id": 0,
            "created_time": str(task.get("created_time") or ""),
            "completed_time": "",
            "task_id": task.get("id") or "",
            "detail_key": task.get("detail_key") or "",
            "state": task.get("state") or "",
            "progress": int(task.get("overall_progress") or task.get("progress") or 0),
        })

    running.sort(key=lambda item: item.get("created_time") or "", reverse=True)
    running_by_language: Dict[str, Dict[str, Any]] = {}
    for entry in running:
        running_by_language.setdefault(entry["language"], entry)
    note_by_language: Dict[str, Dict[str, Any]] = {}
    for entry in entries:
        language = _normalize_language(entry.get("language"))
        entry["language"] = language
        # 已经放进 entries 的都是可读笔记：自己的任何状态，
        # 或别人已完成的公开笔记。同一语言下自己的记录优先。
        owner = int(entry.get("owner_id") or 0)
        if owner != owner_id and entry.get("visibility") != "public":
            continue
        note_by_language.setdefault(language, entry)

    result = list(running_by_language.values())
    result.extend(entry for language, entry in note_by_language.items()
                  if language not in running_by_language)
    return result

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
    # 下拉框要列全部笔记（含其他语言、别人公开的），每项带
    # 展示需要的字段：语言、状态、所有者、可见性、时间。
    note_entries = []
    #: 笔记 id -> 文件路径。note_entries 只带展示字段，路径单独留一份。
    note_paths: Dict[Any, str] = {}
    for note in sorted(notes, key=lambda n: n.get("id", 0), reverse=True):
        owner = note.get("user_id") or 0
        # 别人只有「已完成且公开」的笔记能作为版本显示；
        # 别人的进行中/失败笔记和任务都不能伪装成可选笔记版本。
        is_mine_note = bool(owner_id) and owner == owner_id
        is_public_note = (note.get("visibility") == "public"
                          and note.get("status") == "complete")
        is_public_library = owner == PUBLIC_OWNER_ID \
            and note.get("status") == "complete"
        if not (is_mine_note or is_public_note or is_public_library):
            continue
        note_paths[note.get("id")] = note.get("file_path") or ""
        note_entries.append({
            "id": note.get("id"),
            "language": _normalize_language(note.get("language")),
            "status": note.get("status") or "",
            "visibility": note.get("visibility") or "private",
            "owner_id": owner,
            "is_mine": is_mine_note,
            "contributor_id": note.get("contributor_id") or 0,
            "created_time": note.get("created_time") or "",
            "completed_time": note.get("completed_time") or "",
        })

    # **进行中的任务也要列出来**：它可能还没有 video_note 行
    # （或只有一条 partial），但用户点了「提取字幕」后最想看的就是
    # 它的进度。与 list_note_versions 的做法一致：按语言去重，
    # 进行中的排在最前面。
    note_entries = await _merge_running_tasks(
        int(video["id"]), owner_id, note_entries)

    # 默认打开哪一份：优先当前用户自己已完成的，其次任何可读的已完成，
    # 都没有时取列表第一项（进行中的也能看到流式进度）。
    # **按语言不区分用户会打开别人的笔记**：自己生成的那份才是
    # 用户最可能想看的。
    mine_complete = [entry for entry in note_entries
                     if entry["is_mine"] and entry["status"] == "complete"]
    any_complete = [entry for entry in note_entries
                    if entry["status"] == "complete"]
    chosen = (mine_complete or any_complete or note_entries or [None])[0]

    # 字幕片段：优先取已完成的那条转录，否则取最新一条。
    # **没有指定哪一版时取段数最多的那条**：旧任务可能留下只有几段的
    # 半截转录，按 id 取最新会让页面显示一版残缺字幕。
    segments = await transcript_segments(int(video["id"]))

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
        "notes": note_entries,
        # **has_note 只表示有已完成的笔记**：进行中的任务还要看进度卡，
        # 前端据此决定是否一开始就隐藏它。
        "has_note": bool(chosen and chosen.get("status") == "complete"),
        "note_id": (chosen or {}).get("id"),
        "note_language": (chosen or {}).get("language") or "",
        "note_path": note_paths.get((chosen or {}).get("id"), ""),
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
        translated_text = translations.get(
            int(item.get("segment_index") or 0), "")
        # 译文与原文完全相同（同语种翻译）时前端会渲染成两行相同字幕，
        # 这里直接抹掉，历史已落盘的同语种译文也不再展示第二行。
        if translated_text and translated_text.strip() == (
                item.get("text") or "").strip():
            translated_text = ""
        item["translated_text"] = translated_text
        merged.append(item)
    return merged


async def transcript_segments(video_id: int) -> List[Dict[str, Any]]:
    """取出一个视频当前最完整的字幕段（含译文）。

    **字幕是视频级的内容，与任务和用户无关**：所有语言任务共用同一条
    转录。优先取已完成的转录，仍有多条时取段数最多的那条 ——
    旧任务可能留下只有几段的半截转录，按 id 取最新反而会显示残缺字幕。

    Args:
        video_id: 视频 id。

    Returns:
        字幕段列表，按段序号升序；没有转录时为空。
    """
    transcripts = await db.list_video_transcripts(video_id)
    if not transcripts:
        return []
    complete = sorted(
        (t for t in transcripts if t.get("status") == "complete"),
        key=lambda t: t.get("id", 0))
    chosen = complete[-1] if complete else transcripts[-1]
    segments = await transcript_store.segments_for_transcript(chosen)
    for other in complete or transcripts:
        if int(other["id"]) == int(chosen["id"]):
            continue
        other_segments = await transcript_store.segments_for_transcript(other)
        if len(other_segments) > len(segments):
            chosen, segments = other, other_segments
    return _with_translations(segments, chosen)
