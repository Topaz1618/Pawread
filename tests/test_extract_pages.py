"""PDF 文本抽取的测试。

**测什么**：
- `pdf_all_pages_text()` 一次性全量抽取与逐页抽取结果一致。
- 全量抽取的页边界靠换页符（form feed）保留。

**为什么要有这个** —— `build_chunks` 改用一次性 `pdftotext`
代替逐页调用，把切块耗时从 **42.8 秒**降到 **0.79 秒**
（实测 2026-12-07，`Poor_Charlie_s_Almanack.pdf`）。

**但「更快」不够** —— 切出来的块必须一模一样，
否则笔记内容会变，而这种变化很难被发现。

**测哪个库**：不碰数据库与 Redis。需要本机的 `pdftotext`。

运行：

```bash
python3 -m pytest tests/test_extract_pages.py -v
```
"""

import unittest
from pathlib import Path

from pawread import extract

ROOT = Path(__file__).resolve().parent.parent
BOOK = ROOT / "books" / "Poor_Charlie_s_Almanack.pdf"


class PdfAllPagesTextTest(unittest.TestCase):
    """全量抽取。"""

    def setUp(self):
        """确认书在、`pdftotext` 可用。

        Returns:
            无。
        """
        if not BOOK.exists():
            self.skipTest(f"没有这本书：{BOOK}")
        if not extract.pdf_page_count(BOOK):
            self.skipTest("pdftotext 不可用或读不出这本书")

    def test_page_count_matches(self):
        """全量抽取的页数与逐页一致。

        Returns:
            无。
        """
        total = extract.pdf_page_count(BOOK)
        pages = extract.pdf_all_pages_text(BOOK)
        self.assertEqual(len(pages), total,
                         f"全量抽取得到 {len(pages)} 页，逐页是 {total} 页")

    def test_text_identical_to_per_page(self):
        """每页文本与逐页抽取完全一致。

        Returns:
            无。
        """
        total = extract.pdf_page_count(BOOK)
        per_page = [extract.pdf_page_text(BOOK, page)
                    for page in range(1, total + 1)]
        whole = extract.pdf_all_pages_text(BOOK)

        self.assertEqual(len(per_page), len(whole))
        mismatched = [index for index, (old, new)
                      in enumerate(zip(per_page, whole), start=1)
                      if old.strip() != new.strip()]
        self.assertEqual(mismatched, [],
                         f"这些页的文本不一致：{mismatched[:10]}")

    def test_no_trailing_empty_page(self):
        """末尾不会多出一个空页。

        **`split("\\f")` 会在最后一页后面多出一个空串** ——
        那是分隔符的产物，不是真的多了一页。多一页会让
        章节切分算错页码。

        Returns:
            无。
        """
        pages = extract.pdf_all_pages_text(BOOK)
        self.assertTrue(pages)
        self.assertTrue(pages[-1].strip(),
                        "最后一页是空的 —— 多切了一个分隔符")


class BuildChunksTest(unittest.TestCase):
    """切块。"""

    def setUp(self):
        """确认书在、`pdftotext` 可用。

        Returns:
            无。
        """
        if not BOOK.exists():
            self.skipTest(f"没有这本书：{BOOK}")
        if not extract.pdf_page_count(BOOK):
            self.skipTest("pdftotext 不可用或读不出这本书")

    def test_produces_chunks(self):
        """能切出块，页码与正文都在。

        Returns:
            无。
        """
        chunks = extract.build_chunks(BOOK)
        self.assertTrue(chunks, "切不出块")
        for chunk in chunks[:5]:
            self.assertGreaterEqual(chunk.start_page, 1)
            self.assertGreaterEqual(chunk.end_page, chunk.start_page)
            self.assertTrue(chunk.chapter)

    def test_uses_fast_path(self):
        """走的是全量抽取，不是逐页。

        **回归测试** —— 早先 `build_chunks` 逐页调 `pdftotext`，
        206 页的书要起 206 个子进程，实测阻塞事件循环 42.8 秒。

        做法：把 `pdf_all_pages_text` 换成一个假的，
        看 `build_chunks` 会不会用它。

        Returns:
            无。
        """
        called = []
        original = extract.pdf_all_pages_text

        def spy(path: Path):
            """记录调用。

            Args:
                path: PDF 路径。

            Returns:
                原文。
            """
            called.append(path)
            return original(path)

        extract.pdf_all_pages_text = spy
        try:
            extract.build_chunks(BOOK)
        finally:
            extract.pdf_all_pages_text = original

        self.assertTrue(called, "没有走全量抽取的快路径")


if __name__ == "__main__":
    unittest.main()
