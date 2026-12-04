"""数据库层的测试。

**测什么**：
- `upsert_google_user()` 首次插入、再次调用更新同一行（不产生第二条）。
- `fetch_user_by_email()` / `fetch_user_by_id()` 能查到记录。
- 查不到时返回 None。

**测哪个库**：默认用 MySQL 上的 `pawread_test` 库，跑完删除。
这个库不存在时会自动建 —— 但只在本地 MySQL 可连时。
MySQL 不可连时整组测试跳过（标记 SKIPPED），不算失败。

**不碰生产库**：`pawread` 库里的 `user` 表不会被这个测试写入。

运行：

```bash
python3 -m unittest tests.test_db -v
```
"""

import unittest
from unittest import mock

from sqlalchemy import text

from pawread.web import db

#: 测试用的库名。
TEST_DB_NAME = "pawread_test"


def _admin_url():
    """取管理库用的连接 URL（不指定库名）。

    Returns:
        SQLAlchemy 连接 URL。
    """
    base = db.database_url()
    # 把库名换成空 —— 连到 MySQL 服务本身，才能建库。
    head, _, _ = base.rpartition("/")
    return head + "/?charset=utf8mb4"


def _ensure_test_db():
    """确保测试库存在。

    Returns:
        成功返回 True；MySQL 不可连或建库失败返回 False。
    """
    from sqlalchemy import create_engine

    try:
        engine = create_engine(_admin_url(), future=True)
        with engine.connect() as conn:
            conn.execute(text(
                f"CREATE DATABASE IF NOT EXISTS `{TEST_DB_NAME}` "
                "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci"
            ))
            conn.commit()
        engine.dispose()
        return True
    except Exception:
        return False


def _drop_test_db():
    """删掉测试库。

    Returns:
        无。
    """
    from sqlalchemy import create_engine

    try:
        engine = create_engine(_admin_url(), future=True)
        with engine.connect() as conn:
            conn.execute(text(f"DROP DATABASE IF EXISTS `{TEST_DB_NAME}`"))
            conn.commit()
        engine.dispose()
    except Exception:
        pass


class DbTest(unittest.TestCase):
    """数据库层测试。"""

    @classmethod
    def setUpClass(cls):
        """建测试库并把连接指向它。

        Returns:
            无。
        """
        if not _ensure_test_db():
            raise unittest.SkipTest("MySQL 不可连，跳过数据库层测试")
        cls._orig_url = db.database_url
        head, _, _ = cls._orig_url().rpartition("/")
        db.database_url = lambda: head + f"/{TEST_DB_NAME}?charset=utf8mb4"
        db._ENGINE = None

        # 建表。按分号切分执行 —— schema.sql 里只有一条 CREATE TABLE。
        schema = (db.ROOT / "data" / "schema.sql").read_text(encoding="utf-8")
        body = "\n".join(
            line for line in schema.splitlines()
            if not line.strip().startswith("--")
        )
        with db.db_session() as conn:
            for stmt in body.split(";"):
                stmt = stmt.strip()
                if stmt:
                    conn.execute(text(stmt))

    @classmethod
    def tearDownClass(cls):
        """删测试库。

        Returns:
            无。
        """
        db._ENGINE = None
        db.database_url = cls._orig_url
        _drop_test_db()

    def setUp(self):
        """清空表，保证每个用例从空表开始。

        Returns:
            无。
        """
        with db.db_session() as conn:
            conn.execute(text("DELETE FROM `user`"))

    def test_upsert_inserts_then_updates(self):
        """首次插入，再次调用更新同一行。"""
        first = db.upsert_google_user("a@example.com", "Alice", "http://img/1.png")
        self.assertEqual(first["username"], "Alice")
        self.assertEqual(first["profile_picture"], "http://img/1.png")

        second = db.upsert_google_user("a@example.com", "Alice2", "http://img/2.png")
        self.assertEqual(first["id"], second["id"], "重复登录不应产生新行")
        self.assertEqual(second["username"], "Alice2")
        self.assertEqual(second["profile_picture"], "http://img/2.png")

        with db.db_session() as conn:
            count = conn.execute(text("SELECT COUNT(*) FROM `user`")).scalar()
        self.assertEqual(count, 1)

    def test_fetch_by_email_and_id(self):
        """按邮箱与 id 都能查到。"""
        created = db.upsert_google_user("b@example.com", "Bob", "")

        by_email = db.fetch_user_by_email("b@example.com")
        self.assertIsNotNone(by_email)
        self.assertEqual(by_email["username"], "Bob")

        by_id = db.fetch_user_by_id(created["id"])
        self.assertIsNotNone(by_id)
        self.assertEqual(by_id["email"], "b@example.com")

    def test_fetch_missing_returns_none(self):
        """查不到时返回 None。"""
        self.assertIsNone(db.fetch_user_by_email("nobody@example.com"))
        self.assertIsNone(db.fetch_user_by_id(999999))

    def test_username_defaults_to_email_prefix(self):
        """用户名为空时用邮箱前缀。"""
        created = db.upsert_google_user("carol@example.com", "", "")
        self.assertEqual(created["username"], "carol")

    def test_login_service_is_pawread(self):
        """登录来源记为 Pawread。"""
        db.upsert_google_user("d@example.com", "Dave", "", login_service="Pawread")
        with db.db_session() as conn:
            row = conn.execute(
                text("SELECT login_service FROM `user` WHERE email='d@example.com'")
            ).scalar()
        self.assertEqual(row, "Pawread")

    def test_ping(self):
        """连通性探测返回 True。"""
        self.assertTrue(db.ping())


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
        """没显式配置时用 DATABASE_* 四件套拼。"""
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
                             "mysql+pymysql://root:pw@127.0.0.1/pawread?charset=utf8mb4")


if __name__ == "__main__":
    unittest.main()
