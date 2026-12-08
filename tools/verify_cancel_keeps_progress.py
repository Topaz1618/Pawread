"""端到端验证：生成中点中止 —— 两段进度都要保留。

这是用户报的第二个问题：中止后阶段一显示 23%（其实是阶段二的进度），
阶段二又显示 0%（把已完成的块抹掉了）。
"""

import asyncio
import sys
import time
from pathlib import Path

import requests

BASE = "http://127.0.0.1:8026"
ROOT = Path(__file__).resolve().parent.parent
TEST_FILE = ROOT / "data" / "state" / "testbooks" / "系统之美-测试版.txt"


async def main() -> int:
    """上传 → 等到生成中 → 中止 → 检查两段进度。"""
    resp = requests.post(f"{BASE}/api/tasks/upload", json={
        "files": [{"filename": TEST_FILE.name,
                   "file_bytes": TEST_FILE.stat().st_size}],
        "note_language": "cn",
        "visibility": "private",
    }, timeout=30)
    resp.raise_for_status()
    task_id = resp.json()["task_ids"][0]
    print("task_id:", task_id)

    init = requests.post(f"{BASE}/api/upload/init", json={
        "task_id": task_id,
        "filename": TEST_FILE.name,
        "file_bytes": TEST_FILE.stat().st_size,
    }, timeout=30).json()
    content = TEST_FILE.read_bytes()
    slice_bytes = init.get("slice_bytes") or (1 << 20)
    for index in range(init.get("total_slices") or 1):
        start = index * slice_bytes
        requests.post(
            f"{BASE}/api/upload/chunk?upload_id={init['upload_id']}"
            f"&slice_index={index}",
            data=content[start:start + slice_bytes], timeout=60,
            headers={"Content-Type": "application/octet-stream"}
        ).raise_for_status()
    requests.post(f"{BASE}/api/upload/complete", json={
        "upload_id": init["upload_id"],
        "task_id": task_id,
        "filename": TEST_FILE.name,
        "note_language": "cn",
        "visibility": "private",
    }, timeout=60).raise_for_status()

    # 等阶段二开始推进。
    before = None
    deadline = time.time() + 300
    while time.time() < deadline:
        data = requests.get(f"{BASE}/api/jobs/{task_id}", timeout=10).json()
        job = data.get("job", data)
        s2 = int(job.get("stage2_progress") or 0)
        if job.get("state") == "noting" and s2 > 0:
            before = job
            break
        await asyncio.sleep(1)
    if before is None:
        print("没等到生成开始")
        return 1
    print(f"中止前: state={before['state']} "
          f"s1={before.get('stage1_progress')} s2={before.get('stage2_progress')}")

    # 中止。
    r = requests.post(f"{BASE}/api/jobs/{task_id}/cancel", timeout=15)
    print("中止:", r.status_code, r.text[:120])

    # 等状态落定。
    await asyncio.sleep(3)
    data = requests.get(f"{BASE}/api/jobs/{task_id}", timeout=10).json()
    job = data.get("job", data)
    print(f"中止后: state={job['state']} "
          f"s1={job.get('stage1_progress')} s2={job.get('stage2_progress')}")
    print("detail:", job.get("detail"))
    print("detail_key:", job.get("detail_key"))
    print("detail_params:", job.get("detail_params"))
    print("stage2_detail_key:", job.get("stage2_detail_key"))
    print("stage2_detail_params:", job.get("stage2_detail_params"))

    ok = True
    if int(job.get("stage1_progress") or 0) != 100:
        print(f"✗ 阶段一进度不是 100：{job.get('stage1_progress')}")
        ok = False
    else:
        print("✓ 阶段一进度保持 100%")
    s2 = int(job.get("stage2_progress") or 0)
    if s2 <= 0:
        print(f"✗ 阶段二进度被清零了：{s2}")
        ok = False
    else:
        print(f"✓ 阶段二进度保留在 {s2}%")
    if job.get("state") != "cancelled":
        print(f"✗ 状态不是 cancelled：{job.get('state')}")
        ok = False
    else:
        print("✓ 状态是 cancelled")

    # 恢复 —— 已完成的块不该重跑。
    r = requests.post(f"{BASE}/api/jobs/{task_id}/resume", timeout=15)
    print("恢复:", r.status_code, r.text[:120])
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
