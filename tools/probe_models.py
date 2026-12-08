"""探测百炼模型可用性 —— 增量写结果，可随时中断续跑。

用法：
    python tools/probe_models.py            # 探测全部
    python tools/probe_models.py --resume   # 跳过已探测的

结果写到 `logs/model_probe_live.json`。
"""
import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pawread.llm import LLMClient, get_str  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PROBE_FILE = ROOT / "logs" / "model_probe.json"
RESULT_FILE = ROOT / "logs" / "model_probe_live.json"

#: 同时探测多少个模型。
BATCH = 8

#: 单个模型的探测超时秒数。
#:
#: **必须有** —— 有的模型会一直挂着不返回，不设超时就永远探不完。
PROBE_TIMEOUT = 25


async def probe(model_name):
    """探测一个模型。

    **每个模型都有超时** —— 有模型会一直挂着不返回，
    不设超时就永远探不完（实测 2026-12-07：24 个后卡住）。

    Args:
        model_name: 模型名。

    Returns:
        `(模型名, 是否可用, 错误信息)` 三元组。
    """
    client = LLMClient(tier="test")
    client._load_env()
    client.api_key = get_str("DASHSCOPE_API_KEY")
    try:
        await asyncio.wait_for(
            client.complete_async("说'ok'", model=model_name, max_tokens=8),
            timeout=PROBE_TIMEOUT)
        return (model_name, True, "")
    except asyncio.TimeoutError:
        return (model_name, False, "超时")
    except Exception as exc:  # noqa: BLE001 - 探测结果就是错误本身
        return (model_name, False, f"{type(exc).__name__}: {exc}"[:90])
    finally:
        await client.close()


async def main():
    """探测全部候选模型。

    Returns:
        无。
    """
    parser = argparse.ArgumentParser()
    parser.add_argument("--resume", action="store_true",
                        help="跳过结果文件里已探测的模型")
    args = parser.parse_args()

    data = json.loads(PROBE_FILE.read_text(encoding="utf-8"))
    candidates = list(data["native_ok"]) + list(data["compat_only_ok"])

    results = {}
    if args.resume and RESULT_FILE.exists():
        results = json.loads(RESULT_FILE.read_text(encoding="utf-8"))
        candidates = [m for m in candidates if m not in results]
        print(f"续跑 —— 已有 {len(results)} 条结果，剩 {len(candidates)} 个待探测")

    print(f"共 {len(candidates)} 个候选模型\n")
    semaphore = asyncio.Semaphore(BATCH)

    async def guarded(name):
        """带并发上限的探测。

        Args:
            name: 模型名。

        Returns:
            无。
        """
        async with semaphore:
            model, ok, error = await probe(name)
            results[model] = {"ok": ok, "error": error}
            RESULT_FILE.write_text(
                json.dumps(results, ensure_ascii=False, indent=2),
                encoding="utf-8")
            flag = "OK " if ok else "ERR"
            print(f"  {flag} {model:34} {error}")

    await asyncio.gather(*[guarded(name) for name in candidates])

    usable = [m for m, r in results.items() if r["ok"]]
    print(f"\n✅ 可用 {len(usable)} / {len(results)}")
    print(f"❌ 不可用 {len(results) - len(usable)}")


if __name__ == "__main__":
    asyncio.run(main())
