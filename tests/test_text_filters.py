"""`extract.is_noise_page` 与 `reader.strip_preamble` 的回归测试。

**测什么**：

- `is_noise_page` 不能把中文正文当成噪声页丢掉
  （修复前：任何不足 120 字的中文段落都被判成噪声，
  项目默认笔记语言是中文，等于把中文书的正文全扔掉）
- `strip_preamble` 要剥掉模型包在整篇笔记外面的 ```markdown 围栏
  （修复前：整章被渲染成代码块，标题与列表都不生效）

**不碰外部依赖**：纯函数，不调 LLM，不连数据库。

**怎么跑**：

```bash
python3 -m pytest tests/test_text_filters.py -v
```
"""

import unittest

from pawread.extract import is_noise_page
from pawread.reader import _is_skip, strip_preamble


class NoisePageDetectionTest(unittest.TestCase):
    """噪声页判定的回归测试。"""

    def test_chinese_paragraph_is_not_noise(self) -> None:
        """中文正文不该被判成噪声页。

        这是核心回归 —— 修复前 `is_noise_page` 只数英文单词，
        中文段落一个都数不到，全部被判成噪声丢弃。
        """
        text = ("假设你每年投入一百元，年化收益率是百分之十。"
                "第一年年末你有一百一十元，第二年年末你有一百二十一元。")
        self.assertFalse(is_noise_page(text))

    def test_english_paragraph_is_not_noise(self) -> None:
        """英文正文同样不算噪声。"""
        text = ("This is a normal paragraph with several English words "
                "in it that should be kept for sure.")
        self.assertFalse(is_noise_page(text))

    def test_page_footer_is_noise(self) -> None:
        """纯页码残留算噪声。"""
        self.assertTrue(is_noise_page("第 12 页"))

    def test_short_english_fragment_is_noise(self) -> None:
        """英文残片算噪声。"""
        self.assertTrue(is_noise_page("The end."))

    def test_long_text_is_never_noise(self) -> None:
        """超长的段落一律不算噪声 —— 长度优先。"""
        self.assertFalse(is_noise_page("字" * 200))


class StripPreambleTest(unittest.TestCase):
    """`strip_preamble` 的回归测试。"""

    def test_removes_markdown_fence(self) -> None:
        """整篇笔记包在 ```markdown 里时要剥掉围栏。

        修复前围栏会留在笔记里，渲染器把整章当代码块。
        """
        raw = ("```markdown\n"
               "### 1. 复利的数值对比\n\n"
               "- **初始投入**：每年一百元。\n"
               "```")
        cleaned = strip_preamble(raw)
        self.assertNotIn("```", cleaned)
        self.assertIn("### 1. 复利的数值对比", cleaned)
        self.assertIn("- **初始投入**：每年一百元。", cleaned)

    def test_removes_bare_fence(self) -> None:
        """裸围栏（没有语言标注）也要剥掉。"""
        raw = "```\n### 标题\n```"
        cleaned = strip_preamble(raw)
        self.assertNotIn("```", cleaned)
        self.assertIn("### 标题", cleaned)

    def test_keeps_inner_fence_content(self) -> None:
        """围栏里的内容要保留 —— 只剥围栏行本身。"""
        raw = "```markdown\n正文内容在这里\n```"
        cleaned = strip_preamble(raw)
        self.assertIn("正文内容在这里", cleaned)

    def test_removes_self_report(self) -> None:
        """结尾的自我交代要删掉。"""
        raw = ("### 1. 标题\n\n"
               "- 要点一\n\n"
               "（本笔记完整无删减，内容忠实原文）")
        cleaned = strip_preamble(raw)
        self.assertIn("- 要点一", cleaned)
        self.assertNotIn("本笔记完整无删减", cleaned)

    def test_keeps_normal_note_untouched(self) -> None:
        """正常笔记不该被动过。"""
        raw = "### 1. 标题\n\n- **要点**：内容\n\n正文段落。"
        cleaned = strip_preamble(raw)
        self.assertIn("### 1. 标题", cleaned)
        self.assertIn("- **要点**：内容", cleaned)
        self.assertIn("正文段落。", cleaned)


class SkipMarkerTest(unittest.TestCase):
    """`SKIP` 标记的识别。"""

    def test_detects_skip_marker(self) -> None:
        """模型输出 SKIP 时要认出来。"""
        self.assertTrue(_is_skip("SKIP"))
        self.assertTrue(_is_skip("skip"))
        self.assertTrue(_is_skip("  SKIP  "))

    def test_detects_skip_on_first_line(self) -> None:
        """SKIP 在第一行时也算 —— 后面跟着说明文字不影响判断。"""
        self.assertTrue(_is_skip("SKIP\n\n这一段是版权声明。"))

    def test_normal_note_is_not_skip(self) -> None:
        """正常笔记不该被当成 SKIP。"""
        self.assertFalse(_is_skip("### 1. 标题\n\n- 要点一"))
        self.assertFalse(_is_skip("下面是这一章的笔记：\n\n### 标题"))

    def test_empty_output_is_skip(self) -> None:
        """空输出按跳过处理 —— 没什么可记的。"""
        self.assertTrue(_is_skip(""))
        self.assertTrue(_is_skip("   \n  "))


class ChunkNoteSkipHandlingTest(unittest.IsolatedAsyncioTestCase):
    """生成阶段的 SKIP 与空正文要记成「跳过」。

    **回归**：修复前 `reader/v1.txt` 提示词第一步就是
    「判断这段是否值得记」，模型会自己返回 `SKIP`。
    不认这个标记的话，那一块会被记成「已完成但正文为空」——
    进度条走满了，却什么都没产出。
    """

    async def asyncSetUp(self):
        """重建 Redis 连接。

        **每个用例都要重建** —— Redis 客户端是进程级单例，
        连接绑定在第一次创建它的事件循环上。
        循环关掉之后再用就会报 `Event loop is closed`。
        """
        from pawread.web.redis_client import close_redis, get_redis
        await close_redis()
        try:
            await get_redis().ping()
        except Exception as exc:  # noqa: BLE001 - 不可连就跳过
            self.skipTest(f"Redis 不可连：{exc}")

    async def asyncTearDown(self):
        """关掉连接，别把已关闭的循环留给下一个用例。"""
        from pawread.web.redis_client import close_redis
        await close_redis()

    async def test_generation_skip_is_marked_skipped(self) -> None:
        """生成阶段返回 SKIP 时，该块要记成跳过。"""
        notes = await _run_read_chunk(client=_StubClient("SKIP"))
        self.assertEqual(len(notes), 1)
        self.assertTrue(notes[0].skipped,
                        "生成阶段返回 SKIP 时应该记成跳过")
        self.assertEqual(notes[0].note, "", "跳过的块不该有笔记正文")
        self.assertIn("装饰性", notes[0].skip_reason)

    async def test_empty_note_body_is_marked_skipped(self) -> None:
        """清理之后正文空了 —— 记成跳过，不记成「已完成」。"""
        notes = await _run_read_chunk(client=_StubClient("```markdown\n```"))
        self.assertEqual(len(notes), 1)
        self.assertTrue(notes[0].skipped,
                        "正文为空应该记成跳过")
        self.assertIn("没有产出", notes[0].skip_reason)

    async def test_normal_output_is_not_skipped(self) -> None:
        """正常产出不该被标成跳过。"""
        notes = await _run_read_chunk(
            client=_StubClient("### 1. 标题\n\n- **要点**：内容足够长的一段中文正文。"))
        self.assertEqual(len(notes), 1)
        self.assertFalse(notes[0].skipped)
        self.assertIn("标题", notes[0].note)


class _StubClient:
    """假的 LLM 客户端 —— 只返回固定的正文。"""

    def __init__(self, output: str) -> None:
        self.output = output
        self.calls: list = []

    def complete(self, prompt: str, **kwargs) -> tuple:
        """返回固定输出。

        Args:
            prompt: 提示词。
            **kwargs: 其余参数。

        Returns:
            `(输出, 用量)` 二元组。
        """
        self.calls.append(prompt)
        # judge 阶段先返回「值得记」，让流程走到生成阶段。
        if len(self.calls) == 1:
            return "值得记", _StubUsage()
        return self.output, _StubUsage()

    def summary(self) -> dict:
        """返回用量汇总。

        Returns:
            含 `pool` 的字典。
        """
        return {"pool": {"total_tokens": 0}}


class _StubUsage:
    """假的用量记录。"""

    def to_dict(self) -> dict:
        """转为字典。

        Returns:
            空字典。
        """
        return {}


async def _run_read_chunk(client) -> list:
    """跑一块笔记生成。

    Args:
        client: 假的 LLM 客户端。

    Returns:
        笔记记录列表。
    """
    from pawread.extract import TextChunk
    from pawread.reader import read_chunks_resumable

    chunk = TextChunk(
        index=0,
        text="这一段正文有足够多的汉字，够触发一次真实的生成调用，"
             "不会因为内容不足被提前跳过。",
        chapter="第一章",
        start_page=1,
        end_page=2,
    )

    return await read_chunks_resumable(
        client, "测试书", [chunk], "task-test-skip",
        judge=True, judge_version="judge-v1")


if __name__ == "__main__":
    unittest.main()
