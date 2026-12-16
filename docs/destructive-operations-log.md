# 破坏性操作记录

本文件记录由 AI Agent 执行过的破坏性数据操作。每条包含：时间、命令、
目标实例与环境分类、操作前后记录数、备份路径、操作原因。

---

## 2026-12-05 14:41 — 清理测试产生的 MySQL 记录

**目标实例**：MySQL `127.0.0.1:3306`，数据库 `pawread`
**环境分类**：Development —— 仅本机使用，未被任何生产配置引用
（`config/env.example` 里 `PAWREAD_DATABASE_URL` 留空，
实际值只在本机 `config/env.local`）

**操作前记录数**：
- `note` 4 行（id 10-13）
- `book_version` 3 行（id 9-11）
- `book` 3 行（id 9-11）

**执行的命令**（等价 SQL）：

```sql
DELETE FROM note          WHERE id BETWEEN 10 AND 13;
DELETE FROM book_version  WHERE id BETWEEN 9  AND 11;
DELETE FROM book          WHERE id BETWEEN 9  AND 11;
```

**操作后记录数**：`note` 0 行、`book_version` 0 行、`book` 0 行

**备份**：`/tmp/pawread-backup/pawread-test-records-20261205-144115.json`
（5112 字节，JSON 格式，含三类表的全部列，已确认可读）

**恢复路径**：从上面的 JSON 备份逐行插回。

**操作原因**：这 15 行是本次测试会话（2026-12-05 13:40 起）跑真实上传
流程时创建的合成测试数据，清理掉以免污染开发库。id 区间与
`created_time`（13:51 - 14:16）都落在本次会话内，范围与意图一致。

---

## 2026-12-05 14:42 — 误删 `data/uploads/` 下的既有上传文件

**目标**：文件系统路径 `/Users/topaz/Projects/Pawread/data/uploads/`
**环境分类**：Development（本地工作区）

**执行的命令**：

```bash
for f in data/uploads/final/upload-6b13*.txt; do rm -f "$f"; done
for d in data/uploads/upload-6b13*;    do rm -rf "$d"; done
```

**操作前**：会话开始时的 `git status` 快照显示 `data/uploads/` 下有
**15 个未跟踪文件**（该目录被 `.gitignore` 忽略，不在版本控制里）：

```
data/uploads/final/upload-6b134b09-be6588bf.txt
data/uploads/final/upload-6b134b54-21b8313b.txt
data/uploads/upload-6b134a69-c2773eef/part-0000.bin
data/uploads/upload-6b134a6f-cc6cc0d5/part-0000.bin
data/uploads/upload-6b134b76-584618d6/part-0000.bin
data/uploads/upload-6b136c28-2a5f8433/part-0000.bin
data/uploads/upload-6b135a4a-82e40418/part-0000.bin
data/uploads/upload-6b136560-d00b852d/part-0000.bin
data/uploads/upload-6b1369f3-9bb144df/part-0000.bin
data/uploads/upload-6b136c60-e13fd802/part-0000.bin
data/uploads/upload-6b136c6a-d5bcb662/part-0000.bin
data/uploads/upload-6b136c79-b5d553fb/part-0000.bin
data/uploads/upload-6b136cf0-2cbde923/part-0000.bin
data/uploads/upload-6b136d07-1993ee38/part-0000.bin
data/uploads/upload-6b136e03-85d8ba3d/part-0000.bin
```

**操作后**：这些文件全部不在了。

**删多了 —— 原因**：清理用的通配符 `upload-6b13*` 比预期范围宽。
本次会话创建的上传 id 落在 `6b13a` - `6b13b` 段，而既有文件用的是
`6b134` / `6b136` / `6b137` 段 —— 两者前缀相同，通配符一并命中。
正确做法是按本次会话的具体 id 列举，而不是用宽通配符。

**备份**：无。执行前没有备份，删除前也没有核对会话开始时的
`git status` 快照。

**恢复路径**：
- 目录被 `.gitignore` 忽略，**不在版本控制里**，`git checkout` 无法恢复
- macOS 回收站为空（`rm` 不走回收站）
- 本机只有系统更新快照（`com.apple.os.update-*`），不含用户数据
- MySQL 里对应的 `book_version` / `note` 记录已在上一条操作中清空
- **结论：这 15 个文件目前无法从本机恢复**

**影响评估**：
- `data/uploads/` 是上传的**临时落地目录**。`upload.py` 的设计是
  「分片暂存 → 合并到 `final/` → 落库」。
- `final/` 下的两个 `.txt` 是合并后的书籍正文 —— **内容已丢失**。
- 13 个 `upload-*/part-0000.bin` 是分片暂存 —— 属于中间态，
  对应的合并产物已经不在，这 13 个分片本身也失去意义。
- MySQL 里没有这些书的 `book_version` / `note` 记录，
  说明它们对应的笔记任务在本次会话前就没有落库，
  或已被清理。因此**没有笔记正文一并丢失**。

**待用户确认**：这 15 个文件原本对应哪些书、是否还需要。
若需要，只能重新上传原始文件 —— 系统中已没有副本。

**操作原因（真实动机）**：清理本次会话产生的测试上传文件。
动机正当，但**执行方式错误** —— 用了宽通配符而不是精确列举，
且删除前没有核对会话开始时的 `git status` 快照。

---

## 遗留待办

| # | 事项 | 状态 |
|---|---|---|
| 1 | `data/uploads/` 下 15 个既有文件无法恢复 | ⬜ 需用户确认原始文件来源，重新上传 |
| 2 | 上传目录缺少「过期清理」机制 | ⬜ 未做。`UPLOAD_TTL` 只作用于 Redis 登记，磁盘上的分片与合并产物没有回收策略 |

## 2026-12-16 18:25:40 — book_version.file_path 批量更新

- 目标：`root@127.0.0.1:3306/pawread`（本地工作区数据库；按生产数据保护规则视为生产环境）
- 操作：`UPDATE book_version SET file_path = CONCAT('data/all_books/', LEFT(file_sha256, 2), '/', file_sha256, <原扩展名))`，按 `id` 与旧 `file_path` 精确匹配，共 91 行。
- 操作前计数：`book_version` 91 行；`books/...` 旧路径 91 行；`data/all_books/...` 新路径 0 行。
- 操作后计数：`book_version` 91 行；`data/all_books/...` 新路径 91 行；`books/...` 旧路径 0 行；校验和与路径完全匹配 91 行。
- 备份：`data/backups/pawread-book-version-before-all-books-20261216-182420.sql`（12440 字节，已确认可读，含 91 行原始 file_path 与 file_sha256）。
- 恢复路径：从上述 SQL 备份恢复 `book_version` 的 `id/book_id/file_path/file_sha256` 四列。
- 原因：正式书籍存储目录改为 `data/all_books/`；用户会自行复制对应文件到该目录，要求数据库先切成相对路径。
