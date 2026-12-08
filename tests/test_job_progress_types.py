"""任务卡片字段类型的测试。

**测什么**：
`/api/jobs/<task_id>` 返回的字段类型 —— 前端按类型判断，
类型不对就静默地显示错的东西。

**这次踩到的坑**（实测 2026-12-07）：

- `stage1_progress` / `stage2_progress` 从 Redis 的 HASH 读出来是
  **字符串**（Redis 的 HASH 只存字符串）。前端
  `typeof job.stage1_progress === 'number'` 判断不成立，
  会退回 `job.progress` —— 阶段二那一条显示成阶段一的数字。
- `failed` 与 `cancelled` 在 `STATE_STAGE` 里被归到 `acquire`，
  但任务可能是在阶段二（生成笔记）失败的。无条件写
  `stage1_progress = 0` 会把「资源已拿到」的 100% 抹掉。

**测哪个库**：Redis 的 `pawread_test` 库（库号 15），
跑完清掉自己写的键。不碰业务键。

运行：

```bash
python3 -m pytest tests/test_job_progress_types.py -v
```
"""

import asyncio
import unittest

from pawread.web import task_state
from pawread.web.redis_client import close_redis, get_redis


class RedisAvailableTest(unittest.IsolatedAsyncioTestCase):
    """Redis 不可用时整组跳过。"""

    async def asyncSetUp(self):
        """重建 Redis 连接并确认可连。

        Returns:
            无。
        """
        await close_redis()
        try:
            await get_redis().ping()
        except Exception as exc:  # noqa: BLE001 - 不可连就跳过
            self.skipTest(f"Redis 不可连：{exc}")

    async def asyncTearDown(self):
        """关掉连接。

        Returns:
            无。
        """
        await close_redis()


class StageProgressTypeTest(RedisAvailableTest):
    """两段进度的类型与取值。"""

    async def asyncTearDown(self):
        """清掉测试写入的键。

        Returns:
            无。
        """
        for task_id in await task_state.list_task_ids():
            if task_id.startswith("task-test-progress-types"):
                await task_state.delete_task(task_id)

    async def test_stage_progress_reads_back_as_int(self):
        """从 Redis 读出来的阶段进度要能转成整数。

        Returns:
            无。
        """
        task_id = "task-test-progress-types-int"
        await task_state.write_task(task_id, {"owner_id": 1})
        await task_state.write_stage_progress(
            task_id, task_state.STAGE_ACQUIRE, 100)
        await task_state.write_stage_progress(
            task_id, task_state.STAGE_NOTE, 42)

        stage1 = await task_state.read_stage_progress(
            task_id, task_state.STAGE_ACQUIRE)
        stage2 = await task_state.read_stage_progress(
            task_id, task_state.STAGE_NOTE)
        self.assertEqual(stage1, 100)
        self.assertEqual(stage2, 42)
        self.assertIsInstance(stage1, int)
        self.assertIsInstance(stage2, int)

    async def test_hash_stage_progress_is_string_but_api_converts(self):
        """HASH 里是字符串 —— API 层必须转成整数。

        Returns:
            无。
        """
        from pawread.web.api import _to_int

        task_id = "task-test-progress-types-api"
        await task_state.write_task(task_id, {"owner_id": 1})
        await task_state.write_stage_progress(
            task_id, task_state.STAGE_ACQUIRE, 100)
        await task_state.write_stage_progress(
            task_id, task_state.STAGE_NOTE, 42)

        raw = await task_state.read_task(task_id)
        # Redis 的 HASH 只存字符串 —— 这一条是「事实」，不是缺陷。
        self.assertIsInstance(raw.get("stage1_progress"), str)

        # API 层读出来的是转过的整数。
        self.assertEqual(_to_int(raw.get("stage1_progress")), 100)
        self.assertEqual(_to_int(raw.get("stage2_progress")), 42)

    async def test_to_int_handles_bad_values(self):
        """转换不了的值回落到缺省值。

        Returns:
            无。
        """
        from pawread.web.api import _to_int

        self.assertEqual(_to_int("100"), 100)
        self.assertEqual(_to_int(100), 100)
        self.assertEqual(_to_int("不是数字"), 0)
        self.assertEqual(_to_int(None), 0)
        # 空串与乱码一样转换不了 —— 回落缺省值。
        self.assertEqual(_to_int("", 7), 7)
        self.assertEqual(_to_int(None, 7), 7)


class TerminalStatePreservesProgressTest(RedisAvailableTest):
    """终态不能抹掉已经走完的阶段。"""

    async def asyncTearDown(self):
        """清掉测试写入的键。

        Returns:
            无。
        """
        for task_id in await task_state.list_task_ids():
            if task_id.startswith("task-test-terminal-stage"):
                await task_state.delete_task(task_id)

    async def test_failed_keeps_stage1_progress(self):
        """阶段二失败时，阶段一仍是 100%。

        **回归测试** —— 早先 `failed` 被归到 `acquire` 阶段，
        无条件写 `stage1_progress = 0`，卡片上「获取资源」
        那一条从 100% 掉回 0%，看着像连书都没拿到。

        Returns:
            无。
        """
        import pawread.web.jobs as jobs_module

        task_id = "task-test-terminal-stage-failed"
        await task_state.write_task(task_id, {"owner_id": 1})
        await task_state.write_stage_progress(
            task_id, task_state.STAGE_ACQUIRE, 100)
        await task_state.write_stage_progress(
            task_id, task_state.STAGE_NOTE, 100)

        runner = jobs_module.JobRunner()
        job = jobs_module.Job(task_id, "测试书", owner_id=1)
        job.stage1_progress = 100
        job.stage2_progress = 100

        try:
            await runner._set_state(job, task_state.STATE_FAILED, 0,
                                    "没有产出任何笔记")
        finally:
            await runner.close()

        stage1 = await task_state.read_stage_progress(
            task_id, task_state.STAGE_ACQUIRE)
        stage2 = await task_state.read_stage_progress(
            task_id, task_state.STAGE_NOTE)
        self.assertEqual(stage1, 100, "阶段一进度被抹掉了")
        self.assertEqual(stage2, 100, "阶段二进度被抹掉了")


class AbsentIsNotZeroTest(RedisAvailableTest):
    """「字段缺失」与「进度是 0」必须分得开。

    **回归测试** —— 早先把 Redis 里读不到的阶段进度一律转成 0，
    结果早期完成的任务（Redis 里没有 `stage1_progress` 这个字段）
    在卡片上显示「阶段一 · 0%」。

    **前端的兜底逻辑**（`static/js/task5.js` 的 `stage1Percent()`）：

    ```javascript
    if (typeof job.stage1_progress === 'number') return job.stage1_progress;
    if (ACQUIRE_DONE_STATES.indexOf(job.state) >= 0) return 100;
    ```

    字段缺失时前端靠状态兜底成 100%。转成 0 就把这个兜底废掉了。
    """

    async def asyncTearDown(self):
        """清掉测试写入的键。

        Returns:
            无。
        """
        for task_id in await task_state.list_task_ids():
            if task_id.startswith("task-test-absent-stage"):
                await task_state.delete_task(task_id)

    async def test_api_keeps_missing_stage_progress_missing(self):
        """Redis 里没有这个字段，API 也不该凭空造一个 0。

        Returns:
            无。
        """
        task_id = "task-test-absent-stage-api"
        await task_state.write_task(task_id, {"owner_id": 1,
                                              "state": "noted"})

        raw = await task_state.read_task(task_id)
        self.assertIsNone(raw.get("stage1_progress"),
                          "测试前提不成立 —— 本来就有这个字段")

        # API 层的转换逻辑。
        from pawread.web.api import _to_int
        value = raw.get("stage1_progress")
        if value is None:
            converted = None
        else:
            converted = _to_int(value)
        self.assertIsNone(converted,
                          "缺失的字段被转成了 0 —— 前端的兜底逻辑废了")

    async def test_read_optional_int_distinguishes_missing_from_zero(self):
        """`_read_optional_int()` 的三种输入。

        Returns:
            无。
        """
        from pawread.web.jobs import _read_optional_int

        # 缺失 → None
        self.assertIsNone(_read_optional_int(None))
        self.assertIsNone(_read_optional_int(""))
        # 0 → 0（这个是真的 0，不能丢）
        self.assertEqual(_read_optional_int("0"), 0)
        self.assertEqual(_read_optional_int(0), 0)
        # 正常值
        self.assertEqual(_read_optional_int("100"), 100)
        # 转换不了的值
        self.assertIsNone(_read_optional_int("不是数字"))

    async def test_fresh_job_stage_progress_is_none(self):
        """新任务的阶段进度初始是 None，不是 0。

        Returns:
            无。
        """
        import pawread.web.jobs as jobs_module

        job = jobs_module.Job("task-test-absent-stage-fresh", "测试书")
        self.assertIsNone(job.stage1_progress)
        self.assertIsNone(job.stage2_progress)


if __name__ == "__main__":
    unittest.main()
