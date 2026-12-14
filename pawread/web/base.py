"""Handler 基类。

单独成模块是为了避开循环导入 ——
`api.py` 需要 `BaseHandler`，而 `app.py` 需要 `api.py`。
"""

from __future__ import annotations

import json
from typing import Any, Dict

import tornado.web


class BaseHandler(tornado.web.RequestHandler):
    """所有 JSON API Handler 的基类。

    统一处理 JSON 请求体解析与错误响应。
    """

    def write_json(self, data: Any, status: int = 200) -> None:
        """写 JSON 响应。

        Args:
            data: 可序列化对象。
            status: HTTP 状态码。
        """
        self.set_status(status)
        self.set_header("Content-Type", "application/json; charset=UTF-8")
        self.finish(json.dumps(data, ensure_ascii=False))

    def write_error(self, code: Any, status: int = 400,
                    **params: Any) -> None:
        """写带错误码的 JSON 响应。

        后端只回错误码与参数，前端按当前界面语言翻译 —— 后端写死的
        中文文案曾在英文界面直接显示给用户看。

        **同时兼容 Tornado 自己的错误路径**：路由上没有实现的方法
        （例如对只支持 GET 的接口发 HEAD）会让 Tornado 调
        `write_error(405, exc_info=...)`。第一个参数是整数，
        `exc_info` 里还带着异常类 —— 异常类是 `type` 对象，
        直接塞进 JSON 会抛 `TypeError: Object of type type is not
        JSON serializable`，把原始错误盖住。所以这里：
        整数状态码转成 `httpStatus` 错误码，`exc_info` 一律丢弃。

        Args:
            code: 我方的错误码字符串；或 Tornado 传入的 HTTP 状态码。
            status: HTTP 状态码，`code` 是整数时被它覆盖。
            **params: 错误参数；只保留 JSON 可序列化的。
        """
        params.pop("exc_info", None)
        if isinstance(code, int):
            status = code
            code = "httpStatus"
            params.setdefault("status", status)
        payload: Dict[str, Any] = {"error_code": code}
        if params:
            payload["error_params"] = params
        self.write_json(payload, status)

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
