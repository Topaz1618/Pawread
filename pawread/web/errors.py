"""API 错误码。

**一处定义，前后端共用一份清单** —— 后端只回码和参数，文案由前端按
界面语言翻译（见 `static/js/i18n.js` 的 `error.*` 键）。以前码是散在
各个 handler 里的字符串字面量，同一种失败有好几种写法，前端也发现不了
缺文案。

**数字码是稳定的对外标识**（参考旧项目 ToToTarot / ToToTales 的做法），
`error_code` 字段回的是数字码的字符串形式，例如 `"2003"`。按前缀分段：

- `1xxx` 通用与请求格式
- `2xxx` 书籍
- `3xxx` 任务
- `4xxx` 上传
- `5xxx` 笔记
- `6xxx` 模型与 Key
- `7xxx` 账号
- `8xxx` 数据写入
- `9xxx` 视频

**数字一旦发出不要改**：前端文案表、日志、旧客户端的处理都按它对应。
新增错误只用新数字，删除的错误把数字留空，不复用。
"""

from enum import StrEnum
from typing import Dict


class ApiErrorCode(StrEnum):
    """API 错误码。成员名可读，值是稳定的数字码。"""

    # ---- 1xxx 通用与请求格式 -------------------------------------
    GENERIC = "1000"
    LOGIN_REQUIRED = "1001"
    TITLES_MUST_BE_ARRAY = "1002"
    FILES_MUST_BE_ARRAY = "1003"
    MODELS_MUST_BE_ARRAY = "1004"
    MODEL_REQUIRED = "1005"
    USERNAME_EMPTY = "1006"
    TOO_MANY_BOOKS = "1007"
    HTTP_STATUS = "1008"

    # ---- 2xxx 书籍 -----------------------------------------------
    BOOK_NOT_FOUND = "2001"
    BOOK_FORBIDDEN = "2002"
    BOOK_LIST_EMPTY = "2003"
    BOOK_NO_READABLE_FILE = "2004"
    BOOK_NO_NOTES = "2005"
    BOOK_MUST_BE_PUBLIC_FIRST = "2006"
    VISIBILITY_INVALID = "2007"

    # ---- 3xxx 任务 -----------------------------------------------
    TASK_NOT_FOUND = "3001"
    TASK_NOT_IN_QUEUE = "3002"
    TASK_NO_FILE = "3003"
    TASK_STATE_CANNOT_CONFIRM = "3004"
    TASK_CANNOT_CANCEL = "3005"
    TASK_CANNOT_RESUME = "3006"

    # ---- 4xxx 上传 -----------------------------------------------
    MISSING_UPLOAD_ID = "4001"
    SLICE_INDEX_NOT_INTEGER = "4002"
    UPLOAD_NOT_FOUND_OR_EXPIRED = "4003"
    SLICE_TOO_LARGE = "4004"
    WRITE_SLICE_FAILED = "4005"
    CHUNKS_INCOMPLETE = "4006"
    NO_VALID_FILES = "4007"
    UPLOAD_TASK_INVALID = "4008"
    UPLOAD_FAILED = "4009"
    UNSUPPORTED_FILE_TYPE = "4010"
    FILE_SIZE_INVALID = "4011"
    INVALID_FILE_SIZE_FILENAME = "4012"
    FILE_TOO_LARGE_FILENAME = "4013"
    TOO_MANY_FILES = "4014"
    FILE_TOO_LARGE = "4015"

    # ---- 5xxx 笔记 -----------------------------------------------
    NOTE_NOT_FOUND = "5001"
    NOTE_ID_INVALID = "5002"
    NOTE_NOT_READY = "5003"
    NOTE_NO_PATH = "5004"
    NOTE_FILE_MISSING = "5005"
    NOTE_LANGUAGE_EXISTS = "5006"
    NOTE_LANGUAGE_GENERATING = "5007"
    UNSUPPORTED_NOTE_LANGUAGE = "5008"

    # ---- 6xxx 模型与 Key -----------------------------------------
    BASE_URL_AND_KEY_REQUIRED = "6001"
    TEST_KEY_FAILED = "6002"

    # ---- 7xxx 欢迎额度 ------------------------------------------
    WELCOME_CLAIM_INVALID = "7001"
    QUOTA_EXHAUSTED = "7002"

    # ---- 8xxx 数据写入 -------------------------------------------
    DELETE_FAILED = "8001"

    # ---- 9xxx 视频 -----------------------------------------------
    VIDEO_ID_INVALID = "9001"
    VIDEO_NOT_FOUND = "9002"
    VIDEO_FILE_MISSING = "9003"
    VIDEO_TRANSCRIBE_RUNNING = "9004"
    VIDEO_TRANSCRIBE_NO_KEY = "9005"


#: 每个错误码默认的 HTTP 状态码。`write_error` 不显式传状态码时取它。
DEFAULT_STATUS: Dict[ApiErrorCode, int] = {
    ApiErrorCode.GENERIC: 500,
    ApiErrorCode.LOGIN_REQUIRED: 401,
    ApiErrorCode.TITLES_MUST_BE_ARRAY: 400,
    ApiErrorCode.FILES_MUST_BE_ARRAY: 400,
    ApiErrorCode.MODELS_MUST_BE_ARRAY: 400,
    ApiErrorCode.MODEL_REQUIRED: 400,
    ApiErrorCode.USERNAME_EMPTY: 400,
    ApiErrorCode.TOO_MANY_BOOKS: 400,
    ApiErrorCode.HTTP_STATUS: 400,

    ApiErrorCode.BOOK_NOT_FOUND: 404,
    ApiErrorCode.BOOK_FORBIDDEN: 403,
    ApiErrorCode.BOOK_LIST_EMPTY: 400,
    ApiErrorCode.BOOK_NO_READABLE_FILE: 400,
    ApiErrorCode.BOOK_NO_NOTES: 404,
    ApiErrorCode.BOOK_MUST_BE_PUBLIC_FIRST: 400,
    ApiErrorCode.VISIBILITY_INVALID: 400,

    ApiErrorCode.TASK_NOT_FOUND: 404,
    ApiErrorCode.TASK_NOT_IN_QUEUE: 404,
    ApiErrorCode.TASK_NO_FILE: 400,
    ApiErrorCode.TASK_STATE_CANNOT_CONFIRM: 400,
    ApiErrorCode.TASK_CANNOT_CANCEL: 400,
    ApiErrorCode.TASK_CANNOT_RESUME: 400,

    ApiErrorCode.MISSING_UPLOAD_ID: 400,
    ApiErrorCode.SLICE_INDEX_NOT_INTEGER: 400,
    ApiErrorCode.UPLOAD_NOT_FOUND_OR_EXPIRED: 404,
    ApiErrorCode.SLICE_TOO_LARGE: 413,
    ApiErrorCode.WRITE_SLICE_FAILED: 500,
    ApiErrorCode.CHUNKS_INCOMPLETE: 400,
    ApiErrorCode.NO_VALID_FILES: 400,
    ApiErrorCode.UPLOAD_TASK_INVALID: 400,
    ApiErrorCode.UPLOAD_FAILED: 400,
    ApiErrorCode.UNSUPPORTED_FILE_TYPE: 400,
    ApiErrorCode.FILE_SIZE_INVALID: 400,
    ApiErrorCode.INVALID_FILE_SIZE_FILENAME: 400,
    ApiErrorCode.FILE_TOO_LARGE_FILENAME: 400,
    ApiErrorCode.TOO_MANY_FILES: 400,
    ApiErrorCode.FILE_TOO_LARGE: 400,

    ApiErrorCode.NOTE_NOT_FOUND: 404,
    ApiErrorCode.NOTE_ID_INVALID: 400,
    ApiErrorCode.NOTE_NOT_READY: 409,
    ApiErrorCode.NOTE_NO_PATH: 404,
    ApiErrorCode.NOTE_FILE_MISSING: 404,
    ApiErrorCode.NOTE_LANGUAGE_EXISTS: 400,
    ApiErrorCode.NOTE_LANGUAGE_GENERATING: 409,
    ApiErrorCode.UNSUPPORTED_NOTE_LANGUAGE: 400,

    ApiErrorCode.BASE_URL_AND_KEY_REQUIRED: 400,
    ApiErrorCode.TEST_KEY_FAILED: 400,

    ApiErrorCode.WELCOME_CLAIM_INVALID: 400,
    ApiErrorCode.QUOTA_EXHAUSTED: 402,

    ApiErrorCode.DELETE_FAILED: 400,

    ApiErrorCode.VIDEO_ID_INVALID: 400,
    ApiErrorCode.VIDEO_NOT_FOUND: 404,
    ApiErrorCode.VIDEO_FILE_MISSING: 404,
    ApiErrorCode.VIDEO_TRANSCRIBE_RUNNING: 409,
    ApiErrorCode.VIDEO_TRANSCRIBE_NO_KEY: 400,
}


def resolve_code(value: object) -> ApiErrorCode:
    """把任意输入解析成错误码。

    接受枚举成员、数字码字符串（`"2003"`）或成员名（`"bookNotFound"`，
    旧代码与 Redis 里的历史任务用这种写法）。认不出一律归到
    :attr:`ApiErrorCode.GENERIC`；调用方需要原始值时自己保留。

    Args:
        value: 错误码的任意表示。

    Returns:
        对应的错误码。
    """
    if isinstance(value, ApiErrorCode):
        return value
    text = str(value or "").strip()
    if text.startswith("error."):
        text = text[len("error."):]
    for code in ApiErrorCode:
        if text == code.value or text == code.name:
            return code
    lowered = text.lower()
    for code in ApiErrorCode:
        if lowered == code.name.lower():
            return code
    return ApiErrorCode.GENERIC
