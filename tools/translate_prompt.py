"""把中文提示词模板整体翻译成目标语言。

**为什么要做这个** —— 现在 `reader/v1-lang-test.txt` 的骨架是中文，
只有 `{language_guide}` 那一段是目标语言。实测模型在长中文语境里
容易「滑回中文」：德语、俄语、阿拉伯语都出现过整篇输出中文。

**做法** —— 用模型把模板本身译成目标语言，译好后逐项校验：
占位符、标题层级、编号规则、代码块数量必须与原模板一致。

**产物** —— `pawread/prompts/reader/v1-lang-test-<代码>.txt`

**跑法** ——
    /Users/topaz/Projects/py311/bin/python tools/translate_prompt.py
    /Users/topaz/Projects/py311/bin/python tools/translate_prompt.py --languages es,de
"""

import argparse
import asyncio
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pawread.llm import LLMClient                             # noqa: E402
from pawread.prompt_loader import get_prompt_loader           # noqa: E402
from tools.compare_prompt_languages import LANGUAGE_GUIDES    # noqa: E402

SOURCE_VERSION = "v1-lang-test"
MODEL = "qwen-plus-latest"

#: 翻译时要用的模型指令 —— 要求逐句对照翻译，不许增删。
TRANSLATE_INSTRUCTION = """\
下面是一份「读书笔记生成」的提示词模板。请把它完整翻译成 {language_name}。

**翻译要求** ——
1. **逐段对照翻译，不许增删任何内容。** 每一条规则、每一个示例、
   每一个标题都要有对应的译文，条数必须一样。
2. **占位符原样保留，一个字符都不能改**：{placeholders}
3. **Markdown 结构原样保留** —— 标题的 `#` 层级、加粗的 `**`、
   列表的 `-`、有序编号、表格的 `|`、代码块的 ``` 都不能变。
4. **代码块里的格式示例要翻译正文**（那是给模型看的示例内容），
   但表格的列结构、缩进层级必须保持不变。
5. **专有名词保留英文原词**，后面可以加目标语言的译名，
   例如「哈佛谈判项目（Harvard Negotiation Project）」。
6. **不要输出任何解释或说明**，只输出翻译后的模板全文。

下面是模板：

---
{template}
---
"""


def placeholders_of(text: str) -> list:
    """取出模板里的全部占位符。

    Args:
        text: 模板文本。

    Returns:
        占位符名称列表（去重）。
    """
    return sorted(set(re.findall(r"\{([a-z_]+)\}", text)))


def structure_of(text: str) -> dict:
    """统计模板的结构特征。

    **校验翻译是否保住了结构** —— 译后必须与原模板一致。

    Args:
        text: 模板文本。

    Returns:
        结构特征字典。
    """
    return {
        "placeholders": sorted(set(re.findall(r"\{([a-z_]+)\}", text))),
        "h2": len(re.findall(r"^## ", text, re.M)),
        "h3": len(re.findall(r"^### ", text, re.M)),
        "numbered": len(re.findall(r"^\d+\. ", text, re.M)),
        "bullets": len(re.findall(r"^- ", text, re.M)),
        "fences": text.count("```"),
        "table_rows": len(re.findall(r"^\|", text, re.M)),
    }


def verify(original: str, translated: str) -> list:
    """校验译文结构是否与原文一致。

    Args:
        original: 原模板。
        translated: 译文。

    Returns:
        问题描述列表；空列表表示通过。
    """
    problems = []
    expected = structure_of(original)
    actual = structure_of(translated)

    if expected["placeholders"] != actual["placeholders"]:
        problems.append(
            f"占位符不一致：期望 {expected['placeholders']}，"
            f"实际 {actual['placeholders']}")
    for key in ("h2", "h3", "numbered", "bullets", "fences"):
        if expected[key] != actual[key]:
            problems.append(
                f"{key} 数量不一致：期望 {expected[key]}，实际 {actual[key]}")
    return problems


def clean(text: str) -> str:
    """去掉模型可能加的包裹代码块。

    Args:
        text: 模型输出。

    Returns:
        清理后的文本。
    """
    stripped = text.strip()
    if stripped.startswith("```"):
        # 去掉第一行的 ``` 和可能的语言标记。
        lines = stripped.split("\n")
        if lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        stripped = "\n".join(lines)
    return stripped.strip()


async def translate_one(client, loader, code: str, template: str) -> tuple:
    """把模板译成一种语言。

    Args:
        client: LLM 客户端。
        loader: 提示词加载器。
        code: 语言代码。
        template: 原模板。

    Returns:
        `(译文, 问题列表)`。
    """
    language_name = LANGUAGE_GUIDES[code].split("\n")[0]
    # 从语言指令里取出语言名称 —— 取第一行里书名号/引号外的部分。
    match = re.search(r"\*\*(.+?)\*\*", LANGUAGE_GUIDES[code])
    if match:
        language_name = match.group(1)
    else:
        language_name = code

    instruction = TRANSLATE_INSTRUCTION.format(
        language_name=language_name,
        placeholders=" ".join("{" + p + "}" for p in placeholders_of(template)),
        template=template)

    text, _ = await client.complete_async(
        instruction, max_tokens=8000, temperature=0.1)
    translated = clean(text or "")
    problems = verify(template, translated)
    return translated, problems


async def main() -> None:
    """翻译并落盘。

    Returns:
        无。
    """
    parser = argparse.ArgumentParser(description="翻译提示词模板")
    parser.add_argument("--languages", default=None,
                        help="逗号分隔的语言代码；不给就全测")
    parser.add_argument("--source", default=SOURCE_VERSION,
                        help="源模板版本（reader 节点下）")
    parser.add_argument("--out-prefix", default="v1-lang-test",
                        help="产物文件名前缀")
    args = parser.parse_args()

    loader = get_prompt_loader()
    template = loader.load("reader", args.source)

    client = LLMClient(tier="standard")
    client.pool.pick = lambda tier, estimate=0: MODEL

    codes = ([c.strip() for c in args.languages.split(",")]
             if args.languages else list(LANGUAGE_GUIDES))
    print(f"源模板：reader/{args.source}.txt（{len(template)} 字符）")
    print(f"译 {len(codes)} 种语言\n")

    prompts_dir = ROOT / "pawread" / "prompts" / "reader"
    for code in codes:
        translated, problems = await translate_one(
            client, loader, code, template)
        name = f"{args.out_prefix}-{code}"
        path = prompts_dir / f"{name}.txt"
        path.write_text(translated + "\n", encoding="utf-8")
        status = "OK" if not problems else "；".join(problems)
        print(f"→ {code} ({name}.txt) {len(translated)} 字符 —— {status}",
              flush=True)


if __name__ == "__main__":
    asyncio.run(main())
