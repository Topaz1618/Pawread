# API 错误码

**唯一清单是 [pawread/web/errors.py](../pawread/web/errors.py) 的 `ApiErrorCode`**，
本表由它生成。后端只回数字码与参数，文案由前端按界面语言翻译
（`static/js/i18n.js` 的 `error.<数字码>` 键，7 种语言）。

响应格式：`{"error_code": "2001", "error_params": {"max": 100}}`。

**数字码一旦发出不要改**：前端文案、日志、旧客户端都按它对应。

## 1xxx 通用与请求格式

| 码 | 状态码 | 成员 | 含义（中文） |
|---|---|---|---|
| 1000 | 500 | `GENERIC` | 出了点问题，请稍后重试。 |
| 1001 | 401 | `LOGIN_REQUIRED` | 请先登录后继续。 |
| 1002 | 400 | `TITLES_MUST_BE_ARRAY` | 请按列表形式提交书名。 |
| 1003 | 400 | `FILES_MUST_BE_ARRAY` | 请按列表形式提交文件。 |
| 1004 | 400 | `MODELS_MUST_BE_ARRAY` | 可用模型需要以列表形式提交。 |
| 1005 | 400 | `MODEL_REQUIRED` | 请至少选择一个可用模型。 |
| 1006 | 400 | `USERNAME_EMPTY` | 用户名不能为空。 |
| 1007 | 400 | `TOO_MANY_BOOKS` | 一次最多提交 {max} 本，本次收到 {count} 本，请分批提交。 |
## 2xxx 书籍

| 码 | 状态码 | 成员 | 含义（中文） |
|---|---|---|---|
| 2001 | 404 | `BOOK_NOT_FOUND` | 这本书已不存在。 |
| 2002 | 403 | `BOOK_FORBIDDEN` | 你没有权限查看这本书。 |
| 2003 | 400 | `BOOK_LIST_EMPTY` | 请至少填写一本书名。 |
| 2004 | 400 | `BOOK_NO_READABLE_FILE` | 这本书还没有可读取的原文件。 |
| 2005 | 404 | `BOOK_NO_NOTES` | 这本书还没有笔记。 |
| 2006 | 400 | `BOOK_MUST_BE_PUBLIC_FIRST` | 这本书要先设为公开才能生成笔记。 |
| 2007 | 400 | `VISIBILITY_INVALID` | 可见范围只能设为“私密”或“公开”。 |
## 3xxx 任务

| 码 | 状态码 | 成员 | 含义（中文） |
|---|---|---|---|
| 3001 | 404 | `TASK_NOT_FOUND` | 这个任务已不存在，可能已被删除。 |
| 3002 | 404 | `TASK_NOT_IN_QUEUE` | 这个任务已不在队列中。 |
| 3003 | 400 | `TASK_NO_FILE` | 这个任务还没有可用文件，请先上传文件再试。 |
| 3004 | 400 | `TASK_STATE_CANNOT_CONFIRM` | 任务当前为“{state}”状态，无需确认。 |
| 3005 | 400 | `TASK_CANNOT_CANCEL` | 任务当前为“{state}”状态，无法中止。 |
| 3006 | 400 | `TASK_CANNOT_RESUME` | 任务当前为“{state}”状态，无法继续。 |
## 4xxx 上传

| 码 | 状态码 | 成员 | 含义（中文） |
|---|---|---|---|
| 4001 | 400 | `MISSING_UPLOAD_ID` | 上传会话丢失，请重新选择文件。 |
| 4002 | 400 | `SLICE_INDEX_NOT_INTEGER` | 上传分片编号无效，请重新上传。 |
| 4003 | 404 | `UPLOAD_NOT_FOUND_OR_EXPIRED` | 上传会话已过期，请重新选择文件。 |
| 4004 | 413 | `SLICE_TOO_LARGE` | 单个分片超过 {maxMb} MB 上限，请重新上传。 |
| 4005 | 500 | `WRITE_SLICE_FAILED` | 保存上传分片失败，请重新上传。 |
| 4006 | 400 | `CHUNKS_INCOMPLETE` | 分片不完整，请重新上传整个文件。 |
| 4007 | 400 | `NO_VALID_FILES` | 没有可用的文件，请检查后重新选择。 |
| 4008 | 400 | `UPLOAD_TASK_INVALID` | 这个上传对应的任务已不存在或已结束。 |
| 4009 | 400 | `UPLOAD_FAILED` | 上传失败，请重试。 |
| 4010 | 400 | `UNSUPPORTED_FILE_TYPE` | 不支持“{suffix}”文件类型，请上传 TXT、EPUB 或 PDF 文件。 |
| 4011 | 400 | `FILE_SIZE_INVALID` | 文件为空，请重新选择。 |
| 4012 | 400 | `INVALID_FILE_SIZE_FILENAME` | “{filename}”文件为空，请重新选择。 |
| 4013 | 400 | `FILE_TOO_LARGE_FILENAME` | “{filename}”超过 {maxMb} MB 上限，请换更小的文件。 |
| 4014 | 400 | `TOO_MANY_FILES` | 一次最多上传 {max} 个文件。 |
## 5xxx 笔记

| 码 | 状态码 | 成员 | 含义（中文） |
|---|---|---|---|
| 5001 | 404 | `NOTE_NOT_FOUND` | 这份笔记已不存在。 |
| 5002 | 400 | `NOTE_ID_INVALID` | 笔记链接无效。 |
| 5003 | 409 | `NOTE_NOT_READY` | 笔记还在生成中，请稍后再试。 |
| 5004 | 404 | `NOTE_NO_PATH` | 这份笔记还没有生成文件。 |
| 5005 | 404 | `NOTE_FILE_MISSING` | 笔记文件丢失，请重新生成。 |
| 5006 | 400 | `NOTE_LANGUAGE_EXISTS` | 这个语言的笔记已经存在。 |
| 5007 | 409 | `NOTE_LANGUAGE_GENERATING` | 这个语言的笔记正在生成中，请稍等。 |
| 5008 | 400 | `UNSUPPORTED_NOTE_LANGUAGE` | 不支持这种笔记语言。 |
## 6xxx 模型与 Key

| 码 | 状态码 | 成员 | 含义（中文） |
|---|---|---|---|
| 6001 | 400 | `BASE_URL_AND_KEY_REQUIRED` | 请同时填写接口地址和 API Key。 |
| 6002 | 400 | `TEST_KEY_FAILED` | 连接失败，请检查接口地址与 API Key 后重试。 |
## 8xxx 数据写入

| 码 | 状态码 | 成员 | 含义（中文） |
|---|---|---|---|
| 8001 | 400 | `DELETE_FAILED` | 删除失败，请稍后重试。 |

## 前端兜底键

| 键 | 含义 |
|---|---|
| `error.generic` | 出了点问题，请稍后重试。 |
| `error.httpStatus` | 请求失败（HTTP {status}），请稍后重试。 |
