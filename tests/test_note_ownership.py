"""笔记归属、名额与可见性级联的测试。

**测什么**：

笔记属于用户自己的 `user_book`，不属于全局 `book`，也不直接属于
物理文件。同一本书、同一种语言：

- 每个用户各自一份笔记，互不覆盖；
- 全局只允许一份**公开**笔记；
- 删除（软删）或改私密释放名额；
- 书从公开改成私密时，该用户的公开笔记级联转私密。

运行：

```bash
python3 -m pytest tests/test_note_ownership.py -v
```
"""

import unittest

from pawread.web import db, pipeline

from tests.test_db import AsyncTestCase


class NoteOwnershipTest(AsyncTestCase):
    """`note` 按用户归属，名额在事务里校验。"""

    async def _make_book_with_version(self):
        """建一本书和一个版本。

        Returns:
            `(book, version)` 两个记录字典。
        """
        book = await db.upsert_book(
            owner_id=7, title="名额测试书", normalized_title="名额测试书")
        version = await db.upsert_book_version(
            book_id=book["id"], owner_id=7, file_path="/tmp/quota.pdf",
            file_sha256="quota-sha", file_format="pdf", language="en")
        return book, version

    async def test_two_users_get_separate_notes(self):
        """两个用户同一本书同一语言 —— 各自一行，互不覆盖。"""
        book, version = await self._make_book_with_version()

        first = await db.claim_note(version["id"], book["id"], 7, "zh")
        second = await db.claim_note(version["id"], book["id"], 8, "zh")

        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(first["user_id"], 7)
        self.assertEqual(second["user_id"], 8)

    async def test_same_user_same_language_reuses_row(self):
        """同一用户重复申请 —— 复用同一行，不新增。"""
        book, version = await self._make_book_with_version()

        first = await db.claim_note(version["id"], book["id"], 7, "zh")
        again = await db.claim_note(version["id"], book["id"], 7, "zh")

        self.assertEqual(first["id"], again["id"])
        self.assertEqual(len(await db.list_notes_for_book(book["id"])), 1)

    async def test_public_note_blocks_others(self):
        """全局已有一份公开笔记时，别人不能再建同语言笔记。"""
        book, version = await self._make_book_with_version()
        public = await db.claim_note(version["id"], book["id"], 7, "zh")
        await db.update_note(public["id"], visibility="public")

        with self.assertRaises(db.NoteQuotaError) as raised:
            await db.claim_note(version["id"], book["id"], 8, "zh")

        self.assertEqual(raised.exception.reason, "public")
        self.assertEqual(raised.exception.holder["id"], public["id"])

    async def test_private_note_does_not_block_others(self):
        """别人的私密笔记不占名额。"""
        book, version = await self._make_book_with_version()
        await db.claim_note(version["id"], book["id"], 7, "zh")

        second = await db.claim_note(version["id"], book["id"], 8, "zh")

        self.assertEqual(second["user_id"], 8)

    async def test_soft_delete_releases_quota(self):
        """软删之后名额释放；重建时复用原行。"""
        book, version = await self._make_book_with_version()
        public = await db.claim_note(version["id"], book["id"], 7, "zh")
        await db.update_note(public["id"], visibility="public",
                             is_deleted=1)

        rebuilt = await db.claim_note(version["id"], book["id"], 7, "zh")

        self.assertEqual(rebuilt["id"], public["id"], "应当复用已软删的行")
        self.assertEqual(rebuilt["is_deleted"], 0)
        self.assertEqual(rebuilt["visibility"], "public")

    async def test_different_languages_are_independent(self):
        """同一用户同一本书，不同语言各一份。"""
        book, version = await self._make_book_with_version()

        chinese = await db.claim_note(version["id"], book["id"], 7, "zh")
        japanese = await db.claim_note(version["id"], book["id"], 7, "ja")

        self.assertNotEqual(chinese["id"], japanese["id"])

    async def test_find_public_note_ignores_private(self):
        """`find_public_note` 只认公开且未删除的。"""
        book, version = await self._make_book_with_version()
        note = await db.claim_note(version["id"], book["id"], 7, "zh")

        self.assertIsNone(await db.find_public_note(book["id"], "zh"))
        await db.update_note(note["id"], visibility="public")
        found = await db.find_public_note(book["id"], "zh")
        self.assertEqual(found["id"], note["id"])


class VisibilityCascadeTest(AsyncTestCase):
    """书转私密时，公开笔记级联转私密。"""

    async def test_book_private_cascades_note_private(self):
        """`user_book.visibility` 公开 → 私密，笔记一并转私密。"""
        book = await db.upsert_book(
            owner_id=7, title="级联测试书", normalized_title="级联测试书")
        await db.link_user_book(7, book["id"], role="creator",
                                visibility="public")
        version = await db.upsert_book_version(
            book_id=book["id"], owner_id=7, file_path="/tmp/cascade.pdf",
            file_sha256="cascade-sha", file_format="pdf", language="en")
        note = await db.claim_note(version["id"], book["id"], 7, "zh")
        await db.update_note(note["id"], visibility="public", status="complete")

        await db.set_user_book_visibility(7, book["id"], "private")

        after = await db.fetch_note(note["id"])
        self.assertEqual(after["visibility"], "private")

    async def test_book_public_does_not_auto_publish_note(self):
        """书转公开不会自动公开笔记 —— 用户没表达这个意愿。"""
        book = await db.upsert_book(
            owner_id=7, title="不自动公开", normalized_title="不自动公开")
        await db.link_user_book(7, book["id"], role="creator",
                                visibility="private")
        version = await db.upsert_book_version(
            book_id=book["id"], owner_id=7, file_path="/tmp/noauto.pdf",
            file_sha256="noauto-sha", file_format="pdf", language="en")
        note = await db.claim_note(version["id"], book["id"], 7, "zh")

        await db.set_user_book_visibility(7, book["id"], "public")

        after = await db.fetch_note(note["id"])
        self.assertEqual(after["visibility"], "private")


class NoteReadableTest(unittest.TestCase):
    """`note_is_readable` 的判定。"""

    def _note(self, **fields):
        """构造一条最小笔记记录。

        Args:
            **fields: 覆盖默认字段。

        Returns:
            笔记记录字典。
        """
        base = {"id": 1, "user_id": 7, "visibility": "private",
                "is_deleted": 0, "contributor_id": 7}
        base.update(fields)
        return base

    def test_owner_can_read_own_private(self):
        """所有者能读自己的私密笔记。"""
        import asyncio
        self.assertTrue(asyncio.run(
            pipeline.note_is_readable(self._note(), 7)))

    def test_other_user_cannot_read_private(self):
        """别人读不到私密笔记。"""
        import asyncio
        self.assertFalse(asyncio.run(
            pipeline.note_is_readable(self._note(), 8)))

    def test_anyone_can_read_public(self):
        """公开笔记谁都能读。"""
        import asyncio
        self.assertTrue(asyncio.run(
            pipeline.note_is_readable(self._note(visibility="public"), 8)))

    def test_deleted_is_never_readable(self):
        """软删的笔记谁都读不到，包括所有者。"""
        import asyncio
        self.assertFalse(asyncio.run(
            pipeline.note_is_readable(self._note(is_deleted=1), 7)))

    def test_public_library_note_private_only_readable_by_owner(self):
        """公共库（所有者 0）的私密笔记只有所有者能读。

        每份笔记独立设置公开或私密，所有者是 0 不代表对所有人公开。
        """
        import asyncio
        note = self._note(user_id=0)
        self.assertTrue(asyncio.run(pipeline.note_is_readable(note, 0)))
        self.assertFalse(asyncio.run(pipeline.note_is_readable(note, 9)))

    def test_public_library_note_public_readable_by_anyone(self):
        """公共库的公开笔记谁都能读。"""
        import asyncio
        note = self._note(user_id=0, visibility="public")
        self.assertTrue(asyncio.run(pipeline.note_is_readable(note, 0)))
        self.assertTrue(asyncio.run(pipeline.note_is_readable(note, 9)))


if __name__ == "__main__":
    unittest.main()
