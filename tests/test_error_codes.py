"""错误码清单的测试。

**测什么**：

- `ApiErrorCode` 的数字码唯一、不复用；
- 每个错误码都有默认 HTTP 状态码；
- 前端 `static/js/i18n.js` 里 7 种语言都有 `error.<数字码>` 文案；
- `error.*` 文案的插值变量与中文一致（参数名对不上就会显示 `{max}`）；
- `resolve_code` 能识别数字码、成员名和 `error.` 前缀。

这样「后端加了码、前端忘了文案」会在测试阶段失败，
而不是等到界面上显示「请求失败（HTTP 400）」。
"""

import re
import unittest
from collections import Counter
from pathlib import Path

from pawread.web.errors import (ApiErrorCode, DEFAULT_STATUS,
                                 resolve_code)

ROOT = Path(__file__).resolve().parent.parent
I18N_PATH = ROOT / "static" / "js" / "i18n.js"
LANGUAGES = ("cn", "en", "es", "de", "ja", "ko", "fr")


def _language_blocks() -> dict:
    """把 i18n.js 按语言切开。

    Returns:
        语言代码到该语言文案块的映射。
    """
    text = I18N_PATH.read_text(encoding="utf-8")
    starts = {}
    for lang in LANGUAGES:
        match = re.search(rf"^\s{{4}}{lang}: \{{", text, re.MULTILINE)
        assert match, f"找不到语言 {lang} 的文案块"
        starts[lang] = match.start()
    ordered = sorted(starts.items(), key=lambda item: item[1])
    blocks = {}
    for index, (lang, start) in enumerate(ordered):
        end = ordered[index + 1][1] if index + 1 < len(ordered) else len(text)
        blocks[lang] = text[start:end]
    return blocks


class ErrorCodeDefinitionTest(unittest.TestCase):
    """错误码本身的约束。"""

    def test_numeric_codes_are_unique(self):
        """数字码不重复。"""
        counts = Counter(code.value for code in ApiErrorCode)
        duplicates = [value for value, count in counts.items() if count > 1]
        self.assertEqual(duplicates, [], f"重复的错误码：{duplicates}")

    def test_codes_are_four_digit_numbers(self):
        """数字码是四位数，按前缀分段。"""
        for code in ApiErrorCode:
            self.assertRegex(code.value, r"^[1-8][0-9]{3}$", code.name)

    def test_every_code_has_default_status(self):
        """每个错误码都登记了默认状态码。"""
        missing = [code.name for code in ApiErrorCode
                   if code not in DEFAULT_STATUS]
        self.assertEqual(missing, [], f"缺默认状态码：{missing}")

    def test_resolve_code_accepts_all_forms(self):
        """数字码、成员名、带前缀的写法都能解析。"""
        code = ApiErrorCode.BOOK_NOT_FOUND
        self.assertIs(resolve_code(code), code)
        self.assertIs(resolve_code(code.value), code)
        self.assertIs(resolve_code(code.name), code)
        self.assertIs(resolve_code("error." + code.name), code)

    def test_resolve_unknown_falls_back_to_generic(self):
        """认不出的码归到通用错误。"""
        self.assertIs(resolve_code("noSuchCode"), ApiErrorCode.GENERIC)
        self.assertIs(resolve_code(None), ApiErrorCode.GENERIC)


class ErrorCopyCoverageTest(unittest.TestCase):
    """前端文案必须覆盖全部错误码。"""

    @classmethod
    def setUpClass(cls):
        cls.blocks = _language_blocks()

    def test_every_code_has_copy_in_all_languages(self):
        """每个数字码在 7 种语言里都有文案。"""
        for code in ApiErrorCode:
            key = f"error.{code.value}"
            for lang in LANGUAGES:
                self.assertIn(key, self.blocks[lang],
                              f"{code.name}（{key}）在 {lang} 下缺文案")

    def test_fallback_keys_exist(self):
        """前端兜底键 `error.generic` / `error.httpStatus` 齐全。"""
        for key in ("error.generic", "error.httpStatus"):
            for lang in LANGUAGES:
                self.assertIn(key, self.blocks[lang], f"{key} 在 {lang} 下缺失")

    def test_placeholders_match_chinese(self):
        """同一条文案的插值变量在各语言里一致。"""
        pattern = re.compile(r"'error\.([0-9]{4}|generic|httpStatus)': "
                             r"(\"([^\"]*)\"|'((?:\\.|[^'])*)')")
        for lang in LANGUAGES:
            entries = {}
            for match in pattern.finditer(self.blocks[lang]):
                entries[match.group(1)] = match.group(3) or match.group(4) or ""
            for key, text in entries.items():
                reference = self._chinese_text(key)
                self.assertEqual(
                    set(re.findall(r"\{(\w+)\}", text)),
                    set(re.findall(r"\{(\w+)\}", reference)),
                    f"error.{key} 在 {lang} 下插值变量与中文不一致")

    def _chinese_text(self, key: str) -> str:
        match = re.search(rf"'error\.{re.escape(key)}': '((?:\\.|[^'])*)'",
                          self.blocks["cn"])
        return match.group(1) if match else ""


if __name__ == "__main__":
    unittest.main()
