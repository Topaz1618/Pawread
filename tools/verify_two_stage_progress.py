"""端到端验证：两段进度、说明文字翻译、流式笔记。

跑的是真的后端 —— Redis、MySQL、LLM 都用真的。
"""

import asyncio
import json
import sys
import time
from pathlib import Path

import requests

BASE = "http://127.0.0.1:8026"
ROOT = Path(__file__).resolve().parent.parent
TEST_FILE = ROOT / "data" / "state" / "testbooks" / "系统之美-测试版.txt"


async def main() -> int:
    """跑一遍上传 → 生成笔记 → 检查两段进度与翻译键。"""
    payload = {
        "titles": ["系统之美-测试版"],
        "authors": [""],
        "note_language": "cn",
        "visibility": "private",
    }
    resp = requests.post(f"{BASE}/api/ingest", json=payload, timeout=30)
    print("ingest:", resp.status_code)
    resp.raise_for_status()
    jobs = resp.json()["jobs"]
    job = jobs[0]
    task_id = job["task_id"]
    print("task_id:", task_id)

    # 等任务进入 noting 状态，观察两段进度。
    seen_stage1 = None
    seen_stage2 = None
    saw_detail_key = False
    deadline = time.time() + 600
    while time.time() < deadline:
        detail = requests.get(f"{BASE}/api/jobs/{task_id}", timeout=10).json()
        job = detail.get("job", detail)
        state = job.get("state")
        s1 = job.get("stage1_progress")
        s2 = job.get("stage2_progress")
        if s1 is not None and seen_stage1 is None:
            seen_stage1 = s1
            print(f"[{state}] stage1={s1} stage2={s2} "
                  f"key={job.get('stage2_detail_key')!r}")
        if s2 is not None:
            seen_stage2 = s2
        if job.get("detail_key"):
            saw_detail_key = True
        if state in ("noted", "failed", "unavailable", "cancelled"):
            print("最终状态:", state)
            print("detail:", job.get("detail"))
            print("detail_key:", job.get("detail_key"))
            print("detail_params:", job.get("detail_params"))
            print("stage1_progress:", job.get("stage1_progress"))
            print("stage2_progress:", job.get("stage2_progress"))
            print("stage1_detail_key:", job.get("stage1_detail_key"))
            print("stage2_detail_key:", job.get("stage2_detail_key"))
            print("stage2_detail_params:", job.get("stage2_detail_params"))
            print("book_id:", job.get("book_id"))
            break
        await asyncio.sleep(2)
    else:
        print("超时")
        return 1

    print("saw_detail_key:", saw_detail_key)
    print("两段进度不同:", seen_stage1 != seen_stage2)

    # 检查流式笔记接口。
    book_id = job.get("book_id")
    if book_id:
        live = requests.get(f"{BASE}/api/notes/{book_id}/live", timeout=15).json()
        print("live 接口:", {k: live.get(k) for k in
                             ("live", "finished", "total", "complete",
                              "stage1_progress", "stage2_progress")})
        print("markdown 长度:", len(live.get("markdown") or ""))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
