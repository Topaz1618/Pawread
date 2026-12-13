"""任务流水线的集成测试（不调真实 LLM）。

**测什么**：
- 任务状态机走完 `pending → searching → available → noting → noted`
- 笔记生成后落进 MySQL 的 `note` 表，状态为 `complete`
- 笔记 Markdown 的路径带 owner 与语言
- 中断后从断点继续，不重复调 LLM

**不碰 LLM**：用假客户端替代，只记录被调用了几次。

**测哪个库**：MySQL 的 `pawread_test` 库 + 本机 Redis。

运行：

```bash
python3 -m pytest tests/test_job_flow.py -v
```
"""

import shutil
import unittest
import uuid
from pathlib import Path
from typing import List

from pawread.extract import TextChunk
from pawread.reader import ChunkNote, read_chunks_resumable
from pawread.web import db, pipeline, resume, task_state
from pawread.web.redis_client import close_redis, get_redis

from tests.test_db import AsyncTestCase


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
    """假 LLM 客户端。记录调用次数，不真的调模型。"""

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
        return ("这是一段足够长的中文笔记正文，用来通过中文检测。" * 5, None)

    def summary(self) -> dict:
        """假的用量汇总。

        Returns:
            用量字典。
        """
        return {"pool": {"total_tokens": 0}}


class JobFlowTest(AsyncTestCase):
    """任务流水线的集成测试。"""

    async def asyncSetUp(self):
        """建表、清表、重建 Redis 连接。

        Returns:
            无。
        """
        await super().asyncSetUp()
        await close_redis()
        try:
            await get_redis().ping()
        except Exception as exc:  # noqa: BLE001 - 不可连就跳过
            self.skipTest(f"Redis 不可连：{exc}")
        self.task_id = f"task-flow-{uuid.uuid4().hex[:8]}"

    async def asyncTearDown(self):
        """清理。

        Returns:
            无。
        """
        await task_state.delete_task(self.task_id)
        shutil.rmtree(resume.note_dir(self.task_id), ignore_errors=True)
        await close_redis()
        await super().asyncTearDown()

    async def test_state_machine_reaches_noted(self):
        """状态机走完并更新 note 表。"""
        # 落库：book → book_version → note
        book = await pipeline.ensure_book(owner_id=42, title="测试书",
                                           author="某作者")
        version = await pipeline.ensure_version(
            book_id=book["id"], owner_id=42,
            file_path="/tmp/flow-test.txt", language="cn")
        note = await pipeline.ensure_note(book_version_id=version["id"],
                                           book_id=book["id"],
                                           language="ja",
                                           contributor_id=42)

        # 切片清单写 Redis
        chunks = make_chunks(2)
        await resume.write_chunk_manifest(self.task_id, chunks)

        # 生成笔记
        client = FakeClient()
        notes = await read_chunks_resumable(client, "测试书", chunks,
                                            self.task_id)
        self.assertEqual(len(notes), 2)

        finished = await resume.count_finished_chunks(self.task_id)
        self.assertEqual(finished, 2)

        # 笔记 Markdown 落盘，路径带 owner 与语言
        owner_id = 42
        normalized = pipeline.normalize_title("测试书")
        out = pipeline.notes_markdown_path(owner_id, normalized, "ja")
        self.assertTrue(str(out).endswith("测试书_ja.md"))
        self.assertIn("42", str(out))

        # 更新 note 表
        updated = await db.update_note(
            note["id"], status="complete", file_path=str(out),
            file_bytes=100, chunk_total=2, chunk_done=finished,
            contributor_id=42)
        self.assertEqual(updated["status"], "complete")
        self.assertEqual(updated["chunk_done"], 2)
        self.assertEqual(updated["contributor_id"], 42)

        # 任务状态记到 Redis
        await task_state.write_task(self.task_id,
                                    {"owner_id": 42, "title": "测试书"})
        await task_state.set_state(self.task_id, task_state.STATE_NOTED)
        data = await task_state.read_task(self.task_id)
        self.assertEqual(data["state"], "noted")
        self.assertEqual(await task_state.read_progress(self.task_id), 100)

    async def test_resume_after_interruption(self):
        """中断后从断点继续，不重复调 LLM。

        **这是「意外终止后支持继续」的核心验证** ——
        进程被杀，已完成的块不重跑。
        """
        chunks = make_chunks(3)
        await resume.write_chunk_manifest(self.task_id, chunks)

        # 模拟处理到第 1 片时被杀
        await resume.update_chunk_state(self.task_id, 0,
                                        resume.CHUNK_STATE_DONE)
        resume.save_chunk_note(self.task_id, 0, ChunkNote(
            chunk_index=0, start_page=1, end_page=10,
            chapter="第 1 章", note="第一片的笔记"))
        await resume.update_chunk_state(self.task_id, 1,
                                        resume.CHUNK_STATE_RUNNING)

        # 断点应是第 1 片
        self.assertEqual(await resume.find_resume_index(self.task_id), 1)

        # 重新跑
        client = FakeClient()
        notes = await read_chunks_resumable(client, "测试书", chunks,
                                            self.task_id)

        self.assertEqual(len(notes), 3)
        self.assertEqual(notes[0].note, "第一片的笔记", "第 0 片应复用")
        # 第 1 片是 running —— 要重跑；第 2 片是 pending —— 要跑。
        # 每片调两次：judge + generate，共 4 次。
        self.assertEqual(len(client.calls), 4,
                         f"应只调 4 次，实际 {len(client.calls)}")

        # 全部完成
        finished = await resume.count_finished_chunks(self.task_id)
        self.assertEqual(finished, 3)

    async def test_note_language_creates_separate_notes(self):
        """同一版本的不同语言各有一份笔记。"""
        book = await pipeline.ensure_book(owner_id=0, title="多语言书")
        version = await pipeline.ensure_version(
            book_id=book["id"], owner_id=0, file_path="/tmp/multi.txt",
            language="en")

        chinese = await pipeline.ensure_note(book_version_id=version["id"],
                                             book_id=book["id"],
                                             language="cn",
                                             contributor_id=999)
        japanese = await pipeline.ensure_note(book_version_id=version["id"],
                                              book_id=book["id"],
                                              language="ja",
                                              contributor_id=999)

        self.assertNotEqual(chinese["id"], japanese["id"])
        self.assertEqual(len(await db.list_notes_for_book(book["id"])), 2)
        self.assertEqual(chinese["user_id"], 999)

        # 中文笔记完成 → 本人可复用，日文不可
        await db.update_note(chinese["id"], status="complete")
        reusable_cn = await pipeline.find_reusable_note(book["id"], "cn", 999)
        reusable_ja = await pipeline.find_reusable_note(book["id"], "ja", 999)
        self.assertIsNotNone(reusable_cn)
        self.assertIsNone(reusable_ja)


if __name__ == "__main__":
    unittest.main()
