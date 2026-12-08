"""笔记下载响应头的测试。

**测什么**：
`Content-Disposition` 里带中文文件名时，Tornado 会拒绝这个
响应头（`Unsafe header value`），笔记下载直接 500。
任何中文书名的笔记都下不下来 —— 这个测试守住这条。

运行：

```bash
python3 -m pytest tests/test_note_download.py -v
```
"""

import re
import unittest

from pawread.web.api import content_disposition


class ContentDispositionTest(unittest.TestCase):
    """`Content-Disposition` 响应头。"""

    def test_ascii_filename_unchanged(self):
        """纯 ASCII 文件名 —— 常规写法。"""
        value = content_disposition("note.md")
        self.assertIn('filename="note.md"', value)
        self.assertTrue(value.startswith("attachment;"))

    def test_chinese_filename_has_ascii_fallback(self):
        """中文文件名 —— 必须给出 ASCII 兜底名。

        **Tornado 拒绝非 ASCII 的响应头值** ——
        `filename` 里必须是纯 ASCII。
        """
        value = content_disposition("系统之美测试版_zh.md")
        self.assertIn("filename=", value)
        # `filename`（非 `filename*`）部分必须是纯 ASCII。
        plain = value.split("filename*")[0]
        plain.encode("ascii")  # 非 ASCII 会抛 UnicodeEncodeError

    def test_chinese_filename_has_rfc5987_encoding(self):
        """中文文件名 —— 必须带 `filename*` 百分号编码。"""
        value = content_disposition("系统之美测试版_zh.md")
        self.assertIn("filename*=UTF-8''", value)
        # 百分号编码后的中文不能有裸的中文字符。
        encoded = value.split("filename*=UTF-8''")[1]
        self.assertNotIn("系", encoded)

    def test_header_value_is_tornado_safe(self):
        """整个响应头必须是 Tornado 允许的取值。

        **这是真正的护栏** —— 之前的 bug 就是这里 500 的：
        直接把中文文件名塞进 `filename`，Tornado 抛
        `ValueError: Unsafe header value`。
        """
        from tornado.httputil import HTTPHeaders

        headers = HTTPHeaders()
        for name in ("系统之美测试版_zh.md", "note.md", "穷查理宝典_zh.md",
                     "El principito.md", "系统之美-测试版.txt"):
            headers["Content-Disposition"] = content_disposition(name)

    def test_all_non_ascii_falls_back_to_generic_name(self):
        """文件名全是中文 —— 也要有 ASCII 兜底名。"""
        value = content_disposition("中文名")
        self.assertIn('filename="note.md"', value)
        self.assertIn("filename*=UTF-8''", value)

    def test_quotes_cannot_break_header_structure(self):
        """文件名带引号 —— 不能破坏 `filename="..."` 的结构。

        **文件名里的引号会把属性边界提前关掉** ——
        浏览器会把后面的内容当成新的头部。
        """
        value = content_disposition('a"b.md')
        value.encode("ascii")
        # 取出 `filename="..."` 这个属性的值。
        match = re.search(r'filename="([^"]*)"', value)
        self.assertIsNotNone(match, f"没找到 filename 属性：{value}")
        # 属性值里不能有裸引号，也不能有反斜杠或换行。
        inner = match.group(1)
        self.assertNotIn('"', inner)
        self.assertNotIn("\\", inner)
        self.assertNotIn("\r", inner)
        self.assertNotIn("\n", inner)

    def test_backslash_cannot_break_header_structure(self):
        """文件名带反斜杠 —— 同样不能破坏结构。"""
        value = content_disposition("a\\b.md")
        plain = value.split("filename*")[0]
        plain.encode("ascii")
        self.assertNotIn("\\", plain.split('filename="', 1)[1][:-1])

    def test_newline_cannot_inject_header(self):
        """文件名带换行 —— 不能注入新的响应头。"""
        value = content_disposition("a\r\nX-Evil: 1.md")
        self.assertNotIn("\r", value)
        self.assertNotIn("\n", value)


if __name__ == "__main__":
    unittest.main()
