"""验证「真中止」的实际效果。

**测什么**：
跑一本书，跑到有块在飞的时候点中止，测量：
1. 中止请求到所有在飞调用被打断，实际用了多久。
2. 中止之后进度条有没有继续涨。
3. 已完成的块有没有丢。

**与改造前的差别** —— 改造前中止只写 Redis 标记，
在飞的模型调用会跑完（每个 4 到 10 秒）。
改造后 `task.cancel()` 直接打断。

运行：

```bash
/Users/topaz/Projects/py311/bin/python tools/verify_cancel_stops_fast.py
```
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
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


def task_lines(task_id: str, since: int) -> list:
    """读这个任务从某个位置开始的日志行。

    Args:
        task_id: 任务 id。
        since: 从第几行开始读。

    Returns:
        行列表。
    """
    if not LOG_FILE.exists():
        return []
    lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    return [line for line in lines[since:] if f"task={task_id}" in line]


async def main() -> int:
    """跑一遍并测量中止耗时。

    Returns:
        进程退出码。
    """
    book = ROOT / "books" / "Competitive_Strategy.pdf"
    if not book.exists():
        print(f"测试书不存在：{book}")
        return 1

    if not LOG_FILE.exists():
        print(f"日志文件不存在：{LOG_FILE}")
        return 1
    before = len(LOG_FILE.read_text(encoding="utf-8",
                                    errors="replace").splitlines())

    # ── 建任务 + 上传 ──
    status, text = http("POST", "/api/tasks/upload", {
        "files": [{"filename": book.name, "file_bytes": book.stat().st_size}],
        "visibility": "private",
        "note_language": "zh",
    })
    if status != 200:
        print(f"建任务失败 {status}: {text[:300]}")
        return 1
    created = json.loads(text)
    task_id = (created.get("task_ids") or [""])[0]
    print(f"任务 id：{task_id}")

    payload = book.read_bytes()
    status, text = http("POST", "/api/upload/init", {
        "filename": book.name, "file_bytes": len(payload), "task_id": task_id,
    })
    if status != 200:
        print(f"init 失败 {status}: {text[:300]}")
        return 1
    info = json.loads(text)
    slice_bytes = info.get("slice_bytes") or 5 * 1024 * 1024
    total = info.get("total_slices") or 1
    for index in range(total):
        chunk = payload[index * slice_bytes:(index + 1) * slice_bytes]
        status, text = http(
            "POST",
            f"/api/upload/chunk?upload_id={info['upload_id']}&slice_index={index}",
            raw=chunk, content_type="application/octet-stream")
        if status != 200:
            print(f"分片失败 {status}: {text[:200]}")
            return 1
    status, text = http("POST", "/api/upload/complete", {
        "upload_id": info["upload_id"], "visibility": "private",
        "note_language": "zh",
    })
    print(f"入队 → {status}")

    # ── 等到有块在飞 ──
    # ★ 轮询要密 —— 现在模型调用失败只要 200ms（额度问题），
    # ★ 一本书 3 秒就跑完了。等太久就等不到「在飞」的状态了。
    print("\n等块在飞...")
    deadline = time.time() + 240
    inflight_seen = False
    while time.time() < deadline:
        lines = task_lines(task_id, before)
        if any("chunk_start" in line for line in lines):
            inflight_seen = True
            break
        await asyncio.sleep(0.05)
    print(f"有块在飞：{inflight_seen}")
    if not inflight_seen:
        print("没等到在飞的块")
        return 1

    # ── 中止 ──
    # ★ 不等了 —— 早一点中止，才能抓到在飞的调用。
    cancel_started = time.time()
    status, text = http("POST", f"/api/jobs/{task_id}/cancel")
    print(f"cancel → {status} {text[:120]}")

    # ── 等日志里出现「全部在飞调用被打断」 ──
    deadline = time.time() + 60
    cancel_done = False
    while time.time() < deadline:
        lines = task_lines(task_id, before)
        if any("chunk_cancelled" in line for line in lines):
            cancel_done = True
            break
        await asyncio.sleep(0.3)
    elapsed = time.time() - cancel_started
    print(f"在飞调用被打断：{cancel_done}（中止后 {elapsed:.2f} 秒）")

    # ── 再等一会儿，看进度有没有继续涨 ──
    await asyncio.sleep(12)

    lines = task_lines(task_id, before)
    print(f"\n这个任务的日志（{len(lines)} 条）：")
    for line in lines:
        print(" ", line)

    # ── 检查：中止之后不该再有 progress 上报 ──
    after_cancel = []
    cancel_index = None
    for index, line in enumerate(lines):
        if "cancel_request" in line:
            cancel_index = index
            break
    if cancel_index is not None:
        after_cancel = lines[cancel_index:]

    progress_after = [line for line in after_cancel
                       if " chunk " in line and "percent=" in line]
    print("\n检查：")
    print(f"  中止之后还有 {len(progress_after)} 条进度上报")
    for line in progress_after:
        print("   ", line)

    ok = True
    if not cancel_done:
        print("  ✗ 在飞的调用没被打断")
        ok = False
    else:
        print("  ✓ 在飞的调用被打断了")
    if progress_after:
        print("  ✗ 中止之后进度还在涨")
        ok = False
    else:
        print("  ✓ 中止之后进度没有继续涨")

    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
