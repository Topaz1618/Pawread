# 书籍处理流水线 —— 完整方案

> 状态：**待审阅**。审阅通过后按优先级实现。
>
> 分支：`feature/book-processing-pipeline`

---

## 一、分支名

| # | 分支名 | 说明 |
|---|---|---|
| 1 | `feature/book-processing-pipeline` | **当前已在用**，书籍处理流水线 |

**建议用 1**（已在该分支上，改名成本为零）。

---

## 二、环境现状（已核实）

| 项 | 实测 |
|---|---|
| Redis | `7.0.12`，本机 `127.0.0.1:6379`，`PING` 通过 ✅ |
| MySQL | `8.0.30`，库 `pawread`，表 `user` / `book` / `task` ✅ |
| Python | 3.11.4（`/Users/Topaz/Projects/py311/bin/python`） |

**Pawrune 参考（已核实）**：

```
app_config.py:  DATABASE_URL = config.get_database_uri()
.env_local:     mysql+asyncmy://root:***@127.0.0.1:3306/pawrune?charset=utf8mb4
app/core/db.py: create_async_engine(...) + async_sessionmaker(class_=AsyncSession)
```

**结论**：Pawrune 用 `mysql+asyncmy` 异步驱动 + `create_async_engine`，与本项目一致，本项目继续沿用。

**Redis 库选择差异**：Pawrune 用 `aioredis`，但 `aioredis` 在 Python 3.11 导入即报错（`duplicate base class TimeoutError` —— 与内置 `TimeoutError` 冲突）。本项目用 `redis.asyncio`（`redis` 4.2+ 自带），少一个依赖。

---

## 三、当前实现的问题（已核实代码）

| # | 问题 | 位置 |
|---|---|---|
| 1 | 任务状态存 `data/state/acquisition.json` 文件，进程重启丢失 | `jobs.py::_persist` |
| 2 | 无 `verified` 态，下载完直接跳 `noting`，看不到"资源已就位" | `jobs.py::_process` |
| 3 | 只有一条进度条，`searching`→`noting` 混在同一百分比 | `jobs.py::_set_state` |
| 4 | `read_chunks` 笔记只在内存列表，进程被杀全丢 | `reader.py::read_chunks` |
| 5 | 前端 `STATE_STYLE` 只 5 个状态，4 个活跃态落到 `pending` 兜底 | `static/js/ingest.js:79` |
| 6 | 前端「下载笔记」按钮指向 `/read/{book_id}`（阅读页），不是真下载 | `static/js/ingest.js:223` |
| 7 | `unavailable` 时没有上传入口 | `static/js/ingest.js` |
| 8 | 没有私有空间，书单是单人 JSON 文件 | `data/booklists/` |

---

## 四、核心设计原则（你已确认）

### 4.1 存储职责划分

**MySQL 管书籍与笔记（业务事实，永久）。Redis 管任务生命周期（过程，7 天）。**

| 数据 | 权威存储 | Redis 里有吗 |
|---|---|---|
| 作品：书名、作者、书籍语言、可见性、**上传者、上传时间** | MySQL `book` | ❌ |
| 版本：文件路径、校验和、页数、格式、版本标识 | MySQL `book_version` | ❌ |
| 笔记：文件路径、笔记语言、完成度、**贡献者、生成时间** | MySQL `note` | ❌ |
| 任务：发起人、创建时间、阶段、状态、进度、错误、块状态 | **Redis** | ✅ 只有这个 |

**任务完成后**，把结果同步到 MySQL `note`：
```sql
UPDATE note SET
  status           = 'complete',
  file_path        = '/notes/thinking-in-systems_cn.md',
  chunk_total      = 48,
  chunk_done       = 48,
  contributor_id   = 42,
  completed_time   = NOW()
WHERE book_version_id = 7 AND language = 'cn'
```

**MySQL 记的是"这个版本的这门语言有一份完整笔记，是用户 42 在某时生成的"** ——
永久业务事实。任务进度不是。

**一个任务的所有信息在 Redis 一个地方。** 发起人、创建时间、进度、错误、块状态全在 Redis，不拆。

### 4.2 表结构：book → book_version → note

**一本书可以有多个版本，每个版本可以有多种语言的笔记。**

```
book 1 ──< book_version 1 ──< note
```

**为什么必须拆三层**：同一本书（《系统之美》）有中译本、原版 PDF、
不同出版社的排版版次。它们的**页码、章节划分、文件校验和全都不同**。
「第 42 块对应原文第 187 到 203 页」这种定位**只在具体版本里成立** ——
所以笔记必须挂在版本上，不能挂在书上。

#### `book` —— 作品（抽象的书）

```sql
CREATE TABLE IF NOT EXISTS `book` (
  `id` int NOT NULL AUTO_INCREMENT,
  `owner_id` int NOT NULL DEFAULT 0 COMMENT '所有者 id；0 表示系统公共库',
  `title` varchar(255) NOT NULL COMMENT '原始书名',
  `normalized_title` varchar(255) NOT NULL DEFAULT '' COMMENT '归一后的标题，检索用',
  `author` varchar(255) NOT NULL DEFAULT '' COMMENT '作者',
  `book_language` varchar(16) NOT NULL DEFAULT 'cn' COMMENT '书籍本身的语言',
  `visibility` enum('private','public') NOT NULL DEFAULT 'private' COMMENT '可见性',
  `description` text COMMENT '简介',
  `uploader_id` int NOT NULL DEFAULT 0 COMMENT '首次上传者 id；0 表示非上传来源',
  `uploaded_time` datetime DEFAULT NULL COMMENT '首次上传时间',
  `created_time` datetime DEFAULT CURRENT_TIMESTAMP,
  `updated_time` datetime DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `owner_title` (`owner_id`, `normalized_title`),
  KEY `idx_visibility_title` (`visibility`, `normalized_title`),
  KEY `idx_owner` (`owner_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

**唯一键 `owner_title` 是「所有者 + 归一书名」** —— 同一本书不管上传多少个版本，
在 `book` 表里只有一行。版本信息全在 `book_version` 表。

#### `book_version` —— 具体版本（一个具体的文件）

```sql
CREATE TABLE IF NOT EXISTS `book_version` (
  `id` int NOT NULL AUTO_INCREMENT,
  `book_id` int NOT NULL COMMENT '所属书籍 id',
  `owner_id` int NOT NULL DEFAULT 0 COMMENT '所有者 id；0 表示系统公共库',
  `version_label` varchar(128) NOT NULL DEFAULT '' COMMENT '版本标识，如「中译本」「第 3 版」',
  `source_type` enum('uploaded','downloaded','public') NOT NULL DEFAULT 'uploaded' COMMENT '文件来源',
  `file_path` varchar(512) NOT NULL DEFAULT '' COMMENT '文件在磁盘上的路径',
  `file_bytes` bigint NOT NULL DEFAULT 0 COMMENT '文件字节数',
  `file_sha256` char(64) DEFAULT NULL COMMENT '文件校验和',
  `file_format` varchar(16) NOT NULL DEFAULT '' COMMENT '文件格式：pdf / epub / txt / md',
  `language` varchar(16) NOT NULL DEFAULT 'cn' COMMENT '这个版本的语言',
  `isbn` varchar(32) DEFAULT NULL COMMENT 'ISBN',
  `page_count` int NOT NULL DEFAULT 0 COMMENT '总页数；0 表示未知',
  `source` varchar(64) NOT NULL DEFAULT '' COMMENT '来源站点',
  `source_url` varchar(512) NOT NULL DEFAULT '' COMMENT '来源地址',
  `license` varchar(64) NOT NULL DEFAULT '' COMMENT '许可协议',
  `uploader_id` int NOT NULL DEFAULT 0 COMMENT '上传者 id；0 表示非上传来源',
  `uploaded_time` datetime DEFAULT NULL COMMENT '上传时间',
  `created_time` datetime DEFAULT CURRENT_TIMESTAMP,
  `updated_time` datetime DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  KEY `idx_book` (`book_id`),
  KEY `idx_owner` (`owner_id`),
  KEY `idx_sha256` (`file_sha256`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

**判重依据是 `file_sha256`** —— 内容相同就是同一个版本，
文件名不同但内容一致时更新原记录，不新增行。

#### `note` —— 某个版本的某语言笔记

```sql
CREATE TABLE IF NOT EXISTS `note` (
  `id` int NOT NULL AUTO_INCREMENT,
  `book_version_id` int NOT NULL COMMENT '所属版本 id',
  `book_id` int NOT NULL COMMENT '冗余的书籍 id，便于按书查',
  `language` varchar(16) NOT NULL DEFAULT 'cn' COMMENT '笔记输出的语言',
  `status` enum('none','partial','complete') NOT NULL DEFAULT 'none' COMMENT '笔记完成度',
  `file_path` varchar(512) DEFAULT NULL COMMENT '笔记 Markdown 的磁盘路径',
  `file_bytes` bigint NOT NULL DEFAULT 0 COMMENT '笔记字节数',
  `chunk_total` int NOT NULL DEFAULT 0 COMMENT '总块数',
  `chunk_done` int NOT NULL DEFAULT 0 COMMENT '已完成块数',
  `prompt_version` varchar(16) NOT NULL DEFAULT 'v3' COMMENT '生成用的提示词版本',
  `contributor_id` int DEFAULT NULL COMMENT '笔记贡献者 id',
  `created_time` datetime DEFAULT CURRENT_TIMESTAMP COMMENT '笔记开始生成的时间',
  `completed_time` datetime DEFAULT NULL COMMENT '笔记完成时间',
  `updated_time` datetime DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `version_language` (`book_version_id`, `language`),
  KEY `idx_book` (`book_id`),
  KEY `idx_book_language` (`book_id`, `language`),
  KEY `idx_status` (`status`),
  KEY `idx_contributor` (`contributor_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

**唯一键 `version_language` 就是「每个版本每种语言只有一份笔记」** ——
你要求的这条规则由数据库保证。

**`note.language` 与 `book_version.language` 是两回事**：
`book_version.language` 是这个文件是什么语言（英文原版 `en`），
`note.language` 是笔记用什么语言输出（`cn` / `ja` / `en` …）。

#### 字段归属对照

| 你问的 | 落在哪 | 字段 |
|---|---|---|
| 谁上传的 | `book` + `book_version` | `uploader_id` |
| 什么时候上传的 | `book` + `book_version` | `uploaded_time` |
| 谁生成的笔记 | `note` | `contributor_id` |
| 什么时候生成的笔记 | `note` | `created_time` / `completed_time` |

**上传者和笔记贡献者是两个人** —— 用户 A 上传了书，用户 B 在公共库
生成了一份中文笔记，那份笔记的贡献者是 B。

### 4.3 MySQL `task` 表 —— 删除

任务全部在 Redis。MySQL 不留 `task` 表。

**理由**：任务的发起人、创建时间、进度、错误是一个整体，
拆到两个存储会导致两处来源。进度更新频率高（每块一次），
写进 MySQL 是纯浪费。

### 4.4 断点续传五步（你的定义）

```
1. 切文章 → TextChunk 列表
2. 切片信息存 Redis              → 清单 + 每块状态
3. 按切片信息逐块开始 LLM 处理
4. 处理完一片，更新一次 Redis 信息
5. 笔记存磁盘
```

**磁盘布局：**
```
data/state/notes/{task_id}/chunk-0000.json   ← 只有笔记正文 + 块序号
```

**为什么切片信息必须存 Redis**：磁盘上只有笔记正文，**没有原文**。恢复时无法通过比对原文判断"这块是不是那块" —— Redis 里那份切片信息是断点的唯一依据。

---

## 五、状态机与双进度条

### 5.1 完整状态机

```
阶段一 acquire（获取资源）
  pending      0%     排队中
  uploading    0-100% 文件正在上传（用户上传路径）
  searching    10%    正在检索资源
  downloading  20-55% 按候选逐个推进
  verifying    60%    正在校验内容
  verified     100%   校验通过，资源已就位

阶段二 note（生成笔记）
  noting       0-100% 按块推进
  noted        100%   完成

终态
  unavailable  检索无候选 → 显示上传入口
  failed       处理失败 → 显示重试
  available    文件已就位，笔记未生成（等待用户确认）
  cancelled    用户主动中止 → 显示「继续」+「删除」
```

**`uploading` 的意义**（2026-12-05 新增）：

**任务先建，文件后传**。用户点「确认开始」的那一刻任务就出现在列表里，
状态是 `uploading`；文件传完后才交给 worker。

| 输入路径 | 建任务后 | 需要用户点「✓」吗 |
|---|---|---|
| 拖入 N 个文件 | 并行上传 → 成功则直接生成笔记 | **不需要**（上传本身就是明确意图） |
| 输入书名，未命中库 | 检索 → 找到源 → 停在 `available` | **需要**（可能找错书，要用户把关） |
| 输入书名，命中库 | 直接复用文件 → 生成笔记 | 不需要 |

**上传失败就是任务失败** —— 任务在上传之前就已经存在，
所以上传异常有地方可归：状态变成 `failed`，带上错误原因。

**`available` 与 `verified` 都保留**（你确认的）：

| 状态 | 含义 |
|---|---|
| `verified` | 下载后的校验动作通过了 |
| `available` | 书已可读，笔记未生成 —— 公共源命中待用户确认时用这个 |

**用户点「✓ 确认」会写回数据库**（2026-12-05 新增）：

`book_version.user_verified` 标记**用户是否确认过这个源可用**。

| 时机 | `user_verified` |
|---|---|
| 检索到源，写进 `book_version` | `0` —— 系统找到不等于用户认可 |
| 用户点「✓ 确认」 | `1` |

下次检索同一本书时，`list_book_versions` 把 `user_verified = 1` 的版本
排在前面，复用它，不再重新去找。

**`cancelled` 不是失败**（2026-12-05 新增）：

用户可以在任务跑到一半时中止它。中止后：

| 保留的东西 | 位置 | 用途 |
|---|---|---|
| 已完成的块笔记 | 磁盘 `data/state/notes/{task_id}/` | 恢复时直接读回，不重跑 |
| 块状态（done / skipped） | Redis `pawread:task:{id}:chunks` | 断点的依据 |
| 已下载的文件 | `books/` | 恢复时不用重新检索下载 |
| 任务信息 | Redis `pawread:task:{id}` | 前端还看得到这个任务 |

点「继续」时从断点接着跑，已完成的块**不重跑、不重复烧 token**。
只有点「删除」才会清掉这些记录。

**中止的生效时机**：中止标记写进 Redis 键
`pawread:task:{task_id}:cancel`，正在跑的 worker 每处理完一块查一次，
看到标记就停下。放 Redis 而不是内存，是为了让中止请求在进程重启后依然有效。

| 接口 | 作用 |
|---|---|
| `POST /api/jobs/{id}/cancel` | 请求中止，任务置 `cancelled` |
| `POST /api/jobs/{id}/resume` | 清中止标记、重新入队，从断点继续 |
| `POST /api/jobs/{id}/delete` | 清 Redis 键 + 磁盘块笔记。**不可逆** |

### 5.2 双进度条渲染

```
┌──────────────────────────────────────────┐
│ Thinking in Systems            [noting]  │
│ #thinking-in-systems • 3:42 PM • Bob      │
│                                           │
│ 获取资源  ████████████░░░░░░░░░  100%    │  ← 进度条 1
│                                           │
│ 生成笔记  ████████░░░░░░░░░░░░░░░  35%    │  ← 进度条 2
│                                           │
│ 正在处理第 17/48 块 · 系统思维            │
│                             [查看笔记][下载] │
└──────────────────────────────────────────┘
```

| 状态 | 进度条 1 | 进度条 2 | 动作 |
|---|---|---|---|
| `searching` | 10% 脉动 | 隐藏 | — |
| `downloading` | 20-55% | 隐藏 | — |
| `verifying` | 60% 脉动 | 隐藏 | — |
| `verified` | 100% ✓ | 隐藏 | — |
| `available` | 100% ✓ | 隐藏 | **「✓ 使用这本」** |
| `noting` | 100% ✓ | 0-100% | **「中止」** |
| `noted` | 100% ✓ | 100% ✓ | **「查看笔记」+「下载」** |
| `unavailable` | 隐藏 | 隐藏 | **「上传书籍」** |
| `failed` | 隐藏 | 隐藏 | **「重试」+「上传书籍」** |
| `cancelled` | 保留 | 保留 | **「继续」+「删除」** |

---

## 六、Redis 数据结构设计

### 6.1 Key 清单

| Key | 类型 | TTL | 用途 |
|---|---|---|---|
| `pawread:task:{task_id}` | HASH | 7 天 | **任务全部信息**：发起人、创建时间、阶段、状态、错误、书名、源信息 |
| `pawread:task:{task_id}:progress` | STRING | 1 小时 | 当前阶段进度百分比（高频写） |
| `pawread:task:{task_id}:chunks` | HASH | 7 天 | **切片信息**：块序号 → 切片 JSON |
| `pawread:task:{task_id}:chunk_total` | STRING | 7 天 | 总块数 |
| `pawread:task:{task_id}:cancel` | STRING | 7 天 | **中止标记**：存在即表示用户要求中止。worker 每块查一次 |
| `pawread:task:{task_id}:index` | ZSET | 7 天 | 任务的完成时间排序（按创建顺序列表） |
| `pawread:queue:pending` | LIST | 永久 | 待处理任务队列（存 task_id） |
| `pawread:upload:{upload_id}` | HASH | 24 小时 | 上传登记信息 |
| `pawread:upload:{upload_id}:slices` | SET | 24 小时 | 已收到的分片索引 |
| `pawread:upload:task:{task_id}` | STRING | 24 小时 | **任务 → upload_id 反查**：断点续传时靠它找回上次的上传 |

### 6.2 任务 HASH 字段

```
HSET pawread:task:{task_id} \
  id              task-20261204-a3f9   \
  owner_id        42                   \
  title           "Thinking in Systems" \
  author          "Donella Meadows"     \
  book_language   en                    \
  note_language   cn                    \
  visibility      private               \
  stage           note                  \
  state           noting                \
  progress        35                    \
  detail          "正在处理第 17/48 块"  \
  error           ""                    \
  chunk_total     48                    \
  chunk_done      17                    \
  prompt_version  v3                    \
  file_path       "books/xxx.pdf"        \
  file_bytes      8388608               \
  source          "Anna's Archive"      \
  source_url      "https://..."          \
  license         "public-domain"        \
  created_time    1764870000
```

### 6.3 切片信息（断点的依据）

```
HSET pawread:task:{task_id}:chunks 0 \
  '{"index":0,"start_page":12,"end_page":24,"chapter":"系统思维",
    "approx_chars":8421,"state":"pending","note_path":"","error":""}'
```

### 6.4 块状态五态

| 状态 | 含义 | 恢复时 |
|---|---|---|
| `pending` | 还没处理 | 处理 |
| `running` | LLM 调用中 | **重跑**（上次可能被杀，笔记不一定写成功） |
| `done` | 笔记已生成 | 跳过 |
| `skipped` | 内容不足或模型判定装饰性 | 跳过 |
| `failed` | 调用失败 | 重跑 |

**进度分母固定为总块数**，被跳过的块也占位 —— 进度条能走满。

### 6.5 TTL 分层

| 数据 | TTL | 理由 |
|---|---|---|
| `progress` | 1 小时 | 高频写低价值，任务结束后没人读 |
| `task` / `chunks` / `index` | 7 天 | 任务结果要保留供查看和排查 |
| `upload` | 24 小时 | 用户可能隔天补传断掉的那片 |
| `queue:pending` | 永久 | 队列本身不该过期 |

**活跃时刷新 TTL** —— 每次写状态都 `EXPIRE`，任务在跑时 TTL 一直往后推。

### 6.6 降级

Redis 不可用 → 退回进程内字典（现有行为），流水线能跑完，失去断点续传。MySQL 不可用 → 按未登录处理，任务仍可跑但书籍不入库。

---

## 七、上传设计

### 7.1 任务先建，文件后传（2026-12-05 改）

```
POST /api/tasks/upload              → { task_ids: [...], tasks: [...] }
POST /api/upload/init               → { upload_id, slice_bytes, total_slices, received_slices }
POST /api/upload/chunk              → { upload_id, slice_index, data }
POST /api/upload/complete           → { upload_id, task_id, file_path, file_bytes }
POST /api/tasks/{task_id}/upload-failed → { ok: true }
```

**流程**：

```
用户拖入 N 个文件 → 前端校验（大小 / 类型 / 数量）
用户点「确认开始」
  ↓
【立刻创建 N 个任务】← 任务状态 = uploading
  ↓
每个任务并行上传（分片）
  ├─ 成功 → 任务状态 → 找资源 / 上传成功 → 生成笔记
  └─ 失败 → 任务状态 → failed（带错误信息）
```

**`/api/tasks/upload` 一次建 N 个任务** —— 请求体是文件清单，
返回 N 个 `task_id`。任务建好就写进 Redis，页面刷新后还看得到。

**`complete` 不再直接写三层表** —— 它把文件路径交给任务，
由 worker 统一推进落库与生成笔记。任务才是入口，
「上传成功 → 生成笔记」是一条链，中间没有第二个写入方。

**`init` 带 `task_id`** —— 上传登记里存着它，
`complete` 时靠它把文件挂回任务。

### 7.2 上传中断后的恢复（2026-12-08 改）

**上传的任务不能掉进检索路径** —— 这是本项目踩过的坑。

任务在 Redis 的 HASH 里存一个 `origin` 字段，标明它是
`upload`（用户上传）还是 `search`（按书名检索）。服务重启后
内存里的字段全没了，**来源只能从 Redis 读回来**。

不记来源的后果：上传的任务掉进 `searching` → `_lookup`，
在库里命中同一本书，任务停在 `available` 等用户点「用这一本」。
用户明明上传了文件，却要在一个他没上传的候选上做选择，
点下去处理的也不是他上传的文件。

**三种恢复场景**（`_process_locked` 按 `origin` 分流）：

| 场景 | 判断依据 | 结果 |
|---|---|---|
| 文件已到位 | `resource.file` 存在且磁盘上有 | `verified` → 落库 → 生成笔记 |
| 传了一半 | 上传登记还在（24h TTL） | 退回 `uploading`，可断点续传 |
| 传失败 / 过期 | 登记没了 | `unavailable`，等重新上传 |

**断点续传靠任务反查** —— Redis 里多一张索引
`pawread:upload:task:{task_id}` → `upload_id`。
浏览器手里只有 `task_id`，靠它找回上次的 `upload_id`
与已收到的分片，只补缺的那几片。
`/api/upload/init` 带着同一个 `task_id` 重复调用时，
复用同一个 `upload_id`，不另起炉灶。

**重新上传挂回同一个任务** —— 用户点「手动上传」时，
前端带着该 `task_id` 重新走上传流程，
`attach_uploaded_file` 把文件挂回这个任务，任务卡片还是那一张。
不新建任务 —— 新建会让同一本书在列表里出现两张卡片。

**只有上传来源的任务能这样** —— 检索失败的任务传文件解决不了问题，
`attach_uploaded_file` 按 `origin` 判定，不给它开门。

### 7.3 大小限制

```bash
PAWREAD_MAX_UPLOAD_BYTES=209715200    # 单文件 200 MiB
PAWREAD_MAX_UPLOAD_FILES=10            # 单次上传文件数
PAWREAD_UPLOAD_SLICE_MB=20            # 单片 20 MiB
```

**三层防护：**

| 层 | 作用点 |
|---|---|
| Tornado `max_body_size` | 读请求体**之前**掐断，防谎报 Content-Length |
| `Content-Length` 检查 | 快速拒绝 |
| 分片实际字节计数 | 防分片超限 |

### 7.4 扩展名白名单

```python
ALLOWED_EXTENSIONS = {".pdf", ".epub", ".txt", ".text", ".md"}
```

`extract.py` 只支持这几种。`.exe` `.sh` `.zip` 一律拒绝。

### 7.4 磁盘布局

```
data/uploads/{upload_id}/part-0000.bin
data/uploads/{upload_id}/part-0001.bin
```

分片是独立文件不是 append —— 补传某片时直接写那一个文件。

### 7.5 可见性

| 选项 | 行为 |
|---|---|
| `private`（默认） | 只有上传者能检索到 |
| `public` | `owner_id = 0` 写公共库，所有用户可检索 |

---

## 八、检索流程（公共源优先 + 用户确认）

```
用户输入书名 + 笔记语言
  ↓
① 查 MySQL 三层结构
   book（公共库 owner_id=0 → 私有库 owner_id=用户 id）
   → book_version（该书的版本列表）
   → note（版本 + 当前语言 + status=complete？）
  ↓
命中？
  ├─ 是 → 显示书籍卡片 + 右上角「✓」按钮
  │        **不自动启动**
  │        ↓
  │        用户点「✓」
  │          ↓
  │        **把该版本标记为 `user_verified = 1`**（用户认证过这个源）
  │          ↓
  │        当前语言笔记已完整（note.status = complete 且 note.language 匹配）？
  │          ├─ 是 → 直接展示笔记，不调 LLM
  │          └─ 否 → 复用该版本的文件，进笔记阶段
  └─ 否 → 走外网检索
           ↓
         searching (10%) → downloading (20-55%) → verifying (60%) → verified (100%)
           ↓
         落库：book → book_version → note（status=none，user_verified = 0）
           ↓
         切文章 → 切片信息存 Redis
           ↓
         进度条 2 启动：noting (0-100%，按块推进)
           ↓
         noted (100%) → 「查看笔记」+「下载」
```

**为什么命中公共源要用户点「✓」**：命中不等于用户要读这本书的笔记。自动启动会白烧 token。

**`user_verified` 的作用**（2026-12-05 新增）：

系统检索到的源写进 `book_version` 时 `user_verified = 0` —— **系统找到不等于用户认可**。
用户点「✓ 确认」之后才置 1。下次检索同一本书时，
`list_book_versions` 把认证过的版本排在前面，复用它，不再重新去找。

**检索无候选 → `unavailable` → 显示上传入口。**

---

## 九、多语言

### 9.1 支持的笔记语言

| 代码 | 语言 | 代码 | 语言 |
|---|---|---|---|
| `zh` | 中文（简体） | `fr` | Français |
| `en` | English | `ru` | Русский |
| `es` | Español | `pt` | Português |
| `it` | Italiano | `ar` | العربية |
| `ko` | 한국어 | `hi` | हिन्दी |
| `ja` | 日本語 | `vi` | Tiếng Việt |
| `de` | Deutsch | `th` | ไทย |
| `nl` | Nederlands | `tr` | Türkçe |

### 9.2 默认语言

读浏览器 `Accept-Language` 头 → 匹配最近的支持语言 → 匹配不上默认 `zh`。

**用户可在生成前手动改。** 不建用户偏好表。

---

## 十、数据库访问层

**Pawrune 模式**（已核实）：

```python
# pawread/web/db.py —— 已是这个结构
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker

engine = create_async_engine(
    "mysql+asyncmy://root:***@127.0.0.1:3306/pawread?charset=utf8mb4",
    pool_size=50, max_overflow=20, pool_timeout=30, pool_recycle=1800,
)
_AsyncSession = sessionmaker(bind=engine, class_=AsyncSession,
                             expire_on_commit=False, autocommit=False,
                             autoflush=False)
```

**现有 `db.py` 已实现此模式并连通验证** ✅

---

## 十一、已完成（本分支已落地）

| # | 内容 | 文件 | 验证 |
|---|---|---|---|
| 1 | SQLAlchemy 2.0 ORM 模型（`User` / `Book` / `BookVersion` / `Note`） | `pawread/web/orm.py` | ✅ |
| 2 | 异步引擎 + AsyncSession（`mysql+asyncmy`） | `pawread/web/db.py` | ✅ 连真实验证 |
| 3 | 四张表建表（`user` / `book` / `book_version` / `note`） | `data/schema.sql` | ✅ DDL 核对通过 |
| 4 | `redis.asyncio` 单例 + 键名 + TTL 分层 | `pawread/web/redis_client.py` | ✅ |
| 5 | 切片信息存 Redis + 笔记落磁盘 | `pawread/web/resume.py` | ✅ |
| 6 | 断点续传读块 | `pawread/reader.py::read_chunks_resumable()` | ✅ |
| 7 | `auth.exchange_code` 改异步 | `pawread/web/auth.py` | ✅ |
| 8 | 三层表结构的 CRUD 函数 | `pawread/web/db.py` | ✅ 15 项测试 |
| 9 | `task` 表删除，任务相关函数移除 | `pawread/web/db.py` | ✅ 无残留引用 |
| 10 | **任务状态全存 Redis**（单 HASH + 独立进度键） | `pawread/web/task_state.py` | ✅ 18 项测试 |
| 11 | **状态机加 `verified` / `available` 两态** | `pawread/web/task_state.py` | ✅ |
| 12 | **双阶段进度**（`acquire` / `note` 独立） | `pawread/web/task_state.py`、`pawread/web/jobs.py` | ✅ |
| 13 | **流水线模块**：归一书名、语言协商、三层落库 | `pawread/web/pipeline.py` | ✅ 10 项测试 |
| 14 | **任务队列改造**：查库 → 检索 → 下载 → 校验 → 落库 → 读书 | `pawread/web/jobs.py` | ✅ 3 项测试 |
| 15 | **公共库优先检索 + 命中后等用户确认** | `pawread/web/jobs.py` | ✅ |
| 16 | **分片上传**（20MB/片，可续传） | `pawread/web/upload.py` | ✅ |
| 17 | **API**：任务查询、确认使用、上传三接口、笔记下载 | `pawread/web/api.py` | ✅ 浏览器验证 |
| 18 | **前端双进度条 + 9 个状态样式 + 真动作按钮** | `static/js/jobcard.js`、`static/js/ingest.js` | ✅ 浏览器验证 |
| 19 | **上传面板**（分片、进度、断点补传） | `templates_pawread/ingest.html` | ✅ |
| 20 | **i18n 补齐**（4 种语言 × 21 个新键） | `static/js/i18n.js` | ✅ 6 项结构测试 |
| 21 | **任务先建、文件后传**：建任务 API + `uploading` 状态 | `pawread/web/api.py`、`pawread/web/task_state.py`、`pawread/web/jobs.py` | ✅ 端到端验证 |
| 22 | **上传失败即任务失败** | `pawread/web/api.py`、`pawread/web/jobs.py` | ✅ 端到端验证 |
| 23 | **多文件上传**：拖拽 + 多选 + 每文件独立进度条 | `templates_pawread/ingest.html`、`static/js/ingest.js` | ✅ |
| 24 | **用户认证可用**：`book_version.user_verified` | `pawread/web/orm.py`、`pawread/web/db.py`、`pawread/web/api.py` | ✅ 端到端验证 |
| 25 | **补列迁移**（`create_all()` 不给已有表加字段） | `pawread/web/db.py`、`pawread/web/app.py` | ✅ 幂等验证 |
| 26 | **`to_dict()` 输出 `progress`**（前端进度条修复） | `pawread/web/jobs.py` | ✅ 12 状态浏览器验证 |
| 27 | **前后端状态一致性护栏**（状态文案 vs 状态机） | `tests/test_i18n.py` | ✅ |
| 28 | **任务字典字段契约** | `tests/test_job_contract.py` | ✅ |

**当前测试状态**：`120 passed`（`pytest tests/`）

**已修的 bug**：
- `pawread/web/jobs.py` 的 `Job.to_dict()` **没有输出 `progress` 字段** ——
  前端两条进度条永远显示 0%。
  内存里的 `Job.progress` 有值（`_set_state` 一直在设），
  但广播给前端的字典里根本没这个字段，前端读的是 `undefined`。
  **最难发现**：`noting` / `noted` 的进度是前端按阶段推导的
  （`stage === note` 时第一条条固定 100%），看起来正常，
  所以只有「获取资源」这条进度条一直是 0%。
  已加 `progress` 字段，并让 `_set_state` 在 `progress=None` 时
  用 `STATE_DEFAULT_PROGRESS`（与 Redis 规则一致）。
  已加 `tests/test_job_contract.py` 守住字段契约。
- `static/js/ingest.js` 的 `renderUploadList()` 里 `percent` 声明成 `const`，
  却在「上传完成」分支里赋 `percent = 100` —— 上传成功的那一下抛
  `TypeError: Assignment to constant variable.`，被 `catch` 吞掉，
  于是**每个上传成功的文件都被标成「上传失败」**，
  还会误调 `/api/tasks/{id}/upload-failed` 把任务标成失败。
  已改成 `let`。
- `handlers.py` 的 `GoogleCallbackHandler.get` 里用了 `await` 但函数不是 async
  —— 已改 `async def` + `exchange_code` 改 `run_in_executor`。
- `db.py` 的 `to_dict()` 在 `flush()` 后读 `server_default` 字段会触发
  惰性加载，异步会话下抛 `MissingGreenlet` —— 已加 `await session.refresh(record)`。
- `jobs.py` 的 `_set_state()` 参数顺序是 `(state, progress, detail)`，
  之前写成 `(state, detail, progress)` —— 位置参数传进度会串位，
  Redis 里写入的进度变成中文状态说明，抛
  `TypeError: '<' not supported between instances of 'str' and 'int'`。
- `redis_client.close_redis()` 原来用 `aclose()` —— 事件循环已关闭时
  释放连接会抛 `RuntimeError: Event loop is closed`。已改用 `disconnect()`。
- `static/js/i18n.js` 的中文块里 `ingest.ph` 与 `ingest.f1t` 挤在同一行
  —— `ingest.f1t` 从来没被解析出来，中文界面那个标题一直是坏的。
- 四个语言的新键曾全部插进 `cn` 块 —— 后写的覆盖先写的，
  所有语言都显示最后写入的那一种。已按语言分别插入，并加结构测试护栏。
- `llm.py` 的 `ModelPool` 没有 `has_tier()` —— 降档逻辑 `_next_tier()`
  调用它时抛 `AttributeError`。降档代码写好了但从未真正生效。
- `llm.py` 的 `complete()` 从不降档 —— `FALLBACK_TIERS` 定义了但一次没调，
  额度用尽时整本书直接失败。已接上。
- `llm.py` 只走原生端点 —— `qwen4-max`、`qwen3.7-plus` 等 47 个模型
  在原生端点返回 `400 url error`。已加兼容端点回退，可用模型从 39 个扩到 86 个。
- `jobs.py` 的 `_read()` 硬写 `LLMClient(tier="test")` —— `test` 档的
  `qwen-flash` 额度已用尽，每本书都要先撞一次 403 再降档。
  已改为读 `PAWREAD_LLM_TIER`，默认 `standard`。
- `tests/test_real_e2e.py` 硬取 `chunks[:1]` —— 《Poor Charlie's Almanack》
  的第 0 块是目录页，judge 正确判定为装饰性内容并跳过，断言「有笔记正文」
  必然失败。已改为用真实 judge 挑一个能产出笔记的块。

---

## 十一之二、任务中止与恢复（2026-12-05 新增）

| 能力 | 状态 |
|---|---|
| 中止正在跑的任务 | ✅ |
| 从断点恢复，不重跑已完成的块 | ✅ |
| 删除任务（清 Redis 键 + 磁盘块笔记） | ✅ |
| 前端按钮与 4 种语言文案 | ✅ |
| 单元测试（14 项） | ✅ `tests/test_task_cancel.py` |

**实现要点**：

| 文件 | 改动 |
|---|---|
| `pawread/web/redis_client.py` | 新增 `cancel_key()` |
| `pawread/web/task_state.py` | 新增 `request_cancel()` / `is_cancelled()` / `clear_cancel()`；新增 `STATE_CANCELLED` |
| `pawread/reader.py` | 块循环每块前查中止标记，看到就停 |
| `pawread/web/jobs.py` | 新增 `JobRunner.cancel()` / `.resume()` / `.delete()`；`_read()` 识别中止状态 |
| `pawread/web/api.py` | 新增三个 handler |
| `pawread/web/app.py` | 注册三条路由 |
| `static/js/jobcard.js` | `cancelled` 状态样式 + 三个动作按钮 |
| `static/js/ingest.js` | 三个点击处理 |
| `static/js/i18n.js` | 4 种语言 × 8 个新键 |

**为什么中止标记放 Redis**：进程重启后中止请求依然有效。
放内存的话，重启就丢失，用户点了中止但任务还在跑。

---

## 十一之三、真实调用发现的问题（2026-12-05）

这一节记录跑真实链路时发现的五个问题。五个都已修复。

### 1. 中文段落被当成噪声页丢弃

**现象**：用中文测试书跑完整上传流程，`build_chunks` 只切出 **1 块**
（8 个章节被合并），且正文被清空。

**原因**：`extract.is_noise_page()` 判定噪声页的依据是
「英文字母构成的词少于 3 个」：

```python
words = re.findall(r"[A-Za-z]{3,}", stripped)
return len(words) < NOISE_MIN_WORDS
```

中文段落里一个英文字母都没有，`words` 恒为空，于是
**任何不足 120 字的中文段落都被判成噪声页丢弃**。

这个项目默认笔记语言是中文（`note_language = cn`），
而 `is_front_matter` 的关键词表里已经带了「版权」「ISBN」——
说明作者考虑过中文，只是漏了噪声判定这一处。

**修复**（`pawread/extract.py`）：噪声判定改成中英文分开算。
英文段落数英文单词，中文段落数汉字，两种都不达标才算噪声。

```python
words = re.findall(r"[A-Za-z]{3,}", stripped)
if len(words) >= NOISE_MIN_WORDS:
    return False
cjk_chars = re.findall(r"[\u4e00-\u9fff\u3400-\u4dbf]", stripped)
return len(cjk_chars) < NOISE_MIN_CJK_CHARS
```

**验证**：修复后同一本中文书切出 **4 块**，全部通过
`MIN_CHUNK_CHARS` 检查。回归测试见 `tests/test_text_filters.py`。

### 2. `qwen-plus` 把「不允许丢失内容」理解成「必须逐字誊录」

**现象**：真实上传流程跑完后，4 块笔记全是逐字誊录 ——

```
【严格按原文逐字逐句还原、无删减、无压缩、无改写、无概括、无解释性增补的原始内容笔记】
书名：《系统之美-测试版》
章节：第一章 复利的秘密

正文（完整、精确、一字不差）：

假设你每年投入一百元，年化收益率是百分之十。……
```

没有 Markdown 小节、没有要点列表，只有一句自我声明加原文副本。

**排查过程**（每一步都排除了）：

| 假设 | 验证方式 | 结果 |
|---|---|---|
| 提示词本身有问题 | 同一块原文单独调 v3 | ❌ 产出正常，7-9 个小节 |
| 模型偶发抽风 | 同提示词连调 6 次 | ❌ 6/6 全部正常，0 次誊录 |
| `strip_preamble` 误删了内容 | 直接跑正则看是否命中 | ❌ 两个正则都没命中 |
| 提示词模板渲染有差异 | 打印渲染后的完整提示词 | ❌ 与手工构造完全一致 |
| **档位不同 → 模型不同** | 查 `llm_tier()` 默认值 | ✅ **命中** |

**根因**：`llm_tier()` 默认返回 `standard` 档（`pawread/web/jobs.py:64`），
该档第一个模型是 **`qwen-plus`**。而 `reader/v3.txt` 只有一句：

```
生成详细笔记，不允许丢失和压缩内容，不要修改原意，禁止偷懒！！！
```

「不允许丢失和压缩内容」这句话，`qwen-plus` 理解成
「必须逐字复现原文」，`qwen-flash` 则理解成「写详细笔记」。

**为什么原来没发现**：`reader.py` 的注释写着 v3 是「实测这一句就足以
产出层次分明的结构化笔记」—— 那次实测用的是 `test` 档的
`qwen-flash`。**在 `test` 档测出的结论不能推广到 `standard` 档。**

**修复**：默认提示词从 `v3` 改为 `v1`。`v1.txt` 是完整的结构化笔记
提示词，明确要求「用 `###` 组织小节」「`- **要点标签**：展开说明`」。

同一块中文原文在 `qwen-plus` 上的对比：

| 提示词 | 长度 | 小节数 | 结果 |
|---|---|---|---|
| `v1` | 1204 字 | 4 | ✅ 结构化笔记 |
| `v3` | 1262 字 | 0 | ❌ 逐字誊录 |

改动位置：`pawread/reader.py`（2 处默认值 + 文档）、
`pawread/web/pipeline.py`（1 处默认值）。

### 3. 整篇笔记被包在 ```markdown 围栏里

**现象**：切到 `v1` 之后，笔记内容对了，但每章开头都是
`` ```markdown ``，结尾是 `` ``` ``。渲染出来整章是一个代码块，
标题和列表全都不生效。

**原因**：`v1.txt` 的格式示例用的是围栏形式，模型照抄了。

**修复**（`pawread/reader.py` 的 `strip_preamble`）：剥掉围栏行本身，
保留里面的内容。

```python
lines = [ln for ln in lines
         if not re.match(r"^\s*```+\s*(markdown|md)?\s*$", ln)]
```

### 4. 模型调用把整个事件循环卡住

**现象**：真实跑上传流程时，`/api/upload/tasks` 请求**永远不返回**，
连 `/api/jobs` 也跟着无响应（连续 20 秒超时）。

**排查**：用 `sample` 抓进程的调用栈，主线程停在

```
_ssl__SSLSocket_read → PySSL_select → poll
```

也就是**同步的 HTTPS 读**。

**原因**：`LLMClient.complete` 是同步的（内部用 `requests`），
而 `reader.py` 的异步函数里直接调它：

```python
async def _read_one_chunk(...):
    ...
    content, usage = client.complete(prompt, ...)   # 同步调用
```

一次调用要几秒到几十秒。Tornado 是单线程事件循环，
这段时间里**所有** HTTP 请求都排不上队 —— 不只是上传接口。
用户点「中止任务」也没用，因为中止请求本身也被卡住了。

**修复**（`pawread/reader.py`）：加一层包装，把同步调用挪到线程池。

```python
async def _complete_async(client: LLMClient, prompt: str, **kwargs: Any) -> tuple:
    return await asyncio.to_thread(client.complete, prompt, **kwargs)
```

异步路径（`_read_one_chunk`、`read_chunks_resumable`）全部改用它。
同步路径（`read_chunks`、`merge_notes`）保持同步调用 ——
它们不在事件循环里跑。

`jobs.py` 里下载外网资源早就用了 `run_in_executor`，
模型调用漏了同一套处理。

**验证**：修复后模型调用进行中，`/api/jobs` 响应耗时 **1-20 毫秒**
（修复前是 20 秒超时）。

### 5. 块级进度从不推给前端

**现象**：WebSocket 连上了，但整本书处理期间**一条推送都没有**。
前端只能显示一个不动的百分比。

实测：一本 142 块的书，处理期间 WebSocket 零推送。

**原因**：`jobs.py` 的 `_read()` 只在**整本书处理完**之后
广播一次（第 867 行）。块级的进度更新没有出口。

**修复**：

1. `reader.read_chunks_resumable` 增加 `on_progress` 回调参数，
   每处理完一块调一次。
2. `jobs.py` 的 `_read()` 传入回调，回调里更新内存状态、
   广播 WebSocket、写入 Redis。

```python
def report_progress(finished: int, total: int) -> None:
    percent = int(100 * finished / total) if total else 100
    job.progress = percent
    job.detail = f"正在处理第 {finished}/{total} 块"
    self._broadcast(job)
```

3. 进度**本地计数**，不查 Redis —— Redis 那次写可能因为块还没进
   清单而失败（`update_chunk_state` 遇到清单外的块直接返回 False），
   查回来的数字会永远停在 0。本地计数只多不少，
   Redis 是断点续传的依据，不是计数的依据。

**验证**：修复后收到完整的状态序列：

```
uploading → pending → verified → noting(0%)
→ noting(25%) → noting(50%) → noting(75%) → noting(100%)
→ noting(已处理 4/4 块) → noted(已完成)
```

### 复现与验证脚本

| 脚本 | 作用 |
|---|---|
| `tests/test_real_upload_flow.py` | 真实分片上传 → 真实 LLM → 真实 MySQL 的端到端 |
| `tests/test_prompt_stability.py` | 同提示词连调 6 次，检验产出稳定性 |
| `tests/test_prompt_repro.py` | 四种参数组合对比，定位触发条件 |
| `tests/test_text_filters.py` | 中文噪声判定与围栏剥离的回归测试（纯函数，不调 LLM） |
| `tests/test_async_behaviour.py` | 事件循环不被阻塞、块级进度回调、默认提示词版本 |

**环境**：Python 3.11（`/Users/topaz/Projects/py311`）、本机 Redis、
本机 MySQL `pawread` 库、真实百炼模型。**不 mock 任何一环。**

---

## 十二、TODO 清单（按优先级）

### P3 —— 收尾

| # | 内容 | 状态 |
|---|---|---|
| 17 | 端到端验证（上传 → 检索 → 生成 → 下载） | ✅ 真实 LLM 调用已验证（2026-12-05）。外网检索与下载仍未验证（需住宅代理）。 |
| 18 | 更新 README | ⬜ 未做 |

### 剩余待验证

| # | 内容 | 说明 |
|---|---|---|
| A | 真实 LLM 生成的笔记内容 | ✅ 已验证（2026-12-05）。`tests/test_real_e2e.py` 用真实百炼模型跑通，走完切块 → judge → 生成 → 落盘 → 渲染 Markdown 的全链路。中文书也验证过 —— 见「十一之三」第 1、2 条。 |
| E | 块级进度实时推送 | ✅ 已验证（2026-12-05）。见「十一之三」第 5 条：WebSocket 能收到 25%/50%/75% 的块级进度。 |
| F | 模型调用期间 API 不阻塞 | ✅ 已验证（2026-12-05）。见「十一之三」第 4 条：调用期间 `/api/jobs` 响应 1-20 毫秒。 |
| B | 外网检索与下载 | 走住宅代理，本地网络环境未验证。 |
| C | 断点续传的跨进程恢复 | 逻辑已测（`test_resume_after_interruption`、`test_resume_does_not_rerun_finished_chunks`），但没在真实 kill -9 后验证过。 |
| D | 中止与恢复的浏览器全流程 | 后端 14 项单元测试已过，前端按钮已接上，但中止 → 恢复的完整浏览器流程未人工验证。 |

---

## 十三、待确认

**Q1. `note` 表要不要加 `visibility` 字段？**

当前设计里笔记一旦生成就是只读事实。要不要支持「重新生成」？
重新生成会覆盖同一个 `(version_id, language)` 的记录，`contributor_id` 更新。

**Q2. 笔记 Markdown 的路径规范确认**

现���用 `notes/{owner_id}/{normalized_title}_{language}.md`，公共库放 `notes/public/`。

**Q3. `book_version.version_label` 从哪来？**

上传时自动生成（「用户上传（cn）」），检索下载的自动生成（「原始文件（en）」）。
用户能不能手动改？

**Q4. 同一本书的多个版本，笔记要分别生成吗？**

建议只给用户选中的那个版本生成 —— 用户上传哪个版本就出哪个版本的笔记。

**Q5. 检索命中公共源时，用户点「✓」之后选哪个版本？**

当前取第一个版本。应该让用户在确认前选版本吗？
