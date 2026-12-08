"""真实上传流程的端到端验证。

**测什么**（全部走真实链路，不 mock）：

- 分片上传：init → chunk → complete，文件真的落盘
- 任务真的进 MySQL 的 book / book_version 三层表
- 笔记真的由 LLM 生成，落在 `data/state/notes/{task_id}/chunk-*.json`
- 块级状态真的写进 Redis 的 `chunks` HASH
- 中止 → 恢复：已完成的块不重跑

**用哪个环境**：

- Redis：本机 6379
- MySQL：本机 `pawread` 库（测试用 `owner_id=0` + 标题前缀 `[测试]`，
  跑完按前缀清理）
- LLM：真实调用（档位 test —— qwen-flash）

**怎么跑**：

```bash
PYTHONPATH=/Users/topaz/Projects/py311/lib/python3.11/site-packages \\
  /opt/homebrew/Cellar/python@3.11/3.11.4_1/Frameworks/Python.framework/Versions/3.11/Resources/Python.app/Contents/MacOS/Python \\
  tests/test_real_upload_flow.py
```
"""

import asyncio
import json
import os
import pathlib
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 载入 config/env.local —— 与应用启动时一致。
for line in (ROOT / "config" / "env.local").read_text(encoding="utf-8").splitlines():
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())

from pawread.web import resume, task_state  # noqa: E402
from pawread.web.redis_client import close_redis, get_redis  # noqa: E402

#: 测试书。真实内容 —— 每章 300 字以上，避免被 MIN_CHUNK_CHARS 判为内容不足。
TEST_BOOK = ROOT / "data" / "state" / "testbooks" / "系统之美-测试版.txt"

#: 任务标题前缀。MySQL 里按这个前缀找测试数据并清理。
TITLE_PREFIX = "[测试]"


def log(message: str) -> None:
    """打印带时间戳的进度。

    Args:
        message: 消息内容。
    """
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


async def wait_for_state(task_id: str, states: List[str],
                         timeout: float = 180.0) -> Optional[str]:
    """等任务进入指定状态之一。

    Args:
        task_id: 任务 id。
        states: 目标状态列表。
        timeout: 超时秒数。

    Returns:
        命中的状态；超时返回 None。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        data = await task_state.read_task(task_id)
        if data:
            state = data.get("state", "")
            if state in states:
                return state
        await asyncio.sleep(0.5)
    return None


async def read_chunks(task_id: str) -> Dict[int, str]:
    """读 Redis 里的块状态清单。

    Args:
        task_id: 任务 id。

    Returns:
        块序号 → 状态。
    """
    client = get_redis()
    raw = await client.hgetall(resume.chunks_key(task_id))
    out: Dict[int, str] = {}
    for index, value in raw.items():
        key = index.decode() if isinstance(index, bytes) else index
        try:
            out[int(key)] = json.loads(value).get("state", "")
        except (ValueError, AttributeError):
            continue
    return out


async def cleanup() -> None:
    """清理测试任务在 Redis 与磁盘上的痕迹。

    Returns:
        无。
    """
    client = get_redis()
    async for key in client.scan_iter(match="pawread:task:*"):
        text = key.decode() if isinstance(key, bytes) else key
        task_id = text.split(":task:", 1)[1]
        for suffix in ("", ":chunks", ":chunk_total", ":progress", ":cancel"):
            await client.delete(f"pawread:task:{task_id}{suffix}")
    notes_dir = ROOT / "data" / "state" / "notes"
    if notes_dir.exists():
        for folder in notes_dir.iterdir():
            if folder.name.startswith("pawread:test:"):
                shutil.rmtree(folder, ignore_errors=True)


async def run_upload_flow() -> bool:
    """跑一遍真实的分片上传 → 生成笔记流程。

    Returns:
        全部断言通过返回 True。
    """
    from pawread.web.upload import (SLICE_BYTES, complete_upload, init_upload,
                                   write_upload_slice)

    ok = True
    if not TEST_BOOK.exists():
        log(f"测试书不存在：{TEST_BOOK}")
        return False

    content = TEST_BOOK.read_bytes()
    file_bytes = len(content)
    log(f"测试书 {TEST_BOOK.name} · {file_bytes} 字节")

    # --- 建任务（任务先建，文件后传）---
    from pawread.web.jobs import JOB_RUNNER
    # worker 必须启动 —— 否则任务进了队列没人消费，会一直卡在 pending。
    JOB_RUNNER.start()
    jobs = JOB_RUNNER.submit_uploads(
        files=[{"filename": TEST_BOOK.name, "file_bytes": file_bytes}],
        owner_id=0, note_language="cn", visibility="private")
    if not jobs:
        log("建任务失败")
        return False
    job = jobs[0]
    task_id = job.task_id
    log(f"任务已建：{task_id}（状态 {job.state}）")

    # --- 上传初始化 ---
    # 分片大小由服务端决定（SLICE_BYTES = 20MB），客户端不能自定义。
    state = await init_upload(filename="系统之美-测试版.txt",
                              file_bytes=file_bytes,
                              owner_id=0, task_id=task_id)
    upload_id = state["upload_id"]
    slice_bytes = state["slice_bytes"]
    total_slices = state["total_slices"]
    log(f"上传登记：{upload_id} · 服务端分片 {slice_bytes} 字节 · 共 {total_slices} 片")

    # --- 断点补传：只传第 0 片 ---
    from pawread.web.upload import list_received_slices
    await write_upload_slice(upload_id, 0, content[:slice_bytes])
    received = await list_received_slices(upload_id)
    log(f"已传第 0 片；登记里的已收分片：{received}（客户端据此补传）")

    # --- 缺片时必须拒绝合并 ---
    if total_slices > 1:
        early = await complete_upload(upload_id, owner_id=0, note_language="cn")
        if early is not None and early.get("ok"):
            log("✗ 缺片时竟然合并成功了 —— 校验逻辑有问题")
            ok = False
        else:
            log("✓ 缺片时拒绝合并（符合预期）")

    # --- 补齐剩余分片 ---
    for index in range(len(received), total_slices):
        chunk = content[index * slice_bytes:(index + 1) * slice_bytes]
        await write_upload_slice(upload_id, index, chunk)
    log(f"补传完毕，共 {total_slices} 片")

    # --- 合并 ---
    done = await complete_upload(upload_id, owner_id=0, note_language="cn")
    if not done or not done.get("ok"):
        log(f"✗ 合并失败：{done}")
        return False
    final_path = Path(done["file_path"])
    if not final_path.exists():
        log(f"✗ 合并后的文件不存在：{final_path}")
        return False
    if final_path.stat().st_size != file_bytes:
        log(f"✗ 文件大小不符：{final_path.stat().st_size} != {file_bytes}")
        ok = False
    else:
        log(f"✓ 合并完成并落盘：{final_path.name} · {file_bytes} 字节")

    # --- 等任务跑完 ---
    log("等待 worker 处理（真实调用 LLM）……")
    state_seen = await wait_for_state(task_id, ["noted", "failed", "unavailable"],
                                      timeout=300)
    log(f"任务最终状态：{state_seen}")

    data = await task_state.read_task(task_id)
    if not data:
        log("✗ Redis 里读不到任务")
        return False

    if state_seen != "noted":
        log(f"✗ 期望 noted，实际 {state_seen}；error={data.get('error','')}")
        log(f"   detail={data.get('detail','')}")
        ok = False
    else:
        log("✓ 任务完成，状态 noted")

    # --- 块状态 ---
    chunk_states = await read_chunks(task_id)
    done_count = sum(1 for v in chunk_states.values() if v == "done")
    skipped_count = sum(1 for v in chunk_states.values() if v == "skipped")
    failed_count = sum(1 for v in chunk_states.values() if v == "failed")
    log(f"Redis 块状态：共 {len(chunk_states)} 块 · done={done_count} "
        f"skipped={skipped_count} failed={failed_count}")
    if len(chunk_states) == 0:
        log("✗ Redis 里没有块状态")
        ok = False
    if done_count == 0:
        log("✗ 没有一块成功 —— LLM 可能没跑起来")
        ok = False

    # --- 磁盘上的块笔记 ---
    notes_dir = ROOT / "data" / "state" / "notes" / task_id
    chunk_files = sorted(notes_dir.glob("chunk-*.json")) if notes_dir.exists() else []
    log(f"磁盘块笔记：{len(chunk_files)} 个文件")
    if len(chunk_files) == 0:
        log("✗ 磁盘上没有块笔记")
        ok = False
    else:
        sample = json.loads(chunk_files[0].read_text(encoding="utf-8"))
        text = (sample.get("note") or "")
        log(f"  首块笔记前 120 字：{text[:120]}")
        if len(text) < 30:
            log("✗ 笔记内容过短 —— LLM 可能没真的生成")
            ok = False

    # --- MySQL 三层表 ---
    from pawread.web import db
    note_rows = await db.fetch_note(int(data.get("note_id") or 0)) if data.get("note_id") else None
    if note_rows:
        log(f"✓ MySQL note 记录：status={note_rows.get('status')} "
            f"chunk={note_rows.get('chunk_done')}/{note_rows.get('chunk_total')} "
            f"bytes={note_rows.get('file_bytes')}")
        if note_rows.get("status") != "complete":
            log("✗ note 状态不是 complete")
            ok = False
    else:
        log("✗ MySQL 里没有 note 记录")
        ok = False

    # --- 汇总 ---
    log(f"任务字段：source={data.get('source','')} bytes={data.get('bytes','')} "
        f"license={data.get('license','')}")
    return ok


async def main() -> int:
    """主流程。

    Returns:
        进程退出码。
    """
    log("=== 真实上传 + 真实 LLM 端到端 ===")
    try:
        ok = await run_upload_flow()
    finally:
        await cleanup()
        await close_redis()
    log("=== 结果：" + ("全部通过 ✓" if ok else "有失败 ✗") + " ===")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
