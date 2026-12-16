"""字幕翻译（预留接口）：给字幕片段生成双语字幕的第二行。

**当前状态**：仅保留 `translate_segments` 接口，任务链路默认不自动调用。
需要双语字幕时由调用方显式触发；未触发时不调用 LLM、不写译文文件。

**为什么单独一层**：字幕生成（ASR）只解决「说了什么」，
翻译解决「用读者语言怎么说」。两者失败原因不同、可重试性
不同，放在一起会让 ASR 的错误被误当成翻译错误，反之亦然。

**实现选择**：Faster-Whisper 自带的 `task="translate"` 只能
翻译成英语，且要重跑一遍整段音频的解码，对「中文原声 +
多语言字幕」这个场景没有用。这里用 LLM 批量翻译：
一次请求翻一批片段，输入输出都只有文字，成本远低于重跑 ASR。

**与原文的关系**：译文单独写在字幕文件旁边的译文 JSONL 里，
原文仍在字幕文件里。翻译失败只丢译文，不丢字幕。

**上游**：`pawread/web/jobs.py::_translate_subtitles`（预留接口，当前无自动调用点）。
**下游**：`pawread/web/transcript_store.py`（读写文件）、`pawread/llm.py`。
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import transcript_store

#: 一次请求翻多少条片段。
#: 太小则请求次数多、延迟高；太大则单次输出容易超 `max_tokens`
#: 或被模型截断。40 条左右的短句大约 1k token 输出，留足余量。
BATCH_SIZE = 40


def _target_name(language: str) -> str:
    """把语言代码换成提示词里的语言名。

    Args:
        language: 目标语言代码，如 `en`、`zh`。

    Returns:
        人类可读的语言名。未知代码原样返回。
    """
    names = {
        "cn": "Simplified Chinese",
        "zh": "Simplified Chinese",
        "en": "English",
        "es": "Spanish",
        "de": "German",
        "ja": "Japanese",
        "ko": "Korean",
        "fr": "French",
    }
    return names.get((language or "").lower(), language or "English")


def build_translation_prompt(items: List[Dict[str, Any]],
                             target_language: str) -> str:
    """拼一个批量翻译的提示词。

    **要求输出 JSON 数组，按 `index` 对齐**：模型偶尔会漏句或合并
    句子，用下标回填比按顺序对齐可靠。

    Args:
        items: 每项含 `index`（段序号）和 `text`（原文）。
        target_language: 目标语言代码。

    Returns:
        提示词字符串。
    """
    target = _target_name(target_language)
    lines = [
        f"Translate each subtitle line into {target}.",
        "Keep the meaning and tone of spoken language, keep it concise.",
        "Return ONLY a JSON array; each element is "
        '{"index": <the same index>, "translation": "<translated text>"}.',
        "Do not merge, drop, or reorder lines.",
        "",
        "Lines:",
    ]
    for item in items:
        lines.append(json.dumps({"index": item["index"],
                                 "text": item["text"]},
                                ensure_ascii=False))
    return "\n".join(lines)


def parse_translation_response(raw: str) -> Dict[int, str]:
    """解析模型输出的 JSON 数组。

    **容错**：模型有时会包一层 Markdown 代码块或前后加解释文字，
    所以只截取第一个 `[` 到最后一个 `]`。

    Args:
        raw: 模型返回的文本。

    Returns:
        `{段序号: 译文}`。解析失败返回空字典。
    """
    start = raw.find("[")
    end = raw.rfind("]")
    if start < 0 or end <= start:
        return {}
    try:
        data = json.loads(raw[start:end + 1])
    except json.JSONDecodeError:
        return {}
    result: Dict[int, str] = {}
    for entry in data if isinstance(data, list) else []:
        if not isinstance(entry, dict):
            continue
        try:
            index = int(entry.get("index"))
        except (TypeError, ValueError):
            continue
        translation = str(entry.get("translation") or "").strip()
        if translation:
            result[index] = translation
    return result


async def translate_segments(client: Any, transcript_path: Path,
                             target_language: str,
                             send_translation: Optional[Any] = None,
                             should_stop: Optional[Any] = None) -> int:
    """给一个转录的全部片段补译文。

    **分批请求，逐批追加到译文文件**：某批失败不影响已写入的批次，
    重跑时只需重翻没有译文的片段。

    Args:
        client: `LLMClient` 实例。
        transcript_path: 字幕 JSONL 路径。
        target_language: 目标语言代码。
        send_translation: 可选函数 `(segment_index, translation)`，
            每写入一条译文后调用一次，把这一条译文推给任务所有者的浏览器连接。
        should_stop: 可选回调，返回 True 时在下一批之前停下。
            已写入的译文保留在文件里，重跑时只补没翻的。

    Returns:
        写入译文的片段数。
    """
    segments = transcript_store.read_segments(transcript_path)
    existing = transcript_store.read_translations(transcript_path,
                                                  target_language)
    pending = [s for s in segments
               if not existing.get(int(s.get("segment_index") or 0))]
    written = 0
    for offset in range(0, len(pending), BATCH_SIZE):
        if should_stop is not None and should_stop():
            break
        batch = pending[offset:offset + BATCH_SIZE]
        items = [{"index": int(s["segment_index"]), "text": s["text"]}
                 for s in batch]
        prompt = build_translation_prompt(items, target_language)
        raw, _usage = await client.complete_async(prompt, max_tokens=4096,
                                                  temperature=0.2)
        # **模型调用失败时可能拿不到文本**：`complete_async` 在降级
        # 路径上返回的正文可能是 `None`，直接切片会抛
        # `TypeError: 'NoneType' object is not subscriptable`，
        # 把整批译文连已经翻好的部分一起丢掉。
        if not isinstance(raw, str):
            continue
        translations = parse_translation_response(raw)
        for segment in batch:
            index = int(segment["segment_index"])
            translation = translations.get(index)
            if not translation:
                continue
            # 目标语言与原文同语种时模型会把原文原样返回，落盘后
            # 前端会把同一句话渲染成两行（看起来像双份字幕）。
            # 与原文一致的「译文」没有信息量，不写盘、不推送。
            if translation.strip() == (segment.get("text") or "").strip():
                continue
            transcript_store.append_translation(
                transcript_path, target_language, index, translation)
            written += 1
            # 已落盘再推送：前端拿到的译文一定和文件里一致。
            # 该函数可能是同步函数，只有返回 awaitable 才 await。
            if send_translation is not None:
                pending = send_translation(index, translation)
                if inspect.isawaitable(pending):
                    await pending
    return written


def needs_translation(segments: List[Dict[str, Any]],
                       existing: Dict[int, str]) -> Optional[int]:
    """判断一组片段是否还缺译文。

    Args:
        segments: 字幕段列表。
        existing: 已有译文 `{段序号: 译文}`。

    Returns:
        第一条缺译文的段序号；全部有译文返回 None。
    """
    for segment in segments:
        if not existing.get(int(segment.get("segment_index") or 0)):
            return int(segment.get("segment_index", 0))
    return None
