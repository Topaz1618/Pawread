"""视频侧数据模型与访问层的测试。

**测什么**：
- `video` 按文件 SHA256 去重，重复上传只有一行。
- `user_video` 是幂等关联，可见性与软删独立于其他用户。
- `video_is_accessible` 的访问规则（本人、公共库、他人公开）。
- `video_transcript` 一视频一语言一行，可记录进度。
- `video_segment` 整体替换与按时间排序。
- `claim_video_note` 的名额规则：复用本人笔记、拒绝他人公开笔记、
  复用自己已软删的旧行。
- 任务表 `video_id` / `video_note_id` 两列可写可读，书籍任务保持 NULL。
- `task_state` 的 `transcribe` 阶段与状态映射。

**测哪个库**：与 `tests/test_db.py` 相同，默认用 MySQL 上的
`pawread_test` 库，跑完删除；MySQL 不可连时整组跳过。

运行：

```bash
python3 -m pytest tests/test_video_models.py -v
```
"""

import unittest

from sqlalchemy import text

from pawread.web import db, task_state


async def _ensure_test_db() -> bool:
    """确保测试库存在。

    Returns:
        成功返回 True；MySQL 不可连或建库失败返回 False。
    """
    from sqlalchemy.ext.asyncio import create_async_engine

    base = db.database_url()
    head, _, _ = base.rpartition("/")
    engine = create_async_engine(head + "/?charset=utf8mb4", future=True)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(
                f"CREATE DATABASE IF NOT EXISTS `{TEST_DB_NAME}` "
                "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci"
            ))
        return True
    except Exception:
        return False
    finally:
        await engine.dispose()


async def _drop_test_db() -> None:
    """删掉测试库。

    Returns:
        无。
    """
    from sqlalchemy.ext.asyncio import create_async_engine

    base = db.database_url()
    head, _, _ = base.rpartition("/")
    engine = create_async_engine(head + "/?charset=utf8mb4", future=True)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(f"DROP DATABASE IF EXISTS `{TEST_DB_NAME}`"))
    except Exception:
        pass
    finally:
        await engine.dispose()


TEST_DB_NAME = "pawread_test"


class VideoTestCase(unittest.IsolatedAsyncioTestCase):
    """异步测试基类，建库建表并清空视频相关表。"""

    @classmethod
    def setUpClass(cls):
        """把连接指向测试库。

        Returns:
            无。
        """
        cls._orig_url = db.database_url
        head, _, _ = cls._orig_url().rpartition("/")
        db.database_url = lambda: head + f"/{TEST_DB_NAME}?charset=utf8mb4"
        db._ENGINE = None

    @classmethod
    def tearDownClass(cls):
        """还原连接配置。

        Returns:
            无。
        """
        db._ENGINE = None
        db.database_url = cls._orig_url

    async def asyncSetUp(self):
        """建表并清空表。

        Returns:
            无。
        """
        if not await _ensure_test_db():
            self.skipTest("MySQL 不可连，跳过数据库层测试")

        schema = (db.ROOT / "data" / "schema.sql").read_text(encoding="utf-8")
        body = "\n".join(
            line for line in schema.splitlines()
            if not line.strip().startswith("--")
        )
        async with db.db_session() as conn:
            for stmt in body.split(";"):
                stmt = stmt.strip()
                if stmt:
                    await conn.execute(text(stmt))
            for table in ("task_chunk", "reading_task", "video_segment",
                          "video_note", "video_transcript", "user_video",
                          "video"):
                await conn.execute(text(f"DELETE FROM `{table}`"))

    async def asyncTearDown(self):
        """删测试库。

        Returns:
            无。
        """
        db._ENGINE = None
        await _drop_test_db()


class VideoResourceTest(VideoTestCase):
    """`video` / `user_video` 的测试。"""

    async def test_same_sha256_single_row(self):
        """相同文件内容只落一行，并补全缺失的探测信息。"""
        first = await db.upsert_video(
            1, "demo", file_path="/cas/aa/demo.mp4", file_bytes=10,
            file_sha256="a" * 64, file_format="mp4", duration_ms=0)
        second = await db.upsert_video(
            2, "demo-again", file_path="/cas/aa/demo.mp4", file_bytes=10,
            file_sha256="a" * 64, file_format="mp4", duration_ms=12000,
            width=1280, height=720)
        self.assertEqual(first["id"], second["id"], "同一份文件不应产生新行")
        self.assertEqual(second["duration_ms"], 12000)
        self.assertEqual(second["width"], 1280)

        async with db.db_session() as conn:
            count = (await conn.execute(
                text("SELECT COUNT(*) FROM `video`"))).scalar()
        self.assertEqual(count, 1)

    async def test_different_sha256_two_rows(self):
        """不同内容各自成行。"""
        await db.upsert_video(1, "a", file_sha256="a" * 64)
        await db.upsert_video(1, "b", file_sha256="b" * 64)
        async with db.db_session() as conn:
            count = (await conn.execute(
                text("SELECT COUNT(*) FROM `video`"))).scalar()
        self.assertEqual(count, 2)

    async def test_link_user_video_is_idempotent(self):
        """重复关联只有一行，可见性按最后一次更新。"""
        video = await db.upsert_video(1, "v", file_sha256="c" * 64)
        await db.link_user_video(1, video["id"], role="creator",
                                 visibility="private")
        link = await db.link_user_video(1, video["id"],
                                        visibility="public")
        self.assertEqual(link["visibility"], "public")
        self.assertEqual(link["role"], "creator", "已有行不改角色")

        async with db.db_session() as conn:
            count = (await conn.execute(
                text("SELECT COUNT(*) FROM `user_video`"))).scalar()
        self.assertEqual(count, 1)

    async def test_access_rules(self):
        """本人可访问；公共库人人可访问；他人公开可访问，私密不可。"""
        video = await db.upsert_video(1, "v", file_sha256="d" * 64)
        vid = video["id"]
        await db.link_user_video(1, vid, visibility="private")

        self.assertTrue(await db.video_is_accessible(vid, 1))
        self.assertFalse(await db.video_is_accessible(vid, 2))

        await db.link_user_video(1, vid, visibility="public")
        self.assertTrue(await db.video_is_accessible(vid, 2))

        other = await db.upsert_video(2, "o", file_sha256="e" * 64)
        await db.link_user_video(0, other["id"], visibility="private")
        self.assertTrue(await db.video_is_accessible(other["id"], 99),
                        "公共库条目人人可见")

    async def test_soft_delete_user_video(self):
        """软删只影响自己那一行。"""
        video = await db.upsert_video(1, "v", file_sha256="f" * 64)
        vid = video["id"]
        await db.link_user_video(1, vid)
        async with db.db_session() as conn:
            await conn.execute(text(
                "UPDATE `user_video` SET `is_deleted` = 1 "
                f"WHERE `video_id` = {vid}"))
        self.assertFalse(await db.video_is_accessible(vid, 1),
                         "软删后本人不再可见")
        self.assertIsNotNone(await db.fetch_video(vid), "资源行保留")


class VideoTranscriptTest(VideoTestCase):
    """`video_transcript` / `video_segment` 的测试。"""

    async def test_one_transcript_per_video_language(self):
        """同一视频同一语言只有一行，重复写入是更新。"""
        video = await db.upsert_video(1, "v", file_sha256="1" * 64)
        first = await db.upsert_video_transcript(
            video["id"], "en", source="asr", model_name="small")
        second = await db.upsert_video_transcript(
            video["id"], "en", source="asr", status="partial",
            segment_total=10, segment_done=3)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(second["segment_done"], 3)
        self.assertEqual(second["status"], "partial")

    async def test_list_transcripts_multiple_languages(self):
        """一个视频可以有多语言转录（对应多字幕进度）。"""
        video = await db.upsert_video(1, "v", file_sha256="2" * 64)
        await db.upsert_video_transcript(video["id"], "en")
        await db.upsert_video_transcript(video["id"], "zh",
                                        source="embedded_subtitle")
        rows = await db.list_video_transcripts(video["id"])
        self.assertEqual([r["language"] for r in rows], ["en", "zh"])

    async def test_replace_and_list_segments(self):
        """片段整体替换：旧段不残留，按段序号排序。"""
        video = await db.upsert_video(1, "v", file_sha256="3" * 64)
        transcript = await db.upsert_video_transcript(video["id"], "en")

        await db.replace_video_segments(transcript["id"], [
            {"segment_index": 0, "start_ms": 0, "end_ms": 2000, "text": "hello"},
            {"segment_index": 1, "start_ms": 2000, "end_ms": 4000, "text": "world"},
        ])
        rows = await db.list_video_segments(transcript["id"])
        self.assertEqual([r["text"] for r in rows], ["hello", "world"])

        written = await db.replace_video_segments(transcript["id"], [
            {"segment_index": 0, "start_ms": 500, "end_ms": 900, "text": "redo"},
        ])
        rows = await db.list_video_segments(transcript["id"])
        self.assertEqual(written, 1)
        self.assertEqual(len(rows), 1, "旧段应被清掉")
        self.assertEqual(rows[0]["text"], "redo")


class VideoNoteQuotaTest(VideoTestCase):
    """`claim_video_note` 的名额规则。"""

    async def test_reuse_own_note(self):
        """本人同语言再次申请复用同一行。"""
        video = await db.upsert_video(1, "v", file_sha256="4" * 64)
        first = await db.claim_video_note(video["id"], 1, language="cn")
        second = await db.claim_video_note(video["id"], 1, language="cn")
        self.assertEqual(first["id"], second["id"])

    async def test_reject_when_other_public_note(self):
        """他人已有该语言公开笔记时拒绝。"""
        video = await db.upsert_video(1, "v", file_sha256="5" * 64)
        note = await db.claim_video_note(video["id"], 1, language="cn")
        await db.update_video_note(note["id"], visibility="public")
        with self.assertRaises(db.NoteQuotaError):
            await db.claim_video_note(video["id"], 2, language="cn")

    async def test_other_private_note_does_not_block(self):
        """他人私密笔记不占名额。"""
        video = await db.upsert_video(1, "v", file_sha256="6" * 64)
        await db.claim_video_note(video["id"], 1, language="cn")
        note = await db.claim_video_note(video["id"], 2, language="cn")
        self.assertEqual(note["user_id"], 2)

    async def test_different_language_independent(self):
        """不同语言互不影响。"""
        video = await db.upsert_video(1, "v", file_sha256="7" * 64)
        cn = await db.claim_video_note(video["id"], 1, language="cn")
        en = await db.claim_video_note(video["id"], 1, language="en")
        self.assertNotEqual(cn["id"], en["id"])

    async def test_reuse_soft_deleted_row(self):
        """自己已软删的旧行被复用，不撞唯一键。"""
        video = await db.upsert_video(1, "v", file_sha256="8" * 64)
        note = await db.claim_video_note(video["id"], 1, language="cn")
        await db.update_video_note(note["id"], is_deleted=1)

        again = await db.claim_video_note(video["id"], 1, language="cn")
        self.assertEqual(note["id"], again["id"])
        self.assertEqual(again["is_deleted"], 0)


class TaskLinkTest(VideoTestCase):
    """任务表的视频关联列。"""

    async def test_video_task_fields_roundtrip(self):
        """视频任务可写 video_id / video_note_id。"""
        task = await db.upsert_reading_task(
            "task-video-1", owner_id=1, origin="upload",
            video_id=7, video_note_id=9, stage="transcribe",
            state="transcribing")
        self.assertEqual(task["video_id"], 7)
        self.assertEqual(task["video_note_id"], 9)
        self.assertIsNone(task["book_id"])
        self.assertEqual(task["stage"], "transcribe")

        fetched = await db.fetch_reading_task("task-video-1")
        self.assertEqual(fetched["video_id"], 7)

    async def test_book_task_video_fields_null(self):
        """书籍任务这两列保持 NULL。"""
        task = await db.upsert_reading_task(
            "task-book-1", owner_id=1, book_id=3, note_id=4)
        self.assertIsNone(task["video_id"])
        self.assertIsNone(task["video_note_id"])


class TranscribeStageTest(unittest.TestCase):
    """`task_state` 的阶段映射（不需要数据库）。"""

    def test_transcribe_states_map_to_transcribe_stage(self):
        """转录状态属于 transcribe 阶段。"""
        self.assertEqual(task_state.STATE_STAGE[
            task_state.STATE_TRANSCRIBING], task_state.STAGE_TRANSCRIBE)
        self.assertEqual(task_state.STATE_STAGE[
            task_state.STATE_TRANSCRIBED], task_state.STAGE_TRANSCRIBE)

    def test_stage_progress_keys(self):
        """三个阶段各有独立的进度键。"""
        keys = {
            task_state.stage_progress_key("t", task_state.STAGE_ACQUIRE),
            task_state.stage_progress_key("t", task_state.STAGE_TRANSCRIBE),
            task_state.stage_progress_key("t", task_state.STAGE_NOTE),
        }
        self.assertEqual(len(keys), 3)
        self.assertIsNone(
            task_state.stage_progress_key("t", "unknown-stage"))


if __name__ == "__main__":
    unittest.main()
