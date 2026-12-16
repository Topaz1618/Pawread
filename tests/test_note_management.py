"""笔记自身的可见性与删除。

业务逻辑（docs/book-ownership-business-logic.md 第四节）：

- 每份笔记可以独立设置公开或私密。
- 每份笔记可以独立删除。
- 只有笔记创建者可以操作自己的笔记。
- 笔记公开的前提是书籍公开。
- 删除笔记后释放该语言的名额。

这一层只测后端；前端入口还没做。
"""

from pawread.web import db

from tests.test_db import AsyncTestCase


class NoteManagementTest(AsyncTestCase):
    """`set_note_visibility` 与 `soft_delete_note`。"""

    async def _make_note(self, user_id: int = 7,
                         book_visibility: str = "public",
                         language: str = "zh"):
        """建一本书、一个版本、一份笔记。

        Args:
            user_id: 笔记所有者。
            book_visibility: 这个用户在 `user_book` 上的可见性。
            language: 笔记语言。

        Returns:
            `(book, note)`。
        """
        book = await db.upsert_book(
            owner_id=user_id, title="测试之书",
            normalized_title="测试之书")
        await db.link_user_book(user_id, book["id"], role="creator",
                                visibility=book_visibility)
        version = await db.upsert_book_version(
            book_id=book["id"], owner_id=user_id,
            file_path="/tmp/test.pdf", file_sha256=f"sha-{user_id}-{language}",
            file_format="pdf", language="en")
        note = await db.upsert_note(
            book_version_id=version["id"], book_id=book["id"],
            language=language, contributor_id=user_id)
        await db.finalize_note_and_task(
            note["id"], status="complete", chunk_total=1, chunk_done=1)
        note = await db.fetch_note(note["id"])
        return book, note

    async def test_owner_can_publish_when_book_public(self):
        """书籍公开时，笔记可以公开。"""
        _, note = await self._make_note(book_visibility="public")
        updated = await db.set_note_visibility(note["id"], 7, "public")
        self.assertIsNotNone(updated)
        self.assertEqual(updated["visibility"], "public")

    async def test_cannot_publish_when_note_incomplete(self):
        """笔记未完成时不能公开。"""
        _, note = await self._make_note(book_visibility="public")
        await db.upsert_note(
            note["book_version_id"], note["book_id"], 7, note["language"],
            status="noting", chunk_total=10, chunk_done=6)
        with self.assertRaises(db.NoteNotCompleteError):
            await db.set_note_visibility(note["id"], 7, "public")
        self.assertEqual(
            (await db.fetch_note(note["id"]))["visibility"], "private")

    async def test_cannot_publish_when_book_private(self):
        """书籍私密时，笔记不能公开。"""
        _, note = await self._make_note(book_visibility="private")
        with self.assertRaises(db.BookNotPublicError):
            await db.set_note_visibility(note["id"], 7, "public")
        self.assertEqual(
            (await db.fetch_note(note["id"]))["visibility"], "private")

    async def test_cannot_manage_other_users_note(self):
        """别人的笔记改不到、也删不掉。"""
        _, note = await self._make_note(user_id=7,
                                       book_visibility="public")
        self.assertIsNone(
            await db.set_note_visibility(note["id"], 8, "private"))
        self.assertIsNone(await db.soft_delete_note(note["id"], 8))
        self.assertEqual((await db.fetch_note(note["id"]))["is_deleted"], 0)

    async def test_delete_is_soft_and_releases_quota(self):
        """删除是软删，且释放该语言名额。"""
        book, note = await self._make_note(book_visibility="public")
        deleted = await db.soft_delete_note(note["id"], 7)
        self.assertEqual(deleted["is_deleted"], 1)
        self.assertTrue(deleted["deleted_time"])
        # 行还在。
        self.assertIsNotNone(await db.fetch_note(note["id"]))

        # 另一个用户可以用同一语言重新 claim。
        version = await db.upsert_book_version(
            book_id=book["id"], owner_id=8, file_path="/tmp/other.pdf",
            file_sha256="sha-other", file_format="pdf", language="en")
        claimed = await db.claim_note(
            version["id"], book["id"], user_id=8, language="zh")
        self.assertEqual(claimed["user_id"], 8)

    async def test_private_note_keeps_owner_quota(self):
        """私密笔记仍占用创建者该语言的名额。"""
        book, note = await self._make_note(book_visibility="public")
        await db.set_note_visibility(note["id"], 7, "private")
        version = await db.upsert_book_version(
            book_id=book["id"], owner_id=7, file_path="/tmp/second.pdf",
            file_sha256="sha-second", file_format="pdf", language="en")
        # 自己已有该语言笔记（未删）—— claim 复用的是同一行。
        reused = await db.claim_note(
            version["id"], book["id"], user_id=7, language="zh")
        self.assertEqual(reused["id"], note["id"])

    async def test_public_note_blocks_other_users(self):
        """他人已有同语言公开笔记时，另一个用户 claim 被拒。"""
        book, note = await self._make_note(book_visibility="public")
        await db.set_note_visibility(note["id"], 7, "public")
        version = await db.upsert_book_version(
            book_id=book["id"], owner_id=8, file_path="/tmp/u8.pdf",
            file_sha256="sha-u8", file_format="pdf", language="en")
        with self.assertRaises(db.NoteQuotaError):
            await db.claim_note(
                version["id"], book["id"], user_id=8, language="zh")


class FinalizeTest(AsyncTestCase):
    """完成状态与用量在同一个事务里写。"""

    async def test_finalize_writes_note_task_and_usage_together(self):
        """三处一起落：笔记完成、任务完成、用量记账。"""
        from pawread.web import task_state

        book = await db.upsert_book(
            owner_id=7, title="事务之书", normalized_title="事务之书")
        await db.link_user_book(7, book["id"], role="creator")
        version = await db.upsert_book_version(
            book_id=book["id"], owner_id=7, file_path="/tmp/tx.pdf",
            file_sha256="sha-tx", file_format="pdf", language="en")
        note = await db.upsert_note(
            book_version_id=version["id"], book_id=book["id"],
            language="zh", contributor_id=7)
        task_id = "task-finalize"
        await db.upsert_reading_task(task_id, title="事务之书",
                                    owner_id=7, note_id=note["id"],
                                    state="noting")

        usage = {
            "user_id": 7, "task_id": task_id, "title": "事务之书",
            "language": "zh", "models": "qwen-plus",
            "prompt_tokens": 100, "completion_tokens": 50,
            "total_tokens": 150, "cost_micro_cny": 3000,
            "duration_ms": 1200, "book_id": book["id"],
            "used_own_key": False,
        }
        result = await db.finalize_note_and_task(
            note["id"], task_id=task_id, usage=usage,
            file_path="/tmp/tx-note.md", file_bytes=10,
            chunk_total=2, chunk_done=2, contributor_id=7)

        self.assertEqual(result["status"], "complete")
        # 两处状态名必须一致，防止只改一边。
        self.assertEqual(task_state.STATE_NOTED, "noted")
        task = await db.fetch_reading_task(task_id)
        self.assertEqual(task["state"], task_state.STATE_NOTED)
        self.assertEqual(task["progress"], 100)

        # 用量汇总与明细都写进去了。
        totals = await db.get_user_usage(7)
        self.assertEqual(totals["total_tokens"], 150)
        records = await db.list_usage_logs(7)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["task_id"], task_id)

    async def test_finalize_unknown_note_is_noop(self):
        """笔记不存在时什么都不写，返回 None。"""
        self.assertIsNone(await db.finalize_note_and_task(999999))
