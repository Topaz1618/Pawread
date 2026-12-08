"""对比 v1 与 v3 提示词在中文原文上的产出差异。

**测什么**：

- 同一块中文原文，分别用 `reader/v1.txt` 与 `reader/v3.txt` 生成笔记
- 对比产出长度、小节数、是否出现「逐字还原」式的誊录
- 真实调用 LLM（档位 test）

**怎么跑**：

```bash
PYTHONPATH=/Users/topaz/Projects/py311/lib/python3.11/site-packages \\
  /opt/homebrew/Cellar/python@3.11/3.11.4_1/Frameworks/Python.framework/Versions/3.11/Resources/Python.app/Contents/MacOS/Python \\
  tests/test_prompt_compare.py
```
"""

import asyncio
import os
import pathlib
import re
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

TEST_BOOK = ROOT / "data" / "state" / "testbooks" / "系统之美-测试版.txt"

#: 誊录式产出的特征词。出现这些说明模型在逐字复制而不是写笔记。
TRANSCRIPTION_MARKERS = (
    "逐字逐句", "一字不差", "原文完全一致", "严格按原文",
    "誊录", "零信息损耗", "未遗漏任一", "忠实誊录",
)


def describe(text: str) -> Dict[str, Any]:
    """描述一段笔记产出的特征。

    Args:
        text: 笔记文本。

    Returns:
        含长度、小节数、是否誊录的字典。
    """
    headings = re.findall(r"^#{1,6}\s+.+$", text, re.M)
    bullets = re.findall(r"^[-*+]\s+.+$", text, re.M)
    tables = re.findall(r"^\|.+\|$", text, re.M)
    markers = [m for m in TRANSCRIPTION_MARKERS if m in text]
    return {
        "length": len(text),
        "heading_count": len(headings),
        "bullet_count": len(bullets),
        "table_rows": len(tables),
        "transcription_markers": markers,
        "is_transcription": bool(markers),
    }


async def run_version(client: LLMClient, loader: Any, version: str,
                      title: str, chapter: str, text: str,
                      start_page: int, end_page: int) -> str:
    """用指定提示词版本生成一块笔记。

    Args:
        client: LLM 客户端。
        loader: 提示词加载器。
        version: 提示词版本号。
        title: 书名。
        chapter: 章节名。
        text: 原文。
        start_page: 起始页。
        end_page: 结束页。

    Returns:
        生成的笔记文本。
    """
    prompt = loader.render("reader", version, title=title, chapter=chapter,
                           text=text, start_page=start_page, end_page=end_page)
    result, usage = await asyncio.to_thread(
        client.complete, prompt, max_tokens=4000, temperature=0.3)
    return result


async def main() -> int:
    """主流程。

    Returns:
        进程退出码。
    """
    if not TEST_BOOK.exists():
        print(f"测试书不存在：{TEST_BOOK}")
        return 1

    chunks = build_chunks(TEST_BOOK)
    if not chunks:
        print("切不出块")
        return 1
    chunk = chunks[0]
    print(f"用第 0 块：{chunk.chapter!r} · {chunk.approx_chars} 字")
    print(f"原文前 60 字：{chunk.text[:60]}")
    print()

    client = LLMClient(tier="test")
    loader = get_prompt_loader()

    results: Dict[str, str] = {}
    for version in ("v1", "v3"):
        print(f"--- 生成 {version} ---", flush=True)
        text = await run_version(client, loader, version,
                                 TEST_BOOK.stem, chunk.chapter, chunk.text,
                                 chunk.start_page, chunk.end_page)
        results[version] = text
        info = describe(text)
        print(f"  长度 {info['length']} · 小节 {info['heading_count']} · "
              f"要点 {info['bullet_count']} · 表格行 {info['table_rows']}")
        print(f"  誊录特征词：{info['transcription_markers'] or '无'}")
        print(f"  前 200 字：{text[:200]}")
        print()

    print("=== 对比 ===")
    v1 = describe(results.get("v1", ""))
    v3 = describe(results.get("v3", ""))
    print(f"  v1: 长度 {v1['length']} · 小节 {v1['heading_count']} · "
          f"誊录={v1['is_transcription']}")
    print(f"  v3: 长度 {v3['length']} · 小节 {v3['heading_count']} · "
          f"誊录={v3['is_transcription']}")

    out = ROOT / "data" / "state" / "testbooks" / "prompt-compare.json"
    out.write_text(json_dumps({
        "v1": results.get("v1", ""), "v3": results.get("v3", ""),
        "v1_info": v1, "v3_info": v3,
    }), encoding="utf-8")
    print(f"\n完整产出已存：{out}")
    return 0


def json_dumps(data: Dict[str, Any]) -> str:
    """序列化成 JSON 字符串。

    Args:
        data: 数据。

    Returns:
        JSON 字符串。
    """
    import json
    return json.dumps(data, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
