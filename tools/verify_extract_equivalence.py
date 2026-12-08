"""验证：一次性全量抽取与逐页抽取的结果一致。

**为什么要有这个验证** —— `build_chunks` 改用一次性 `pdftotext`
代替逐页调用，是为了把切块耗时从 42.8 秒降到 0.79 秒。
但「更快」不够 —— 切出来的块必须**一模一样**，
否则笔记内容会变，而这种变化很难被发现。

**它对比什么**：
- 块数
- 每块的页码范围、章节标题、正文

**运行**：

```bash
/Users/topaz/Projects/py311/bin/python tools/verify_extract_equivalence.py
```
"""

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pawread import chapters, extract  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
BOOK = ROOT / "books" / "Poor_Charlie_s_Almanack.pdf"


def main() -> int:
    """对比两种抽取方式的结果。

    Returns:
        退出码。0 表示一致，1 表示不一致。
    """
    if not BOOK.exists():
        print(f"没有这本书：{BOOK}")
        return 1

    # 方式一：逐页（旧的）。
    started = time.time()
    total = extract.pdf_page_count(BOOK)
    per_page = [extract.pdf_page_text(BOOK, page)
                for page in range(1, total + 1)]
    per_page_seconds = time.time() - started
    print(f"逐页抽取：{total} 页，耗时 {per_page_seconds:.1f} 秒")

    # 方式二：一次性全量（新的）。
    started = time.time()
    whole = extract.pdf_all_pages_text(BOOK)
    whole_seconds = time.time() - started
    print(f"全量抽取：{len(whole)} 页，耗时 {whole_seconds:.2f} 秒")
    print(f"速度提升：{per_page_seconds / max(whole_seconds, 0.01):.0f} 倍")

    # 页数要一致。
    if len(per_page) != len(whole):
        print(f"✗ 页数不一致：逐页 {len(per_page)}，全量 {len(whole)}")
        return 1
    print(f"✓ 页数一致：{len(per_page)}")

    # 每页文本要一致。
    mismatched = []
    for index, (old, new) in enumerate(zip(per_page, whole), start=1):
        if old.strip() != new.strip():
            mismatched.append(index)
    if mismatched:
        print(f"✗ {len(mismatched)} 页文本不一致，前几页：{mismatched[:10]}")
        return 1
    print("✓ 每页文本完全一致")

    # 切出来的章节也要一致。
    old_chapters = chapters.split_pdf_by_chapter(BOOK, per_page)
    new_chapters = chapters.split_pdf_by_chapter(BOOK, whole)
    if len(old_chapters) != len(new_chapters):
        print(f"✗ 章节数不一致：{len(old_chapters)} vs {len(new_chapters)}")
        return 1
    print(f"✓ 章节数一致：{len(old_chapters)}")

    for index, (old, new) in enumerate(zip(old_chapters, new_chapters)):
        if (old.get("title") != new.get("title")
                or old.get("start_page") != new.get("start_page")
                or old.get("end_page") != new.get("end_page")
                or old.get("text", "").strip() != new.get("text", "").strip()):
            print(f"✗ 第 {index} 个章节不一致")
            print(f"   标题：{old.get('title')!r} vs {new.get('title')!r}")
            print(f"   页码：{old.get('start_page')}-{old.get('end_page')} "
                  f"vs {new.get('start_page')}-{new.get('end_page')}")
            return 1
    print("✓ 每个章节的标题、页码、正文都一致")

    print()
    print("验证结果：通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
