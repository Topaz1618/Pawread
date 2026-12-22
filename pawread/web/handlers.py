"""页面 Handler。

三个页面共用同一套外壳（顶栏 + 内容区），只有主体不同。
模板在 `templates_pawread/`。

登录相关路由：
- `/login` —— 发起 Google 授权
- `/user/callback` —— Google 授权回调
- `/user/logout` —— 退出登录
"""

from __future__ import annotations

import json
import os
import secrets
import types
from typing import Any, Dict, Optional

import tornado.template
import tornado.web
from sqlalchemy.exc import SQLAlchemyError

from . import auth, db, experiment, pipeline, video_pipeline, welcome as welcome_service
from .quota import quota_gate


class TornadoErrorBase(tornado.web.RequestHandler):
    """Tornado 内建错误路径的统一兜底。

    `default_handler_class` 与 `static_handler_class` 不继承
    `PageHandler` / `BaseHandler`，未捕获异常时 Tornado 会调用
    `RequestHandler.log_exception` → `send_error(500)`，把原始的
    `500: Internal Server Error` 直接返回给浏览器。这里只覆盖日志钩子，
    把异常记录到服务端日志并按请求类型返回友好响应。

    `log_exception` 不调用 `send_error` 时 Tornado 不会自动写响应，
    所以这里必须自己调用 `write_error(500)`。
    """

    def log_exception(self, typ: type, value: BaseException,
                      tb: Any) -> None:
        """记录异常并输出统一错误页 / JSON。

        Args:
            typ: 异常类型。
            value: 异常实例。
            tb: traceback 对象。

        Returns:
            无。
        """
        from ..logging_util import log as log_event
        log_event("unhandled_exception", path=self.request.path,
                  method=self.request.method, error=f"{typ.__name__}: {value}")
        if self._finished:
            return
        self.write_error(500)

    def write_error(self, status_code: int, **kwargs: Any) -> None:
        """输出不含内部细节的统一错误响应。

        Args:
            status_code: HTTP 状态码。
            **kwargs: Tornado 附加参数，含 `exc_info`。

        Returns:
            无。
        """
        self.set_status(status_code)
        if _is_api_request(self):
            self.set_header("Content-Type", "application/json; charset=UTF-8")
            self.finish({"error_code": "1000",
                         "error_params": {"status": status_code}})
            return
        self.set_header("Content-Type", "text/html; charset=UTF-8")
        self.finish(
            "<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<title>Something went wrong</title></head><body>"
            "<h1>Something went wrong</h1>"
            "<p>Please try again later.</p>"
            "<p><a href=\"/\">Back to Home</a></p>"
            "</body></html>"
        )


def _is_api_request(handler: tornado.web.RequestHandler) -> bool:
    """判断未匹配请求是否属于 API。

    Args:
        handler: 当前请求处理器。

    Returns:
        是 API 请求时返回 `True`。
    """
    return handler.request.path.startswith("/api/")


class PageHandler(TornadoErrorBase):
    """页面基类。

    提供外壳数据与通用渲染。
    """

    #: 页面标识，前端据此高亮导航。
    page = ""

    #: 当前登录用户。`None` 表示未登录。
    current_user: Optional[Dict[str, Any]] = None

    async def prepare(self) -> None:
        """在处理请求前取当前登录用户，并写安全响应头。

        Returns:
            无。
        """
        try:
            self.set_header("X-Content-Type-Options", "nosniff")
            self.set_header("X-Frame-Options", "SAMEORIGIN")
            self.set_header("Referrer-Policy", "same-origin")
        except Exception:
            pass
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


class PrivacyHandler(PageHandler):
    """隐私政策页面（`/privacy`）。"""

    page = "privacy"

    def get(self) -> None:
        """渲染页面。"""
        self.render(self.get_template_name(), **self.shell_data())


class TermsHandler(PageHandler):
    """服务条款页面（`/terms`）。"""

    page = "terms"

    def get(self) -> None:
        """渲染页面。"""
        self.render(self.get_template_name(), **self.shell_data())


class FaqHandler(PageHandler):
    """常见问题页面（`/faq`）。"""

    page = "help"

    def get(self) -> None:
        """渲染页面。"""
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


class VideonotesHandler(PageHandler):
    """视频笔记页（`/videonotes/<video>`）。

    页面主体是 `templates/video.html` 的设计稿，**原文件不改**：
    这里读出 HTML，在 `</body>` 前注入一段
    `window.PAWREAD_VIDEO = {...}`，供页面脚本做视频播放、
    字幕高亮与多语言进度绑定。样式与结构完全由原文件决定。

    **数据来源是 MySQL** —— `video` / `video_transcript` /
    `video_note`，与书籍笔记页读 `book` / `note` 对称。

    **私有视频只有主人能看** —— 公共库的视频任何人都能看。
    """

    page = "videonotes"

    async def get(self, reference: str = "") -> None:
        """渲染页面。

        Args:
            reference: 视频标识，即 `video.id`。空串表示只打开页面。

        Returns:
            无。
        """
        owner_id = int((self.current_user or {}).get("id") or 0)

        video = None
        if reference.strip():
            video = await video_pipeline.resolve_accessible_video(
                reference, owner_id)
            if video is None:
                # 资源不存在和无权访问都保持 404，避免泄露私有视频是否存在。
                # 页面展示统一的 404 状态页，不再走 video.html 的原型外壳。
                self.set_status(404)
                self.render("not_found.html", **self.shell_data(),
                            request_path=self.request.path)
                return

        self._render_video_page(video, not_found=False)

    def _render_video_page(self, video: Optional[Dict[str, Any]],
                           not_found: bool) -> None:
        """读出设计稿并注入页面数据。

        Args:
            video: 视频条目；没有指定视频时为 None。
            not_found: 视频不存在或无权查看。

        Returns:
            无。
        """
        import json

        root = os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))))
        path = os.path.join(root, "templates", "video.html")
        with open(path, "r", encoding="utf-8") as handle:
            html = handle.read()

        payload = {
            "video": video,
            "segments": (video or {}).get("segments") or [],
            "notFound": not_found,
            "user": self.current_user,
            # 顶栏的账号与语言下拉框需要的数据，与 base.html 的上下文一致。
            "avatar": auth.avatar_style(
                (self.current_user or {}).get("name")
                or (self.current_user or {}).get("email", "")),
        }
        # 页面需要的公共脚本与模板页一致：i18n 提供多语言与错误文案，
        # common.js 提供 WebSocket 订阅，header.js 绑定顶栏语言下拉框。
        script = (
            "<script>window.PAWREAD_VIDEO = "
            + json.dumps(payload, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
            + ";</script>\n"
            + '<script src="/static/vendor/marked.min.js"></script>\n'
            + '<script src="/static/vendor/purify.min.js"></script>\n'
            + '<script src="/static/js/common.js"></script>\n'
            + '<script src="/static/js/i18n.js"></script>\n'
            + '<script src="/static/js/header.js"></script>\n'
            + '<script src="/static/js/video.js"></script>\n'
            + ("<script>if (window.PAWREAD_VIDEO && window.PAWREAD_VIDEO.notFound) {"
               "document.addEventListener('DOMContentLoaded', function () {"
               "var main = document.querySelector('main') || document.body;"
               "main.innerHTML = '<div class=\"mx-auto max-w-xl px-6 py-20 text-center\">"
               "<h1 data-i18n=\"notFound.title\" class=\"font-headline-md text-2xl font-bold text-on-surface\"></h1>"
               "<p data-i18n=\"notFound.description\" class=\"mt-3 text-sm text-on-surface-variant\"></p>"
               "<a href=\"/\" class=\"mt-6 inline-block rounded-full bg-obsidian px-5 py-2 text-sm font-semibold text-white\" data-i18n=\"notFound.backHome\"></a>"
               "</div>';"
               "if (window.PawreadI18n) window.PawreadI18n.applyDom(main);"
               "});}</script>\n" if not_found else "")
            + '</body>'
        )
        html = html.replace("</body>", script, 1)
        self.set_header("Content-Type", "text/html; charset=UTF-8")
        self.finish(html)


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
        _cookie_kw = dict(httponly=True, samesite="Lax",
                           secure=(self.request.protocol == "https"))
        self.set_secure_cookie(auth.STATE_COOKIE, state,
                               expires_days=600 / 86400, **_cookie_kw)
        self.set_secure_cookie("pawread_oauth_next", next_url,
                               expires_days=600 / 86400, **_cookie_kw)
        self.redirect(auth.build_authorize_url(state, next_url))


class CallbackHandler(PageHandler):
    """Google 授权回调。

    `GET /user/callback`
    """

    page = "login"

    async def get(self) -> None:
        """处理授权码，换取用户信息并建立会话。

        回调中的任何异常都不能把原始 500 暴露给浏览器，统一跳回首页
        显示本地化的登录失败提示；异常详情只写服务端日志。

        Returns:
            无。
        """
        try:
            await self._handle_callback()
        except Exception as exc:  # noqa: BLE001 - OAuth 失败不能暴露内部异常
            from ..logging_util import log as log_event
            log_event("oauth_callback_error", path=self.request.path,
                      error=f"{type(exc).__name__}: {exc}")
            self.redirect("/?login=failed")

    async def _handle_callback(self) -> None:
        """执行授权码交换、落库与会话签发。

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

        raw_claim = self.get_secure_cookie(welcome_service.CLAIM_COOKIE)
        claim_id = raw_claim.decode("utf-8") if raw_claim else ""
        visitor_id = str(self.get_cookie(experiment.VISITOR_COOKIE, "") or "")
        auth.sign_in(self, record)
        await experiment.record_server_event(
            "login_success", visitor_id=visitor_id,
            user_id=int(record["id"]),
            extra={"source": "oauth_callback"})
        self.clear_cookie(welcome_service.CLAIM_COOKIE)
        if claim_id:
            try:
                await welcome_service.bind_claim_to_user(
                    claim_id, int(record["id"]), quota_gate())
            except Exception as exc:  # noqa: BLE001 - 绑定失败不能阻断登录
                from ..logging_util import log as log_event
                log_event("welcome_bind_failed", user_id=record["id"],
                          error=f"{type(exc).__name__}: {exc}")
        next_url = self.get_secure_cookie("pawread_oauth_next")
        self.clear_cookie("pawread_oauth_next")
        target = next_url.decode("utf-8") if next_url else "/"
        if not target.startswith("/") or target.startswith("//"):
            target = "/"
        if "welcome_pending=1" not in target:
            separator = "&" if "?" in target else "?"
            target = target + separator + "welcome_pending=1"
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


class WelcomeHandler(PageHandler):
    """欢迎礼包页（`/welcome-gift`）。

    页面是 `templates_pawread/token.html`，继承 `base.html` 的外壳。
    动态值（token 数额、倒计时）全部通过模板变量传入，
    登录态由外壳统一渲染。
    """

    page = "welcome"

    def get(self) -> None:
        """渲染页面。

        Returns:
            无。
        """
        token_amount = welcome_service.welcome_token_amount()
        countdown_seconds = welcome_service.countdown_seconds()
        self.render(
            "token.html",
            token_amount_text=f"{token_amount:,}",
            countdown_hours_text=f"{countdown_seconds // 3600:02d}",
            countdown_minutes_text=f"{countdown_seconds % 3600 // 60:02d}",
            countdown_seconds_text=f"{countdown_seconds % 60:02d}",
            countdown_seconds=countdown_seconds,
            **self.shell_data(),
        )


class DesignPageHandler(TornadoErrorBase):
    """设计原型页面。

    **这些页面不是产品的一部分** —— 它们是任务卡片的视觉方案，
    放在仓库根的 `templates/` 目录下，不走 `templates_pawread/`。

    页面文件名限定在白名单内，避免被当成任意文件读取入口。
    """

    #: 允许访问的页面。键是 URL 里的名字，值是 `templates/` 下的文件名。
    ALLOWED = {
        "task4": "task4.html",
        "task5": "task5.html",
        # 视频笔记工作台的页面原型。产品页 `/videonotes` 用它做外壳，
        # 这里保留原样访问，方便对照设计稿。
        "video": "video.html",
        "outoftoken1": "outoftoken1.html",
    }

    async def get(self, page: str) -> None:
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
        self.set_header("Cache-Control", "no-store")
        self.set_header("Content-Type", "text/html; charset=UTF-8")
        self.finish(body)


class NotFoundHandler(TornadoErrorBase):
    """404 兜底。

    API 请求返回 JSON，页面请求返回 HTML 404 模板。
    """

    def prepare(self) -> None:
        """按请求类型设置响应类型。

        Returns:
            无。
        """
        if _is_api_request(self):
            self.set_header("Content-Type", "application/json; charset=UTF-8")
        else:
            self.set_header("Content-Type", "text/html; charset=UTF-8")

    def write_error(self, status_code: int, **kwargs: Any) -> None:
        """Tornado 自动触发的 404 也走统一页面。"""
        if status_code == 404 and not _is_api_request(self):
            self._render_not_found()
            return
        self.set_header("Content-Type", "application/json; charset=UTF-8")
        self.set_status(status_code)
        self.finish({"error": "not found" if status_code == 404 else "error"})

    def _render_not_found(self) -> None:
        """返回 404。

        Returns:
            无。
        """
        self.set_status(404)
        if _is_api_request(self):
            self.set_header("Content-Type", "application/json; charset=UTF-8")
            self.finish('{"error": "not found"}')
            return

        self.set_header("Content-Type", "text/html; charset=UTF-8")
        try:
            self.render(
                "not_found.html",
                page="",
                user=None,
                avatar=auth.avatar_style("Pawread"),
                oauth_enabled=auth.oauth_enabled(),
                nav=[],
                request_path=self.request.path,
            )
        except Exception:
            self.finish(
                "<!DOCTYPE html><html><head><title>404</title></head>"
                "<body><h1>404 - Not Found</h1></body></html>"
            )

    def get(self) -> None:
        """返回 404。

        Returns:
            无。
        """
        self._render_not_found()

    def post(self) -> None:
        """返回 404。

        Returns:
            无。
        """
        self._render_not_found()

    def put(self) -> None:
        """返回 404。

        Returns:
            无。
        """
        self._render_not_found()

    def patch(self) -> None:
        """返回 404。

        Returns:
            无。
        """
        self._render_not_found()

    def delete(self) -> None:
        """返回 404。

        Returns:
            无。
        """
        self._render_not_found()
