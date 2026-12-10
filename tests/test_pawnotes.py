"""`/pawnotes` 阅读页的测试。

**测什么**：

1. **侧边栏的数据源是 MySQL，不是 JSON 清单。**
   之前侧边栏读 `data/booklists/personal.json`（候选清单），
   而任务流水线写进的是 MySQL 的 `book` / `note` 表 ——
   两套存储互不相通，处理完成的书在侧边栏里看不到。

2. **书籍标识的规则只有一处。**
   英文书名用 slug，中文书名用 MySQL 的 `book.id`
   （`slugify` 遇到中文会全部丢掉）。侧边栏链接与任务卡片
   上的「查看笔记」必须指向同一个地址。

3. **标识能反查回书。**
   `normalize_title` 把空白去掉但保留下划线，
   `slugify` 把下划线换成连字符 —— 两者对不上，
   反查时两种形态都要试。

4. **访问权限。**
   公共库的书（`owner_id = 0`）任何人都能看，
   别人私有的书看不到。

运行：

```bash
python3 -m pytest tests/test_pawnotes.py -v
```
"""

import unittest
from pathlib import Path

from pawread.booklists import slugify
from pawread.web import db, pipeline
from pawread.web.pipeline import (
    book_is_accessible,
    book_reference,
    normalize_title,
)

from tests.test_db import AsyncTestCase

#: 项目根目录。
ROOT = Path(__file__).resolve().parent.parent

#: 路由所在文件。
APP_PY = ROOT / "pawread" / "web" / "app.py"

#: 前端脚本。
READER_JS = ROOT / "static" / "js" / "reader.js"

#: 任务卡片脚本。
TASK5_JS = ROOT / "static" / "js" / "task5.js"


class BookReferenceTest(unittest.TestCase):
    """书籍标识的生成规则。"""

    def test_english_title_uses_slug(self):
        """英文书名 —— 用 slug。"""
        value = book_reference({"id": 16, "title": "Difficult_Conversations"})
        self.assertEqual(value, "difficult-conversations")

    def test_chinese_title_falls_back_to_id(self):
        """中文书名 —— slug 是空串，退回用 `book.id`。

        **`slugify` 遇到中文会全部丢掉** ——
        没有标识就没法做链接。
        """
        value = book_reference({"id": 15, "title": "系统之美-测试版"})
        self.assertEqual(value, "15")

    def test_slug_is_always_lowercase_hyphen(self):
        """标识不含大写、空格与下划线。"""
        value = book_reference({"id": 1, "title": "Poor Charlie's Almanack"})
        self.assertEqual(value, "poor-charlies-almanack")
        self.assertNotIn(" ", value)
        self.assertNotIn("_", value)
        self.assertEqual(value, value.lower())

    def test_rule_matches_slugify(self):
        """规则与 `slugify` 一致 —— 两处定规则会漂移。"""
        for title in ("Difficult_Conversations", "Poor Charlie's Almanack",
                      "High Output Management", "El Principito"):
            expected = slugify(title) or "7"
            actual = book_reference({"id": 7, "title": title})
            self.assertEqual(actual, expected)


class NormalizeCandidateTest(unittest.TestCase):
    """反查时的候选形态。"""

    def test_underscore_and_hyphen_normalize_differently(self):
        """下划线形态与连字符形态归一后不同。

        **这是反查要试两种形态的原因** ——
        `normalize_title` 去掉空白但保留下划线，
        `slugify` 把下划线换成连字符。
        """
        underscore = normalize_title("difficult_conversations")
        hyphen = normalize_title("difficult-conversations")
        self.assertNotEqual(underscore, hyphen)
        self.assertEqual(underscore, "difficult_conversations")
        self.assertEqual(hyphen, "difficultconversations")

    def test_slug_matches_one_of_the_candidates(self):
        """slug 一定能归一到候选形态之一。"""
        slug = "difficult-conversations"
        candidates = {normalize_title(slug),
                      normalize_title(slug.replace("-", "_"))}
        self.assertIn("difficult_conversations", candidates)


class AccessibilityTest(unittest.TestCase):
    """访问权限判定。"""

    def test_public_library_book_visible_to_everyone(self):
        """公共库的书（`owner_id = 0`）—— 任何人都能看。

        **与 `pipeline.find_public_book` 一致** —— 那里
        也是按 `owner_id` 判定的，不看 `visibility`。
        """
        book = {"id": 16, "owner_id": 0, "visibility": "private"}
        self.assertTrue(book_is_accessible(book, owner_id=0))
        self.assertTrue(book_is_accessible(book, owner_id=99))

    def test_own_private_book_visible_to_owner(self):
        """自己的私有书 —— 主人能看。"""
        book = {"id": 3, "owner_id": 42, "visibility": "private"}
        self.assertTrue(book_is_accessible(book, owner_id=42))

    def test_other_users_private_book_hidden(self):
        """别人的私有书 —— 看不到。"""
        book = {"id": 3, "owner_id": 42, "visibility": "private"}
        self.assertFalse(book_is_accessible(book, owner_id=7))

    def test_anonymous_cannot_see_user_private_books(self):
        """未登录 —— 只看得到公共库。"""
        book = {"id": 3, "owner_id": 42, "visibility": "private"}
        self.assertFalse(book_is_accessible(book, owner_id=0))


class RouteTest(unittest.TestCase):
    """路由。"""

    def setUp(self):
        self.app_source = APP_PY.read_text(encoding="utf-8")

    def test_pawnotes_route_exists(self):
        """`/pawnotes/<book>` 路由存在。"""
        self.assertIn(r'(r"/pawnotes/([^/]+)"', self.app_source)

    def test_old_read_route_removed(self):
        """旧的 `/read/<book>` 路由已删除。"""
        self.assertNotIn(r'(r"/read/([^/]+)"', self.app_source)

    def test_pawnotes_books_api_registered(self):
        """侧边栏的接口已注册。"""
        self.assertIn(r'(r"/api/pawnotes/books"', self.app_source)


class FrontendLinkTest(unittest.TestCase):
    """前端链接指向 `/pawnotes`。"""

    def test_reader_js_links_to_pawnotes(self):
        """侧边栏链接 —— `/pawnotes/`。"""
        source = READER_JS.read_text(encoding="utf-8")
        self.assertIn("/pawnotes/", source)
        self.assertNotIn("/read/", source)

    def test_task5_js_links_to_pawnotes(self):
        """任务卡片的「查看笔记」—— `/pawnotes/`。"""
        source = TASK5_JS.read_text(encoding="utf-8")
        self.assertIn("/pawnotes/", source)
        self.assertNotIn("/read/", source)

    def test_reader_js_uses_pawnotes_books_api(self):
        """侧边栏从 MySQL 那个接口取数。"""
        source = READER_JS.read_text(encoding="utf-8")
        self.assertIn("/api/pawnotes/books", source)


class HomepageRouteTest(unittest.TestCase):
    """阅读首页（`/pawnotes`，不带书名）。"""

    def setUp(self):
        self.app_source = APP_PY.read_text(encoding="utf-8")
        self.handlers_source = (ROOT / "pawread" / "web" / "handlers.py").read_text(
            encoding="utf-8")

    def test_homepage_route_exists(self):
        """`/pawnotes` 路由存在。"""
        self.assertIn(r'(r"/pawnotes", handlers.PawnotesHandler)', self.app_source)

    def test_homepage_route_before_book_route(self):
        """首页路由排在书籍路由之前。

        **Tornado 按顺序匹配** —— `/pawnotes` 必须排在
        `/pawnotes/([^/]+)` 前面，否则会被当成带标识的路由。
        """
        homepage = self.app_source.index(r'(r"/pawnotes", handlers.PawnotesHandler)')
        book = self.app_source.index(r'(r"/pawnotes/([^/]+)", handlers.PawnotesHandler)')
        self.assertLess(homepage, book)

    def test_handler_accepts_empty_reference(self):
        """Handler 允许 `reference` 为空。"""
        self.assertIn("async def get(self, reference: str = \"\")", self.handlers_source)

    def test_homepage_renders_200_not_404(self):
        """首页不是 404。"""
        self.assertIn("if not reference.strip():", self.handlers_source)


class DynamicLoadingTest(unittest.TestCase):
    """侧边栏动态加载 —— 不整页刷新。"""

    def setUp(self):
        self.source = READER_JS.read_text(encoding="utf-8")

    def test_sidebar_links_carry_data_reference(self):
        """侧边栏链接带 `data-reference` —— 点击时据此请求。"""
        self.assertIn("data-reference=", self.source)

    def test_click_is_intercepted(self):
        """点击被 `preventDefault` 拦截。"""
        self.assertIn("event.preventDefault()", self.source)

    def test_history_push_state_used(self):
        """用 `pushState` 同步地址栏。"""
        self.assertIn("history.pushState", self.source)

    def test_popstate_handled(self):
        """监听 `popstate` —— 前进后退能换书。"""
        self.assertIn("addEventListener('popstate'", self.source)

    def test_current_reference_tracks_switching(self):
        """动态切换用独立的当前标识，不依赖 `BOOK_ID`。"""
        self.assertIn("let currentReference = BOOK_ID;", self.source)
        self.assertIn("currentReference = reference;", self.source)

    def test_active_state_uses_current_reference(self):
        """选中态比对的是当前标识。"""
        self.assertIn("b.reference === currentReference", self.source)

    def test_stale_response_is_discarded(self):
        """过期响应被丢弃 —— 快速连点不会内容错乱。"""
        self.assertIn("if (sequence !== requestSequence) return;", self.source)

    def test_sidebar_error_is_reported(self):
        """书单接口失败时给出明确提示，不静默显示空列表。"""
        self.assertIn("reader.loadFailed", self.source)


class EmptyStateTest(unittest.TestCase):
    """没有选中书籍时的空态引导。"""

    def setUp(self):
        self.template = (ROOT / "templates_pawread" / "reader.html").read_text(
            encoding="utf-8")
        self.i18n = (ROOT / "static" / "js" / "i18n.js").read_text(encoding="utf-8")

    def test_template_has_empty_state_container(self):
        """模板里有空态容器与正文容器。"""
        self.assertIn('id="readerEmpty"', self.template)
        self.assertIn('id="mdRoot"', self.template)

    def test_page_title_follows_the_open_book(self):
        """页面标题跟着当前打开的书走。

        **面包屑已经去掉了** —— 标题里还留着书名，
        切书时浏览器标签页上能看出当前读的是哪本。
        """
        self.assertIn("{% block title %}{{ book['title'] if book else 'Pawread' }}{% end %}",
                      self.template)

    def test_empty_state_text_is_i18n_managed(self):
        """引导文案走 i18n，不硬编码在模板里。"""
        self.assertIn('data-i18n="reader.pickBook"', self.template)
        self.assertIn('data-i18n="reader.pickBookHint"', self.template)

    def test_all_languages_have_pick_book_strings(self):
        """七种语言都有引导文案。"""
        for language in ("cn", "en", "es", "de", "ja", "ko", "fr"):
            self.assertIn(f"{language}:", self.i18n)
        self.assertEqual(self.i18n.count("'reader.pickBook'"), 7)
        self.assertEqual(self.i18n.count("'reader.pickBookHint'"), 7)


class AccessibleBooksQueryTest(AsyncTestCase):
    """可访问书籍的查询 —— 真连 MySQL。"""

    async def asyncSetUp(self):
        """建表、清表。

        Returns:
            无。
        """
        await super().asyncSetUp()
        await db.upsert_book(
            owner_id=0, title="公共库之书",
            normalized_title=pipeline.normalize_title("公共库之书"))
        await db.upsert_book(
            owner_id=777, title="我自己的书",
            normalized_title=pipeline.normalize_title("我自己的书"))

    async def test_public_library_book_listed_for_anonymous(self):
        """公共库的书 —— 未登录也看得到。"""
        books = await pipeline.list_accessible_books(owner_id=0)
        titles = [b["title"] for b in books]
        self.assertIn("公共库之书", titles)

    async def test_own_book_listed_for_owner(self):
        """自己的书 —— 主人看得到。"""
        books = await pipeline.list_accessible_books(owner_id=777)
        titles = [b["title"] for b in books]
        self.assertIn("我自己的书", titles)

    async def test_other_users_book_not_listed(self):
        """别人的书 —— 看不到。"""
        books = await pipeline.list_accessible_books(owner_id=888)
        titles = [b["title"] for b in books]
        self.assertNotIn("我自己的书", titles)

    async def test_completed_note_marks_has_note(self):
        """有完成笔记的书 —— `has_note` 为真。

        **这就是之前 `Difficult_Conversations` 看不到的原因** ——
        侧边栏读 JSON 清单算 `has_note`，而不是查 `note` 表。
        """
        book = await db.upsert_book(
            owner_id=0, title="Difficult_Conversations",
            normalized_title=pipeline.normalize_title(
                "Difficult_Conversations"))
        version = await db.upsert_book_version(
            book_id=book["id"], owner_id=0, file_path="/tmp/dc.pdf",
            file_sha256="dc-sha", file_format="pdf", language="en")
        note = await db.upsert_note(book_version_id=version["id"],
                                    book_id=book["id"], language="zh")
        await db.update_note(note["id"], status="complete",
                             file_path="/tmp/dc-note.md")

        books = await pipeline.list_accessible_books(owner_id=0)
        entry = next(b for b in books if b["title"] == "Difficult_Conversations")
        self.assertTrue(entry["has_note"])
        self.assertEqual(entry["note_path"], "/tmp/dc-note.md")

    async def test_incomplete_note_does_not_mark_has_note(self):
        """笔记没完成 —— `has_note` 为假。"""
        book = await db.upsert_book(
            owner_id=0, title="半本书",
            normalized_title=pipeline.normalize_title("半本书"))
        version = await db.upsert_book_version(
            book_id=book["id"], owner_id=0, file_path="/tmp/half.pdf",
            file_sha256="half-sha", file_format="pdf", language="en")
        note = await db.upsert_note(book_version_id=version["id"],
                                    book_id=book["id"], language="zh")
        await db.update_note(note["id"], status="partial")

        books = await pipeline.list_accessible_books(owner_id=0)
        entry = next(b for b in books if b["title"] == "半本书")
        self.assertFalse(entry["has_note"])

    async def test_resolve_accessible_book_by_slug(self):
        """按 slug 能反查回书。"""
        await db.upsert_book(
            owner_id=0, title="Difficult_Conversations",
            normalized_title=pipeline.normalize_title(
                "Difficult_Conversations"))
        found = await pipeline.resolve_accessible_book(
            "difficult-conversations", owner_id=0)
        self.assertIsNotNone(found)
        self.assertEqual(found["title"], "Difficult_Conversations")

    async def test_resolve_accessible_book_by_numeric_id(self):
        """按 MySQL 的 `book.id` 能反查回书。"""
        book = await db.upsert_book(
            owner_id=0, title="系统之美-测试版",
            normalized_title=pipeline.normalize_title("系统之美-测试版"))
        found = await pipeline.resolve_accessible_book(
            str(book["id"]), owner_id=0)
        self.assertIsNotNone(found)
        self.assertEqual(found["title"], "系统之美-测试版")
        # 中文书名的标识是 id。
        self.assertEqual(found["reference"], str(book["id"]))

    async def test_resolve_accessible_book_rejects_invisible(self):
        """看不到的书 —— 解析失败。"""
        book = await db.upsert_book(
            owner_id=777, title="我自己的书",
            normalized_title=pipeline.normalize_title("我自己的书"))
        found = await pipeline.resolve_accessible_book(
            str(book["id"]), owner_id=888)
        self.assertIsNone(found)

    async def test_resolve_accessible_book_rejects_unknown(self):
        """不存在的书 —— 解析失败。"""
        found = await pipeline.resolve_accessible_book(
            "根本不存在这本书", owner_id=0)
        self.assertIsNone(found)


class LibraryEntriesTest(AsyncTestCase):
    """书库页的数据组装：笔记语言、收藏、分类归属。"""

    async def _make_book_with_notes(self, owner_id: int = 0):
        """建一本书，带两个版本的两种语言笔记（一个完成、一个未完成）。

        Args:
            owner_id: 所有者 id。

        Returns:
            `(book, version_en, version_zh, note_zh, note_en_partial)`。
        """
        book = await db.upsert_book(
            owner_id=owner_id, title="Thinking, Fast and Slow",
            normalized_title=pipeline.normalize_title("Thinking, Fast and Slow"),
            author="Daniel Kahneman", visibility="public",
            uploader_id=owner_id)
        version_en = await db.upsert_book_version(
            book_id=book["id"], owner_id=owner_id, file_path="/tmp/tfs.pdf",
            file_sha256="tfs-en", file_format="pdf", language="en",
            page_count=499)
        version_zh = await db.upsert_book_version(
            book_id=book["id"], owner_id=owner_id, file_path="/tmp/tfs-zh.epub",
            file_sha256="tfs-zh", file_format="epub", language="zh",
            page_count=480)
        note_zh = await db.upsert_note(book_version_id=version_zh["id"],
                                       book_id=book["id"], language="zh")
        note_en = await db.upsert_note(book_version_id=version_en["id"],
                                       book_id=book["id"], language="en")
        return book, version_en, version_zh, note_zh, note_en

    async def test_notes_list_only_counts_completed_notes(self):
        """只有「已完成 + 有文件」的笔记算进笔记语言。"""
        book, _, _, note_zh, note_en = await self._make_book_with_notes()
        await db.update_note(note_zh["id"], status="complete",
                             file_path="/tmp/zh.md")
        await db.update_note(note_en["id"], status="partial")

        data = await pipeline.list_library_entries(0)
        entry = next(e for e in data["books"] if e["mysql_id"] == book["id"])
        self.assertEqual(entry["notes"], ["zh"])
        self.assertEqual(entry["source_languages"], ["en", "zh"])
        self.assertEqual(entry["formats"], ["EPUB", "PDF"])
        self.assertEqual(entry["pages"], 499)

    async def test_favorite_and_counts(self):
        """收藏之后进「我的收藏」，计数同步。"""
        book, _, _, _, _ = await self._make_book_with_notes()
        await db.toggle_book_favorite(42, book["id"])

        data = await pipeline.list_library_entries(42)
        entry = next(e for e in data["books"] if e["mysql_id"] == book["id"])
        self.assertTrue(entry["is_favorite"])
        self.assertEqual(data["counts"]["favorites"], 1)

    async def test_soft_deleted_book_leaves_mine(self):
        """转交公共库之后不再算「我的」，也不算「我的上传」。"""
        book, _, _, _, _ = await self._make_book_with_notes(owner_id=42)
        before = await pipeline.list_library_entries(42)
        self.assertEqual(before["counts"]["mine"], 1)
        self.assertEqual(before["counts"]["uploads"], 1)

        await db.transfer_book_to_public(book["id"], 42)
        after = await pipeline.list_library_entries(42)
        self.assertEqual(after["counts"]["mine"], 0)
        self.assertEqual(after["counts"]["uploads"], 0)
        entry = next(e for e in after["books"] if e["mysql_id"] == book["id"])
        self.assertTrue(entry["is_public"])

    async def test_read_note_markdown_by_language(self):
        """按语言读笔记；指定语言没有笔记时返回 None。"""
        import tempfile
        book, _, _, note_zh, _ = await self._make_book_with_notes()
        with tempfile.NamedTemporaryFile("w", suffix=".md",
                                         delete=False) as handle:
            handle.write("# 中文笔记")
            path = handle.name
        await db.update_note(note_zh["id"], status="complete", file_path=path)

        self.assertEqual(await pipeline.read_note_markdown(book["id"], "zh"),
                         "# 中文笔记")
        self.assertIsNone(await pipeline.read_note_markdown(book["id"], "en"))


if __name__ == "__main__":
    unittest.main()
