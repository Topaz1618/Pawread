"""端到端验证：跑一本真书，确认进度条在动、接口不卡。

**这个脚本验证的是什么** —— 用户报告的现象：
卡片进度条卡在 0%，任务在后台正常推进。

两个原因：

1. **进度写错字段** —— `jobs.report_progress` 里
   `task_state.set_state` 的位置参数错位，百分比被当成 detail、
   说明文字被当成 progress，`int("正在处理第 21/140 块")` 抛
   ValueError 后回落到 0。

2. **切块阻塞事件循环** —— `build_chunks` 对 PDF 逐页调
   `pdftotext` 子进程，一本 206 页的书实测阻塞 **42.8 秒**。
   在事件循环里直接调，整个进程这段时间内一条 HTTP 请求都
   响应不了。

**它走的是真的后端** —— HTTP 接口 → Redis → worker → LLM。
中间没有一层替身。同时并发轮询接口，量响应延迟。

**运行**：

```bash
/Users/topaz/Projects/py311/bin/python tools/verify_live_progress.py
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
# ★ 用真书 —— 测试版那个 5KB 的小文件只有 4 块，
# ★ 模型会判定「装饰性内容」而跳过，拿不到真正的进度。
TEST_FILE = ROOT / "books" / "Poor_Charlie_s_Almanack.pdf"


async def main() -> int:
    """上传一本书，观察进度与接口延迟。

    Returns:
        退出码。0 表示通过，1 表示失败。
    """
    try:
        requests.get(f"{BASE}/api/jobs", timeout=5)
    except Exception as exc:  # noqa: BLE001
        print(f"服务连不上：{exc}")
        return 1

    # 建任务。
    resp = requests.post(f"{BASE}/api/tasks/upload", json={
        "files": [{"filename": TEST_FILE.name,
                   "file_bytes": TEST_FILE.stat().st_size}],
        "visibility": "private",
        # ★ 语言代码是 `zh` / `en` / ...，不是 `cn`。
        # ★ 传错代码会被 `negotiate_language` 兜底成英文。
        "note_language": "zh",
    }, timeout=30)
    print("建任务:", resp.status_code)
    resp.raise_for_status()
    task_id = resp.json()["task_ids"][0]
    print("task_id:", task_id)

    # 分片上传这个文件。
    upload = requests.post(f"{BASE}/api/upload/init", json={
        "filename": TEST_FILE.name,
        "file_bytes": TEST_FILE.stat().st_size,
        "task_id": task_id,
    }, timeout=30).json()
    print("upload_id:", upload["upload_id"])

    data = TEST_FILE.read_bytes()
    slice_bytes = upload["slice_bytes"]
    for index in range(upload["total_slices"]):
        start = index * slice_bytes
        chunk = data[start:start + slice_bytes]
        requests.post(
            f"{BASE}/api/upload/chunk?upload_id={upload['upload_id']}"
            f"&slice_index={index}",
            data=chunk,
            headers={"Content-Type": "application/octet-stream"},
            timeout=60).raise_for_status()
    print(f"传完 {upload['total_slices']} 片")

    requests.post(f"{BASE}/api/upload/complete", json={
        "upload_id": upload["upload_id"],
        "visibility": "private",
        "note_language": "zh",
    }, timeout=60).raise_for_status()
    print("合并完成")

    # 观察进度，同时量接口延迟。
    print()
    print("=== 每次轮询看到的进度（latency 是这次请求的耗时）")
    seen = []
    latencies = []
    deadline = time.time() + 900
    while time.time() < deadline:
        started = time.time()
        try:
            detail = requests.get(f"{BASE}/api/jobs/{task_id}", timeout=30).json()
        except requests.exceptions.Timeout:
            latencies.append(30.0)
            print("  ★ 请求超时（30 秒无响应）—— 事件循环又被堵住了")
            continue
        latency = time.time() - started
        latencies.append(latency)

        state = detail.get("state")
        progress = detail.get("progress")
        s1 = detail.get("stage1_progress")
        s2 = detail.get("stage2_progress")
        if not seen or seen[-1][1] != progress:
            seen.append((state, progress))
            print(f"  state={state!r}  progress={progress}  "
                  f"stage1={s1}  stage2={s2}  latency={latency:.2f}s")
        if state in ("noted", "failed", "unavailable", "cancelled"):
            break
        await asyncio.sleep(1)
    else:
        print("超时")
        return 1

    print()
    print("=== 结论")
    # 1. 进度条会动吗？
    noting_values = [p for st, p in seen if st == "noting"]
    print(f"noting 阶段观察到的 progress 序列：{noting_values}")
    progress_ok = bool(noting_values) and max(noting_values) > 0

    # 2. 接口会卡吗？
    print(f"接口延迟：最大 {max(latencies):.2f}s，"
          f"中位 {statistics.median(latencies):.2f}s，"
          f"共 {len(latencies)} 次")
    latency_ok = max(latencies) < 5.0

    if not progress_ok:
        print("✗ 进度一直是 0 —— bug 还在")
    else:
        print(f"✓ 进度最大到 {max(noting_values)}% —— 进度条会动")
    if not latency_ok:
        print(f"✗ 接口最长 {max(latencies):.2f}s 无响应 —— 事件循环又被堵了")
    else:
        print(f"✓ 接口最长 {max(latencies):.2f}s —— 事件循环没被堵")

    ok = progress_ok and latency_ok
    print()
    print("验证结果：", "通过" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
