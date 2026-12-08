"""多语言提示词质量对比测试。

**测什么** —— 同一本书的同一块原文，用 `reader/v1-lang.txt` 提示词
分别在多种语言下生成笔记，比较各语言输出的质量。

**为什么要有这个脚本** —— `reader/v1.txt` 把「用简体中文写」写死在
提示词里，选了别的笔记语言也不会生效。这个脚本用
`reader/v1-lang.txt` —— 把语言要求换成 `{language_guide}` 占位符，
按目标语言填入对应的语言指令。

**测哪些语言** —— 默认测 `LANGUAGE_GUIDES` 里全部 16 种。
**这与产品实际暴露给用户的语言不同** —— 产品里日文与韩文
已被移除（实测模型在这两种语言上会直接输出中文正文）。
但测试要覆盖全部语言，才能确认新提示词对失败语言的
修复效果。

**怎么跑** ——

```bash
/Users/topaz/Projects/py311/bin/python tools/compare_prompt_languages.py
```

**参数** ——

- `--book` 书名（默认 Never_Split_the_Difference）
- `--chunk` 块序号；不给就自动挑一块长提示词能出笔记的
- `--languages` 逗号分隔的语言代码；不给就全测
- `--prompt-version` 提示词版本（默认 `v1-lang`，
  测试用可传 `v1-lang-test`）
- `--model` 模型名（默认 qwen-plus-latest）
- `--out` 结果输出目录；默认 `data/prompt_language_tests/`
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
from pawread.web.pipeline import SUPPORTED_NOTE_LANGUAGES     # noqa: E402

#: 默认测试用的书。
DEFAULT_BOOK = "Never_Split_the_Difference"

#: 默认模型 —— 不能用轮转，轮转会选到翻译模型（`qwen-mt-flash`）。
DEFAULT_MODEL = "qwen-plus-latest"

#: 各语言对应的语言指令 —— 填进 `{language_guide}` 占位符。
#:
#: **每条都要说清三件事** —— 用什么语言写、专有名词怎么处理、
#: 要不要保留原文句子。这三件事没说清，模型就会自由发挥，
#: 输出英文原文或混杂语言。
LANGUAGE_GUIDES = {
    "zh": (
        "**用简体中文写**（不是繁体，不是英文）。原文是英文就译成中文，\n"
        "   专有名词与术语保留英文原词并加中文，例如「行为规划器（behavior planner）」。\n"
        "   - 必须简体：行为、结构、反馈、系统、变量、关系\n"
        "   - 不要繁体（行為、結構、反饋、系統、變數、關係）\n"
        "   - 不要保留英文原句 —— 除非它本身就是引文或术语"
    ),
    "en": (
        "**Write the notes in English.** If the source text is in another\n"
        "   language, translate it into English. Keep proper nouns and\n"
        "   technical terms in their original form with the English term\n"
        "   alongside (e.g. \"behavior planner\").\n"
        "   - Do not leave sentences in the source language — except\n"
        "     direct quotations and terms that must stay as-is\n"
        "   - Do not transliterate proper nouns — keep the original spelling"
    ),
    "es": (
        "**Escribe las notas en español.** Si el texto original está en otro\n"
        "   idioma, tradúcelo al español. Los nombres propios y los términos\n"
        "   técnicos se conservan en su forma original con el término en\n"
        "   español entre paréntesis (p. ej. «planificador de comportamiento\n"
        "   (behavior planner)»).\n"
        "   - No dejes frases en el idioma original — salvo citas textuales\n"
        "     y términos que deban permanecer tal cual\n"
        "   - Usa español neutro, sin regionalismos marcados"
    ),
    "it": (
        "**Scrivi le note in italiano.** Se il testo originale è in un'altra\n"
        "   lingua, traduci in italiano. I nomi propri e i termini tecnici\n"
        "   si conservano nella forma originale con il termine italiano tra\n"
        "   parentesi (ad es. «pianificatore del comportamento (behavior planner)»).\n"
        "   - Non lasciare frasi nella lingua originale — salvo citazioni\n"
        "     testuali e termini che devono restare così\n"
        "   - Usa un italiano standard, senza regionalismi marcati"
    ),
    "ja": (
        "**ノートは日本語で書く。** 元のテキストが別の言語なら日本語に\n"
        "   翻訳する。固有名詞と専門用語は原語のまま併記する\n"
        "   （例：「行動プランナ（behavior planner）」）。\n"
        "   - 原文の英文文をそのまま残さない —— 直接引用とictsに\n"
        "     限る固有名詞を除く\n"
        "   - 日本語の書き言葉とし、直訳調を避ける"
    ),
    "ko": (
        "**노트는 한국어로 작성한다.** 원문이 다른 언어라면 한국어로\n"
        "   번역한다. 고유명사와 전문 용어는 원어를 그대로 병기한다\n"
        "   (예: \"행동 플래너(behavior planner)\").\n"
        "   - 원문의 영문 문장을 그대로 남기지 않는다 —— 직접 인용과\n"
        "     반드시 원어 그대로 둘 용어를 제외한다\n"
        "   - 번역투를 피하고 자연스러운 한국어 문장을 쓴다"
    ),
    "de": (
        "**Schreibe die Notizen auf Deutsch.** Ist der Ausgangstext in einer\n"
        "   anderen Sprache, übersetze ihn ins Deutsche. Eigennamen und\n"
        "   Fachbegriffe bleiben in ihrer Originalform mit dem deutschen\n"
        "   Begriff in Klammern (z. B. „Verhaltensplaner (behavior planner)“).\n"
        "   - Keine Sätze in der Ausgangssprache stehen lassen — außer bei\n"
        "     direkten Zitaten und Begriffen, die unverändert bleiben müssen\n"
        "   - Standardsprache verwenden, keine ausgeprägten Regionalismen"
    ),
    "fr": (
        "**Rédige les notes en français.** Si le texte source est dans une\n"
        "   autre langue, traduis-le en français. Les noms propres et les\n"
        "   termes techniques restent dans leur forme d'origine, avec le\n"
        "   terme français entre parenthèses (p. ex. « planificateur de\n"
        "   comportement (behavior planner) »).\n"
        "   - Ne laisse aucune phrase dans la langue d'origine — sauf les\n"
        "     citations directes et les termes à conserver tels quels\n"
        "   - Français standard, sans régionalismes marqués"
    ),
    "ru": (
        "**Пиши заметки на русском языке.** Если исходный текст на другом\n"
        "   языке, переведи его на русский. Имена собственные и технические\n"
        "   термины оставляй в исходном виде с переводом в скобках\n"
        "   (например, «планировщик поведения (behavior planner)»).\n"
        "   - Не оставляй предложения на исходном языке — кроме прямых\n"
        "     цитат и терминов, которые нужно сохранить как есть\n"
        "   - Используй стандартный русский язык без ярких регионализмов"
    ),
    "pt": (
        "**Escreva as notas em português.** Se o texto original estiver em\n"
        "   outro idioma, traduza-o para português. Nomes próprios e termos\n"
        "   técnicos permanecem na forma original com o termo em português\n"
        "   entre parênteses (ex.: «planejador de comportamento (behavior planner)»).\n"
        "   - Não deixe frases no idioma original — exceto citações diretas\n"
        "     e termos que devam permanecer exatamente como estão\n"
        "   - Use português padrão, sem regionalismos marcados"
    ),
    "ar": (
        "**اكتب الملاحظات بالعربية.** إذا كان النص الأصلي بلغة أخرى،\n"
        "   فترجمه إلى العربية. تبقى الأسماء الخاصة والمصطلحات التقنية\n"
        "   بصيغتها الأصلية مع وضع المصطلح العربي بين قوسين\n"
        "   (مثال: «مخطط السلوك (behavior planner)»).\n"
        "   - لا تترك جملًا باللغة الأصلية — إلا الاقتباسات المباشرة\n"
        "     والمصطلحات التي يجب الإبقاء عليها كما هي\n"
        "   - استخدم فصحى مبسطة دون تعابير إقليمية"
    ),
    "hi": (
        "**नोट्स हिंदी में लिखें।** यदि मूल पाठ किसी अन्य भाषा में है, तो\n"
        "   उसे हिंदी में अनुवाद करें। उचित नाम और तकनीकी शब्द मूल रूप में\n"
        "   रहते हैं, साथ में हिंदी अर्थ कोष्ठकों में दिया जाता है\n"
        "   (उदाहरण: \"व्यवहार योजनाकार (behavior planner)\")।\n"
        "   - मूल भाषा में वाक्य न छोड़ें — सीधे उद्धरण और ऐसे शब्द छोड़ें\n"
        "     जिन्हें ज्यों का त्यों रखना है\n"
        "   - सरल, स्पष्ट हिंदी का प्रयोग करें"
    ),
    "vi": (
        "**Viết ghi chú bằng tiếng Việt.** Nếu văn bản gốc viết bằng\n"
        "   ngôn ngữ khác, hãy dịch sang tiếng Việt. Tên riêng và thuật ngữ\n"
        "   kỹ thuật được giữ nguyên dạng gốc kèm thuật ngữ tiếng Việt\n"
        "   trong ngoặc (ví dụ: «bộ lập kế hoạch hành vi (behavior planner)»).\n"
        "   - Không để lại câu nào bằng ngôn ngữ gốc — trừ trích dẫn trực tiếp\n"
        "     và các thuật ngữ bắt buộc phải giữ nguyên\n"
        "   - Dùng tiếng Việt đơn giản, tránh văn phong cổ"
    ),
    "th": (
        "**เขียนโน้ตเป็นภาษาไทย.** หากต้นฉบับเป็นภาษาอื่น\n"
        "   ให้แปลเป็นภาษาไทย ชื่อเฉพาะและศัพท์เฉพาะทางเทคนิค\n"
        "   คงรูปเดิมไว้พร้อมคำแปลภาษาไทยในวงเล็บ\n"
        "   (เช่น «ตัววางแผนพฤติกรรม (behavior planner)»)\n"
        "   - อย่าทิ้งประโยคภาษาต้นฉบับไว้ — ยกเว้นการอ้างอิงตรง ๆ\n"
        "     และศัพท์ที่ต้องคงรูปเดิม\n"
        "   - ใช้ภาษาไทยที่เข้าใจง่าย ไม่ใช้สำนวนโบราณ"
    ),
    "nl": (
        "**Schrijf de notities in het Nederlands.** Als de brontekst in een\n"
        "   andere taal staat, vertaal die dan naar het Nederlands. Eigennamen\n"
        "   en technische termen blijven in hun oorspronkelijke vorm, met de\n"
        "   Nederlandse term tussen haakjes (bijv. „gedragsplanner\n"
        "   (behavior planner)“).\n"
        "   - Laat geen zinnen in de brontaal staan — behalve directe citaten\n"
        "     en termen die letterlijk behouden moeten blijven\n"
        "   - Gebruik standaard-Nederlands, geen uitgesproken regionalismen"
    ),
    "tr": (
        "**Notları Türkçe yaz.** Kaynak metin başka bir dildeyse Türkçeye\n"
        "   çevir. Özel adlar ve teknik terimler özgün biçimleriyle kalır,\n"
        "   Türkçe karşılığı parantez içinde verilir\n"
        "   (örn. „davranış planlayıcı (behavior planner)“).\n"
        "   - Kaynak dilde cümle bırakma — doğrudan alıntılar ve\n"
        "     aynen korunması gereken terimler dışında\n"
        "   - Standart Türkçe kullan, aşırı bölgesel deyimlerden kaçın"
    ),
}


def parse_args() -> argparse.Namespace:
    """解析命令行参数。

    Returns:
        解析结果。
    """
    parser = argparse.ArgumentParser(
        description="多语言提示词质量对比测试")
    parser.add_argument("--book", default=DEFAULT_BOOK,
                        help="书名（books/ 下的文件名，不含扩展名）")
    parser.add_argument("--chunk", type=int, default=None,
                        help="块序号；不给就自动挑一块")
    parser.add_argument("--languages", default=None,
                        help="逗号分隔的语言代码；不给就全测")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="模型名")
    parser.add_argument("--prompt-version", default="v1-lang",
                        help="提示词版本（reader 节点下的文件名，"
                             "不含 .txt）；测试可用 v1-lang-test")
    parser.add_argument("--out", default=None, help="结果输出目录")
    return parser.parse_args()


def resolve_prompt_version(prompt_version: str, language_code: str) -> str:
    """按语言代码解析出实际要用的提示词版本。

    **为什么要分语言版本** —— 整份提示词模板译成目标语言后，
    每种语言对应一个独立的模板文件（`v1-lang-test-de.txt`）。
    模板名里写 `{lang}` 占位符即可。

    Args:
        prompt_version: 模板名，可以含 `{lang}` 占位符。
        language_code: 语言代码。

    Returns:
        实际的模板名。
    """
    return prompt_version.replace("{lang}", language_code)


def render_prompt(loader, chunk, title, language_code,
                  prompt_version: str = "v1-lang"):
    """渲染指定语言的提示词。

    Args:
        loader: 提示词加载器。
        chunk: 文本块。
        title: 书名。
        language_code: 语言代码。
        prompt_version: 提示词版本 —— `reader` 节点下的文件名，
            可以含 `{lang}` 占位符按语言分别取。

    Returns:
        完整提示词；语言不支持时返回空串。
    """
    guide = LANGUAGE_GUIDES.get(language_code)
    if not guide:
        return ""
    fields = {
        "title": title,
        "chapter": chunk.chapter,
        "start_page": chunk.start_page,
        "end_page": chunk.end_page,
        "text": chunk.text[:MAX_CHUNK_CHARS],
        "language_guide": guide,
    }
    version = resolve_prompt_version(prompt_version, language_code)
    return loader.render("reader", version, **fields)


async def pick_chunk(client, chunks, loader, title, wanted_index,
                     prompt_version: str = "v1-lang"):
    """挑一块正文。

    **用 judge 提示词挑** —— 叙事段落模型会判 SKIP，
    那种块测不出语言差异。要找的是有论述的正文。

    Args:
        client: LLM 客户端。
        chunks: 全部块。
        loader: 提示词加载器。
        title: 书名。
        wanted_index: 指定块序号；None 表示自动挑。
        prompt_version: 提示词版本。

    Returns:
        选中的块。
    """
    if wanted_index is not None:
        return chunks[wanted_index]

    # ★ 用「实际生成一次」来挑块 —— ★
    # ★ 提示词第一步就是「判断是否值得记」，模型会自己判 SKIP。
    # ★ 用 judge 提示词挑不准 —— judge 更宽松，
    # ★ 会把叙事段落判成 READY，但真正生成时 v1 自己判 SKIP。
    # ★ 所以这里直接生成一次中文笔记，拿到非 SKIP 的那一块。
    fields_base = {
        "title": title,
        "text": "",
        "language_guide": LANGUAGE_GUIDES["zh"],
    }
    fallback = None
    for candidate in chunks[3:40]:
        if candidate.approx_chars < 1500:
            continue
        if fallback is None:
            fallback = candidate
        fields = dict(fields_base)
        fields.update({
            "chapter": candidate.chapter,
            "start_page": candidate.start_page,
            "end_page": candidate.end_page,
            "text": candidate.text[:MAX_CHUNK_CHARS],
        })
        try:
            content, _ = await client.complete_async(
                loader.render("reader", prompt_version, **fields),
                max_tokens=4000, temperature=0.2)
        except Exception:  # noqa: BLE001
            continue
        if (content or "").strip() and not (content or "").strip().upper().startswith("SKIP"):
            return candidate
    return fallback or chunks[5]


#: 每种语言用哪套字符区间判断「是不是目标语言」。
#:
#: **不能只看拉丁字母占比** —— 中文、日文、韩文的正文里
#: 拉丁字母只占一部分（术语与年份），用拉丁占比判断会把
#: 「日文输出其实是整篇中文」误判成合格。每一套语言要按
#: 自己的文字区间算占比。
#:
#: ★ 日文与韩文的判定要分开处理 ——
#: ★ 日文正文里汉字占一半，但**只要有假名就是真日文**；
#: ★ 一个汉字都不出现、只有假名也不行（那是拼出来的），
#: ★ 判据是「假名与汉字同时存在」才认日语。
#: ★ 韩文相反 —— 韩语正文里汉字是外来字符，
#: ★ 谚文占绝大多数才算真韩文。
LANGUAGE_CHAR_RANGES = {
    "zh": [("一", "鿿")],
    "ja": [("぀", "ヿ"), ("一", "鿿")],
    "ko": [("가", "힯")],
    "ru": [("Ѐ", "ӿ")],
    "ar": [("؀", "ۿ")],
    "hi": [("ऀ", "ॿ")],
    "th": [("฀", "๿")],
    # 其余语言（拉丁字母系）用 ASCII 字母。
}


def _in_range(char: str, ranges) -> bool:
    """判断字符是否落在给定区间内。

    Args:
        char: 单个字符。
        ranges: `(起点, 终点)` 区间列表。

    Returns:
        落在区间内返回 True。
    """
    return any(start <= char <= end for start, end in ranges)


def analyze(text, source_text, language_code: str = ""):
    """算一份笔记的量化指标。

    Args:
        text: 生成的笔记。
        source_text: 原文。
        language_code: 目标语言代码 —— 决定用哪套字符区间判断。

    Returns:
        指标字典。
    """
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    source_lines = {ln.strip() for ln in source_text.splitlines()
                    if len(ln.strip()) > 20}
    note_lines = {ln for ln in lines if len(ln) > 20}
    overlap = 0.0
    if source_lines and note_lines:
        overlap = len(source_lines & note_lines) / len(source_lines)

    # ★ 目标语言字符占比 ——
    # ★ 按目标语言自己的文字区间算，不看拉丁字母。
    # ★ 拉丁字母占比会把「日文正文其实是中文」这种失败掩盖掉。
    #
    # ★ 「其他文字」的区间固定是这几套 ——
    # ★ 目标语言是其中一套时它就自己排除自己。
    other_ranges = [
        ("一", "鿿"), ("぀", "ヿ"), ("가", "힯"),
        ("Ѐ", "ӿ"), ("؀", "ۿ"), ("ऀ", "ॿ"), ("฀", "๿"),
    ]
    ranges = LANGUAGE_CHAR_RANGES.get(language_code)
    if ranges is None:
        # 拉丁字母系语言 —— 专有名词会混进别的文字，
        # 所以要排除那些「其他语言」的字符再算。
        ranges = [("A", "Z"), ("a", "z"), ("À", "ɏ")]

    target_chars = 0
    other_script_chars = 0
    for char in text:
        if not char.isalpha():
            continue
        if _in_range(char, ranges):
            target_chars += 1
        elif _in_range(char, other_ranges):
            other_script_chars += 1

    total_script = target_chars + other_script_chars
    target_ratio = (target_chars / total_script) if total_script else 0.0
    other_ratio = (other_script_chars / total_script) if total_script else 0.0

    # ★ 分语言的合格判据 ——
    # ★ 不能用统一阈值。日文正文里汉字占一半是正常的，
    # ★ 但「只有汉字」一定是跑回中文了。
    han = sum(1 for ch in text if "一" <= ch <= "鿿")
    kana = sum(1 for ch in text if "぀" <= ch <= "ヿ")
    hangul = sum(1 for ch in text if "가" <= ch <= "힯")

    verdict = "合格"
    detail = ""
    # ★ SKIP 要单独判 ——
    # ★ `SKIP` 四个字母是拉丁字母，
    # ★ 拉丁字母系语言会把它算成「目标文字占比 100%」，
    # ★ 那样就把「没生成任何内容」误判成了合格。
    if (text or "").strip().upper().startswith("SKIP"):
        return {
            "chars": len(text),
            "sections": 0,
            "bullets": 0,
            "table_rows": 0,
            "source_line_overlap": round(overlap, 4),
            "target_script_ratio": 0.0,
            "foreign_script_ratio": 0.0,
            "target_script_chars": 0,
            "foreign_script_chars": 0,
            "han_chars": 0,
            "kana_chars": 0,
            "hangul_chars": 0,
            "verdict": "判 SKIP",
            "verdict_detail": "模型判定这段不值得记，没有产出笔记",
        }
    if language_code == "ja":
        # ★ 日文：必须有假名。有假名就是真日文，
        # ★ 哪怕汉字占七成。纯汉字 = 跑回中文了。
        if kana == 0:
            verdict = "不合格"
            detail = "没有任何假名 —— 实际输出的是中文"
        else:
            detail = f"假名 {kana} 字 / 汉字 {han} 字"
    elif language_code == "ko":
        # ★ 韩文：谚文必须占绝大多数。
        # ★ 谚文少、汉字多 = 标题中文、正文偷懒。
        if hangul == 0:
            verdict = "不合格"
            detail = "没有任何谚文 —— 实际输出的是中文"
        elif other_ratio > 0.15:
            verdict = "混杂"
            detail = f"谚文 {hangul} 字 / 汉字 {han} 字，混入过多"
        else:
            detail = f"谚文 {hangul} 字 / 汉字 {han} 字"
    elif language_code == "zh":
        # ★ 中文：汉字必须占绝大多数。
        if han == 0:
            verdict = "不合格"
            detail = "没有汉字 —— 不是中文"
        elif other_ratio > 0.15:
            verdict = "混杂"
            detail = f"汉字 {han} 字，混入过多其他文字"
        else:
            detail = f"汉字 {han} 字"
    elif target_ratio < 0.85:
        # ★ 其余语言：按目标文字占比判断。
        verdict = "不合格"
        detail = f"目标文字占比仅 {target_ratio * 100:.1f}%"
    elif other_ratio > 0.10:
        verdict = "混杂"
        detail = f"混入其他文字 {other_ratio * 100:.1f}%"

    return {
        "chars": len(text),
        "sections": text.count("\n###"),
        "bullets": text.count("\n*") + text.count("\n-"),
        "table_rows": text.count("\n|"),
        "source_line_overlap": round(overlap, 4),
        # ★ 目标语言字符占比 —— 这个才是判断输出对不对的指标。
        "target_script_ratio": round(target_ratio, 4),
        # ★ 混进来的其他文字占比 —— 越高越不合格。
        "foreign_script_ratio": round(other_ratio, 4),
        "target_script_chars": target_chars,
        "foreign_script_chars": other_script_chars,
        "han_chars": han,
        "kana_chars": kana,
        "hangul_chars": hangul,
        # ★ 分语言的合格判定 —— 汇总表直接用这个。
        "verdict": verdict,
        "verdict_detail": detail,
    }


async def run_language(client, loader, chunk, title, code, model,
                       prompt_version: str = "v1-lang"):
    """跑一种语言。

    Args:
        client: LLM 客户端。
        loader: 提示词加载器。
        chunk: 文本块。
        title: 书名。
        code: 语言代码。
        model: 模型名。
        prompt_version: 提示词版本。

    Returns:
        结果字典。
    """
    prompt = render_prompt(loader, chunk, title, code, prompt_version)
    started = time.time()
    try:
        content, usage = await client.complete_async(
            prompt, max_tokens=4000, temperature=0.2)
    except Exception as exc:  # noqa: BLE001
        return {
            "language": code,
            "language_name": SUPPORTED_NOTE_LANGUAGES.get(code, code),
            "error": f"{type(exc).__name__}: {exc}",
            "elapsed_sec": round(time.time() - started, 1),
        }
    text = content or ""
    stats = analyze(text, chunk.text[:MAX_CHUNK_CHARS], code)
    stats.update({
        "language": code,
        "language_name": SUPPORTED_NOTE_LANGUAGES.get(code, code),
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
    print(f"《{args.book}》切出 {len(chunks)} 块")

    client = LLMClient(tier="standard")
    # ★ 固定模型 —— 轮转会选到 `qwen-mt-flash` 这类翻译模型，
    # ★ 返回的是译文而不是笔记；不同模型之间也没法比。
    client.pool.pick = lambda tier, estimate=0: args.model

    loader = get_prompt_loader()
    chunk = await pick_chunk(client, chunks, loader, args.book, args.chunk,
                             args.prompt_version)
    print(f"用第 {chunk.index} 块（{chunk.approx_chars} 字符）")
    print(f"章节：{chunk.chapter}")
    print(f"页码：第 {chunk.start_page}-{chunk.end_page} 页")
    print(f"模型：{args.model}")
    print(f"提示词：reader/{args.prompt_version}.txt")

    # ★ 默认测全部 16 种 ——
    # ★ 不是产品的支持列表。产品里日文韩文已移除，
    # ★ 但测试要覆盖全部语言才能确认修复效果。
    codes = ([c.strip() for c in args.languages.split(",")]
             if args.languages else list(LANGUAGE_GUIDES))
    print(f"测 {len(codes)} 种语言：{', '.join(codes)}")
    print()

    results = []
    for code in codes:
        print(f"→ {code} ({SUPPORTED_NOTE_LANGUAGES.get(code, code)}) ... ",
              end="", flush=True)
        stat = await run_language(client, loader, chunk, args.book,
                                  code, args.model, args.prompt_version)
        results.append(stat)
        if stat.get("error"):
            print(f"失败：{stat['error']}")
        else:
            print(f"{stat['chars']} 字符 / {stat['sections']} 节 / "
                  f"{stat['bullets']} 要点 / {stat['elapsed_sec']}s")

    # ── 汇总表 ───────────────────────────────────────────────
    print("\n" + "=" * 96)
    print("### 多语言对比")
    print("=" * 96)
    print(f"{'语言':<14}{'字符':>7}{'节':>5}{'要点':>6}{'表格行':>7}"
          f"{'目标占比':>9}{'判定':>8}  说明")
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
              f"{mark + verdict:>8}  {stat.get('verdict_detail', '')}")

    # ── 落盘 ─────────────────────────────────────────────────
    out_dir = Path(args.out) if args.out else (
        ROOT / "data" / "prompt_language_tests")
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_file = out_dir / f"{args.book}-chunk{chunk.index}-{stamp}.json"
    payload = {
        "book": args.book,
        "chunk_index": chunk.index,
        "chapter": chunk.chapter,
        "pages": [chunk.start_page, chunk.end_page],
        "model": args.model,
        # ★ 提示词版本要记进结果 ——
        # ★ 不然事后分不清这批数据是哪个提示词跑出来的。
        "prompt_version": args.prompt_version,
        "source_text": chunk.text[:MAX_CHUNK_CHARS],
        "results": results,
    }
    out_file.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n结果已写入：{out_file}")


if __name__ == "__main__":
    asyncio.run(main())
