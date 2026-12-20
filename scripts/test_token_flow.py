#!/usr/bin/env python3
"""快速切换欢迎礼包与 token 的测试状态。

只操作本机 Redis，不修改数据库；每个命令都打印修改前后的值。
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import redis

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pawread.web.redis_client import KEY_PREFIX, redis_url  # noqa: E402


def client() -> redis.Redis:
    return redis.Redis.from_url(redis_url(), decode_responses=True)


def quota_key(user_id: int) -> str:
    return f"{KEY_PREFIX}:quota:user:tokens:{user_id}"


def claim_key(claim_id: str) -> str:
    return f"pawread:welcome:claim:{claim_id}"


def show(label: str, value: object) -> None:
    print(f"  {label}: {value}")


def list_claims(connection: redis.Redis) -> None:
    found = False
    for key in sorted(connection.scan_iter("pawread:welcome:claim:*")):
        found = True
        data = connection.hgetall(key)
        bound = data.get("bound_user_id") or ""
        show(key, {
            "status": data.get("status"),
            "bound_user_id": bound or "anonymous",
            "token_amount": data.get("token_amount"),
            "expires_at": data.get("expires_at"),
            "pending": data.get("pending_action_json") or "",
        })
    if not found:
        print("  未找到任何 welcome claim。")


def expire_anonymous(connection: redis.Redis, claim_id: str, all_anonymous: bool) -> None:
    keys = []
    if claim_id:
        keys.append(claim_key(claim_id))
    elif all_anonymous:
        keys = [
            key for key in sorted(connection.scan_iter("pawread:welcome:claim:*"))
            if not (connection.hget(key, "bound_user_id") or "0").strip("0")
        ]
    else:
        keys = [
            key for key in sorted(connection.scan_iter("pawread:welcome:claim:*"))
            if not (connection.hget(key, "bound_user_id") or "0").strip("0")
            and int(connection.hget(key, "expires_at") or 0) > int(time.time())
        ]
        keys = keys[:1]
    for key in keys:
        bound = connection.hget(key, "bound_user_id") or ""
        if bound and bound != "0":
            show("skipped (bound user)", key)
            continue
        show("before", connection.hgetall(key))
        connection.hset(key, "expires_at", "1")
        show("after", connection.hgetall(key))


def set_claim(connection: redis.Redis, args: argparse.Namespace, expired: bool) -> None:
    key = claim_key(args.claim_id)
    expires_at = 1 if expired else int(time.time()) + args.days * 86400
    mapping = {
        "status": "claimed",
        "claim_id": args.claim_id,
        "token_amount": str(args.tokens),
        "created_at": str(int(time.time())),
        "expires_at": str(expires_at),
        "usable_days": str(args.days),
        "bound_user_id": "",
        "pending_action_json": "",
    }
    show("before", connection.hgetall(key))
    connection.hset(key, mapping=mapping)
    connection.expire(key, (args.days + 1) * 86400)
    show("after", connection.hgetall(key))


def set_user_tokens(connection: redis.Redis, user_id: int, tokens: int | None) -> None:
    key = quota_key(user_id)
    show("before", connection.get(key))
    if tokens is None:
        connection.delete(key)
        show("after", "key removed")
    else:
        connection.set(key, str(max(0, tokens)))
        show("after", connection.get(key))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)

    sub.add_parser("list", help="列出所有 claim 与用户 token 键")

    expire_parser = sub.add_parser("expire-anonymous", help="只让未登录 claim 过期")
    expire_parser.add_argument("--claim-id", default="", help="指定 claim id")
    expire_parser.add_argument("--all", action="store_true", help="改所有未登录 claim")

    claim_parser = sub.add_parser("set-claim", help="创建或重置未登录 claim")
    claim_parser.add_argument("--claim-id", default="test-anonymous-claim")
    claim_parser.add_argument("--tokens", type=int, default=1000)
    claim_parser.add_argument("--days", type=int, default=7)
    claim_parser.add_argument("--expired", action="store_true")

    quota_parser = sub.add_parser("set-user-tokens", help="设置用户 token 余额")
    quota_parser.add_argument("--user-id", type=int, required=True)
    quota_parser.add_argument("--tokens", type=int, default=0)
    quota_parser.add_argument("--delete", action="store_true", help="删除余额键，让默认值生效")

    args = parser.parse_args()
    connection = client()
    print(f"Redis: {redis_url()}")
    if args.action == "list":
        list_claims(connection)
        for key in sorted(connection.scan_iter(f"{KEY_PREFIX}:quota:user:tokens:*")):
            show(key, connection.get(key))
    elif args.action == "expire-anonymous":
        expire_anonymous(connection, args.claim_id, args.all)
    elif args.action == "set-claim":
        set_claim(connection, args, args.expired)
    elif args.action == "set-user-tokens":
        set_user_tokens(connection, args.user_id, None if args.delete else args.tokens)


if __name__ == "__main__":
    main()
