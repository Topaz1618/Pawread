"""断点续传的测试。

**测什么**：
- 切片信息切完就写进 Redis，块状态初始为 `pending`
- 处理完一片，Redis 里那一片的状态更新成 `done`，笔记落到磁盘
- 中断后重跑：已完成的块复用磁盘上的笔记，不再调 LLM
- 从第一个未完成的块继续
- 进度分母是总块数，被跳过的块也占位

**测哪个库**：本机 Redis。测试用的任务 id 带 `pawread:test:task` 前缀，
跑完删掉，不碰线上任务数据。

**不碰 LLM**：用假客户端替代，只记录被调用了几次。

运行：

```bash
/Users/Topaz/Projects/py311/bin/python -m pytest tests/test_resume.py -v
```
"""

from __future__ import annotations

import shutil
import uuid
from typing import List

import pytest

from pawread.extract import TextChunk
from pawread.reader import ChunkNote, read_chunks_resumable
from pawread.web import redis_client, resume

#: 测试用的任务 id 前缀。
TEST_TASK_PREFIX = "pawread:test:task"

#: pytest-asyncio 的模式配置。放在这里而不是 pytest.ini 里，
#: 是为了让这个文件可以单独跑。
pytestmark = pytest.mark.asyncio


def make_chunks(count: int = 3) -> List[TextChunk]:
    """造几个测试用的文本块。

    Args:
        count: 块数。

    Returns:
        文本块列表。
    """
    return [
        TextChunk(
            index=i,
            start_page=i * 10 + 1,
            end_page=i * 10 + 10,
            chapter=f"第 {i + 1} 章",
            text=f"这是第 {i + 1} 章的正文内容。" * 50,
            approx_chars=500,
            skipped_front_matter=False,
            insufficient=False,
        )
        for i in range(count)
    ]


class FakeClient:
    """假 LLM 客户端。

    记录调用次数，不真的调模型。
    """

    def __init__(self) -> None:
        self.calls: List[str] = []

    def complete(self, prompt: str, max_tokens: int = 0,
                 temperature: float = 0.0):
        """假装完成一次调用。

        Args:
            prompt: 提示词。
            max_tokens: 最大 token 数。
            temperature: 采样温度。

        Returns:
            `(文本, 用量)` 二元组。
        """
        self.calls.append(prompt)
        # 足够多的汉字，让 is_chinese_heavy 通过。
        return ("这是一段足够长的中文笔记正文，用来通过中文检测。" * 5, None)


@pytest.fixture
async def task_id():
    """造一个测试用的任务 id。

    **每个测试前重建 Redis 客户端** —— 客户端是进程内单例，
    第一次建立连接时绑定了那个事件循环。pytest 每个测试用新的
    事件循环，不重建就会撞上 "Event loop is closed"。

    Yields:
        任务 id 字符串。
    """
    redis_client._redis = None
    tid = f"{TEST_TASK_PREFIX}-{uuid.uuid4().hex[:8]}"
    yield tid
    shutil.rmtree(resume.note_dir(tid), ignore_errors=True)


async def test_manifest_written_to_redis(task_id):
    """切片信息切完就写进 Redis。"""
    chunks = make_chunks(3)

    ok = await resume.write_chunk_manifest(task_id, chunks)
    assert ok, "切片清单应写入成功"

    manifest = await resume.read_chunk_manifest(task_id)
    assert len(manifest) == 3, "清单里应有 3 片"

    first = manifest[0]
    assert first["index"] == 0
    assert first["start_page"] == 1
    assert first["end_page"] == 10
    assert first["chapter"] == "第 1 章"
    assert first["state"] == resume.CHUNK_STATE_PENDING, "初始状态应为 pending"

    # 清单里必须有原文位置 —— 磁盘上只有笔记，靠这个定位原文
    assert "start_page" in first and "end_page" in first


async def test_chunk_state_updated_after_each_chunk(task_id):
    """处理完一片，Redis 里那一片的状态更新成 done。"""
    chunks = make_chunks(2)
    await resume.write_chunk_manifest(task_id, chunks)

    client = FakeClient()
    await read_chunks_resumable(client, "测试书", chunks, task_id)

    manifest = await resume.read_chunk_manifest(task_id)
    assert all(r["state"] == resume.CHUNK_STATE_DONE for r in manifest), \
        "全部处理完后每片都应是 done"

    # 笔记落磁盘
    saved = resume.load_chunk_note(task_id, 0)
    assert saved is not None, "笔记应落盘"
    assert saved["note"], "笔记正文不应为空"
    assert saved["chunk_index"] == 0


async def test_resume_skips_completed_chunks(task_id):
    """中断后重跑：已完成的块不再调 LLM。"""
    chunks = make_chunks(3)
    await resume.write_chunk_manifest(task_id, chunks)

    # 模拟中断：只处理完第 0 片
    await resume.update_chunk_state(task_id, 0, resume.CHUNK_STATE_DONE)
    note = ChunkNote(chunk_index=0, start_page=1, end_page=10,
                     chapter="第 1 章", note="已生成的笔记内容")
    resume.save_chunk_note(task_id, 0, note)

    client = FakeClient()
    notes = await read_chunks_resumable(client, "测试书", chunks, task_id)

    # 第 0 片复用了磁盘上的笔记，没调 LLM
    assert notes[0].note == "已生成的笔记内容", "应复用已落盘的笔记"
    # 剩下两片才调了 LLM。每片调两次：judge 一次 + generate 一次
    assert len(client.calls) == 4, \
        f"应只调 4 次 LLM（2 片 × 2 次），实际 {len(client.calls)}"


async def test_resume_starts_at_first_unfinished(task_id):
    """从第一个未完成的片继续。"""
    chunks = make_chunks(4)
    await resume.write_chunk_manifest(task_id, chunks)

    # 模拟处理到第 2 片时被杀 —— 第 2 片停在 running
    for i in (0, 1):
        await resume.update_chunk_state(task_id, i, resume.CHUNK_STATE_DONE)
        resume.save_chunk_note(task_id, i, ChunkNote(
            chunk_index=i, start_page=i * 10 + 1, end_page=i * 10 + 10,
            chapter=f"第 {i + 1} 章", note=f"第 {i + 1} 片笔记"))
    await resume.update_chunk_state(task_id, 2, resume.CHUNK_STATE_RUNNING)

    resume_index = await resume.find_resume_index(task_id)
    assert resume_index == 2, f"断点应是第 2 片，实际 {resume_index}"

    client = FakeClient()
    notes = await read_chunks_resumable(client, "测试书", chunks, task_id)

    assert len(notes) == 4, "应处理完全部 4 片"
    assert notes[0].note == "第 1 片笔记"
    assert notes[1].note == "第 2 片笔记"
    # 第 2 片是 running 状态，要重跑。
    # 第 3 片本来就是 pending，也要跑。
    # 每片调两次：judge 一次 + generate 一次，共 4 次。
    assert len(client.calls) == 4, \
        f"running 的片要重跑，共应调 4 次，实际 {len(client.calls)}"


async def test_progress_counts_skipped_chunks(task_id):
    """被跳过的块也占位，进度能走满。"""
    chunks = make_chunks(3)
    await resume.write_chunk_manifest(task_id, chunks)

    # 第 1 片被跳过
    await resume.update_chunk_state(task_id, 0, resume.CHUNK_STATE_DONE)
    await resume.update_chunk_state(task_id, 1, resume.CHUNK_STATE_SKIPPED)
    await resume.update_chunk_state(task_id, 2, resume.CHUNK_STATE_DONE)

    finished = await resume.count_finished_chunks(task_id)
    assert finished == 3, f"终态块应为 3（done 2 + skipped 1），实际 {finished}"


async def test_resume_index_none_when_all_done(task_id):
    """全部完成时没有断点。"""
    chunks = make_chunks(2)
    await resume.write_chunk_manifest(task_id, chunks)
    for c in chunks:
        await resume.update_chunk_state(task_id, c.index,
                                        resume.CHUNK_STATE_DONE)

    assert await resume.find_resume_index(task_id) is None
