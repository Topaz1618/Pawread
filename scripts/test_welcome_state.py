#!/usr/bin/env python3
"""欢迎礼包、A/B 分组与 token 余额的联调脚本。

所有写操作只针对本机 Redis 与本地 HTTP 服务；MySQL 只做用户读取，
不会修改数据库行。脚本会打印每个键修改前后的值，并在需要时保存备份。

示例：

    /Users/Topaz/Projects/py311/bin/python scripts/test_welcome_state.py status
    /Users/Topaz/Projects/py311/bin/python scripts/test_welcome_state.py user --email hangyan166@gmail.com
    /Users/Topaz/Projects/py311/bin/python scripts/test_welcome_state.py set-claim --claim-id test-claim --claim-state expired
    /Users/Topaz/Projects/py311/bin/python scripts/test_welcome_state.py set-quota --user-id 10 --tokens 1000
    /Users/Topaz/Projects/py311/bin/python scripts/test_welcome_state.py verify --claim-id test-claim --user-id 10
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import redis
from tornado.web import create_signed_value

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pawread.env import load_env  # noqa: E402

load_env()

from pawread.web import auth, db, experiment, welcome as welcome_service  # noqa: E402
from pawread.web.quota import user_key  # noqa: E402
from pawread.web.redis_client import KEY_PREFIX, redis_url  # noqa: E402

DEFAULT_BASE_URL = "http://127.0.0.1:8026"
BACKUP_DIR = ROOT / "data" / "backups"
AB_KEY = experiment.ASSIGNMENTS_KEY
AB_COOKIE = experiment.VISITOR_COOKIE
CLAIM_COOKIE = welcome_service.CLAIM_COOKIE
VISITOR_COOKIE = experiment.VISITOR_COOKIE
SESSION_COOKIE = auth.SESSION_COOKIE


def client() -> redis.Redis:
    return redis.Redis.from_url(redis_url(), decode_responses=True)


def claim_key(claim_id: str) -> str:
    return welcome_service.claim_key(claim_id)


def quota_key(user_id: int) -> str:
    return user_key(user_id)


def timestamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def show(label: str, value: object) -> None:
    print(f"  {label}: {value}")


def dump_claim(connection: redis.Redis, claim_id: str) -> Dict[str, str]:
    return connection.hgetall(claim_key(claim_id))


def dump_ab(connection: redis.Redis, visitor_id: str) -> Optional[Dict[str, str]]:
    raw = connection.hget(AB_KEY, visitor_id)
    return experiment.parse_assignment(raw)


def backup(contents: Dict[str, Any], name: str) -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    path = BACKUP_DIR / f"{name}-{timestamp()}.json"
    path.write_text(json.dumps(contents, ensure_ascii=False, indent=2,
                               default=str), encoding="utf-8")
    return path


def signed_cookie(name: str, value: str) -> str:
    return create_signed_value(auth.cookie_secret(), name, value).decode()


def cookie_header(cookies: Dict[str, str]) -> str:
    return "; ".join(f"{name}={value}" for name, value in cookies.items())


def http_json(method: str, url: str, body: Optional[Dict[str, Any]] = None,
              cookies: Optional[Dict[str, str]] = None) -> tuple[int, Dict[str, Any]]:
    data = json.dumps(body or {}).encode() if method != "GET" else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if cookies:
        headers["Cookie"] = cookie_header(cookies)
    request = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=10) as response:
            status = response.status
            raw = response.read().decode("utf-8", "replace")
    except HTTPError as error:
        status = error.code
        raw = error.read().decode("utf-8", "replace")
    except URLError as error:
        return 0, {"error": str(error.reason)}
    try:
        parsed = json.loads(raw) if raw else {}
    except ValueError:
        parsed = {"raw": raw}
    return status, parsed


def print_http(label: str, status: int, payload: Dict[str, Any]) -> None:
    print(f"  {label}: HTTP {status} {json.dumps(payload, ensure_ascii=False, default=str)}")


def ensure_status(expected: bool, label: str) -> bool:
    print(f"  {'PASS' if expected else 'FAIL'}: {label}")
    return expected


def cmd_status(args: argparse.Namespace) -> int:
    connection = client()
    print(f"Redis: {redis_url()}")
    print(f"HTTP base: {args.base_url}")
    print("Welcome claim keys:")
    keys = sorted(connection.scan_iter("pawread:welcome:claim:*"))
    for key in keys:
        data = connection.hgetall(key)
        show(key, {
            "status": data.get("status"),
            "token_amount": data.get("token_amount"),
            "expires_at": data.get("expires_at"),
            "bound_user_id": data.get("bound_user_id") or "anonymous",
        })
    if not keys:
        print("  (none)")
    print("A/B assignments:")
    assignments = connection.hgetall(AB_KEY)
    for visitor_id, raw in assignments.items():
        show(visitor_id, experiment.parse_assignment(raw))
    if not assignments:
        print("  (none)")
    print("User quota keys:")
    for key in sorted(connection.scan_iter(f"{KEY_PREFIX}:quota:user:tokens:*")):
        show(key, connection.get(key))
    status, payload = http_json("GET", f"{args.base_url}/api/welcome/offer")
    print_http("GET /api/welcome/offer", status, payload)
    return 0


def resolve_user(args: argparse.Namespace) -> Optional[Dict[str, Any]]:
    if args.user_id:
        return asyncio.run(db.fetch_user_by_id(args.user_id))
    if args.email:
        return asyncio.run(db.fetch_user_by_email(args.email))
    return None


def cmd_user(args: argparse.Namespace) -> int:
    user = resolve_user(args)
    if not user:
        print("user not found")
        return 1
    print(f"MySQL pawread.user: {user}")
    connection = client()
    key = quota_key(int(user["id"]))
    show(key, connection.get(key))
    status, payload = http_json(
        "GET", f"{args.base_url}/api/test/quota-state?user_id={user['id']}")
    print_http(f"GET /api/test/quota-state?user_id={user['id']}", status, payload)
    return 0


def cmd_set_claim(args: argparse.Namespace) -> int:
    connection = client()
    key = claim_key(args.claim_id)
    before = dump_claim(connection, args.claim_id)
    show("before", before)
    path = backup({"key": key, "before": before}, "welcome-claim-before")
    show("backup", path)

    expires_at = args.expires_at
    if args.seconds_remaining is not None:
        expires_at = int(time.time()) + args.seconds_remaining
    if args.claim_state == "expired":
        expires_at = 1
    elif args.claim_state == "unclaimed" and expires_at is None:
        expires_at = 0
    elif expires_at is None:
        expires_at = int(time.time()) + args.usable_days * 86400

    mapping = {
        "status": "claimed" if args.claim_state in ("claimed", "expired") else "unclaimed",
        "claim_id": args.claim_id,
        "token_amount": str(args.token_amount),
        "created_at": str(int(time.time())),
        "expires_at": str(expires_at),
        "usable_days": str(args.usable_days),
        "bound_user_id": str(args.bound_user_id),
        "pending_action_json": "",
    }
    connection.hset(key, mapping=mapping)
    connection.expire(key, (args.usable_days + 1) * 86400)
    after = dump_claim(connection, args.claim_id)
    show("after", after)
    backup({"key": key, "before": before, "after": after}, "welcome-claim-after")

    cookies = {CLAIM_COOKIE: signed_cookie(CLAIM_COOKIE, args.claim_id)}
    status, payload = http_json("GET", f"{args.base_url}/api/welcome/state",
                                cookies=cookies)
    print_http("GET /api/welcome/state", status, payload)
    expected_state = "expired" if args.claim_state == "expired" else (
        "claimed" if args.claim_state == "claimed" else "unclaimed")
    return 0 if ensure_status(
        status == 200 and payload.get("claim_state") == expected_state,
        "claim state matches") else 1


def cmd_set_ab(args: argparse.Namespace) -> int:
    connection = client()
    visitor_id = args.visitor_id or experiment.new_visitor_id()
    before = dump_ab(connection, visitor_id)
    show("before", before)
    path = backup({"key": AB_KEY, "visitor_id": visitor_id, "before": before},
                  "ab-assignment-before")
    show("backup", path)
    assignment = {
        "countdown": args.countdown,
        "cta": args.cta,
        "login": args.login,
    }
    asyncio.run(experiment.set_assignment(visitor_id, assignment))
    after = dump_ab(connection, visitor_id)
    show("after", after)
    backup({"key": AB_KEY, "visitor_id": visitor_id, "before": before,
            "after": after}, "ab-assignment-after")
    cookies = {VISITOR_COOKIE: visitor_id}
    status, payload = http_json("POST", f"{args.base_url}/api/welcome/ab/assign",
                                body={}, cookies=cookies)
    print_http("POST /api/welcome/ab/assign", status, payload)
    return 0 if ensure_status(
        status == 200 and payload.get("assignment") == after,
        "A/B assignment matches") else 1


def cmd_set_quota(args: argparse.Namespace) -> int:
    user = resolve_user(args)
    if not user:
        print("user not found; use --user-id or --email")
        return 1
    user_id = int(user["id"])
    connection = client()
    key = quota_key(user_id)
    before = connection.get(key)
    show("before", before)
    path = backup({"key": key, "before": before}, "quota-user-before")
    show("backup", path)

    status, payload = http_json("POST", f"{args.base_url}/api/test/grant-quota",
                                body={"user_id": user_id,
                                      "user_tokens": args.tokens})
    print_http("POST /api/test/grant-quota", status, payload)
    after = connection.get(key)
    show("after", after)
    backup({"key": key, "before": before, "after": after}, "quota-user-after")

    cookies = {SESSION_COOKIE: signed_cookie(SESSION_COOKIE, str(user_id))}
    status, quota_payload = http_json("GET", f"{args.base_url}/api/quota",
                                      cookies=cookies)
    print_http("GET /api/quota", status, quota_payload)
    return 0 if ensure_status(
        status == 200 and quota_payload.get("user_tokens") == args.tokens,
        "quota matches") else 1


def cmd_verify(args: argparse.Namespace) -> int:
    user = resolve_user(args)
    passed = True
    print("HTTP verification:")

    status, offer = http_json("GET", f"{args.base_url}/api/welcome/offer")
    print_http("GET /api/welcome/offer", status, offer)
    passed &= ensure_status(status == 200 and offer.get("ok") is True,
                            "welcome offer")

    if args.claim_id:
        cookies = {CLAIM_COOKIE: signed_cookie(CLAIM_COOKIE, args.claim_id)}
        status, state = http_json("GET", f"{args.base_url}/api/welcome/state",
                                  cookies=cookies)
        print_http("GET /api/welcome/state", status, state)
        passed &= ensure_status(status == 200 and state.get("ok") is True,
                                "welcome state")
        if args.expected_state:
            passed &= ensure_status(
                state.get("claim_state") == args.expected_state,
                f"claim state is {args.expected_state}")

    if user:
        user_id = int(user["id"])
        cookies = {SESSION_COOKIE: signed_cookie(SESSION_COOKIE, str(user_id))}
        status, quota = http_json("GET", f"{args.base_url}/api/quota",
                                  cookies=cookies)
        print_http("GET /api/quota", status, quota)
        passed &= ensure_status(status == 200 and quota.get("ok") is True,
                                "quota endpoint")
        if args.expected_tokens is not None:
            passed &= ensure_status(
                quota.get("user_tokens") == args.expected_tokens,
                f"quota is {args.expected_tokens}")

    if args.visitor_id:
        cookies = {VISITOR_COOKIE: args.visitor_id}
        status, assign = http_json(
            "POST", f"{args.base_url}/api/welcome/ab/assign",
            body={}, cookies=cookies)
        print_http("POST /api/welcome/ab/assign", status, assign)
        passed &= ensure_status(status == 200 and assign.get("ok") is True,
                                "A/B assignment")
    return 0 if passed else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL,
                        help=f"本地服务地址，默认 {DEFAULT_BASE_URL}")
    sub = parser.add_subparsers(dest="action", required=True)

    sub.add_parser("status", help="列出 Redis 中的相关状态和接口返回")

    user_parser = sub.add_parser("user", help="按 id 或邮箱读取用户并查看 Redis 配额")
    user_target = user_parser.add_mutually_exclusive_group(required=True)
    user_target.add_argument("--user-id", type=int)
    user_target.add_argument("--email")

    claim_parser = sub.add_parser("set-claim", help="设置匿名领取状态")
    claim_parser.add_argument("--claim-id", required=True)
    claim_parser.add_argument("--claim-state", choices=("unclaimed", "claimed", "expired"),
                              default="claimed")
    claim_parser.add_argument("--token-amount", type=int, default=1000)
    claim_parser.add_argument("--usable-days", type=int, default=7)
    claim_parser.add_argument("--bound-user-id", type=int, default=0)
    claim_parser.add_argument("--expires-at", type=int, default=None)
    claim_parser.add_argument("--seconds-remaining", type=int, default=None)

    ab_parser = sub.add_parser("set-ab", help="设置访客 A/B 分组")
    ab_parser.add_argument("--visitor-id", default="")
    ab_parser.add_argument("--countdown", choices=("A", "B"), default="B")
    ab_parser.add_argument("--cta", choices=("A", "B"), default="B")
    ab_parser.add_argument("--login", choices=("A", "B"), default="B")

    quota_parser = sub.add_parser("set-quota", help="通过 HTTP 设置指定用户 token 余额")
    quota_target = quota_parser.add_mutually_exclusive_group(required=True)
    quota_target.add_argument("--user-id", type=int)
    quota_target.add_argument("--email")
    quota_parser.add_argument("--tokens", type=int, required=True)

    verify_parser = sub.add_parser("verify", help="只发送 HTTP 请求校验状态")
    verify_target = verify_parser.add_mutually_exclusive_group()
    verify_target.add_argument("--user-id", type=int)
    verify_target.add_argument("--email")
    verify_parser.add_argument("--claim-id")
    verify_parser.add_argument("--expected-state",
                               choices=("unclaimed", "claimed", "expired"))
    verify_parser.add_argument("--visitor-id")
    verify_parser.add_argument("--expected-tokens", type=int)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    handlers = {
        "status": cmd_status,
        "user": cmd_user,
        "set-claim": cmd_set_claim,
        "set-ab": cmd_set_ab,
        "set-quota": cmd_set_quota,
        "verify": cmd_verify,
    }
    return handlers[args.action](args)


if __name__ == "__main__":
    raise SystemExit(main())
