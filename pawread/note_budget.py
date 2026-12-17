"""生成笔记提示词的字符预算字段。

**职责**：根据块原文长度、原文语言、目标笔记语言和压缩率，计算
`reader/generate_note.txt` 需要的 `compression_ratio`、`target_length`、
`max_length` 占位符值。

**为什么独立成模块**：这是纯计算，不依赖 reader、LLM 或 Web 任务状态；
生产 reader 与测试脚本可以各自调用，互不耦合。

**上游**：`pawread/reader.py` 在渲染生成提示词前调用 `inject_note_budget`。
**下游**：`pawread/prompts/reader/generate_note.txt`。
"""

from __future__ import annotations

import math
from typing import Any, Dict

from .language import normalize_language_code

#: 按语言估算“同样内容”的字符篇幅。语言代码用项目内部代码。
LANGUAGE_LENGTH_FACTORS = {
    "zh": 0.40,
    "en": 1.00,
    "es": 1.10,
    "de": 1.15,
    "ja": 0.45,
    "ko": 0.60,
    "fr": 1.15,
}

#: 生产默认压缩率，与 prompt test 的常用值一致。
DEFAULT_COMPRESSION_RATIO = "80"

#: 最大字符数在目标字符数上的容差。
DEFAULT_TOLERANCE = 0.10


def calculate_note_budget(
    source_length: int,
    source_language: str,
    note_language: str,
    compression_ratio: float | str,
    tolerance: float = DEFAULT_TOLERANCE,
) -> Dict[str, Any]:
    """计算笔记的目标字符数与最大字符数。

    Args:
        source_length: 原文字符数。
        source_language: 原文语言代码。
        note_language: 目标笔记语言代码。
        compression_ratio: 压缩率，支持 `80`、`"80"`、`"80%"`、`0.8`。
        tolerance: 最大字符数相对目标字符数的容差。

    Returns:
        含 `compression_ratio`、`target_length`、`max_length` 的预算字典。

    Raises:
        ValueError: 压缩率、原文长度或容差超出允许范围。
    """
    if isinstance(compression_ratio, str):
        ratio = float(compression_ratio.strip().removesuffix("%")) / 100
    else:
        ratio = float(compression_ratio)
        if ratio > 1:
            ratio /= 100
    if not 0.05 <= ratio <= 1.0:
        raise ValueError("compression_ratio 必须在 5%～100% 之间")
    if source_length < 0:
        raise ValueError("source_length 不能为负数")
    if tolerance < 0:
        raise ValueError("tolerance 不能为负数")

    source_factor = LANGUAGE_LENGTH_FACTORS[source_language]
    target_factor = LANGUAGE_LENGTH_FACTORS[note_language]
    language_ratio = target_factor / source_factor
    equivalent_length = source_length * language_ratio
    target = equivalent_length * (1 - ratio)

    return {
        "source_language": source_language,
        "note_language": note_language,
        "source_length": source_length,
        "compression_ratio": f"{ratio:.0%}",
        "language_ratio": round(language_ratio, 4),
        "equivalent_source_length": round(equivalent_length),
        "target_length": round(target),
        "max_length": math.ceil(target * (1 + tolerance)),
    }


def inject_note_budget(fields: Dict[str, Any], source_language: str,
                       note_language: str,
                       compression_ratio: str = DEFAULT_COMPRESSION_RATIO,
                       ) -> Dict[str, Any]:
    """在字段副本中注入生成提示词需要的预算占位符；不修改原字段。

    未知语言代码按英文篇幅估算，避免生产链路上因识别失败而抛异常。

    Args:
        fields: 原有模板字段，必须含 `text`。
        source_language: 原文语言代码或语言名称。
        note_language: 目标笔记语言代码或语言名称。
        compression_ratio: 压缩率。

    Returns:
        带预算字段的新字典。
    """
    rendered_fields = dict(fields)
    source_code = normalize_language_code(source_language)
    note_code = normalize_language_code(note_language)
    if source_code not in LANGUAGE_LENGTH_FACTORS:
        source_code = "en"
    if note_code not in LANGUAGE_LENGTH_FACTORS:
        note_code = "en"
    budget = calculate_note_budget(
        source_length=len(str(fields.get("text") or "")),
        source_language=source_code,
        note_language=note_code,
        compression_ratio=compression_ratio,
    )
    rendered_fields["compression_ratio"] = budget["compression_ratio"]
    rendered_fields["target_length"] = budget["target_length"]
    rendered_fields["max_length"] = budget["max_length"]
    rendered_fields["language_ratio"] = budget["language_ratio"]
    rendered_fields["equivalent_source_length"] = budget["equivalent_source_length"]
    rendered_fields["note_budget"] = budget
    return rendered_fields
