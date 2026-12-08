"""对比实验：同一块原文，两条产出路线。

路线 A —— 基于书重新生成笔记（现有 `_read` 路径）。
路线 B —— 把已有笔记翻译成目标语言。

**为什么做这个实验** —— 同一本书上传多次、或换一种语言时，
后端到底是「重新读一遍书」还是「翻译已有笔记」，
直接决定了 token 消耗与笔记质量的取舍。

实验方法：取同一块原文，两条路线各跑一次，
对比产出长度、章节数、token 消耗。

用法：
    /Users/topaz/Projects/py311/bin/python tools/verify_translate_vs_regenerate.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pawread.extract import build_chunks                    # noqa: E402
from pawread.llm import LLMClient                           # noqa: E402
from pawread.prompt_loader import get_prompt_loader          # noqa: E402

#: 实验用的 PDF —— `The_Selfish_Gene` 的上传件。
BOOK_PDF = Path("data/uploads/final/upload-6b1618c0-0201e1f1.pdf")

#: 参与对比的块序号。
CHUNK_INDEX = 115

#: 已有笔记的落盘位置 —— 路线 B 的输入。
EXISTING_NOTE = Path(
    f"data/state/notes/task-6b1622f3-6422f774/chunk-{CHUNK_INDEX:04d}.json")

#: 翻译提示词 —— 路线 B 的核心。
TRANSLATE_PROMPT = """你是一位专业的翻译。把下面这份**读书笔记**翻译成{target}。

## 硬性要求

1. **逐节翻译，结构完全对齐** —— 输入有几个 `###` 小节，输出就有几个。
   小节标题也要翻译，标题层级（`###`）保持不变。
2. **保留全部具体信息** —— 数字、比例、年份、专有名词、公式、表格。
   专有名词与术语译成{target}，并在首次出现时保留英文原词并加括号。
3. **保留 Markdown 表格** —— 输入里的表格要逐行翻译，表格结构不变。
4. **不要增删观点** —— 这是翻译，不是改写或总结。
   输入没说的，不要补；输入说了的，不要省。
5. **只输出译文本身** —— 不要开场白、结尾评述、解释或说明。

## 输入的笔记

{text}
"""


def measure(text: str) -> dict:
    """量一段产出的规模。

    Args:
        text: 产出的正文。

    Returns:
        含字符数、小节数、条目数、行数的字典。
    """
    lines = text.split("\n")
    return {
        "字符数": len(text),
        "小节数": sum(1 for line in lines if line.startswith("###")),
        "条目数": sum(1 for line in lines if line.strip().startswith(("- ", "* "))),
        "表格行数": sum(1 for line in lines if line.strip().startswith("|")),
        "行数": len(lines),
    }


async def main() -> None:
    """跑两条路线并打印对比。

    Returns:
        无。
    """
    client = LLMClient(tier="test")
    loader = get_prompt_loader()

    print("=" * 72)
    print(f"实验对象：{BOOK_PDF.name}  第 {CHUNK_INDEX} 块")
    print("=" * 72)

    chunks = await asyncio.get_running_loop().run_in_executor(
        None, build_chunks, BOOK_PDF)
    chunk = next((c for c in chunks if c.index == CHUNK_INDEX), None)
    if chunk is None:
        print(f"没有第 {CHUNK_INDEX} 块")
        return

    print(f"\n原文长度：{len(chunk.text)} 字符")
    print(f"原文首句：{chunk.text[:120]}...")

    # ---------------------------------------------------------- 路线 A
    print("\n" + "-" * 72)
    print("路线 A：基于原文重新生成笔记（现有流程）")
    print("-" * 72)

    prompt_a = loader.render(
        "reader", "v1",
        title="The_Selfish_Gene",
        chapter=chunk.chapter,
        start_page=chunk.start_page,
        end_page=chunk.end_page,
        text=chunk.text,
    )
    usage_a_before = client.summary()["pool"]["total_tokens"]
    note_a, usage_a = client.complete(prompt_a, max_tokens=4000, temperature=0.2)
    tokens_a = client.summary()["pool"]["total_tokens"] - usage_a_before

    print(f"token：{tokens_a}（prompt {usage_a.prompt_tokens} "
          f"+ completion {usage_a.completion_tokens}）")
    for key, value in measure(note_a).items():
        print(f"  {key}：{value}")
    print("\n--- 前 600 字 ---\n")
    print(note_a[:600])

    # ---------------------------------------------------------- 路线 B
    print("\n" + "-" * 72)
    print("路线 B：翻译已有笔记")
    print("-" * 72)

    existing = json.loads(EXISTING_NOTE.read_text(encoding="utf-8"))
    source_note = existing.get("note") or ""
    print(f"已有笔记长度：{len(source_note)} 字符")

    prompt_b = TRANSLATE_PROMPT.format(target="English", text=source_note)
    usage_b_before = client.summary()["pool"]["total_tokens"]
    note_b, usage_b = client.complete(prompt_b, max_tokens=4000, temperature=0.2)
    tokens_b = client.summary()["pool"]["total_tokens"] - usage_b_before

    print(f"token：{tokens_b}（prompt {usage_b.prompt_tokens} "
          f"+ completion {usage_b.completion_tokens}）")
    for key, value in measure(note_b).items():
        print(f"  {key}：{value}")
    print("\n--- 前 600 字 ---\n")
    print(note_b[:600])

    # ---------------------------------------------------------- 对比
    print("\n" + "=" * 72)
    print("对比")
    print("=" * 72)
    print(f"{'指标':<14}{'路线A(重新生成)':>18}{'路线B(翻译)':>16}")
    for key in measure(note_a):
        print(f"{key:<14}{measure(note_a)[key]:>18}{measure(note_b)[key]:>16}")
    print(f"{'token':<14}{tokens_a:>18}{tokens_b:>16}")
    if tokens_a:
        print(f"\ntoken 倍数（B/A）：{tokens_b / tokens_a:.2f}")

    out_dir = Path("logs")
    out_dir.mkdir(exist_ok=True)
    out = out_dir / f"translate_vs_regenerate_chunk{CHUNK_INDEX}.json"
    out.write_text(json.dumps({
        "chunk_index": CHUNK_INDEX,
        "source_chars": len(chunk.text),
        "route_a": {"tokens": tokens_a, "metrics": measure(note_a),
                    "note": note_a},
        "route_b": {"tokens": tokens_b, "metrics": measure(note_b),
                    "note": note_b},
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n完整结果已写入：{out}")


if __name__ == "__main__":
    asyncio.run(main())
