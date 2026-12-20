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
from unittest import mock
from pathlib import Path
from typing import Dict, List, Optional

from pawread.booklists import slugify
from pawread.web import db, pipeline, task_state
from pawread.web.pipeline import (
    book_is_accessible,
    book_reference,
    normalize_title,
    title_keys,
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

    def test_identifier_is_always_book_id(self):
        """标识一律是 `book.id`。

        **slug 不唯一** —— `The Art of Strategy` 与
        `The_Art_of_Strategy` 生成的 slug 完全相同，按 slug
        反查只能靠打分猜一条，猜错就打开另一本书、看不到那本书
        上挂的笔记。改用主键后这个问题不存在。
        """
        self.assertEqual(
            book_reference({"id": 16, "title": "Difficult_Conversations"}),
            "16")
        self.assertEqual(
            book_reference({"id": 47, "title": "The Art of Strategy"}), "47")
        self.assertEqual(
            book_reference({"id": 57, "title": "The_Art_of_Strategy"}), "57")

    def test_chinese_title_also_uses_id(self):
        """中文书名同样用 `book.id`。"""
        value = book_reference({"id": 15, "title": "系统之美-测试版"})
        self.assertEqual(value, "15")

    def test_two_books_with_same_slug_get_distinct_references(self):
        """同名两条 book 的标识必须不同。

        **这是修过缺陷的回归测试** —— 两条记录以前都返回
        `the-art-of-strategy`，链接无法区分，下游按 slug 反查
        只能挑一条，另一条的笔记永远看不到。
        """
        first = book_reference({"id": 47, "title": "The Art of Strategy"})
        second = book_reference({"id": 57, "title": "The_Art_of_Strategy"})
        self.assertNotEqual(first, second)

    def test_missing_id_returns_empty(self):
        """没有 id 时返回空串 —— 调用方据此不渲染链接。"""
        self.assertEqual(book_reference({"title": "No Id Here"}), "")


class NormalizeCandidateTest(unittest.TestCase):
    """反查时的候选形态。"""

    def test_underscore_and_hyphen_normalize_identically(self):
        """下划线形态与连字符形态归一后**一致**。

        **这是修过的缺陷** —— 旧规则保留下划线、删掉连字符，
        于是 `The_Art_of_Strategy` 与 `The Art of Strategy`
        归一结果不同，同一本书在 `book` 表里被建成两条记录，
        阅读页只能解析到其中一条，另一条的任务在版本下拉里消失。
        现在两者都归到同一个键。
        """
        underscore = normalize_title("difficult_conversations")
        hyphen = normalize_title("difficult-conversations")
        self.assertEqual(underscore, hyphen)
        self.assertEqual(underscore, "difficultconversations")

    def test_slug_matches_one_of_the_candidates(self):
        """slug 一定能归一到候选形态之一。

        **迁移期内两种键都要能查到** —— 库里存量行的
        `normalized_title` 按旧规则算，新行的按新规则算。
        `title_keys` 把两套规则的结果都展开，保证老行不会被漏掉。
        """
        slug = "difficult-conversations"
        keys = title_keys(slug)
        self.assertIn("difficultconversations", keys)
        self.assertIn("difficult_conversations", keys)


class AccessibilityTest(AsyncTestCase):
    """访问权限判定 —— 判据是 `user_book`，不是 `book.owner_id`。"""

    async def _make_book(self, creator_id: int = 0,
                         links: Optional[List[Dict]] = None) -> Dict:
        """建一本书并写入指定的书架条目。

        Args:
            creator_id: 建立这条 `book` 记录的人。
            links: 要写入的 `user_book` 行，每项 `{user_id, visibility}`。

        Returns:
            书籍记录字典。
        """
        book = await db.upsert_book(
            owner_id=creator_id,
            title="权限测试书",
            normalized_title="权限测试书",
        )
        for link in (links or []):
            await db.link_user_book(link["user_id"], book["id"],
                                    visibility=link.get("visibility",
                                                        "private"))
        return book

    async def test_public_library_book_visible_to_everyone(self):
        """公共库条目（`user_id = 0`）—— 任何人都能看。"""
        book = await self._make_book(0, [{"user_id": 0,
                                          "visibility": "private"}])
        self.assertTrue(await book_is_accessible(book, owner_id=0))
        self.assertTrue(await book_is_accessible(book, owner_id=99))

    async def test_own_private_book_visible_to_owner(self):
        """自己有书架条目 —— 能看。"""
        book = await self._make_book(42, [{"user_id": 42,
                                           "visibility": "private"}])
        self.assertTrue(await book_is_accessible(book, owner_id=42))

    async def test_other_users_private_book_hidden(self):
        """别人私有的条目 —— 看不到。"""
        book = await self._make_book(42, [{"user_id": 42,
                                           "visibility": "private"}])
        self.assertFalse(await book_is_accessible(book, owner_id=7))

    async def test_anonymous_cannot_see_user_private_books(self):
        """未登录 —— 只看得到公共库。"""
        book = await self._make_book(42, [{"user_id": 42,
                                           "visibility": "private"}])
        self.assertFalse(await book_is_accessible(book, owner_id=0))

    async def test_shared_book_keeps_every_owner(self):
        """两个人关联同一本书 —— 两个人都能看，各有一条自己的记录。

        **这就是 `user_book` 要解决的问题** —— 合并重复 `book` 行时，
        每个原所有者都要拿到自己那条关联，谁也没丢书。
        """
        book = await self._make_book(8, [
            {"user_id": 0, "visibility": "private"},
            {"user_id": 8, "visibility": "private"},
            {"user_id": 7, "visibility": "public"},
        ])
        self.assertTrue(await book_is_accessible(book, owner_id=0))
        self.assertTrue(await book_is_accessible(book, owner_id=8))
        self.assertTrue(await book_is_accessible(book, owner_id=7))
        # 用户 7 设为公开之后，别人也能看到它。
        self.assertTrue(await book_is_accessible(book, owner_id=99))
        self.assertEqual(len(await db.list_book_user_books(book["id"])), 3)

    async def test_soft_delete_only_affects_own_link(self):
        """软删只影响自己那条记录，别人的书还在。"""
        book = await self._make_book(8, [
            {"user_id": 8, "visibility": "private"},
            {"user_id": 7, "visibility": "private"},
        ])
        await db.soft_delete_user_book(8, book["id"])
        self.assertFalse(await book_is_accessible(book, owner_id=8))
        self.assertTrue(await book_is_accessible(book, owner_id=7))
        # 书本身还在，只是用户 8 的书架里没有它了。
        self.assertIsNotNone(await db.fetch_book(book["id"]))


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


class HeaderProfileLinkTest(unittest.TestCase):
    """所有页面的顶栏账号区都显示用户头像，并能进入个人资料页。"""

    def test_shared_headers_use_avatar_and_profile_link(self):
        """base / 首页 / 阅读页的共享 header 不能再出现固定星星头像。"""
        for name in ("base.html", "home.html", "reader.html"):
            source = (ROOT / "templates_pawread" / name).read_text(
                encoding="utf-8")
            with self.subTest(template=name):
                self.assertNotIn("nights_stay", source)
                self.assertIn('href="/profile" role="menuitem"', source)
                self.assertIn("user['picture']", source)
                self.assertIn("data-i18n=\"header.personalWorkspace\"", source)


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
        self.assertIn("{% block title %}{{ book['title'].replace('_', ' ') if book else 'Pawread' }}{% end %}",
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


class SidebarTaskProgressTest(unittest.IsolatedAsyncioTestCase):
    """侧边栏进度的来源。"""

    async def test_live_progress_overrides_persisted_value(self):
        """Redis 有实时值时覆盖 MySQL 的旧值。"""
        task = {"id": "task-live", "task_id": "task-live",
                "progress": 40}
        with mock.patch.object(task_state, "read_progress",
                               new=mock.AsyncMock(return_value=71)):
            value = await pipeline.sidebar_task_progress(task)
        self.assertEqual(value, 71)

    async def test_persisted_value_is_fallback(self):
        """Redis 没有记录时用 MySQL 的值。"""
        task = {"id": "task-offline", "task_id": "task-offline",
                "progress": 40}
        with mock.patch.object(task_state, "read_progress",
                               new=mock.AsyncMock(return_value=None)):
            value = await pipeline.sidebar_task_progress(task)
        self.assertEqual(value, 40)

    async def test_live_progress_is_clamped(self):
        """Redis 值越界时夹到 0–100。"""
        task = {"id": "task-invalid", "task_id": "task-invalid",
                "progress": 40}
        with mock.patch.object(task_state, "read_progress",
                               new=mock.AsyncMock(return_value=250)):
            value = await pipeline.sidebar_task_progress(task)
        self.assertEqual(value, 100)


class AccessibleBooksQueryTest(AsyncTestCase):
    """可访问书籍的查询 —— 真连 MySQL。"""

    async def asyncSetUp(self):
        """建表、清表。

        Returns:
            无。
        """
        await super().asyncSetUp()
        public_book = await db.upsert_book(
            owner_id=0, title="公共库之书",
            normalized_title=pipeline.normalize_title("公共库之书"))
        await db.link_user_book(0, public_book["id"])
        own_book = await db.upsert_book(
            owner_id=777, title="我自己的书",
            normalized_title=pipeline.normalize_title("我自己的书"))
        await db.link_user_book(777, own_book["id"], role="creator")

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
        await db.link_user_book(0, book["id"])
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
        await db.link_user_book(0, book["id"])
        version = await db.upsert_book_version(
            book_id=book["id"], owner_id=0, file_path="/tmp/half.pdf",
            file_sha256="half-sha", file_format="pdf", language="en")
        note = await db.upsert_note(book_version_id=version["id"],
                                    book_id=book["id"], language="zh")
        await db.update_note(note["id"], status="partial")

        books = await pipeline.list_accessible_books(owner_id=0)
        entry = next(b for b in books if b["title"] == "半本书")
        self.assertFalse(entry["has_note"])

    async def test_in_progress_task_listed_without_note(self):
        """进行中的任务 —— 即使没有完成笔记、没有权限关联，也列出来。

        这就是「创建任务后侧边栏没有书名」的回归测试：
        任务已经写进 `reading_task`，笔记还是 `none`，
        `user_book` 关联也可能还没写。
        """
        book = await db.upsert_book(
            owner_id=0, title="进行中的书",
            normalized_title=pipeline.normalize_title("进行中的书"))
        await db.upsert_reading_task(
            "task-sidebar-running", owner_id=555, submitted_by=555,
            book_id=book["id"], note_language="en", state="noting",
            progress=40)

        books = await pipeline.list_accessible_books(owner_id=555)
        entry = next(b for b in books if b["title"] == "进行中的书")
        self.assertFalse(entry["has_note"])
        self.assertTrue(entry["is_mine"])
        self.assertEqual(entry["in_progress_task"]["task_id"],
                         "task-sidebar-running")
        self.assertEqual(entry["in_progress_task"]["progress"], 40)

    async def test_own_failed_task_listed_with_failed_state(self):
        """自己的失败任务 —— 也显示在侧边栏，并保留 `failed` 状态。"""
        book = await db.upsert_book(
            owner_id=0, title="失败的书",
            normalized_title=pipeline.normalize_title("失败的书"))
        await db.upsert_reading_task(
            "task-sidebar-failed", owner_id=556, submitted_by=556,
            book_id=book["id"], note_language="en", state="failed",
            progress=72)

        books = await pipeline.list_accessible_books(owner_id=556)
        entry = next(b for b in books if b["title"] == "失败的书")
        self.assertTrue(entry["is_mine"])
        self.assertEqual(entry["in_progress_task"]["task_id"],
                         "task-sidebar-failed")
        self.assertEqual(entry["in_progress_task"]["state"], "failed")
        self.assertEqual(entry["in_progress_task"]["progress"], 72)

    async def test_other_users_in_progress_task_not_listed(self):
        """别人提交的进行中任务 —— 不出现。"""
        book = await db.upsert_book(
            owner_id=0, title="别人的进行中",
            normalized_title=pipeline.normalize_title("别人的进行中"))
        await db.upsert_reading_task(
            "task-sidebar-other", owner_id=557, submitted_by=557,
            book_id=book["id"], note_language="en", state="noting",
            progress=10)

        books = await pipeline.list_accessible_books(owner_id=558)
        self.assertFalse(any(b["title"] == "别人的进行中" for b in books))

    async def test_video_task_not_listed(self):
        """视频任务 —— 不进书籍侧边栏。

        **书籍任务的 `video_id` 是 0，视频任务才是真正的 id**：
        只判 `NULL` 会把书籍任务也排除掉。
        """
        book = await db.upsert_book(
            owner_id=0, title="视频对应的书",
            normalized_title=pipeline.normalize_title("视频对应的书"))
        await db.upsert_reading_task(
            "task-sidebar-video", owner_id=559, submitted_by=559,
            book_id=book["id"], video_id=1, note_language="en",
            state="noting", progress=10)

        books = await pipeline.list_accessible_books(owner_id=559)
        self.assertFalse(any(b["title"] == "视频对应的书" for b in books))

    async def test_book_task_with_zero_video_id_listed(self):
        """书籍任务 `video_id = 0` —— 照常列出。"""
        book = await db.upsert_book(
            owner_id=0, title="video_id 为零的书",
            normalized_title=pipeline.normalize_title("video_id 为零的书"))
        await db.upsert_reading_task(
            "task-sidebar-zero-video", owner_id=560, submitted_by=560,
            book_id=book["id"], video_id=0, note_language="en",
            state="noting", progress=20)

        books = await pipeline.list_accessible_books(owner_id=560)
        entry = next(b for b in books if b["title"] == "video_id 为零的书")
        self.assertEqual(entry["in_progress_task"]["task_id"],
                         "task-sidebar-zero-video")

    async def test_resolve_accessible_book_by_slug(self):
        """按 slug 能反查回书。"""
        book = await db.upsert_book(
            owner_id=0, title="Difficult_Conversations",
            normalized_title=pipeline.normalize_title(
                "Difficult_Conversations"))
        await db.link_user_book(0, book["id"])
        found = await pipeline.resolve_accessible_book(
            "difficult-conversations", owner_id=0)
        self.assertIsNotNone(found)
        self.assertEqual(found["title"], "Difficult_Conversations")

    async def test_resolve_accessible_book_by_numeric_id(self):
        """按 MySQL 的 `book.id` 能反查回书。"""
        book = await db.upsert_book(
            owner_id=0, title="系统之美-测试版",
            normalized_title=pipeline.normalize_title("系统之美-测试版"))
        await db.link_user_book(0, book["id"])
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
        await db.link_user_book(777, book["id"], role="creator")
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
            author="Daniel Kahneman",
            uploader_id=owner_id)
        await db.link_user_book(owner_id, book["id"],
                                role="creator" if owner_id else "owner",
                                visibility="public")
        version_en = await db.upsert_book_version(
            book_id=book["id"], owner_id=owner_id, file_path="/tmp/tfs.pdf",
            file_sha256="tfs-en", file_format="pdf", language="en",
            page_count=499)
        version_zh = await db.upsert_book_version(
            book_id=book["id"], owner_id=owner_id, file_path="/tmp/tfs-zh.epub",
            file_sha256="tfs-zh", file_format="epub", language="zh",
            page_count=480)
        note_zh = await db.upsert_note(book_version_id=version_zh["id"],
                                       book_id=book["id"], language="zh",
                                       contributor_id=owner_id)
        note_en = await db.upsert_note(book_version_id=version_en["id"],
                                       book_id=book["id"], language="en",
                                       contributor_id=owner_id)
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

    async def test_private_note_language_is_hidden_from_other_viewers(self):
        """私密笔记的语言不能出现在别人的书库角标里。"""
        book, _, _, note_zh, _ = await self._make_book_with_notes(owner_id=8)
        await db.update_note(note_zh["id"], status="complete",
                             file_path="/tmp/zh.md", visibility="private")

        visitor = await pipeline.list_library_entries(42)
        visitor_entry = next(
            e for e in visitor["books"] if e["mysql_id"] == book["id"])
        self.assertEqual(visitor_entry["notes"], [])

        owner = await pipeline.list_library_entries(8)
        owner_entry = next(
            e for e in owner["books"] if e["mysql_id"] == book["id"])
        self.assertEqual(owner_entry["notes"], ["zh"])

        await db.update_note(note_zh["id"], visibility="public")
        public = await pipeline.list_library_entries(42)
        public_entry = next(
            e for e in public["books"] if e["mysql_id"] == book["id"])
        self.assertEqual(public_entry["notes"], ["zh"])

    async def test_favorite_and_counts(self):
        """收藏之后进「我的收藏」，计数同步。"""
        book, _, _, _, _ = await self._make_book_with_notes()
        await db.toggle_book_favorite(42, book["id"])

        data = await pipeline.list_library_entries(42)
        entry = next(e for e in data["books"] if e["mysql_id"] == book["id"])
        self.assertTrue(entry["is_favorite"])
        self.assertEqual(data["counts"]["favorites"], 1)

    async def test_soft_deleted_book_leaves_mine(self):
        """软删之后不再算「我的」，也整本从他的书架消失。

        **只删自己那条 `user_book`** —— `book` 行、版本、笔记都还在，
        但他的书库列表里不该再有它。
        """
        book, _, _, _, _ = await self._make_book_with_notes(owner_id=42)
        before = await pipeline.list_library_entries(42)
        self.assertEqual(before["counts"]["mine"], 1)
        self.assertEqual(before["counts"]["uploads"], 1)

        await db.soft_delete_user_book(42, book["id"])
        after = await pipeline.list_library_entries(42)
        self.assertEqual(after["counts"]["mine"], 0)
        self.assertEqual(after["counts"]["uploads"], 0)
        self.assertFalse(any(e["mysql_id"] == book["id"]
                             for e in after["books"]))

        # 书本身没被删。
        self.assertIsNotNone(await db.fetch_book(book["id"]))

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
