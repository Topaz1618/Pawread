-- Pawread 数据表
--
-- 四张表：
--   user  —— 用户账号（与 codepaw 家族共用同一套 Google OAuth 账号体系）
--   book  —— 书籍实体。一本书的"作品"信息，不含具体文件
--   book_version —— 书籍的具体版本（不同的文件、不同的翻译、不同的版次）
--   note  —— 某版本的某语言笔记。外键指向 book_version
--
-- **为什么要拆成三张**：
--   一本书（如《系统之美》）可以有多个版本 —— 中译本、原版 PDF、
--   不同出版社的排版。每个版本的页码、章节划分、文件都不同，
--   所以**笔记必须挂在版本上**，不能挂在书上。
--   每个版本可以有多种语言的笔记 —— 同一本英文原版可以出中文笔记、
--   日文笔记。每个版本 + 每种语言 = 一份笔记。
--
--   book          1 ──< book_version 1 ──< note
--
-- 运维说明：这些表由 `pawread/web/orm.py` 的 ORM 定义同步维护
--（`db.create_all()`），本文件是给人看的结构说明与部署时的建表依据。
-- 两者字段必须保持一致。

-- ---------------------------------------------------------------------------
-- user
-- ---------------------------------------------------------------------------
-- `login_service` 记录账号是从哪个服务登录的，这里固定为 'Pawread'。

CREATE TABLE IF NOT EXISTS `user` (
  `id` int NOT NULL AUTO_INCREMENT,
  `username` varchar(100) NOT NULL,
  `email` varchar(100) NOT NULL,
  `password` varchar(255) DEFAULT NULL,
  `profile_picture` varchar(255) DEFAULT NULL,
  `rewards` int DEFAULT NULL,
  `member_level` int DEFAULT 1,
  `role` int DEFAULT 0,
  `registration_type` int DEFAULT 0,
  `is_member` tinyint(1) DEFAULT 0,
  `is_deleted` tinyint(1) DEFAULT 0,
  `created_time` datetime DEFAULT CURRENT_TIMESTAMP,
  `provider` int DEFAULT 0,
  `ab` int DEFAULT NULL,
  `login_service` varchar(100) DEFAULT 'Pawread',
  `age` int DEFAULT NULL,
  `height` float DEFAULT NULL,
  `weight` float DEFAULT NULL,
  `gender` varchar(10) DEFAULT NULL,
  -- 用户自带的模型配置（BYOK）。
  -- `llm_api_key` 存的是 Fernet 密文，永远不存明文。
  `llm_provider` varchar(64) NOT NULL DEFAULT '',
  `llm_base_url` varchar(512) NOT NULL DEFAULT '',
  `llm_api_key` varchar(1024) NOT NULL DEFAULT '',
  `llm_models` text,
  `llm_updated_time` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `email` (`email`),
  KEY `idx_login_service` (`login_service`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------------------
-- user_usage
-- ---------------------------------------------------------------------------
-- 一行 = 一个用户的累计用量。
--
-- 为什么不每次对 usage_log 求和：明细会越来越长，资料页打开一次
-- 就全表扫描一次。这里在记账时增量更新，读取是主键查询。
--
-- `cost_micro_cny` 单位是"微元人民币"（1 元 = 1,000,000），
-- 用整数避免浮点累加误差。
CREATE TABLE IF NOT EXISTS `user_usage` (
  `user_id` int NOT NULL,
  `prompt_tokens` bigint NOT NULL DEFAULT 0,
  `completion_tokens` bigint NOT NULL DEFAULT 0,
  `total_tokens` bigint NOT NULL DEFAULT 0,
  `cost_micro_cny` bigint NOT NULL DEFAULT 0,
  `task_count` int NOT NULL DEFAULT 0,
  `updated_time` datetime DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`user_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------------------
-- usage_log
-- ---------------------------------------------------------------------------
-- 一行 = 一个任务的一次记账。
--
-- 按任务记而不是按每次模型调用记：一本书由几十上百次调用组成，
-- 用户关心的是"这本书花了多少"。调用级细节在任务日志里。
CREATE TABLE IF NOT EXISTS `usage_log` (
  `id` int NOT NULL AUTO_INCREMENT,
  `user_id` int NOT NULL,
  `task_id` varchar(64) NOT NULL DEFAULT '',
  `book_id` int DEFAULT NULL,
  -- 书名快照：书籍被删之后明细仍然可读。
  `title` varchar(255) NOT NULL DEFAULT '',
  `language` varchar(16) NOT NULL DEFAULT 'cn',
  `note_depth` varchar(16) NOT NULL DEFAULT 'key' COMMENT '用量对应的笔记详细程度：key / full',
  `models` varchar(512) NOT NULL DEFAULT '',
  `prompt_tokens` int NOT NULL DEFAULT 0,
  `completion_tokens` int NOT NULL DEFAULT 0,
  `total_tokens` int NOT NULL DEFAULT 0,
  `cost_micro_cny` bigint NOT NULL DEFAULT 0,
  `duration_ms` bigint NOT NULL DEFAULT 0,
  `used_own_key` tinyint(1) NOT NULL DEFAULT 0,
  `created_time` datetime DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  KEY `idx_usage_user_time` (`user_id`, `created_time`),
  KEY `idx_usage_task` (`task_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------------------
-- book
-- ---------------------------------------------------------------------------
-- 一行 = 一部"作品"（抽象的书），与具体文件无关，**全局唯一**。
--
-- **这一列不是所有权** —— `owner_id` 只记录谁第一次建立了这条记录。
-- 一部作品可能被多个用户关联，把归属写在这一列上，两个人上传同一本书
-- 就必须各建一行，版本、笔记、收藏全被拆散。归属改由 `user_book` 表达。
--
-- `book_language` 是书籍本身的语言，与 `note.language` 是两回事：
--   book_language  —— 书籍本身的语言（英文原书是 en，中文原书是 zh）
--   note.language  —— 笔记输出的语言（同一本英文书可以出中文笔记）
--
-- `normalized_title` 是归一后的标题（去副标题、连字符、空白、统一大小写）。
-- **它不是身份键**，只是展示与搜索用的普通索引。书的身份是文件内容
-- （`book_version.file_sha256` 全局唯一）：同名不同内容各自成书，
-- 同内容不同名是同一本书。

CREATE TABLE IF NOT EXISTS `book` (
  `id` int NOT NULL AUTO_INCREMENT,
  `owner_id` int NOT NULL DEFAULT 0 COMMENT '创建者 id；0 表示系统；不代表所有权',
  `title` varchar(255) NOT NULL COMMENT '原始书名',
  `normalized_title` varchar(255) NOT NULL DEFAULT '' COMMENT '归一后的标题，仅供展示与搜索',
  `author` varchar(255) NOT NULL DEFAULT '' COMMENT '作者',
  `book_language` varchar(16) NOT NULL DEFAULT 'cn' COMMENT '书籍本身的语言',
  `description` text COMMENT '简介',
  `uploader_id` int NOT NULL DEFAULT 0 COMMENT '首次上传者 id；0 表示非上传来源',
  `uploaded_time` datetime DEFAULT NULL COMMENT '首次上传时间',
  `created_time` datetime DEFAULT CURRENT_TIMESTAMP,
  `updated_time` datetime DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  KEY `idx_book_normalized_title` (`normalized_title`),
  KEY `idx_owner` (`owner_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------------------
-- user_book
-- ---------------------------------------------------------------------------
-- 一行 = 某个用户「关联了」某部作品 —— 这是他的个人书架条目。
--
-- **为什么要有这张表**：作品只有一行，但每个用户都要能独立处置它。
-- 同一部作品被三个人关联就是三行，各自独立：
--   用户 A 设为私密、用户 B 设为公开、用户 C 把它从书架删掉，
--   三件事互不影响，`book` 行和磁盘文件都不动。
--
-- `role` 区分「谁建立的这条 book 记录」（creator）与
-- 「后来关联进来的」（owner）。
--
-- `visibility` 是**这个用户自己**的选择 —— 他公开一本书，
-- 只是让别人也能看到他关联的这本书，不改别人对同一本书的处置。
--
-- `is_deleted` 是软删 —— 置 1 表示他从自己的书架移除了它。
-- `book` 行、`book_version`、笔记、磁盘文件、别人的条目全部保留。
--
-- **`user_id = 0` 是公共库这一特殊条目** —— 有这一行就表示
-- 这本书归公共库，人人可见。它与「某个用户把它设为 public」
-- 在权限判断上等价，但语义不同：前者是系统收录，后者是用户分享。
CREATE TABLE IF NOT EXISTS `user_book` (
  `id` int NOT NULL AUTO_INCREMENT,
  `user_id` int NOT NULL COMMENT '关联者 id；0 表示公共库条目',
  `book_id` int NOT NULL COMMENT '作品 id',
  `role` enum('creator','owner') NOT NULL DEFAULT 'owner' COMMENT 'creator=建立记录者，owner=后来关联者',
  `visibility` enum('private','public') NOT NULL DEFAULT 'private' COMMENT '这个用户自己的可见性选择',
  `is_deleted` tinyint(1) NOT NULL DEFAULT 0 COMMENT '软删标记；1=已从该用户书架移除',
  `created_time` datetime DEFAULT CURRENT_TIMESTAMP,
  `updated_time` datetime DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `idx_user_book_user_book` (`user_id`, `book_id`),
  KEY `idx_user_book_book` (`book_id`),
  KEY `idx_user_book_active` (`user_id`, `is_deleted`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------------------
-- book_version
-- ---------------------------------------------------------------------------
-- 一行 = 一本书的一个具体版本（一个具体的文件）。
--
-- **为什么要单独一张表**：同一本书可能有多个版本 ——
-- 中译本、原版扫描件、不同出版社的排版版次。它们的页码、章节划分、
-- 文件大小、校验和全都不同。笔记必须挂在版本上，因为「第 42 块对应
-- 原文第 187 到 203 页」这种定位只在具体版本里才有意义。
--
-- `version_label` 是版本的可读标识，例如「中译本」「第 3 版」「英文原版」。
-- `isbn` 来自书籍元数据；`page_count` 与 `file_sha256` 是本项目
-- 在解析文件时自己算出来的，用来区分两个内容相同但文件名不同的副本。
--
-- `user_verified` 标记**用户是否确认过这个源可用**。检索到的源默认是 0 ——
-- 系统找到不等于用户认可。用户点「✓ 确认」之后才置 1。下次检索同一本书时
-- 优先复用 `user_verified = 1` 的版本，不再重新去找。
--
-- `owner_id` 与 `book.owner_id` 保持一致 —— 私有书的版本只对主人可见。
-- `source_type` 记录这个文件怎么来的：
--   uploaded   —— 用户上传
--   downloaded —— 外网检索后下载
--   public     —— 从公共库复用（文件本身在公共库，本行只是引用）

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
  `user_verified` tinyint(1) NOT NULL DEFAULT 0 COMMENT '用户是否确认过这个源可用',
  `uploaded_time` datetime DEFAULT NULL COMMENT '上传时间',
  `created_time` datetime DEFAULT CURRENT_TIMESTAMP,
  `updated_time` datetime DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  KEY `idx_book` (`book_id`),
  KEY `idx_owner` (`owner_id`),
  -- 文件内容是全局身份：同一份文件全系统只存一行、一份。
  UNIQUE KEY `idx_sha256` (`file_sha256`),
  KEY `idx_lookup` (`owner_id`, `language`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------------------
-- note
-- ---------------------------------------------------------------------------
-- 一行 = 某个版本的一种语言笔记。
--
-- **唯一键 `version_language` 就是「每个版本每种语言只有一份笔记」**。
-- 换句话说：一个版本可以有多份笔记（不同语言），
-- 一份笔记只属于一个版本、一种语言。
--
-- `status` 三态：
--   none     —— 还没开始生成
--   partial  —— 生成到一半中断了，可以续传
--   complete —— 已完成，可直接复用
--
-- `contributor_id` 是生成这份笔记的人。它与 `book_version.uploader_id`
-- 是两个人 —— 用户 A 上传了书，用户 B 在公共库生成了一份中文笔记，
-- 那份笔记的贡献者是 B。
--
-- `prompt_version` 记录用的是哪版提示词。提示词升级后旧笔记要标记失效，
-- 所以这个字段参与查询。

CREATE TABLE IF NOT EXISTS `note` (
  `id` int NOT NULL AUTO_INCREMENT,
  `book_version_id` int NOT NULL COMMENT '所属版本 id',
  `book_id` int NOT NULL COMMENT '冗余的书籍 id，便于按书查',
  `user_id` int NOT NULL DEFAULT 0 COMMENT '笔记所有者 id；0 表示公共库',
  `visibility` enum('private','public') NOT NULL DEFAULT 'private' COMMENT '笔记自身的可见性；公开的前提是书籍公开',
  `is_deleted` tinyint(1) NOT NULL DEFAULT 0 COMMENT '软删标记；1=用户已删除，行与文件保留',
  `deleted_time` datetime DEFAULT NULL COMMENT '删除时间',
  `language` varchar(16) NOT NULL DEFAULT 'cn' COMMENT '笔记输出的语言',
  `status` enum('none','partial','complete') NOT NULL DEFAULT 'none' COMMENT '笔记完成度',
  `file_path` varchar(512) DEFAULT NULL COMMENT '笔记 Markdown 的磁盘路径',
  `file_bytes` bigint NOT NULL DEFAULT 0 COMMENT '笔记字节数',
  `chunk_total` int NOT NULL DEFAULT 0 COMMENT '总块数',
  `chunk_done` int NOT NULL DEFAULT 0 COMMENT '已完成块数',
  `prompt_version` varchar(16) NOT NULL DEFAULT 'v3' COMMENT '生成用的提示词版本',
  `note_depth` varchar(16) NOT NULL DEFAULT 'key' COMMENT '笔记详细程度：key / full',
  `contributor_id` int DEFAULT NULL COMMENT '笔记贡献者 id',
  `created_time` datetime DEFAULT CURRENT_TIMESTAMP COMMENT '笔记开始生成的时间',
  `completed_time` datetime DEFAULT NULL COMMENT '笔记完成时间',
  `updated_time` datetime DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  -- 笔记属于用户，不属于版本：同一版本可被多个用户各写一份。
  UNIQUE KEY `idx_note_book_user_language` (`book_id`, `user_id`, `language`),
  KEY `idx_note_version` (`book_version_id`),
  KEY `idx_book` (`book_id`),
  KEY `idx_book_language` (`book_id`, `language`),
  KEY `idx_status` (`status`),
  KEY `idx_contributor` (`contributor_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------------------
-- book_favorite
-- ---------------------------------------------------------------------------
-- 一行 = 某个用户收藏了某本书。
--
-- 唯一键 `user_book` 保证同一用户对同一本书只有一条收藏记录，
-- 重复点收藏不会插出多行。
CREATE TABLE IF NOT EXISTS `book_favorite` (
  `id` int NOT NULL AUTO_INCREMENT,
  `user_id` int NOT NULL COMMENT '收藏者 id',
  `book_id` int NOT NULL COMMENT '被收藏的书籍 id',
  `created_time` datetime DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `idx_favorite_user_book` (`user_id`, `book_id`),
  KEY `idx_favorite_book` (`book_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------------------
-- note_like
-- ---------------------------------------------------------------------------
-- 一行 = 某个用户点赞了一份笔记。
--
-- 唯一键 `user_note` 保证同一用户对同一份笔记只有一条点赞记录。
CREATE TABLE IF NOT EXISTS `note_like` (
  `id` int NOT NULL AUTO_INCREMENT,
  `user_id` int NOT NULL COMMENT '点赞者 id',
  `note_id` int NOT NULL COMMENT '被点赞的笔记 id',
  `created_time` datetime DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `idx_note_like_user_note` (`user_id`, `note_id`),
  KEY `idx_note_like_note` (`note_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------------------
-- reading_task
-- ---------------------------------------------------------------------------
-- 一行 = 一个阅读任务。**这是任务的持久化事实**。
--
-- 为什么任务要落 MySQL：Redis 有 TTL，重启或过期之后
-- 「这个任务跑到第几块、属于谁、关联哪条笔记」就全丢了。
-- Redis 只保留队列投递、运行时锁、取消标记与高频进度缓存。
--
-- `state` 由 `task_state.STATE_*` 定义，`stage` 区分两个阶段：
--   acquire —— 获取资源（检索、下载、校验）
--   note    —— 生成笔记
--
-- `is_deleted` 是软删：行、块记录和磁盘文件都保留，
-- 磁盘只在巡检确认无引用之后清理。
CREATE TABLE IF NOT EXISTS `reading_task` (
  `task_id` varchar(64) NOT NULL COMMENT '任务 id，与 Redis 的键同名',
  `owner_id` int NOT NULL DEFAULT 0 COMMENT '发起者 id',
  `submitted_by` int NOT NULL DEFAULT 0 COMMENT '实际提交人 id，公共任务(owner_id=0)靠它归属',
  `origin` varchar(16) NOT NULL DEFAULT 'search' COMMENT 'search / upload',
  `title` varchar(255) NOT NULL DEFAULT '' COMMENT '书名',
  `author` varchar(255) NOT NULL DEFAULT '' COMMENT '作者',
  `note_language` varchar(16) NOT NULL DEFAULT 'cn' COMMENT '笔记输出语言',
  `note_depth` varchar(16) NOT NULL DEFAULT 'key' COMMENT '笔记详细程度：key / full',
  `visibility` varchar(16) NOT NULL DEFAULT 'private' COMMENT '提交时的可见性',
  `book_id` int DEFAULT NULL COMMENT '关联的书籍 id',
  `book_version_id` int DEFAULT NULL COMMENT '关联的版本 id',
  `note_id` int DEFAULT NULL COMMENT '关联的笔记 id',
  `video_id` int DEFAULT NULL COMMENT '视频任务：关联的视频 id；书籍任务为 NULL',
  `video_note_id` int DEFAULT NULL COMMENT '视频任务：关联的视频笔记 id；书籍任务为 NULL',
  `state` varchar(32) NOT NULL DEFAULT 'pending' COMMENT '任务状态',
  `stage` varchar(16) NOT NULL DEFAULT 'acquire' COMMENT 'acquire / note',
  `progress` int NOT NULL DEFAULT 0 COMMENT '当前阶段进度',
  `stage1_progress` int NOT NULL DEFAULT 0 COMMENT '阶段一进度',
  `stage2_progress` int NOT NULL DEFAULT 0 COMMENT '阶段二进度',
  `detail_key` varchar(128) NOT NULL DEFAULT '' COMMENT '说明的翻译键',
  `detail_params` varchar(512) NOT NULL DEFAULT '' COMMENT '说明的插值参数 JSON',
  `error` varchar(1024) NOT NULL DEFAULT '' COMMENT '错误信息',
  `upload_filename` varchar(255) NOT NULL DEFAULT '' COMMENT '上传的文件名',
  `upload_bytes` bigint NOT NULL DEFAULT 0 COMMENT '上传的字节数',
  `attempt_count` int NOT NULL DEFAULT 0 COMMENT '执行次数',
  `is_deleted` tinyint(1) NOT NULL DEFAULT 0 COMMENT '软删标记',
  `created_time` datetime DEFAULT CURRENT_TIMESTAMP,
  `updated_time` datetime DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  `finished_time` datetime DEFAULT NULL COMMENT '终结时间',
  PRIMARY KEY (`task_id`),
  KEY `idx_reading_task_owner_time` (`owner_id`, `created_time`),
  KEY `idx_reading_task_submitted_time` (`submitted_by`, `created_time`),
  KEY `idx_reading_task_state` (`state`),
  KEY `idx_reading_task_book` (`book_id`),
  KEY `idx_reading_task_note` (`note_id`),
  KEY `idx_reading_task_video` (`video_id`),
  KEY `idx_reading_task_video_note` (`video_note_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------------------
-- task_chunk
-- ---------------------------------------------------------------------------
-- 一行 = 一个任务的一块。块的定位信息与产物都在这里，
-- 断点续传以它为准（Redis 里那份只是缓存）。
--
-- **写入顺序是固定的**：先把块笔记落盘并校验，
-- 再把这一行标成 done。反过来会出现「表里说完成了、磁盘上没有文件」。
--
-- `state`：pending / running / done / skipped / failed。
CREATE TABLE IF NOT EXISTS `task_chunk` (
  `id` int NOT NULL AUTO_INCREMENT,
  `task_id` varchar(64) NOT NULL COMMENT '所属任务 id',
  `chunk_index` int NOT NULL COMMENT '块序号',
  `state` varchar(16) NOT NULL DEFAULT 'pending' COMMENT '块状态',
  `start_page` int NOT NULL DEFAULT 0 COMMENT '起始页',
  `end_page` int NOT NULL DEFAULT 0 COMMENT '结束页',
  `chapter` varchar(255) NOT NULL DEFAULT '' COMMENT '章节名',
  `note_path` varchar(512) NOT NULL DEFAULT '' COMMENT '块笔记的磁盘路径',
  `note_bytes` bigint NOT NULL DEFAULT 0 COMMENT '块笔记字节数',
  `note_sha256` varchar(64) NOT NULL DEFAULT '' COMMENT '块笔记校验和',
  `error` varchar(1024) NOT NULL DEFAULT '' COMMENT '错误信息',
  `created_time` datetime DEFAULT CURRENT_TIMESTAMP,
  `updated_time` datetime DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `idx_task_chunk_unique` (`task_id`, `chunk_index`),
  KEY `idx_task_chunk_state` (`task_id`, `state`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------------------
-- 视频侧：video / user_video / video_transcript / video_segment / video_note
-- ---------------------------------------------------------------------------
-- 书籍与视频**业务数据分开建模，共享底层能力**：
--   - 共享：CAS 文件存储（storage.py）、Redis 队列、reading_task / task_chunk、
--           断点续跑、LLM 笔记生成引擎。
--   - 分开：资源表、用户关联表、笔记表。
--
-- 原因：视频后续要长出时长、播放进度、字幕轨、说话人、OCR 等字段，
-- 塞进 book / book_version 会让两边业务的字段互相污染。
--
-- 书籍：book → user_book → note
-- 视频：video → user_video → video_note（+ video_transcript → video_segment）

CREATE TABLE IF NOT EXISTS `video` (
  `id` int NOT NULL AUTO_INCREMENT,
  `owner_id` int NOT NULL DEFAULT 0 COMMENT '创建者 id；0 表示系统公共库',
  `title` varchar(255) NOT NULL DEFAULT '' COMMENT '视频标题',
  `file_path` varchar(512) NOT NULL DEFAULT '' COMMENT 'CAS 存储里的文件路径',
  `file_bytes` bigint NOT NULL DEFAULT 0 COMMENT '文件字节数',
  `file_sha256` char(64) DEFAULT NULL COMMENT '文件校验和，全局去重依据',
  `file_format` varchar(16) NOT NULL DEFAULT '' COMMENT 'mp4 / mkv / mov / webm',
  `language` varchar(16) NOT NULL DEFAULT 'und' COMMENT '音轨语言',
  `duration_ms` int NOT NULL DEFAULT 0 COMMENT '总时长（毫秒）；0 表示未知',
  `width` int NOT NULL DEFAULT 0 COMMENT '画面宽度',
  `height` int NOT NULL DEFAULT 0 COMMENT '画面高度',
  `has_audio` tinyint(1) NOT NULL DEFAULT 1 COMMENT '是否含音轨',
  `has_subtitle` tinyint(1) NOT NULL DEFAULT 0 COMMENT '是否含内嵌字幕',
  `uploader_id` int NOT NULL DEFAULT 0 COMMENT '上传者 id；0 表示非上传来源',
  `uploaded_time` datetime DEFAULT NULL COMMENT '上传时间',
  `created_time` datetime DEFAULT CURRENT_TIMESTAMP,
  `updated_time` datetime DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `idx_video_sha256` (`file_sha256`),
  KEY `idx_video_owner` (`owner_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS `user_video` (
  `id` int NOT NULL AUTO_INCREMENT,
  `user_id` int NOT NULL COMMENT '关联者 id；0 表示公共库条目',
  `video_id` int NOT NULL COMMENT '视频 id',
  `role` enum('creator','owner') NOT NULL DEFAULT 'owner' COMMENT 'creator=建立记录者，owner=后来关联者',
  `visibility` enum('private','public') NOT NULL DEFAULT 'private' COMMENT '这个用户自己的可见性选择',
  `is_deleted` tinyint(1) NOT NULL DEFAULT 0 COMMENT '软删标记',
  `created_time` datetime DEFAULT CURRENT_TIMESTAMP,
  `updated_time` datetime DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `idx_user_video_user_video` (`user_id`, `video_id`),
  KEY `idx_user_video_video` (`video_id`),
  KEY `idx_user_video_user_active` (`user_id`, `is_deleted`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS `video_transcript` (
  `id` int NOT NULL AUTO_INCREMENT,
  `video_id` int NOT NULL COMMENT '所属视频 id',
  `language` varchar(16) NOT NULL DEFAULT 'und' COMMENT '转录语言',
  `source` enum('embedded_subtitle','external_subtitle','asr') NOT NULL DEFAULT 'asr' COMMENT '转录来源',
  `status` enum('none','partial','complete') NOT NULL DEFAULT 'none' COMMENT '转录完成度',
  `file_path` varchar(512) DEFAULT NULL COMMENT '转录 JSON 的磁盘路径',
  `file_bytes` bigint NOT NULL DEFAULT 0 COMMENT '转录文件字节数',
  `file_sha256` varchar(64) NOT NULL DEFAULT '' COMMENT '转录文件 SHA256',
  `segment_total` int NOT NULL DEFAULT 0 COMMENT '总段数',
  `segment_done` int NOT NULL DEFAULT 0 COMMENT '已完成段数',
  `model_name` varchar(64) NOT NULL DEFAULT '' COMMENT 'ASR 使用的模型名',
  `contributor_id` int DEFAULT NULL COMMENT '转录贡献者 id',
  `created_time` datetime DEFAULT CURRENT_TIMESTAMP,
  `completed_time` datetime DEFAULT NULL COMMENT '完成时间',
  `updated_time` datetime DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `idx_transcript_video_language` (`video_id`, `language`),
  KEY `idx_transcript_status` (`status`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS `video_segment` (
  `id` int NOT NULL AUTO_INCREMENT,
  `transcript_id` int NOT NULL COMMENT '所属转录 id',
  `segment_index` int NOT NULL COMMENT '段序号，从 0 起',
  `start_ms` int NOT NULL DEFAULT 0 COMMENT '开始时间（毫秒）',
  `end_ms` int NOT NULL DEFAULT 0 COMMENT '结束时间（毫秒）',
  `text` text NOT NULL COMMENT '字幕正文',
  `translated_text` text NOT NULL COMMENT '字幕译文（双语字幕第二行）',
  `speaker` varchar(32) NOT NULL DEFAULT '' COMMENT '说话人标签',
  `created_time` datetime DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `idx_segment_transcript_index` (`transcript_id`, `segment_index`),
  KEY `idx_segment_transcript_time` (`transcript_id`, `start_ms`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS `video_note` (
  `id` int NOT NULL AUTO_INCREMENT,
  `video_id` int NOT NULL COMMENT '所属视频 id',
  `transcript_id` int DEFAULT NULL COMMENT '依据的转录 id',
  `user_id` int NOT NULL DEFAULT 0 COMMENT '笔记所有者 id；0 表示公共库',
  `visibility` enum('private','public') NOT NULL DEFAULT 'private' COMMENT '笔记自身的可见性',
  `is_deleted` tinyint(1) NOT NULL DEFAULT 0 COMMENT '软删标记',
  `deleted_time` datetime DEFAULT NULL COMMENT '删除时间',
  `language` varchar(16) NOT NULL DEFAULT 'cn' COMMENT '笔记输出语言',
  `status` enum('none','partial','complete') NOT NULL DEFAULT 'none' COMMENT '笔记完成度',
  `file_path` varchar(512) DEFAULT NULL COMMENT '笔记 Markdown 的磁盘路径',
  `file_bytes` bigint NOT NULL DEFAULT 0 COMMENT '笔记字节数',
  `chunk_total` int NOT NULL DEFAULT 0 COMMENT '总块数',
  `chunk_done` int NOT NULL DEFAULT 0 COMMENT '已完成块数',
  `prompt_version` varchar(16) NOT NULL DEFAULT 'v3' COMMENT '提示词版本',
  `contributor_id` int DEFAULT NULL COMMENT '笔记贡献者 id',
  `created_time` datetime DEFAULT CURRENT_TIMESTAMP,
  `completed_time` datetime DEFAULT NULL COMMENT '完成时间',
  `updated_time` datetime DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `idx_video_note_video_user_language` (`video_id`, `user_id`, `language`),
  KEY `idx_video_note_transcript` (`transcript_id`),
  KEY `idx_video_note_status` (`status`),
  KEY `idx_video_note_contributor` (`contributor_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;
