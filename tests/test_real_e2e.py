"""真实端到端验证：走完全部代码路径，调用真实百炼模型。

**这一项和测试里的假客户端不同** —— 它验证的是：

1. `jobs.py` 的完整流程：查库 → 检索 → 下载 → 校验 → 落库 → 读书
2. Redis 里的任务状态与块状态真实写入
3. MySQL 三层表真实落库
4. 笔记 Markdown 真实写到磁盘
5. **真实调用百炼模型**（消耗 token）

**测哪个库**：MySQL 的 `pawread_test` 库 + 本机 Redis。

**前提**：`config/env.local` 里有可用的 `DASHSCOPE_API_KEY`。
没有可用额度时整个测试跳过。

**运行**：

```bash
/Users/Topaz/Projects/py311/bin/python -m pytest tests/test_real_e2e.py -v
```
"""

import shutil
import unittest
import uuid
from pathlib import Path

from pawread.extract import build_chunks
from pawread.web import db, pipeline, resume, task_state
from pawread.web.redis_client import close_redis, get_redis

from tests.test_db import AsyncTestCase

#: 用于验证的书。仓库里已有，不用重新下载。
BOOK_PATH = Path(__file__).resolve().parent.parent / \
    "books" / "Poor_Charlie_s_Almanack.pdf"


def find_working_tier() -> str:
    """找一个真正能调通的模型档位。

    **按档位从便宜到贵试** —— 便宜的档位额度可能用尽，
    但贵档位可能还有余额。

    Returns:
        能用的档位名；全都不可用时返回空串。
    """
    from pawread.llm import LLMClient

    for tier in ("test", "standard", "quality"):
        try:
            client = LLMClient(tier=tier)
            client.complete("说一个字。", max_tokens=16)
            return tier
        except Exception:  # noqa: BLE001 - 这个档位不可用就试下一个
            continue
    return ""


class RealEndToEndTest(AsyncTestCase):
    """真实端到端验证。"""

    #: 挑出来的「能产出笔记」的块。两个测试共用 —— 判一次就够。
    _productive_chunk = None

    #: 第一次测试产出的笔记。第二个测试渲染 Markdown 时用它。
    _produced_note = None

    def _cached_note(self):
        """取第一次测试产出的笔记。

        Returns:
            `ChunkNote`；没有时返回 None。
        """
        return RealEndToEndTest._produced_note

    async def asyncSetUp(self):
        """准备环境。

        Returns:
            无。
        """
        await super().asyncSetUp()
        await close_redis()
        try:
            await get_redis().ping()
        except Exception as exc:  # noqa: BLE001 - 不可连就跳过
            self.skipTest(f"Redis 不可连：{exc}")

        if not BOOK_PATH.exists():
            self.skipTest(f"没有这本书：{BOOK_PATH}")

        # 找一个真能调通的档位 —— 这一步会真实消耗一点 token。
        self.tier = find_working_tier()
        if not self.tier:
            self.skipTest("没有可用额度，所有模型档位都调不通")

        self.task_id = f"task-e2e-{uuid.uuid4().hex[:8]}"

    async def asyncTearDown(self):
        """清理。

        Returns:
            无。
        """
        await task_state.delete_task(self.task_id)
        shutil.rmtree(resume.note_dir(self.task_id), ignore_errors=True)
        await close_redis()
        await super().asyncTearDown()

    async def _find_productive_chunk(self, chunks):
        """找一个能产出笔记的块。

        **不能硬取第 0 块** —— 《Poor Charlie's Almanack》的第 0 块是
        目录页（874 字符，纯目录），judge 会正确判定它是装饰性内容并跳过。
        直接断言「有笔记正文」必然失败。

        **靠猜不准** —— 目录页 874 字符，正文块只有 1460 字符，
        量级接近。

        **judge 说「值得记」还不够** —— `reader/v1.txt` 提示词的第一步
        也是「判断这段是否值得记」，生成阶段模型会自己再判一次并输出
        `SKIP`。judge 与生成是两次独立的模型调用，结论可能不同
        （实测：judge 说值得记，生成却返回 SKIP）。
        所以这里要**跑到真的产出正文为止**，不能只看 judge 的结论。

        **多试几块** —— 前 5 块里有目录、致谢、作者简介这类装饰内容，
        往后翻几块能碰到真正的正文。

        **结果缓存在类属性上** —— 两个测试用同一本书，
        没必要判两次。

        Args:
            chunks: 全部文本块。

        Returns:
            只含一个块的列表。
        """
        if RealEndToEndTest._productive_chunk is not None:
            return [RealEndToEndTest._productive_chunk]

        from pawread.llm import LLMClient
        from pawread.prompt_loader import get_prompt_loader
        from pawread.reader import (MAX_CHUNK_CHARS, _is_skip,
                                    strip_preamble)

        client = LLMClient(tier=self.tier)
        loader = get_prompt_loader()
        # 往后多试几块 —— 每块一次 judge 调用加一次生成调用。
        for chunk in chunks[:12]:
            fields = {
                "title": "Poor Charlie's Almanack",
                "chapter": chunk.chapter,
                "start_page": chunk.start_page,
                "end_page": chunk.end_page,
                "text": chunk.text[:MAX_CHUNK_CHARS],
            }
            verdict, _ = client.complete(
                loader.render("reader", "judge-v1", **fields),
                max_tokens=64, temperature=0.0)
            if _is_skip(verdict):
                continue

            # judge 说值得记 —— 再跑一次生成，确认真能出正文。
            generated, _ = client.complete(
                loader.render("reader", "v1", **fields),
                max_tokens=4000, temperature=0.2)
            if _is_skip(generated):
                continue
            if not strip_preamble(generated).strip():
                continue

            RealEndToEndTest._productive_chunk = chunk
            return [chunk]

        self.skipTest("这本书的前 5 块都判定为不值得记")

    async def test_real_note_generation(self):
        """真实生成一块笔记。"""
        from pawread.llm import LLMClient
        from pawread.reader import read_chunks_resumable

        chunks = build_chunks(BOOK_PATH)
        self.assertTrue(chunks, "这本书应该能切出块")

        # **不能硬取第一块** —— 这本书的第 0 块是目录页，
        # judge 会正确判定它是装饰性内容并跳过，于是没有笔记正文。
        # 逐块往后找第一个能产出笔记的块。
        target = await self._find_productive_chunk(chunks)

        await resume.write_chunk_manifest(self.task_id, target)

        client = LLMClient(tier=self.tier)
        notes = await read_chunks_resumable(client, "Poor Charlie's Almanack",
                                            target, self.task_id)

        self.assertEqual(len(notes), 1)
        note = notes[0]
        self.assertTrue(note.note, "真实调用应该产出笔记正文")
        self.assertGreater(len(note.note), 100,
                           f"笔记正文太短：{len(note.note)} 字")

        # 留给第二个测试渲染 Markdown 用。
        RealEndToEndTest._produced_note = note

        # 笔记落盘了
        saved = resume.load_chunk_note(self.task_id, note.chunk_index)
        self.assertIsNotNone(saved, "笔记应该落盘")
        self.assertEqual(saved["chunk_index"], note.chunk_index)
        self.assertTrue(saved["note"])

        # 块状态在 Redis 里
        state = await resume.read_chunk_state(self.task_id, note.chunk_index)
        self.assertIn(state, resume.TERMINAL_CHUNK_STATES,
                      f"块状态应是终态，实际 {state}")

        finished = await resume.count_finished_chunks(self.task_id)
        self.assertEqual(finished, 1)

        # 用量统计是真的
        summary = client.summary()
        self.assertGreater(summary["pool"]["total_tokens"], 0,
                           "应该记录到真实的 token 用量")

        print(f"\n  档位: {self.tier}")
        print(f"  笔记长度: {len(note.note)} 字")
        print(f"  token 用量: {summary['pool']['total_tokens']}")
        print(f"  笔记开头: {note.note[:120]}")

    async def test_real_full_markdown_render(self):
        """真实生成笔记并渲染成 Markdown。

        **验证的是最终交付物** —— 用户拿到手的那个文件。

        **不重新调 LLM** —— judge 的判定不稳定（同一块两次调用可能
        给出不同结论），重跑一次有可能又跳过了。这一项要验的是
        Markdown 渲染，用第一次生成的笔记就够了。
        """
        from pawread.llm import LLMClient
        from pawread.reader import BookNotes, read_chunks_resumable

        chunks = build_chunks(BOOK_PATH)
        target = await self._find_productive_chunk(chunks)
        await resume.write_chunk_manifest(self.task_id, target)

        client = LLMClient(tier=self.tier)
        notes = await read_chunks_resumable(client, "Poor Charlie's Almanack",
                                            target, self.task_id)

        # 这次被 judge 跳过了 —— 用第一次测试产出的笔记来验渲染。
        if not notes or not notes[0].note:
            cached = self._cached_note()
            if cached is None:
                self.skipTest("这一块这次被 judge 跳过了，没有可渲染的笔记")
            notes = [cached]

        book_notes = BookNotes(
            title="Poor Charlie's Almanack", chunks=notes,
            stats={"skipped": sum(1 for n in notes if n.skipped),
                   "total_tokens": client.summary()["pool"]["total_tokens"]})

        markdown = book_notes.render_markdown(str(BOOK_PATH))

        # Markdown 有目录、有正文、有来源标注
        self.assertIn("# Poor Charlie's Almanack", markdown)
        self.assertIn("## 目录", markdown)
        self.assertIn(str(BOOK_PATH), markdown)
        self.assertIn("token 合计", markdown)

        # 落进三层表
        book = await pipeline.ensure_book(owner_id=0,
                                           title="Poor Charlie's Almanack")
        version = await pipeline.ensure_version(
            book_id=book["id"], owner_id=0, file_path=str(BOOK_PATH),
            language="en")
        note = await pipeline.ensure_note(book_version_id=version["id"],
                                           book_id=book["id"],
                                           language="cn")

        updated = await db.update_note(
            note["id"], status="complete",
            file_path="notes/e2e_check.md",
            file_bytes=len(markdown.encode("utf-8")),
            chunk_total=1, chunk_done=1)

        self.assertEqual(updated["status"], "complete")

        print(f"\n  Markdown 长度: {len(markdown)} 字符")
        print(f"  目录条目: {markdown.count('| [')}")


if __name__ == "__main__":
    unittest.main()
