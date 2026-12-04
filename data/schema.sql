-- Pawread 用户表
--
-- 结构与 codepaw 家族共用的 `user` 表保持一致（见 codepaw/models/common.py
-- 与 Pawrune/app/models/user.py），这样同一套 Google OAuth 账号体系
-- 在各项目间通用。Pawread 目前只用到其中一部分字段。
--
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
  PRIMARY KEY (`id`),
  UNIQUE KEY `email` (`email`),
  KEY `idx_login_service` (`login_service`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;
