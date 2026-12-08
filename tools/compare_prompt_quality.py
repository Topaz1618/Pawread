"""对比测试：一句话提示词 vs 长提示词。

**测什么** —— 用户认为「生成详细笔记，不允许丢失和压缩内容，
不要修改原意，禁止偷懒！！！」这一句话的生成质量，比 `reader/v1.txt`
那篇长提示词更好。

**怎么测才公平** —— 两次调用必须落在同一个模型上，
否则没法比。`LLMClient.pool.pick` 被替换成固定模型。
还要挑一块长提示词**能产出笔记**的正文 —— 叙事段落长提示词
会判 SKIP，比不出质量差异。

运行：

```bash
/Users/topaz/Projects/py311/bin/python tools/compare_prompt_quality.py
```
"""

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pawread.extract import build_chunks                     # noqa: E402
from pawread.llm import LLMClient                            # noqa: E402
from pawread.prompt_loader import get_prompt_loader          # noqa: E402
from pawread.reader import MAX_CHUNK_CHARS                   # noqa: E402

#: 用来测试的书。
BOOK_PATH = ROOT / "books" / "Never_Split_the_Difference.pdf"

#: 一句话提示词 —— 用户认为它比长提示词好。
ONELINER = "生成详细笔记，不允许丢失和压缩内容，不要修改原意，禁止偷懒！！！"

#: 显式指定模型 —— 不要用轮转，轮转会选到翻译模型。
MODEL = "qwen-plus-latest"

#: 书名。
TITLE = "Never Split the Difference"

#: ★ 试多少块才找到「长提示词能出笔记」的正文。
MAX_TRIES = 25


def render_oneliner(chunk) -> str:
    """把一句话提示词与原文拼在一起。

    Args:
        chunk: 文本块。

    Returns:
        完整的提示词文本。
    """
    return (
        f"{ONELINER}\n\n"
        f"书名：{TITLE}\n"
        f"章节：{chunk.chapter}\n"
        f"页码：第 {chunk.start_page} 到 {chunk.end_page} 页\n\n"
        f"正文：\n{chunk.text[:MAX_CHUNK_CHARS]}"
    )


def make_fields(chunk):
    """组装提示词占位符。

    Args:
        chunk: 文本块。

    Returns:
        占位符字典。
    """
    return {
        "title": TITLE,
        "chapter": chunk.chapter,
        "start_page": chunk.start_page,
        "end_page": chunk.end_page,
        "text": chunk.text[:MAX_CHUNK_CHARS],
    }


async def generate(client, prompt, max_tokens=8000):
    """跑一次生成。

    Args:
        client: LLM 客户端。
        prompt: 提示词。
        max_tokens: 输出上限。

    Returns:
        `(文本, 模型名, 耗时毫秒)`；失败时文本为空串。
    """
    try:
        content, usage = await client.complete_async(
            prompt, max_tokens=max_tokens, temperature=0.2)
    except Exception as exc:  # noqa: BLE001
        print(f"  调用失败：{type(exc).__name__}: {exc}")
        return "", "", 0
    return content or "", usage.model, usage.latency_ms


def stats(text):
    """数一段笔记的结构。

    Args:
        text: 笔记文本。

    Returns:
        `(小节数, 要点数, 表格行数, 字符数)`。
    """
    return (text.count("\n###"), text.count("\n*") + text.count("\n-"),
            text.count("\n|"), len(text))


async def main() -> None:
    """跑对比测试。

    Returns:
        无。
    """
    chunks = build_chunks(BOOK_PATH)
    print(f"《{BOOK_PATH.stem}》切出 {len(chunks)} 块")

    client = LLMClient(tier="standard")
    # ★ 直接指定模型，绕开轮转 ——
    # ★ 轮转会选到 `qwen-mt-flash` 这类翻译模型，
    # ★ 返回的是译文而不是笔记；两次调用落到不同模型上
    # ★ 也没法公平对比。`pick()` 挂在 `pool` 上，不是 client 上。
    client.pool.pick = lambda tier, estimate=0: MODEL

    loader = get_prompt_loader()

    # ★ 逐块试，直到长提示词产出真正的笔记（不是 SKIP）——
    # ★ 叙事段落长提示词会判 SKIP，那比不出质量差异。
    chosen = None
    long_text = ""
    for candidate in chunks:
        if candidate.approx_chars < 1500:
            continue
        fields = make_fields(candidate)
        text, model, _ = await generate(
            client, loader.render("reader", "v1", **fields), max_tokens=8000)
        if len(text) > 500 and not text.strip().upper().startswith("SKIP"):
            chosen = candidate
            long_text = text
            break
        if chosen is None:
            chosen = candidate

    if chosen is None:
        print("没有找到可测的块")
        return

    chunk = chosen
    print(f"\n用第 {chunk.index} 块（{chunk.approx_chars} 字符）")
    print(f"章节：{chunk.chapter}")
    print(f"页码：第 {chunk.start_page}-{chunk.end_page} 页")

    # ── 一句话提示词 ─────────────────────────────────────────────
    one, model_one, ms_one = await generate(
        client, render_oneliner(chunk))

    print("\n" + "=" * 78)
    print("### A · 一句话提示词")
    print("=" * 78)
    print(f"--- 模型：{model_one} | 输出 {len(one)} 字符 | 耗时 {ms_one}ms ---")
    print()
    print(one)

    # ── 长提示词 ────────────────────────────────────────────────
    print("\n" + "=" * 78)
    print("### B · reader/v1.txt 长提示词")
    print("=" * 78)
    print(f"--- 模型：{model_one} | 输出 {len(long_text)} 字符 ---")
    print()
    print(long_text)

    # ── 对比 ────────────────────────────────────────────────────
    h1, b1, t1, c1 = stats(one)
    h2, b2, t2, c2 = stats(long_text)
    print("\n" + "=" * 78)
    print("### 对比")
    print("=" * 78)
    print(f"{'':16}{'一句话':>14}{'长提示词':>14}")
    print(f"{'字符数':16}{c1:>14}{c2:>14}")
    print(f"{'小节标题':16}{h1:>14}{h2:>14}")
    print(f"{'要点数':16}{b1:>14}{b2:>14}")
    print(f"{'表格行':16}{t1:>14}{t2:>14}")

    # ★ 关键指标 —— 笔记与原文的重复度。
    # ★ 「不允许丢失和压缩内容」如果被模型理解成「逐字抄一遍」，
    # ★ 重复度会接近 100% —— 那不是笔记，是原文复制。
    def overlap(text):
        """算笔记里有多少内容来自原文。

        Args:
            text: 笔记文本。

        Returns:
            0-1 的比例。
        """
        source = chunk.text[:MAX_CHUNK_CHARS]
        src_lines = {ln.strip() for ln in source.splitlines()
                     if len(ln.strip()) > 20}
        note_lines = {ln.strip() for ln in text.splitlines()
                      if len(ln.strip()) > 20}
        if not src_lines or not note_lines:
            return 0.0
        return len(src_lines & note_lines) / len(src_lines)

    print(f"\n原文行被笔记复现的比例：")
    print(f"  一句话提示词：{overlap(one) * 100:.1f}%")
    print(f"  长提示词：    {overlap(long_text) * 100:.1f}%")


if __name__ == "__main__":
    asyncio.run(main())
