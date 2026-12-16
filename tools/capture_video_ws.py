# -*- coding: utf-8 -*-
"""单独测试视频字幕提取时 /ws/jobs 实际收到的每条消息。

用途：不打开浏览器，直接用 Python WebSocket 客户端连接正在运行的
Pawread 服务，把服务端按顺序发来的每条原始消息逐条打印。

你页面的状态、笔记正文和前端是否逐条渲染都不参与判断，只看这里输出：
1. 一条 WS 消息的原始 JSON 是什么；
2. `type=transcript` 是 `segment` 单条字段，还是旧的 `segments` 数组；
3. 连续字幕是不是一条一条到达。

运行前确认：

1. 服务已经启动，默认端口 8026；
2. 当前用户能打开目标视频页；
3. 已经在浏览器或 API 里创建了抽取任务；开始输出后不要关掉本脚本，
   再去页面点击提取字幕任务，或者脚本会一直等到超时为止。

用法：

```bash
cd /Users/topaz/Projects/Pawread-video-notes

# 默认连接本机 8026，user_id=1，等待 120 秒
/Users/topaz/Projects/py311/bin/python tools/capture_video_ws.py

# 只看同视频的 transcript 与 note_delta，等待 300 秒
/Users/topaz/Projects/py311/bin/python tools/capture_video_ws.py \
    --video-id 1 --seconds 300

# 从环境变量 PAWREAD_WS_COOKIE 读取完整 pawread_session 签名值；
# 未传时脚本按服务端同一个 cookie_secret 为指定 user_id 生成签名值。
PAWREAD_WS_COOKIE=... /Users/topaz/Projects/py311/bin/python \
    tools/capture_video_ws.py --user-id 1
```

输出格式示例：

```text
[1] 12:57:31.123 type=transcript raw={"type":"transcript",...}
[2] 12:57:31.456 type=transcript raw={"type":"transcript",...}
```

脚本只做连接和展示，不创建任务、不删除数据、不修改 MySQL/Redis。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timezone

# 让直接运行 `python tools/capture_video_ws.py` 时能导入 pawread 包。
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tornado.httpclient import HTTPRequest
from tornado.web import create_signed_value
from tornado.websocket import websocket_connect

from pawread.web.auth import cookie_secret

SESSION_COOKIE_NAME = "pawread_session"


def build_cookie(user_id: int) -> str:
    """构造 pawread_session 签名 cookie，或直接复用环境变量里的完整值。"""
    # 1. 用户已经在浏览器抓到完整 pawread_session 值时，原样复用；
    # 2. 没传时，用服务端当前配置的 cookie_secret 给指定用户签名。
    existing_value = os.environ.get("PAWREAD_WS_COOKIE", "").strip()
    if existing_value:
        return existing_value
    signed_value = create_signed_value(
        cookie_secret(), SESSION_COOKIE_NAME, str(user_id))
    # Tornado 返回 bytes；HTTP 头需要 ASCII 文本。
    return signed_value.decode("ascii")


def message_shape(message: object) -> str:
    """把一条消息压成一行结构说明，避免长文本刷屏。"""
    # 1. 不是 JSON 时显示原始类型和长度；
    # 2. 是 JSON 时只列顶层字段，并标出 segment / segments 的数量。
    if not isinstance(message, dict):
        return f"non-object={type(message).__name__} len={len(str(message))}"
    message_type = message.get("type", "<missing type>")
    fields = sorted(message.keys())
    details = [f"type={message_type}"]
    if "segment" in message:
        segment = message["segment"]
        segment_index = segment.get("segment_index") if isinstance(segment, dict) else "?"
        details.append(f"segment_index={segment_index}")
    if "segments" in message:
        segments = message["segments"]
        count = len(segments) if isinstance(segments, list) else "non-list"
        details.append(f"segments_count={count}")
    if "translation" in message:
        translation = message["translation"]
        translation_index = (
            translation.get("segment_index") if isinstance(translation, dict) else "?")
        details.append(f"translation_index={translation_index}")
    if "job" in message:
        job = message["job"] if isinstance(message["job"], dict) else {}
        details.append(f"state={job.get('state')} progress={job.get('progress')}")
    details.append(f"fields={','.join(fields)}")
    return " ".join(details)


def should_print(message: dict, video_id: int, show_all: bool) -> bool:
    """是否打印这条消息。

    默认只打印字幕和笔记流，并过滤到指定视频；
    `--all` 时打印同一连接上的所有消息，方便看 job 状态。
    """
    # 1. 指定了视频时，优先按消息里的 video_id 过滤；
    # 2. job 消息可能没有 video_id，指定视频时仍显示本视频任务的 job。
    if show_all:
        return True
    message_video_id = message.get("video_id")
    if message_video_id is not None and int(message_video_id) != video_id:
        return False
    job = message.get("job") if isinstance(message.get("job"), dict) else None
    if job is not None and job.get("video_id") is not None:
        return int(job["video_id"]) == video_id
    return message.get("type") in {"transcript", "note_delta", "job"}


async def capture_messages(args: argparse.Namespace) -> int:
    """连接 /ws/jobs，并在超时前逐条打印消息。"""
    # 1. 拼 WS 地址；
    # 2. 带 pawread_session cookie 连接，因为推送按登录用户过滤；
    # 3. 当前终端中的任意一条消息都按顺序编号输出。
    ws_url = f"ws://{args.host}:{args.port}/ws/jobs"
    cookie = build_cookie(args.user_id)
    request = HTTPRequest(ws_url, headers={"Cookie": cookie})
    print(f"connecting={ws_url} user_id={args.user_id} seconds={args.seconds}", flush=True)

    connection = await websocket_connect(request, ping_interval=None)
    deadline = time.monotonic() + args.seconds
    sequence = 0
    try:
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            raw_message = await asyncio.wait_for(
                connection.read_message(), timeout=remaining)
            if raw_message is None:
                print("connection_closed=true", flush=True)
                return 0

            try:
                parsed_message = json.loads(raw_message)
            except (TypeError, ValueError):
                print(f"raw_non_json={raw_message!r}", flush=True)
                continue

            if isinstance(parsed_message, dict) and not should_print(
                    parsed_message, args.video_id, args.all):
                continue

            sequence += 1
            now = datetime.now(timezone.utc).astimezone().strftime("%H:%M:%S.%f")[:-3]
            shape = message_shape(parsed_message)
            # 同时打印结构和原始 JSON：结构方便核对字段，原始 JSON 方便贴回来定位。
            print(f"[{sequence}] {now} {shape} raw={json.dumps(parsed_message, ensure_ascii=False)}",
                  flush=True)
    except asyncio.TimeoutError:
        print(f"timeout_after_seconds={args.seconds} messages_printed={sequence}", flush=True)
    finally:
        connection.close()
    return 0


def parse_args() -> argparse.Namespace:
    """解析单独测试脚本的命令行参数。"""
    parser = argparse.ArgumentParser(
        description="Capture Pawread /ws/jobs messages one by one")
    parser.add_argument("--host", default="127.0.0.1", help="服务地址，默认 127.0.0.1")
    parser.add_argument("--port", type=int, default=8026, help="服务端口，默认 8026")
    parser.add_argument("--user-id", type=int, default=1,
                        help="签名 cookie 对应的用户 id，默认 1")
    parser.add_argument("--video-id", type=int, default=1,
                        help="只显示这个视频的 transcript/job/note_delta，默认 1")
    parser.add_argument("--seconds", type=int, default=120,
                        help="等待秒数，默认 120")
    parser.add_argument("--all", action="store_true",
                        help="打印全部 job/transcript/note_delta，而不是单视频过滤")
    return parser.parse_args()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(capture_messages(parse_args())))
