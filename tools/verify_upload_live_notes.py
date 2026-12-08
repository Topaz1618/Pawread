"""端到端验证：上传 → LLM 分块生成 → 两段进度 → 流式笔记。

用真实的上传接口与真实的 LLM 调用，
检查阶段一、阶段二的进度各自独立推进，
以及说明文字带翻译键。
"""

import asyncio
import sys
import time
from pathlib import Path

import requests

BASE = "http://127.0.0.1:8026"
ROOT = Path(__file__).resolve().parent.parent
TEST_FILE = ROOT / "data" / "state" / "testbooks" / "系统之美-测试版.txt"

#: 用一个书单里没有的名字 —— 逼它真的走下载或复用之外的路径。
TITLE = "系统之美-测试版"


async def main() -> int:
    """走一遍上传流程，观察两段进度的推进。"""
    # 1. 建任务。
    resp = requests.post(f"{BASE}/api/tasks/upload", json={
        "files": [{"filename": TEST_FILE.name,
                   "file_bytes": TEST_FILE.stat().st_size}],
        "note_language": "cn",
        "visibility": "private",
    }, timeout=30)
    print("建任务:", resp.status_code, resp.text[:200])
    resp.raise_for_status()
    payload = resp.json()
    jobs = payload.get("jobs") or payload.get("tasks") or []
    if not jobs:
        print("没有任务")
        return 1
    job = jobs[0]
    task_id = job["task_id"]
    print("task_id:", task_id)

    # 2. 初始化上传并传文件。
    init = requests.post(f"{BASE}/api/upload/init", json={
        "task_id": task_id,
        "filename": TEST_FILE.name,
        "file_bytes": TEST_FILE.stat().st_size,
    }, timeout=30)
    init.raise_for_status()
    info = init.json()
    print("upload_id:", info.get("upload_id"),
          "slices:", info.get("total_slices"))

    content = TEST_FILE.read_bytes()
    slice_bytes = info.get("slice_bytes") or (1 << 20)
    total_slices = info.get("total_slices") or 1
    for index in range(total_slices):
        start = index * slice_bytes
        chunk = content[start:start + slice_bytes]
        r = requests.post(
            f"{BASE}/api/upload/chunk?upload_id={info['upload_id']}"
            f"&slice_index={index}", data=chunk, timeout=60,
            headers={"Content-Type": "application/octet-stream"})
        r.raise_for_status()

    done = requests.post(f"{BASE}/api/upload/complete", json={
        "upload_id": info["upload_id"],
        "task_id": task_id,
        "filename": TEST_FILE.name,
        "note_language": "cn",
        "visibility": "private",
    }, timeout=60)
    print("上传完成:", done.status_code, done.text[:200])
    done.raise_for_status()

    # 3. 观察两段进度。
    stage1_values = []
    stage2_values = []
    detail_keys = set()
    deadline = time.time() + 900
    while time.time() < deadline:
        r = requests.get(f"{BASE}/api/jobs/{task_id}", timeout=10)
        data = r.json()
        job = data.get("job", data)
        state = job.get("state")
        s1 = job.get("stage1_progress")
        s2 = job.get("stage2_progress")
        if s1 is not None and (not stage1_values or stage1_values[-1] != s1):
            stage1_values.append(s1)
        if s2 is not None and (not stage2_values or stage2_values[-1] != s2):
            stage2_values.append(s2)
        for key in (job.get("detail_key"), job.get("stage1_detail_key"),
                    job.get("stage2_detail_key")):
            if key:
                detail_keys.add(key)
        print(f"  [{state}] s1={s1} s2={s2} "
              f"s2key={job.get('stage2_detail_key')!r} "
              f"params={job.get('stage2_detail_params')}")
        if state in ("noted", "failed", "unavailable", "cancelled"):
            print("最终:", state)
            print("stage1_progress:", job.get("stage1_progress"))
            print("stage2_progress:", job.get("stage2_progress"))
            print("stage1_detail_key:", job.get("stage1_detail_key"))
            print("stage2_detail_key:", job.get("stage2_detail_key"))
            print("stage2_detail_params:", job.get("stage2_detail_params"))
            print("book_slug:", job.get("book_slug"))
            print("book_id:", job.get("book_id"))
            break
        await asyncio.sleep(3)
    else:
        print("超时")
        return 1

    print("stage1 变化:", stage1_values)
    print("stage2 变化:", stage2_values)
    print("见过的翻译键:", sorted(detail_keys))

    # 4. 检查流式笔记。
    slug = job.get("book_slug") or job.get("book_id")
    if slug:
        live = requests.get(f"{BASE}/api/notes/{slug}/live", timeout=20)
        print("live HTTP:", live.status_code)
        if live.status_code == 200:
            d = live.json()
            print("live:", {k: d.get(k) for k in
                             ("live", "finished", "total", "complete",
                              "stage1_progress", "stage2_progress")})
            print("markdown 长度:", len(d.get("markdown") or ""))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
