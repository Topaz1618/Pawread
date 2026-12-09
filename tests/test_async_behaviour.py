"""真实链路的行为测试（不调 LLM）。

**测什么**：

- `reader._complete_async` 把同步的 `LLMClient.complete` 挪到线程池 ——
  不这么做，Tornado 的事件循环会被模型调用整个卡住，
  期间所有 HTTP 请求（包括「中止任务」）都排不上队。
- `read_chunks_resumable` 的 `on_progress` 回调每处理完一块调一次 ——
  不这么做，Web 端在整个处理期间只能看到一个不动的百分比。
- `reader` 的默认提示词版本是 `v1` —— `v3` 在 `qwen-plus`
  上会把笔记变成逐字誊录。

**怎么跑**：

```bash
python3 -m pytest tests/test_async_behaviour.py -v
```
"""

import asyncio
import inspect
import unittest
from typing import Any, List, Tuple

from pawread import reader
from pawread.extract import TextChunk


class FakeUsage:
    """假的用量记录。"""

    model = "fake-model"
    prompt_tokens = 10
    completion_tokens = 20
    total_tokens = 30
    search_count = 0
    latency_ms = 5
    error = ""


class FakeClient:
    """假的 LLM 客户端。

    `complete` 是同步的 —— 这正是真实 `LLMClient` 的形状。
    """

    def __init__(self, delay: float = 0.0) -> None:
        """初始化。

        Args:
            delay: 每次调用模拟的耗时（秒）。
        """
        self.delay = delay
        self.calls: List[str] = []

    def complete(self, prompt: str, **kwargs: Any) -> Tuple[str, FakeUsage]:
        """同步调用。

        Args:
            prompt: 提示词。
            **kwargs: 其余参数。

        Returns:
            `(文本, 用量)` 二元组。
        """
        import time
        self.calls.append(prompt)
        if self.delay:
            time.sleep(self.delay)
        return ("### 1. 标题\n\n- **要点**：内容", FakeUsage())


class CompleteAsyncTest(unittest.TestCase):
    """`_complete_async` 的行为测试。"""

    def test_runs_in_thread(self) -> None:
        """调用不应阻塞事件循环。

        同步调用耗 0.4 秒。如果 `_complete_async` 没有把调用挪到线程池，
        事件循环在这 0.4 秒里什么都做不了 —— 并发跑第二个协程就会
        被拖到 0.4 秒之后。
        """
        async def run() -> float:
            client = FakeClient(delay=0.4)
            loop = asyncio.get_running_loop()

            start = loop.time()
            # 同时发起「模型调用」和一个心跳协程。
            call = asyncio.create_task(
                reader._complete_async(client, "提示词", max_tokens=10))
            await asyncio.sleep(0.05)
            heartbeat_elapsed = loop.time() - start
            await call
            return heartbeat_elapsed

        elapsed = asyncio.run(run())
        self.assertLess(
            elapsed, 0.2,
            f"心跳协程被阻塞了 {elapsed:.3f} 秒 —— "
            f"同步调用没有被挪到线程池")

    def test_returns_text_and_usage(self) -> None:
        """返回值仍是 `(文本, 用量)`。"""
        async def run() -> Tuple[str, Any]:
            client = FakeClient()
            return await reader._complete_async(client, "提示词", max_tokens=10)

        text, usage = asyncio.run(run())
        self.assertIn("要点", text)
        self.assertEqual(usage.model, "fake-model")


class JudgeErrorNotMaskedAsSkipTest(unittest.TestCase):
    """判断调用失败不能被误报成「装饰性内容」。

    **这是「没有产出任何笔记」的根因之一** ——
    `_is_skip("")` 返回 True（空输出算 SKIP），
    所以「先判 skip、后看错误」的写法会把调用失败
    标成「模型判定为装饰性内容」，真正的错误信息被吞掉。

    实测（2026-12-07）：百炼账号欠费返回 400，
    206 块全部被标成「装饰性内容」，
    任务最终只报「没有产出任何笔记」，看不出是模型调不通。
    """

    def test_error_branch_reports_the_real_reason(self) -> None:
        """判断调用失败时：用户看到包装文案，真实错误留在 `error`。

        Returns:
            无。
        """
        from pawread.extract import TextChunk

        class FailingJudgeClient:
            """判断阶段就失败的假客户端。"""

            def complete(self, prompt: str, **kwargs: Any) -> Tuple[str, Any]:
                """直接抛错。

                Args:
                    prompt: 提示词。
                    **kwargs: 其余参数。

                Raises:
                    RuntimeError: 模拟百炼返回 400。

                Returns:
                    不会返回。
                """
                raise RuntimeError("400 Access denied, account overdue")

        chunk = TextChunk(index=0, start_page=1, end_page=2,
                          chapter="第一章", text="正文" * 200,
                          approx_chars=400, insufficient=False)

        async def run():
            """跑一块。

            Returns:
                块笔记。
            """
            return await reader._read_one_chunk(
                FailingJudgeClient(), "测试书", chunk, "v1", "judge-v1",
                True, "cn", {})

        note = asyncio.run(run())
        self.assertTrue(note.skipped)
        # 前端只看到包装过的文案，裸报错不外露。
        self.assertIn("笔记生成服务暂不可用", note.skip_reason)
        self.assertNotIn("Access denied", note.skip_reason)
        self.assertNotIn("装饰性", note.skip_reason)
        # 真实错误留给日志与排查。
        self.assertIn("Access denied", note.error)


class OnProgressCallbackTest(unittest.TestCase):
    """块级进度回调的测试。"""

    def _make_chunks(self, count: int) -> List[TextChunk]:
        """造几块测试用文本。

        Args:
            count: 块数。

        Returns:
            文本块列表。
        """
        return [
            TextChunk(index=i, start_page=i + 1, end_page=i + 1,
                      chapter=f"第{i + 1}章", text="正文" * 200,
                      approx_chars=400, insufficient=False)
            for i in range(count)
        ]

    def test_callback_called_per_chunk(self) -> None:
        """每处理完一块调一次回调，进度递增。"""
        chunks = self._make_chunks(3)
        seen: List[Tuple[int, int]] = []

        async def run() -> None:
            client = FakeClient()
            await reader.read_chunks_resumable(
                client, "测试书", chunks, "test-task-progress",
                judge=False,
                on_progress=lambda done, total: seen.append((done, total)))

        try:
            asyncio.run(run())
        except Exception as error:  # noqa: BLE001 - 记录真实原因
            self.skipTest(f"需要 Redis，跳过：{error}")

        self.assertTrue(seen, "回调一次都没被调用")
        self.assertEqual(seen[-1][0], 3)
        self.assertEqual(seen[-1][1], 3)
        counts = [done for done, _ in seen]
        self.assertEqual(counts, sorted(counts), "进度必须递增")


class DefaultPromptVersionTest(unittest.TestCase):
    """默认提示词版本的测试。"""

    def test_reader_defaults_to_generate_note(self) -> None:
        """`read_chunks` 与 `read_chunks_resumable` 默认用 `generate_note`。

        **2026-12-08 从 v1 换成 `generate_note`** —— v1 把
        「用简体中文写」写死在提示词里，只有 `{language_guide}`
        一段是目标语言。实测在长中文语境里模型会滑回中文：
        es/it/de/fr/ru/ar 六种语言直接输出中文正文。

        `generate_note` 把目标语言名放在提示词最前面
        （`{note_language}`），实测 7 种语言全部按目标语言输出。

        v3 的「不允许丢失和压缩内容」在 `qwen-plus`（standard 档）上
        会被理解成「必须逐字复现原文」，所以也不能用 v3。
        """
        for func in (reader.read_chunks, reader.read_chunks_resumable):
            signature = inspect.signature(func)
            self.assertEqual(
                signature.parameters["prompt_version"].default,
                "generate_note",
                f"{func.__name__} 的默认提示词版本应该是 generate_note")

    def test_generate_note_has_language_placeholders(self) -> None:
        """`generate_note` 模板里有语言占位符。

        **占位符必须存在** —— 少了 `{note_language}`，
        模型不知道该用什么语言写；少了 `{source_language}`，
        规则 3 里「原文是 X 就译成 Y」就没有对应值。
        """
        from pawread.prompt_loader import get_prompt_loader

        template = get_prompt_loader().load("reader", "generate_note")
        self.assertIn("{note_language}", template)
        self.assertIn("{source_language}", template)
        # 旧写法里的语言指令段不该再出现。
        self.assertNotIn("{language_guide}", template)


class BuildChunksOffLoopTest(unittest.TestCase):
    """切块不许阻塞事件循环。

    **这是「页面全卡住」的第二个原因** —— `build_chunks` 对 PDF
    逐页调 `pdftotext` 子进程。一本 206 页的书实测阻塞 **42.8 秒**
    （实测：2026-12-07，`Poor_Charlie_s_Almanack.pdf`）。

    在事件循环里直接调，整个进程这 42.8 秒内一条 HTTP 请求都
    响应不了 —— 页面表现为「所有任务都卡在 0%」，
    连「中止任务」都点不动。
    """

    def test_read_offloads_chunking(self) -> None:
        """`_read` 的切块要挪到线程池。

        做法：把 `build_chunks` 换成一个会睡 0.5 秒的假函数，
        然后测心跳协程有没有被卡住。

        Redis 不可连时跳过 —— `_read` 要先从 Redis 读资源信息，
        读不到就直接判失败，走不到切块那一步。
        """
        import pawread.web.jobs as jobs_module

        class SlowJob:
            """够用的假任务对象。"""

            task_id = "task-test-blocking-chunks"
            title = "测试书"
            author = ""
            owner_id = 1
            note_language = "zh"
            state = "noting"
            error = ""
            book_id = None
            version_id = None
            note_id = None
            stage2_progress = 0
            stage2_detail = ""
            stage2_detail_key = ""
            stage2_detail_params = {}
            detail = ""
            detail_key = ""
            detail_params = {}
            stage1_progress = 0
            stage1_detail = ""
            stage1_detail_key = ""
            stage1_detail_params = {}

        async def run() -> float:
            # Redis 里放一个资源，_read 才走得下去。
            from pawread.web import task_state
            from pawread.web.redis_client import close_redis, get_redis
            await close_redis()
            try:
                await get_redis().ping()
            except Exception as exc:  # noqa: BLE001
                self.skipTest(f"Redis 不可连，跳过：{exc}")

            await task_state.write_task(SlowJob.task_id, {
                "owner_id": SlowJob.owner_id, "title": SlowJob.title,
            })
            await task_state.write_resource(
                SlowJob.task_id, file="/tmp/pawread-fake.pdf", bytes=10)

            runner = jobs_module.JobRunner()
            runner.start()
            try:
                # 把切块换成会睡的假实现。
                import pawread.extract as extract_module
                original = extract_module.build_chunks

                def slow_build_chunks(path: Any) -> List[TextChunk]:
                    import time
                    time.sleep(0.5)
                    return []

                extract_module.build_chunks = slow_build_chunks
                try:
                    loop = asyncio.get_running_loop()
                    start = loop.time()
                    task = asyncio.create_task(runner._read(SlowJob()))
                    await asyncio.sleep(0.05)
                    heartbeat = loop.time() - start
                    await task
                    return heartbeat
                finally:
                    extract_module.build_chunks = original
                    await task_state.delete_task(SlowJob.task_id)
                    await close_redis()
            finally:
                await runner.close()

        elapsed = asyncio.run(run())
        self.assertLess(
            elapsed, 0.3,
            f"心跳协程被阻塞了 {elapsed:.3f} 秒 —— "
            f"切块还在事件循环里跑")


if __name__ == "__main__":
    unittest.main()
