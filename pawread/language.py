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


def normalize_language_code(language_code: str) -> str:
    """把语言代码归一成项目内部键：`cn`/带地区后缀的统一收成主代码。

    Args:
        language_code: 任意形态的语言代码，如 `cn`、`zh-CN`、`EN`。

    Returns:
        主语言代码；空输入返回空串。
    """
    code = str(language_code or "").strip().lower().replace("_", "-")
    if code in ("cn", "zh-cn", "zh-hans", "zh-hans-cn"):
        return "zh"
    return code.split("-")[0] if code else ""


#: 笔记 Markdown 框架文案（抬头、目录表头、合并章标题、分块默认名）。
#: **按笔记语言取** —— 框架是渲染时拼的，不随模型正文语言走；
#: 不本地化的话英文笔记抬头会是「来源 / 有效章节 / 目录」一串中文。
NOTE_FRAME_LABELS = {
    "zh": {
        "source": "来源",
        "stats": "有效章节 {effective}/{total}　跳过 {skipped} 块　token 合计 {tokens}",
        "contents": "目录",
        "chapter": "章节",
        "highlights_preview": "要点预览",
        "merged_notes": "全书整合",
        "segment": "片段",
    },
    "en": {
        "source": "Source",
        "stats": "Effective sections {effective}/{total} · skipped {skipped} blocks · {tokens} tokens in total",
        "contents": "Contents",
        "chapter": "Chapter",
        "highlights_preview": "Key points preview",
        "merged_notes": "Merged notes",
        "segment": "Segment",
    },
    "es": {
        "source": "Fuente",
        "stats": "Secciones válidas {effective}/{total} · omitidos {skipped} bloques · {tokens} tokens en total",
        "contents": "Contenido",
        "chapter": "Capítulo",
        "highlights_preview": "Vista previa de ideas clave",
        "merged_notes": "Notas combinadas",
        "segment": "Segmento",
    },
    "it": {
        "source": "Fonte",
        "stats": "Sezioni valide {effective}/{total} · blocchi ignorati {skipped} · {tokens} token in totale",
        "contents": "Indice",
        "chapter": "Capitolo",
        "highlights_preview": "Anteprima dei punti chiave",
        "merged_notes": "Note unite",
        "segment": "Segmento",
    },
    "de": {
        "source": "Quelle",
        "stats": "Wirksame Abschnitte {effective}/{total} · {skipped} Blöcke übersprungen · insgesamt {tokens} Token",
        "contents": "Inhalt",
        "chapter": "Kapitel",
        "highlights_preview": "Vorschau der Kernaussagen",
        "merged_notes": "Zusammengeführte Notizen",
        "segment": "Abschnitt",
    },
    "fr": {
        "source": "Source",
        "stats": "Sections efficaces {effective}/{total} · {skipped} blocs ignorés · {tokens} tokens au total",
        "contents": "Sommaire",
        "chapter": "Chapitre",
        "highlights_preview": "Aperçu des points clés",
        "merged_notes": "Notes fusionnées",
        "segment": "Segment",
    },
    "pt": {
        "source": "Fonte",
        "stats": "Seções válidas {effective}/{total} · blocos ignorados {skipped} · {tokens} tokens no total",
        "contents": "Índice",
        "chapter": "Capítulo",
        "highlights_preview": "Prévia dos pontos-chave",
        "merged_notes": "Notas mescladas",
        "segment": "Segmento",
    },
    "nl": {
        "source": "Bron",
        "stats": "Effectieve secties {effective}/{total} · {skipped} blokken overgeslagen · {tokens} tokens in totaal",
        "contents": "Inhoud",
        "chapter": "Hoofdstuk",
        "highlights_preview": "Voorbeeld van kernpunten",
        "merged_notes": "Samengevoegde aantekeningen",
        "segment": "Segment",
    },
    "tr": {
        "source": "Kaynak",
        "stats": "Etkili bölümler {effective}/{total} · atlanan blok sayısı {skipped} · toplam {tokens} token",
        "contents": "İçindekiler",
        "chapter": "Bölüm",
        "highlights_preview": "Önemli noktalar önizlemesi",
        "merged_notes": "Birleştirilmiş notlar",
        "segment": "Segment",
    },
    "vi": {
        "source": "Nguồn",
        "stats": "Phần hiệu lực {effective}/{total} · bỏ qua {skipped} khối · tổng {tokens} token",
        "contents": "Mục lục",
        "chapter": "Chương",
        "highlights_preview": "Xem trước ý chính",
        "merged_notes": "Ghi chú hợp nhất",
        "segment": "Đoạn",
    },
    "ru": {
        "source": "Источник",
        "stats": "Действующие разделы {effective}/{total} · пропущено блоков: {skipped} · всего токенов: {tokens}",
        "contents": "Оглавление",
        "chapter": "Глава",
        "highlights_preview": "Предпросмотр ключевых пунктов",
        "merged_notes": "Объединённые заметки",
        "segment": "Сегмент",
    },
    "ja": {
        "source": "出典",
        "stats": "有効なセクション {effective}/{total} · スキップしたブロック {skipped} · トークン合計 {tokens}",
        "contents": "目次",
        "chapter": "章",
        "highlights_preview": "要点プレビュー",
        "merged_notes": "統合ノート",
        "segment": "セグメント",
    },
    "ko": {
        "source": "출처",
        "stats": "유효한 섹션 {effective}/{total} · 건너뜀 블록 {skipped} · 토큰 합계 {tokens}",
        "contents": "목차",
        "chapter": "장",
        "highlights_preview": "핵심 요점 미리보기",
        "merged_notes": "병합된 노트",
        "segment": "세그먼트",
    },
    "ar": {
        "source": "المصدر",
        "stats": "الأقسام الفعالة {effective}/{total} · كتل متخطاة {skipped} · إجمالي الرموز {tokens}",
        "contents": "المحتويات",
        "chapter": "الفصل",
        "highlights_preview": "معاينة النقاط الرئيسية",
        "merged_notes": "ملاحظات مدمجة",
        "segment": "مقطع",
    },
    "hi": {
        "source": "स्रोत",
        "stats": "प्रभावी खंड {effective}/{total} · छोड़े गए ब्लॉक {skipped} · कुल टोकन {tokens}",
        "contents": "विषय-सूची",
        "chapter": "अध्याय",
        "highlights_preview": "मुख्य बिंदुओं का पूर्वावलोकन",
        "merged_notes": "संयुक्त नोट्स",
        "segment": "खंड",
    },
    "th": {
        "source": "แหล่งที่มา",
        "stats": "ส่วนที่มีประสิทธิภาพ {effective}/{total} · ข้ามบล็อก {skipped} · โทเค็นทั้งหมด {tokens}",
        "contents": "สารบัญ",
        "chapter": "บท",
        "highlights_preview": "ตัวอย่างประเด็นสำคัญ",
        "merged_notes": "บันทึกที่รวมแล้ว",
        "segment": "ส่วน",
    },
}


def note_frame_labels(language_code: str) -> dict:
    """取某语言笔记的框架文案表；不支持的语言回退英文表。

    Args:
        language_code: 笔记语言代码，如 `en`、`zh`、`cn`。

    Returns:
        框架文案字典（键见 `NOTE_FRAME_LABELS`）。
    """
    code = normalize_language_code(language_code)
    return NOTE_FRAME_LABELS.get(code) or NOTE_FRAME_LABELS["en"]


def segment_label(language_code: str, segment_number: int) -> str:
    """取某语言的视频分块默认章节名，如 `Segment 2` / `片段 2`。

    Args:
        language_code: 笔记语言代码。
        segment_number: 从 1 起的分块序号。

    Returns:
        章节名。
    """
    return f"{note_frame_labels(language_code)['segment']} {segment_number}"


def english_name(language_code: str) -> str:
    """取语言的英文名。

    **给用户看的**。

    Args:
        language_code: 语言代码。

    Returns:
        语言的英文名；不认识时返回代码本身。
    """
    return LANGUAGE_ENGLISH_NAMES.get(language_code, language_code)
