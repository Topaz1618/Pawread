"""欢迎礼包功能实测：A/B 分组、领取状态、token 配额、/design/token 登录态。

只使用本地测试库 pawread_test；Redis 只读写自己创建的 visitor 键和
目标用户（hangyan166@gmail.com）的配额键，结束后逐条删除。
不做 FLUSHDB/FLUSHALL，不做批量删除或批量 UPDATE。
"""

from __future__ import annotations

import json
import os
import unittest

from tornado.testing import AsyncHTTPTestCase

from pawread.web import app as web_app
from pawread.web import experiment
from pawread.web import welcome as welcome_service
from pawread.web.quota import quota_gate, user_key
from pawread.web.redis_client import close_redis, get_redis

TARGET_USER_ID = 10  # hangyan166@gmail.com


class RedisLoopMixin:
    def get_app(self):
        self.io_loop.run_sync(close_redis)
        return web_app.make_app()


class WelcomeVerificationTest(RedisLoopMixin, AsyncHTTPTestCase):

    def setUp(self):
        super().setUp()
        self._saved_test_mode = os.environ.get("PAWREAD_TEST_MODE")
        os.environ["PAWREAD_TEST_MODE"] = "1"

    def tearDown(self):
        # 环境变量是进程级的，不还原会污染后面的测试。
        if self._saved_test_mode is None:
            os.environ.pop("PAWREAD_TEST_MODE", None)
        else:
            os.environ["PAWREAD_TEST_MODE"] = self._saved_test_mode
        super().tearDown()

    def _json(self, response):
        return json.loads(response.body)

    def _post(self, path, payload, cookie=""):
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        return self.fetch(path, method="POST", body=json.dumps(payload),
                          headers=headers)

    # ---------------------------------------------------------- A/B 分组

    def test_ab_same_visitor_stays_same_and_others_differ(self):
        """同一访客固定；不同访客能分到不同方案。"""
        async def run():
            client = get_redis()
            same = "verify-http-same-visitor"
            first = await experiment.ensure_assignment(same)
            repeats = [await experiment.ensure_assignment(same)
                       for _ in range(3)]
            self.assertTrue(all(r == first for r in repeats))

            others = [f"verify-http-other-{i}" for i in range(20)]
            combos = set()
            for visitor in others:
                a = await experiment.ensure_assignment(visitor)
                combos.add(json.dumps(a, sort_keys=True))
            self.assertGreater(len(combos), 1)
            await client.hdel(experiment.ASSIGNMENTS_KEY, same, *others)
        self.io_loop.run_sync(run)

    def test_ab_manual_set_and_reset(self):
        """手动设 B → 读回 B；重置 → 分组行被删。"""
        page = self.fetch("/design/token")
        self.assertEqual(page.code, 200)
        visitor_cookie = ""
        for header in page.headers.get_list("Set-Cookie"):
            if header.startswith(experiment.VISITOR_COOKIE + "="):
                visitor_cookie = header.split(";")[0]

        assignment_b = {f: "B" for f in experiment.EXPERIMENT_FIELDS}
        resp = self._post("/api/test/ab-assignment",
                          {"assignment": assignment_b})
        self.assertEqual(resp.code, 200)
        data = self._json(resp)
        self.assertEqual(data["assignment"], assignment_b)

        visitor_id = data["visitor_id"]
        async def read_back():
            return await experiment.read_assignment(visitor_id)
        self.assertEqual(self.io_loop.run_sync(read_back), assignment_b)

        reset = self._post("/api/test/ab-assignment/reset",
                           {"visitor_id": visitor_id})
        self.assertEqual(reset.code, 200)
        self.assertTrue(self._json(reset)["deleted"])
        self.assertEqual(self.io_loop.run_sync(read_back),
                         experiment.default_assignment())

    # ------------------------------------------------------ 领取状态 / token

    def test_welcome_state_set_then_read_over_http(self):
        """后端改领取状态后，HTTP 再读能拿到变动。"""
        claim = self._post("/api/welcome/claim", {})
        self.assertEqual(claim.code, 200)
        cookie = claim.headers["Set-Cookie"].split(";")[0]

        future = 4_000_000_000
        set_resp = self._post(
            "/api/test/welcome-state",
            {"claim_state": "claimed", "expires_at": future,
             "token_amount": 1234}, cookie=cookie)
        self.assertEqual(set_resp.code, 200)
        set_data = self._json(set_resp)
        self.assertEqual(set_data["claim_state"], "claimed")
        self.assertEqual(set_data["expires_at"], future)
        self.assertEqual(set_data["token_amount"], 1234)

        state = self.fetch("/api/welcome/state", headers={"Cookie": cookie})
        self.assertEqual(state.code, 200)
        state_data = self._json(state)
        self.assertEqual(state_data["claim_state"], "claimed")
        self.assertEqual(state_data["expires_at"], future)

    def test_welcome_state_expired_is_rejected_on_claim(self):
        """过期状态下领取不再发放。"""
        claim = self._post("/api/welcome/claim", {})
        cookie = claim.headers["Set-Cookie"].split(";")[0]
        past = 1_000_000_000
        self._post("/api/test/welcome-state",
                   {"claim_state": "expired", "expires_at": past},
                   cookie=cookie)
        again = self._post("/api/welcome/claim", {}, cookie=cookie)
        data = self._json(again)
        self.assertFalse(data.get("ok", False) and
                         data.get("claimed_now", False))

    def test_quota_state_roundtrip_for_target_user(self):
        """设置目标用户余额后读回；结束后按原值逐条恢复。"""
        original = self.io_loop.run_sync(
            lambda: quota_gate().remaining(TARGET_USER_ID))
        original_tokens = int(original.get("user_tokens", 0))
        try:
            before = self.fetch(
                f"/api/test/quota-state?user_id={TARGET_USER_ID}")
            self.assertEqual(before.code, 200)
            grant = self._post("/api/test/grant-quota",
                               {"user_id": TARGET_USER_ID,
                                "user_tokens": 4321})
            self.assertEqual(grant.code, 200)
            self.assertEqual(self._json(grant)["user_tokens"], 4321)
            after = self.fetch(
                f"/api/test/quota-state?user_id={TARGET_USER_ID}")
            self.assertEqual(int(self._json(after)["user_tokens"]), 4321)
        finally:
            self.io_loop.run_sync(
                lambda: quota_gate().set_user_tokens(
                    TARGET_USER_ID, original_tokens))

    # ------------------------------------------------------- /design/token

    def test_design_page_renders_auth_payload_slot(self):
        """/design/token 正常返回，并带上注入用的脚本位置。"""
        page = self.fetch("/design/token")
        self.assertEqual(page.code, 200)
        body = page.body.decode("utf-8")
        self.assertIn("PawreadDesignCountdown", body)


if __name__ == "__main__":
    unittest.main()
