"""调用视频页 Reset 按钮背后的 HTTP 接口，重置指定视频的派生状态。

前端按钮实际发送：

    POST /api/videos/<video_id>/reset-state

服务端会删除：

1. 该视频已登记在 MySQL 里的字幕文件与笔记文件；
2. `data/video_transcripts/<video_id>/` 和所有
   `data/video_notes/<user_id>/<video_id>/` 目录；
3. MySQL 中该视频的字幕片段、字幕、笔记，并软删全部任务记录；
4. Redis 与运行内存中该视频的全部任务（保留中止标记）。

**这是破坏性操作**：默认只预览、不修改；确认无误后加 `--apply`。

登录状态必须按下面其中一种方式提供：

- 传 `--session-cookie`，值从浏览器开发者工具的 Network 请求头
  `Cookie: pawread_session=...` 中复制；服务端的
  `PAWREAD_COOKIE_SECRET` 留空时只能用这种方式。
- 服务端配置了固定的 `PAWREAD_COOKIE_SECRET` 时，可以传
  `--user-id`，脚本按服务端的同一密钥生成会话 cookie。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import tornado.web

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pawread.env import load_env  # noqa: E402
from pawread.web import auth, db  # noqa: E402
from pawread.web.orm import (  # noqa: E402
    ReadingTask, VideoNote, VideoSegment, VideoTranscript,
)
from sqlalchemy import func, select  # noqa: E402

load_env()


def build_cookie(user_id: int) -> str:
    """按服务端签名方式生成登录 cookie。

    只在服务端配置了固定 `PAWREAD_COOKIE_SECRET` 时有效：随机密钥
    无法由另一个进程复现。

    Args:
        user_id: 视频所有者的用户 id。

    Returns:
        `Cookie` 请求头的值。
    """
    value = tornado.web.create_signed_value(
        auth.cookie_secret(), "pawread_session", str(user_id))
    return f"pawread_session={value.decode('ascii')}"


def request_cookie(args: argparse.Namespace) -> str:
    """整理请求使用的登录 cookie。

    Args:
        args: 命令行参数。

    Returns:
        `Cookie` 请求头的值。
    """
    raw = (args.session_cookie or "").strip()
    if raw.startswith("pawread_session="):
        return raw
    if raw:
        return f"pawread_session={raw}"
    if args.user_id is not None:
        if not os.environ.get("PAWREAD_COOKIE_SECRET"):
            raise SystemExit(
                "当前服务端使用随机 cookie 密钥；请改用 --session-cookie "
                "传入浏览器里的 pawread_session 值。")
        return build_cookie(args.user_id)
    raise SystemExit("必须提供 --session-cookie 或 --user-id。")


async def preview(video_id: int) -> Dict[str, Any]:
    """只读查看这个视频会被删除的数据量。

    Args:
        video_id: 视频 id。

    Returns:
        各派生表的记录数。
    """
    async with db.db_session() as session:
        segments = 0
        transcript_ids = (await session.execute(
            select(VideoTranscript.id).where(VideoTranscript.video_id == video_id)
        )).scalars().all()
        if transcript_ids:
            segments = int((await session.execute(
                select(func.count()).select_from(VideoSegment)
                .where(VideoSegment.transcript_id.in_(transcript_ids))
            )).scalar() or 0)
        transcripts = int((await session.execute(
            select(func.count()).select_from(VideoTranscript)
            .where(VideoTranscript.video_id == video_id)
        )).scalar() or 0)
        notes = int((await session.execute(
            select(func.count()).select_from(VideoNote)
            .where(VideoNote.video_id == video_id)
        )).scalar() or 0)
        tasks = int((await session.execute(
            select(func.count()).select_from(ReadingTask)
            .where(ReadingTask.video_id == video_id,
                   ReadingTask.is_deleted == 0)
        )).scalar() or 0)
    return {"video_id": video_id, "segments": segments,
            "transcripts": transcripts, "notes": notes, "tasks": tasks}


def main() -> None:
    """解析参数并发起与前端按钮等价的请求。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--video-id", type=int, required=True, help="视频 id")
    parser.add_argument("--session-cookie", default="",
                        help="浏览器里的 pawread_session 值或完整 cookie 项")
    parser.add_argument("--user-id", type=int, default=None,
                        help="固定 cookie 密钥时用于生成登录 cookie 的用户 id")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000",
                        help="服务地址，默认 http://127.0.0.1:8000")
    parser.add_argument("--apply", action="store_true",
                        help="真正执行重置；不加时只预览")
    args = parser.parse_args()

    plan = asyncio.run(preview(args.video_id))
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    if not args.apply:
        print("预览模式：未修改数据。确认后加 --apply。")
        return

    cookie = request_cookie(args)
    import requests

    url = f"{args.base_url.rstrip('/')}/api/videos/{args.video_id}/reset-state"
    response = requests.post(url, headers={"Cookie": cookie}, timeout=60)
    try:
        payload: Any = response.json()
    except ValueError:
        payload = response.text
    print(f"HTTP {response.status_code}")
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    if response.status_code != 200:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
