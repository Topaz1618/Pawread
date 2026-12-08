"""按目标语言实时替换语言占位符，测试多语言笔记生成。

**这个脚本测什么** —— `reader/v1-lang-v3-test.txt` 这一版模板把
语言要求写成两个占位符：

- `{note_language}` —— 笔记用什么语言写
- `{source_language}` —— 原文是什么语言

两者在渲染时实时替换成实际的语言名。

**为什么单独一个脚本** —— `compare_prompt_languages.py` 用的是
`{language_guide}`（整段语言指令），这一版是「语言名直接内联」
的写法，行为不同，要分开测。

**测哪些语言** —— 用户指定的 7 种：简体中文、English、Español、
Deutsch、日本語、한국어、Français。

**原文语言** —— 固定英文（测试书是英文原版）。

**跑法** ——
    /Users/topaz/Projects/py311/bin/python tools/compare_prompt_v3.py
    /Users/topaz/Projects/py311/bin/python tools/compare_prompt_v3.py --chunk 5
"""

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pawread.extract import build_chunks                     # noqa: E402
from pawread.llm import LLMClient                            # noqa: E402
from pawread.prompt_loader import get_prompt_loader          # noqa: E402
from pawread.reader import MAX_CHUNK_CHARS                   # noqa: E402
from tools.compare_prompt_languages import analyze           # noqa: E402

#: 默认测试的书。
DEFAULT_BOOK = "Never_Split_the_Difference"

#: 默认模型 —— 不能用轮转，轮转会选到翻译模型。
DEFAULT_MODEL = "qwen-plus-latest"

#: 提示词版本。
PROMPT_VERSION = "v1-lang-v3-test"

#: ★ 目标语言 → 该语言的自称 ——
#: ★ 用「语言自己怎么称呼自己」，不是英文名。
#: ★ 这样提示词里出现「用 Deutsch 写」时，
#: ★ 模型看到的是目标语言环境里的自称，不容易滑回中文。
LANGUAGE_NAMES = {
    "zh": "简体中文",
    "en": "English",
    "es": "Español",
    "de": "Deutsch",
    "ja": "日本語",
    "ko": "한국어",
    "fr": "Français",
}

#: 原文语言的自称。
SOURCE_LANGUAGE_NAME = "English"


def parse_args() -> argparse.Namespace:
    """解析命令行参数。

    Returns:
        解析结果。
    """
    parser = argparse.ArgumentParser(
        description="按语言名内联的模板做多语言对比测试")
    parser.add_argument("--book", default=DEFAULT_BOOK,
                        help="书名（books/ 下的文件名，不含扩展名）")
    parser.add_argument("--chunk", type=int, default=5,
                        help="块序号（默认 5）")
    parser.add_argument("--languages", default=None,
                        help="逗号分隔的语言代码；不给就全测")
    parser.add_argument("--source-language", default=SOURCE_LANGUAGE_NAME,
                        help="原文语言的自称")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="模型名")
    parser.add_argument("--out", default=None, help="结果输出目录")
    return parser.parse_args()


def build_prompt(loader, chunk, title, note_language_name,
                 source_language_name):
    """渲染提示词。

    Args:
        loader: 提示词加载器。
        chunk: 文本块。
        title: 书名。
        note_language_name: 笔记语言的自称。
        source_language_name: 原文语言的自称。

    Returns:
        完整提示词。
    """
    fields = {
        "title": title,
        "chapter": chunk.chapter,
        "start_page": chunk.start_page,
        "end_page": chunk.end_page,
        "text": chunk.text[:MAX_CHUNK_CHARS],
        "note_language": note_language_name,
        "source_language": source_language_name,
    }
    return loader.render("reader", PROMPT_VERSION, **fields)


async def run_language(client, loader, chunk, title, code, model,
                       source_language_name):
    """跑一种语言。

    Args:
        client: LLM 客户端。
        loader: 提示词加载器。
        chunk: 文本块。
        title: 书名。
        code: 语言代码。
        model: 模型名。
        source_language_name: 原文语言的自称。

    Returns:
        结果字典。
    """
    language_name = LANGUAGE_NAMES.get(code, code)
    prompt = build_prompt(loader, chunk, title, language_name,
                          source_language_name)
    started = time.time()
    try:
        content, usage = await client.complete_async(
            prompt, max_tokens=4000, temperature=0.2)
    except Exception as exc:  # noqa: BLE001
        return {
            "language": code,
            "language_name": language_name,
            "error": f"{type(exc).__name__}: {exc}",
            "elapsed_sec": round(time.time() - started, 1),
        }
    text = content or ""
    stats = analyze(text, chunk.text[:MAX_CHUNK_CHARS], code)
    stats.update({
        "language": code,
        "language_name": language_name,
        "model": usage.model,
        "elapsed_sec": round(time.time() - started, 1),
        "text": text,
    })
    return stats


async def main() -> None:
    """跑多语言对比。

    Returns:
        无。
    """
    args = parse_args()

    book_path = ROOT / "books" / f"{args.book}.pdf"
    if not book_path.exists():
        print(f"找不到书：{book_path}")
        return

    chunks = build_chunks(book_path)
    client = LLMClient(tier="standard")
    client.pool.pick = lambda tier, estimate=0: args.model
    loader = get_prompt_loader()

    chunk = chunks[args.chunk]
    print(f"《{args.book}》第 {chunk.index} 块（{chunk.approx_chars} 字符）")
    print(f"章节：{chunk.chapter}")
    print(f"页码：第 {chunk.start_page}-{chunk.end_page} 页")
    print(f"模型：{args.model}")
    print(f"提示词：reader/{PROMPT_VERSION}.txt")
    print(f"原文语言：{args.source_language}")
    print()

    codes = ([c.strip() for c in args.languages.split(",")]
             if args.languages else list(LANGUAGE_NAMES))
    print(f"测 {len(codes)} 种语言：{', '.join(codes)}")
    print()

    results = []
    for code in codes:
        print(f"→ {code} ({LANGUAGE_NAMES.get(code, code)}) ... ",
              end="", flush=True)
        stat = await run_language(client, loader, chunk, args.book,
                                  code, args.model, args.source_language)
        results.append(stat)
        if stat.get("error"):
            print(f"失败：{stat['error']}")
        else:
            print(f"{stat['chars']} 字符 / {stat['sections']} 节 / "
                  f"{stat['bullets']} 要点 / {stat['elapsed_sec']}s")

    # ── 汇总表 ───────────────────────────────────────────────
    print("\n" + "=" * 92)
    print("### 多语言对比")
    print("=" * 92)
    print(f"{'语言':<14}{'字符':>7}{'节':>5}{'要点':>6}{'表格行':>7}"
          f"{'目标占比':>9}{'判定':>9}  说明")
    for stat in results:
        if stat.get("error"):
            print(f"{stat['language']:<14} 失败：{stat['error'][:40]}")
            continue
        verdict = stat.get("verdict", "合格")
        mark = "✓" if verdict == "合格" else "✗"
        print(f"{stat['language_name']:<14}{stat['chars']:>7}"
              f"{stat['sections']:>5}{stat['bullets']:>6}"
              f"{stat['table_rows']:>7}"
              f"{stat['target_script_ratio'] * 100:>8.1f}%"
              f"{mark + verdict:>9}  {stat.get('verdict_detail', '')}")

    # ── 落盘 ─────────────────────────────────────────────────
    out_dir = Path(args.out) if args.out else (
        ROOT / "data" / "prompt_language_tests")
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_file = out_dir / f"{args.book}-chunk{chunk.index}-v3-{stamp}.json"
    payload = {
        "book": args.book,
        "chunk_index": chunk.index,
        "chapter": chunk.chapter,
        "pages": [chunk.start_page, chunk.end_page],
        "model": args.model,
        "prompt_version": PROMPT_VERSION,
        "source_language": args.source_language,
        "source_text": chunk.text[:MAX_CHUNK_CHARS],
        "results": results,
    }
    out_file.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n结果已写入：{out_file}")


if __name__ == "__main__":
    asyncio.run(main())
