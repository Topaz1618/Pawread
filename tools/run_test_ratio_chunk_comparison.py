"""按实际链路测试 `prompt/test/test_ratio`：指定块原文、baseline 与新笔记对照。

运行示例：

    /Users/topaz/Projects/py311/bin/python tools/run_test_ratio_chunk_comparison.py \
  --chunks "start=25 end=27" \
  --languages all \
  --prompt test_ratio \
  --compression-ratio 80 \
      --output-dir data/prompt_tests/thinking-fast-slow-ratio80/manual_run

脚本会读取固定提示词文件 `pawread/prompts/reader/prompt/test/test_ratio.txt` 的最新内容，
不依赖 `get_prompt_loader()` 的进程缓存。模型调用沿用 `LLMClient.complete_async`，
生成后按 `_read_one_chunk` 的实际规则处理 SKIP：输出 SKIP 即记为 skipped，不自动补跑。

输出文件：

- `new_notes_zh.json`、`new_notes_en.json`、其他语言文件
- `baseline_zh.json`、`baseline_en.json`、其他语言文件
- `source_chunks.json`
- `reading_time_stats.json`

每完成一项输出一行 `xx 已完成`；程序末尾按用户要求打印类型、阅读时长、字符数、
相对原文节省时间、文件位置，最后打印 `cost time`。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Sequence

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pawread.extract import build_chunks  # noqa: E402
from pawread.language import detect_language, normalize_language_code, self_name  # noqa: E402
from pawread.llm import LLMClient  # noqa: E402
from pawread.reader import (  # noqa: E402
    MAX_CHUNK_CHARS,
    SERVICE_UNAVAILABLE_REASON,
    ChunkNote,
    _is_skip,
    strip_preamble,
)

PROMPT_DIR = ROOT / "pawread/prompts/test"
DEFAULT_PROMPT_NAME = "test_ratio"
BOOK_PATH = Path("/Users/topaz/Projects/Pawread/books/Why_We_Buy.pdf")
BOOK_TITLE = "Why We Buy"
#: 当前书籍没有可复用的已完成任务目录；为空时全部按生产链路生成。
BASELINE_TASK_DIRS = {}
#: `all` 表示完整的 7 种语言。
SUPPORTED_NOTE_LANGUAGES = ("zh", "en", "es", "de", "ja", "ko", "fr")
NOTE_LANGUAGES = SUPPORTED_NOTE_LANGUAGES
DEFAULT_MODEL = "qwen-flash-2025-07-28"
JUDGE_VERSION = "judge-v1"

CJK_PER_MINUTE = 300
WORDS_PER_MINUTE = 200
CJK_PATTERN = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf\u3040-\u30ff\uac00-\ud7af]")
WORD_PATTERN = re.compile(r"[A-Za-z0-9]+(?:['’\-][A-Za-z0-9]+)*")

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


def calculate_note_budget(
    source_length: int,
    source_language: str,
    note_language: str,
    compression_ratio: float | str,
    tolerance: float = 0.10,
) -> dict:
    """计算笔记的目标字符数与最大字符数。

    仅用于给占位符 `{target_length}` 与 `{max_length}` 提供值；
    不改写提示词文件，也不改变实际生成链路。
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
                       note_language: str, compression_ratio: str) -> Dict[str, Any]:
    """在字段副本中注入字符预算占位符；不修改原始 fields。

    如果提示词没有 `{target_length}` / `{max_length}`，直接返回原字段副本。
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
    rendered_fields["target_length"] = budget["target_length"]
    rendered_fields["max_length"] = budget["max_length"]
    rendered_fields["language_ratio"] = budget["language_ratio"]
    rendered_fields["equivalent_source_length"] = budget["equivalent_source_length"]
    rendered_fields["note_budget"] = budget
    return rendered_fields


def parse_chunks(value: str) -> List[int]:
    """解析 `--chunks`，支持 `start=25 end=27`、闭区间与逗号列表。

    Args:
        value: 例如 `start=25 end=27`、`25,27-29`。

    Returns:
        去重并升序排列的块号列表。
    """
    selected: set[int] = set()
    stripped = value.strip()
    if stripped.startswith("start="):
        match = re.fullmatch(
            r"start\s*=\s*(\d+)(?:\s+end\s*=\s*(\d+))?", stripped)
        if not match:
            raise ValueError("块范围格式应为 start=xx end=xx")
        start = int(match.group(1))
        end = int(match.group(2)) if match.group(2) else start
        if start > end:
            raise ValueError("块范围起点大于终点")
        return list(range(start, end + 1))
    for part in value.split(","):
        token = part.strip()
        if not token:
            continue
        if "-" in token:
            start_text, end_text = token.split("-", 1)
            start = int(start_text.strip())
            end = int(end_text.strip())
            if start > end:
                raise ValueError(f"块区间起点大于终点：{token}")
            selected.update(range(start, end + 1))
        else:
            selected.add(int(token))
    if not selected:
        raise ValueError("至少指定一个块")
    return sorted(selected)


def parse_languages(value: str) -> List[str]:
    """解析 `--languages`，支持 `all` 与逗号分隔语言列表。

    `cn` 是项目内部 `zh` 的用户别名，统一归一化到 `zh`。

    Args:
        value: `all`、`en`、`cn`、`zh` 或 `en,cn`。

    Returns:
        去重后按首次出现顺序排列的语言代码列表。
    """
    selected: List[str] = []
    for part in value.split(","):
        token = normalize_language_code(part)
        if not token:
            continue
        if token == "all":
            return list(NOTE_LANGUAGES)
        if token not in SUPPORTED_NOTE_LANGUAGES:
            raise ValueError(
                f"不支持的语言：{token}；支持 all、en、cn/zh、es、de、ja、ko、fr")
        if token not in selected:
            selected.append(token)
    if not selected:
        raise ValueError("至少指定一种语言")
    return selected


def resolve_prompt_path(prompt_name: str) -> Path:
    """把提示词名称解析为 `pawread/prompts/test/` 下的固定路径。

    Args:
        prompt_name: 文件名、相对路径或绝对路径。

    Returns:
        实际存在的提示词文件路径。
    """
    candidate = Path(prompt_name).expanduser()
    if not candidate.is_absolute():
        candidate = PROMPT_DIR / candidate
    if candidate.suffix != ".txt":
        candidate = candidate.with_suffix(".txt")
    if not candidate.is_file():
        raise FileNotFoundError(f"提示词不存在：{candidate}")
    return candidate.resolve()


def load_prompt_template(prompt_path: Path) -> str:
    """每次运行都从磁盘读取最新提示词，绕开全局缓存。

    Args:
        prompt_path: 已解析的提示词路径。

    Returns:
        提示词原文。
    """
    return prompt_path.read_text(encoding="utf-8")


def render_prompt(template: str, chunk: Any, note_language: str,
                  compression_ratio: str) -> str:
    """按实际链路的字段契约渲染提示词。

    Args:
        template: 最新提示词模板。
        chunk: `build_chunks` 产生的文本块。
        note_language: 目标笔记语言代码。
        compression_ratio: 传给 `{compression_ratio}` 的值。

    Returns:
        渲染后的完整提示词。
    """
    body = chunk.text[:MAX_CHUNK_CHARS]
    chunk_source = detect_language(body) or note_language
    fields = {
        "title": BOOK_TITLE,
        "chapter": chunk.chapter,
        "start_page": chunk.start_page,
        "end_page": chunk.end_page,
        "text": body,
        "note_language": self_name(note_language),
        "source_language": self_name(chunk_source),
        "compression_ratio": compression_ratio,
    }
    return template.format(**fields)


def note_to_record(note: ChunkNote) -> Dict[str, Any]:
    """把 `ChunkNote` 转为可落盘的 JSON 记录。

    Args:
        note: 单块笔记结果。

    Returns:
        字段与已有 chunk note 文件兼容的字典。
    """
    usage = note.usage
    usage_data: Any = ""
    if usage is not None:
        try:
            usage_data = usage.to_dict()
        except AttributeError:
            usage_data = str(usage)
    return {
        "chunk_index": note.chunk_index,
        "start_page": note.start_page,
        "end_page": note.end_page,
        "chapter": note.chapter,
        "chapter_title": note.chapter_title,
        "chapter_title_zh": note.chapter_title_zh,
        "note": note.note,
        "skipped": note.skipped,
        "skip_reason": note.skip_reason,
        "skip_code": note.skip_code,
        "skip_chars": note.skip_chars,
        "error": note.error,
        "usage": usage_data,
    }


def make_skipped_note(chunk: Any, reason: str, skip_code: str,
                      error: str = "") -> ChunkNote:
    """构造与原链路一致的跳过记录。

    Args:
        chunk: 文本块。
        reason: 跳过原因。
        skip_code: 结构化跳过代码。
        error: 可选错误明细。

    Returns:
        已标记跳过的 `ChunkNote`。
    """
    return ChunkNote(
        chunk_index=chunk.index,
        start_page=chunk.start_page,
        end_page=chunk.end_page,
        chapter=chunk.chapter,
        skipped=True,
        skip_reason=reason,
        skip_code=skip_code,
        error=error,
    )


async def generate_language(language: str, chunks: Sequence[Any], client: LLMClient,
                            template: str, compression_ratio: str) -> List[Dict[str, Any]]:
    """按实际链路为单语言生成指定块笔记。

    流程与 `_read_one_chunk` 一致：judge → 生成 → SKIP 判定 →
    语言不符重试 → 空正文重试 → 保存。SKIP 记为跳过，不补跑。

    Args:
        language: 目标语言代码。
        chunks: 已选中的文本块。
        client: LLM 客户端。
        template: 最新提示词模板。
        compression_ratio: 传入提示词的值。

    Returns:
        可落盘的笔记记录列表。
    """
    async def process_chunk(chunk: Any) -> Dict[str, Any]:
        body = chunk.text[:MAX_CHUNK_CHARS]
        chunk_source = detect_language(body) or language
        fields = {
            "title": BOOK_TITLE,
            "chapter": chunk.chapter,
            "start_page": chunk.start_page,
            "end_page": chunk.end_page,
            "text": body,
            "note_language": self_name(language),
            "source_language": self_name(chunk_source),
            "compression_ratio": compression_ratio,
        }
        # 只在这里扩展 format 字段：test_ratio2 需要字符预算，
        # 其他模板仍用原字段；注释掉下一行即可回到原始 format 行为。
        prompt_fields = inject_note_budget(
            fields, chunk_source, language, compression_ratio)
        note_prompt = template.format(**prompt_fields)

        # 第一步：judge-v1。失败时 actual pipeline 不阻断生成，
        # 只在空正文分支收口；这里保留相同行为。
        try:
            from pawread.prompt_loader import get_prompt_loader

            judge_prompt = get_prompt_loader().render(
                "reader", JUDGE_VERSION, **fields)
            verdict, _judge_usage = await client.complete_async(
                judge_prompt, max_tokens=64, temperature=0.0)
        except Exception as exc:  # noqa: BLE001
            verdict = ""
            judge_error = f"{type(exc).__name__}: {exc}"
        else:
            judge_error = ""

        if judge_error:
            note = make_skipped_note(
                chunk, SERVICE_UNAVAILABLE_REASON, "service_unavailable", judge_error)
            return note_to_record(note)
        if verdict and _is_skip(verdict):
            note = make_skipped_note(chunk, "模型判定为装饰性内容", "decorative")
            return note_to_record(note)

        # 第二步：生成笔记。
        try:
            content, usage = await client.complete_async(
                note_prompt, max_tokens=4000, temperature=0.2)
        except Exception as exc:  # noqa: BLE001
            note = make_skipped_note(
                chunk, SERVICE_UNAVAILABLE_REASON, "service_unavailable",
                f"{type(exc).__name__}: {exc}")
            return note_to_record(note)

        # 第三步：生成阶段 SKIP 直接记为跳过，不重试、不补跑。
        if _is_skip(content or ""):
            note = make_skipped_note(chunk, "模型判定为装饰性内容", "decorative")
            note.usage = usage
            return note_to_record(note)

        content = strip_preamble(content or "")

        # 第四步：目标语言不符时重试一次，与原链路一致。
        from pawread.reader import is_target_language

        if not is_target_language(content, language):
            try:
                retry, retry_usage = await client.complete_async(
                    note_prompt + f"\n\n【重要】上面的要求未满足："
                                  f"必须用**{self_name(language)}**输出，"
                                  f"不要保留 {self_name(chunk_source)} 原句。"
                                  f"现在重新输出笔记。",
                    max_tokens=4000, temperature=0.1)
            except Exception:  # noqa: BLE001
                retry = ""
                retry_usage = usage
            if is_target_language(retry or "", language):
                content = strip_preamble(retry)
                usage = retry_usage

        # 第五步：空正文重试一次，仍为空则记为 empty_body。
        if not content.strip():
            try:
                retry, retry_usage = await client.complete_async(
                    note_prompt + "\n\n【重要】上一次没有输出任何笔记正文。"
                                  "现在直接输出笔记本身，不要只思考。",
                    max_tokens=4000, temperature=0.1)
            except Exception:  # noqa: BLE001
                retry = ""
                retry_usage = usage
            if retry.strip():
                content = strip_preamble(retry)
                usage = retry_usage
        if not content.strip():
            note = make_skipped_note(chunk, "模型没有产出笔记正文", "empty_body")
            note.usage = usage
            return note_to_record(note)

        note = ChunkNote(
            chunk_index=chunk.index,
            start_page=chunk.start_page,
            end_page=chunk.end_page,
            chapter=chunk.chapter,
            chapter_title=chunk.chapter,
            note=content.strip(),
            skipped=False,
            usage=usage,
        )
        return note_to_record(note)

    return list(await asyncio.gather(*(process_chunk(chunk) for chunk in chunks)))


def load_baseline(language: str, chunk_indices: Sequence[int]) -> List[Dict[str, Any]]:
    """从已有任务目录读取指定位置的 baseline 笔记。

    Args:
        language: 目标语言代码。
        chunk_indices: 指定块号。

    Returns:
        按输入顺序排列的 baseline 记录。
    """
    directory = BASELINE_TASK_DIRS.get(language)
    records: List[Dict[str, Any]] = []
    if directory is None:
        return records
    for index in chunk_indices:
        path = directory / f"chunk-{index:04d}.json"
        if not path.is_file():
            return []
        records.append(json.loads(path.read_text(encoding="utf-8")))
    return records


def build_baseline_fields(chunk: Any, language: str) -> Dict[str, Any]:
    """构造生产 prompt 的渲染字段。"""
    body = chunk.text[:MAX_CHUNK_CHARS]
    chunk_source = detect_language(body) or language
    return {
        "title": BOOK_TITLE,
        "chapter": chunk.chapter,
        "start_page": chunk.start_page,
        "end_page": chunk.end_page,
        "text": body,
        "note_language": self_name(language),
        "source_language": self_name(chunk_source),
        "compression_ratio": "50",
    }


async def generate_baseline_language(
    language: str,
    chunks: Sequence[Any],
    client: LLMClient,
) -> List[Dict[str, Any]]:
    """缺失 baseline 时按生产链路 judge + generate_note 生成。"""
    from pawread.prompt_loader import get_prompt_loader
    from pawread.reader import is_target_language

    async def process_chunk(chunk: Any) -> Dict[str, Any]:
        fields = build_baseline_fields(chunk, language)
        try:
            judge_prompt = get_prompt_loader().render(
                "reader", JUDGE_VERSION, **fields)
            verdict, _ = await client.complete_async(
                judge_prompt, max_tokens=64, temperature=0.0)
        except Exception as exc:  # noqa: BLE001
            note = make_skipped_note(
                chunk, SERVICE_UNAVAILABLE_REASON, "service_unavailable",
                f"{type(exc).__name__}: {exc}")
            return note_to_record(note)
        if verdict and _is_skip(verdict):
            return note_to_record(make_skipped_note(
                chunk, "模型判定为装饰性内容", "decorative"))

        try:
            note_prompt = get_prompt_loader().render(
                "reader", "generate_note", **fields)
            content, usage = await client.complete_async(
                note_prompt, max_tokens=4000, temperature=0.2)
        except Exception as exc:  # noqa: BLE001
            note = make_skipped_note(
                chunk, SERVICE_UNAVAILABLE_REASON, "service_unavailable",
                f"{type(exc).__name__}: {exc}")
            return note_to_record(note)
        if _is_skip(content or ""):
            note = make_skipped_note(chunk, "模型判定为装饰性内容", "decorative")
            note.usage = usage
            return note_to_record(note)

        content = strip_preamble(content or "")
        if not is_target_language(content, language):
            try:
                retry, retry_usage = await client.complete_async(
                    note_prompt + f"\n\n【重要】必须用**{self_name(language)}**输出。",
                    max_tokens=4000, temperature=0.1)
            except Exception:  # noqa: BLE001
                retry, retry_usage = "", usage
            if is_target_language(retry, language):
                content = strip_preamble(retry)
                usage = retry_usage
        if not content.strip():
            note = make_skipped_note(chunk, "模型没有产出笔记正文", "empty_body")
            note.usage = usage
            return note_to_record(note)
        note = ChunkNote(
            chunk_index=chunk.index,
            start_page=chunk.start_page,
            end_page=chunk.end_page,
            chapter=chunk.chapter,
            chapter_title=chunk.chapter,
            note=content.strip(),
            skipped=False,
            usage=usage,
        )
        return note_to_record(note)

    return list(await asyncio.gather(*(process_chunk(chunk) for chunk in chunks)))


def source_record(chunk: Any) -> Dict[str, Any]:
    """把文本块转为可落盘 JSON 记录。

    Args:
        chunk: 文本块。

    Returns:
        原文记录。
    """
    return {
        "chunk_index": chunk.index,
        "start_page": chunk.start_page,
        "end_page": chunk.end_page,
        "chapter": chunk.chapter,
        "text": chunk.text,
        "chars": len(chunk.text),
    }


def reading_stats(text: str) -> Dict[str, Any]:
    """计算一段文本的阅读时长与计数明细。

    Args:
        text: 待计算文本。

    Returns:
        含分钟数、字符数、CJK 字符数与词数的字典。
    """
    cjk_count = len(CJK_PATTERN.findall(text))
    remainder = CJK_PATTERN.sub(" ", text)
    word_count = len(WORD_PATTERN.findall(remainder))
    minutes = cjk_count / CJK_PER_MINUTE + word_count / WORDS_PER_MINUTE
    return {
        "minutes": round(minutes, 2),
        "chars": len(text),
        "cjk_chars": cjk_count,
        "words": word_count,
    }


def stats_for_records(records: Iterable[Dict[str, Any]], key: str) -> Dict[str, Any]:
    """合并多块文本的阅读统计。

    Args:
        records: 记录列表。
        key: 取文本的字段名。

    Returns:
        合并后的阅读统计。
    """
    return reading_stats("".join(str(record.get(key) or "") for record in records))


def write_json(path: Path, value: Any) -> None:
    """以统一格式写入 JSON 文件。

    Args:
        path: 目标路径。
        value: 可序列化对象。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")


def parse_args() -> argparse.Namespace:
    """解析命令行参数。

    Returns:
        已解析参数。
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prompt", default=DEFAULT_PROMPT_NAME,
                        help=f"提示词名称，默认 {DEFAULT_PROMPT_NAME}；"
                             "路径固定在 pawread/prompts/test/")
    parser.add_argument("--chunks", required=True,
                        help="块号：start=25 end=27，或 25-27 / 25,26,27")
    parser.add_argument("--languages", default="all",
                        help="语言：all（7 种）、en、cn/zh、es、de、ja、ko、fr"
                             " 或逗号组合；默认 all")
    parser.add_argument("--compression-ratio", default="80",
                        help="传给提示词 {compression_ratio} 的数值，默认 80")
    parser.add_argument("--model", default=DEFAULT_MODEL,
                        help=argparse.SUPPRESS)
    parser.add_argument("--output-dir", default=None,
                        help="输出目录；缺省使用带块号与时间戳的目录")
    return parser.parse_args()


async def main() -> int:
    """执行原文截取、baseline 截取、新笔记生成和统计输出。

    Returns:
        进程退出码。
    """
    started = time.monotonic()
    args = parse_args()
    chunk_indices = parse_chunks(args.chunks)
    languages = parse_languages(args.languages)
    prompt_path = resolve_prompt_path(args.prompt)
    prompt_sha256 = hashlib.sha256(prompt_path.read_bytes()).hexdigest()
    timestamp = time.strftime("%Y%m%d-%H%M%S")
    range_name = (f"{chunk_indices[0]}-{chunk_indices[-1]}"
                  if len(chunk_indices) > 1 else str(chunk_indices[0]))
    output_dir = (Path(args.output_dir) if args.output_dir else
                  ROOT / "data/prompt_tests/thinking-fast-slow-ratio80"
                  / f"chunks_{range_name}_{timestamp}")
    if not output_dir.is_absolute():
        output_dir = ROOT / output_dir
    output_dir.mkdir(parents=True, exist_ok=True)

    all_chunks = build_chunks(BOOK_PATH)
    by_index = {chunk.index: chunk for chunk in all_chunks}
    missing = [index for index in chunk_indices if index not in by_index]
    if missing:
        raise RuntimeError(f"块号不存在：{missing}")
    chunks = [by_index[index] for index in chunk_indices]

    print(f"prompt loaded: {prompt_path} sha256={prompt_sha256}")
    print(f"chunks: {chunk_indices}")
    print(f"languages: {languages}")
    print(f"compression_ratio: {args.compression_ratio}")

    source_records = [source_record(chunk) for chunk in chunks]
    source_path = output_dir / "source_chunks.json"
    write_json(source_path, source_records)
    print(f"原文指定块截取 已完成 -> {source_path}")

    template = load_prompt_template(prompt_path)
    client = LLMClient(tier="test")

    async def load_or_generate_baseline(
        language: str,
    ) -> tuple[str, Path, List[Dict[str, Any]]]:
        baseline = load_baseline(language, chunk_indices)
        path = output_dir / f"baseline_{language}.json"
        if baseline:
            write_json(path, baseline)
            print(f"baseline {language} 指定块截取 已完成 -> {path}")
        else:
            baseline = await generate_baseline_language(language, chunks, client)
            write_json(path, baseline)
            print(f"baseline {language} 生产链路补齐 已完成 -> {path} "
                  f"(skipped={sum(1 for note in baseline if note['skipped'])}/"
                  f"{len(baseline)})")
        return language, path, baseline

    baseline_pairs = await asyncio.gather(
        *(load_or_generate_baseline(language) for language in languages))
    baseline_paths = {language: path for language, path, _ in baseline_pairs}
    baseline_records_by_language = {
        language: records for language, _, records in baseline_pairs}

    async def generate_and_save_language(
        language: str,
    ) -> tuple[str, Path, List[Dict[str, Any]]]:
        notes = await generate_language(
            language, chunks, client, template, args.compression_ratio)
        path = output_dir / f"new_notes_{language}.json"
        write_json(path, notes)
        skipped_count = sum(1 for note in notes if note["skipped"])
        print(f"新 {language} 笔记生成 已完成 -> {path} "
              f"(skipped={skipped_count}/{len(notes)})")
        return language, path, notes

    new_pairs = await asyncio.gather(
        *(generate_and_save_language(language) for language in languages))
    new_paths = {language: path for language, path, _ in new_pairs}
    new_records_by_language = {
        language: records for language, _, records in new_pairs}

    source_stats = stats_for_records(source_records, "text")
    stats_rows: List[Dict[str, Any]] = []
    labels: List[tuple[str, Dict[str, Any], Path, int, int]] = [
        ("原文", source_stats, source_path, 0, len(source_records)),
    ]
    language_labels = {
        "zh": "中文",
        "en": "英文",
        "es": "西文",
        "de": "德文",
        "ja": "日文",
        "ko": "韩文",
        "fr": "法文",
    }
    for language in languages:
        language_name = language_labels[language]
        baseline_records = baseline_records_by_language[language]
        skipped = sum(1 for record in baseline_records if record.get("skipped"))
        labels.append((f"baseline {language_name}笔记",
                       stats_for_records(baseline_records, "note"),
                       baseline_paths[language], skipped, len(baseline_records)))
    for language in languages:
        language_name = language_labels[language]
        notes = new_records_by_language[language]
        skipped = sum(1 for note in notes if note.get("skipped"))
        labels.append((f"新{language_name}笔记",
                       stats_for_records(notes, "note"),
                       new_paths[language], skipped, len(notes)))
    source_minutes = source_stats["minutes"]
    for label, stats, path, skipped, total in labels:
        if total == 0 or skipped == total:
            saved_text = f"N/A (skipped={skipped}/{total})"
        elif not source_minutes or stats["minutes"] <= 0:
            saved_text = f"0.0% (skipped={skipped}/{total})"
        else:
            saved = (source_minutes - stats["minutes"]) / source_minutes * 100
            saved_text = f"{saved:.1f}% (skipped={skipped}/{total})"
        stats_rows.append({
            "类型": label,
            "阅读时长": stats["minutes"],
            "字符数": stats["chars"],
            "相对原文节省时间": saved_text,
            "文件位置": str(path),
        })

    stats_path = output_dir / "reading_time_stats.json"
    write_json(stats_path, {
        "book": BOOK_TITLE,
        "chunk_indices": chunk_indices,
        "languages": languages,
        "prompt_path": str(prompt_path),
        "prompt_sha256": prompt_sha256,
        "compression_ratio": args.compression_ratio,
        "model": "auto (test tier pool)",
        "rows": stats_rows,
    })
    print(f"阅读时长统计 已完成 -> {stats_path}")

    print("\n类型\t阅读时长\t字符数\t相对原文节省时间\t文件位置")
    for row in stats_rows:
        print(f"{row['类型']}\t{row['阅读时长']:.2f}\t{row['字符数']}\t"
              f"{row['相对原文节省时间']}\t{row['文件位置']}")

    cost_time = time.monotonic() - started
    print(f"\ncost time {cost_time:.2f}s")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    except (RuntimeError, ValueError, FileNotFoundError) as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(1)
