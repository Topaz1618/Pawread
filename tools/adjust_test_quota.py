"""测试阶段：调整单个用户的 token 余额与领取倒计时。

**只操作一个用户或一条领取凭证**，按 id 精确匹配，不做批量更新。

## 能做什么

| 目的 | 参数 |
|---|---|
| 查看余额 | `--user-id 10` |
| 设置余额 | `--user-id 10 --set-tokens 1000 --apply` |
| 增加余额 | `--user-id 10 --add-tokens 500 --apply` |
| 清空余额 | `--user-id 10 --clear-tokens --apply` |
| 查看领取状态 | `--claim-id <id>` |
| 领取状态改为已领取 | `--claim-id <id> --claim-state claimed --apply` |
| 改为未领取 | `--claim-id <id> --claim-state unclaimed --apply` |
| 改为已过期 | `--claim-id <id> --claim-state expired --apply` |
| 调整到期时间（秒） | `--claim-id <id> --expires-in 1200 --apply` |
| 调整额度 | `--claim-id <id> --token-amount 1000 --apply` |

不加 `--apply` 只显示当前值，不修改。

## 运行示例

```bash
python tools/adjust_test_quota.py --user-id 10
python tools/adjust_test_quota.py --user-id 10 --set-tokens 1000 --apply
python tools/adjust_test_quota.py --claim-id <claim_id> --expires-in 0 --apply
```

也可以直接走 HTTP 测试接口（服务以 `PAWREAD_TEST_MODE=1` 启动时）：

```bash
curl -s -X POST localhost:8000/api/test/grant-quota \
  -H 'Content-Type: application/json' -d '{"user_id":10,"user_tokens":1000}'
curl -s 'localhost:8000/api/test/quota-state?user_id=10'
curl -s -X POST localhost:8000/api/test/welcome-state \
  -H 'Content-Type: application/json' -d '{"claim_state":"expired"}'
```
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pawread.web.quota import quota_gate, user_key  # noqa: E402
from pawread.web.redis_client import get_redis  # noqa: E402
from pawread.web.welcome import CLAIM_KEY_PREFIX  # noqa: E402


def _print(title: str, value: Any) -> None:
    print(f"\n{title}")
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


async def adjust_tokens(args: argparse.Namespace) -> Dict[str, Any]:
    """查看或修改单个用户的余额。"""
    client = get_redis()
    key = user_key(args.user_id)
    before = await client.get(key)
    result: Dict[str, Any] = {"key": key, "before": before}
    if args.clear_tokens:
        result["deleted"] = await client.delete(key)
    elif args.set_tokens is not None:
        result["after"] = await quota_gate().set_user_tokens(args.user_id, args.set_tokens)
    elif args.add_tokens is not None:
        current = int(before or 0)
        result["after"] = await quota_gate().set_user_tokens(
            args.user_id, max(0, current + args.add_tokens))
    else:
        result["after"] = before
    return result


async def adjust_claim(args: argparse.Namespace) -> Dict[str, Any]:
    """查看或修改单条领取凭证。"""
    client = get_redis()
    key = CLAIM_KEY_PREFIX + args.claim_id
    before = await client.hgetall(key)
    result: Dict[str, Any] = {"key": key, "before": before}
    if not before:
        result["error"] = "claim not found"
        return result
    mapping: Dict[str, str] = {}
    if args.claim_state:
        state = args.claim_state
        mapping["status"] = "unclaimed" if state == "unclaimed" else "claimed"
        if state == "expired":
            mapping["expires_at"] = str(int(time.time()) - 1)
        result["claim_state"] = state
    if args.expires_in is not None:
        mapping["expires_at"] = str(int(time.time()) + args.expires_in)
    if args.token_amount is not None:
        mapping["token_amount"] = str(args.token_amount)
    if mapping:
        await client.hset(key, mapping=mapping)
    result["after"] = await client.hgetall(key)
    return result


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user-id", type=int, default=0)
    parser.add_argument("--set-tokens", type=int, default=None)
    parser.add_argument("--add-tokens", type=int, default=None)
    parser.add_argument("--clear-tokens", action="store_true")
    parser.add_argument("--claim-id", default="")
    parser.add_argument("--claim-state", default="",
                        choices=["", "claimed", "unclaimed", "expired"])
    parser.add_argument("--expires-in", type=int, default=None)
    parser.add_argument("--token-amount", type=int, default=None)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    if not args.user_id and not args.claim_id:
        parser.error("需要 --user-id 或 --claim-id")

    if not args.apply:
        client = get_redis()
        if args.user_id:
            _print("当前余额（只读）", {
                "key": user_key(args.user_id),
                "value": await client.get(user_key(args.user_id)),
            })
        if args.claim_id:
            _print("当前领取凭证（只读）", await client.hgetall(
                CLAIM_KEY_PREFIX + args.claim_id))
        print("\n预览模式：未修改任何数据。确认后加 --apply 执行。")
        return

    if args.user_id:
        _print("余额调整", await adjust_tokens(args))
    if args.claim_id:
        _print("领取凭证调整", await adjust_claim(args))


if __name__ == "__main__":
    asyncio.run(main())
