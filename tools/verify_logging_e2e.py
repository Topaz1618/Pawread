"""端到端验证新的日志埋点。

**测什么**：
跑一遍真实的上传 → 生成链路，检查后端日志里能不能看到
排队时长、切块耗时、每块耗时、在飞块数、以及中止的完整过程。

**不测什么**：
不验证笔记内容对不对，不验证模型质量。

运行：

```bash
/Users/topaz/Projects/py311/bin/python tools/verify_logging_e2e.py
```
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid
from pathlib import Path
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

BASE = os.environ.get("PAWREAD_BASE", "http://127.0.0.1:8026")
LOG_FILE = Path(os.environ.get("PAWREAD_LOG_FILE", ROOT / "logs" / "pawread.log"))


def http(method: str, path: str, body=None, raw: bytes = None,
         content_type: str = "application/json"):
    """发一个 HTTP 请求。

    Args:
        method: 方法名。
        path: 路径。
        body: JSON 请求体。
        raw: 二进制请求体。
        content_type: `raw` 时的 Content-Type。

    Returns:
        `(状态码, 响应体)` 二元组。
    """
    url = BASE + path
    data = None
    headers = {}
    if raw is not None:
        data = raw
        headers["Content-Type"] = content_type
    elif body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=120) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001 - 测试脚本
        return 0, str(exc)


def read_log_lines() -> list:
    """读日志文件的全部行。

    Returns:
        行列表；文件不存在时返回空列表。
    """
    if not LOG_FILE.exists():
        return []
    return LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()


async def main() -> int:
    """跑一遍完整链路。

    Returns:
        进程退出码。
    """
    book = ROOT / "books" / "Competitive_Strategy.pdf"
    if not book.exists():
        print(f"测试书不存在：{book}")
        return 1

    before = len(read_log_lines())

    # ── 0. 先建任务 ──
    # ★ 任务要先建 —— 上传是挂到已有任务上的。
    status, text = http("POST", "/api/tasks/upload", {
        "files": [{"filename": book.name, "file_bytes": book.stat().st_size}],
        "visibility": "private",
        "note_language": "zh",
    })
    print(f"建任务 → {status}")
    if status != 200:
        print(text[:400])
        return 1
    created = json.loads(text)
    task_id = (created.get("task_ids") or [""])[0]
    print(f"任务 id：{task_id}")

    payload = book.read_bytes()

    # ── 1. 初始化上传 ──
    status, text = http("POST", "/api/upload/init", {
        "filename": book.name,
        "file_bytes": len(payload),
        "task_id": task_id,
    })
    print(f"init → {status}")
    if status != 200:
        print(text[:400])
        return 1
    info = json.loads(text)
    upload_id = info["upload_id"]
    slice_bytes = info.get("slice_bytes") or 5 * 1024 * 1024

    # ── 2. 分片上传 ──
    total = info.get("total_slices") or 1
    for index in range(total):
        chunk = payload[index * slice_bytes:(index + 1) * slice_bytes]
        status, text = http(
            "POST",
            f"/api/upload/chunk?upload_id={upload_id}&slice_index={index}",
            raw=chunk, content_type="application/octet-stream")
        if status != 200:
            print(f"chunk {index} → {status} {text[:200]}")
            return 1
    print(f"上传完成：{total} 片")

    # ── 3. 合并并入队 ──
    status, text = http("POST", "/api/upload/complete", {
        "upload_id": upload_id,
        "visibility": "private",
        "note_language": "zh",
    })
    print(f"complete → {status}")
    if status != 200:
        print(text[:400])
        return 1
    result = json.loads(text)
    real_task_id = result.get("task_id") or task_id
    print(f"任务 id：{real_task_id}")

    # ── 4. 等入队并出队 ──
    print("\n等入队与出队...")
    deadline = time.time() + 180
    seen_dequeue = False
    while time.time() < deadline:
        lines = read_log_lines()[before:]
        if any(f"dequeue task={real_task_id}" in line for line in lines):
            seen_dequeue = True
            break
        if any(f"chunking_done task={real_task_id}" in line for line in lines):
            break
        await asyncio.sleep(1)
    print(f"出队：{seen_dequeue}")

    # ── 5. 等切块完成 ──
    print("等切块...")
    deadline = time.time() + 180
    while time.time() < deadline:
        lines = read_log_lines()[before:]
        if any(f"chunking_done task={real_task_id}" in line for line in lines):
            break
        await asyncio.sleep(1)

    # ── 6. 等几块跑完 ──
    print("等前几块...")
    deadline = time.time() + 240
    chunk_done = 0
    while time.time() < deadline:
        lines = read_log_lines()[before:]
        chunk_done = sum(1 for line in lines
                         if f"chunk_done task={real_task_id}" in line)
        if chunk_done >= 3:
            break
        await asyncio.sleep(2)

    # ── 7. 中止 ──
    print("中止...")
    status, text = http("POST", f"/api/jobs/{real_task_id}/cancel")
    print(f"cancel → {status} {text[:200]}")

    await asyncio.sleep(20)

    # ── 8. 汇总日志 ──
    lines = [line for line in read_log_lines()[before:]
             if f"task={real_task_id}" in line]
    print(f"\n这个任务的日志（{len(lines)} 条）：")
    for line in lines:
        print(" ", line)

    # ── 9. 断言关键埋点存在 ──
    events = set()
    for line in lines:
        parts = line.split()
        for part in parts:
            if not part.startswith(("task=", "elapsed_ms=", "gap_ms=")):
                events.add(part)
    required = ["enqueue", "dequeue", "chunking_start", "chunking_done",
                "chunk_workers_start", "chunk_start", "chunk_done",
                "cancel_request", "cancel_mark_written"]
    missing = [name for name in required if name not in events]
    print("\n关键事件检查：")
    for name in required:
        mark = "✓" if name in events else "✗"
        print(f"  {mark} {name}")
    if missing:
        print(f"\n缺少：{missing}")
        return 1
    print("\n全部关键埋点都在。")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
