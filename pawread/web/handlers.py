"""页面 Handler。

三个页面共用同一套外壳（顶栏 + 内容区），只有主体不同。
模板在 `templates_pawread/`。

登录相关路由：
- `/login` —— 发起 Google 授权
- `/user/callback` —— Google 授权回调
- `/user/logout` —— 退出登录
"""

from __future__ import annotations

import secrets
from typing import Any, Dict

import tornado.web
from sqlalchemy.exc import SQLAlchemyError

from . import auth, db
from .state import find_book, list_books, read_note


class PageHandler(tornado.web.RequestHandler):
    """页面基类。

    提供外壳数据与通用渲染。
    """

    #: 页面标识，前端据此高亮导航。
    page = ""

    def get_template_name(self) -> str:
        """返回模板名。

        Returns:
            模板文件名。
        """
        return f"{self.page}.html"

    def shell_data(self) -> Dict[str, Any]:
        """外壳数据。

        Returns:
            所有页面共有的上下文。
        """
        user = auth.current_user(self)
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
                {"key": "reader", "label": "阅读", "href": "/library",
                 "i18n": "nav.reader"},
            ],
        }


class IngestHandler(PageHandler):
    """操作页。

    上半部分是一个 textarea 提交书名，下半部分显示队列。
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


class ReaderHandler(PageHandler):
    """阅读页。

    左侧是书名列表，右侧是渲染后的 Markdown。
    """

    page = "reader"

    def get(self, book_id: str) -> None:
        """渲染页面。

        Args:
            book_id: 条目 id。

        Returns:
            无。
        """
        book = find_book(book_id)
        if book is None:
            self.set_status(404)
            self.render(self.get_template_name(), **self.shell_data(),
                        book=None, book_id=book_id)
            return
        note = read_note(book_id) or ""
        data = self.shell_data()
        # 阅读页顶栏的「阅读」项指向当前这本书
        for item in data["nav"]:
            if item["key"] == "reader":
                item["href"] = f"/read/{book_id}"
        self.render(self.get_template_name(), **data,
                    book=book, book_id=book_id, note=note)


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

    def get(self) -> None:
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

        ok, reason, user = auth.exchange_code(code, returned)
        if not ok or user is None:
            self.redirect(f"/?login=failed&reason={reason}")
            return

        # 落库：首次登录插入，之后按邮箱更新用户名与头像。
        try:
            record = db.upsert_google_user(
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
