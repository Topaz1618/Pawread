"""LLM 客户端的端点回退与档位降级测试。

**测什么**：
- `ModelPool.has_tier()` 判断档位存在且非空。
- `_is_quota_error()` 区分额度问题与网络问题。
- `_is_endpoint_unsupported()` 区分「该模型不支持原生端点」。
- `_next_tier()` 找到下一个可降的档位。
- `complete()` 撞额度错误时自动降档重试。
- `_post()` 原生端点报 `url error` 时改走兼容端点。
- `_extract_content()` 认得两个端点的响应结构。

**不调真实模型** —— 全部用假的 HTTP 响应。

运行：

```bash
python3 -m pytest tests/test_llm_fallback.py -v
```
"""

import json
import unittest
from unittest import mock

import httpx

from pathlib import Path

from pawread.llm import (COMPAT_ENDPOINT, LLMClient, LLMError, ModelPool,
                         NATIVE_ENDPOINT)


def make_client(tier="standard"):
    """造一个客户端。

    Args:
        tier: 档位名。

    Returns:
        LLMClient 实例。
    """
    client = LLMClient(tier=tier, api_key="test-key", exhausted_path="")
    return client


class ModelPoolConfigurationTest(unittest.TestCase):
    """已废弃模型不应出现在可选模型池。"""

    def test_depleted_model_is_removed(self):
        model_pool_path = Path(__file__).parents[1] / "data" / "model_pool.json"
        model_pool = json.loads(model_pool_path.read_text(encoding="utf-8"))
        configured_models = [
            model
            for tier in model_pool["tiers"].values()
            for model in tier.get("models", [])
        ]
        self.assertNotIn("qwen3.5-omni-plus-2026-03-15", configured_models)


class HasTierTest(unittest.TestCase):
    """`has_tier()`。"""

    def test_existing_tier(self):
        """存在的档位返回 True。"""
        pool = ModelPool(exhausted_path="")
        self.assertTrue(pool.has_tier("standard"))

    def test_missing_tier(self):
        """不存在的档位返回 False。"""
        pool = ModelPool(exhausted_path="")
        self.assertFalse(pool.has_tier("no-such-tier"))

    def test_empty_tier(self):
        """空档位返回 False —— 降过去也调不通。"""
        pool = ModelPool(exhausted_path="")
        pool._tiers["empty"] = []
        self.assertFalse(pool.has_tier("empty"))


class ErrorClassificationTest(unittest.TestCase):
    """错误分类。"""

    def test_quota_errors(self):
        """额度用尽的错误特征都能认出来。"""
        client = make_client()
        for message in ("403 Free quota exhausted",
                        "429 Too Many Requests",
                        "ExceedQuota"):
            self.assertTrue(client._is_quota_error(message), message)
        # 欠费不是「单模型额度用尽」—— 不触发换模型
        for message in ("insufficient balance", "arrearage",
                        "400 Access denied, please make sure your account "
                        "is in good standing. overdue-payment"):
            self.assertFalse(client._is_quota_error(message), message)
            self.assertTrue(client._is_account_unavailable(message), message)

    def test_account_payment_error_is_quota_but_not_retryable(self):
        """账户欠费错误可识别为额度类错误，但不应触发同账户换模型。"""
        client = make_client()
        message = ("400 Access denied, please make sure your account is in good standing. "
                   "overdue-payment")
        self.assertFalse(client._is_quota_error(message))
        self.assertTrue(client._is_account_unavailable(message))

    def test_network_error_is_not_quota(self):
        """网络错误不是额度问题 —— 重试多少次都没用。"""
        client = make_client()
        self.assertFalse(client._is_quota_error("网络错误：timed out"))
        self.assertFalse(client._is_quota_error("500 Internal Server Error"))

    def test_endpoint_unsupported(self):
        """「模型不支持该端点」能认出来。"""
        client = make_client()
        self.assertTrue(
            client._is_endpoint_unsupported("400 url error"))
        self.assertTrue(
            client._is_endpoint_unsupported("404 Model not exist"))

    def test_quota_is_not_endpoint_unsupported(self):
        """额度问题不是端点问题 —— 换端点也没用。"""
        client = make_client()
        self.assertFalse(
            client._is_endpoint_unsupported("403 Free quota exhausted"))


class NextTierTest(unittest.TestCase):
    """`_next_tier()`。"""

    def test_finds_next_tier(self):
        """从 test 降级能找到 standard。"""
        client = make_client(tier="test")
        self.assertEqual(client._next_tier(), "standard")

    def test_last_tier_has_none(self):
        """最贵的一档没有下一个。"""
        client = make_client(tier="max")
        self.assertIsNone(client._next_tier())

    def test_unknown_tier_has_none(self):
        """不在降级链里的档位没有下一个。"""
        client = make_client(tier="character")
        self.assertIsNone(client._next_tier())


class ExtractContentTest(unittest.TestCase):
    """`_extract_content()` 认得两个端点的响应结构。"""

    def test_native_shape(self):
        """原生端点结构。"""
        client = make_client()
        data = {"output": {"choices": [{"message": {"content": "正文"}}]}}
        self.assertEqual(client._extract_content(data), "正文")

    def test_compat_shape(self):
        """兼容端点结构。"""
        client = make_client()
        data = {"choices": [{"message": {"content": "正文"}}]}
        self.assertEqual(client._extract_content(data), "正文")

    def test_unknown_shape(self):
        """认不出的结构返回 None。"""
        client = make_client()
        self.assertIsNone(client._extract_content({"foo": "bar"}))
        self.assertIsNone(client._extract_content({"choices": []}))


class TierFallbackTest(unittest.TestCase):
    """`complete()` 撞额度错误时的换模型与降档。"""

    def test_switches_model_within_same_tier(self):
        """档内某个模型额度用尽 → 同档位换一个模型重试。

        **为什么不降档** —— 额度用尽的是档位里的**某一个模型**，
        不是整个档位。降档等于「为了躲开一个用尽的模型，
        跑去用更贵的档位」。

        实测（2026-12-07）：`standard` 档有 17 个可用模型，
        降档会一路退到 `max` 档（`qwen3.7-max` 也用尽），
        最终落在最贵的档位上且再也回不去。

        Args:
            无。

        Returns:
            无。
        """
        client = make_client(tier="test")
        calls = []

        def fake_post(payload):
            """第一次报额度错误，第二次成功。

            Args:
                payload: 请求体。

            Returns:
                响应体。
            """
            calls.append(payload["model"])
            if len(calls) == 1:
                raise LLMError("403 Free quota exhausted", status=403)
            return {"output": {"choices": [{"message": {"content": "换模型后的正文"}}]},
                    "usage": {"total_tokens": 10}}

        with mock.patch.object(client, "_post", new=fake_post):
            content, usage = client.complete("测试", max_tokens=50)

        self.assertEqual(content, "换模型后的正文")
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0], calls[1],
                            "额度用尽后应该换一个模型，不是重试同一个")
        self.assertEqual(client.tier, "test",
                         "同档位还有可用模型时不该降档")
        self.assertIn(calls[0], client.pool.exhausted_models(),
                      "撞额度错误的模型应该被标记为用尽")

    def test_falls_back_to_next_tier_when_tier_exhausted(self):
        """整个档位都额度用尽 → 降到下一个档位重试。

        Args:
            无。

        Returns:
            无。
        """
        client = make_client(tier="test")
        # 把 test 档所有模型都标记为额度用尽 —— 模拟整个档位都废了。
        for model in client.pool.models_for("test"):
            client.pool.mark_exhausted(model)

        calls = []

        def fake_post(payload):
            """第一次报额度错误，第二次成功。

            Args:
                payload: 请求体。

            Returns:
                响应体。
            """
            calls.append(payload["model"])
            if len(calls) == 1:
                raise LLMError("403 Free quota exhausted", status=403)
            return {"output": {"choices": [{"message": {"content": "降档后的正文"}}]},
                    "usage": {"total_tokens": 10}}

        with mock.patch.object(client, "_post", new=fake_post):
            content, usage = client.complete("测试", max_tokens=50)

        self.assertEqual(content, "降档后的正文")
        self.assertEqual(client.tier, "standard",
                         "整个档位都废了才降档")

    def test_no_fallback_when_disabled(self):
        """关掉降档时不重试。"""
        client = LLMClient(tier="test", api_key="k", fallback=False, exhausted_path="")
        calls = []

        def fake_post(payload):
            """总是报额度错误。

            Args:
                payload: 请求体。

            Returns:
                不会返回。
            """
            calls.append(payload)
            raise LLMError("403 Free quota exhausted", status=403)

        with mock.patch.object(client, "_post", new=fake_post):
            with self.assertRaises(LLMError):
                client.complete("测试", max_tokens=50)

        self.assertEqual(len(calls), 1)
        self.assertEqual(client.tier, "test")

    def test_network_error_does_not_fall_back(self):
        """网络错误不降档 —— 换档位也解决不了网络问题。"""
        client = make_client(tier="test")
        calls = []

        def fake_post(payload):
            """总是报网络错误。

            Args:
                payload: 请求体。

            Returns:
                不会返回。
            """
            calls.append(payload)
            raise LLMError("网络错误：timed out")

        with mock.patch.object(client, "_post", new=fake_post):
            with self.assertRaises(LLMError):
                client.complete("测试", max_tokens=50)

        self.assertEqual(len(calls), 1)


class ArrearsAndRetryLimitTest(unittest.TestCase):
    """欠费不换模型；单模型免费额度用尽最多切 3 次（共 4 个模型）。"""

    def test_arrears_does_not_switch_model(self):
        """欠费报错直接抛出，不切模型。"""
        client = make_client(tier="test")
        calls = []
        def fake_post(payload):
            calls.append(payload["model"])
            raise LLMError(
                "400 Access denied, please make sure your account is in "
                "good standing. overdue-payment", status=400)
        with mock.patch.object(client, "_post", new=fake_post):
            with self.assertRaises(LLMError):
                client.complete("测试", max_tokens=50)
        self.assertEqual(len(calls), 1)

    def test_model_quota_switches_at_most_three_times(self):
        """一直报单模型额度用尽时，最多试 4 个模型（首个 + 切 3 次）。"""
        client = make_client(tier="test")
        calls = []
        def fake_post(payload):
            calls.append(payload["model"])
            raise LLMError("403 Free quota exhausted", status=403)
        with mock.patch.object(client, "_post", new=fake_post):
            with self.assertRaises(LLMError):
                client.complete("测试", max_tokens=50)
        self.assertEqual(len(calls), 4, calls)
        self.assertEqual(len(set(calls)), 4, "每次切换必须是不同模型")


class EndpointFallbackTest(unittest.TestCase):
    """`_post()` 的端点回退。"""

    def test_native_url_error_goes_to_compat(self):
        """原生端点报 url error → 改走兼容端点。"""
        client = make_client()
        seen = {}

        def fake_native(payload):
            """原生端点报 url error。

            Args:
                payload: 请求体。

            Returns:
                不会返回。
            """
            raise LLMError("400 url error", status=400)

        def fake_compat(payload):
            """兼容端点返回成功。

            Args:
                payload: 请求体。

            Returns:
                响应体。
            """
            seen["payload"] = payload
            return {"choices": [{"message": {"content": "兼容端点的正文"}}]}

        with mock.patch.object(client, "_post_native", new=fake_native), \
                mock.patch.object(client, "_post_compat", new=fake_compat):
            data = client._post({"model": "qwen4-max",
                                 "input": {"messages": [{"role": "user",
                                                        "content": "你好"}]},
                                 "parameters": {"max_tokens": 100}})

        self.assertEqual(data["choices"][0]["message"]["content"],
                         "兼容端点的正文")
        self.assertIn("payload", seen)

    def test_native_other_error_raises(self):
        """原生端点报别的错 —— 不回退，直接抛。"""
        client = make_client()
        compat_calls = []

        def fake_native(payload):
            """原生端点报 403。

            Args:
                payload: 请求体。

            Returns:
                不会返回。
            """
            raise LLMError("403 Free quota exhausted", status=403)

        def fake_compat(payload):
            """兼容端点不应该被调用。

            Args:
                payload: 请求体。

            Returns:
                不会返回。
            """
            compat_calls.append(payload)
            return {}

        with mock.patch.object(client, "_post_native", new=fake_native), \
                mock.patch.object(client, "_post_compat", new=fake_compat):
            with self.assertRaises(LLMError):
                client._post({"model": "qwen-flash", "input": {},
                              "parameters": {}})

        self.assertEqual(compat_calls, [])

    def test_compat_payload_structure(self):
        """兼容端点的请求体结构与原生不同。

        **httpx 版本** —— 请求体在 `httpx` 里是 `json=` 参数，
        传输层自己编码成 JSON。这里用 `httpx.MockTransport`
        拦截请求，读它的 `content`。
        """
        client = make_client()
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            """记录请求并返回假响应。

            Args:
                request: httpx 请求对象。

            Returns:
                假响应。
            """
            seen["url"] = str(request.url)
            seen["body"] = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200, json={"choices": [{"message": {"content": "ok"}}]})

        # 换掉连接池的传输层 —— 请求根本不会真的发出去。
        client._sync_client = httpx.Client(transport=httpx.MockTransport(handler))

        payload = {
            "model": "qwen4-max",
            "input": {"messages": [{"role": "user", "content": "你好"}]},
            "parameters": {"result_format": "message", "max_tokens": 100,
                           "temperature": 0.3, "enable_search": True},
        }
        client._post_compat(payload)

        self.assertEqual(seen["url"], COMPAT_ENDPOINT)
        body = seen["body"]
        # 正文放在 messages，不在 input.messages。
        self.assertEqual(body["messages"], [{"role": "user", "content": "你好"}])
        self.assertNotIn("input", body)
        # 参数平铺在顶层。
        self.assertEqual(body["max_tokens"], 100)
        self.assertEqual(body["temperature"], 0.3)
        # enable_search 在兼容端点被静默忽略 —— 干脆不传。
        self.assertNotIn("enable_search", body)

    def test_native_endpoint_unchanged(self):
        """原生端点地址没变。"""
        self.assertTrue(NATIVE_ENDPOINT.endswith(
            "/api/v1/services/aigc/text-generation/generation"))
        self.assertTrue(COMPAT_ENDPOINT.endswith(
            "/compatible-mode/v1/chat/completions"))


if __name__ == "__main__":
    unittest.main()
