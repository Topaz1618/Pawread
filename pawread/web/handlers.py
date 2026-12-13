"""页面 Handler。

三个页面共用同一套外壳（顶栏 + 内容区），只有主体不同。
模板在 `templates_pawread/`。

登录相关路由：
- `/login` —— 发起 Google 授权
- `/user/callback` —— Google 授权回调
- `/user/logout` —— 退出登录
"""

from __future__ import annotations

import os
import secrets
from typing import Any, Dict, Optional

import tornado.web
from sqlalchemy.exc import SQLAlchemyError

from . import auth, db, pipeline


class PageHandler(tornado.web.RequestHandler):
    """页面基类。

    提供外壳数据与通用渲染。
    """

    #: 页面标识，前端据此高亮导航。
    page = ""

    #: 当前登录用户。`None` 表示未登录。
    current_user: Optional[Dict[str, Any]] = None

    async def prepare(self) -> None:
        """在处理请求前取当前登录用户。

        Returns:
            无。
        """
        self.current_user = await auth.current_user(self)

    def get_template_name(self) -> str:
        """返回模板名。

        **首页的模板叫 `home.html`** —— 页面标识是 `ingest`
        （沿用旧的操作页标识，导航高亮逻辑不用改），
        但渲染的是 task5 那一版设计。

        Returns:
            模板文件名。
        """
        if self.page == "ingest":
            return "home.html"
        return f"{self.page}.html"

    def shell_data(self) -> Dict[str, Any]:
        """外壳数据。

        Returns:
            所有页面共有的上下文。
        """
        user = self.current_user
        return {
            "page": self.page,
            "user": user,
            "avatar": auth.avatar_style((user or {}).get("name") or (user or {}).get("email", "")),
            "oauth_enabled": auth.oauth_enabled(),
            "nav": [
                {"key": "ingest", "label": "操作", "href": "/",
                 "i18n": "nav.ingest"},
                {"key": "library", "label": "书单", "href": "/library",
                 "i18n": "nav.library"},
                # 阅读入口是 `/pawnotes` —— 全部笔记都在那边。
                {"key": "reader", "label": "阅读", "href": "/pawnotes",
                 "i18n": "nav.reader"},
                {"key": "profile", "label": "用户中心", "href": "/profile",
                 "i18n": "nav.profile"},
            ],
        }


class IngestHandler(PageHandler):
    """首页。

    **整页就是 task5 的设计** —— 输入区（书名 / 本地文件）、
    任务列表、页脚。模板在 `templates_pawread/home.html`。

    行为由 `static/js/task5.js` 驱动：提交走真实后端接口，
    任务状态由 WebSocket 推进。
    """

    page = "ingest"

    def get(self) -> None:
        """渲染页面。

        Returns:
            无。
        """
        self.render(self.get_template_name(), **self.shell_data())


class LibraryHandler(PageHandler):
    """书单页。

    列出全部书，按优先级与状态过滤。
    """

    page = "library"

    def get(self) -> None:
        """渲染页面。

        Returns:
            无。
        """
        self.render(self.get_template_name(), **self.shell_data())


class ProfileHandler(PageHandler):
    """用户中心页面（`/profile`）。

    **未登录也能打开**，但只显示登录引导 —— 模型配置与额度都
    属于具体用户，没有用户就没有可显示的数据。
    """

    page = "profile"

    def get(self) -> None:
        """渲染页面。

        Returns:
            无。
        """
        self.render(self.get_template_name(), **self.shell_data())


class PawnotesHandler(PageHandler):
    """阅读页（`/pawnotes/<book>`）。

    左侧是书单，右侧是渲染后的 Markdown。

    **书单的数据源是 MySQL** —— 任务流水线写进的是
    `book` / `note` 表，读 JSON 清单的话看不到真实处理过的书。

    **书籍标识一律是 `book.id`** —— slug 不唯一，同名不同写法的书
    会生成同一个 slug，按它反查只能打分猜一条。老链接里的 slug
    仍然接受，作为兼容入参。

    **私有书只有主人能看** —— 公共库的书任何人都能看。
    """

    page = "reader"

    async def get(self, reference: str = "") -> None:
        """渲染页面。

        Args:
            reference: 书籍标识 —— 英文书名 slug 或 MySQL `book.id`。
                空串表示阅读首页 —— 只显示书单，右侧是引导。

        Returns:
            无。
        """
        owner_id = int((self.current_user or {}).get("id") or 0)

        # 没有书籍标识 —— 阅读首页，不是 404。
        # 左侧照常列出全部可访问的书，右侧显示「从左侧选一本」的引导。
        if not reference.strip():
            data = self.shell_data()
            for item in data["nav"]:
                if item["key"] == "reader":
                    item["href"] = "/pawnotes"
            self.render(self.get_template_name(), **data,
                        book=None, book_id="", note="")
            return

        book = await pipeline.resolve_accessible_book(reference, owner_id)

        if book is None:
            self.set_status(404)
            self.render(self.get_template_name(), **self.shell_data(),
                        book=None, book_id=reference, note="")
            return

        note = ""
        # 指定语言时读那个语言的笔记；不指定时取最新完成的那条。
        language = self.get_argument("lang", "")
        if book.get("has_note"):
            note = await pipeline.read_note_markdown(
                book["mysql_id"], language,
                owner_id=int((self.current_user or {}).get("id") or 0)) or ""
            if note and language:
                book["note_language"] = language

        data = self.shell_data()
        # 阅读页顶栏的「阅读」项指向当前这本书
        for item in data["nav"]:
            if item["key"] == "reader":
                item["href"] = f"/pawnotes/{book['reference']}"
        self.render(self.get_template_name(), **data,
                    book=book, book_id=book["reference"], note=note)


class LoginHandler(PageHandler):
    """发起 Google 授权。

    `GET /login`
    """

    page = "login"

    def get(self) -> None:
        """跳转 Google 授权页。

        未配置 OAuth 时回到首页，并带上提示参数。

        Returns:
            无。
        """
        if not auth.oauth_enabled():
            self.redirect("/?login=not_configured")
            return

        next_url = self.get_argument("next", "/")
        # 只允许站内跳转，防止开放重定向。
        if not next_url.startswith("/") or next_url.startswith("//"):
            next_url = "/"

        state = secrets.token_urlsafe(24)
        self.set_secure_cookie(auth.STATE_COOKIE, state, expires_days=600 / 86400)
        self.set_secure_cookie("pawread_oauth_next", next_url, expires_days=600 / 86400)
        self.redirect(auth.build_authorize_url(state, next_url))


class CallbackHandler(PageHandler):
    """Google 授权回调。

    `GET /user/callback`
    """

    page = "login"

    async def get(self) -> None:
        """处理授权码，换取用户信息并建立会话。

        Returns:
            无。
        """
        expected = self.get_secure_cookie(auth.STATE_COOKIE)
        self.clear_cookie(auth.STATE_COOKIE)
        returned = self.get_argument("state", "")
        if not expected or not returned or expected.decode("utf-8") != returned:
            self.redirect("/?login=state_mismatch")
            return

        code = self.get_argument("code", "")
        if not code:
            self.redirect("/?login=denied")
            return

        ok, reason, user = await auth.exchange_code(code, returned)
        if not ok or user is None:
            self.redirect(f"/?login=failed&reason={reason}")
            return

        # 落库：首次登录插入，之后按邮箱更新用户名与头像。
        try:
            record = await db.upsert_google_user(
                email=user["email"],
                username=user["name"],
                profile_picture=user.get("picture", ""),
                login_service="Pawread",
            )
        except SQLAlchemyError as exc:
            self.redirect(f"/?login=failed&reason=db_error:{exc.__class__.__name__}")
            return

        auth.sign_in(self, record)
        next_url = self.get_secure_cookie("pawread_oauth_next")
        self.clear_cookie("pawread_oauth_next")
        target = next_url.decode("utf-8") if next_url else "/"
        if not target.startswith("/") or target.startswith("//"):
            target = "/"
        self.redirect(target)


class LogoutHandler(PageHandler):
    """退出登录。

    `GET /user/logout`
    """

    page = "login"

    def get(self) -> None:
        """清会话并回首页。

        Returns:
            无。
        """
        auth.sign_out(self)
        self.redirect("/")


class DesignPageHandler(tornado.web.RequestHandler):
    """设计原型页面。

    **这些页面不是产品的一部分** —— 它们是任务卡片的视觉方案，
    放在仓库根的 `templates/` 目录下，不走 `templates_pawread/`。

    页面文件名限定在白名单内，避免被当成任意文件读取入口。
    """

    #: 允许访问的页面。键是 URL 里的名字，值是 `templates/` 下的文件名。
    ALLOWED = {
        "task4": "task4.html",
        "task5": "task5.html",
    }

    def get(self, page: str) -> None:
        """返回页面。

        Args:
            page: URL 里的页面名。
        """
        filename = self.ALLOWED.get(page)
        if filename is None:
            self.set_status(404)
            self.finish('{"error": "not found"}')
            return

        root = os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))))
        path = os.path.join(root, "templates", filename)
        if not os.path.exists(path):
            self.set_status(404)
            self.finish('{"error": "not found"}')
            return

        with open(path, "r", encoding="utf-8") as handle:
            body = handle.read()
        self.set_header("Content-Type", "text/html; charset=UTF-8")
        self.finish(body)


class NotFoundHandler(tornado.web.RequestHandler):
    """404 兜底。

    API 请求返回 JSON，页面请求返回 HTML。
    """

    def prepare(self) -> None:
        """设置响应类型。

        Returns:
            无。
        """
        self.set_header("Content-Type", "application/json; charset=UTF-8")

    def get(self) -> None:
        """返回 404。

        Returns:
            无。
        """
        self.set_status(404)
        self.finish('{"error": "not found"}')

    def post(self) -> None:
        """返回 404。

        Returns:
            无。
        """
        self.get()
