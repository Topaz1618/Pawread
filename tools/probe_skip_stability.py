"""临时诊断脚本：测新提示词下各块的 SKIP 稳定性。

**用途** —— 找出在新提示词下能稳定产出笔记（不判 SKIP）的块，
供多语言对比测试使用。

**背景** —— 新提示词（`reader/v1-lang-test.txt`）加了原文忠实性约束，
实测在块 5 上模型会**非确定性**地判 SKIP（有时出笔记，有时 SKIP）。
需要先确认哪些块稳定。

**跑法** ——
    /Users/topaz/Projects/py311/bin/python tools/probe_skip_stability.py
"""

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pawread.extract import build_chunks                      # noqa: E402
from pawread.llm import LLMClient                             # noqa: E402
from pawread.prompt_loader import get_prompt_loader           # noqa: E402
from pawread.reader import MAX_CHUNK_CHARS                    # noqa: E402
from tools.compare_prompt_languages import (                  # noqa: E402
    LANGUAGE_GUIDES, render_prompt)

BOOK = "Never_Split_the_Difference"
MODEL = "qwen-plus-latest"
VERSIONS = ("v1-lang", "v1-lang-test")
ROUNDS = 3


async def main() -> None:
    """扫描块，找出稳定产出的块。

    Returns:
        无。
    """
    loader = get_prompt_loader()
    chunks = build_chunks(ROOT / "books" / f"{BOOK}.pdf")
    client = LLMClient(tier="standard")
    client.pool.pick = lambda tier, estimate=0: MODEL

    out_path = ROOT / "data" / "prompt_language_tests" / "_skip_stability.json"
    report = []

    for index in range(3, 14):
        chunk = chunks[index]
        row = {"chunk": index, "chars": chunk.approx_chars,
               "chapter": chunk.chapter[:60], "runs": {}}
        for version in VERSIONS:
            prompt = render_prompt(
                loader, chunk, BOOK, "zh", version)
            outcomes = []
            for _ in range(ROUNDS):
                text, _ = await client.complete_async(
                    prompt, max_tokens=3000, temperature=0.2)
                skipped = (text or "").strip().upper().startswith("SKIP")
                outcomes.append("SKIP" if skipped else str(len(text)))
            row["runs"][version] = outcomes
        report.append(row)
        print(f"块{index} ({chunk.approx_chars}字): "
              + " | ".join(f"{v}={row['runs'][v]}" for v in VERSIONS),
              flush=True)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n已写入：{out_path}")


if __name__ == "__main__":
    asyncio.run(main())
