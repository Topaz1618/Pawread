"""检验：同一提示词多次调用，产出是否稳定。

**要查的事**：

流水线跑出的笔记是逐字誊录，但单独用同样的提示词调却拿到结构化笔记。
两种可能：

- **不稳定** —— 同提示词多次调用结果不一致，誊录只是其中一种输出
- **有条件触发** —— 某个参数（比如 estimate 触发的模型选择、
  max_tokens 截断）导致结果不同

**做法**：同一块原文、同一个提示词连调 6 次，逐次记录特征。

**怎么跑**：

```bash
PYTHONPATH=/Users/topaz/Projects/py311/lib/python3.11/site-packages \\
  /opt/homebrew/Cellar/python@3.11/3.11.4_1/Frameworks/Python.framework/Versions/3.11/Resources/Python.app/Contents/MacOS/Python \\
  tests/test_prompt_stability.py
```
"""

import asyncio
import json
import os
import pathlib
import sys
from pathlib import Path
from typing import Any, Dict, List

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

ROUNDS = 6


def features(text: str) -> Dict[str, Any]:
    """提取一次产出的特征。

    Args:
        text: 笔记文本。

    Returns:
        特征字典。
    """
    lines = text.split("\n")
    headings = [ln for ln in lines if ln.strip().startswith("#")]
    bullets = [ln for ln in lines if ln.strip().startswith(("-", "*", "+"))]
    # 誊录的判定要看「有没有把原文整段复制」。
    # 判据：正文里出现了原文首段的连续 30 字。
    return {
        "length": len(text),
        "heading_count": len(headings),
        "bullet_count": len(bullets),
        "has_heading": bool(headings),
    }


async def main() -> int:
    """主流程。

    Returns:
        进程退出码。
    """
    chunk = build_chunks(TEST_BOOK)[0]
    client = LLMClient(tier="test")
    loader = get_prompt_loader()
    prompt = loader.render("reader", "v3",
                           title=TEST_BOOK.stem, chapter=chunk.chapter,
                           text=chunk.text[:20000],
                           start_page=chunk.start_page, end_page=chunk.end_page)

    # 判据：原文前 30 字是否整段出现在笔记里 —— 出现即视为誊录。
    probe = chunk.text[:30]

    results: List[Dict[str, Any]] = []
    for index in range(ROUNDS):
        raw, usage = await asyncio.to_thread(
            client.complete, prompt, max_tokens=4000, temperature=0.2)
        cleaned = strip_preamble(raw)
        item = features(cleaned)
        item["round"] = index + 1
        item["model"] = usage.model
        item["completion_tokens"] = usage.completion_tokens
        item["is_transcription"] = probe in cleaned
        item["head"] = cleaned[:90].replace("\n", " / ")
        results.append(item)
        print(f"第 {index + 1} 次 · {usage.model} · {item['length']:5} 字 · "
              f"小节 {item['heading_count']:2} · "
              f"誊录={item['is_transcription']}")
        print(f"   {item['head']}")
        await asyncio.sleep(0.5)

    print()
    transcribed = sum(1 for r in results if r["is_transcription"])
    headed = sum(1 for r in results if r["has_heading"])
    print(f"=== 汇总：{ROUNDS} 次调用 ===")
    print(f"  誊录：{transcribed} 次")
    print(f"  有 Markdown 标题：{headed} 次")
    print(f"  模型：{set(r['model'] for r in results)}")

    out = ROOT / "data" / "state" / "testbooks" / "prompt-stability.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    print(f"\n已存：{out}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
