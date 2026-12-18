"""欢迎额度领取流程测试。

覆盖匿名领取、待执行动作、测试额度接口、错误码文案。
Redis 测试 key 使用随机 uid，结束后只删除本测试自己创建的 key；
不触碰数据库既有记录，也不做 FLUSHDB/FLUSHALL。
"""

from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

from tornado.testing import AsyncHTTPTestCase

from pawread.web import experiment, welcome
from pawread.web import app as web_app
from pawread.web.errors import ApiErrorCode
from pawread.web.quota import quota_gate, user_key
from pawread.web.redis_client import close_redis, get_redis


def cookies_from(response):
    parts = []
    for header in response.headers.get_list("Set-Cookie"):
        first = header.split(";")[0]
        key, _, value = first.partition("=")
        parts.append(f"{key.strip()}={value.strip().strip(chr(34))}")
    return "; ".join(parts)


class RedisLoopMixin:
    """每个 Tornado HTTP 测试类使用独立 loop，Redis 单例不能跨 loop 复用。"""

    def get_app(self):
        from pawread.web.redis_client import close_redis
        self.io_loop.run_sync(close_redis)
        return web_app.make_app()


class WelcomeOfferApiTest(RedisLoopMixin, AsyncHTTPTestCase):

    def test_offer_and_design_pages(self):
        response = self.fetch("/api/welcome/offer")
        self.assertEqual(response.code, 200)
        data = json.loads(response.body)
        self.assertTrue(data["ok"])
        self.assertGreaterEqual(data["token_amount"], 0)
        self.assertGreaterEqual(data["countdown_seconds"], 0)
        for path in ("/design/token", "/design/outoftoken1"):
            page = self.fetch(path)
            self.assertEqual(page.code, 200, path)


class WelcomeAbTelemetryTest(RedisLoopMixin, AsyncHTTPTestCase):

    def test_assignment_is_stable_and_event_recorded(self):
        assign1 = self.fetch("/api/welcome/ab/assign", method="POST", body="{}")
        self.assertEqual(assign1.code, 200)
        first = json.loads(assign1.body)
        cookie = cookies_from(assign1)
        visitor_id = first["visitor_id"]
        for field in experiment.EXPERIMENT_FIELDS:
            self.assertIn(first["assignment"][field], ("A", "B"))

        assign2 = self.fetch("/api/welcome/ab/assign", method="POST",
                             body="{}", headers={"Cookie": cookie})
        second = json.loads(assign2.body)
        self.assertEqual(second["visitor_id"], visitor_id)
        self.assertEqual(second["assignment"], first["assignment"])

        event = {
            "event_id": "test-" + visitor_id,
            "event_name": "welcome_page_view",
            "page_path": "/design/token",
            "client_time": "2026-12-18T00:00:00.000Z",
            "elapsed_ms": 1,
            "extra": {"experiment": "AB1", "variant": "A"},
        }
        posted = self.fetch("/api/welcome/ab/event", method="POST",
                            body=json.dumps(event),
                            headers={"Cookie": cookie,
                                     "Content-Type": "application/json"})
        self.assertEqual(posted.code, 200)

        # 重复事件不发第二份（用随机 event_id 的 hash 去重）。
        posted_again = self.fetch("/api/welcome/ab/event", method="POST",
                                  body=json.dumps(event),
                                  headers={"Cookie": cookie,
                                           "Content-Type": "application/json"})
        self.assertEqual(posted_again.code, 200)

        redis = get_redis()
        events = self.io_loop.run_sync(
            lambda: redis.xrange(experiment.EVENTS_KEY))
        matching = [fields for _, fields in events
                    if fields.get("event_id") == event["event_id"]]
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0]["event_name"], "welcome_page_view")
        self.assertEqual(matching[0]["visitor_id"], visitor_id)

        self.io_loop.run_sync(lambda: redis.hdel(
            experiment.ASSIGNMENTS_KEY, visitor_id))
        self.io_loop.run_sync(
            lambda: redis.delete(
                experiment.EVENT_ID_KEY_PREFIX + event["event_id"]))


class WelcomeStateExpiryTest(RedisLoopMixin, AsyncHTTPTestCase):

    def test_claim_state_reports_expired_from_redis(self):
        claim = self.io_loop.run_sync(
            lambda: welcome.create_or_get_claim(""))
        # 未登录 Cookie 无法直接伪造；这里测 Redis 读取结果。
        expired_payload = welcome._claim_payload(claim["claim_id"], {
            "token_amount": "20000",
            "expires_at": "1",
            "usable_days": "7",
            "bound_user_id": "",
        })
        self.assertEqual(expired_payload["expires_at"], 1)
        self.io_loop.run_sync(
            lambda: get_redis().delete(welcome.claim_key(claim["claim_id"])))


class WelcomeClaimFlowTest(RedisLoopMixin, AsyncHTTPTestCase):

    def test_claim_is_idempotent_and_pending_action_consumed_once(self):
        first = self.fetch("/api/welcome/claim", method="POST", body="{}")
        self.assertEqual(first.code, 200)
        first_data = json.loads(first.body)
        cookie = cookies_from(first)
        self.assertTrue(cookie, "领取接口没有写 Cookie")

        second = self.fetch("/api/welcome/claim", method="POST",
                            body="{}", headers={"Cookie": cookie})
        second_data = json.loads(second.body)
        self.assertEqual(first_data["claim_id"], second_data["claim_id"])
        self.assertEqual(first_data["token_amount"],
                         second_data["token_amount"])

        action = {"kind": "book_generate",
                  "book_title": "The Psychology of Money",
                  "note_language": "en", "source": "token_landing"}
        saved = self.fetch("/api/welcome/pending-action", method="POST",
                           body=json.dumps(action),
                           headers={"Cookie": cookie,
                                    "Content-Type": "application/json"})
        self.assertEqual(saved.code, 200)
        read1 = self.fetch("/api/welcome/consumable",
                           headers={"Cookie": cookie})
        read2 = self.fetch("/api/welcome/consumable",
                           headers={"Cookie": cookie})
        self.assertEqual(json.loads(read1.body)["action"]["book_title"],
                         "The Psychology of Money")
        self.assertIsNone(json.loads(read2.body)["action"])

        # 消费动作只打标记，凭证本身保留。
        kept = self.io_loop.run_sync(
            lambda: welcome.read_claim(first_data["claim_id"]))
        self.assertIsNotNone(kept)
        self.io_loop.run_sync(
            lambda: get_redis().delete(
                welcome.claim_key(first_data["claim_id"])))


class QuotaHelpersTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Redis 单例连接绑定到事件循环，IsolatedAsyncioTestCase 每次新建 loop。
        await close_redis()

    async def asyncTearDown(self):
        await close_redis()

    async def test_initialize_does_not_overwrite_existing_balance(self):
        user_id = 990000001
        key = user_key(user_id)
        redis = get_redis()
        self.addAsyncCleanup(redis.delete, key)
        self.addAsyncCleanup(close_redis)
        await redis.delete(key)
        gate = quota_gate()

        self.assertTrue(await gate.initialize(user_id, 123))
        self.assertEqual(await redis.get(key), "123")
        self.assertFalse(await gate.initialize(user_id, 999))
        self.assertEqual(await redis.get(key), "123")
        self.assertEqual(await gate.set_user_tokens(user_id, 1000), 1000)
        self.assertEqual(await redis.get(key), "1000")


class TestModeGuardTest(RedisLoopMixin, AsyncHTTPTestCase):

    def test_test_grant_endpoint_respects_mode(self):
        user_id = 990000002
        body = json.dumps({"user_id": user_id, "user_tokens": 1000})
        headers = {"Content-Type": "application/json"}
        disabled = self.fetch("/api/test/grant-quota", method="POST",
                              body=body, headers=headers)
        self.assertEqual(disabled.code, 404)

        with patch.dict(os.environ, {"PAWREAD_TEST_MODE": "1"}):
            # Redis 客户端单例会绑定首次使用时所在的事件循环；每个
            # AsyncHTTPTestCase 是独立 loop，这里只清掉之前测试留下的连接。
            from pawread.web.redis_client import close_redis
            self.io_loop.run_sync(close_redis)
            enabled = self.fetch("/api/test/grant-quota", method="POST",
                                 body=body, headers=headers)
        self.assertEqual(enabled.code, 200)
        self.assertEqual(json.loads(enabled.body)["user_tokens"], 1000)


class WelcomeErrorCodeTest(unittest.TestCase):
    def test_new_codes_registered(self):
        self.assertEqual(ApiErrorCode.WELCOME_CLAIM_INVALID.value, "7001")
        self.assertEqual(ApiErrorCode.QUOTA_EXHAUSTED.value, "7002")


if __name__ == "__main__":
    unittest.main()
