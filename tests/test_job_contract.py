"""任务字典契约的测试。

**测什么**：
`Job.to_dict()` 产出的字段，前端全都依赖。少一个字段，
前端的显示就静默地不对 —— 页面不会报错，只是少显示东西。

**这次就踩到过**：`to_dict()` 漏了 `progress`，
前端两条进度条永远显示 0%，而 `noting` / `noted`
因为是按阶段推导的，恰好看起来正常 —— 更难发现。

**测哪个库**：不碰数据库，纯内存 + Redis。

运行：

```bash
python3 -m pytest tests/test_job_contract.py -v
```
"""

import unittest
from unittest import mock

from pawread.web import db, task_state
from pawread.web.jobs import (Job, JobRunner, normalize_note_depth,
                              note_depth_prompt, note_prompt_file)


class JobToDictTest(unittest.TestCase):
    """任务字典的字段契约。"""

    def test_contains_all_frontend_dependent_fields(self):
        """前端要的字段一个都不能少。

        **少一个就静默出错** —— 页面不报错，只是少显示。
        """
        job = Job("task-1", "测试书", owner_id=7, author="某作者",
                  note_language="en", visibility="public")
        data = job.to_dict()

        required = {
            "task_id", "owner_id", "title", "author", "note_language",
            "note_depth", "visibility", "state", "detail", "error", "progress",
            "source", "source_url", "license", "bytes",
            "book_id", "version_id", "note_id",
            "upload_filename", "upload_bytes", "created_at",
        }
        missing = required - set(data)
        self.assertFalse(missing, f"to_dict() 少了这些字段：{sorted(missing)}")

    def test_progress_defaults_to_zero(self):
        """新任务的进度是 0。

        **不是 `None`** —— 前端 `Number(job.progress) || 0` 虽然能兜底，
        但字段必须存在，否则读的是 `undefined`。
        """
        job = Job("task-2", "测试书")
        self.assertEqual(job.to_dict()["progress"], 0)

    def test_progress_is_serializable(self):
        """进度是数字，不是字符串。

        **Redis 里读回来是字符串** —— 但 `Job` 这边是内存里的
        整数，前端 `Number()` 能转，但样式计算用字符串拼接会出问题。
        """
        job = Job("task-3", "测试书")
        job.progress = 42
        value = job.to_dict()["progress"]
        self.assertIsInstance(value, int)
        self.assertEqual(value, 42)

    def test_resource_fields_not_held_by_job(self):
        """`Job` 对象不持有资源信息的副本。

        **资源信息的权威数据在 Redis** —— `file`、`source`、
        `source_url`、`bytes`、`license` 只在 Redis 里。
        `Job` 上有同名字段就意味着有两处来源，
        跨线程时两边会不一致。
        """
        job = Job("task-resource", "测试书")
        for field in ("file", "source", "source_url", "bytes", "license"):
            self.assertFalse(
                hasattr(job, field),
                f"Job 上不该有 {field} 属性 —— 资源信息存在 Redis")

    def test_to_dict_takes_resource_from_argument(self):
        """`to_dict()` 从参数拿资源信息，不从自身属性拿。"""
        job = Job("task-4", "测试书")
        resource = {
            "file": "/tmp/a.txt",
            "source": "用户上传",
            "source_url": "",
            "bytes": 1024,
            "license": "CC-BY-4.0",
        }
        data = job.to_dict(resource)
        self.assertEqual(data["file"] if "file" in data else
                         resource["file"], "/tmp/a.txt")
        self.assertEqual(data["source"], "用户上传")
        self.assertEqual(data["source_url"], "")
        self.assertEqual(data["bytes"], 1024)
        self.assertEqual(data["license"], "CC-BY-4.0")

    def test_to_dict_without_resource_gives_empty_values(self):
        """没给资源信息时是空值，不是 None。"""
        job = Job("task-5", "测试书")
        data = job.to_dict()
        self.assertEqual(data["source"], "")
        self.assertEqual(data["source_url"], "")
        self.assertEqual(data["license"], "")
        self.assertEqual(data["bytes"], 0)


class NoteDepthTest(unittest.TestCase):
    """笔记详细程度到提示词的映射。"""

    def test_key_uses_default_prompt(self):
        """Key notes 保持原来的默认提示词。"""
        self.assertEqual(note_depth_prompt("key"), "generate_note")
        self.assertEqual(
            note_prompt_file("generate_note"),
            "pawread/prompts/reader/generate_note.txt")

    def test_full_uses_full_prompt(self):
        """Full notes 切到完整提示词。"""
        self.assertEqual(note_depth_prompt("full"), "generate_note_full")
        self.assertEqual(
            note_prompt_file("generate_note_full"),
            "pawread/prompts/reader/generate_note_full.txt")

    def test_invalid_depth_falls_back_to_key(self):
        """未知值回退到 key，不让任务落到未经验证的提示词。"""
        for raw in ("", None, "FULLER", "key notes", 7):
            self.assertEqual(normalize_note_depth(raw), "key")
            self.assertEqual(note_depth_prompt(raw), "generate_note")

    def test_job_keeps_note_depth(self):
        """任务字典把详细程度带给前端和日志核查。"""
        job = Job("task-depth", "测试书", note_depth="full")
        self.assertEqual(job.note_depth, "full")
        self.assertEqual(job.to_dict()["note_depth"], "full")


class JobStateProgressTest(unittest.IsolatedAsyncioTestCase):
    """状态切换时的进度规则。"""

    async def asyncTearDown(self):
        """清掉 Redis 里的残留，关掉连接。

        **`_set_state` 会写 Redis** —— 不清就留下一堆
        `pawread:task:task-4` 之类的孤儿键。
        必须先删键再关连接，否则事件循环先关会抛
        `Event loop is closed`。

        Returns:
            无。
        """
        from pawread.web.redis_client import close_redis, get_redis
        try:
            client = get_redis()
            for task_id in ("task-4", "task-5"):
                await client.delete(task_state.task_key(task_id),
                                   task_state.task_progress_key(task_id),
                                   task_state.cancel_key(task_id))
        except Exception:  # noqa: BLE001 - Redis 不可连就跳过清理
            pass
        await close_redis()

    async def test_set_state_uses_default_progress_when_none(self):
        """不给进度就用状态的默认值。

        **与 Redis 的规则一致** —— `task_state.set_state` 在
        `progress=None` 时用 `STATE_DEFAULT_PROGRESS`，
        内存这边必须一样，否则内存和 Redis 显示不同进度。
        """
        queue = JobRunner()
        job = Job("task-4", "测试书")
        await queue._set_state(job, task_state.STATE_SEARCHING)

        self.assertEqual(job.progress,
                         task_state.STATE_DEFAULT_PROGRESS[
                             task_state.STATE_SEARCHING])
        self.assertEqual(job.to_dict()["progress"], job.progress)

    async def test_set_state_keeps_explicit_progress(self):
        """给了进度就用给的值。"""
        queue = JobRunner()
        job = Job("task-5", "测试书")
        await queue._set_state(job, task_state.STATE_DOWNLOADING, 35)

        self.assertEqual(job.progress, 35)
        self.assertEqual(job.to_dict()["progress"], 35)

    async def test_every_state_has_a_default_progress(self):
        """每个状态都有默认进度。

        **新加状态忘了加默认值** —— 进度条会显示 0%，
        看起来像「卡住了」。
        """
        for state in task_state.ALL_STATES:
            self.assertIn(state, task_state.STATE_DEFAULT_PROGRESS,
                          f"状态 {state} 没有默认进度")


class JobRestoreFromRedisTest(unittest.IsolatedAsyncioTestCase):
    """进程重启后从 Redis 恢复任务。

    **任务状态存在 Redis 里，重启不丢** —— 但内存里的
    `_jobs` 索引是空的。不恢复的话 `/api/jobs` 返回空列表，
    用户刷新页面就看不到自己之前的任务。

    **MySQL 不参与**：这里只验证 Redis 补齐这条路，
    MySQL 对账由 `tests/test_reading_task.py` 覆盖。
    """

    async def asyncSetUp(self):
        """把 MySQL 对账和 `reading_task` 查询关掉。

        Returns:
            无。
        """
        self._patch_unfinished = mock.patch.object(
            db, "list_unfinished_reading_tasks",
            mock.AsyncMock(return_value=[]))
        self._patch_unfinished.start()
        self.addCleanup(self._patch_unfinished.stop)
        self._patch_exists = mock.patch.object(
            db, "reading_task_exists", mock.AsyncMock(return_value=False))
        self._patch_exists.start()
        self.addCleanup(self._patch_exists.stop)

    async def asyncTearDown(self):
        """清掉测试写入的键，关掉连接。

        Returns:
            无。
        """
        from pawread.web.redis_client import close_redis, get_redis
        try:
            client = get_redis()
            for task_id in ("task-restore-done", "task-restore-running",
                            "task-restore-empty"):
                await client.delete(task_state.task_key(task_id),
                                   task_state.task_progress_key(task_id),
                                   task_state.cancel_key(task_id))
        except Exception:  # noqa: BLE001 - Redis 不可连就跳过清理
            pass
        await close_redis()

    async def test_restores_finished_task(self):
        """终态任务被恢复。"""
        await task_state.write_task("task-restore-done", {
            "owner_id": 0,
            "title": "已完成的书",
            "state": task_state.STATE_NOTED,
            "detail": "已完成",
            "progress": 100,
        })
        queue = JobRunner()
        restored = await queue.restore_from_redis()
        self.assertGreaterEqual(restored, 1)

        job = queue.get("task-restore-done")
        self.assertIsNotNone(job, "终态任务没有被恢复")
        self.assertEqual(job.title, "已完成的书")
        self.assertEqual(job.state, task_state.STATE_NOTED)
        self.assertEqual(job.progress, 100)

    async def test_interrupted_task_becomes_interrupted(self):
        """中间态任务恢复成已中断。

        **对应的 worker 随进程一起没了** —— 恢复成
        「生成笔记 40%」会让用户看到一个永远不动的
        进度条。标记成已中断，用户还能点「继续」。
        """
        await task_state.write_task("task-restore-running", {
            "owner_id": 0,
            "title": "处理到一半的书",
            "state": task_state.STATE_NOTING,
            "progress": 40,
        })
        queue = JobRunner()
        await queue.restore_from_redis()

        job = queue.get("task-restore-running")
        self.assertIsNotNone(job)
        self.assertEqual(job.state, task_state.STATE_INTERRUPTED)

    async def test_restored_task_appears_in_snapshot(self):
        """恢复的任务出现在快照里。"""
        await task_state.write_task("task-restore-empty", {
            "owner_id": 0,
            "title": "快照里该出现的书",
            "state": task_state.STATE_UNAVAILABLE,
        })
        queue = JobRunner()
        await queue.restore_from_redis()
        snapshot = await queue.snapshot_async(owner_id=0)
        titles = [item["title"] for item in snapshot]
        self.assertIn("快照里该出现的书", titles)


if __name__ == "__main__":
    unittest.main()
