"""Handler 基类。

单独成模块是为了避开循环导入 ——
`api.py` 需要 `BaseHandler`，而 `app.py` 需要 `api.py`。

**请求级记录**：每个请求结束时记一条 `http_request`，
含请求参数与本次请求影响的记录 id。排查「这个任务为什么变成
failed」「这条笔记为什么被删了」时，能直接从日志对上
「哪个请求、带了什么参数、动了哪条记录」。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import tornado.web

from ..logging_util import log as log_event
from .errors import ApiErrorCode, DEFAULT_STATUS, resolve_code

#: 请求参数里不能进日志的字段名片段（不区分大小写）。
#:
#: **只记键名，不记值** —— API Key、密码进了日志就等于泄露，
#: 日志文件还会被复制、被发给别人。
SENSITIVE_FIELD_MARKERS = (
    "password", "passwd", "secret", "token", "api_key", "apikey",
    "authorization", "credential",
)

#: 单个参数值写进日志的最大长度。超长的正文、文件内容不整段落日志。
MAX_LOGGED_VALUE_CHARS = 200


def _masked_value(value: Any) -> Any:
    """把参数值压缩成适合写日志的短形式。

    Args:
        value: 原始值。

    Returns:
        标量原样返回；列表、字典返回摘要。
    """
    if isinstance(value, str):
        if len(value) <= MAX_LOGGED_VALUE_CHARS:
            return value
        return value[:MAX_LOGGED_VALUE_CHARS] + f"...<{len(value)} chars>"
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, list):
        items = [_masked_value(item) for item in value[:5]]
        suffix = f" (+{len(value) - 5} more)" if len(value) > 5 else ""
        return f"{items}{suffix}"
    if isinstance(value, dict):
        return f"<dict:{len(value)} keys>"
    return f"<{type(value).__name__}>"


def _set_security_headers(handler) -> None:
    try:
        handler.set_header("X-Content-Type-Options", "nosniff")
        handler.set_header("X-Frame-Options", "SAMEORIGIN")
        handler.set_header("Referrer-Policy", "same-origin")
    except Exception:
        pass


class BaseHandler(tornado.web.RequestHandler):
    """所有 JSON API Handler 的基类。

    统一处理 JSON 请求体解析与错误响应。
    """

    def prepare(self) -> None:
        _set_security_headers(self)
        # CSRF 纵深防御：状态变更请求若带 Origin，必须同源；无 Origin 的
        # curl/测试客户端放行（登录校验在各 handler）。前端 fetch 同源自动带 Origin。
        if self.request.method in ("POST", "PUT", "PATCH", "DELETE"):
            origin = self.request.headers.get("Origin", "")
            if origin:
                try:
                    import urllib.parse as _up
                    if _up.urlparse(origin).netloc != self.request.host:
                        self.set_status(403)
                        self.finish('{"error_code": "1008", "error_params": {"status": 403}}')
                        return
                except Exception:
                    pass

    def initialize(self, *args: Any, **kwargs: Any) -> None:
        """建立请求级记录的容器。

        **必须接受路径参数** —— Tornado 把 URL 分组同时传给
        `initialize` 与 `get`/`post`，签名不带 `*args` 时带 id 的路由
        会直接 TypeError。

        Args:
            *args: URL 分组参数。
            **kwargs: 路由配置里的附加参数。

        Returns:
            无。
        """
        super().initialize(*args, **kwargs)
        #: 本次请求影响的记录，形如
        #: `{"kind": "task", "id": "task-...", "action": "cancel"}`。
        self._affected_records: List[Dict[str, Any]] = []

    def affected(self, kind: str, record_id: Any, **extra: Any) -> None:
        """登记本次请求影响的一条记录。

        **在处理逻辑里调用，而不是靠推断** —— 只有 Handler 自己
        知道它改了哪张表的哪一行。

        Args:
            kind: 记录类型，如 `task`、`note`、`book`、`upload`、`user`。
            record_id: 记录 id。
            **extra: 补充信息，如 `action`、`state`。

        Returns:
            无。
        """
        self._affected_records.append(
            {"kind": kind, "id": record_id, **extra})

    def _request_params(self) -> Dict[str, Any]:
        """取本次请求的参数（查询串 + JSON 请求体）。

        敏感字段只记键名。

        Returns:
            参数名到短值的字典。
        """
        params: Dict[str, Any] = {}
        for key in self.request.query_arguments:
            params[key] = _masked_value(self.get_argument(key, ""))
        body = self.json_body() if self.request.body else {}
        for key, value in body.items():
            if any(mark in str(key).lower() for mark in SENSITIVE_FIELD_MARKERS):
                params[key] = "<masked>"
            else:
                params[key] = _masked_value(value)
        return params

    def on_finish(self) -> None:
        """请求结束时写一条请求级记录。

        **含参数与影响的记录 id** —— 访问日志只有方法、路径和耗时，
        回答不了「这个请求改了什么」。

        Returns:
            无。
        """
        try:
            params = self._request_params()
        except Exception:  # noqa: BLE001 - 日志失败不能影响响应
            params = {}
        log_event(
            "http_request",
            method=self.request.method,
            path=self.request.path,
            status=self.get_status(),
            params=json.dumps(params, ensure_ascii=False, default=str),
            affected=json.dumps(getattr(self, "_affected_records", []),
                               ensure_ascii=False, default=str),
        )

    def write_json(self, data: Any, status: int = 200) -> None:
        """写 JSON 响应。

        Args:
            data: 可序列化对象。
            status: HTTP 状态码。
        """
        _set_security_headers(self)
        self.set_status(status)
        self.set_header("Content-Type", "application/json; charset=UTF-8")
        self.finish(json.dumps(data, ensure_ascii=False))

    def log_exception(self, typ: type, value: BaseException,
                      tb: Any) -> None:
        """未捕获异常只记服务端日志，不给用户暴露原始 500。

        Tornado 默认 `RequestHandler.log_exception` 会调用
        `send_error(500)`，把 `500: Internal Server Error` 原文直接吐给
        浏览器。所有 Handler 都挂上这个钩子后，异常细节留在 journal，
        用户侧统一看到友好文案。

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

    def write_error(self, code: Any, status: int = 0,
                    **params: Any) -> None:
        """写带错误码的 JSON 响应。

        后端只回数字错误码与参数，前端按当前界面语言翻译 ——
        后端写死的中文文案曾在英文界面直接显示给用户看。
        错误码统一定义在 :mod:`pawread.web.errors`。

        **同时兼容 Tornado 自己的错误路径**：路由上没有实现的方法
        （例如对只支持 GET 的接口发 HEAD）会让 Tornado 调
        `write_error(405, exc_info=...)`。第一个参数是整数，
        `exc_info` 里还带着异常类 —— 直接塞进 JSON 会抛
        `TypeError`，把原始错误盖住。所以这里：整数状态码转成
        `HTTP_STATUS` 错误码，`exc_info` 一律丢弃。

        Args:
            code: 错误码（枚举成员、数字码字符串）或 Tornado 的 HTTP 状态码。
            status: HTTP 状态码。传 0 时取该错误码的默认状态码。
            **params: 错误的参数，例如 `max`、`count`。
        """
        params.pop("exc_info", None)
        if isinstance(code, int):
            status = code
            code = ApiErrorCode.HTTP_STATUS
            params.setdefault("status", status)
        else:
            code = resolve_code(code)
        payload: Dict[str, Any] = {"error_code": str(code)}
        if params:
            payload["error_params"] = params
        self.write_json(payload, status or DEFAULT_STATUS.get(code, 400))

    def json_body(self) -> Dict[str, Any]:
        """解析请求体里的 JSON。

        Returns:
            解析后的字典；失败时返回空字典。
        """
        if not self.request.body:
            return {}
        try:
            data = json.loads(self.request.body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}
