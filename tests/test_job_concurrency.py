"""任务并发处理的测试。

**测什么**：
- `PAWREAD_WORKERS` 决定开几个 worker 协程
- 多个 worker 从同一个队列取任务，能同时处理多本书
- 同一本书的两个任务被串行化（不会同时进入临界区）
- 不同的书之间不互相阻塞

**为什么这些要测**：worker 数量原本写死为 1，一本 140 块的书
会把后面所有人的任务全部堵住。改成多 worker 之后，
「开几个」「能不能同时跑」「同一本书会不会撞」三件事
都需要有明确的验证，而不是靠肉眼看进度条。

**不碰 LLM**：直接构造 `JobRunner`，替换 `_process_locked` 为
可控的假实现。

运行：

```bash
python3 -m pytest tests/test_job_concurrency.py -v
```
"""

import asyncio
import os
import unittest
from typing import Dict, List

from pawread.web.jobs import (DEFAULT_WORKERS, Job, JobRunner, worker_count)


class ConcurrencyTest(unittest.IsolatedAsyncioTestCase):
    """多 worker 并发处理。"""

    async def asyncSetUp(self) -> None:
        """建队列。

        Returns:
            无。
        """
        self.queue = JobRunner()

    async def asyncTearDown(self) -> None:
        """停掉所有 worker 协程。

        Returns:
            无。
        """
        # ★ 走 close() 而不是手写 cancel ——
        # ★ close() 会先置 _closing，取消 worker 时就不会再补位。
        await self.queue.close()

    def _make_job(self, task_id: str, title: str, owner_id: int = 1) -> Job:
        """造一个任务并放进队列。

        Args:
            task_id: 任务 id。
            title: 书名。
            owner_id: 所有者 id。

        Returns:
            任务对象。
        """
        job = Job(task_id, title, owner_id=owner_id)
        job.state = "pending"
        self.queue._jobs[task_id] = job
        self.queue._order.append(task_id)
        self.queue._queue.put_nowait(task_id)
        return job

    def test_worker_count_reads_environment(self):
        """并发度由环境变量决定。"""
        original = os.environ.get("PAWREAD_WORKERS")
        try:
            os.environ["PAWREAD_WORKERS"] = "5"
            self.assertEqual(worker_count(), 5)

            os.environ["PAWREAD_WORKERS"] = "0"
            self.assertEqual(worker_count(), 1,
                             "并发度小于 1 时按 1 处理 —— 队列至少要有一个消费者")

            os.environ["PAWREAD_WORKERS"] = "abc"
            self.assertEqual(worker_count(), DEFAULT_WORKERS,
                             "非数字的值回落到缺省并发度")
        finally:
            if original is None:
                os.environ.pop("PAWREAD_WORKERS", None)
            else:
                os.environ["PAWREAD_WORKERS"] = original

    async def test_start_creates_multiple_workers(self):
        """`start()` 开出的 worker 数量等于配置的并发度。"""
        original = os.environ.get("PAWREAD_WORKERS")
        try:
            os.environ["PAWREAD_WORKERS"] = "3"
            self.queue.start()
            await asyncio.sleep(0)
            self.assertEqual(len(self.queue._workers), 3)
        finally:
            if original is None:
                os.environ.pop("PAWREAD_WORKERS", None)
            else:
                os.environ["PAWREAD_WORKERS"] = original

    async def test_start_is_idempotent(self):
        """重复调 `start()` 不会开出更多 worker。"""
        original = os.environ.get("PAWREAD_WORKERS")
        try:
            os.environ["PAWREAD_WORKERS"] = "2"
            self.queue.start()
            first = set(self.queue._workers)
            self.queue.start()
            await asyncio.sleep(0)
            self.assertEqual(len(self.queue._workers), 2)
            self.assertEqual(self.queue._workers, first,
                             "重复 start() 不应该重建 worker")
        finally:
            if original is None:
                os.environ.pop("PAWREAD_WORKERS", None)
            else:
                os.environ["PAWREAD_WORKERS"] = original

    async def test_dead_worker_is_replaced(self):
        """worker 崩了会自动补位，并发度不会静默下降。

        **这是 WorkerPool 的核心性质** —— 崩溃的 worker 从集合里
        摘掉，然后立刻开一个新的补上。
        """
        original = os.environ.get("PAWREAD_WORKERS")
        try:
            os.environ["PAWREAD_WORKERS"] = "2"
            self.queue.start()
            await asyncio.sleep(0)
            self.assertEqual(len(self.queue._workers), 2)

            # 杀掉一个 worker —— 模拟它崩了。
            victim = next(iter(self.queue._workers))
            victim.cancel()
            await asyncio.sleep(0.05)

            self.assertEqual(len(self.queue._workers), 2,
                             "死掉的 worker 应该被补上，并发度保持不变")
        finally:
            if original is None:
                os.environ.pop("PAWREAD_WORKERS", None)
            else:
                os.environ["PAWREAD_WORKERS"] = original

    async def test_books_are_processed_in_parallel(self):
        """多本书同时处理，不排队等待。

        **这是「一本 140 块的书堵住后面所有人」的回归验证** ——
        每本书的处理里都有一次 `await`，处理期间必须是重叠的。
        """
        original = os.environ.get("PAWREAD_WORKERS")
        try:
            os.environ["PAWREAD_WORKERS"] = "3"
            self.queue.start()

            running: List[str] = []
            finished: List[str] = []
            #: 处理期间同时在跑的最大本数。
            peak = 0

            async def fake_process(job: Job, loop) -> None:
                nonlocal peak
                running.append(job.task_id)
                peak = max(peak, len(running))
                await asyncio.sleep(0.05)
                running.remove(job.task_id)
                finished.append(job.task_id)

            self.queue._process_locked = fake_process

            for index in range(3):
                self._make_job(f"task-{index}", f"书{index}")

            await asyncio.sleep(0.3)

            self.assertEqual(len(finished), 3, "三本书都要处理完")
            self.assertEqual(peak, 3,
                             "三本书应当同时在处理 —— 峰值并发度是 1 "
                             "就说明 worker 又退化成串行了")
        finally:
            if original is None:
                os.environ.pop("PAWREAD_WORKERS", None)
            else:
                os.environ["PAWREAD_WORKERS"] = original

    async def test_same_book_is_serialized(self):
        """同一本书的两个任务不会同时进入临界区。

        **锁的键是「所有者 + 归一书名」** —— 不同用户同一本书
        不共用一把锁。
        """
        original = os.environ.get("PAWREAD_WORKERS")
        try:
            os.environ["PAWREAD_WORKERS"] = "2"
            self.queue.start()

            inside = 0
            #: 同时在同一本书临界区里的任务数。
            peak = 0
            order: List[str] = []

            async def fake_process(job: Job, loop) -> None:
                nonlocal inside, peak
                inside += 1
                peak = max(peak, inside)
                order.append(job.task_id)
                await asyncio.sleep(0.05)
                inside -= 1

            self.queue._process_locked = fake_process

            self._make_job("task-a", "同一本书", owner_id=7)
            self._make_job("task-b", "同一本书", owner_id=7)

            await asyncio.sleep(0.3)

            self.assertEqual(peak, 1,
                             "同一本书的两个任务不能同时进临界区")
            self.assertEqual(len(order), 2)
        finally:
            if original is None:
                os.environ.pop("PAWREAD_WORKERS", None)
            else:
                os.environ["PAWREAD_WORKERS"] = original

    async def test_different_books_are_not_blocked(self):
        """不同的书之间不互相阻塞。

        **锁按书取，不同书拿到不同的锁** —— 用户 A 的书不该
        把用户 B 的书拖住。
        """
        original = os.environ.get("PAWREAD_WORKERS")
        try:
            os.environ["PAWREAD_WORKERS"] = "2"
            self.queue.start()

            inside = 0
            peak = 0

            async def fake_process(job: Job, loop) -> None:
                nonlocal inside, peak
                inside += 1
                peak = max(peak, inside)
                await asyncio.sleep(0.05)
                inside -= 1

            self.queue._process_locked = fake_process

            self._make_job("task-a", "用户A的书", owner_id=7)
            self._make_job("task-b", "用户B的书", owner_id=8)

            await asyncio.sleep(0.3)

            self.assertEqual(peak, 2, "不同用户的书应当同时处理")
        finally:
            if original is None:
                os.environ.pop("PAWREAD_WORKERS", None)
            else:
                os.environ["PAWREAD_WORKERS"] = original

    def test_lock_key_separates_users(self):
        """锁键带所有者 —— 不同用户的笔记互相独立，应当并行。"""
        self.queue._jobs["a"] = Job("a", "同一本书", owner_id=7)
        self.queue._jobs["b"] = Job("b", "同一本书", owner_id=8)

        key_a = self.queue._book_lock_key(self.queue._jobs["a"])
        key_b = self.queue._book_lock_key(self.queue._jobs["b"])

        self.assertNotEqual(key_a, key_b)

    def test_lock_key_uses_book_id(self):
        """拿到书籍 id 之后锁键按 id，而不是书名。"""
        first = Job("a", "Art of Strategy", owner_id=7)
        first.book_id = 11
        second = Job("b", "The_Art_of_Strategy", owner_id=7)
        second.book_id = 11

        self.assertEqual(self.queue._book_lock_key(first),
                         self.queue._book_lock_key(second))

    def test_lock_key_normalizes_title(self):
        """书名先归一再做锁键 —— 「系统之美」与「系统之美」是同一把锁。"""
        self.queue._jobs["a"] = Job("a", "系统之美", owner_id=7)
        self.queue._jobs["b"] = Job("b", "系统之美", owner_id=7)

        self.assertEqual(self.queue._book_lock_key(self.queue._jobs["a"]),
                         self.queue._book_lock_key(self.queue._jobs["b"]))


class WorkerResilienceTest(unittest.IsolatedAsyncioTestCase):
    """worker 崩溃不拖垮整个队列。"""

    async def test_worker_error_does_not_kill_queue(self):
        """一个 worker 处理任务时抛异常，其它 worker 继续跑。

        **异常必须被捕获** —— 未捕获的异常会让协程死掉，
        队列再没人消费，所有任务永远停在 pending。
        """
        original = os.environ.get("PAWREAD_WORKERS")
        try:
            os.environ["PAWREAD_WORKERS"] = "2"
            queue = JobRunner()

            processed: List[str] = []

            async def fake_process(job: Job, loop) -> None:
                if job.title == "会炸的书":
                    raise RuntimeError("模拟崩溃")
                processed.append(job.title)

            queue._process_locked = fake_process
            queue.start()

            for index, title in enumerate(["会炸的书", "正常书一", "正常书二"]):
                job = Job(f"task-{index}", title, owner_id=1)
                job.state = "pending"
                queue._jobs[job.task_id] = job
                queue._queue.put_nowait(job.task_id)

            await asyncio.sleep(0.3)

            self.assertIn("正常书一", processed)
            self.assertIn("正常书二", processed)
            self.assertTrue(all(not w.done() for w in queue._workers),
                            "抛异常不能让 worker 协程死掉")
            self.assertEqual(len(queue._workers), 2,
                             "并发度要保持 —— 异常被捕获后 worker 继续跑")

            # ★ 用 close() 而不是手写 cancel ——
            # ★ close() 会先置 _closing，取消 worker 时就不会再补位；
            # ★ 手写 cancel 会在 done_callback 里补出一个没人 await 的
            # ★ 新 worker，它在事件循环关闭后被 GC，触发 asyncio 的
            # ★ "Event loop is closed" 警告。
            await queue.close()
        finally:
            if original is None:
                os.environ.pop("PAWREAD_WORKERS", None)
            else:
                os.environ["PAWREAD_WORKERS"] = original
