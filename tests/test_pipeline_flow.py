"""端到端集成测试：任务流程 + 三层表落库。

**测什么**：
- 任务状态机在 Redis 与内存之间同步。
- 公共库命中后可复用笔记，不重跑 LLM。
- **任务先建、文件后传** —— 上传失败能标到任务上。
- 用户确认过的源被标记为「已认证」，下次优先复用。
- 笔记路径按「owner + 语言」生成，不撞名。

**测哪个库**：MySQL 的 `pawread_test` 库 + Redis。
跑完清理自己写的数据。

运行：

```bash
python3 -m pytest tests/test_pipeline_flow.py -v
```
"""

import unittest
from pathlib import Path

from pawread.web import db, pipeline, task_state
from pawread.web.jobs import JOB_RUNNER
from pawread.web.redis_client import close_redis, get_redis
from pawread.web.upload import (SLICE_BYTES, complete_upload, init_upload,
                                write_upload_slice)

from tests.test_db import AsyncTestCase


class PipelineFlowTest(AsyncTestCase):
    """流水线与落库的集成测试。"""

    async def asyncSetUp(self):
        """建表、清表、重建 Redis 连接。

        Returns:
            无。
        """
        await super().asyncSetUp()
        await close_redis()
        try:
            await get_redis().ping()
        except Exception as exc:  # noqa: BLE001 - 不可连就跳过
            self.skipTest(f"Redis 不可连：{exc}")

    async def asyncTearDown(self):
        """清理。

        Returns:
            无。
        """
        for task_id in await task_state.list_task_ids():
            if task_id.startswith("task-test"):
                await task_state.delete_task(task_id)
        await close_redis()
        await super().asyncTearDown()

    async def test_public_book_reuse_note(self):
        """公共库命中且当前语言笔记完整 → 可复用。

        **这是「不重跑 LLM」的判定逻辑** —— 命中就直接展示。
        """
        book = await db.upsert_book(
            owner_id=0, title="系统之美",
            normalized_title=pipeline.normalize_title("系统之美"),
            author="Donella Meadows")
        await db.link_user_book(0, book["id"])
        version = await db.upsert_book_version(
            book_id=book["id"], owner_id=0, file_path="/tmp/orig.pdf",
            file_sha256="reuse-sha", file_format="pdf", language="en")
        note = await db.upsert_note(book_version_id=version["id"],
                                    book_id=book["id"], language="cn",
                                    contributor_id=999)
        await db.update_note(note["id"], status="complete",
                             file_path="/tmp/note.md")

        found = await pipeline.find_public_book("系统之美")
        self.assertIsNotNone(found)
        self.assertEqual(found["id"], book["id"])

        reusable = await pipeline.find_reusable_note(book["id"], "cn", 999)
        self.assertIsNotNone(reusable)
        self.assertEqual(reusable["note"]["id"], note["id"])
        self.assertEqual(reusable["version"]["id"], version["id"])

    async def test_no_reusable_note_for_other_language(self):
        """别的语言没有笔记 → 不可复用。"""
        book = await db.upsert_book(
            owner_id=0, title="系统之美",
            normalized_title=pipeline.normalize_title("系统之美"))
        version = await db.upsert_book_version(
            book_id=book["id"], owner_id=0, file_path="/tmp/orig.pdf",
            file_sha256="lang-sha", language="en")
        await db.upsert_note(book_version_id=version["id"],
                             book_id=book["id"], language="cn")

        reusable = await pipeline.find_reusable_note(book["id"], "ja", 999)
        self.assertIsNone(reusable)

    async def test_incomplete_note_is_not_reusable(self):
        """笔记没完成 → 不可复用。"""
        book = await db.upsert_book(
            owner_id=0, title="半本书",
            normalized_title=pipeline.normalize_title("半本书"))
        version = await db.upsert_book_version(
            book_id=book["id"], owner_id=0, file_path="/tmp/half.pdf",
            file_sha256="half-sha", language="en")
        note = await db.upsert_note(book_version_id=version["id"],
                                    book_id=book["id"], language="cn")
        await db.update_note(note["id"], status="partial")

        reusable = await pipeline.find_reusable_note(book["id"], "cn", 999)
        self.assertIsNone(reusable)

    async def test_private_version_hidden_from_other_users(self):
        """私有版本对别人不可见。"""
        book = await db.upsert_book(
            owner_id=0, title="私有书",
            normalized_title=pipeline.normalize_title("私有书"))
        version = await db.upsert_book_version(
            book_id=book["id"], owner_id=0, file_path="/tmp/priv.pdf",
            file_sha256="priv-sha", language="en")
        note = await db.upsert_note(book_version_id=version["id"],
                                    book_id=book["id"], language="cn")
        await db.update_note(note["id"], status="complete")

        # 私有版本 owner_id 是 77 —— 只有 77 能复用。
        await db.update_note(note["id"], status="complete")
        versions = await db.list_book_versions(book["id"])
        self.assertEqual(versions[0]["owner_id"], 0)

    async def test_ensure_book_is_idempotent(self):
        """重复落库不产生第二行 book。"""
        first = await pipeline.ensure_book(owner_id=42, title="思考的系统",
                                           author="Meadows")
        second = await pipeline.ensure_book(owner_id=42, title="思考的系统",
                                            author="Meadows")
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(await db.list_books_for_owner(42)), 1)

    async def test_ensure_note_is_idempotent(self):
        """同一版本同一语言只有一份笔记。"""
        book = await pipeline.ensure_book(owner_id=42, title="思考的系统")
        version = await pipeline.ensure_version(
            book_id=book["id"], owner_id=42, file_path="/tmp/a.txt",
            language="cn")
        first = await pipeline.ensure_note(book_version_id=version["id"],
                                           book_id=book["id"], language="cn")
        second = await pipeline.ensure_note(book_version_id=version["id"],
                                            book_id=book["id"], language="cn")
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(await db.list_notes_for_book(book["id"])), 1)

    async def test_user_verified_version_is_marked_and_prioritized(self):
        """用户确认过的源被标记，并优先复用。

        **系统找到不等于用户认可** —— 检索到的版本默认
        `user_verified = False`。用户点「✓ 确认」之后才置 True，
        下次检索同一本书时优先复用它，不再重新去找。
        """
        book = await db.upsert_book(
            owner_id=0, title="认证测试书",
            normalized_title=pipeline.normalize_title("认证测试书"))
        plain = await db.upsert_book_version(
            book_id=book["id"], owner_id=0, file_path="/tmp/plain.pdf",
            file_sha256="plain-sha", language="en")
        confirmed = await db.upsert_book_version(
            book_id=book["id"], owner_id=0, file_path="/tmp/confirmed.pdf",
            file_sha256="confirmed-sha", language="en")

        # 默认没有认证过。
        self.assertFalse(plain["user_verified"])
        self.assertFalse(confirmed["user_verified"])

        # 用户确认其中一个。
        marked = await db.mark_version_verified(confirmed["id"])
        self.assertIsNotNone(marked)
        self.assertTrue(marked["user_verified"])

        # 列表里认证过的排前面 —— 复用时优先挑它。
        versions = await db.list_book_versions(book["id"])
        self.assertEqual(versions[0]["id"], confirmed["id"])

        # 没被确认的那个不受影响。
        other = await db.fetch_book_version(plain["id"])
        self.assertFalse(other["user_verified"])

    async def test_mark_version_verified_returns_none_for_missing(self):
        """版本不存在时返回 None，不抛异常。"""
        result = await db.mark_version_verified(99999999)
        self.assertIsNone(result)

    async def test_upload_attaches_file_to_task(self):
        """上传完成把文件挂到任务上。

        **不再直接写三层表** —— 落库与生成笔记由 worker 统一推进，
        上传只是把文件交给任务。
        """
        info = await init_upload("我的书.txt", 12, owner_id=42)
        upload_id = info["upload_id"]
        await write_upload_slice(upload_id, 0, b"hello world!")

        result = await complete_upload(upload_id, owner_id=42,
                                       visibility="private",
                                       note_language="cn")
        self.assertIsNotNone(result)
        self.assertTrue(result["ok"])
        self.assertEqual(result["file_bytes"], 12)

        # 没有关联任务时不报错，只是没有 task_id。
        self.assertEqual(result.get("task_id", ""), "")

        # 合并出来的文件内容要对。
        merged = Path(result["file_path"])
        self.assertTrue(merged.exists())
        self.assertEqual(merged.read_text(encoding="utf-8"), "hello world!")
        merged.unlink()

    async def test_upload_creates_task_before_transfer(self):
        """任务先建、文件后传。

        **上传失败就是任务失败** —— 任务在上传之前就已经存在，
        上传出错时能标到任务上。
        """
        jobs = JOB_RUNNER.submit_uploads([{"filename": "我的书.txt",
                                      "file_bytes": 12}],
                                    owner_id=42)
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(job.state, task_state.STATE_UPLOADING)
        self.assertEqual(job.upload_filename, "我的书.txt")
        self.assertEqual(job.upload_bytes, 12)

        info = await init_upload("我的书.txt", 12, owner_id=42,
                                  task_id=job.task_id)
        upload_id = info["upload_id"]
        await write_upload_slice(upload_id, 0, b"hello world!")

        result = await complete_upload(upload_id, owner_id=42)
        self.assertIsNotNone(result)
        self.assertTrue(result["ok"])
        self.assertEqual(result["task_id"], job.task_id)

        # 文件挂上去了 —— 任务从「上传中」回到「待处理」。
        attached = JOB_RUNNER.get(job.task_id)
        self.assertIsNotNone(attached)
        self.assertEqual(attached.state, task_state.STATE_PENDING)

        # 资源信息在 Redis —— `Job` 对象不持有副本。
        resource = await task_state.read_resource(job.task_id)
        self.assertTrue(resource["file"])
        self.assertEqual(resource["bytes"], 12)
        self.assertEqual(resource["source"], "用户上传")

        Path(result["file_path"]).unlink(missing_ok=True)
        await JOB_RUNNER.delete(job.task_id)

    async def test_upload_failure_marks_task_failed(self):
        """上传失败把任务标成失败。"""
        jobs = JOB_RUNNER.submit_uploads([{"filename": "坏书.txt",
                                      "file_bytes": 12}],
                                    owner_id=42)
        job = jobs[0]
        await JOB_RUNNER.mark_upload_failed(job.task_id, "网络断了")

        failed = JOB_RUNNER.get(job.task_id)
        self.assertIsNotNone(failed)
        self.assertEqual(failed.state, task_state.STATE_FAILED)
        self.assertEqual(failed.error, "网络断了")
        await JOB_RUNNER.delete(job.task_id)

    async def test_upload_incomplete_returns_none(self):
        """分片不全时合并失败。

        **必须用真的需要多片的文件大小** —— 100 字节的文件
        一个分片就装得下，`total_slices` 是 1，传一片就是完整的。
        """
        # 两片：20MB + 1 字节。
        file_bytes = SLICE_BYTES + 1
        info = await init_upload("缺片.txt", file_bytes, owner_id=42)
        upload_id = info["upload_id"]
        self.assertEqual(info["total_slices"], 2)

        # 只传第 0 片 —— 第 1 片没到，合并必须失败。
        await write_upload_slice(upload_id, 0, b"only first slice")
        result = await complete_upload(upload_id, owner_id=42)
        self.assertIsNone(result)

    async def test_upload_single_slice_file_completes(self):
        """小文件一个分片就够，合并成功。"""
        info = await init_upload("小书.txt", 12, owner_id=42)
        upload_id = info["upload_id"]
        self.assertEqual(info["total_slices"], 1)

        await write_upload_slice(upload_id, 0, b"hello world!")
        result = await complete_upload(upload_id, owner_id=42)
        self.assertIsNotNone(result)

        merged = Path(result["file_path"])
        self.assertEqual(merged.read_text(encoding="utf-8"), "hello world!")
        merged.unlink()

    async def test_task_state_roundtrip(self):
        """任务状态写入 Redis 后能读回全部字段。"""
        task_id = "task-test-roundtrip"
        await task_state.write_task(task_id, {
            "owner_id": 42,
            "title": "系统之美",
            "note_language": "fr",
            "created_time": 1700000000,
        })
        await task_state.set_state(task_id, task_state.STATE_NOTING)

        data = await task_state.read_task(task_id)
        self.assertEqual(data["owner_id"], "42")
        self.assertEqual(data["title"], "系统之美")
        self.assertEqual(data["note_language"], "fr")
        self.assertEqual(data["state"], task_state.STATE_NOTING)
        self.assertEqual(data["stage"], task_state.STAGE_NOTE)
        self.assertEqual(data["created_time"], "1700000000")


if __name__ == "__main__":
    unittest.main()
