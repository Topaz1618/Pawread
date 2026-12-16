# 待修问题：UI 文案、提示条、书名显示与侧边栏

来源：2026-12-13 用户截图与反馈。本文逐条列出问题、现状证据与修改要求，
可以直接交给改网页的 AI 执行。

---

## 一、提示条（toast）规范

### 已完成（功能改动，由我改）

- 圆角统一为 `rounded-lg`，书库页不再自己实现一套，改为复用 [common.js](/Users/topaz/Projects/Pawread-book-identity/static/js/common.js#L117) 的 `toast()`。
- 每条提示右侧有关闭按钮（`close` 图标），点击立即移除。
- 悬停时暂停计时，移开后按剩余时间继续。
- 同一时刻最多显示 3 条，超出时先移除最早的一条。
- 关闭按钮的无障碍标签使用 `common.close`，7 种语言已补齐。

### 留给网页 AI（只改文案与样式细节，不改行为）

1. 提示条的排版与配色可再打磨，但不要改回 `rounded-full`。
2. 不要新增或删除提示条的触发逻辑。


---

## 二、各页面提示条文案清单（中英文）

只改文案，不改触发逻辑。

### 首页 / 任务页 / 上传（`static/js/task5.js`、`static/js/ingest.js`）

| 文案键 | 中文 | English |
|---|---|---|
| `t5.toastSubmitted` | 已创建 {n} 个任务 | Created {n} task(s) |
| `t5.toastDuplicateTask` | 《{title}》的{lang}笔记已有任务 | A task to generate {lang} notes for "{title}" already exists. |
| `t5.toastCancelled` | 《{title}》的笔记生成已暂停 | Note generation paused for "{title}" |
| `t5.toastResumed` | 已恢复任务：《{title}》 | Resumed task: "{title}" |
| `t5.toastRetrying` | 正在重试：《{title}》 | Retrying: "{title}" |
| `t5.toastRemoved` | 已移除任务：《{title}》 | Removed task: "{title}" |
| `t5.toastViewNote` | 正在打开《{title}》笔记 | Opening notes for "{title}" |
| `t5.toastReuploadDone` | 文件已重新上传，正在生成笔记 | File re-uploaded. Generating notes... |
| `t5.toastUploadAllDone` | {total} 个文件已全部上传 | All {total} files uploaded successfully |
| `t5.toastUploadPartial` | 已上传 {done}/{total} 个文件，部分上传失败 | Uploaded {done} of {total} files; the rest failed |
| `t5.toastUploadFailed` | 上传失败：{reason} | Upload failed: {reason} |
| `t5.toastBadType` | 不支持的文件格式：{name}（{type}） | Unsupported file format: {name} ({type}) |
| `t5.toastEmptyFile` | 文件内容为空：{name} | File is empty: {name} |
| `t5.toastTooLarge` | {name} 超出 {max}MB 大小限制 | {name} exceeds the {max}MB size limit |
| `t5.toastTooMany` | 单次最多上传 {max} 个文件 | Maximum {max} files per upload |
| `t5.toastDuplicate` | {name} 已在上传列表中 | {name} is already in the queue |
| `t5.toastNeedInput` | 请输入书名或上传电子书 | Enter a book title or upload an ebook |
| `t5.toastConflict` | 书名与文件仅支持二选一，请先移除其一 | Choose either titles or files, and remove the other first |
| `t5.toastManualUpload` | 请选择需要上传的文件 | Select a file to upload |
| `t5.toastNetwork` | 网络异常：{reason} | Network error: {reason} |
| `ingest.submitted` | 已提交 {n} 本书籍 | Submitted {n} book(s) |
| `ingest.confirmed` | 已开始生成笔记 | Note generation started |
| `ingest.taskCancelled` | 任务已暂停，可随时恢复 | Task paused: you can resume it anytime |
| `ingest.taskResumed` | 任务已恢复 | Task resumed |
| `ingest.taskDeleted` | 任务已删除 | Task deleted |
| `upload.noFile` | 请先选择文件 | Please select a file first |
| `upload.partialDone` | 已上传 {done}/{total} 个文件，部分上传失败 | Uploaded {done} of {total} files; the rest failed |

### 书库页（`static/js/library.js`）

| 文案键 | 中文 | English |
|---|---|---|
| `library.toastPublic` | 已设为公开可见 | Set to public |
| `library.toastPrivate` | 已设为仅自己可见 | Set to private |
| `library.toastDeleted` | 已移入公共书库 | Moved to public library |
| `library.toastFavorited` | 已添加至收藏 | Added to favorites |
| `library.toastUnfavorited` | 已从收藏移除 | Removed from favorites |
| `library.toastGenerateStarted` | 正在生成{lang}笔记 | Generating {lang} notes... |
| `library.generating` | 生成中 | Generating |
| 接口报错 | 见第三节：不显示原始错误码 | See section 3: never show raw error codes |


---

## 三、「generating note ...」文案问题

### 现状

书库页的生成按钮在生成中显示 `library.generating`
（[static/js/library.js:290](/Users/topaz/Projects/Pawread-book-identity/static/js/library.js#L290)、[:302](/Users/topaz/Projects/Pawread-book-identity/static/js/library.js#L302)），
而 `library.generating` 这个键在 [static/js/i18n.js](/Users/topaz/Projects/Pawread-book-identity/static/js/i18n.js) 里**不存在**。
`t()` 找不到键时直接返回键名本身，所以界面上显示的是英文键名 `library.generating`。

### 要求

1. 在 i18n 的 7 种语言里补齐 `library.generating`，中文用「生成中」。
2. 同时检查所有 `t('...')` 用到的键是否都存在，缺的补齐。可以写一个检查脚本遍历 `static/js/*.js` 里的 `t('key')` 与 i18n 表比对。
3. 提示条不应显示原始错误码或键名。接口错误统一走 `error.<错误码>` 的翻译，翻译缺失时显示一句通用的「操作失败，请稍后重试」，并在控制台打印原始错误码。

---

## 四、笔记页侧边栏的书单范围

### 现状

侧边栏请求 `/api/pawnotes/books?scope=all`（[static/js/reader.js:543](/Users/topaz/Projects/Pawread-book-identity/static/js/reader.js#L543)），
后端 [PawnotesBooksHandler](/Users/topaz/Projects/Pawread-book-identity/pawread/web/api.py#L753)
调用 [list_accessible_books](/Users/topaz/Projects/Pawread-book-identity/pawread/web/pipeline.py#L324)，
数据来自 [db.list_accessible_books](/Users/topaz/Projects/Pawread-book-identity/pawread/web/db.py#L785)：

- `user_book.user_id = 当前用户` 且未软删；
- `user_book.user_id = 公共库（0）` 且未软删；
- `user_book.visibility = public` 且未软删。

所以「全部」= 我的书 + 公共库的书 + 别人公开的书。截图里一长串英文书名，
主要是公共库关联（`user_id = 0`，共 17 条）与他人公开的书。

### 要求

1. 侧边栏默认只显示「有笔记可读」的书，没有笔记的书不显示在默认列表里。
2. 「公共库」范围的书要明确标注来源（公共库 / 他人公开），不能与自己的书混在一起。
3. 范围切换按钮（全部 / 我的书 / 公共库）保留，但默认范围为「我的书」。
4. 没有笔记的书如果保留，用灰色并标注「暂无笔记」，与有笔记的书视觉区分。

---

## 五、书名显示带下划线

### 现状

`book.title` 里存的就是带下划线的原始字符串，例如
`Never_Split_the_Difference`、`Poor_Charlie_s_Almanack`（见 MySQL `book` 表）。
侧面栏 [static/js/reader.js:393](/Users/topaz/Projects/Pawread-book-identity/static/js/reader.js#L393)、
书库卡片 [static/js/library.js:390](/Users/topaz/Projects/Pawread-book-identity/static/js/library.js#L390)、
任务卡片 [static/js/jobcard.js:306](/Users/topaz/Projects/Pawread-book-identity/static/js/jobcard.js#L306)
都直接显示它。

下划线来自上传文件名：上传任务的标题取自 `Path(filename).stem`
（[pawread/web/jobs.py:877](/Users/topaz/Projects/Pawread-book-identity/pawread/web/jobs.py#L877)），
文件名里的空格被替换成了下划线。

### 要求

1. **显示层**统一格式化书名：下划线换成空格，去掉多余空格，保留原有大小写与数字。例如
   `Never_Split_the_Difference` → `Never Split the Difference`。
2. 书名是给人看的名字，不是唯一标识。唯一标识用 `book.id`，URL 里已经是 id。
3. 不要直接改数据库里的 `title`，只在显示与导出时格式化。判重与 slug 仍然用原始值。
4. 实现为一个公共函数，例如 `common.js` 里的 `displayTitle(raw)`，所有显示书名的地方都调用它，包括提示条里的 `《{title}》`。
5. 文件下载名也可以用格式化后的标题。
