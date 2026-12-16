"""把实测能力成绩排进模型池配置。

**做什么** —— 读取 `logs/model_ability.json` 的评测结果，
按分数从高到低重排 `data/model_pool.json` 每个档位内的模型顺序，
并把成绩写成档位里的 `_ability_<日期>` 注释。

**不做什么**：

- 不改档位归属与降档链顺序（成本顺序是产品决策，不是评测结论）。
- 不删任何模型。因额度错误（403 / 429）没测出成绩的模型
  标为 `measured: false`，排在已测模型之后，且不参与排序判断。

**为什么留备份** —— 配置会被线上任务直接读取，写坏了必须能恢复。

运行：

```bash
/Users/topaz/Projects/py311/bin/python tools/apply_ability_ranking.py --dry-run
/Users/topaz/Projects/py311/bin/python tools/apply_ability_ranking.py --apply
```
"""

from __future__ import annotations

import argparse
import json
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent

#: 评测结果文件。
RESULT_FILE = ROOT / "logs" / "model_ability.json"

#: 模型池配置。
POOL_FILE = ROOT / "data" / "model_pool.json"

#: 备份目录。
BACKUP_DIR = ROOT / "data" / "backups"

#: 成绩注释的键名前缀。
ANNOTATION_KEY = "_ability_2026_12_13"


def is_unmeasured(record: Dict[str, Any]) -> bool:
    """判断一个模型是否因为额度错误而没有测出能力。

    **0 分不等于最弱** —— 调用全部失败（403 额度用尽、429 限流）
    时分数也是 0，但那不是能力结论。只有至少有一道题拿到正常
    回答、并且全部答错，才是真正的 0 分。

    Args:
        record: 单个模型的评测结果。

    Returns:
        没有可用的测量结果时返回 True。
    """
    cases = list((record.get("cases") or {}).values())
    answered = [c for c in cases if not c.get("error")]
    note = record.get("note") or {}
    note_answered = not note.get("error")
    return not answered and not note_answered


def total_latency_ms(record: Dict[str, Any]) -> int:
    """算一个模型全部题目的总耗时。

    Args:
        record: 单个模型的评测结果。

    Returns:
        毫秒数。
    """
    total = sum(int(c.get("latency_ms") or 0)
                for c in (record.get("cases") or {}).values())
    total += int((record.get("note") or {}).get("latency_ms") or 0)
    return total


def rank_models(models: List[str],
                results: Dict[str, Dict[str, Any]]) -> List[str]:
    """按实测分数重排一个档位内的模型。

    排序规则：
    1. 已测模型在前，按分数从高到低。
    2. 同分按总耗时从短到长。
    3. 没测出成绩的模型排在最后，保持原有相对顺序。

    Args:
        models: 档位内的模型名。
        results: 全部评测结果。

    Returns:
        重排后的模型名列表。
    """
    measured: List[str] = []
    unmeasured: List[str] = []
    for name in models:
        record = results.get(name)
        if record is None or is_unmeasured(record):
            unmeasured.append(name)
        else:
            measured.append(name)
    measured.sort(key=lambda name: (-float(results[name].get("score") or 0),
                                    total_latency_ms(results[name])))
    return measured + unmeasured


def ability_annotation(models: List[str],
                       results: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """生成档位的成绩注释。

    Args:
        models: 重排后的模型名。
        results: 全部评测结果。

    Returns:
        可写进 JSON 的注释字典。
    """
    ranking: List[Dict[str, Any]] = []
    for name in models:
        record = results.get(name) or {}
        ranking.append({
            "model": name,
            "score": record.get("score"),
            "measured": bool(record) and not is_unmeasured(record),
            "total_latency_ms": total_latency_ms(record) if record else None,
        })
    return {
        "_desc": ("2026-12-13 实测能力排名。分数 = 6 道事实题 + 1 道笔记题"
                  "通过的题数 / 7；measured=false 表示因额度错误（403/429）"
                  "没有测出能力，不代表最弱。评测脚本 "
                  "tools/evaluate_model_ability.py。"),
        "ranking": ranking,
    }


def main() -> None:
    """重写模型池配置。

    Returns:
        无。
    """
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true",
                        help="只打印，不写文件")
    parser.add_argument("--apply", action="store_true",
                        help="写入 data/model_pool.json（先备份）")
    args = parser.parse_args()

    results: Dict[str, Dict[str, Any]] = json.loads(
        RESULT_FILE.read_text(encoding="utf-8"))
    pool: Dict[str, Any] = json.loads(
        POOL_FILE.read_text(encoding="utf-8"))

    changed = False
    for tier_name, tier in (pool.get("tiers") or {}).items():
        if tier_name.startswith("_"):
            continue
        models = [str(m) for m in tier.get("models") or []]
        ranked = rank_models(models, results)
        if ranked != models:
            changed = True
        tier["models"] = ranked
        tier[ANNOTATION_KEY] = ability_annotation(ranked, results)
        print(f"### {tier_name}")
        for position, name in enumerate(ranked):
            record = results.get(name) or {}
            flag = "未测" if not record or is_unmeasured(record) else (
                f"{float(record.get('score') or 0):.2f}")
            marker = "" if position >= len(models) or models[position] == name \
                else f"  (原第 {models.index(name) + 1} 位)"
            print(f"  {position + 1:2d}. {flag}  {name}{marker}")
        print()

    if not changed:
        print("顺序没有变化，只更新成绩注释。")
    if args.dry_run or not args.apply:
        print("dry-run：未写入文件。加 --apply 才写入。")
        return

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = BACKUP_DIR / f"model_pool-{stamp}.json"
    shutil.copy2(POOL_FILE, backup_path)
    POOL_FILE.write_text(
        json.dumps(pool, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    print(f"已备份原配置到 {backup_path}")
    print(f"已写入 {POOL_FILE}")


if __name__ == "__main__":
    main()
