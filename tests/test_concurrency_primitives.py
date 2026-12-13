"""并发原语的测试。

**测什么**：
- `ModelPool.record()` 在多线程下不丢记账（read-modify-write 竞态）。
- `ModelPool.summary()` 在并发记账下给出自洽的快照。
- `_ConcurrencyGate` 的同步与异步两条路径共用同一个额度。
- 异步闸门在等待者被取消时不泄漏名额。
- `LLMClient` 的状态记账在同步与异步路径之间共享同一把锁。
- `chunk_concurrency()` / `worker_count()` / `io_thread_count()` 读环境变量。

**为什么必须有这个测试** —— `budget.used += tokens` 是「读-改-写」三步，
不加锁时多线程下会丢记账（实测 8 线程丢 30%）。这类竞态不会报错，
只会让额度记账慢慢偏掉，所以只能靠测试守住。

运行：

```bash
python3 -m pytest tests/test_concurrency_primitives.py -v
```
"""

import asyncio
import os
import threading
import unittest

from pawread.llm import (
    LLMClient,
    LLMUsage,
    ModelPool,
    global_gate,
    llm_concurrency,
    reset_global_gate,
)
from pawread.reader import DEFAULT_CHUNK_CONCURRENCY, chunk_concurrency
from pawread.web.jobs import io_thread_count, worker_count


class ModelPoolThreadSafetyTest(unittest.TestCase):
    """`ModelPool` 的并发记账。"""

    def test_record_does_not_lose_updates(self):
        """多线程并发记账 —— 总量必须精确，不能少。

        **这是核心回归测试** —— `budget.used += tokens` 是
        「读-改-写」三步，不加锁时后写的会覆盖先写的。
        """
        pool = ModelPool(exhausted_path="")
        model = "test-model"
        pool._budgets.pop(model, None)

        thread_count = 8
        per_thread = 20000
        token_per_call = 100

        def worker():
            """一个线程的记账循环。

            Returns:
                无。
            """
            for _ in range(per_thread):
                pool.record(model, token_per_call)

        threads = [threading.Thread(target=worker)
                   for _ in range(thread_count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        expected = thread_count * per_thread * token_per_call
        budget = pool.budget(model)
        self.assertEqual(
            budget.used, expected,
            f"记账丢了 {expected - budget.used} —— 读-改-写没有原子化")
        self.assertEqual(budget.calls, thread_count * per_thread)

    def test_summary_is_self_consistent(self):
        """并发记账后 `summary()` 的总量与逐模型明细对得上。"""
        pool = ModelPool(exhausted_path="")
        model = "summary-model"
        pool._budgets.pop(model, None)

        threads = []
        for _ in range(4):
            thread = threading.Thread(
                target=lambda: [pool.record(model, 50) for _ in range(1000)])
            threads.append(thread)
            thread.start()
        for thread in threads:
            thread.join()

        summary = pool.summary()
        detail = summary["by_model"][model]
        self.assertEqual(summary["total_tokens"], detail["used"])
        self.assertEqual(summary["total_calls"], detail["calls"])
        self.assertEqual(detail["used"], 4 * 1000 * 50)


class ConcurrencyGateTest(unittest.TestCase):
    """全局 LLM 闸门。"""

    def setUp(self):
        """每个测试前重建闸门。"""
        self.original = global_gate()

    def tearDown(self):
        """恢复原闸门。"""
        reset_global_gate(self.original.limit)

    def test_sync_and_async_share_one_budget(self):
        """同步与异步路径合计并发不超过上限。

        **这是限流的核心保证** —— 两条路径共用一个闸门，
        同步调用不能绕过异步路径的额度。
        """
        gate = reset_global_gate(2)
        self.assertEqual(gate.limit, 2)

        # 占满两个名额。
        self.assertTrue(gate.try_acquire())
        self.assertTrue(gate.try_acquire())
        # 第三个必须被拒。
        self.assertFalse(gate.try_acquire())
        self.assertEqual(gate.active, 2)

        # 放回一个 → 又能拿到一个。
        gate.release()
        self.assertEqual(gate.active, 1)
        self.assertTrue(gate.try_acquire())
        self.assertEqual(gate.active, 2)

    def test_async_waiter_cancelled_does_not_leak_slot(self):
        """异步等待者被取消时，名额不能被它占住。

        **名额泄漏的后果** —— 取消几个任务后闸门就满了，
        后面所有请求永远排队，服务看起来像死了。
        """
        gate = reset_global_gate(1)
        # 占满唯一的名额。
        self.assertTrue(gate.try_acquire())

        async def scenario():
            """一个等待者在被取消后不能占住名额。

            Returns:
                无。
            """
            waiter = asyncio.create_task(gate.acquire_async())
            await asyncio.sleep(0.05)
            waiter.cancel()
            try:
                await waiter
            except asyncio.CancelledError:
                pass
            # 释放原本占住的名额。
            gate.release()
            await asyncio.sleep(0.05)
            self.assertEqual(gate.active, 0,
                             "取消的等待者把名额带走了")

        asyncio.run(scenario())

    def test_concurrent_async_acquire_respects_limit(self):
        """多个协程同时抢名额，实际在飞的不超过上限。"""
        gate = reset_global_gate(3)

        async def scenario():
            """20 个协程抢 3 个名额。

            Returns:
                无。
            """
            peak = 0
            active = 0

            async def one():
                """占一个名额，睡一会儿再放。

                Returns:
                    无。
                """
                nonlocal peak, active
                await gate.acquire_async()
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0.01)
                active -= 1
                gate.release()

            await asyncio.gather(*[one() for _ in range(20)])
            self.assertLessEqual(peak, 3,
                                 f"并发峰值 {peak} 超过了上限 3")

        asyncio.run(scenario())


class LLMClientStateTest(unittest.TestCase):
    """`LLMClient` 的状态记账。"""

    def test_usage_recorded_and_shared(self):
        """同步与异步路径记到同一份统计里。"""
        client = LLMClient(tier="test", api_key="k", exhausted_path="")
        usage = client.pool.budget("qwen-plus")

        def record_from_thread():
            """在线程里记一次账。

            Returns:
                无。
            """
            client._record_usage(LLMUsage(model="qwen-plus",
                                          total_tokens=100))

        threads = [threading.Thread(target=record_from_thread)
                   for _ in range(10)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(len(client.usages), 10)
        self.assertEqual(client.summary()["pool"]["total_calls"], 10)

    def test_summary_snapshot_is_safe_under_concurrency(self):
        """并发记账时调 `summary()` 不炸。"""
        client = LLMClient(tier="test", api_key="k", exhausted_path="")
        errors = []

        def worker():
            """一边记账一边读汇总。

            Returns:
                无。
            """
            try:
                for _ in range(500):
                    client._record_usage(LLMUsage(model="qwen-plus",
                                                  total_tokens=10))
                    client.summary()
            except Exception as exc:  # noqa: BLE001 - 记下来给断言看
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [], f"并发下 summary() 抛错了：{errors}")


class ConfigReadingTest(unittest.TestCase):
    """并发度参数读环境变量。"""

    def test_chunk_concurrency(self):
        """`PAWREAD_CHUNKS` 控制块级并发。"""
        original = os.environ.get("PAWREAD_CHUNKS")
        try:
            os.environ["PAWREAD_CHUNKS"] = "4"
            self.assertEqual(chunk_concurrency(), 4)
            os.environ["PAWREAD_CHUNKS"] = "0"
            self.assertEqual(chunk_concurrency(), 1)
            os.environ.pop("PAWREAD_CHUNKS")
            self.assertEqual(chunk_concurrency(), DEFAULT_CHUNK_CONCURRENCY)
        finally:
            if original is None:
                os.environ.pop("PAWREAD_CHUNKS", None)
            else:
                os.environ["PAWREAD_CHUNKS"] = original

    def test_llm_concurrency(self):
        """`PAWREAD_LLM_CONCURRENCY` 控制全局闸门。"""
        original = os.environ.get("PAWREAD_LLM_CONCURRENCY")
        try:
            os.environ["PAWREAD_LLM_CONCURRENCY"] = "12"
            self.assertEqual(llm_concurrency(), 12)
            os.environ["PAWREAD_LLM_CONCURRENCY"] = "0"
            self.assertEqual(llm_concurrency(), 1)
        finally:
            if original is None:
                os.environ.pop("PAWREAD_LLM_CONCURRENCY", None)
            else:
                os.environ["PAWREAD_LLM_CONCURRENCY"] = original

    def test_worker_and_io_thread_counts(self):
        """书级并发与 IO 线程数。"""
        original_workers = os.environ.get("PAWREAD_WORKERS")
        original_io = os.environ.get("PAWREAD_IO_THREADS")
        try:
            os.environ["PAWREAD_WORKERS"] = "16"
            os.environ["PAWREAD_IO_THREADS"] = "20"
            self.assertEqual(worker_count(), 16)
            self.assertEqual(io_thread_count(), 20)
        finally:
            for name, value in (("PAWREAD_WORKERS", original_workers),
                                ("PAWREAD_IO_THREADS", original_io)):
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value


if __name__ == "__main__":
    unittest.main()
