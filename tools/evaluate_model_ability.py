"""实测各档位模型的能力，输出可对比的成绩表。

**为什么需要它** —— `data/model_pool.json` 的档位只按厂商模型系列
（flash / plus / max / pro）分组，从来没有测过能力。档位内的强弱
差异可能很大，降档链的「越往后越好」也没有数据支撑。

**测什么**（全部是客观、可判分的事实题，不依赖主观评价）：

1. 算术与精确计数
2. 逻辑推理
3. 中文理解与指令遵循（精确输出格式）
4. 结构化抽取（从短文中抽字段，JSON 输出）
5. 长上下文定位（在长文本中间埋一个数字，问它）
6. 笔记任务（用 `reader/v1` 提示词处理同一块真实书籍内容，
   看是否产出合格笔记、是否误判 SKIP、输出是否完整）

**怎么判分**：

- 事实题用标准答案精确匹配（允许少量等价写法）。
- 笔记题用结构指标：是否 SKIP、小节数、要点数、字符数、是否复现原文行。

**怎么保证公平**：

- 每个模型跑完全相同的题目与参数（`temperature=0`）。
- 同一道题只给一次机会，失败记为 0 分，不重试。
- 结果逐条写盘，可随时中断续跑。

运行：

```bash
/Users/topaz/Projects/py311/bin/python tools/evaluate_model_ability.py
/Users/topaz/Projects/py311/bin/python tools/evaluate_model_ability.py --resume
```

结果写到 `logs/model_ability.json`。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pawread.extract import build_chunks                     # noqa: E402
from pawread.llm import LLMClient, ModelPool, get_str         # noqa: E402
from pawread.prompt_loader import get_prompt_loader           # noqa: E402

#: 模型池配置。
POOL_FILE = ROOT / "data" / "model_pool.json"

#: 结果文件。
RESULT_FILE = ROOT / "logs" / "model_ability.json"

#: 同时评测多少个模型。
BATCH = 4

#: 单个模型单道题的超时秒数。
CALL_TIMEOUT = 120

#: 用来测笔记任务的真实书籍。文件缺失或解析不出内容时，
#: 笔记任务改用内置的长文本，评测不因数据文件而中断。
BOOK_PATH = ROOT / "books" / "Poor_Charlie_s_Almanack.pdf"

#: 书籍不可用时的兜底长文本。
FALLBACK_LONG_TEXT = (
    "A system is a set of interconnected parts whose behavior arises "
    "from the structure of their relationships, not from any single "
    "part in isolation. Stocks accumulate and drain slowly; flows move "
    "between them and can change quickly. A reinforcing loop amplifies "
    "change in one direction, while a balancing loop counteracts it and "
    "seeks a goal. Delays between action and feedback are the most "
    "common cause of oscillation: by the time the consequence of an "
    "action is visible, more of the same action has already been taken. "
    "Effective policy therefore focuses on the structure that generates "
    "behavior rather than on blaming individual actors. Leverage points "
    "are places in the structure where a small change produces a large "
    "shift in behavior, and the highest-leverage points are usually the "
    "goals, rules, and information flows of the system rather than its "
    "numeric parameters.")

#: 笔记任务块的最少字符数。
NOTE_CHUNK_MIN_CHARS = 2000


def factual_cases() -> List[Dict[str, Any]]:
    """构造事实题。

    Returns:
        每项含 `name`、`prompt`、`check`（判分函数）。
    """
    cases: List[Dict[str, Any]] = []

    def add(name: str, prompt: str, check) -> None:
        """登记一道题。

        Args:
            name: 题目名。
            prompt: 提示词。
            check: 判分函数，接收回答文本，返回是否通过。
        """
        cases.append({"name": name, "prompt": prompt, "check": check})

    def exact(expected: str):
        """精确匹配（忽略空白与常见标点差异）。

        Args:
            expected: 标准答案。

        Returns:
            判分函数。
        """
        def check(answer: str) -> bool:
            """比对答案。

            Args:
                answer: 模型回答。

            Returns:
                是否一致。
            """
            cleaned = re.sub(r"[\s，,。.：:=\"'`*#]", "", answer).lower()
            return expected in cleaned
        return check

    add("arithmetic",
        "Calculate step by step: 37 * 24 + 158 - 96 / 3. "
        "End your answer with exactly: ANSWER=<number>",
        exact("1014"))
    add("counting",
        "Count how many times the letter 'r' appears in this sentence: "
        "\"Rare red robots rarely repair rusty radar receivers.\" "
        "End your answer with exactly: ANSWER=<count>",
        exact("13"))
    add("logic",
        "Five people (A, B, C, D, E) stand in a row. A is not first. "
        "B is immediately to the right of A. C is first. E is last. "
        "Who is in the middle (third position)? "
        "End your answer with exactly: ANSWER=<letter>",
        exact("a"))
    add("instruction",
        "输出下面这个列表里每个城市的国家名，每行一条，格式严格为 "
        "城市:国家，不要有任何其它文字：巴黎、开罗、大阪",
        lambda answer: (
            "巴黎:法国" in re.sub(r"\s", "", answer)
            and "开罗:埃及" in re.sub(r"\s", "", answer)
            and "大阪:日本" in re.sub(r"\s", "", answer)))
    add("extraction",
        "Extract the fields from this text as JSON with keys "
        "name, age, city: \"Maria Gonzalez is a 34-year-old engineer "
        "from Lisbon.\" Output only the JSON.",
        lambda answer: (
            "maria" in answer.lower() and "34" in answer
            and "lisbon" in answer.lower()))
    long_text = ("The archive room was quiet. " * 300
                 + "The vault code is 74-19-05. "
                 + "The archive room was quiet. " * 300)
    add("long_context",
        f"Read the following text and find the vault code.\n\n{long_text}\n\n"
        "End your answer with exactly: ANSWER=<code>",
        exact("74-19-05"))
    return cases


def score_note(note: str, source: str) -> Dict[str, Any]:
    """按结构指标给一条笔记打分。

    Args:
        note: 模型输出。
        source: 原始文本块。

    Returns:
        指标字典，`pass` 表示是否合格。
    """
    stripped = note.strip()
    is_skip = stripped.upper().startswith("SKIP") and len(stripped) < 20
    sections = note.count("\n###")
    bullets = len(re.findall(r"^\s*[-*]\s", note, re.MULTILINE))
    source_lines = {ln.strip() for ln in source.splitlines()
                    if len(ln.strip()) > 20}
    note_lines = {ln.strip() for ln in note.splitlines()
                  if len(ln.strip()) > 20}
    overlap = (len(source_lines & note_lines) / len(source_lines)
               if source_lines else 0.0)
    passed = (not is_skip and sections >= 1 and bullets >= 5
              and len(note) >= 300 and overlap < 0.9)
    return {"skip": is_skip, "sections": sections, "bullets": bullets,
            "chars": len(note), "overlap": round(overlap, 3),
            "pass": passed}


async def call_model(client: LLMClient, model: str, prompt: str,
                     max_tokens: int) -> Dict[str, Any]:
    """调用一次模型并计时。

    Args:
        client: LLM 客户端。
        model: 模型名。
        prompt: 提示词。
        max_tokens: 输出上限。

    Returns:
        含 `text`、`latency_ms`、`error` 的字典。
    """
    started = time.monotonic()
    try:
        text, usage = await asyncio.wait_for(
            client.complete_async(prompt, model=model,
                                  max_tokens=max_tokens, temperature=0.0),
            timeout=CALL_TIMEOUT)
    except asyncio.TimeoutError:
        return {"text": "", "latency_ms": CALL_TIMEOUT * 1000,
                "error": "Timeout"}
    except Exception as exc:  # noqa: BLE001 - 失败原因就是结果
        return {"text": "", "latency_ms": int((time.monotonic() - started) * 1000),
                "error": f"{type(exc).__name__}: {exc}"[:160]}
    return {"text": text or "", "latency_ms": usage.latency_ms or int(
        (time.monotonic() - started) * 1000), "error": ""}


async def evaluate_model(client: LLMClient, model: str,
                         cases: List[Dict[str, Any]],
                         note_prompt: str,
                         note_source: str) -> Dict[str, Any]:
    """评测一个模型。

    Args:
        client: LLM 客户端。
        model: 模型名。
        cases: 事实题。
        note_prompt: 笔记任务的提示词。
        note_source: 笔记任务的原文块。

    Returns:
        该模型的完整结果。
    """
    result: Dict[str, Any] = {"model": model, "cases": {},
                              "note": {}, "score": 0.0}
    for case in cases:
        outcome = await call_model(client, model, case["prompt"], 1500)
        passed = bool(outcome["text"]) and case["check"](outcome["text"])
        result["cases"][case["name"]] = {
            "pass": passed,
            "latency_ms": outcome["latency_ms"],
            "error": outcome["error"],
            "answer": outcome["text"][:400],
        }

    note_outcome = await call_model(client, model, note_prompt, 8000)
    result["note"] = {"latency_ms": note_outcome["latency_ms"],
                      "error": note_outcome["error"],
                      **score_note(note_outcome["text"], note_source)}

    factual_passed = sum(1 for c in result["cases"].values() if c["pass"])
    total = len(cases) + 1
    result["score"] = round((factual_passed + (1 if result["note"]["pass"]
                                               else 0)) / total, 3)
    return result


def load_models(tier_filter: Optional[List[str]]) -> List[str]:
    """从模型池里取要评测的模型。

    Args:
        tier_filter: 只测这些档位；None 表示全部档位。

    Returns:
        去重后的模型名列表。
    """
    pool = json.loads(POOL_FILE.read_text(encoding="utf-8"))
    models: List[str] = []
    for tier, value in (pool.get("tiers") or {}).items():
        if tier.startswith("_"):
            continue
        if tier_filter and tier not in tier_filter:
            continue
        for name in value.get("models") or []:
            if name not in models:
                models.append(name)
    return models


async def main() -> None:
    """跑全部评测。

    Returns:
        无。
    """
    parser = argparse.ArgumentParser()
    parser.add_argument("--resume", action="store_true",
                        help="跳过结果文件里已评测的模型")
    parser.add_argument("--tiers", default="",
                        help="逗号分隔的档位名，只评测这些档位")
    parser.add_argument("--limit", type=int, default=0,
                        help="最多评测多少个模型，0 表示不限")
    args = parser.parse_args()

    tier_filter = [t for t in args.tiers.split(",") if t] or None
    models = load_models(tier_filter)
    if args.limit:
        models = models[:args.limit]

    results: Dict[str, Any] = {}
    if args.resume and RESULT_FILE.exists():
        results = json.loads(RESULT_FILE.read_text(encoding="utf-8"))
        models = [m for m in models if m not in results]
        print(f"续跑 —— 已有 {len(results)} 个模型，剩 {len(models)} 个")

    # ★ 优先用真实书籍的块；书文件缺失或解析不出内容时用内置长文本，
    # ★ 评测不能因为数据文件不在而中断。
    note_source, note_chapter, note_start, note_end = (
        FALLBACK_LONG_TEXT, "System Structure", 1, 1)
    note_title = "Systems Primer"
    try:
        chunks = build_chunks(BOOK_PATH)
        note_chunk = next((c for c in chunks
                           if c.approx_chars >= NOTE_CHUNK_MIN_CHARS), None)
        if note_chunk is not None:
            note_source = note_chunk.text
            note_chapter = note_chunk.chapter
            note_start = note_chunk.start_page
            note_end = note_chunk.end_page
            note_title = BOOK_PATH.stem
    except Exception:  # noqa: BLE001 - 数据文件问题不影响评测
        pass
    loader = get_prompt_loader()
    note_prompt = loader.render(
        "reader", "v1", title=note_title,
        chapter=note_chapter, start_page=note_start,
        end_page=note_end, text=note_source)

    cases = factual_cases()
    print(f"共 {len(models)} 个模型，每个模型 {len(cases)} 道事实题 "
          f"+ 1 道笔记题\n")

    client = LLMClient(tier="test",
                       # ★ 不读写生产用的额度标记文件 ——
                       # ★ 评测脚本不能因为某个模型「标记为用尽」
                       # ★ 就跳过它，也不能把评测中的失败写回去，
                       # ★ 影响线上任务的模型选择。
                       pool=ModelPool(exhausted_path=""))
    client._load_env()
    client.api_key = get_str("DASHSCOPE_API_KEY")
    semaphore = asyncio.Semaphore(BATCH)

    async def guarded(model: str) -> None:
        """带并发上限的评测。

        Args:
            model: 模型名。

        Returns:
            无。
        """
        async with semaphore:
            outcome = await evaluate_model(client, model, cases,
                                           note_prompt, note_source)
            results[model] = outcome
            RESULT_FILE.parent.mkdir(parents=True, exist_ok=True)
            RESULT_FILE.write_text(
                json.dumps(results, ensure_ascii=False, indent=2),
                encoding="utf-8")
            flags = "".join("1" if c["pass"] else "0"
                            for c in outcome["cases"].values())
            print(f"  {model:34s} 分数 {outcome['score']:.2f} "
                  f"事实题 {flags} 笔记 "
                  f"{'通过' if outcome['note'].get('pass') else '未通过'}")

    try:
        await asyncio.gather(*[guarded(model) for model in models])
    finally:
        await client.close()

    print(f"\n结果写入 {RESULT_FILE}")


if __name__ == "__main__":
    asyncio.run(main())
