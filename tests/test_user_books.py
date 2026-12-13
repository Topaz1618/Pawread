"""`user_book` 多对多归属的测试。

**测什么**：

一部作品被多个用户关联时，`book` 表只有一行，`user_book` 有多行。
每个用户的处置互相独立：

- 用户 A 把书设为公开，用户 B 那条仍是私密；
- 用户 A 把书从书架删掉，用户 B 的书还在；
- 用户 A 删库之后，书本身、版本、笔记、磁盘文件都还在。

**为什么单独一个文件** —— 这套关系决定了「合并重复书会不会让人丢书」。
以前归属写在 `book.owner_id` 上，合并就必然有人失去书；现在归属在中间表里，
每个原所有者各留一条记录，谁也不会丢。

运行：

```bash
python3 -m pytest tests/test_user_books.py -v
```
"""

import unittest

from pawread.web import db, pipeline

from tests.test_db import AsyncTestCase


class UserBookLinkTest(AsyncTestCase):
    """关联行的建立、修改与软删。"""

    async def _make_book(self, creator_id: int = 7):
        """建一本书。

        Args:
            creator_id: 建立这条 `book` 记录的人。

        Returns:
            书籍记录字典。
        """
        return await db.upsert_book(
            owner_id=creator_id,
            title="多对多测试书",
            normalized_title="多对多测试书",
        )

    async def test_link_is_idempotent(self):
        """同一用户对同一本书只有一行。"""
        book = await self._make_book()
        await db.link_user_book(7, book["id"])
        await db.link_user_book(7, book["id"], visibility="public")

        links = await db.list_user_books(7)
        self.assertEqual(len(links), 1)
        # 重复关联是「更新原有条目」，不是插一行。
        self.assertEqual(links[0]["visibility"], "public")

    async def test_one_book_many_users(self):
        """一部作品三个人关联 —— 一条 book，三条 user_book。"""
        book = await self._make_book()
        for user_id in (0, 7, 8):
            await db.link_user_book(user_id, book["id"])

        links = await db.list_book_user_books(book["id"])
        self.assertEqual(sorted(link["user_id"] for link in links), [0, 7, 8])

    async def test_soft_delete_does_not_touch_other_users(self):
        """一个人删书，别人的书还在。"""
        book = await self._make_book()
        await db.link_user_book(7, book["id"])
        await db.link_user_book(8, book["id"])

        await db.soft_delete_user_book(7, book["id"])

        self.assertEqual(len(await db.list_user_books(7)), 0)
        self.assertEqual(len(await db.list_user_books(8)), 1)
        self.assertIsNotNone(await db.fetch_book(book["id"]))

    async def test_visibility_does_not_leak_between_users(self):
        """一个人公开，不影响别人那条。"""
        book = await self._make_book()
        await db.link_user_book(7, book["id"])
        await db.link_user_book(8, book["id"])

        await db.set_user_book_visibility(7, book["id"], "public")

        self.assertEqual(
            (await db.fetch_user_book(7, book["id"]))["visibility"],
            "public")
        self.assertEqual(
            (await db.fetch_user_book(8, book["id"]))["visibility"],
            "private")

    async def test_public_link_grants_access_to_everyone(self):
        """有人把书设成公开 —— 所有人都能看。"""
        book = await self._make_book()
        await db.link_user_book(7, book["id"], visibility="public")

        self.assertTrue(await pipeline.book_is_accessible(book, 7))
        self.assertTrue(await pipeline.book_is_accessible(book, 99))
        self.assertTrue(await pipeline.book_is_accessible(book, 0))

    async def test_book_access_user_ids_reports_visibility(self):
        """`book_access_user_ids` 汇总「谁关联了它」，公开的折算成公共库。"""
        book = await self._make_book()
        await db.link_user_book(7, book["id"], visibility="public")
        await db.link_user_book(8, book["id"], visibility="private")

        user_ids = await db.book_access_user_ids(book["id"])
        # 两条关联各自的用户都在里面。
        self.assertIn(7, user_ids)
        self.assertIn(8, user_ids)
        # 7 设为公开 —— 等价于「公共库也能看」，即人人可看。
        self.assertIn(0, user_ids)

    async def test_soft_deleted_link_loses_access(self):
        """软删之后那个用户看不到这本书，别人照看。"""
        book = await self._make_book()
        await db.link_user_book(7, book["id"])
        await db.link_user_book(8, book["id"])

        await db.soft_delete_user_book(7, book["id"])

        self.assertFalse(await pipeline.book_is_accessible(book, 7))
        self.assertTrue(await pipeline.book_is_accessible(book, 8))

    async def test_ensure_book_links_the_second_uploader(self):
        """两个人上传同一本书 —— 自动各有一条关联，book 还是一行。"""
        first = await pipeline.ensure_book(owner_id=7, title="共享作品")
        second = await pipeline.ensure_book(owner_id=8, title="共享作品")

        self.assertEqual(first["id"], second["id"])
        links = await db.list_book_user_books(first["id"])
        self.assertEqual(sorted(link["user_id"] for link in links), [7, 8])

    async def test_ensure_book_marks_creator_and_owner(self):
        """建立记录的人是 creator，后来关联的人是 owner。"""
        book = await pipeline.ensure_book(owner_id=7, title="共享作品")
        await pipeline.ensure_book(owner_id=8, title="共享作品")

        first = await db.fetch_user_book(7, book["id"])
        second = await db.fetch_user_book(8, book["id"])
        self.assertEqual(first["role"], "creator")
        self.assertEqual(second["role"], "owner")


class BookIdentityTest(AsyncTestCase):
    """书的身份是文件内容，不是书名。"""

    async def _make_version(self, title: str, checksum: str) -> dict:
        """按「书名 + 内容」建一本书和一个版本。

        **`match_by_title=False`** 就是 `_persist_book` 拿到文件校验和
        之后的路径：书已按内容确定，不能再看书名复用别的行。

        Args:
            title: 书名。
            checksum: 文件校验和。

        Returns:
            版本记录字典。
        """
        book = await db.upsert_book(
            owner_id=7, title=title,
            normalized_title=pipeline.normalize_title(title),
            match_by_title=False)
        return await db.upsert_book_version(
            book_id=book["id"], owner_id=7, file_path=f"/tmp/{checksum}.pdf",
            file_sha256=checksum, file_format="pdf")

    async def test_same_content_different_title_is_one_book(self):
        """同一内容换个书名上传 —— 按 SHA 命中已有版本，不新建。"""
        first = await self._make_version("The Art of Strategy", "a" * 64)
        second = await self._make_version("The_Art_of_Strategy", "a" * 64)
        found = await db.find_version_by_sha256("a" * 64)

        self.assertIsNotNone(found)
        self.assertEqual(found["id"], first["id"])
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(second["book_id"], first["book_id"])

    async def test_same_title_different_content_is_two_books(self):
        """同名但内容不同 —— 两条独立的书与版本，不能被合并。"""
        first = await self._make_version("System Thinking", "b" * 64)
        second = await self._make_version("System Thinking", "c" * 64)

        self.assertNotEqual(first["book_id"], second["book_id"])
        self.assertNotEqual(first["id"], second["id"])


class MergeOwnershipTest(AsyncTestCase):
    """合并重复书时，每个原所有者都要拿到自己的关联。"""

    async def test_two_book_rows_become_one_with_two_links(self):
        """模拟迁移前后：两条同名 book → 一条 book + 两条 user_book。

        **这就是线上那 9 组重复书的处理方式** —— 保留有版本的那条，
        把另一条的所有者写进 `user_book`，谁也没丢书。
        """
        keep = await db.upsert_book(owner_id=8, title="Never_Split",
                                    normalized_title="neversplit")
        removed = await db.upsert_book(owner_id=7, title="Never_Split",
                                       normalized_title="neversplit")
        self.assertEqual(keep["id"], removed["id"])

        await db.link_user_book(8, keep["id"], role="creator")
        await db.link_user_book(7, keep["id"], role="owner")

        links = await db.list_book_user_books(keep["id"])
        self.assertEqual(sorted(link["user_id"] for link in links), [7, 8])
        # 两个人都能看到这本书。
        self.assertTrue(await pipeline.book_is_accessible(keep, 7))
        self.assertTrue(await pipeline.book_is_accessible(keep, 8))

    async def test_public_book_keeps_public_path_after_merge(self):
        """公共库那条关联保留 —— 匿名访问路径不消失。

        **`Games_People_Play` 就是这种情况** —— 保留的是用户 7 的那条，
        公共库那条如果没有被搬过来，匿名用户就再也看不到它。
        """
        book = await db.upsert_book(owner_id=7, title="Games_People_Play",
                                    normalized_title="gamespeopleplay")
        await db.link_user_book(7, book["id"], role="creator")
        await db.link_user_book(0, book["id"], role="owner",
                                visibility="public")

        self.assertTrue(await pipeline.book_is_accessible(book, 0))
        self.assertTrue(await pipeline.book_is_accessible(book, 12345))

        accessible = await pipeline.list_accessible_books(owner_id=0)
        entry = next(e for e in accessible if e["mysql_id"] == book["id"])
        self.assertTrue(entry["is_public"])
        self.assertFalse(entry["is_mine"])


if __name__ == "__main__":
    unittest.main()
