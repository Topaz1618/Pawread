"""数据库层的测试。

**测什么**：
- `upsert_google_user()` 首次插入、再次调用更新同一行（不产生第二条）。
- `fetch_user_by_email()` / `fetch_user_by_id()` 能查到记录。
- 查不到时返回 None。
- `book` / `book_version` / `note` 三张表的层级关系：
  一本书可以有多个版本，每个版本每种语言只有一份笔记。

**测哪个库**：默认用 MySQL 上的 `pawread_test` 库，跑完删除。
这个库不存在时会自动建 —— 但只在本地 MySQL 可连时。
MySQL 不可连时整组测试跳过（标记 SKIPPED），不算失败。

**不碰生产库**：`pawread` 库里的表不会被这个测试写入。

运行：

```bash
python3 -m pytest tests/test_db.py -v
```
"""

import asyncio
import os
import unittest
from unittest import mock
from urllib.parse import urlparse

from sqlalchemy import text

from pawread.env import load_env
from pawread.web import db

#: 测试用的库名。
TEST_DB_NAME = "pawread_test"
PRODUCTION_DB_NAME = "pawread"

#: 测试允许连接的主机。远程主机一律拒绝，避免误连共享或生产实例。
ALLOWED_TEST_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _assert_test_database_target() -> None:
    """测试运行前硬校验数据库目标，禁止误连生产库。

    这一层不依赖调用者记忆：只要测试进程准备连接 `pawread`、
    非本地主机或未知库名，就在任何写操作之前直接失败。

    Returns:
        无。

    Raises:
        RuntimeError: 数据库目标不是已确认的本地测试库。
    """
    from pawread.env import get_str

    if not get_str("PAWREAD_ALLOW_DB_TESTS", ""):
        load_env(prefixes=("DATABASE_", "PAWREAD_DATABASE_URL",
                           "PAWREAD_ALLOW_DB_TESTS"))
    url = db.database_url()
    parsed = urlparse(url)
    database = (parsed.path or "").lstrip("/").split("?", 1)[0]
    hostname = parsed.hostname or ""
    if database != TEST_DB_NAME or hostname not in ALLOWED_TEST_HOSTS:
        raise RuntimeError(
            "拒绝运行数据库测试：目标必须是本地测试库 "
            f"{TEST_DB_NAME!r}，当前目标为 host={hostname!r} "
            f"database={database!r}"
        )
    os.environ["PAWREAD_DATABASE_URL"] = url


def _admin_url():
    """取管理库用的连接 URL（不指定库名）。

    **保持异步驱动** —— 项目只装了 `asyncmy`，没装 `pymysql`。
    建库删库都用异步引擎做。

    Returns:
        SQLAlchemy 异步连接 URL。
    """
    base = db.database_url()
    # 把库名换成空 —— 连到 MySQL 服务本身，才能建库。
    head, _, _ = base.rpartition("/")
    return head + "/?charset=utf8mb4"


async def _ensure_test_db():
    """确保测试库存在。

    Returns:
        成功返回 True；MySQL 不可连或建库失败返回 False。
    """
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(_admin_url(), future=True)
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


async def _drop_test_db():
    """删掉测试库。

    Returns:
        无。
    """
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(_admin_url(), future=True)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(f"DROP DATABASE IF EXISTS `{TEST_DB_NAME}`"))
    except Exception:
        pass
    finally:
        await engine.dispose()


class AsyncTestCase(unittest.IsolatedAsyncioTestCase):
    """异步测试基类。

    **为什么用 `IsolatedAsyncioTestCase`**：数据库层全部是
    `async def`，用同步的 `unittest.TestCase` 调不了。
    """

    @classmethod
    def setUpClass(cls):
        """建测试库并把连接指向它。

        Returns:
            无。
        """
        _assert_test_database_target()
        cls._orig_url = db.database_url
        head, _, _ = cls._orig_url().rpartition("/")
        db.database_url = lambda: head + f"/{TEST_DB_NAME}?charset=utf8mb4"
        db._ENGINE = None
        db._SESSION_FACTORY = None

    @classmethod
    def tearDownClass(cls):
        """还原连接配置。

        删库是异步操作，放在 `asyncTearDown` 里做。

        Returns:
            无。
        """
        db._ENGINE = None
        db._SESSION_FACTORY = None
        db.database_url = cls._orig_url

    async def asyncSetUp(self):
        """建表并清空表，保证每个用例从空表开始。

        Returns:
            无。
        """
        if not await _ensure_test_db():
            self.skipTest("MySQL 不可连，跳过数据库层测试")

        # 建表。按分号切分执行 —— schema.sql 里每条 CREATE TABLE
        # 以分号结尾。
        schema = (db.ROOT / "data" / "schema.sql").read_text(
            encoding="utf-8")
        body = "\n".join(
            line for line in schema.splitlines()
            if not line.strip().startswith("--")
        )
        async with db.db_session() as conn:
            for stmt in body.split(";"):
                stmt = stmt.strip()
                if stmt:
                    await conn.execute(text(stmt))
            # 清空全部业务表。只清了 note/book_version/book/user 时，
            # user_book、book_favorite 等表的数据会跨用例累积，
            # 前面的用例留下的一行会让后面的断言多出记录。
            # 子表在前、父表在后，避免外键约束拦截。
            for table in ("video_segment", "video_note", "video_transcript",
                          "user_video", "video", "task_chunk",
                          "reading_task", "book_favorite", "note",
                          "book_version", "user_book", "usage_log",
                          "user_usage", "book", "user"):
                await conn.execute(text(f"DELETE FROM `{table}`"))

    async def asyncTearDown(self):
        """释放连接池。

        **不在这里删库**：每个用例后删掉 `pawread_test`，其他同样指向
        该库的测试类（如页面渲染测试）再连接就会报 Unknown database。
        每个用例的表已在 `asyncSetUp` 里清空，库本身留到进程结束。
        库是本地测试库，与生产库 `pawread` 无关。

        Returns:
            无。
        """
        db._ENGINE = None
        db._SESSION_FACTORY = None


class UserTableTest(AsyncTestCase):
    """`user` 表的测试。"""

    async def test_upsert_inserts_then_updates(self):
        """首次插入，再次调用更新同一行。"""
        first = await db.upsert_google_user("a@example.com", "Alice",
                                            "http://img/1.png")
        self.assertEqual(first["username"], "Alice")
        self.assertEqual(first["profile_picture"], "http://img/1.png")

        second = await db.upsert_google_user("a@example.com", "Alice2",
                                             "http://img/2.png")
        self.assertEqual(first["id"], second["id"], "重复登录不应产生新行")
        self.assertEqual(second["username"], "Alice2")
        self.assertEqual(second["profile_picture"], "http://img/2.png")

        async with db.db_session() as conn:
            count = (await conn.execute(
                text("SELECT COUNT(*) FROM `user`"))).scalar()
        self.assertEqual(count, 1)

    async def test_fetch_by_email_and_id(self):
        """按邮箱与 id 都能查到。"""
        created = await db.upsert_google_user("b@example.com", "Bob", "")

        by_email = await db.fetch_user_by_email("b@example.com")
        self.assertIsNotNone(by_email)
        self.assertEqual(by_email["username"], "Bob")

        by_id = await db.fetch_user_by_id(created["id"])
        self.assertIsNotNone(by_id)
        self.assertEqual(by_id["email"], "b@example.com")

    async def test_fetch_missing_returns_none(self):
        """查不到时返回 None。"""
        self.assertIsNone(await db.fetch_user_by_email("nobody@example.com"))
        self.assertIsNone(await db.fetch_user_by_id(999999))

    async def test_username_defaults_to_email_prefix(self):
        """用户名为空时用邮箱前缀。"""
        created = await db.upsert_google_user("carol@example.com", "", "")
        self.assertEqual(created["username"], "carol")

    async def test_login_service_is_pawread(self):
        """登录来源记为 Pawread。"""
        await db.upsert_google_user("d@example.com", "Dave", "",
                                    login_service="Pawread")
        async with db.db_session() as conn:
            row = (await conn.execute(text(
                "SELECT login_service FROM `user` WHERE email='d@example.com'"
            ))).scalar()
        self.assertEqual(row, "Pawread")


class BookHierarchyTest(AsyncTestCase):
    """`book` / `book_version` / `note` 三张表的层级关系测试。"""

    async def _make_book(self):
        """建一本书。

        Returns:
            书籍记录字典。
        """
        book = await db.upsert_book(
            owner_id=0,
            title="系统之美",
            normalized_title="thinking-in-systems",
            author="Donella Meadows",
            book_language="en",
        )
        await db.link_user_book(0, book["id"])
        return book

    async def test_book_upsert_is_idempotent(self):
        """同一归一书名只保留一条 —— 不看是谁建的。"""
        first = await self._make_book()
        second = await db.upsert_book(
            owner_id=0,
            title="系统之美（重名）",
            normalized_title="thinking-in-systems",
            author="Donella Meadows",
        )
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(await db.list_books_for_owner(0)), 1)

    async def test_same_title_from_two_users_shares_one_book(self):
        """两个人上传同一部作品 —— 只有一条 `book`，两条 `user_book`。

        **这就是合并重复书不会让任何人丢书的原因** —— 归属在关联表里，
        每人一行，各自独立。
        """
        first = await db.upsert_book(owner_id=7, title="共享之书",
                                     normalized_title="共享之书")
        second = await db.upsert_book(owner_id=8, title="共享之书",
                                      normalized_title="共享之书")
        self.assertEqual(first["id"], second["id"])

        await db.link_user_book(7, first["id"], role="creator")
        await db.link_user_book(8, second["id"], role="owner")
        links = await db.list_book_user_books(first["id"])
        self.assertEqual({link["user_id"] for link in links}, {7, 8})

    async def test_book_one_version_per_file(self):
        """一本书可以有多个版本（不同文件）。"""
        book = await self._make_book()
        v1 = await db.upsert_book_version(
            book_id=book["id"], owner_id=0, file_path="books/orig.pdf",
            file_sha256="aaa", file_format="pdf", language="en",
            version_label="英文原版", source_type="downloaded",
            page_count=300)
        v2 = await db.upsert_book_version(
            book_id=book["id"], owner_id=0, file_path="books/cn.pdf",
            file_sha256="bbb", file_format="pdf", language="zh",
            version_label="中译本", source_type="uploaded",
            page_count=250)

        self.assertNotEqual(v1["id"], v2["id"])
        versions = await db.list_book_versions(book["id"])
        self.assertEqual(len(versions), 2)
        self.assertEqual({v["version_label"] for v in versions},
                         {"英文原版", "中译本"})

    async def test_book_version_dedupes_by_sha256(self):
        """同一校验和的文件不新增版本。"""
        book = await self._make_book()
        await db.upsert_book_version(book_id=book["id"], owner_id=0,
                                     file_path="books/orig.pdf",
                                     file_sha256="aaa")
        await db.upsert_book_version(book_id=book["id"], owner_id=0,
                                     file_path="books/orig-copy.pdf",
                                     file_sha256="aaa")
        self.assertEqual(len(await db.list_book_versions(book["id"])), 1)

    async def test_user_verified_version_sorts_first(self):
        """用户认证过的版本排在列表前面。

        **复用时要优先挑用户确认过的那个** —— 系统检索到的源
        默认没认证，用户点过「✓」的才是可信的。
        """
        book = await self._make_book()
        plain = await db.upsert_book_version(
            book_id=book["id"], owner_id=0, file_path="books/plain.pdf",
            file_sha256="plain-sha", language="en")
        confirmed = await db.upsert_book_version(
            book_id=book["id"], owner_id=0, file_path="books/confirmed.pdf",
            file_sha256="confirmed-sha", language="en")

        # 默认都没认证。
        self.assertFalse(plain["user_verified"])
        self.assertFalse(confirmed["user_verified"])

        # 用户确认其中一个。
        marked = await db.mark_version_verified(confirmed["id"])
        self.assertTrue(marked["user_verified"])

        # 认证过的排前面 —— 复用时第一个就是它。
        versions = await db.list_book_versions(book["id"])
        self.assertEqual(versions[0]["id"], confirmed["id"])
        self.assertEqual(versions[1]["id"], plain["id"])

    async def test_mark_version_verified_keeps_other_versions_untouched(self):
        """确认一个版本不影响别的。"""
        book = await self._make_book()
        first = await db.upsert_book_version(
            book_id=book["id"], owner_id=0, file_path="books/a.pdf",
            file_sha256="a-sha", language="en")
        second = await db.upsert_book_version(
            book_id=book["id"], owner_id=0, file_path="books/b.pdf",
            file_sha256="b-sha", language="en")

        await db.mark_version_verified(first["id"])

        self.assertTrue((await db.fetch_book_version(first["id"]))["user_verified"])
        self.assertFalse((await db.fetch_book_version(second["id"]))["user_verified"])

    async def test_mark_version_verified_returns_none_for_missing(self):
        """版本不存在时返回 None，不抛异常。"""
        result = await db.mark_version_verified(99999999)
        self.assertIsNone(result)

    async def test_add_missing_columns_is_idempotent(self):
        """补列是幂等的 —— 跑两次不会出错，也不会重复加。

        **`create_all()` 不会给已存在的表加新字段** ——
        这个函数补的就是那个缺口。
        """
        # 第一次：补齐缺的列。
        first = await db.add_missing_columns()
        # 第二次：什么都缺了，不该再动。
        second = await db.add_missing_columns()
        self.assertEqual(second, [])
        self.assertIsInstance(first, list)

        # 补完之后列确实在，而且 ORM 读得到。
        versions = await db.list_book_versions(
            (await self._make_book())["id"])
        self.assertTrue(all("user_verified" in v for v in versions))

    async def test_user_verified_version_sorts_first(self):
        """用户认证过的版本排在列表前面。

        **系统找到不等于用户认可** —— 默认没认证。
        认证之后排前面，检索命中时优先复用它。
        """
        book = await self._make_book()
        plain = await db.upsert_book_version(
            book_id=book["id"], owner_id=0, file_path="books/plain.pdf",
            file_sha256="plain", language="en")
        confirmed = await db.upsert_book_version(
            book_id=book["id"], owner_id=0, file_path="books/confirmed.pdf",
            file_sha256="confirmed", language="en")

        self.assertFalse(plain["user_verified"])
        self.assertFalse(confirmed["user_verified"])

        marked = await db.mark_version_verified(confirmed["id"])
        self.assertTrue(marked["user_verified"])

        versions = await db.list_book_versions(book["id"])
        self.assertEqual(versions[0]["id"], confirmed["id"])

    async def test_mark_version_verified_keeps_other_rows(self):
        """认证一个版本不影响别的版本。"""
        book = await self._make_book()
        first = await db.upsert_book_version(
            book_id=book["id"], owner_id=0, file_path="books/a.pdf",
            file_sha256="a", language="en")
        second = await db.upsert_book_version(
            book_id=book["id"], owner_id=0, file_path="books/b.pdf",
            file_sha256="b", language="en")

        await db.mark_version_verified(first["id"])

        other = await db.fetch_book_version(second["id"])
        self.assertFalse(other["user_verified"])

    async def test_add_missing_columns_is_idempotent(self):
        """补列可以反复跑 —— 第二次什么都不加。

        **建表函数不会给已存在的表加新字段** —— 这条补的逻辑
        必须在启动时反复调用，所以必须幂等。
        """
        added = await db.add_missing_columns()
        self.assertIsInstance(added, list)
        # 列都齐了 —— 第二次跑什么都不该加。
        again = await db.add_missing_columns()
        self.assertEqual(again, [])

    async def test_add_missing_columns_adds_new_column(self):
        """ORM 里有的、表里没有的列会被补上。"""
        # 造一个「表里有、ORM 里没有」的反面情形：
        # 直接删掉一列，再跑补列逻辑，列应该回来。
        engine = db.get_engine()
        async with engine.begin() as conn:
            await conn.exec_driver_sql(
                "ALTER TABLE `book_version` DROP COLUMN `user_verified`")

        added = await db.add_missing_columns()
        self.assertIn("book_version.user_verified", added)

        async with engine.begin() as conn:
            res = await conn.exec_driver_sql(
                "SHOW COLUMNS FROM `book_version` LIKE 'user_verified'")
            self.assertTrue(res.fetchall())

    async def test_note_one_per_version_per_language(self):
        """每个版本每种语言只有一份笔记。"""
        book = await self._make_book()
        version = await db.upsert_book_version(
            book_id=book["id"], owner_id=0, file_path="books/orig.pdf",
            file_sha256="aaa", language="en")

        cn = await db.upsert_note(book_version_id=version["id"],
                                   book_id=book["id"], language="cn",
                                   contributor_id=42)
        ja = await db.upsert_note(book_version_id=version["id"],
                                   book_id=book["id"], language="ja",
                                   contributor_id=43)
        self.assertNotEqual(cn["id"], ja["id"])

        # 同一用户同书同语言再 upsert 一次 —— 不新增。
        again = await db.upsert_note(book_version_id=version["id"],
                                     book_id=book["id"], language="cn",
                                     contributor_id=42)
        self.assertEqual(cn["id"], again["id"])
        self.assertEqual(len(await db.list_notes_for_book(book["id"])), 2)

    async def test_find_note_by_version_language(self):
        """按版本与语言查笔记 —— 这是「公共库命中」的判定查询。"""
        book = await self._make_book()
        version = await db.upsert_book_version(
            book_id=book["id"], owner_id=0, file_path="books/orig.pdf",
            file_sha256="aaa", language="en")
        await db.upsert_note(book_version_id=version["id"],
                             book_id=book["id"], language="cn",
                             contributor_id=42)

        hit = await db.find_note_by_version_language(version["id"], "cn")
        self.assertIsNotNone(hit)
        self.assertEqual(hit["contributor_id"], 42)

        miss = await db.find_note_by_version_language(version["id"], "en")
        self.assertIsNone(miss)

    async def test_update_note_progress(self):
        """笔记完成度与块数可更新。"""
        book = await self._make_book()
        version = await db.upsert_book_version(
            book_id=book["id"], owner_id=0, file_path="books/orig.pdf",
            file_sha256="aaa", language="en")
        note = await db.upsert_note(book_version_id=version["id"],
                                    book_id=book["id"], language="cn")

        updated = await db.update_note(note["id"], status="complete",
                                       file_path="notes/x.md",
                                       chunk_total=48, chunk_done=48)
        self.assertEqual(updated["status"], "complete")
        self.assertEqual(updated["file_path"], "notes/x.md")
        self.assertEqual(updated["chunk_done"], 48)

        fetched = await db.fetch_note(note["id"])
        self.assertEqual(fetched["status"], "complete")

    async def test_public_book_found_by_title(self):
        """按归一书名能查到作品行。

        **`book` 行不再带可见性** —— 公开与否在 `user_book` 上，
        这里只验证按书名能查到这条作品。
        """
        book = await self._make_book()
        found = await db.find_book_by_title("thinking-in-systems")
        self.assertIsNotNone(found)
        self.assertEqual(found["id"], book["id"])
        # 公共库那行关联存在 —— 这本书对所有人可见。
        link = await db.fetch_user_book(0, book["id"])
        self.assertIsNotNone(link)
        self.assertEqual(link["is_deleted"], 0)


class PingTest(AsyncTestCase):
    """连通性探测。"""

    async def test_ping(self):
        """连通性探测返回 True。"""
        self.assertTrue(await db.ping())


class DatabaseUrlTest(unittest.TestCase):
    """连接 URL 拼装测试。"""

    def test_explicit_url_wins(self):
        """显式配置的 URL 优先。"""
        with mock.patch.object(db, "get_str", side_effect=lambda k, d="": {
            "PAWREAD_DATABASE_URL": "mysql+pymysql://u:p@h/custom?charset=utf8mb4",
        }.get(k, d)):
            self.assertEqual(db.database_url(),
                             "mysql+pymysql://u:p@h/custom?charset=utf8mb4")

    def test_falls_back_to_database_parts(self):
        """没显式配置时用 DATABASE_* 四件套拼。

        **驱动必须是 asyncmy** —— 同步的 pymysql 驱动在异步引擎下
        不可用，四件套拼出来的 URL 一律用异步驱动。
        """
        values = {
            "PAWREAD_DATABASE_URL": "",
            "DATABASE_USERNAME": "root",
            "DATABASE_PASSWORD": "pw",
            "DATABASE_HOSTNAME": "127.0.0.1",
            "DATABASE_NAME": "pawread",
        }
        with mock.patch.object(db, "get_str",
                               side_effect=lambda k, d="": values.get(k, d)):
            self.assertEqual(db.database_url(),
                             "mysql+asyncmy://root:pw@127.0.0.1/pawread?charset=utf8mb4")


class LibraryOperationsTest(AsyncTestCase):
    """书库页的数据库操作：收藏、可见性、软删除。"""

    async def _make_book(self, owner_id: int = 7):
        """建一本属于某个用户的书。

        Args:
            owner_id: 建立这条记录的用户 id。

        Returns:
            书籍记录字典。
        """
        book = await db.upsert_book(
            owner_id=owner_id,
            title="Designing Data-Intensive Applications",
            normalized_title="designing_data_intensive_applications",
            author="Martin Kleppmann",
            uploader_id=owner_id,
        )
        await db.link_user_book(owner_id, book["id"], role="creator")
        return book

    async def test_toggle_favorite_roundtrip(self):
        """收藏 → 取消，两种情况都只留一条记录。"""
        book = await self._make_book()
        self.assertEqual(await db.list_favorite_book_ids(7), [])

        self.assertTrue(await db.toggle_book_favorite(7, book["id"]))
        self.assertEqual(await db.list_favorite_book_ids(7), [book["id"]])

        self.assertFalse(await db.toggle_book_favorite(7, book["id"]))
        self.assertEqual(await db.list_favorite_book_ids(7), [])

    async def test_toggle_favorite_is_per_user(self):
        """收藏属于用户，不是全局的。"""
        book = await self._make_book()
        await db.toggle_book_favorite(7, book["id"])
        self.assertEqual(await db.list_favorite_book_ids(8), [])

    async def test_update_visibility_only_for_own_link(self):
        """只能改自己那条关联的可见性 —— 别人的记录动不了。"""
        book = await self._make_book(owner_id=7)

        self.assertIsNone(
            await db.update_book_visibility(book["id"], 8, "public"))

        updated = await db.update_book_visibility(book["id"], 7, "public")
        self.assertEqual(updated["visibility"], "public")
        # 改的是关联行，不是 `book` 表。
        self.assertEqual(updated["book_id"], book["id"])

    async def test_visibility_is_per_user(self):
        """两个用户对同一本书的可见性各自独立。

        **这是多对多的核心** —— 用户 7 公开自己的关联，
        不影响用户 8 那条仍是私密。
        """
        book = await self._make_book(owner_id=7)
        await db.link_user_book(8, book["id"], visibility="private")

        await db.update_book_visibility(book["id"], 7, "public")

        mine = await db.fetch_user_book(7, book["id"])
        other = await db.fetch_user_book(8, book["id"])
        self.assertEqual(mine["visibility"], "public")
        self.assertEqual(other["visibility"], "private")

    async def test_soft_delete_keeps_data(self):
        """软删只标记关联，不删书和版本。"""
        book = await self._make_book(owner_id=7)
        version = await db.upsert_book_version(
            book_id=book["id"], owner_id=7, file_path="books/ddia.epub",
            file_sha256="ddia", file_format="epub", language="en")

        self.assertIsNone(
            await db.soft_delete_user_book(8, book["id"]))

        deleted = await db.soft_delete_user_book(7, book["id"])
        self.assertEqual(deleted["is_deleted"], 1)

        # 书和版本都还在，只是这个用户的书架里没有它了。
        self.assertIsNotNone(await db.fetch_book(book["id"]))
        moved = await db.fetch_book_version(version["id"])
        self.assertIsNotNone(moved)

    async def test_soft_deleted_book_is_no_longer_mine(self):
        """软删之后这本书不再出现在他的书架里。"""
        book = await self._make_book(owner_id=7)
        await db.soft_delete_user_book(7, book["id"])

        accessible = await db.list_accessible_books(7)
        self.assertFalse(any(b["id"] == book["id"] for b in accessible))

    async def test_restore_brings_book_back(self):
        """恢复软删 —— 书重新出现在他的书架里。"""
        book = await self._make_book(owner_id=7)
        await db.soft_delete_user_book(7, book["id"])
        restored = await db.restore_user_book(7, book["id"])
        self.assertEqual(restored["is_deleted"], 0)

        accessible = await db.list_accessible_books(7)
        self.assertTrue(any(b["id"] == book["id"] for b in accessible))


if __name__ == "__main__":
    unittest.main()
