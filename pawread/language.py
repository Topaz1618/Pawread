"""语言识别。

**职责** —— 判断一段文本主要是什么语言。

**为什么需要它** —— `reader/generate_note.txt` 的提示词里有
`{source_language}`（原文语言）与 `{note_language}`（笔记语言）
两个占位符。笔记语言由用户在界面上选，原文语言要靠识别。

**不用模型识别** —— 原文语言是文本表面的事实，看字符分布就知道。
调模型既慢又可能出错，而这里只需要区分「原文是不是中文」
（决定后置检查用不用中文判据）。

**判定依据** —— 各类文字的 Unicode 区间：

    汉字   一-鿿
    假名   ぀-ヿ
    谚文   가-힯
    西里尔 Ѐ-ӿ
    阿拉伯 ؀-ۿ
    天城文 ऀ-ॿ
    泰文   ฀-๿
    拉丁   A-Z a-z À-ɏ
"""

from __future__ import annotations

from typing import Optional

#: 汉字（含扩展 A 与兼容汉字）。
HAN = ("一", "鿿")

#: 日文假名（平假名与片假名）。
KANA = ("぀", "ヿ")

#: 韩文谚文（含扩展）。
HANGUL = ("가", "힯")

#: 西里尔字母（含扩展）。
CYRILLIC = ("Ѐ", "ӿ")

#: 阿拉伯字母。
ARABIC = ("؀", "ۿ")

#: 天城文（印地语）。
DEVANAGARI = ("ऀ", "ॿ")

#: 泰文。
THAI = ("฀", "๿")

#: 拉丁字母（含拉丁扩展）。
LATIN = ("A", "ɏ")

#: 各类文字的区间表 —— 键是语言代码。
SCRIPT_RANGES = {
    "zh": [HAN],
    "ja": [KANA, HAN],
    "ko": [HANGUL],
    "ru": [CYRILLIC],
    "ar": [ARABIC],
    "hi": [DEVANAGARI],
    "th": [THAI],
    "en": [LATIN],
    "es": [LATIN],
    "it": [LATIN],
    "de": [LATIN],
    "fr": [LATIN],
    "pt": [LATIN],
    "nl": [LATIN],
    "tr": [LATIN],
    "vi": [LATIN],
}

#: 语言代码 → 该语言的自称。
#:
#: **用语言自己的自称，不是英文名** —— 提示词里写「用 Deutsch 写」
#: 比写「用 German 写」更能让模型进入目标语言的语境。
LANGUAGE_SELF_NAMES = {
    "zh": "简体中文",
    "en": "English",
    "es": "Español",
    "it": "Italiano",
    "de": "Deutsch",
    "fr": "Français",
    "ru": "Русский",
    "ja": "日本語",
    "ko": "한국어",
    "pt": "Português",
    "ar": "العربية",
    "hi": "हिन्दी",
    "th": "ภาษาไทย",
    "nl": "Nederlands",
    "tr": "Türkçe",
    "vi": "Tiếng Việt",
}

#: 语言代码 → 该语言的英文名。
#:
#: **给用户看的** —— 比如任务卡上写「原文：English」。
LANGUAGE_ENGLISH_NAMES = {
    "zh": "Chinese",
    "en": "English",
    "es": "Spanish",
    "it": "Italian",
    "de": "German",
    "fr": "French",
    "ru": "Russian",
    "ja": "Japanese",
    "ko": "Korean",
    "pt": "Portuguese",
    "ar": "Arabic",
    "hi": "Hindi",
    "th": "Thai",
    "nl": "Dutch",
    "tr": "Turkish",
    "vi": "Vietnamese",
}


def in_range(char: str, char_range: tuple) -> bool:
    """判断字符是否落在区间内。

    Args:
        char: 单个字符。
        char_range: `(起点, 终点)` 二元组。

    Returns:
        落在区间内返回 True。
    """
    return char_range[0] <= char <= char_range[1]


def detect_language(text: str) -> Optional[str]:
    """识别一段文本的主要语言。

    **按字符区间投票** —— 哪套文字的字母多，就是哪种语言。

    **中文优先** —— 汉字在日文里也大量出现，所以先看汉字；
    汉字与假名同时出现时判日文，只有汉字时判中文。

    Args:
        text: 待识别的文本。

    Returns:
        语言代码；识别不出来时返回 `None`。
    """
    if not text or not text.strip():
        return None

    counts = {code: 0 for code in SCRIPT_RANGES}
    latin_count = 0
    for char in text:
        if not char.isalpha():
            continue
        if in_range(char, HAN):
            counts["zh"] += 1
        elif in_range(char, KANA):
            counts["ja"] += 1
        elif in_range(char, HANGUL):
            counts["ko"] += 1
        elif in_range(char, CYRILLIC):
            counts["ru"] += 1
        elif in_range(char, ARABIC):
            counts["ar"] += 1
        elif in_range(char, DEVANAGARI):
            counts["hi"] += 1
        elif in_range(char, THAI):
            counts["th"] += 1
        elif in_range(char, LATIN):
            latin_count += 1

    # 拉丁字母系语言共用一套文字 —— 无法细分，统一记在 `en` 上。
    counts["en"] = latin_count

    # ★ 假名一旦出现就是日文 —— 汉字不算数，
    # ★ 因为日文正文里汉字占一半，但纯汉字一定是中文。
    if counts["ja"] > 0:
        return "ja"
    if counts["ko"] > 0:
        return "ko"
    if counts["zh"] > 0:
        return "zh"
    for code in ("ru", "ar", "hi", "th"):
        if counts[code] > 0:
            return code
    if latin_count > 0:
        return "en"
    return None


def self_name(language_code: str) -> str:
    """取语言的自称。

    **给提示词用** —— 「用 Deutsch 写」比「用 German 写」更有效。

    Args:
        language_code: 语言代码。

    Returns:
        语言的自称；不认识时返回代码本身。
    """
    return LANGUAGE_SELF_NAMES.get(language_code, language_code)


def english_name(language_code: str) -> str:
    """取语言的英文名。

    **给用户看的**。

    Args:
        language_code: 语言代码。

    Returns:
        语言的英文名；不认识时返回代码本身。
    """
    return LANGUAGE_ENGLISH_NAMES.get(language_code, language_code)
