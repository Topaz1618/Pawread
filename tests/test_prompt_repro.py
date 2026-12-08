"""复现：为什么流水线里的笔记变成了逐字誊录。

**要查的事**：

同一块中文原文，用与流水线完全相同的参数调用，比较：

- 直接调用 v3（temperature=0.2）
- 先跑 judge 再调用 v3
- v3 但不带 `页码` 字段（v3 模板里其实没有页码）

**假设**：模型在低温度下更容易滑向「照抄」，而 judge 提示词里
出现的「原文」「正文」这类措辞可能与生成提示词叠加后强化了誊录倾向。

**怎么跑**：

```bash
PYTHONPATH=/Users/topaz/Projects/py311/lib/python3.11/site-packages \\
  /opt/homebrew/Cellar/python@3.11/3.11.4_1/Frameworks/Python.framework/Versions/3.11/Resources/Python.app/Contents/MacOS/Python \\
  tests/test_prompt_repro.py
```
"""

import asyncio
import json
import os
import pathlib
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

for line in (ROOT / "config" / "env.local").read_text(encoding="utf-8").splitlines():
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())

from pawread.extract import build_chunks  # noqa: E402
from pawread.llm import LLMClient  # noqa: E402
from pawread.prompt_loader import get_prompt_loader  # noqa: E402
from pawread.reader import strip_preamble  # noqa: E402

TEST_BOOK = ROOT / "data" / "state" / "testbooks" / "系统之美-测试版.txt"

TRANSCRIPTION_MARKERS = (
    "逐字逐句", "一字不差", "原文完全一致", "严格按原文", "严格忠实",
    "誊录", "零信息损耗", "未遗漏任一", "逐字", "零删减", "零压缩",
    "不改写", "不概括",
)


def looks_transcribed(text: str) -> bool:
    """判断产出是不是誊录。

    Args:
        text: 笔记文本。

    Returns:
        是誊录返回 True。
    """
    return any(marker in text for marker in TRANSCRIPTION_MARKERS)


def summarize(tag: str, raw: str, cleaned: str) -> Dict[str, Any]:
    """汇总一次调用的产出。

    Args:
        tag: 场景名。
        raw: 模型原始输出。
        cleaned: strip_preamble 之后的输出。

    Returns:
        汇总字典。
    """
    headings = [ln for ln in cleaned.split("\n") if ln.strip().startswith("#")]
    bullets = [ln for ln in cleaned.split("\n")
               if ln.strip().startswith(("-", "*", "+"))]
    return {
        "tag": tag,
        "raw_length": len(raw),
        "cleaned_length": len(cleaned),
        "heading_count": len(headings),
        "bullet_count": len(bullets),
        "transcribed": looks_transcribed(cleaned),
        "raw_head": raw[:120].replace("\n", " / "),
    }


async def call(client: Any, prompt: str, temperature: float) -> str:
    """调用一次模型。

    Args:
        client: LLM 客户端。
        prompt: 提示词。
        temperature: 采样温度。

    Returns:
        模型输出。
    """
    result, _usage = await asyncio.to_thread(
        client.complete, prompt, max_tokens=4000, temperature=temperature)
    return result


async def main() -> int:
    """主流程。

    Returns:
        进程退出码。
    """
    chunks = build_chunks(TEST_BOOK)
    chunk = chunks[0]
    client = LLMClient(tier="test")
    loader = get_prompt_loader()

    fields = {
        "title": TEST_BOOK.stem,
        "chapter": chunk.chapter,
        "start_page": chunk.start_page,
        "end_page": chunk.end_page,
        "text": chunk.text[:20000],
    }

    gen_prompt = loader.render("reader", "v3", **fields)
    judge_prompt = loader.render("reader", "judge-v1", **fields)

    results: List[Dict[str, Any]] = []

    # 场景 A：只跑生成，温度 0.2（流水线参数）
    raw = await call(client, gen_prompt, 0.2)
    results.append(summarize("A 单纯生成 t=0.2", raw, strip_preamble(raw)))

    # 场景 B：先 judge 再生成 —— 完全复刻流水线
    verdict = await call(client, judge_prompt, 0.0)
    print(f"judge 判定：{verdict.strip()[:80]}")
    raw_b = await call(client, gen_prompt, 0.2)
    results.append(summarize("B judge 后生成 t=0.2", raw_b, strip_preamble(raw_b)))

    # 场景 C：温度 0.6
    raw_c = await call(client, gen_prompt, 0.6)
    results.append(summarize("C 单纯生成 t=0.6", raw_c, strip_preamble(raw_c)))

    # 场景 D：换 v1
    v1_prompt = loader.render("reader", "v1", **fields)
    raw_d = await call(client, v1_prompt, 0.2)
    results.append(summarize("D v1 生成 t=0.2", raw_d, strip_preamble(raw_d)))

    print()
    print("=== 结果 ===")
    for item in results:
        flag = "誊录" if item["transcribed"] else "正常"
        print(f"  {item['tag']:22} 长度 {item['cleaned_length']:5} "
              f"小节 {item['heading_count']:2} 要点 {item['bullet_count']:3} "
              f"→ {flag}")
        print(f"      {item['raw_head']}")

    out = ROOT / "data" / "state" / "testbooks" / "prompt-repro.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    print(f"\n已存：{out}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
