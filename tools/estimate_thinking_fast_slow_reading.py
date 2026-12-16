"""估算《Thinking, Fast and Slow》原书与笔记的阅读时长。

默认读取正式书籍目录里的 PDF，并与数据库里这本书的三份笔记
（`zh`、`en`、`es`）比较。结果里的 `save` 是相对原书的阅读时间节省比例。

用法：
    python tools/estimate_thinking_fast_slow_reading.py

依赖：Poppler 的 `pdftotext` 命令。脚本只在命令行打印结果，不写数据库，
不修改任何书籍或笔记文件。
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

BOOK_VERSION_ID = 312
BOOK_ID = 156
NOTE_LANGUAGES = ("zh", "en", "es")
NOTE_DIR = ROOT / "notes" / str(BOOK_ID) / "9"

#: 阅读速度：中文/日文/韩文按 300 字每分钟，其它语言按 200 词每分钟。
CJK_PER_MINUTE = 300
WORDS_PER_MINUTE = 200
CJK_PATTERN = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
WORD_PATTERN = re.compile(r"[A-Za-z0-9]+(?:['’\-][A-Za-z0-9]+)*")


def count_units(text: str) -> Tuple[int, int]:
    """返回 `(CJK 字符数, 非 CJK 词数)`。"""
    cjk_count = len(CJK_PATTERN.findall(text))
    remainder = CJK_PATTERN.sub(" ", text)
    word_count = len(WORD_PATTERN.findall(remainder))
    return cjk_count, word_count


def minutes_to_read(text: str) -> Tuple[float, int, int]:
    """按统一速度估算阅读分钟数，同时返回计数明细。"""
    cjk_count, word_count = count_units(text)
    minutes = cjk_count / CJK_PER_MINUTE + word_count / WORDS_PER_MINUTE
    return minutes, cjk_count, word_count


def pdf_text(path: Path) -> str:
    """用 Poppler 的 pdftotext 抽取整本 PDF 的文本。"""
    executable = shutil.which("pdftotext")
    if executable is None:
        raise RuntimeError("未找到 pdftotext，请先安装 Poppler 并加入 PATH")
    completed = subprocess.run(
        [executable, str(path), "-"],
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout


def main() -> int:
    """打印原书、各语言笔记的阅读时长和节省比例。"""
    import asyncio
    from sqlalchemy import text

    from pawread.web import db

    async def load_book() -> Tuple[Path, int]:
        async with db.db_session() as session:
            row = (await session.execute(text(
                "SELECT file_path, page_count FROM book_version WHERE id = :id"
            ), {"id": BOOK_VERSION_ID})).first()
        if row is None:
            raise RuntimeError(f"book_version id={BOOK_VERSION_ID} 不存在")
        path = Path(str(row[0]))
        if not path.is_absolute():
            path = ROOT / path
        return path, int(row[1] or 0)

    book_path, page_count = asyncio.run(load_book())
    if not book_path.exists():
        raise RuntimeError(f"原书文件不存在：{book_path}")

    book_minutes, book_cjk, book_words = minutes_to_read(pdf_text(book_path))
    print(
        f"book: pages={page_count} cjk={book_cjk} words={book_words} "
        f"minutes={book_minutes:.1f}"
    )
    for language in NOTE_LANGUAGES:
        note_path = NOTE_DIR / f"{BOOK_VERSION_ID}_{language}.md"
        if not note_path.exists():
            print(f"note {language}: missing {note_path}")
            continue
        note_minutes, cjk, words = minutes_to_read(
            note_path.read_text(encoding="utf-8", errors="replace"))
        saved = (1 - note_minutes / book_minutes) * 100 if book_minutes else 0
        print(
            f"note {language}: cjk={cjk} words={words} "
            f"minutes={note_minutes:.1f} save={saved:.1f}%"
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, subprocess.CalledProcessError) as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(1)
