# 任务状态卡片 —— 元素规格说明

> 用途：交给前端工具实现。**本文档只描述「显示什么」，不规定「长什么样」**。
> 视觉设计由实现方决定，但必须遵守第 7 节的硬性约束。
>
> 事实基础：本文档列出的每个字段都对应后端真实存在的属性，
> 来源已在第 6 节逐条标注。实现方不需要猜字段名。

---

## 1. 卡片要解决什么

一个用户可能一次提交 20 个书名，或一次上传 10 个文件。
系统会生成 **20 个独立任务**，每个任务各自经历：

```
获取资源阶段  →  用户确认阶段  →  生成笔记阶段
```

每张卡片必须让用户独立看清**这一个任务**走到哪了、卡在哪、为什么卡。

**三个阶段的信息性质不同，不能用同一种控件表现：**

| 阶段 | 性质 | 合适的控件 |
|---|---|---|
| 获取资源 | 一串**离散步骤**，每步可能失败 | 步骤轨道 + 每步的状态节点 |
| 来源尝试 | 多个**候选项**，有成功/失败/跳过 | 列表，每项一行 |
| 用户确认 | 多个**可选版本**，用户要选一个 | 列表，每项一行 + 选择按钮 |
| 生成笔记 | **连续块推进**，有分母 | 进度条 + 块计数 + 块状态可视化 |

---

## 2. 卡片整体结构

```
┌──────────────────────────────────────────────────────────────┐
│ [图标] 书名  [作者]  [状态胶囊]                    [大小/进度]│  ← 头部（始终可见）
│        task-6b134c28 · 笔记语言 zh · 12月05日 · 许可          │
│        正在处理第 17/48 块 · 系统思维                          │
│                                                     [▼ 展开]  │
├──────────────────────────────────────────────────────────────┤
│  ▸ 层 1 获取资源                                              │  ← 折叠区（默认收起）
│      步骤轨道：检索 ✓ → 下载 ✓ → 校验 ✓ → 入库 ✓              │
│      来源尝试：                                                 │
│        [✓] archive.org · PDF · 8.0 MB · 已采用                │
│        [✗] annas-archive · PDF · 连接超时                     │
│      校验通过：原始文件（English）· PDF · 8.0 MB · 公有领域      │
│                                                               │
│  ▸ 层 2 用户确认                                              │
│      候选版本列表，每项一个「使用这本」按钮                    │
│                                                               │
│  ▸ 层 3 生成笔记                                              │
│      进度条 + 17/48 块 + 当前章节 + 块状态条                   │
│                                                               │
│  [错误信息块]                                     [动作按钮组]  │
└──────────────────────────────────────────────────────────────┘
```

**折叠规则**：
- 默认**收起**。多个任务并存时，展开一个不影响其他。
- 有 `failed` / `unavailable` / `available` 的任务**默认展开**——这三个状态需要用户立刻做决定或了解原因，藏着等于看不见。
- 头部**永远可见**，不能折进去。

---

## 3. 头部元素（必显）

| # | 元素 | 字段 | 显示规则 |
|---|---|---|---|
| H1 | 状态图标 | `state` | 由状态决定，见第 4 节映射表 |
| H2 | 书名 | `title` | 原样显示，用户输入的样子 |
| H3 | 作者标签 | `author` | 有值才显示；无值时**整个标签不占位** |
| H4 | 状态胶囊 | `state` | 显示状态中文名 + 一个圆点；圆点颜色见第 4 节 |
| H5 | 任务编号 | `task_id` | 显示前 12 位，等宽字体。完整 id 可放 `title` 属性 |
| H6 | 笔记语言 | `note_language` | 如 `zh` / `en` |
| H7 | 创建时间 | `created_at` | Unix 时间戳（秒），转本地时间 |
| H8 | 来源或许可 | `source` / `license` | 有值才显示；`license` 优先于 `source` |
| H9 | 当前说明 | `detail` | 一句话描述当前在干什么。**失败时优先显示 `error`** |
| H10 | 文件大小 | `bytes` | 有值显示（如 `8.0 MB`）；无值时若任务活跃则显示进度百分比，否则显示占位符 |
| H11 | 可见性 | `visibility` | `private` → 私有；`public` → 公共库 |

**H9 的优先级**：`error` > `detail`。失败原因比状态描述更有用。

---

## 4. 状态映射表

12 个状态，每个状态决定：胶囊文字、图标、圆点颜色、可用动作、默认是否展开。

| `state` | 中文 | 图标 | 圆点/强调色 | 可用动作 | 默认展开 |
|---|---|---|---|---|---|
| `pending` | 排队中 | `schedule` | 品牌色 `#9d5b74` | 删除 | 否 |
| `uploading` | 上传中 | `cloud_upload` | 品牌色 `#9d5b74` | 中止、删除 | 否 |
| `searching` | 检索资源 | `manage_search` | 品牌色 `#9d5b74` | 中止、删除 | 否 |
| `downloading` | 下载中 | `download` | 品牌色 `#9d5b74` | 中止、删除 | 否 |
| `verifying` | 校验内容 | `fact_check` | 品牌色 `#9d5b74` | 中止、删除 | 否 |
| `verified` | 校验通过 | `verified` | 成功色 `#10b981` | 删除 | 否 |
| `available` | 待确认 | `auto_awesome` | 警示色 `#f59e0b` | **使用这本**、删除 | **是** |
| `noting` | 生成笔记 | `auto_stories` | 品牌色 `#9d5b74` | 中止、删除 | 否 |
| `noted` | 已完成 | `task_alt` | 成功色 `#10b981` | 查看笔记、下载、删除 | 否 |
| `unavailable` | 未找到 | `block` | 中性灰 `#747684` | **上传书籍**、重试、删除 | **是** |
| `failed` | 失败 | `restart_alt` | 错误色 `#ba1a1a` | **上传书籍**、重试、删除 | **是** |
| `cancelled` | 已中止 | `pause_circle` | 中性灰 `#747684` | **继续**、删除 | **是** |

### 阶段归属（`stage` 可由此推导）

| 阶段 | `stage` 值 | 包含的状态 |
|---|---|---|
| 获取资源 | `acquire` | `pending`、`uploading`、`searching`、`downloading`、`verifying`、`verified`、`available`、`unavailable`、`failed`、`cancelled` |
| 生成笔记 | `note` | `noting`、`noted` |

**注意**：`cancelled` 与 `failed` 的阶段归属是**后端当前的固定值**——`STATE_STAGE` 把它们都归到 `acquire`。但实际上一个任务可能是在 `noting` 阶段被中止的（`reader.py` 的块循环里检查中止标记后置 `cancelled`）。**这是一个已存在的后端不一致**，实现层 3 的显示时应以实际发生阶段为准，或先修后端。

### 动作按钮的具体指向

| 按钮 | 前端动作 | 后端接口 |
|---|---|---|
| 使用这本 | 确认使用某个版本 | `POST /api/jobs/{task_id}/confirm` |
| 上传书籍 | 打开上传面板 | 无（前端本地） |
| 重试 | 重新入队 | 复用 `confirm` 的重入队逻辑 |
| 中止 | 中止任务 | `POST /api/jobs/{task_id}/cancel` |
| 继续 | 从断点恢复 | `POST /api/jobs/{task_id}/resume` |
| 删除 | 删除任务（**不可逆**） | `POST /api/jobs/{task_id}/delete` |
| 查看笔记 | 打开阅读页 | 跳 `/read/{book_id}` |
| 下载 | 下载笔记文件 | 跳 `/api/download/note/{note_id}` |

**「使用这本」在头部和层 2 都可以出现**，但层 2 的是**按版本**的（每个候选版本一个），头部的是**整体的**。

---

## 5. 三个阶段各自的元素

### 5.1 层 1 —— 获取资源

这一层有两种**互斥的模式**，由 `acquire.mode` 决定：

#### 模式 A：`search`（检索路径）

**步骤轨道**——每个步骤一个节点，节点之间有连接线：

| 步骤 | 步骤键 | 说明文字 | 节点状态取值 |
|---|---|---|---|
| 检索资源 | `search` | 命中了几个来源 | `done` / `active` / `waiting` / `failed` / `skipped` |
| 下载文件 | `download` | 候选 2/3 成功 | 同上 |
| 校验内容 | `verify` | SHA-256 一致 | 同上 |
| 写入书库 | `persist` | book → version | 同上 |

**五种节点状态的视觉差异**（必须能区分）：

| 节点状态 | 含义 | 视觉 |
|---|---|---|
| `done` | 已完成 | 实心对勾，成功色 |
| `active` | 正在进行 | 品牌色 + **呼吸/脉动动画**，表示"此刻在动" |
| `waiting` | 还没轮到 | 灰色，空心或弱化 |
| `failed` | 这一步失败 | 错误色，叉号 |
| `skipped` | 这一步不需要做 | 中性灰，减号 |

**连接线**：左侧步骤为 `done` 时连接线是成功色；左侧为 `active` 时连接线可以是渐变，表示"正在流向下一步"。

**来源尝试列表**——每个候选项一行：

| 元素 | 字段 | 说明 |
|---|---|---|
| 状态图标 | `status` | `winner` ✓ / `active` 下载中 / `failed` ✗ / `skipped` 忽略 / `pending` 待尝试 |
| 站点名 | `site` | 如 `archive.org` |
| 格式徽章 | `kind` | `pdf` / `epub` / `txt` / `page`，小写 |
| 已确认徽章 | `verified` | 该来源用户以前确认过可用 |
| 资源标题 | `title` | |
| 大小 | `bytes` | |
| 失败原因 | `reason` | **有原因时必须显示，不能只显示"失败"** |
| 下载进度 | `progress` | 仅 `active` 状态有，0-100 |

**行状态样式**：
- `winner` —— 成功色描边 + 淡绿底，明确标出"采用了这个"
- `failed` —— 整体降低透明度，但**原因文字保持可读**
- `skipped` —— 略降透明度
- `pending` —— 正常

**校验通过后的文件信息条**（`verified` 非空时显示）：

| 元素 | 字段 |
|---|---|
| 版本标识 | `versionLabel` |
| 格式 | `fileFormat` |
| 大小 | `fileBytes` |
| 许可协议 | `license` |

#### 模式 B：`upload`（上传路径）

步骤轨道变成 3 步：

| 步骤 | 步骤键 | 说明文字 |
|---|---|---|
| 上传文件 | `upload` | 第 4/9 片 · 12.0 MB |
| 合并分片 | `merge` | 等待中 |
| 写入书库 | `persist` | 等待中 |

**上传分片详情块**：

| 元素 | 字段 | 说明 |
|---|---|---|
| 文件名 | `filename` | |
| 总大小 | `fileBytes` | |
| 已传字节 | `sentBytes` | |
| 总片数 | `totalSlices` | |
| 已传片数 | `sentSlices` | |
| 每片大小 | `sliceBytes` | |
| 进度百分比 | 计算值 | `sentBytes / fileBytes` |

**上传路径不显示来源列表**（没有检索来源）。

### 5.2 层 2 —— 用户确认

**仅 `state === "available"` 时出现。**

**顶部信息**：

| 元素 | 字段 | 说明 |
|---|---|---|
| 命中位置 | `hit` | 如「公共库」 |
| 当前笔记语言 | `currentLanguage` | |
| 提示语 | `hint` | 一句话说清"选这个会怎样"，例如「英文原版已有一份中文笔记，可直接复用，无需消耗额度」 |

**候选版本列表**——每个版本一块：

| 元素 | 字段 | 显示规则 |
|---|---|---|
| 版本标识 | `versionLabel` | 如「中译本 · 简体」 |
| 推荐徽章 | `recommended` | 有值才显示 |
| 已确认徽章 | `userVerified` | 有值才显示 |
| 笔记状态徽章 | `noteExists` | 有值显示「已有 zh 笔记 · 可直接复用」；无值显示「无现成笔记」 |
| 格式 | `fileFormat` | |
| 版本语言 | `language` | 注意：这是**文件**的语言，与笔记语言不同 |
| 大小 | `fileBytes` | |
| 许可 | `license` | 值为 `unknown` 时显示「许可未知」并用警示色 |
| 来源 | `source` | |
| 「使用这本」按钮 | — | **每个版本一个**，不是整层一个 |

**关键点**：这一层存在的意义是让用户**有判断依据**。所以版本标识、语言、大小、许可、是否已有笔记这五项必须都显示，不能只显示个名字。

### 5.3 层 3 —— 生成笔记

| 元素 | 字段 | 显示规则 |
|---|---|---|
| 当前进度说明 | `currentChunk` / `chunkTotal` / `currentChapter` | 如「正在处理第 17/48 块 · 系统思维」；已完成时显示「共 48 块，全部完成」 |
| 完成块数 | `chunkDone` | 徽章 |
| 跳过块数 | `chunkSkipped` | 徽章。「跳过」= 判定为装饰性内容，不是失败 |
| 失败块数 | `chunkFailed` | 徽章，为 0 时**不显示** |
| Token 消耗 | `totalTokens` | 徽章，千分位 |
| 进度条 | 计算值 | `chunkDone / chunkTotal` |
| 百分比 | 计算值 | 与进度条同源 |
| 块状态可视化 | `cells` | 见下 |

**块状态可视化**（`cells` 数组，每个元素是一个状态字符串）：

| 值 | 含义 | 视觉 |
|---|---|---|
| `is-done` | 已生成 | 成功色实心小方块 |
| `is-skipped` | 被跳过 | 中性灰实心小方块 |
| `is-running` | 正在处理 | 品牌色 + 呼吸动画 |
| `is-failed` | 失败 | 错误色实心小方块 |
| `is-pending` | 还没处理 | 浅灰空心 |

**进度分母固定为 `chunkTotal`**，被跳过的块也占位，所以进度条能走满 100%。

---

## 6. 字段来源对照

实现方需要的字段名与出处。

### 6.1 任务级（来自 Redis `pawread:task:{task_id}` HASH + 内存 `Job` 对象）

| 字段 | 来源 | 类型 |
|---|---|---|
| `task_id` | `Job.task_id` / Redis `id` | string |
| `title` | `Job.title` | string |
| `author` | `Job.author` | string |
| `note_language` | `Job.note_language` | string |
| `visibility` | `Job.visibility` | `private` / `public` |
| `state` | `Job.state` | 见第 4 节 |
| `stage` | `Job.stage` | `acquire` / `note` |
| `progress` | Redis `progress` 键 / `Job.progress` | int 0-100 |
| `detail` | `Job.detail` | string |
| `error` | `Job.error` | string |
| `source` | `Job.source` | string |
| `source_url` | `Job.source_url` | string |
| `license` | `Job.license` | string |
| `bytes` | `Job.bytes` | int |
| `book_id` | `Job.book_id` | int |
| `version_id` | `Job.version_id` | int |
| `note_id` | `Job.note_id` | int |
| `created_at` | `Job.created_at` | Unix 秒 |

**已核对**：`Job.to_dict()` 包含 `progress`，`Job` 有 `self.progress = 0` 字段——进度字段**已就绪**，无需补。

但 `Job.to_dict()` **不含** `stage`（阶段）。阶段可由 `state` 推导（见第 4 节的阶段归属），若前端需要显式字段，需后端补一行。

### 6.2 层 1 来源列表（来自 `discover()` 返回的 `candidates` / `all_candidates`）

| 字段 | 来源 | 说明 |
|---|---|---|
| `site` | `Candidate.site` | 站点标识 |
| `title` | `Candidate.title` | 资源标题 |
| `url` | `Candidate.url` | 下载地址或详情页 |
| `kind` | `Candidate.kind` | `pdf` / `epub` / `txt` / `page` |
| `author` | `Candidate.author` | |
| `source` | `Candidate.source` | 来源说明 |
| `meta` | `Candidate.meta` | 站点特有信息 |
| `site_result.error` | `SiteResult.error` | 该站点的检索错误 |
| `site_result.elapsed_ms` | `SiteResult.elapsed_ms` | 该站点耗时 |

**当前后端只保留前 3 个候选**（`candidates[:3]`），且**下载成功后立即返回**，失败候选的原因没有记录下来。

> ⚠️ **这是后端的实际缺口**：要把"尝试了不同源的数据"如实显示出来，需要后端记录**每一个候选的尝试结果与失败原因**。当前实现里失败信息丢失了。

### 6.3 层 2 候选版本（来自 MySQL `book_version` + `note`）

`book_version` 可用字段：`id`、`version_label`、`file_format`、`file_bytes`、`language`、`license`、`source`、`source_url`、`owner_id`、`user_verified`、`page_count`、`file_sha256`、`uploader_id`。

`note` 可用字段：`id`、`book_version_id`、`language`、`status`（`none`/`partial`/`complete`）、`file_bytes`、`chunk_total`、`chunk_done`、`contributor_id`。

**查版本列表**用 `db.list_book_versions(book_id)`，它已按 `user_verified` 倒序排列——已确认的版本排前面。

### 6.4 层 3 块状态（来自 Redis `pawread:task:{task_id}:chunks` HASH + 磁盘 `data/state/notes/{task_id}/chunk-XXXX.json`）

块记录字段：`index`、`start_page`、`end_page`、`chapter`、`approx_chars`、`state`、`note_path`、`error`。

`state` 取值：`pending` / `running` / `done` / `skipped` / `failed`。

---

## 7. 硬性约束

这些是功能约束，不是审美偏好，实现方必须遵守。

1. **每个任务的状态必须独立渲染。** 不存在"全局进度"。20 个任务 = 20 张卡片，各自推进。
2. **两个阶段的进度条分开。** 获取资源阶段和生成笔记阶段各一条，不能混在一条百分比里。阶段切换时前一条归满。
3. **失败原因必须显示原文。** 不能把「连接超时」「403 Forbidden」「校验不通过：内容与书名不符」这类信息替换成「失败」。
4. **「跳过」与「失败」必须视觉区分。** 跳过是模型判定内容为装饰性内容，属正常；失败是真出错。
5. **当前正在执行的步骤要有动态反馈**（脉动或类似），让用户知道进程还活着。
6. **用户确认层必须给出判断依据。** 版本标识、语言、大小、许可、是否已有笔记，五项都要有。
7. **`available` 不是成功也不是失败。** 它是「等你做决定」，视觉上应体现"等待"而非"完成"或"出错"。
8. **删除是不可逆操作**，按钮需要二次确认。
9. **空值不占位。** 作者、许可、来源等字段无值时整个元素消失，不能显示空白或 `undefined`。
10. **不能有横向滚动条。** 卡片内容必须在窄屏下折行，不得溢出。

---

## 8. 需要后端补的数据

按优先级排。前两项不补，"显示不同源的尝试情况"这个需求就无法真正实现。

| # | 缺口 | 影响 | 建议做法 |
|---|---|---|---|
| 1 | **候选尝试记录未持久化** | 下载阶段只知道成功/失败，看不到"试了哪些源、各自为什么失败" | 在 `Job` 上加 `source_attempts` 列表，每尝试一个候选就追加一条 `{site, title, kind, url, status, reason, bytes}`，通过 `to_dict()` 输出 |
| 2 | **各站点检索结果未透出** | 检索阶段看不到"哪些站点通了、哪些站返回错误" | `discover()` 已经返回 `sites` 和 `failures`，把它挂到任务上输出 |
| 3 | `Job.to_dict()` 缺 `stage` | 阶段只能由 `state` 推导 | 加上 `self.stage` 字段并纳入 `to_dict()`；或前端按第 4 节映射表推导 |
| 4 | `available` 时未返回候选版本列表 | 层 2 拿不到版本数据 | `JobConfirmHandler` 与 `jobs.py::_lookup` 把版本列表写进 Redis 任务 HASH |
| 5 | 块状态没有整体进度 | 层 3 要拿 `chunkDone` / `chunkTotal` / `chunkSkipped` | `resume.py` 已有 `count_finished_chunks`，加一个返回完整统计的函数 |
| 6 | `verified` 状态信息不全 | 层 1 的校验通过信息条要版本标识、格式、大小、许可 | `_verify()` 时把这些写进 Redis 任务 HASH |
| 7 | `note.status` 的 `partial` 没有展示位 | 部分完成的笔记状态无处显示 | 层 3 加一个 `partial` 分支 |

---

## 9. 验收清单

实现完成后逐条对照：

- [ ] 6 张卡片（noting / available / downloading / uploading / unavailable / noted）同时显示，状态互不干扰
- [ ] 展开一张卡片不影响其他卡片的展开状态
- [ ] `available` 卡片默认展开，且能看到多个候选版本及其语言、大小、许可
- [ ] 下载中的卡片能看到当前正在尝试的是哪个源
- [ ] 失败的卡片能看到具体失败原因原文
- [ ] 生成笔记的卡片能看到「17/48 块」和当前章节名
- [ ] 跳过块与失败块在块状态条上颜色不同
- [ ] 头部信息在窄屏（375px）下不横向溢出
- [ ] 空字段不显示 `undefined` / `null` / 空白
- [ ] 四个状态徽章（完成/跳过/失败/进行中）视觉可区分
