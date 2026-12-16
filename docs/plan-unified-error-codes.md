# 方案：前后端错误码统一管理

## 1. 现状

### 1.1 后端

- 唯一的「带码输出」入口是 [BaseHandler.write_error](/Users/topaz/Projects/Pawread-book-identity/pawread/web/base.py#L153)，只写 `{"error_code", "error_params"}`，不写文案。
- 但错误码是散在 14 个文件里的字符串字面量，没有集中的定义，也没有类型检查。
- 实际统计：
  - `write_error(...)` 调用 49 处，错误码字面量 33 个；
  - 另外 20 处在 handler 里直接 `self.write_json({"error_code": ...}, status)`，绕开了 `write_error`；
  - 还有一行 [api.py:681](/Users/topaz/Projects/Pawread-book-identity/pawread/web/api.py#L681) 把上传结果里的 `error_code` 原样回传，来源是 Redis 任务记录，不在任何清单里。
- 同一语义存在不同码：`bookNotFound` 和 `bookNotYours` 都表示「找不到或无权」，`fileTooLarge` 和 `fileTooLargeFilename` 只差参数名。
- 前端有 48 个 `error.*` 文案键，后端实际用到的码里 `bookMustBePublicFirst` 没有文案。

### 1.2 前端

- [errorText()](/Users/topaz/Projects/Pawread-book-identity/static/js/i18n.js#L3864) 按 `error.<code>` 查文案，查不到退回后端的 `error` 字段（只接受非中文），再退回 HTTP 状态码。
- 文案表是 i18n.js 里的一个大对象，7 种语言，没有和错误码定义做任何校验。

### 1.3 旧项目的做法（ToToTarot / ToToTales）

参考文件：`/Users/topaz/Projects/ToToTarot/custom_exceptions.py`、`/Users/topaz/Projects/ToToTales/custom_exceptions.py`、`base.py`。

- 按领域分异常类：`BaseError`、`AuthError`、`DBError`、`PaymentError`、`EmailServiceError`、`WalletError`。
- 每个类里带一个数字码到英文文案的字典（`1001`、`2001`、`3001` …）。
- handler 里 `raise BaseError("1001")`，外层 `except` 统一输出 `{"msg": e.error_msg, "error_code": e.error_code}`。
- 优点：码集中、按域分组、有兜底。
- 缺点：
  - 文案写死在 Python 里，只有英文，前端界面是中文时也显示英文；
  - 每个异常类各自复制一份字典和同样的 `__init__`；
  - 数字码不可读，查日志时还得对字典；
  - 异常类只在少数 handler 里被捕获，其余地方仍是裸 `self.write(...)`。

## 2. 目标

1. 所有错误码在一处定义，后端不能发出清单之外的码。
2. 后端仍然只回码和参数，文案由前端按界面语言显示。
3. 前端文案表必须覆盖全部错误码，缺一个就测试失败。
4. 同一个语义只用一个码。
5. 不改变现有 API 的响应格式（仍是 `error_code` / `error_params`），老前端不受影响。

## 3. 方案

### 3.1 后端：集中的错误码清单

新增 `pawread/web/errors.py`：

```python
class ApiErrorCode(StrEnum):
    """API 错误码。值是发给前端的字符串，前端按 `error.<值>` 查文案。"""

    # 通用
    GENERIC = "generic"
    LOGIN_REQUIRED = "loginRequired"

    # 书籍
    BOOK_NOT_FOUND = "bookNotFound"
    BOOK_FORBIDDEN = "bookForbidden"
    BOOK_LIST_EMPTY = "bookListEmpty"
    BOOK_MUST_BE_PUBLIC_FIRST = "bookMustBePublicFirst"
    ...

DEFAULT_STATUS: dict[ApiErrorCode, int] = {
    ApiErrorCode.GENERIC: 500,
    ApiErrorCode.LOGIN_REQUIRED: 401,
    ApiErrorCode.BOOK_NOT_FOUND: 404,
    ...
}
```

要点：

- 用 `StrEnum`（Python 3.11 可用），序列化出来就是字符串，`error_code` 的值不变。
- 码一律用现有的字符串值，不重新编号，避免前端文案全部要改。
- 每个码登记一个默认 HTTP 状态码，`write_error` 不传 status 时取它。

`write_error` 改成只接受枚举：

```python
def write_error(self, code: ApiErrorCode, status: int | None = None, **params):
    payload = {"error_code": str(code)}
    if params:
        payload["error_params"] = params
    self.write_json(payload, status or DEFAULT_STATUS.get(code, 400))
```

传字符串会在运行时被拒绝或告警，所有 49 处 `write_error("...")` 改为 `write_error(ApiErrorCode.TASK_NOT_FOUND)`。

那 20 处直接 `write_json({"error_code": ...})` 的也改成 `write_error`。

### 3.2 合并重复的码

| 现有的码 | 处理 |
|---|---|
| `bookNotYours` | 合并进 `bookForbidden`（403），语义是「不是你的书」 |
| `fileTooLarge` / `fileTooLargeFilename` | 保留 `fileTooLargeFilename`（带文件名），删掉不带参数的那个 |
| `generic` / `httpStatus` | 前端兜底键，不进后端清单 |

删码需要同时改前端文案表和所有引用处，这一步单独一个提交，可单独回退。

### 3.3 前端：文案表必须覆盖全部码

i18n 的 `error.*` 键保留在 i18n.js（它已经承担 7 种语言的文案），但增加一致性测试：

- `tests/test_error_codes.py` 读取 `ApiErrorCode` 的全部值，逐个断言 `static/js/i18n.js` 的中文字典里有 `'error.<值>'`；
- 再断言每种语言（cn/en/es/de/ja/ko/fr）的 `error.*` 键数量相同，防止只补了一种语言。

这样「后端加了码、前端忘了文案」会在测试阶段失败，而不是等到界面上显示「请求失败（HTTP 400）」。

### 3.4 需要保留的原始码

上传失败时 [api.py:681](/Users/topaz/Projects/Pawread-book-identity/pawread/web/api.py#L681) 回传 Redis 任务里的 `error_code`。它来自上传流水线，码本身也是枚举值，改为：

```python
code = ApiErrorCode(result.get("error_code") or ApiErrorCode.UPLOAD_FAILED)
self.write_error(code, 400)
```

如果出现清单外的值，记录一条警告日志并退回 `uploadFailed`。

### 3.5 文档

`docs/api-error-codes.md` 由 `ApiErrorCode` 与 `DEFAULT_STATUS` 生成一张表（码 / 状态码 / 含义 / 前端文案键），加测试保证文档与代码同步，或者直接在测试里打印差异。

## 4. 改动范围

| 文件 | 改动 |
|---|---|
| `pawread/web/errors.py` | 新增：枚举与默认状态码 |
| `pawread/web/base.py` | `write_error` 改为接受枚举 |
| `pawread/web/api.py` | 49 + 20 处错误码改为枚举成员 |
| `static/js/i18n.js` | 补 `bookMustBePublicFirst`，删合并掉的码 |
| `tests/test_error_codes.py` | 新增：码与文案的一致性测试 |
| `docs/api-error-codes.md` | 新增：错误码表 |

## 5. 验证

1. 运行 `tests/test_error_codes.py`。
2. 全量测试。
3. 在开发环境逐页手动触发几个错误（未登录、书不存在、上传超限），确认界面文案与码一致。

## 6. 已确认的决定

1. 用 `StrEnum`。
2. 合并 `bookNotYours` 进 `bookForbidden`，删掉不带文件名的 `fileTooLarge`（上传流程一律用带 `{filename}` 的那条）。
3. 保留数字码：`error_code` 回的是四位数（例如 `"2003"`），1xxx–8xxx 按领域分段。

已按本方案落地，错误码表见 [api-error-codes.md](api-error-codes.md)。
