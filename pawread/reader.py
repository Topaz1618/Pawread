"""Pawread 读书模块。

**职责**：把切好的文本块交给 LLM 产出**详尽笔记**，并合并成一份完整笔记。

**要点**：产出的是笔记不是摘要。摘要为了简洁必然丢信息，
而用户要的是「读完笔记就不用回去重读原文」。提示词在
`pawread/prompts/reader/v1.txt`。

**上游**：`pipeline.py` 的读书阶段。
**下游**：`pipeline.py` 的笔记写盘与报告。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import language
from .env import get_int
from .extract import TextChunk
from .language import detect_language, self_name
from .llm import LLMClient, LLMUsage, QuotaExhaustedError
from .logging_util import log as _log
from .prompt_loader import get_prompt_loader

#: 每块送入 LLM 的最大输出 token 上限。超出部分截断，避免单次请求过大。
MAX_CHUNK_CHARS = 12000

#: 合并阶段输入的最大字符数。超过则做两级合并。
MAX_MERGE_CHARS = 40000

#: 一本书内块级并发的缺省值。
#:
#: **8** —— 实测推出来的：140 块的书单块约 83 秒，
#: 8 块并行 → 140 块约 24 分钟。
#:
#: **真正的上限是全局 LLM 闸门**（96），不是这个数。
#: 书级 16 × 块级 8 = 128 个潜在请求，闸门放行 96 个。
#:
#: 块级再高收益有限 —— 单本书的块数有限，而且每个块的
#: 处理时间被 LLM 响应速度主导，不受本机线程数限制。
DEFAULT_CHUNK_CONCURRENCY = 8


def chunk_concurrency() -> int:
    """取块级并发度 —— 一本书内同时处理几块。

    **与全局 LLM 闸门是两个独立的闸门** —— 这个管「一本书的并行度」，
    `llm.global_gate()` 管「总的请求速率」。

    环境变量 `PAWREAD_CHUNKS` 可以覆盖，缺省 8。
    小于 1 的值按 1 处理。

    Returns:
        块级并发度，至少为 1。
    """
    return max(1, get_int("PAWREAD_CHUNKS", DEFAULT_CHUNK_CONCURRENCY))

#: 模型判定为「装饰性内容」时的输出标记。
SKIP_MARKER = "SKIP"

#: 服务瞬时失败（额度不足、欠费、限流、网络等）时的跳过原因。
#: 这类块不是「已处理完」，不能落成终态 —— 否则断点恢复时会
#: 把它当成品读回、永远不重跑。额度问题须由任务级失败提示引导。
SERVICE_UNAVAILABLE_REASON = "笔记生成服务暂不可用，请稍后重试或联系 support。"


def _legacy_skip_code(saved: Any) -> str:
    """旧落盘记录没有 `skip_code` 时，按中文原因反推结构化代码。"""
    reason = str(saved.get("skip_reason") or "")
    if reason == SERVICE_UNAVAILABLE_REASON:
        return "service_unavailable"
    if reason.startswith("正文仅"):
        return "insufficient"
    if reason == "模型判定为装饰性内容":
        return "decorative"
    if reason == "模型没有产出笔记正文":
        return "empty_body"
    return ""


def _legacy_skip_chars(saved: Any) -> int:
    """从旧文案「正文仅 N 字符」里抠出字符数。"""
    m = re.search(r"正文仅\s*(\d+)\s*字符", str(saved.get("skip_reason") or ""))
    return int(m.group(1)) if m else 0

#: 判定「笔记是否用了目标语言」的最小字母数。低于此值说明模型没翻译
#: —— 实测同一份提示词下，有时会直接返回英文原文。
MIN_TARGET_CHARS = 20

#: 汉字的 Unicode 范围。
CHINESE = re.compile(r"[一-鿿]")


def is_chinese_heavy(text: str) -> bool:
    """判断一段文本是否以中文为主。

    实测同一份提示词下模型有时会直接返回英文原文 —— 提示词
    里的要求不是硬保证，需要一道后置检查。

    Args:
        text: 待检查文本。

    Returns:
        汉字数量达标时返回 True。
    """
    return len(CHINESE.findall(text or "")) >= MIN_TARGET_CHARS


def is_target_language(text: str, language_code: str) -> bool:
    """判断一段文本是否用了指定的目标语言。

    **按脚本（文字系统）判定主体，不是只数目标字母** —— 只数
    「有没有拉丁字母」会放行中文正文：中文笔记夹带 maintainer、
    equalizer 等英文术语就能凑满下限。故先按脚本族计数：目标
    脚本须达到最小数，且不被另一脚本按 `detect_language` 的
    优先规则压过（有汉字即判中文、假名出现即判日文）。拉丁语种
    之间共用拉丁脚本，无法细分，只排除被汉字等主体脚本压过。

    Args:
        text: 待检查文本。
        language_code: 目标语言代码（`cn` 等别名按中文算）。

    Returns:
        目标语言达标时返回 True。
    """
    body = text or ""
    code = str(language_code or "").lower()
    if code in ("cn", "zh-cn", "zh-hans", "zh_hans"):
        code = "zh"
    if code not in language.SCRIPT_RANGES:
        return True
    counts = {"han": 0, "kana": 0, "hangul": 0, "cyrillic": 0,
              "arabic": 0, "devanagari": 0, "thai": 0, "latin": 0}
    for char in body:
        if not char.isalpha():
            continue
        if language.in_range(char, language.HAN):
            counts["han"] += 1
        elif language.in_range(char, language.KANA):
            counts["kana"] += 1
        elif language.in_range(char, language.HANGUL):
            counts["hangul"] += 1
        elif language.in_range(char, language.CYRILLIC):
            counts["cyrillic"] += 1
        elif language.in_range(char, language.ARABIC):
            counts["arabic"] += 1
        elif language.in_range(char, language.DEVANAGARI):
            counts["devanagari"] += 1
        elif language.in_range(char, language.THAI):
            counts["thai"] += 1
        elif language.in_range(char, language.LATIN):
            counts["latin"] += 1
    if code == "zh":
        return counts["han"] >= MIN_TARGET_CHARS and counts["kana"] == 0
    if code == "ja":
        return counts["kana"] >= MIN_TARGET_CHARS
    if code == "ko":
        return counts["hangul"] >= MIN_TARGET_CHARS
    if code == "ru":
        return counts["cyrillic"] >= MIN_TARGET_CHARS and counts["han"] < MIN_TARGET_CHARS
    if code == "ar":
        return counts["arabic"] >= MIN_TARGET_CHARS and counts["han"] < MIN_TARGET_CHARS
    if code == "hi":
        return counts["devanagari"] >= MIN_TARGET_CHARS and counts["han"] < MIN_TARGET_CHARS
    if code == "th":
        return counts["thai"] >= MIN_TARGET_CHARS and counts["han"] < MIN_TARGET_CHARS
    # 拉丁字母语种（en/es/de/fr/...）：须有足够拉丁字母，
    # 且没有被汉字主体压过（中文正文夹英文术语时汉字远超下限）。
    return (counts["latin"] >= MIN_TARGET_CHARS
            and counts["han"] < MIN_TARGET_CHARS
            and counts["kana"] == 0
            and counts["hangul"] < MIN_TARGET_CHARS)


@dataclass
class ChunkNote:
    """一个文本块的笔记结果。

    字段:
        chunk_index: 对应的块序号。
        start_page: 起始页码。
        end_page: 结束页码。
        chapter: 所属章节名。
        note: 笔记正文；被跳过时为空串。
        skipped: 是否被判定为装饰性内容。
        skip_reason: 跳过原因（中文兜底文案，仅日志与排查用）。
        skip_code: 跳过原因的结构化代码（`insufficient` / `decorative` /
            `empty_body` / `service_unavailable`）。前端文案一律按它去
            `i18n.js` 取对应语言的键，禁止把 `skip_reason` 中文原样
            插值到界面上 —— 英文界面会冒出中文。
        skip_chars: `insufficient` 时该块的近似字符数，供文案插值。
        error: 真实错误原文，只进日志、不展示给前端。
        usage: 本次调用的用量记录。
        chapter_title: 章节标题（原文）。来源优先级：
            配置文件里的 `chapters` > LLM 提炼 > 切分时的运行头。
        chapter_title_zh: 章节标题的用户语言译名。
    """

    chunk_index: int
    start_page: int
    end_page: int
    chapter: str = ""
    note: str = ""
    skipped: bool = False
    skip_reason: str = ""
    skip_code: str = ""
    skip_chars: int = 0
    error: str = ""
    usage: Optional[LLMUsage] = None
    chapter_title: str = ""
    chapter_title_zh: str = ""

    def to_dict(self) -> Dict[str, Any]:
        """转为可 JSON 序列化的字典。

        Returns:
            笔记记录字典。
        """
        return {
            "chunk_index": self.chunk_index,
            "start_page": self.start_page,
            "end_page": self.end_page,
            "chapter": self.chapter,
            "note": self.note,
            "skipped": self.skipped,
            "skip_reason": self.skip_reason,
            "skip_code": self.skip_code,
            "skip_chars": self.skip_chars,
            # 真实错误只进日志与排查，前端只用 skip_reason。
            "error": self.error,
            "usage": self.usage.to_dict() if self.usage else None,
            "chapter_title": self.chapter_title,
            "chapter_title_zh": self.chapter_title_zh,
        }


@dataclass
class BookNotes:
    """一本书的完整笔记。

    字段:
        title: 书名。
        chunks: 逐块笔记。
        merged: 合并后的整体笔记；未合并时为空串。
        stats: 统计信息。
    """

    title: str
    chunks: List[ChunkNote] = field(default_factory=list)
    merged: str = ""
    stats: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """转为可 JSON 序列化的字典。

        Returns:
            笔记字典。
        """
        return {
            "title": self.title,
            "merged": self.merged,
            "stats": self.stats,
            "chunks": [c.to_dict() for c in self.chunks],
        }

    def render_markdown(self, source: str = "",
                        lang: str = "cn") -> str:
        """渲染成 Markdown 笔记。

        结构：
        1. 抬头（元信息）
        2. **章节目录表** —— 序号 + 章节原名 + 章节译名
        3. 合并后的整体笔记（若有）
        4. 逐章详细笔记

        Args:
            source: 来源文件路径，写进抬头。
            lang: 用户语言，章节译名用它。

        Returns:
            Markdown 文本。
        """
        written = [c for c in self.chunks if not c.skipped and c.note]
        labels = language.note_frame_labels(lang)

        # 按章名分组。同一章被切成多块时（长章节会二次切分），
        # 目录里应该只占一行，正文也应该合成一节 ——
        # 否则会出现三行同名「ONE. The Basics」，锚点也重复。
        groups: List[Tuple[str, List[ChunkNote]]] = []
        for chunk in written:
            name = (chunk.chapter or "").strip() or language.segment_label(
                lang, chunk.chunk_index + 1)
            if groups and groups[-1][0] == name:
                groups[-1][1].append(chunk)
            else:
                groups.append((name, [chunk]))

        lines = [f"# {self.title}", ""]
        if source:
            lines.append(f"> {labels['source']}: `{source}`")
        stats = self.stats or {}
        lines.append(
            "> " + labels["stats"].format(
                effective=len(groups), total=len(self.chunks),
                skipped=stats.get('skipped', 0),
                tokens=stats.get('total_tokens', 0)))
        lines.append("")

        if groups:
            lines.append(f"## {labels['contents']}")
            lines.append("")
            lines.append(f"| # | {labels['chapter']} | {labels['highlights_preview']} |")
            lines.append("|---|---|---|")
            for i, (name, group) in enumerate(groups, 1):
                anchor = _anchor(name)
                preview = _preview(group[0].note)
                lines.append(f"| {i} | [{name}](#{anchor}) | {preview} |")
            lines.append("")

        if self.merged:
            lines.append(f"## {labels['merged_notes']}")
            lines.append("")
            lines.append(demote_headings(self.merged))
            lines.append("")

        for name, group in groups:
            lines.append(f"## {name}")
            lines.append("")
            for chunk in group:
                lines.append(demote_headings(chunk.note))
                lines.append("")
        return "\n".join(lines)


def demote_headings(text: str, levels: int = 1) -> str:
    """把笔记正文里的标题层级整体下沉。

    模型输出里自带 `#` / `##` 标题，而笔记文件外层已经用了
    `# 书名` 与 `## 章名`。不处理的话，模型的一级标题会盖掉章名，
    目录锚点也会失效。

    只下沉 1 级 —— 模型自己的层级通常是 `###` / `#####`，
    下沉 2 级会变成 6 级，目录树就没法看了。

    Args:
        text: 笔记正文。
        levels: 下沉几级。

    Returns:
        标题层级下沉后的正文。
    """
    out: List[str] = []
    in_code = False
    for line in text.split("\n"):
        stripped = line.lstrip()
        # 代码块里的 `#` 不是标题
        if stripped.startswith("```"):
            in_code = not in_code
            out.append(line)
            continue
        if not in_code and stripped.startswith("#"):
            hashes = len(stripped) - len(stripped.lstrip("#"))
            if hashes <= 6:
                # 标题里的页码也要去掉：「### 第28至36页」→ 「### 」
                title = stripped[hashes:]
                title = title.strip("*_ ").strip()
                title = re.sub(
                    r"\s*[（(]?\s*第?\s*\d+\s*[-–—至~]\s*\d+\s*页?\s*[）)]?"
                    r"\s*$", "", title).strip()
                title = title.strip("*_ ").strip()
                if not title:
                    # 整个标题就是页码 —— 这行没有信息，丢掉
                    continue
                out.append("#" * min(hashes + levels, 6) + " " + title)
                continue
        out.append(line)
    return "\n".join(out)


def _anchor(heading: str) -> str:
    """生成 Markdown 标题锚点。

    与 GitHub 的锚点规则一致：小写、空格转连字符、去掉标点。

    Args:
        heading: 标题文本。

    Returns:
        锚点字符串。
    """
    text = heading.strip().lower()
    text = re.sub(r"[^\w\s一-鿿-]", "", text)
    return re.sub(r"\s+", "-", text).strip("-")


#: 笔记开头的元信息行。模型有时会先写「章节：xxx」「页码：第28至36页」
#: 这类抬头 —— 它们不是内容，不该进 preview。
META_LINE_PREFIXES = (
    "章节：", "章节:", "页码：", "页码:", "书名：", "书名:",
    "标题：", "标题:", "部分：", "部分:",
    "Chapter:", "Pages:", "Title:", "Section:",
)

#: 笔记开场的白话。模型有时会先说明自己做了什么。
PREVIEW_SKIP_MARKERS = (
    "以下是根据", "以下是", "以下为", "严格按照要求", "完全忠实于原文",
    "不删减", "不概括", "不压缩", "以下内容",
)


def _preview(note: str, limit: int = 100) -> str:
    """生成章节预览片段。

    优先级：
    1. **原文引用块**（`>` 开头）—— 那是作者的原话，信息量最高，
       且天然体现「这一章在讲什么」。
    2. **带标签的行**（`**标签**：说明`）—— 概括性强。
    3. **最长的散文行** —— 兜底。

    不取第一行，是因为模型的开头格式每次都不同
    （「章节：xxx」「以下是…」「完全忠实于原文…」），
    靠穷举关键词跟不上变化。

    Args:
        note: 笔记正文。
        limit: 预览最大字数。

    Returns:
        预览片段。
    """
    quotes: List[str] = []
    tagged: List[str] = []
    prose: List[str] = []

    for line in note.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        # 跳过标题行与分隔线
        if stripped.startswith("#") or set(stripped) <= set("-*_ |"):
            continue

        if stripped.startswith(">"):
            # 原文引用块 —— 去掉引用标记与破折号署名
            text = stripped.lstrip("> ").strip()
            text = re.sub(r"^[*_]+|[*_]+$", "", text).strip()
            # 署名行（——某某，某领域专家）不含内容，跳过
            if re.match(r"^[—–\-]{1,2}\s*\S", text):
                continue
            # 门槛只要 8 字 —— 短句也可能是本章主旨
            if len(text) >= 8:
                quotes.append(text)
            continue

        if stripped.startswith("|"):
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if len(cells) < 2:
                continue
            stripped = cells[1]
        else:
            stripped = stripped.lstrip("-*> ").strip()

        has_label = bool(re.match(r"^\*{0,2}[^：:]{2,20}\*{0,2}[：:]", stripped))
        text = re.sub(r"\*{1,2}", "", stripped).strip()
        if len(text) < 15:
            continue
        # 跳过模型的元信息抬头与开场白
        if any(text.startswith(p) for p in META_LINE_PREFIXES):
            continue
        if any(m in text for m in PREVIEW_SKIP_MARKERS):
            continue
        if has_label:
            tagged.append(text)
        else:
            prose.append(text)

    best = ""
    if quotes:
        # 取**最靠前**的引文，不是最长的 —— 靠前的引文通常代表本章主旨，
        # 靠后的可能只是某个具体例子的引文
        best = quotes[0]
    elif tagged:
        best = max(tagged, key=len)
    elif prose:
        best = max(prose, key=len)

    if not best:
        return ""
    if len(best) > limit:
        best = best[:limit].rstrip() + "…"
    return best.replace("|", "\\|")


def chunk_heading(chunk: "ChunkNote") -> str:
    """生成块的 Markdown 标题。

    有章名时用章名，否则退回「片段 N」。

    **不带页码** —— 页码是抓取过程的中间信息，对读者没有价值，
    反而让标题变长、破坏目录的可读性。

    Args:
        chunk: 块笔记。

    Returns:
        标题文本。
    """
    chapter = (chunk.chapter or "").strip()
    if chapter:
        return chapter
    return f"片段 {chunk.chunk_index + 1}"


async def _complete_async(client: LLMClient, prompt: str, task_id: str = "",
                          **kwargs: Any) -> tuple:
    """异步调用模型。

    **现在是真正的异步 HTTP** —— `LLMClient.complete_async` 用
    `httpx.AsyncClient` 发请求，等响应时不占线程。

    **为什么之前要绕 `to_thread`** —— 那时 `LLMClient.complete`
    内部用的是同步的 `urllib.request.urlopen`，直接放在 `async def` 里
    会把 Tornado 的事件循环整个卡住：这段时间里所有 HTTP 请求
    （包括「中止任务」）都排不上队，页面看起来像死了。
    实测（2026-12-05）：模型调用进行中，`/api/jobs` 连续 20 秒无响应。

    **兼容旧客户端** —— 有些测试与 CLI 用的是只实现了同步
    `complete()` 的假客户端。没有 `complete_async` 时退回
    `to_thread`，行为与改造前一致。

    Args:
        client: LLM 客户端。
        prompt: 提示词。
        task_id: 任务 id。**只用于日志** —— 客户端支持时
            传下去，模型调用就能挂到具体任务上。
        **kwargs: 透传给 `complete_async`。

    Returns:
        `(文本, LLMUsage)` 二元组。
    """
    import asyncio

    # ★ 优先走真正的异步路径 ——
    # ★ 这样并发块数才能超过线程池大小。
    async_call = getattr(client, "complete_async", None)
    if async_call is not None:
        # ★ `task_id` 只在客户端支持时才传 ——
        # ★ 老客户端的 `complete_async` 没有这个参数，
        # ★ 直接传会 TypeError。用签名探测，不用 try/except。
        if _accepts_task_id(async_call):
            kwargs["task_id"] = task_id
        from . import llm_tasks

        call = asyncio.create_task(async_call(prompt, **kwargs))
        llm_tasks.register(task_id, call)
        try:
            return await call
        except asyncio.CancelledError:
            _log("llm_cancelled", task_id)
            raise
        finally:
            llm_tasks.unregister(task_id, call)

    # ★ 兼容层 —— 只有同步接口的老客户端走线程池。
    return await asyncio.to_thread(client.complete, prompt, **kwargs)


def _accepts_task_id(func: Any) -> bool:
    """判断一个可调用对象接不接受 `task_id` 参数。

    **为什么要探测而不是 try/except** —— 传错参数会抛 TypeError，
    而 TypeError 也可能是模型调用本身抛的。try/except 分不清
    「参数不认」和「调用失败」，会把真错误吞掉。

    Args:
        func: 待探测的可调用对象。

    Returns:
        接受 `task_id` 返回 True。
    """
    import inspect

    try:
        signature = inspect.signature(func)
    except (TypeError, ValueError):
        return False
    if "task_id" in signature.parameters:
        return True
    # ★ 带 `**kwargs` 的也算接受 ——
    # ★ `LLMClient.complete_async` 本身没有 `**kwargs`，
    # ★ 但包装过的客户端可能有。
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in signature.parameters.values()
    )


def _is_skip(text: str) -> bool:
    """判断模型输出是否为 SKIP。

    Args:
        text: 模型原始输出。

    Returns:
        是 SKIP 时返回 True。
    """
    stripped = text.strip()
    if not stripped:
        return True
    first = stripped.splitlines()[0].strip()
    return first.upper().startswith(SKIP_MARKER)


#: 开头白话的开场白特征。模型偶尔会先写一段说明再进入正文。
PREAMBLE_MARKERS = (
    "以下是", "以下为", "根据您提供", "根据你提供", "严格按照要求",
    "以下是根", "以下是根据", "我将", "现在为", "下面是这份",
)

#: 模型结尾的自我交代。
#:
#: 每条都要足够特异 —— 之前放过「以上内容」「全程使用」这种宽泛词，
#: 正常正文里也会出现，会被误删。
SELF_REPORT_MARKERS = (
    "笔记至此结束", "内容完整、未压缩", "未删减、未修改原意",
    "以上即为完整", "本笔记完毕", "如上所述全部内容",
    "确保内容完整", "杜绝英文原文", "全程使用简体中文",
    "严格按照要求生成", "内容已完整保留",
)


#: 页码元信息行。模型会在正文里写这些 —— 它们是抓取过程的中间信息，
#: 对读者没有价值，还要占版面。
PAGE_META_PATTERNS = (
    re.compile(r"^\s*页码\s*[:：]\s*第?\s*\d+\s*[-–—至~]\s*\d+\s*页?\s*$"),
    re.compile(r"^\s*页码\s*[:：]\s*\d+\s*$"),
    re.compile(r"^\s*第\s*\d+\s*[-–—至~]\s*\d+\s*页\s*$"),
    re.compile(r"^\s*第\s*\d+\s*页\s*$"),
    re.compile(r"^\s*Pages?\s*[:：]\s*\d+\s*[-–—]\s*\d+\s*$", re.I),
    re.compile(r"^\s*\d+\s*[-–—]\s*\d+\s*$"),
)


def _is_page_meta_line(line: str) -> bool:
    """判断一行是否是页码元信息。

    Args:
        line: 原始行。

    Returns:
        是页码元信息时返回 True。
    """
    stripped = line.strip()
    if not stripped:
        return False
    return any(p.match(stripped) for p in PAGE_META_PATTERNS)


def strip_preamble(text: str) -> str:
    """去掉模型输出里的自我说明。

    模型有时会在开头写一段说明（「以下是按照要求生成的详细笔记…」），
    或在结尾写一段交代（「（笔记至此结束，内容完整、未压缩…）」）。
    这类话对读者没用，在 Markdown 里会变成孤立的散文。

    做法：开头找第一个 Markdown 标题（`#`）或引用块（`>`），
    之前的部分丢弃；结尾找括号或行内的自我说明，丢弃。

    Args:
        text: 模型原始输出。

    Returns:
        去掉自我说明后的正文。
    """
    lines = text.split("\n")

    # 页码相关的元信息行 —— 模型会在正文里写「页码：第28至36页」，
    # 或者把页码写进标题（「第28至36页」）。这些都是抓取过程的中间信息，
    # 对读者没有价值。
    lines = [ln for ln in lines
             if not _is_page_meta_line(ln)]

    # 代码围栏 —— 模型经常把整篇笔记包在 ```markdown ... ``` 里
    # （v1 提示词的格式示例就是围栏形式）。留着的话，
    # Markdown 渲染器会把整章当成代码块，标题和列表都不生效。
    # 这里去掉围栏行本身，保留里面的内容。
    lines = [ln for ln in lines
             if not re.match(r"^\s*```+\s*(markdown|md)?\s*$", ln)]

    # 开头：丢掉第一个标题/引用块之前的白话
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("#") or stripped.startswith(">"):
            if idx > 0:
                head = "\n".join(lines[:idx]).strip()
                if idx >= 3 or any(m in head for m in PREAMBLE_MARKERS):
                    lines = lines[idx:]
            break

    # 结尾：丢掉自我交代与下一章预告
    while lines:
        last = lines[-1].strip()
        if not last:
            lines.pop()
            continue
        if last.startswith(("（", "(")) and any(
                m in last for m in SELF_REPORT_MARKERS):
            lines.pop()
            continue
        if any(m in last for m in SELF_REPORT_MARKERS) and len(last) < 200:
            lines.pop()
            continue
        break

    # 「下一章预告」这类附加段落 —— 从标记行一直删到文末
    marker = re.compile(
        r"^[📌📝🔮✨🎯]?\s*\*{0,2}(下一章|本章小结|章节小结|小结|预告|"
        r"总结与展望|下章)")
    for idx in range(len(lines) - 1, -1, -1):
        if marker.match(lines[idx].strip()):
            del lines[idx:]
            break

    # 模型的自我检查清单 —— 开头是「本笔记严格遵守要求」这类总述，
    # 后面跟一串「未压缩 / 未删减 / 未偷懒」的条目。整段删掉。
    #
    # 注意：这里每个分组都**必须**存在，否则正则会匹配空串，
    # 把整篇笔记从第一行删到文末（踩过这个坑）。
    # 模型的自我检查清单 —— 开头是「本笔记严格遵守要求」这类总述，
    # 后面跟一串「未压缩 / 未删减 / 未偷懒」的条目。整段删掉。
    #
    # 两种句式：
    #   「✅ **本笔记严格遵守要求：**」—— 短，声明式
    #   「✅ **本章笔记完整无删减，内容忠实原文…要求。**」—— 长，带清单
    #
    # 注意：这里每组都**必须**有内容，否则正则会匹配空串，
    # 把整篇笔记从第一行删到文末（踩过这个坑）。
    short_check = re.compile(
        r"(?:本|该|此|上|全)?(?:笔记|记录)"
        r"[\s\*✅❌☑️：:，,、]*"
        r"(?:严格|完全|确实)?"
        r"[\s\*✅❌☑️：:，,、]*"
        r"(?:遵守|遵循|符合|满足)"
        r"[\s\*✅❌☑️：:，,、]*"
        r"(?:要求|指示|说明|规范)")
    long_check = re.compile(
        r"(?:无删减|无省略|未删减|未省略|未压缩|忠实原文|完整无)"
        r"[\s\*✅❌☑️，,、：:]"
        r".{0,80}"
        r"(?:要求|原文|简体中文|输出要求)")
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if len(stripped) < 10 or len(stripped) > 120:
            continue
        if short_check.search(stripped) or long_check.search(stripped):
            del lines[idx:]
            break

    return "\n".join(lines)


def read_chunks(client: LLMClient,
                title: str,
                chunks: List[TextChunk],
                max_chunks: Optional[int] = None,
                prompt_version: str = "generate_note",
                judge_version: str = "judge-v1",
                judge: bool = True,
                skip_insufficient: bool = True,
                chapter_titles: Optional[Dict[int, Tuple[str, str]]] = None,
                note_language: str = "zh",
                source_language: Optional[str] = None
                ) -> List[ChunkNote]:
    """逐块生成笔记。

    两次调用的分工：
    1. **判断**（可选，`judge-v1.txt`）—— 这段要不要记。
       前言、致谢、作者自述这类装饰内容在这里被排除。
    2. **生成**（`reader/generate_note.txt`）—— 完整的结构化笔记提示词。

    **生成提示词是 `generate_note`** —— 它把语言要求写成两个占位符
    （`{note_language}` 笔记语言、`{source_language}` 原文语言），
    而不是把「用简体中文写」写死。实测（2026-12-08）旧写法在
    6 种语言上会直接输出中文正文 —— 整个提示词骨架是中文，
    模型在长中文语境里会滑回中文；把目标语言名放到提示词最前面
    之后，7 种语言全部按目标语言输出。

    **不要往生成提示词里加任何附加要求**。实测 v4（v3 + 「附上章节
    标题与译名两行」）会让模型切到「按格式交作业」的短格式模式：
    小节标题从 7 个掉到 0 个，正文行数从 583 掉到 66，token 减半。
    提示词一旦变复杂，模型对「写详尽笔记」这件事的注意力就没了。

    **章节名的来源优先级**（方案 C）：
    1. `chapter_titles` —— 配置文件里给的，准确
    2. 切分时的运行头 —— 可能是正文句子，不可靠

    LLM 提炼标题**没有走这条路** —— 它必须独立成一次调用，
    不能混在生成提示词里。

    `max_chunks` 数的是**实际产出笔记的块数**，不是尝试的块数。
    前置页被跳过后不占额度 —— 否则「读 4 章」会全落在版权页上。

    跳过本身也是执行事实 —— 被跳过的块保留记录，不静默丢弃。

    Args:
        client: LLM 客户端。
        title: 书名。
        chunks: 文本块列表。
        max_chunks: 最多产出多少章笔记。缺省不限。
        prompt_version: 生成笔记的提示词版本。
        judge_version: 判断提示词的版本。
        judge: 是否先判断是否值得记。
        accept_skip: 是否认模型在生成阶段输出的 SKIP 标记。
            **视频字幕传 False**：字幕已经过判断，模型偶尔会对口语内容
            误判 SKIP，认了就会整块没有产出。
        skip_insufficient: 是否跳过内容不足的块。
        chapter_titles: 块序号 → `(标题, 译名)`。来自配置文件的章节表。
        note_language: 笔记输出语言代码。用户选定的目标语言。
        source_language: 原文语言代码。`None` 表示自动识别。

    Returns:
        逐块笔记记录列表。
    """
    loader = get_prompt_loader()
    notes: List[ChunkNote] = []
    produced = 0
    titles = chapter_titles or {}
    note_lang_name = self_name(note_language)
    detected_source = source_language

    for chunk in chunks:
        if max_chunks is not None and produced >= max_chunks:
            break
        if chunk.insufficient:
            if skip_insufficient:
                notes.append(ChunkNote(
                    chunk_index=chunk.index,
                    start_page=chunk.start_page,
                    end_page=chunk.end_page,
                    chapter=chunk.chapter,
                    skipped=True,
                    skip_reason=(f"正文仅 {chunk.approx_chars} 字符，"
                                 f"低于最小可总结长度"),
                    skip_code="insufficient",
                    skip_chars=chunk.approx_chars,
                ))
                continue

        body = chunk.text[:MAX_CHUNK_CHARS]
        # ★ 原文语言按块识别 —— 一本书里可能有中英文混排
        # ★ （正文英文，夹在中间的注释是中文）。
        # ★ 认不出来就用调用方给的值，再不行按目标语言算。
        chunk_source = detected_source or detect_language(body)
        if not chunk_source:
            chunk_source = note_language
        fields = {
            "title": title,
            "chapter": chunk.chapter,
            "start_page": chunk.start_page,
            "end_page": chunk.end_page,
            "text": body,
            # ★ `generate_note.txt` 里的两个语言占位符 ——
            # ★ judge 提示词没有这两个占位符，多传的键不影响它。
            "note_language": note_lang_name,
            "source_language": self_name(chunk_source),
        }

        # 第一步：判断是否值得记
        if judge:
            try:
                verdict, judge_usage = client.complete(
                    loader.render("reader", judge_version, **fields),
                    max_tokens=64, temperature=0.0)
            except Exception as exc:  # noqa: BLE001 - 判断失败不阻断
                verdict = ""
                judge_usage = None
                judge_error = f"{type(exc).__name__}: {exc}"
            else:
                judge_error = ""
            # ★ 先看错误，再看判定 ——
            # ★ 调用失败时 `verdict` 是空串，而 `_is_skip("")` 返回 True，
            # ★ 所以「先判 skip」会把调用失败误报成「模型判定为装饰性内容」。
            # ★ 实测（2026-12-07）：百炼账号欠费返回 400，
            # ★ 206 块全部被标成「装饰性内容」，真正的错误信息被吞掉。
            if judge_error:
                notes.append(ChunkNote(
                    chunk_index=chunk.index,
                    start_page=chunk.start_page,
                    end_page=chunk.end_page,
                    chapter=chunk.chapter,
                    skipped=True,
                    # 对外文案是包装过的，日志与排查仍要看到真实原因。
                    skip_reason=SERVICE_UNAVAILABLE_REASON,
                    skip_code="service_unavailable",
                    error=judge_error,
                ))
                continue
            # 与异步路径一致：空判定不是 SKIP，正文为空多半只回了思考内容，
            # 放行到生成阶段，生成仍空再由 empty_body 分支收口。
            if verdict.strip() and _is_skip(verdict):
                notes.append(ChunkNote(
                    chunk_index=chunk.index,
                    start_page=chunk.start_page,
                    end_page=chunk.end_page,
                    chapter=chunk.chapter,
                    skipped=True,
                    skip_reason="模型判定为装饰性内容",
                    skip_code="decorative",
                    usage=judge_usage,
                ))
                continue

        # 第二步：生成笔记
        prompt = loader.render("reader", prompt_version, **fields)
        try:
            content, usage = client.complete(
                prompt, max_tokens=4000, temperature=0.2)
        except Exception as exc:  # noqa: BLE001 - 单块失败不应中断整本
            notes.append(ChunkNote(
                chunk_index=chunk.index,
                start_page=chunk.start_page,
                end_page=chunk.end_page,
                chapter=chunk.chapter,
                skipped=True,
                skip_reason=SERVICE_UNAVAILABLE_REASON,
                    skip_code="service_unavailable",
            ))
            continue

        # 清理正文。标题信息不混在生成提示词里 —— 见 read_chunks 的说明。
        content = strip_preamble(content)

        # 后置检查：模型有时会直接返回原文（没翻译），重试一次。
        # ★ 判据跟着目标语言走 —— 目标语言是中文时看汉字，
        # ★ 目标是德语时看德语字母，不能一律按汉字判。
        if not is_target_language(content, note_language):
            try:
                retry, retry_usage = client.complete(
                    prompt + f"\n\n【重要】上面的要求未满足："
                            f"必须用**{note_lang_name}**输出，"
                            f"不要保留 {self_name(chunk_source)} 原句。"
                            f"现在重新输出笔记。",
                    max_tokens=4000, temperature=0.1)
            except Exception:  # noqa: BLE001 - 重试失败就用原结果
                retry = ""
            if is_target_language(retry, note_language):
                content = retry
                usage = retry_usage

        # 章节名优先级：配置 > 运行头
        conf_title, conf_title_zh = titles.get(chunk.index, ("", ""))
        final_title = conf_title or chunk.chapter

        notes.append(ChunkNote(
            chunk_index=chunk.index,
            start_page=chunk.start_page,
            end_page=chunk.end_page,
            chapter=final_title,
            chapter_title=final_title,
            chapter_title_zh=conf_title_zh,
            note=content.strip(),
            skipped=False,
            usage=usage,
        ))
        produced += 1
    return notes


async def read_chunks_resumable(client: LLMClient,
                                title: str,
                                chunks: List[TextChunk],
                                task_id: str,
                                max_chunks: Optional[int] = None,
                                prompt_version: str = "generate_note",
                                judge_version: str = "judge-v1",
                                judge: bool = True,
                                accept_skip: bool = True,
                                skip_insufficient: bool = True,
                                chapter_titles: Optional[Dict[int, Tuple[str, str]]] = None,
                                on_progress: Optional[Callable[[int, int], None]] = None,
                                on_chunk_delta: Optional[Callable[[int, str], None]] = None,
                                note_language: str = "zh",
                                source_language: Optional[str] = None
                                ) -> List[ChunkNote]:
    """逐块生成笔记，支持断点续传。**块级并发。**

    **并发模型** —— 固定数量的 worker 协程消费一个块队列，
    不是「一次性创建全部块的 Task」。理由：

    - **Task 数量恒定** —— 一本书有 140 块就 6 个 Task，
      有 14000 块还是 6 个。`asyncio.gather` 一次性创建全部
      Task 的话，块数一多就把内存和调度开销撑起来了。
    - **并发度可控** —— 一本书内同时在处理的块数就是 worker 数，
      与全局 LLM 闸门是两个独立的闸门。

    **全局 LLM 闸门** —— 所有书的所有块共享 `llm.global_gate()`。
    所以「8 本书 × 6 块」的潜在请求会被全局闸门压到同一个上限，
    请求速率不会随书数失控。

    **断点续传语义不变** —— 块状态在 Redis 里，逻辑与串行版
    完全一致：已完成的块直接读回磁盘，不再调 LLM。

    **中止** —— 每块开始前查一次中止标记。在飞的块跑完就停，
    已完成的块留在 Redis 与磁盘上，之后从断点接着跑。

    **返回顺序** —— 并发下完成顺序是乱的，返回前按
    `chunk_index` 排回去。`BookNotes.render_markdown` 靠这个顺序
    分组生成目录，顺序错了目录和正文都会错位。

    Args:
        client: LLM 客户端。
        title: 书名。
        chunks: 文本块列表。
        task_id: 任务 id。
        max_chunks: 最多产出多少章笔记。缺省不限。
        prompt_version: 生成笔记的提示词版本。
        judge_version: 判断提示词的版本。
        judge: 是否先判断是否值得记。
        accept_skip: 是否认生成阶段的 SKIP 标记。
        skip_insufficient: 是否跳过内容不足的块。
        chapter_titles: 块序号 → `(标题, 译名)`。
        on_progress: 每处理完一块调用一次，参数是 `(已完成块数, 总块数)`。
            Web 端靠它把块级进度推给前端 —— 没有它，
            前端在整个处理期间只能看到一个不动的百分比。
        note_language: 笔记输出语言代码。用户选定的目标语言。
        source_language: 原文语言代码。`None` 表示自动识别。

    Returns:
        逐块笔记记录列表，按块序号排列。被中止时返回已处理的部分。
    """
    import asyncio

    from .web import resume, task_state

    titles = chapter_titles or {}
    # ★ 并发度 —— 一本书内同时处理几块。
    worker_total = max(1, min(chunk_concurrency(), len(chunks) or 1))

    # ★ 块队列 —— worker 从这里取块。
    # ★ 队列不设 maxsize：块数就是块数，但 Task 数量由
    # ★ worker_total 定死，实际并发不会超过它。
    queue: "asyncio.Queue[TextChunk]" = asyncio.Queue()

    # ★ 块级信号量 —— 一本书内同时在处理的块数上限。
    semaphore = asyncio.Semaphore(worker_total)

    # ★ 计数器 —— 多个 worker 会并发改它们，必须加锁。
    # ★ asyncio 是单线程，但「读-改-写」三步之间如果有 await，
    # ★ 就可能被别的 worker 插进来。
    counter_lock = asyncio.Lock()
    finished_local = 0
    produced = 0
    notes: List[ChunkNote] = []
    #: 中止标记 —— worker 看到它就不再取新块。
    stop_flag = False
    #: 这个任务是否被中止过。用来在汇总日志里标出来。
    cancelled = False
    #: 额度耗尽异常 —— 某块撞到闸门后整本停下，由任务级统一提示，
    #: 不让其余块继续逐个撞闸门并被吞成「服务暂不可用」。
    quota_error: Optional[QuotaExhaustedError] = None
    #: 在飞块数 —— 中止之后它不降下来，就说明在飞的 LLM 请求还在跑。
    in_flight = 0
    #: 本次运行开始时已完成（终态）的块数。
    #: 恢复任务时它不是 0：进度回调以它为下限，界面上的百分比
    #: 不会因为本次运行的本地计数更小而回退。
    finished_before = await resume.count_finished_chunks(task_id)
    #: 每一块的耗时。键是块序号，值是毫秒数。
    chunk_timings: Dict[int, int] = {}

    async def process_chunk(chunk: TextChunk) -> Optional[ChunkNote]:
        """处理一个块。

        **并发安全要点**：

        1. `produced` / `finished_local` 的自增在 `counter_lock` 内 ——
           多个 worker 并发改它们，不加锁会丢计数。
        2. `notes.append` 也在锁内 —— list 的 append 本身是原子的，
           但为了和计数保持同一个临界区，一起做。
        3. 块状态写 Redis 不冲突 —— 一个块只有一个 worker 处理。

        Args:
            chunk: 文本块。

        Returns:
            该块的笔记记录；中止时返回 None。
        """
        nonlocal finished_local, produced, stop_flag, in_flight
        nonlocal chunk_timings, cancelled, quota_error

        chunk_started = time.monotonic()
        processing = False
        try:
            if quota_error is not None:
                return None
            # 用户中止了 —— 停下。已完成的块不丢，可以恢复。
            if await task_state.is_cancelled(task_id):
                stop_flag = True
                cancelled = True
                _log("cancel_seen", task_id, chunk=chunk.index,
                     where="process_chunk_start", in_flight=in_flight)
                return None

            state = await resume.read_chunk_state(task_id, chunk.index)

            # 已完成的块直接读回磁盘上的笔记，不再调 LLM。
            if state in resume.TERMINAL_CHUNK_STATES:
                saved = resume.load_chunk_note(task_id, chunk.index)
                # ★ 服务瞬时失败落盘的记录不是成品 —— 额度/欠费/限流时
                # ★ 整本被标成 skipped 并写了终态，直接读回会永远跳过
                # ★ 这些块。跳过才对的只有内容不足与装饰性判定。
                if saved and saved.get("skipped") \
                        and saved.get("skip_reason") == SERVICE_UNAVAILABLE_REASON:
                    saved = None
                # 空正文落盘不是成品：模型空返回被记成终态后，续传直接读回
                # 会永远跳过这一块。重跑才能拿到新判定下的结果。
                if saved and saved.get("skipped") \
                        and (saved.get("skip_code") or _legacy_skip_code(saved)) \
                        == "empty_body":
                    saved = None
                # 当前配置既不跑 judge 也不认生成 SKIP（如视频笔记）时，
                # 缓存里的 decorative 只可能来自旧版空判定误判，同样重跑。
                if saved and saved.get("skipped") and not judge \
                        and not accept_skip \
                        and (saved.get("skip_code") or _legacy_skip_code(saved)) \
                        == "decorative":
                    saved = None
                if saved:
                    note = ChunkNote(
                        chunk_index=saved.get("chunk_index", chunk.index),
                        start_page=saved.get("start_page", chunk.start_page),
                        end_page=saved.get("end_page", chunk.end_page),
                        chapter=saved.get("chapter", chunk.chapter),
                        chapter_title=saved.get("chapter_title", ""),
                        chapter_title_zh=saved.get("chapter_title_zh", ""),
                        note=saved.get("note", ""),
                        skipped=bool(saved.get("skipped", False)),
                        skip_reason=saved.get("skip_reason", ""),
                        skip_code=(saved.get("skip_code") or _legacy_skip_code(saved)),
                        skip_chars=int(saved.get("skip_chars")
                                       or _legacy_skip_chars(saved)),
                    )
                    async with counter_lock:
                        notes.append(note)
                        if not note.skipped:
                            produced += 1
                        finished_local += 1
                        current = finished_local
                    if on_progress is not None:
                        on_progress(current, len(chunks))
                    return note

            # 这一块要重新做。先标 running —— 中断时能看出它没跑完。
            await resume.update_chunk_state(task_id, chunk.index,
                                            resume.CHUNK_STATE_RUNNING)

            # ★ 在飞块数 +1 —— 中止之后它不降回来，就说明
            # ★ 那些 LLM 请求还在跑，中止没有真正打断它们。
            async with counter_lock:
                in_flight += 1
                processing = True
                current_in_flight = in_flight
            _log("chunk_start", task_id, chunk=chunk.index,
                 chapter=chunk.chapter, in_flight=current_in_flight)

            note = await _read_one_chunk(client, title, chunk, prompt_version,
                                         judge_version, judge,
                                         skip_insufficient, titles,
                                         note_language, source_language,
                                         task_id=task_id,
                                         accept_skip=accept_skip,
                                         on_delta=(
                                             (lambda delta, _index=chunk.index:
                                              on_chunk_delta(_index, delta))
                                             if on_chunk_delta else None))

            # ★ LLM 调用回来了 —— 这一块耗时多少。
            chunk_ms = int((time.monotonic() - chunk_started) * 1000)
            chunk_timings[chunk.index] = chunk_ms
            async with counter_lock:
                in_flight -= 1
                processing = False
                current_in_flight = in_flight
            _log("chunk_done", task_id, chunk=chunk.index,
                 chunk_ms=chunk_ms, skipped=note.skipped,
                 in_flight=current_in_flight,
                 note_chars=len(note.note or ""))

            # 笔记存磁盘。
            saved_path = resume.save_chunk_note(task_id, chunk.index, note)

            # 更新 Redis 里这一片的信息。
            new_state = (resume.CHUNK_STATE_SKIPPED if note.skipped
                         else resume.CHUNK_STATE_DONE)
            await resume.update_chunk_state(task_id, chunk.index, new_state,
                                            note_path=saved_path)

            # 块级进度回调 —— Web 端靠它实时更新进度条。
            #
            # 进度**本地计数**，不查 Redis —— Redis 那次写可能因为
            # 块还没进清单而失败（`update_chunk_state` 遇到清单外的
            # 块会直接返回 False），查回来的数字就永远停在 0。
            # 本地计数只多不少，Redis 是断点续传的依据，不是计数的依据。
            async with counter_lock:
                notes.append(note)
                if not note.skipped:
                    produced += 1
                finished_local += 1
                current = finished_local
            if on_progress is not None:
                # ★ 进度只增不减：恢复任务时已经完成 86 块（24%），
                # ★ 本次运行的本地计数从 0 起，读到第 11 块时只报
                # ★ 11/345（3%），界面上的进度就从 24% 掉回 3%。
                # ★ 断点数作为下限。
                on_progress(max(current, finished_before), len(chunks))
            return note
        except QuotaExhaustedError as exc:
            # 不落盘、不标终态 —— 这块要等额度恢复或配了自己的 Key 后重跑。
            stop_flag = True
            quota_error = exc
            _log("chunk_quota_exhausted", task_id, chunk=chunk.index,
                 error=str(exc))
            return None
        except asyncio.CancelledError:
            stop_flag = True
            cancelled = True
            _log("chunk_cancelled", task_id, chunk=chunk.index)
            return None
        finally:
            if processing:
                in_flight -= 1
            # ★ 归还信号量名额 —— 否则后面的块永远等不到。
            semaphore.release()

    async def worker() -> None:
        """块 worker 的消费循环。

        **取块与占名额分开** —— 先取块再等名额，
        这样队列里的块不会被「拿着不放」占住名额。

        Returns:
            无。
        """
        # ★ nonlocal —— worker 要能改外层的 stop_flag，
        # ★ 否则赋值会把它变成 worker 的局部变量，
        # ★ 读到的永远是外层那个 False，中止就停不下来。
        nonlocal stop_flag, cancelled
        while not stop_flag:
            # ★ 中止了就别再取块了 —— 在飞的块跑完就收工。
            if await task_state.is_cancelled(task_id):
                stop_flag = True
                cancelled = True
                _log("cancel_seen", task_id, where="worker_loop",
                     in_flight=in_flight)
                return
            try:
                chunk = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            # ★ 占名额 —— 这一步会挂起，等前面的块跑完。
            await semaphore.acquire()
            await process_chunk(chunk)

    # ★ 入队 —— 所有块先放进队列，worker 竞争消费。
    for chunk in chunks:
        await queue.put(chunk)

    _log("chunk_workers_start", task_id, chunk_count=len(chunks),
         workers=worker_total)

    # ★ 开 worker —— 固定数量，不随块数增长。
    workers = [asyncio.create_task(worker()) for _ in range(worker_total)]
    # ★ 等所有 worker 结束 —— 中止时 worker 会提前退出。
    await asyncio.gather(*workers, return_exceptions=True)

    if quota_error is not None:
        raise quota_error

    # ★ 汇总 —— 每块耗时与在飞数，用来判断「是慢还是卡」。
    _log("chunks_finished", task_id, finished=finished_local,
         total=len(chunks), produced=produced, skipped=len(chunks) - produced,
         in_flight=in_flight, stopped=cancelled,
         slowest_chunk_ms=max(chunk_timings.values()) if chunk_timings else 0,
         median_chunk_ms=(sorted(chunk_timings.values())[len(chunk_timings) // 2]
                          if chunk_timings else 0))

    # ★ 排回去 —— 并发下完成顺序是乱的。
    # ★ `render_markdown` 靠这个顺序分组生成目录。
    notes.sort(key=lambda n: n.chunk_index)
    return notes

async def _read_one_chunk(client: LLMClient,
                           title: str,
                           chunk: TextChunk,
                           prompt_version: str,
                           judge_version: str,
                           judge: bool,
                           skip_insufficient: bool,
                           titles: Dict[int, Tuple[str, str]],
                           note_language: str = "zh",
                           source_language: Optional[str] = None,
                           task_id: str = "",
                           accept_skip: bool = True,
                           on_delta: Optional[Callable[[str], None]] = None
                           ) -> ChunkNote:
    """处理单个文本块。

    逻辑与 `read_chunks()` 的循环体一致，单独拆出来是为了让
    断点续传版能逐块调用。

    Args:
        client: LLM 客户端。
        title: 书名。
        chunk: 文本块。
        prompt_version: 生成笔记的提示词版本。
        judge_version: 判断提示词的版本。
        judge: 是否先判断是否值得记。
        accept_skip: 是否认生成阶段的 SKIP 标记。
        skip_insufficient: 是否跳过内容不足的块。
        titles: 块序号 → `(标题, 译名)`。
        note_language: 笔记输出语言代码。
        source_language: 原文语言代码。`None` 表示自动识别。
        task_id: 任务 id。**只用于日志** —— 传了才能把模型调用
            挂到具体任务上。

    Returns:
        该块的笔记记录。
    """
    loader = get_prompt_loader()

    if chunk.insufficient:
        if skip_insufficient:
            return ChunkNote(
                chunk_index=chunk.index,
                start_page=chunk.start_page,
                end_page=chunk.end_page,
                chapter=chunk.chapter,
                skipped=True,
                skip_reason=(f"正文仅 {chunk.approx_chars} 字符，"
                             f"低于最小可总结长度"),
                skip_code="insufficient",
                skip_chars=chunk.approx_chars,
            )

    body = chunk.text[:MAX_CHUNK_CHARS]
    note_lang_name = self_name(note_language)
    # ★ 原文语言按块识别 —— 一本书里可能有中英文混排。
    chunk_source = source_language or detect_language(body)
    if not chunk_source:
        chunk_source = note_language
    fields = {
        "title": title,
        "chapter": chunk.chapter,
        "start_page": chunk.start_page,
        "end_page": chunk.end_page,
        "text": body,
        # ★ `generate_note.txt` 里的两个语言占位符 ——
        # ★ judge 提示词没有这两个占位符，多传的键不影响它。
        "note_language": note_lang_name,
        "source_language": self_name(chunk_source),
    }

    # 第一步：判断是否值得记
    if judge:
        try:
            verdict, judge_usage = await _complete_async(
                client,
                loader.render("reader", judge_version, **fields),
                task_id=task_id,
                max_tokens=64, temperature=0.0)
        except QuotaExhaustedError:
            # 额度耗尽不是单块失败 —— 上抛由任务级处理提示用户配 Key，
            # 且不能把这一块落成终态（见 SERVICE_UNAVAILABLE_REASON）。
            raise
        except Exception as exc:  # noqa: BLE001 - 判断失败不阻断
            verdict = ""
            judge_usage = None
            judge_error = f"{type(exc).__name__}: {exc}"
        else:
            judge_error = ""
        # ★ 先看错误，再看判定 ——
        # ★ 调用失败时 `verdict` 是空串，而 `_is_skip("")` 返回 True，
        # ★ 所以「先判 skip」会把调用失败误报成「模型判定为装饰性内容」。
        # ★ 实测（2026-12-07）：百炼账号欠费返回 400，
        # ★ 206 块全部被标成「装饰性内容」，真正的错误信息被吞掉，
        # ★ 任务最终报「没有产出任何笔记」，看不出是模型调不通。
        if judge_error:
            return ChunkNote(
                chunk_index=chunk.index,
                start_page=chunk.start_page,
                end_page=chunk.end_page,
                chapter=chunk.chapter,
                skipped=True,
                skip_reason=SERVICE_UNAVAILABLE_REASON,
                skip_code="service_unavailable",
                error=judge_error,
            )
        # 空判定不是 SKIP：模型只回了 reasoning token、正文为空时
        # verdict 为空串，_is_skip("") 为 True 会把整块误判成装饰性内容。
        # 实测视频短字幕即如此（completion 64 token 全是思考、正文 0 字）。
        # 空判定放行到生成阶段，生成仍空再由 empty_body 分支收口。
        if verdict.strip() and _is_skip(verdict):
            return ChunkNote(
                chunk_index=chunk.index,
                start_page=chunk.start_page,
                end_page=chunk.end_page,
                chapter=chunk.chapter,
                skipped=True,
                skip_reason="模型判定为装饰性内容",
                    skip_code="decorative",
                usage=judge_usage,
            )

    # 第二步：生成笔记
    prompt = loader.render("reader", prompt_version, **fields)
    try:
        if on_delta is not None and hasattr(client, "complete_stream_async"):
            # 流式：增量边到边回调，最终仍返回完整文本与用量。
            content, usage = await client.complete_stream_async(
                prompt, on_delta, task_id=task_id,
                max_tokens=4000, temperature=0.2)
        else:
            content, usage = await _complete_async(
                client, prompt, task_id=task_id,
                max_tokens=4000, temperature=0.2)
    except QuotaExhaustedError:
        raise
    except Exception as exc:  # noqa: BLE001 - 单块失败不应中断整本
        return ChunkNote(
            chunk_index=chunk.index,
            start_page=chunk.start_page,
            end_page=chunk.end_page,
            chapter=chunk.chapter,
            skipped=True,
            skip_reason=SERVICE_UNAVAILABLE_REASON,
            skip_code="service_unavailable",
            error=f"{type(exc).__name__}: {exc}",
        )

    # **生成阶段也可能返回 SKIP** —— `v1` 提示词的第一步就是
    # 「判断这段是否值得记」，模型会跳过它认为装饰的内容。
    # 不认这个标记的话，这一块会被记成「已完成但正文为空」，
    # 进度条走满了却什么都没产出。
    if accept_skip and _is_skip(content):
        return ChunkNote(
            chunk_index=chunk.index,
            start_page=chunk.start_page,
            end_page=chunk.end_page,
            chapter=chunk.chapter,
            skipped=True,
            skip_reason="模型判定为装饰性内容",
                    skip_code="decorative",
            usage=usage,
        )

    # 清理正文。标题信息不混在生成提示词里。
    content = strip_preamble(content)

    # 后置检查：模型有时会直接返回原文（没翻译），重试一次。
    # ★ 判据跟着目标语言走 —— 目标语言是中文时看汉字，
    # ★ 目标是德语时看德语字母，不能一律按汉字判。
    if not is_target_language(content, note_language):
        try:
            retry, retry_usage = await _complete_async(
                client,
                prompt + f"\n\n【重要】上面的要求未满足："
                        f"必须用**{note_lang_name}**输出，"
                        f"不要保留 {self_name(chunk_source)} 原句。"
                        f"现在重新输出笔记。",
                task_id=task_id,
                max_tokens=4000, temperature=0.1)
        except Exception:  # noqa: BLE001 - 重试失败就用原结果
            retry = ""
        if is_target_language(retry, note_language):
            content = retry
            usage = retry_usage

    # 空正文再试一次（非流式）：流式路径偶发只回 reasoning、正文为空，
    # 一次空返回就判整块跳过太脆。重试仍空才走下面的 empty_body。
    if not content.strip():
        try:
            retry, retry_usage = await _complete_async(
                client,
                prompt + "\n\n【重要】上一次没有输出任何笔记正文。"
                        "现在直接输出笔记本身，不要只思考。",
                task_id=task_id,
                max_tokens=4000, temperature=0.1)
        except Exception:  # noqa: BLE001 - 重试失败仍按空正文收口
            retry = ""
        if retry.strip():
            content = strip_preamble(retry)
            usage = retry_usage

    # **正文空了就是没产出** —— 清理掉抬头与围栏之后可能什么都不剩。
    # 记成「已完成但正文为空」会让进度条走满却看不到内容。
    if not content.strip():
        return ChunkNote(
            chunk_index=chunk.index,
            start_page=chunk.start_page,
            end_page=chunk.end_page,
            chapter=chunk.chapter,
            skipped=True,
            skip_reason="模型没有产出笔记正文",
            skip_code="empty_body",
            usage=usage,
        )

    # 章节名优先级：配置 > 运行头
    conf_title, conf_title_zh = titles.get(chunk.index, ("", ""))
    final_title = conf_title or chunk.chapter

    return ChunkNote(
        chunk_index=chunk.index,
        start_page=chunk.start_page,
        end_page=chunk.end_page,
        chapter=final_title,
        chapter_title=final_title,
        chapter_title_zh=conf_title_zh,
        note=content.strip(),
        skipped=False,
        usage=usage,
    )


def merge_notes(client: LLMClient,
                title: str,
                notes: List[ChunkNote],
                note_language: str = "zh") -> str:
    """把逐块笔记合并成整体笔记。**同步兼容层。**

    块数不多时直接单次合并；内容超限时做两级合并，
    先分组合并再合并总结果。

    合并提示词与生成提示词同源 —— 同样强调「不允许丢失和压缩」。
    合并是压缩风险最高的一步：一旦在这里丢了信息，
    逐块记的详细笔记也白记了。

    **Web 端走 `merge_notes_async`** —— 那才是主路径。

    **这里保持纯同步** —— `pipeline.run_pipeline`（CLI）是同步的，
    在里面调 `asyncio.run` 会撞上「事件循环已在运行」。

    Args:
        client: LLM 客户端。
        title: 书名。
        notes: 逐块笔记。
        note_language: 笔记输出语言代码。合并结果的输出语言
            必须跟逐块笔记一致 —— 否则逐块是德语、合并成中文。

    Returns:
        合并后的笔记；无可合并内容时返回空串。
    """
    written = [n for n in notes if not n.skipped and n.note]
    if not written:
        return ""

    body = "\n\n".join(
        f"【第 {n.start_page}-{n.end_page} 页】\n{n.note}" for n in written)

    if len(body) > MAX_MERGE_CHARS:
        return _merge_two_level(client, title, written, note_language)

    prompt = (
        f"下面是《{title}》的逐段读书笔记。\n\n"
        "把它们合并成一份完整的笔记，要求：\n"
        "1. **不允许丢失和压缩内容，不要修改原意，禁止偷懒** —— "
        "原文有的每一条都要保留，不许合并同类项、不许只留结论、"
        "不许概括\n"
        "2. 同一主题的内容归到一起，但不因此丢掉任何一条\n"
        "3. 保留原有的数字、术语、案例、专有名词与英文原文；"
        "原文引句用 `>` 引用块原样保留\n"
        # ★ 输出语言跟着目标语言走 ——
        # ★ 逐块笔记是什么语言，合并结果就得是什么语言。
        f"4. 用**{self_name(note_language)}**，按主题分节，节标题用 `###`\n"
        "5. 只输出笔记本身，不要开场白、不要总结\n\n"
        f"{body}")
    try:
        content, _ = client.complete(prompt, max_tokens=8000, temperature=0.2)
    except Exception:  # noqa: BLE001 - 合并失败时退回逐块输出
        return ""
    return content.strip()


async def merge_notes_async(client: LLMClient,
                             title: str,
                             notes: List[ChunkNote],
                             note_language: str = "zh") -> str:
    """把逐块笔记合并成整体笔记。**异步主路径。**

    **为什么合并也要异步** —— 一本 140 块的书，逐块笔记合成
    几十 KB 的正文，一次合并请求的响应时间是几十秒。
    同步做的话这段时间里整个事件循环是堵住的 ——
    「中止任务」按钮点下去都没反应。

    **两级合并的分组也可以并行** —— 各组之间没有依赖，
    合并完再做最终合并。

    Args:
        client: LLM 客户端。
        title: 书名。
        notes: 逐块笔记。
        note_language: 笔记输出语言代码。合并结果的输出语言
            必须跟逐块笔记一致 —— 否则逐块是德语、合并成中文。

    Returns:
        合并后的笔记；无可合并内容时返回空串。
    """
    written = [n for n in notes if not n.skipped and n.note]
    if not written:
        return ""

    body = "\n\n".join(
        f"【第 {n.start_page}-{n.end_page} 页】\n{n.note}" for n in written)

    if len(body) > MAX_MERGE_CHARS:
        return await _merge_two_level_async(client, title, written,
                                            note_language)

    prompt = (
        f"下面是《{title}》的逐段读书笔记。\n\n"
        "把它们合并成一份完整的笔记，要求：\n"
        "1. **不允许丢失和压缩内容，不要修改原意，禁止偷懒** —— "
        "原文有的每一条都要保留，不许合并同类项、不许只留结论、"
        "不许概括\n"
        "2. 同一主题的内容归到一起，但不因此丢掉任何一条\n"
        "3. 保留原有的数字、术语、案例、专有名词与英文原文；"
        "原文引句用 `>` 引用块原样保留\n"
        # ★ 输出语言跟着目标语言走 ——
        # ★ 逐块笔记是什么语言，合并结果就得是什么语言。
        f"4. 用**{self_name(note_language)}**，按主题分节，节标题用 `###`\n"
        "5. 只输出笔记本身，不要开场白、不要总结\n\n"
        f"{body}")
    try:
        content, _ = await _complete_async(
            client, prompt, max_tokens=8000, temperature=0.2)
    except Exception:  # noqa: BLE001 - 合并失败时退回逐块输出
        return ""
    return content.strip()


async def _merge_two_level_async(client: LLMClient,
                                 title: str,
                                 written: List[ChunkNote],
                                 note_language: str = "zh") -> str:
    """内容超限时的两级合并。**异步版。**

    **分组并行合并** —— 各组之间没有依赖，串行做的话
    每一组都要等上一个组跑完。

    Args:
        client: LLM 客户端。
        title: 书名。
        written: 已产出笔记的块。
        note_language: 笔记输出语言代码。

    Returns:
        合并后的笔记。
    """
    import asyncio

    language_name = self_name(note_language)
    groups: List[List[ChunkNote]] = []
    current: List[ChunkNote] = []
    size = 0
    for note in written:
        if size + len(note.note) > MAX_MERGE_CHARS and current:
            groups.append(current)
            current = []
            size = 0
        current.append(note)
        size += len(note.note)
    if current:
        groups.append(current)

    async def merge_group(group: List[ChunkNote]) -> str:
        """合并一组。

        Args:
            group: 这一组的块。

        Returns:
            合并结果；失败时退回原文拼接。
        """
        body = "\n\n".join(
            f"【第 {n.start_page}-{n.end_page} 页】\n{n.note}" for n in group)
        prompt = (
            f"下面是《{title}》的部分读书笔记。合并这一部分，"
            "**不允许丢失和压缩内容，不要修改原意，禁止偷懒** —— "
            f"每一条都要保留。用{language_name}，按主题分节。\n\n"
            f"{body}")
        try:
            content, _ = await _complete_async(
                client, prompt, max_tokens=8000, temperature=0.2)
            return content.strip()
        except Exception:  # noqa: BLE001 - 单组失败时退回原文拼接
            return body

    # ★ 分组并行 —— 各组互不依赖。
    merged_groups: List[str] = list(await asyncio.gather(
        *[merge_group(group) for group in groups]))

    final = "\n\n".join(merged_groups)
    prompt = (
        f"下面是《{title}》各部分笔记的合并结果。再合并成一份完整笔记，"
        "**不允许丢失和压缩内容，不要修改原意，禁止偷懒**。"
        f"用{language_name}，按主题分节，节标题用 `###`。只输出笔记本身。\n\n"
        f"{final}")
    try:
        content, _ = await _complete_async(
            client, prompt, max_tokens=8000, temperature=0.2)
        return content.strip()
    except Exception:  # noqa: BLE001 - 最终合并失败时退回分组结果
        return final


def _merge_two_level(client: LLMClient,
                     title: str,
                     written: List[ChunkNote],
                     note_language: str = "zh") -> str:
    """内容超限时的两级合并。**同步版。**

    **给 CLI 用** —— `pipeline.run_pipeline` 是同步的，
    在里面调 `asyncio.run` 会撞上「事件循环已在运行」。

    Args:
        client: LLM 客户端。
        title: 书名。
        written: 已产出笔记的块。
        note_language: 笔记输出语言代码。

    Returns:
        合并后的笔记。
    """
    language_name = self_name(note_language)
    groups: List[List[ChunkNote]] = []
    current: List[ChunkNote] = []
    size = 0
    for note in written:
        if size + len(note.note) > MAX_MERGE_CHARS and current:
            groups.append(current)
            current = []
            size = 0
        current.append(note)
        size += len(note.note)
    if current:
        groups.append(current)

    merged_groups: List[str] = []
    for group in groups:
        body = "\n\n".join(
            f"【第 {n.start_page}-{n.end_page} 页】\n{n.note}" for n in group)
        prompt = (
            f"下面是《{title}》的部分读书笔记。合并这一部分，"
            "**不允许丢失和压缩内容，不要修改原意，禁止偷懒** —— "
            f"每一条都要保留。用{language_name}，按主题分节。\n\n"
            f"{body}")
        try:
            content, _ = client.complete(
                prompt, max_tokens=8000, temperature=0.2)
            merged_groups.append(content.strip())
        except Exception:  # noqa: BLE001 - 单组失败时退回原文拼接
            merged_groups.append(body)

    final = "\n\n".join(merged_groups)
    prompt = (
        f"下面是《{title}》各部分笔记的合并结果。再合并成一份完整笔记，"
        "**不允许丢失和压缩内容，不要修改原意，禁止偷懒**。"
        f"用{language_name}，按主题分节，节标题用 `###`。只输出笔记本身。\n\n"
        f"{final}")
    try:
        content, _ = client.complete(
            prompt, max_tokens=8000, temperature=0.2)
        return content.strip()
    except Exception:  # noqa: BLE001 - 最终合并失败时退回分组结果
        return final

