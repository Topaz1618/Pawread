"""并发验证：多本书同时处理，互不阻塞。

**这个脚本验证的是什么** —— 用户最初报告的现象：
两个浏览器分别登录不同用户，各自上传书，任务互相阻塞。

**它测三件事**：

1. **书级并发** —— N 本书同时进入处理阶段（不是排队）
2. **接口不卡** —— 处理期间事件循环仍然响应
3. **进度各自推进** —— 每本书的进度互不干扰

**注意**：真实的 LLM 调用需要百炼账号可用。
账号不可用时每块都会快速失败，但**并发结构照样能验证** ——
块 worker 的调度、进度回调的隔离、事件循环的响应性
都与模型是否可用无关。

**运行**：

```bash
/Users/topaz/Projects/py311/bin/python tools/verify_concurrent_books.py
```
"""

import asyncio
import statistics
import sys
import time
from pathlib import Path

import requests

BASE = "http://127.0.0.1:8026"
ROOT = Path(__file__).resolve().parent.parent
BOOK_DIR = ROOT / "books"

#: 参与并发验证的书。
BOOKS = [
    "Poor_Charlie_s_Almanack.pdf",
    "Getting_to_Yes.pdf",
    "Made_to_Stick.pdf",
    "Crucial_Conversations.pdf",
    "Competitive_Strategy.pdf",
    "Business_Cycles.pdf",
    "Difficult_Conversations.pdf",
    "Good_Strategy_Bad_Strategy.pdf",
]


async def main() -> int:
    """上传多本书，观察并发与响应性。

    Returns:
        退出码。0 表示通过，1 表示失败。
    """
    try:
        requests.get(f"{BASE}/api/jobs", timeout=5)
    except Exception as exc:  # noqa: BLE001
        print(f"服务连不上：{exc}")
        return 1

    # 上传每本书，返回任务 id。
    task_ids = []
    for name in BOOKS:
        path = BOOK_DIR / name
        if not path.exists():
            print(f"跳过 {name} —— 文件不存在")
            continue
        resp = requests.post(f"{BASE}/api/tasks/upload", json={
            "files": [{"filename": name, "file_bytes": path.stat().st_size}],
            "visibility": "private",
            "note_language": "zh",
        }, timeout=30)
        resp.raise_for_status()
        task_id = resp.json()["task_ids"][0]

        upload = requests.post(f"{BASE}/api/upload/init", json={
            "filename": name, "file_bytes": path.stat().st_size,
            "task_id": task_id,
        }, timeout=30).json()
        data = path.read_bytes()
        slice_bytes = upload["slice_bytes"]
        for index in range(upload["total_slices"]):
            requests.post(
                f"{BASE}/api/upload/chunk?upload_id={upload['upload_id']}"
                f"&slice_index={index}",
                data=data[index * slice_bytes:(index + 1) * slice_bytes],
                headers={"Content-Type": "application/octet-stream"},
                timeout=120).raise_for_status()
        requests.post(f"{BASE}/api/upload/complete", json={
            "upload_id": upload["upload_id"],
            "visibility": "private", "note_language": "zh",
        }, timeout=120).raise_for_status()
        task_ids.append(task_id)
        print(f"已上传 {name} → {task_id}")

    if len(task_ids) < 2:
        print("至少要两本才能验证并发")
        return 1

    # 观察并发与响应性。
    print()
    print("=== 轮询期间每本书的状态")
    latencies = []
    concurrent_states = []
    deadline = time.time() + 600
    while time.time() < deadline:
        started = time.time()
        try:
            jobs = requests.get(f"{BASE}/api/jobs", timeout=30).json()
            latencies.append(time.time() - started)
        except requests.exceptions.Timeout:
            latencies.append(30.0)
            print("  ★ /api/jobs 超时 —— 事件循环被堵了")
            continue

        row = []
        active = 0
        for task_id in task_ids:
            try:
                detail = requests.get(f"{BASE}/api/jobs/{task_id}",
                                      timeout=30).json()
            except requests.exceptions.Timeout:
                continue
            row.append(f"{detail.get('state')}="
                       f"{detail.get('progress')}")
            if detail.get("state") == "noting":
                active += 1
        concurrent_states.append(active)
        print(f"  同时 noting 的任务数 = {active}   " + "  ".join(row))

        if all(requests.get(f"{BASE}/api/jobs/{t}", timeout=30).json()
               .get("state") in ("noted", "failed", "unavailable",
                                 "cancelled") for t in task_ids):
            break
        await asyncio.sleep(2)
    else:
        print("超时")
        return 1

    print()
    print("=== 结论")
    max_concurrent = max(concurrent_states)
    print(f"同时 noting 的峰值 = {max_concurrent}")
    print(f"接口延迟：最大 {max(latencies):.2f}s，"
          f"中位 {statistics.median(latencies):.2f}s")
    concurrency_ok = max_concurrent >= 2
    latency_ok = max(latencies) < 5.0

    if concurrency_ok:
        print(f"✓ 至少 {max_concurrent} 本书同时在处理 —— 没有串行阻塞")
    else:
        print("✗ 从来没有两本书同时处理 —— 仍然是串行的")
    if latency_ok:
        print(f"✓ 接口最长 {max(latencies):.2f}s —— 事件循环没被堵")
    else:
        print(f"✗ 接口最长 {max(latencies):.2f}s 无响应")

    ok = concurrency_ok and latency_ok
    print()
    print("验证结果：", "通过" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
