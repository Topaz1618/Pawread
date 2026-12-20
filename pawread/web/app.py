"""Tornado 应用与路由。

三个页面：
- `/` —— 操作页，提交书单、查看队列
- `/library` —— 书单页，过滤与浏览全部书
- `/pawnotes` —— 阅读首页，只列书单
- `/pawnotes/<book>` —— 阅读页，侧边栏 + Markdown 渲染

一组 JSON API 与一个 WebSocket：
- `/api/ingest` —— 提交书单
- `/api/jobs` —— 队列快照
- `/api/books` —— 书单 + 状态
- `/api/books/<book_id>` —— 单本详情
- `/api/notes/<book_id>` —— 笔记 Markdown 原文
- `/api/notes/<book_id>/progress` —— 保存阅读位置
- `/ws/jobs` —— 实时进度推送
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict

import tornado.web

from . import api, auth, handlers
from .jobs import JOB_RUNNER
from .state import migrate_manifest
from ..logging_util import log as log_event


class _NoCacheStaticHandler(tornado.web.StaticFileHandler):
    """不带缓存头的静态文件 Handler。

    **开发期必须禁缓存** —— 浏览器会把 `tailwind-config.js`
    缓存住。之后改了 Tailwind 令牌（`ink`、`rose-accent` 这些），
    页面还是用旧的，颜色全都不对。

    Tornado 自带的 `StaticFileHandler` 只在带 `?v=` 参数时
    才给长缓存；不带参数时返回 `max-age=0`，但浏览器仍会
    用启发式缓存复用旧副本。显式回 `no-store` 才彻底断掉。

    **生产环境要改回去** —— 每个静态文件都不过缓存，
    每次打开页面都要重新下载。正经做法是 `max-age` 加版本号
    参数（见 `docs/todo-pawnotes-followup.md`）。
    """

    def set_extra_headers(self, path: str) -> None:
        """在响应里加上禁缓存头。

        Args:
            path: 静态文件的相对路径。

        Returns:
            无。
        """
        self.set_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.set_header("Pragma", "no-cache")
        self.set_header("Expires", "0")
        self.set_header("X-Content-Type-Options", "nosniff")
        self.set_header("X-Frame-Options", "SAMEORIGIN")
        self.set_header("Referrer-Policy", "same-origin")


def _access_log(handler: tornado.web.RequestHandler) -> None:
    """记一条访问日志。

    **不走 `logging`，走项目的 `logging_util.log`** —— Tornado 默认用
    `access_log.info`，而 `logging` 的 root logger 默认级别是 WARNING，
    INFO 记录会被直接丢掉。实测：服务的日志里只有 404，所有 200 请求
    （含上传的四个接口）一个字都没有。

    **必须写进日志文件** —— 只用 `print` 时，访问日志只进服务进程的
    stdout。服务从 IDE 终端启动时，stdout 在终端里，`logs/pawread.log`
    里一条访问日志都没有。`logging_util.log` 同时写 stdout 与文件，
    与任务日志落在一起，排查时按 `http` 事件名就能筛出来。

    Args:
        handler: 处理完的请求。

    Returns:
        无。
    """
    status = handler.get_status()
    elapsed = 1000.0 * handler.request.request_time()
    log_event("http", status=status,
              method=handler.request.method,
              path=handler.request.path,
              query=handler.request.query or "",
              remote=handler.request.remote_ip or "",
              duration_ms=round(elapsed, 2))


def make_app() -> tornado.web.Application:
    """构造 Tornado 应用。

    Returns:
        应用实例。
    """
    web_dir = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(os.path.dirname(web_dir))
    static_dir = os.path.join(root, "static")
    template_dir = os.path.join(root, "templates_pawread")

    routes = [
        (r"/", handlers.IngestHandler),
        (r"/library", handlers.LibraryHandler),
        (r"/profile", handlers.ProfileHandler),
        (r"/privacy", handlers.PrivacyHandler),
        (r"/terms", handlers.TermsHandler),
        (r"/faq", handlers.FaqHandler),
        (r"/help", handlers.FaqHandler),
        (r"/pawnotes", handlers.PawnotesHandler),
        (r"/pawnotes/([^/]+)", handlers.PawnotesHandler),
        (r"/videonotes", handlers.VideonotesHandler),
        (r"/videonotes/([^/]+)", handlers.VideonotesHandler),
        (r"/login", handlers.LoginHandler),
        (r"/user/callback", handlers.CallbackHandler),
        (r"/user/logout", handlers.LogoutHandler),
        (r"/api/ingest", api.IngestHandler),
        (r"/api/jobs", api.JobsHandler),
        (r"/api/jobs/([^/]+)", api.JobDetailHandler),
        (r"/api/jobs/([^/]+)/confirm", api.JobConfirmHandler),
        (r"/api/jobs/([^/]+)/cancel", api.JobCancelHandler),
        (r"/api/jobs/([^/]+)/resume", api.JobResumeHandler),
        (r"/api/jobs/([^/]+)/delete", api.JobDeleteHandler),
        (r"/api/books", api.BooksHandler),
        (r"/api/books/([^/]+)", api.BookHandler),
        (r"/api/books/([^/]+)/favorite", api.BookFavoriteHandler),
        (r"/api/books/([^/]+)/visibility", api.BookVisibilityHandler),
        (r"/api/books/([^/]+)/delete", api.BookDeleteHandler),
        (r"/api/books/([^/]+)/notes", api.BookNoteHandler),
        (r"/api/library", api.LibraryHandler),
        (r"/api/pawnotes/books", api.PawnotesBooksHandler),
        (r"/api/notes/([^/]+)", api.NoteHandler),
        (r"/api/notes/([^/]+)/live", api.LiveNoteHandler),
        (r"/api/notes/([^/]+)/versions", api.NoteVersionsHandler),
        (r"/api/notes/([^/]+)/progress", api.ProgressHandler),
        (r"/api/notes/([^/]+)/(visibility|delete)", api.NoteManageHandler),
        (r"/api/notes/([^/]+)/like", api.NoteLikeHandler),
        (r"/api/upload/init", api.UploadInitHandler),
        (r"/api/upload/chunk", api.UploadChunkHandler),
        (r"/api/upload/complete", api.UploadCompleteHandler),
        (r"/api/tasks/upload", api.UploadTasksHandler),
        (r"/api/tasks/([^/]+)/upload-failed", api.UploadFailedHandler),
        (r"/api/download/note/([^/]+)", api.NoteDownloadHandler),
        (r"/api/videos/([^/]+)/stream", api.VideoStreamHandler),
        (r"/api/videos/([^/]+)/transcribe", api.VideoTranscribeHandler),
        (r"/api/videos/([^/]+)/transcript", api.VideoTranscriptHandler),
        # 临时测试接口：清空视频的字幕与笔记，见 resetVideoStateBtn。
        (r"/api/videos/([^/]+)/reset-state", api.VideoStateResetHandler),
        (r"/api/video-notes/([^/]+)", api.VideoNoteHandler),
        (r"/api/welcome/offer", api.WelcomeOfferHandler),
        (r"/api/welcome/claim", api.WelcomeClaimHandler),
        (r"/api/welcome/state", api.WelcomeStateHandler),
        (r"/api/welcome/pending-action", api.WelcomePendingActionHandler),
        (r"/api/welcome/consumable", api.WelcomeConsumableHandler),
        (r"/api/welcome/ab/assign", api.WelcomeAbAssignHandler),
        (r"/api/welcome/ab/event", api.WelcomeAbEventHandler),
        (r"/api/quota", api.QuotaHandler),
        (r"/api/test/grant-quota", api.TestGrantQuotaHandler),
        (r"/api/test/welcome-state", api.TestWelcomeStateHandler),
        (r"/api/test/ab-assignment", api.TestAbAssignmentHandler),
        (r"/api/test/ab-assignment/reset", api.TestAbAssignmentResetHandler),
        (r"/api/test/quota-state", api.TestQuotaStateHandler),
        (r"/api/profile", api.ProfileApiHandler),
        (r"/api/profile/test-key", api.TestKeyApiHandler),
        (r"/api/profile/usage", api.UsageApiHandler),
        (r"/ws/jobs", api.JobsSocketHandler),
        # 设计原型页面（不是产品页面）
        (r"/welcome-gift", handlers.WelcomeHandler),
        (r"/design/([a-z0-9_-]+)", handlers.DesignPageHandler),
    ]

    app = tornado.web.Application(
        routes,
        template_path=template_dir,
        static_path=static_dir,
        static_url_prefix="/static/",
        # 静态文件禁缓存 —— 见 `_NoCacheStaticHandler` 的说明。
        static_handler_class=_NoCacheStaticHandler,
        cookie_secret=auth.cookie_secret(),
        default_handler_class=handlers.NotFoundHandler,
        debug=False,
        autoreload=False,
        # 单个分片 20MB，留一点余量给请求头。
        max_body_size=25 * 1024 * 1024,
        # **访问日志必须显式打开** —— Tornado 默认用
        # `access_log.info` 记成功请求，而 `logging` 的 root logger
        # 默认级别是 WARNING，INFO 级别的记录会被直接丢掉。
        # 结果就是：上传的四个接口、一切 200 请求在日志里一个字都没有，
        # 只有 4xx/5xx 会出现。排查问题时等于没有日志。
        log_function=_access_log,
    )
    app.settings["static_hash_cache"] = False
    return app


def run(port: int, address: str) -> None:
    """启动服务。

    Args:
        port: 端口。
        address: 绑定地址。
    """
    import asyncio

    migrate_manifest()

    # 事件循环必须先建好，再 listen ——
    # app.listen() 会把 socket 绑到当前事件循环上。
    # 顺序反了的话 socket 在监听，但跑的是另一个循环，请求永远不响应。
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    # 建表 + 补列 —— `create_all()` 不会给已存在的表加新字段。
    async def prepare_database() -> None:
        """建表并补齐缺失的列。

        Returns:
            无。
        """
        from . import db

        await db.create_all()
        added = await db.add_missing_columns()
        if added:
            print(f"已补齐列： {', '.join(added)}", flush=True)

    loop.run_until_complete(prepare_database())

    # 从 Redis 恢复任务 —— 任务状态存在 Redis 里，进程重启不丢。
    # 不恢复的话，用户刷新页面会看不到自己之前的任务。
    loop.run_until_complete(JOB_RUNNER.restore_from_redis())

    JOB_RUNNER.start()
    app = make_app()
    app.listen(port, address=address)
    print(f"Pawread 已启动： http://{address}:{port}", flush=True)

    # **ASR 模型预热**：加载要几秒到几十秒，放到后台线程做，
    # 既不拖延服务起来，也让第一个字幕任务不用再等模型加载。
    def warm_up_asr() -> None:
        """后台加载 Whisper 模型。"""
        from . import transcribe
        started = time.monotonic()
        ok = transcribe.preload_whisper_model()
        print(f"ASR 模型预热{'完成' if ok else '跳过（缺依赖）'}："
              f"{int((time.monotonic() - started) * 1000)}ms", flush=True)

    threading.Thread(target=warm_up_asr, name="asr-warmup",
                     daemon=True).start()

    try:
        loop.run_forever()
    except KeyboardInterrupt:
        pass
    finally:
        # ★ 先停 worker，再关事件循环 ——
        # ★ worker 挂在 await self._queue.get() 上，循环关了它就再也醒不来，
        # ★ 取消它会触发 asyncio 的 "Event loop is closed"。
        loop.run_until_complete(JOB_RUNNER.close())
        loop.close()
