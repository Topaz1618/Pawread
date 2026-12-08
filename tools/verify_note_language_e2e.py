"""真实链路验证：德语笔记的端到端检查。

**验什么** —— 上一轮把生成提示词换成了 `reader/generate_note.txt`，
里面有 `{note_language}` 与 `{source_language}` 两个占位符。
这个脚本走产品代码路径（`read_chunks_resumable`，Web 端调的就是它），
确认三件事：

1. **提示词注入正确** —— 提示词里真的填进了「Deutsch」和「English」
2. **产出语言正确** —— 笔记正文是德语，不是中文也不是英文原文
3. **后置检查正确** —— `is_target_language` 对德语的判据能通过

**跑法** ——
    /Users/topaz/Projects/py311/bin/python tools/verify_note_language_e2e.py
    /Users/topaz/Projects/py311/bin/python tools/verify_note_language_e2e.py --language de
"""

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pawread.extract import build_chunks                  # noqa: E402
from pawread.language import detect_language, self_name   # noqa: E402
from pawread.llm import LLMClient                         # noqa: E402
from pawread.prompt_loader import get_prompt_loader        # noqa: E402
from pawread.reader import (                              # noqa: E402
    is_target_language, read_chunks_resumable,
)
from pawread.web import resume                            # noqa: E402

#: 默认测试的书。
DEFAULT_BOOK = "Never_Split_the_Difference"

#: 默认模型。
DEFAULT_MODEL = "qwen-plus-latest"

#: 默认块序号 —— 第 5 块，有论述的正文。
DEFAULT_CHUNK = 5


def parse_args() -> argparse.Namespace:
    """解析命令行参数。

    Returns:
        解析结果。
    """
    parser = argparse.ArgumentParser(
        description="真实链路的多语言笔记验证")
    parser.add_argument("--book", default=DEFAULT_BOOK, help="书名")
    parser.add_argument("--chunk", type=int, default=DEFAULT_CHUNK,
                        help="块序号")
    parser.add_argument("--language", default="de", help="笔记语言代码")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="模型名")
    parser.add_argument("--prompt-version", default="generate_note",
                        help="生成提示词版本")
    return parser.parse_args()


async def main() -> None:
    """跑一次真实生成并核对。

    Returns:
        无。
    """
    args = parse_args()

    book_path = ROOT / "books" / f"{args.book}.pdf"
    chunks = build_chunks(book_path)
    chunk = chunks[args.chunk]
    body = chunk.text[:12000]

    # ── 第一步：提示词注入 ──────────────────────────────────
    loader = get_prompt_loader()
    detected = detect_language(body)
    note_name = self_name(args.language)
    source_name = self_name(detected or args.language)

    fields = {
        "title": args.book,
        "chapter": chunk.chapter,
        "start_page": chunk.start_page,
        "end_page": chunk.end_page,
        "text": body,
        "note_language": note_name,
        "source_language": source_name,
    }
    prompt = loader.render("reader", args.prompt_version, **fields)

    print("=" * 70)
    print("### 第一步：提示词注入")
    print("=" * 70)
    print(f"原文语言识别：{detected} → {source_name}")
    print(f"笔记语言：{args.language} → {note_name}")
    print(f"提示词长度：{len(prompt)} 字符")
    print(f"首行：{prompt.splitlines()[0]}")

    ok = True
    if "{note_language}" in prompt or "{source_language}" in prompt:
        print("✗ 占位符没填上")
        ok = False
    else:
        print("✓ 占位符已全部替换")
    if note_name not in prompt:
        print(f"✗ 提示词里找不到「{note_name}」")
        ok = False
    else:
        print(f"✓ 提示词含目标语言「{note_name}」")
    if source_name not in prompt:
        print(f"✗ 提示词里找不到原文语言「{source_name}」")
        ok = False
    else:
        print(f"✓ 提示词含原文语言「{source_name}」")

    # ── 第二步：真实生成 ────────────────────────────────────
    print()
    print("=" * 70)
    print("### 第二步：真实生成")
    print("=" * 70)
    client = LLMClient(tier="standard")
    client.pool.pick = lambda tier, estimate=0: args.model

    # ★ 块清单要先写进 Redis ——
    # ★ `read_chunks_resumable` 靠它判断「这块是不是断点续传已完成」。
    # ★ 不写的话它以为没跑过，但写进去之后又找不到块状态，
    # ★ 结果是「没有产出任何笔记」。
    task_id = "verify-lang-e2e"
    await resume.write_chunk_manifest(task_id, [chunk])

    notes = await read_chunks_resumable(
        client, args.book, [chunk], task_id,
        prompt_version=args.prompt_version,
        judge=False,
        note_language=args.language)

    if not notes:
        print("✗ 没有产出任何笔记")
        return
    note = notes[0]
    if note.skipped:
        print(f"✗ 这一块被跳过：{note.skip_reason}")
        return

    text = note.note
    print(f"笔记长度：{len(text)} 字符")
    print(f"Markdown 小节数：{text.count(chr(10) + '###')}")
    print()
    print("--- 笔记开头 700 字符 ---")
    print(text[:700])

    # ── 第三步：后置检查 ────────────────────────────────────
    print()
    print("=" * 70)
    print("### 第三步：后置检查与语言判定")
    print("=" * 70)
    passed = is_target_language(text, args.language)
    print(f"is_target_language({args.language}) → {passed}")
    if not passed:
        print("✗ 后置检查判定为「不是目标语言」")
        ok = False
    else:
        print("✓ 后置检查通过")

    han = sum(1 for ch in text if "一" <= ch <= "鿿")
    latin = sum(1 for ch in text if ch.isalpha() and "A" <= ch <= "z")
    print(f"汉字 {han} 字 / 拉丁字母 {latin} 字")
    if args.language != "zh" and han > len(text) * 0.3:
        print("⚠ 汉字占比偏高 —— 可能滑回中文")

    print()
    print("=" * 70)
    print("结论：" + ("全部通过" if ok else "有未通过项"))
    print("=" * 70)


if __name__ == "__main__":
    asyncio.run(main())
