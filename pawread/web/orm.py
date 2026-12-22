"""数据库模型（SQLAlchemy 2.0 声明式）。

**职责**：定义 `user`、`book`、`user_book`、`book_version`、`note` 等表的
ORM 映射。

**为什么用 ORM 而不是裸 SQL**：本项目原来用 `text()` 拼 SQL，
表一多（用户、书籍、版本、笔记）字段映射就要在多处重复维护，
拼错字段名只能在运行时炸。ORM 让字段名只有一处定义。

**为什么 `owner_id = 0` 表示公共库**：MySQL 的唯一索引里
`NULL` 不参与唯一性判断 —— 用 `NULL` 表示公共书籍会让唯一键失效，
同一本书能被重复插入。用 `0` 表示「系统公共库」，唯一键才真正生效。

**表关系**：

```
user ──< user_book >── book 1 ──< book_version 1 ──< note
```

一本书（作品）可以有多个版本（中译本、原版、不同版次），
每个版本可以有多种语言的笔记。笔记必须挂在版本上 ——
「第 42 块对应原文第 187 到 203 页」这种定位只在具体版本里成立。

**书籍的归属是「用户 ↔ 书」的关联，不是书上的一个字段**：

- `book` 一行 = 一部作品，全局唯一，不归属某个人；
- `user_book` 一行 = 某个用户的「书架条目」，记录他关联了这本书、
  以什么身份关联、他自己是否还留着它；
- 同一部作品被多人关联时，`book` 只有一行，`user_book` 有多行。

**这样设计的直接后果**：用户删除书只删自己的 `user_book` 行，
书还在、别人的关联也在；用户把书设为公开只改自己的关联，
不需要也不可能去改别人对这本书的处置。

**上游**：`pawread/web/db.py`。
**下游**：MySQL 的 `pawread` 库。
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    Float,
    Index,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

#: 书籍可见性。`private` 只对所有者可见，`public` 对所有用户可见。
BOOK_VISIBILITY = ("private", "public")

#: 公共库的所有者 id。
#:
#: **`owner_id = 0` 的书属于公共库** —— 任何人都能看。
#: `visibility` 描述的是用户自己上传的书要不要共享给别人，
#: 不决定公共库的书是否可见。`pipeline.find_public_book`
#: 也是按 `owner_id` 判定的。
PUBLIC_OWNER_ID = 0

#: 版本的文件来源。
#: - `uploaded`   —— 用户上传
#: - `downloaded` —— 外网检索后下载
#: - `public`     —— 从公共库复用
VERSION_SOURCE_TYPE = ("uploaded", "downloaded", "public")

#: 用户在 `user_book` 里跟一本书的关系。
#: - `creator` —— 他建立了这条 `book` 记录
#: - `owner`   —— 他后来关联进来的
USER_BOOK_ROLE = ("creator", "owner")

#: 笔记完成度。
#: - `none`     —— 还没开始生成
#: - `partial`  —— 生成到一半中断了，可续传
#: - `complete` —— 已完成，可直接复用
NOTE_STATUS = ("none", "partial", "complete")

#: 笔记自身的可见性。
#: - `private` —— 只有所有者可见（默认）
#: - `public`  —— 所有人可见，前提是所属书籍也公开
NOTE_VISIBILITY = ("private", "public")

#: 转录内容的来源。
#: - `embedded_subtitle` —— 视频容器里自带的软字幕
#: - `external_subtitle` —— 用户另外提供的字幕文件
#: - `asr`               —— 用 faster-whisper 识别音轨得到的
TRANSCRIPT_SOURCE = ("embedded_subtitle", "external_subtitle", "asr")

#: 转录完成度，与 `NOTE_STATUS` 同语义。
TRANSCRIPT_STATUS = ("none", "partial", "complete")


class Base(DeclarativeBase):
    """所有表的基类。"""


class User(Base):
    """用户表。

    结构与 codepaw 家族共用的 `user` 表保持一致 ——
    同一套 Google OAuth 账号体系在各项目间通用。
    """

    __tablename__ = "user"

    id: Mapped[int] = mapped_column(Integer, primary_key=True,
                                     autoincrement=True)
    username: Mapped[str] = mapped_column(String(100), nullable=False)
    email: Mapped[str] = mapped_column(String(100), nullable=False,
                                      unique=True)
    password: Mapped[Optional[str]] = mapped_column(String(255),
                                                      nullable=True)
    profile_picture: Mapped[Optional[str]] = mapped_column(String(255),
                                                            nullable=True)
    rewards: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    member_level: Mapped[int] = mapped_column(Integer, default=1)
    role: Mapped[int] = mapped_column(Integer, default=0)
    registration_type: Mapped[int] = mapped_column(Integer, default=0)
    is_member: Mapped[int] = mapped_column(Integer, default=0)
    is_deleted: Mapped[int] = mapped_column(Integer, default=0)
    created_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now())
    provider: Mapped[int] = mapped_column(Integer, default=0)
    ab: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    login_service: Mapped[str] = mapped_column(String(100),
                                                default="Pawread")
    age: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    height: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    weight: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    gender: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)

    # ---- 用户自带的模型配置（BYOK）----
    #:
    #: 服务商标识，例如 `openai` / `deepseek` / `custom`。
    #: 只用于界面回显，真正调用只认 `llm_base_url`。
    llm_provider: Mapped[str] = mapped_column(String(64), default="",
                                              nullable=False)
    #: OpenAI 兼容接口地址，例如 `https://api.openai.com/v1`。
    llm_base_url: Mapped[str] = mapped_column(String(512), default="",
                                              nullable=False)
    #: API Key 的密文（`pawread/web/security.py` 的 Fernet 加密）。
    #: **永远不存明文**，接口也永远不回传明文。
    llm_api_key: Mapped[str] = mapped_column(String(1024), default="",
                                             nullable=False)
    #: 用户选定的模型名，JSON 数组，按调用顺序排列。
    #: 前面的模型失败时才用后面的。
    llm_models: Mapped[str] = mapped_column(Text, default="",
                                            nullable=False)
    #: 模型配置最后一次修改时间。
    llm_updated_time: Mapped[Any] = mapped_column(DateTime, nullable=True)

    def to_dict(self) -> Dict[str, Any]:
        """转为字典。

        **不含密钥字段**：`llm_api_key` 是密文，任何调用方都不需要它，
        带进字典只会增加泄露面。

        Returns:
            含常用字段的字典。
        """
        return {
            "id": self.id,
            "username": self.username,
            "email": self.email,
            "profile_picture": self.profile_picture or "",
            "is_deleted": self.is_deleted,
            "login_service": self.login_service,
            "created_time": str(self.created_time or ""),
            "has_custom_llm": bool(self.llm_base_url and self.llm_api_key),
        }


class Book(Base):
    """书籍表。

    一行 = 一个「作品」，与具体文件无关，**全局唯一**。
    同一部作品被多人上传时，仍然只有这一行 ——
    谁拥有它由 `UserBook` 表达。
    """

    __tablename__ = "book"

    id: Mapped[int] = mapped_column(Integer, primary_key=True,
                                     autoincrement=True)
    #: 创建者 id。`0` 表示系统公共库。
    #:
    #: **这是创建者，不是所有者** —— 所有权在 `user_book` 里。
    #: 这一列只回答「谁第一次建立了这条作品记录」。
    owner_id: Mapped[int] = mapped_column(Integer, default=0,
                                          nullable=False)
    #: 原始书名。用户输入的样子。
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    #: 归一后的标题。全局唯一 —— 一部作品只能有一行。
    normalized_title: Mapped[str] = mapped_column(String(255), default="",
                                                   nullable=False)
    author: Mapped[str] = mapped_column(String(255), default="",
                                        nullable=False)
    #: 书籍本身的语言。英文原书是 `en`，中文原书是 `zh`。
    book_language: Mapped[str] = mapped_column(String(16), default="cn",
                                                nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    #: 首次上传者 id。`0` 表示非上传来源（外网下载）。
    uploader_id: Mapped[int] = mapped_column(Integer, default=0,
                                             nullable=False)
    uploaded_time: Mapped[Any] = mapped_column(DateTime, nullable=True)
    created_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now())
    updated_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        # **书名不是身份** —— 它只用于展示与搜索。
        # 同名不同内容是两本书，同内容不同名是一本书，
        # 都由文件 SHA256 判定，见 `book_version.file_sha256`。
        # 旧实现把这一列设成唯一键，把同名书错误合并、
        # 又把同内容书拆开。
        Index("idx_book_normalized_title", "normalized_title"),
    )

    def to_dict(self) -> Dict[str, Any]:
        """转为字典。

        Returns:
            含全部字段的字典。
        """
        return {
            "id": self.id,
            "owner_id": self.owner_id,
            "title": self.title,
            "normalized_title": self.normalized_title,
            "author": self.author,
            "book_language": self.book_language,
            "description": self.description or "",
            "uploader_id": self.uploader_id,
            "uploaded_time": str(self.uploaded_time or ""),
            "created_time": str(self.created_time or ""),
            "updated_time": str(self.updated_time or ""),
        }


class UserBook(Base):
    """用户与书籍的关联表（书架条目）。

    **一行 = 某个用户「拥有」某本书** —— 这是一条**个人记录**，
    不是书的属性。同一本书被三个人关联，就是三行，各自独立。

    **为什么要有这张表** —— `book` 只该有一行，代表一部作品。
    把归属放在 `book.owner_id` 上会导致两个问题：

    1. 两个人上传同一本书就产生两条 `book`，版本、笔记、收藏全被拆散；
    2. 一条 `book` 只能有一个所有者，谁也说不清第二个人该怎么办。

    关联表把「作品」和「谁的书架」分开之后，同一部作品全局只有一行，
    每个用户的处置（留不留、公不公开）记在自己那一行上。

    **删除是软删** —— `is_deleted = 1` 只表示「这个用户不要它了」。
    `book` 行、`book_version`、笔记、磁盘文件全部保留，其他用户的
    书架条目也不受影响。

    **权限** —— 用户只能改自己这一行：

    - 把书设为公开 / 私密 → 改自己这行的 `visibility`；
    - 从书架移除 → 把自己这行的 `is_deleted` 置 1。

    任何人都不能通过这张表改动别人对同一本书的记录。
    """

    __tablename__ = "user_book"

    id: Mapped[int] = mapped_column(Integer, primary_key=True,
                                   autoincrement=True)
    #: 用户 id。
    user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    #: 书籍 id。
    book_id: Mapped[int] = mapped_column(Integer, nullable=False)
    #: 这个用户跟这本书的关系。
    #: - `creator` —— 他建立了这条 `book` 记录（传的第一个文件）
    #: - `owner`   —— 他后来关联进来的（上传了同一份内容，或从公开库加入）
    role: Mapped[str] = mapped_column(
        Enum(*USER_BOOK_ROLE, name="user_book_role"),
        default="owner", nullable=False)
    #: 这个用户自己把这本书设成了公开还是私密。
    #:
    #: **不是 `book.visibility`** —— 书本身的公开与否由
    #: `book.visibility` 表达（公共库的书），这里只表达
    #: 「我要不要让别的用户看到我关联的这本书」。
    visibility: Mapped[str] = mapped_column(
        Enum(*BOOK_VISIBILITY, name="user_book_visibility"),
        default="private", nullable=False)
    #: 软删除标记。`1` 表示这个用户从自己的书架上移除了它。
    is_deleted: Mapped[int] = mapped_column(Integer, default=0,
                                             nullable=False)
    created_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now())
    updated_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        # 同一用户对同一本书只有一条关联 —— 重复上传是「更新原有条目」。
        Index("idx_user_book_user_book", "user_id", "book_id", unique=True),
        Index("idx_user_book_book", "book_id"),
        Index("idx_user_book_user_active", "user_id", "is_deleted"),
    )

    def to_dict(self) -> Dict[str, Any]:
        """转为字典。

        Returns:
            含全部字段的字典。
        """
        return {
            "id": self.id,
            "user_id": self.user_id,
            "book_id": self.book_id,
            "role": self.role,
            "visibility": self.visibility,
            "is_deleted": self.is_deleted,
            "created_time": str(self.created_time or ""),
            "updated_time": str(self.updated_time or ""),
        }


class BookVersion(Base):
    """书籍版本表。

    一行 = 一本书的一个具体版本（一个具体的文件）。
    页码、章节划分、文件校验和都属于版本，不属于书 ——
    笔记的定位信息只在具体版本里成立。
    """

    __tablename__ = "book_version"

    id: Mapped[int] = mapped_column(Integer, primary_key=True,
                                     autoincrement=True)
    #: 所属书籍 id。
    book_id: Mapped[int] = mapped_column(Integer, nullable=False)
    #: 所有者 id。`0` 表示系统公共库。
    owner_id: Mapped[int] = mapped_column(Integer, default=0,
                                          nullable=False)
    #: 版本标识，例如「中译本」「第 3 版」「英文原版」。
    version_label: Mapped[str] = mapped_column(String(128), default="",
                                                nullable=False)
    source_type: Mapped[str] = mapped_column(
        Enum(*VERSION_SOURCE_TYPE, name="version_source_type"),
        default="uploaded", nullable=False)
    #: 文件在磁盘上的路径。
    file_path: Mapped[str] = mapped_column(String(512), default="",
                                            nullable=False)
    file_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    file_sha256: Mapped[Optional[str]] = mapped_column(String(64),
                                                        nullable=True)
    #: 文件格式：`pdf` / `epub` / `txt` / `md`。
    file_format: Mapped[str] = mapped_column(String(16), default="",
                                              nullable=False)
    #: 这个版本的语言。中译本是 `zh`，原版是 `en`。
    language: Mapped[str] = mapped_column(String(16), default="cn",
                                           nullable=False)
    isbn: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    #: 总页数。`0` 表示未知。
    page_count: Mapped[int] = mapped_column(Integer, default=0)
    source: Mapped[str] = mapped_column(String(64), default="",
                                        nullable=False)
    source_url: Mapped[str] = mapped_column(String(512), default="",
                                             nullable=False)
    license: Mapped[str] = mapped_column(String(64), default="",
                                         nullable=False)
    #: 上传者 id。`0` 表示非上传来源。
    uploader_id: Mapped[int] = mapped_column(Integer, default=0,
                                             nullable=False)
    #: 用户是否确认过这个源可用。
    #:
    #: **检索到的源默认是 0** —— 系统找到不等于用户认可。
    #: 用户点「✓ 确认」之后才置 1。下次检索同一本书时，
    #: 优先复用 `user_verified = 1` 的版本，不再重新去找。
    user_verified: Mapped[bool] = mapped_column(Boolean, default=False,
                                                nullable=False)
    uploaded_time: Mapped[Any] = mapped_column(DateTime, nullable=True)
    created_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now())
    updated_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        Index("idx_version_book", "book_id"),
        Index("idx_version_owner", "owner_id"),
        # **文件内容是全局身份** —— 同一份文件全系统只落一行、
        # 只存一份。唯一约束把「两个任务同时下载同一个文件」
        # 这类并发去重交给数据库，而不是靠先查后插。
        # `NULL` 不参与唯一约束（旧数据里没有校验和的行不受影响）。
        Index("idx_version_sha256", "file_sha256", unique=True),
    )

    def to_dict(self) -> Dict[str, Any]:
        """转为字典。

        Returns:
            含全部字段的字典。
        """
        return {
            "id": self.id,
            "book_id": self.book_id,
            "owner_id": self.owner_id,
            "version_label": self.version_label,
            "source_type": self.source_type,
            "file_path": self.file_path,
            "file_bytes": self.file_bytes,
            "file_sha256": self.file_sha256 or "",
            "file_format": self.file_format,
            "language": self.language,
            "isbn": self.isbn or "",
            "page_count": self.page_count,
            "source": self.source,
            "source_url": self.source_url,
            "license": self.license,
            "uploader_id": self.uploader_id,
            "user_verified": bool(self.user_verified),
            "uploaded_time": str(self.uploaded_time or ""),
            "created_time": str(self.created_time or ""),
            "updated_time": str(self.updated_time or ""),
        }


class Note(Base):
    """笔记表。

    一行 = 某个用户在某本书上的一种语言笔记。

    笔记属于用户自己的 `user_book`，不属于全局 `book`，也不直接属于
    物理文件。唯一键 `(book_id, user_id, language)` 保证「每个用户
    每本书每种语言只有一份笔记」；名额规则（同语言全局只允许一份
    公开笔记）由 `db.claim_note` 在事务里校验。
    """

    __tablename__ = "note"

    id: Mapped[int] = mapped_column(Integer, primary_key=True,
                                     autoincrement=True)
    #: 所属版本 id。
    book_version_id: Mapped[int] = mapped_column(Integer, nullable=False)
    #: 冗余的书籍 id。便于按书查笔记而不必连表。
    book_id: Mapped[int] = mapped_column(Integer, nullable=False)
    #: 笔记所有者 id。`0` 表示公共库。
    user_id: Mapped[int] = mapped_column(Integer, default=0,
                                         nullable=False)
    #: 笔记自身的可见性。公开的前提是书籍也公开。
    visibility: Mapped[str] = mapped_column(
        Enum(*NOTE_VISIBILITY, name="note_visibility"),
        default="private", nullable=False)
    #: 软删标记。置 1 表示用户删除了这份笔记，行与文件都保留。
    is_deleted: Mapped[int] = mapped_column(Integer, default=0,
                                            nullable=False)
    deleted_time: Mapped[Any] = mapped_column(DateTime, nullable=True)
    #: 笔记输出的语言。与版本的语言是两回事。
    language: Mapped[str] = mapped_column(String(16), default="cn",
                                           nullable=False)
    status: Mapped[str] = mapped_column(
        Enum(*NOTE_STATUS, name="note_status"),
        default="none", nullable=False)
    #: 笔记 Markdown 的磁盘路径。
    file_path: Mapped[Optional[str]] = mapped_column(String(512),
                                                      nullable=True)
    file_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    #: 总块数。
    chunk_total: Mapped[int] = mapped_column(Integer, default=0)
    #: 已完成块数。断点续传时从它接着数。
    chunk_done: Mapped[int] = mapped_column(Integer, default=0)
    #: 生成用的提示词版本。提示词升级后旧笔记要标记失效。
    prompt_version: Mapped[str] = mapped_column(String(16), default="v3",
                                                 nullable=False)
    #: 笔记详细程度：key / full。
    note_depth: Mapped[str] = mapped_column(String(16), default="key",
                                            nullable=False)
    #: 笔记贡献者。与版本的上传者可能是两个人。
    contributor_id: Mapped[Optional[int]] = mapped_column(Integer,
                                                          nullable=True)
    created_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now())
    completed_time: Mapped[Any] = mapped_column(DateTime, nullable=True)
    updated_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        # **笔记属于用户，不属于版本** —— 同一版本可以被多个用户各写一份。
        # 旧键 `(book_version_id, language)` 是全局的：别人先建了同语言
        # 笔记（哪怕私密），你就建不了。
        Index("idx_note_book_user_language", "book_id", "user_id", "language",
              unique=True),
        Index("idx_note_version", "book_version_id"),
        Index("idx_note_book", "book_id"),
        Index("idx_note_book_language", "book_id", "language"),
        Index("idx_note_status", "status"),
        Index("idx_note_contributor", "contributor_id"),
    )

    def to_dict(self) -> Dict[str, Any]:
        """转为字典。

        Returns:
            含全部字段的字典。
        """
        return {
            "id": self.id,
            "book_version_id": self.book_version_id,
            "book_id": self.book_id,
            "user_id": self.user_id,
            "visibility": self.visibility,
            "is_deleted": self.is_deleted,
            "deleted_time": str(self.deleted_time or ""),
            "language": self.language,
            "status": self.status,
            "file_path": self.file_path or "",
            "file_bytes": self.file_bytes,
            "chunk_total": self.chunk_total,
            "chunk_done": self.chunk_done,
            "prompt_version": self.prompt_version,
            "note_depth": self.note_depth,
            "contributor_id": self.contributor_id,
            "created_time": str(self.created_time or ""),
            "completed_time": str(self.completed_time or ""),
            "updated_time": str(self.updated_time or ""),
        }


class UserUsage(Base):
    """用户累计用量。

    一行一个用户，保存「注册以来一共用了多少」。
    资料页顶部的统计卡和免费额度的展示都读它。

    **为什么要有单独的汇总表**：明细表 `usage_log` 会越来越长，
    每次打开资料页都对它做全表求和既慢又没必要。
    汇总行在每次记账时增量更新，读取是一次主键查询。
    """

    __tablename__ = "user_usage"

    user_id: Mapped[int] = mapped_column(Integer, primary_key=True,
                                         autoincrement=False)
    #: 累计输入 token。
    prompt_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    #: 累计输出 token。
    completion_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    #: 累计总 token。
    total_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    #: 累计成本，单位「微元人民币」（1 元 = 1,000,000）。
    #: 用整数存，避免浮点累加误差。
    cost_micro_cny: Mapped[int] = mapped_column(BigInteger, default=0)
    #: 累计任务数。
    task_count: Mapped[int] = mapped_column(Integer, default=0)
    updated_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now())

    def to_dict(self) -> Dict[str, Any]:
        """转为字典。

        Returns:
            含全部字段的字典，成本附带换算好的元数。
        """
        return {
            "user_id": self.user_id,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "cost_micro_cny": self.cost_micro_cny,
            "cost_cny": round(self.cost_micro_cny / 1_000_000, 4),
            "task_count": self.task_count,
            "updated_time": str(self.updated_time or ""),
        }


class UsageLog(Base):
    """用量明细。一行 = 一个任务的一次记账。

    资料页的「Token 使用与任务时间记录」列表读它，成本核算也读它。

    **为什么按任务记而不是按每次模型调用记**：一次调用只有几十个
    token 的粒度对用户没有意义，一本书的笔记由几十上百次调用组成，
    用户关心的是「这本书花了多少」。调用级的细节在任务日志里。
    """

    __tablename__ = "usage_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True,
                                    autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    task_id: Mapped[str] = mapped_column(String(64), default="",
                                         nullable=False)
    book_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    #: 书名快照。书籍被删之后明细仍然可读。
    title: Mapped[str] = mapped_column(String(255), default="",
                                       nullable=False)
    #: 笔记语言。
    language: Mapped[str] = mapped_column(String(16), default="cn",
                                          nullable=False)
    #: 笔记详细程度：key / full。
    note_depth: Mapped[str] = mapped_column(String(16), default="key",
                                            nullable=False)
    #: 这次任务用到的模型，逗号分隔。
    models: Mapped[str] = mapped_column(String(512), default="",
                                        nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_micro_cny: Mapped[int] = mapped_column(BigInteger, default=0)
    #: 任务耗时，毫秒。
    duration_ms: Mapped[int] = mapped_column(BigInteger, default=0)
    #: 是否使用用户自带的 Key。免费额度的账只记在平台 Key 上。
    used_own_key: Mapped[bool] = mapped_column(Boolean, default=False)
    created_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now())

    __table_args__ = (
        Index("idx_usage_user_time", "user_id", "created_time"),
        Index("idx_usage_task", "task_id"),
    )

    def to_dict(self) -> Dict[str, Any]:
        """转为字典。

        Returns:
            含全部字段的字典。
        """
        return {
            "id": self.id,
            "user_id": self.user_id,
            "task_id": self.task_id,
            "book_id": self.book_id,
            "title": self.title,
            "language": self.language,
            "note_depth": self.note_depth,
            "models": self.models,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "cost_micro_cny": self.cost_micro_cny,
            "cost_cny": round(self.cost_micro_cny / 1_000_000, 4),
            "duration_ms": self.duration_ms,
            "used_own_key": bool(self.used_own_key),
            "created_time": str(self.created_time or ""),
        }


class BookFavorite(Base):
    """收藏表。

    一行 = 某个用户收藏了某本书。
    唯一键 `user_book` 保证同一用户对同一本书只有一条收藏记录。
    """

    __tablename__ = "book_favorite"

    id: Mapped[int] = mapped_column(Integer, primary_key=True,
                                   autoincrement=True)
    #: 收藏者 id。
    user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    #: 被收藏的书籍 id。
    book_id: Mapped[int] = mapped_column(Integer, nullable=False)
    created_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now())

    __table_args__ = (
        Index("idx_favorite_user_book", "user_id", "book_id", unique=True),
        Index("idx_favorite_book", "book_id"),
    )

    def to_dict(self) -> Dict[str, Any]:
        """转为字典。

        Returns:
            含全部字段的字典。
        """
        return {
            "id": self.id,
            "user_id": self.user_id,
            "book_id": self.book_id,
            "created_time": str(self.created_time or ""),
        }


class NoteLike(Base):
    """点赞表。

    一行 = 某个用户点赞了一份笔记。
    唯一键 `user_note` 保证同一用户对同一份笔记只有一条点赞记录。
    """

    __tablename__ = "note_like"

    id: Mapped[int] = mapped_column(Integer, primary_key=True,
                                    autoincrement=True)
    #: 点赞者 id。
    user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    #: 被点赞的笔记 id。
    note_id: Mapped[int] = mapped_column(Integer, nullable=False)
    created_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now())

    __table_args__ = (
        Index("idx_note_like_user_note", "user_id", "note_id", unique=True),
        Index("idx_note_like_note", "note_id"),
    )

    def to_dict(self) -> Dict[str, Any]:
        """转为字典。

        Returns:
            含全部字段的字典。
        """
        return {
            "id": self.id,
            "user_id": self.user_id,
            "note_id": self.note_id,
            "created_time": str(self.created_time or ""),
        }


class ReadingTask(Base):
    """阅读任务表。

    **这是任务的持久化事实** —— 状态、阶段、进度、关联的书与笔记
    都写在这里。Redis 只做队列投递、运行时锁、取消标记与高频进度
    缓存，不再承担持久化。

    **为什么要落 MySQL**：Redis 有 TTL，重启或过期之后
    「这个任务跑到第几块、属于谁、关联哪条笔记」就全丢了。
    可恢复的信息不能只存在缓存里。
    """

    __tablename__ = "reading_task"

    #: 任务 id，与 Redis 的键同名。
    task_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_id: Mapped[int] = mapped_column(Integer, default=0,
                                         nullable=False)
    #: 实际提交人。公共任务 owner_id=0 时靠它认领归属（任务可见性、推送、操作校验）。
    submitted_by: Mapped[int] = mapped_column(Integer, default=0,
                                              nullable=False)
    #: 任务来源：`search`（按书名检索）或 `upload`（用户上传）。
    origin: Mapped[str] = mapped_column(String(16), default="search",
                                       nullable=False)
    title: Mapped[str] = mapped_column(String(255), default="",
                                      nullable=False)
    author: Mapped[str] = mapped_column(String(255), default="",
                                       nullable=False)
    note_language: Mapped[str] = mapped_column(String(16), default="cn",
                                              nullable=False)
    #: 笔记详细程度：key / full。重启与断点续传靠它固定提示词。
    note_depth: Mapped[str] = mapped_column(String(16), default="key",
                                            nullable=False)
    visibility: Mapped[str] = mapped_column(String(16), default="private",
                                            nullable=False)
    book_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    book_version_id: Mapped[Optional[int]] = mapped_column(Integer,
                                                          nullable=True)
    note_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    #: 视频任务的关联 id。书籍任务这两列为 NULL。
    #: 任务表由书籍与视频共享，业务行的区分靠这两列。
    video_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    video_note_id: Mapped[Optional[int]] = mapped_column(Integer,
                                                        nullable=True)
    #: 任务状态，见 `task_state.STATE_*`。
    state: Mapped[str] = mapped_column(String(32), default="pending",
                                      nullable=False)
    #: 所属阶段：`acquire` 或 `note`。
    stage: Mapped[str] = mapped_column(String(16), default="acquire",
                                      nullable=False)
    progress: Mapped[int] = mapped_column(Integer, default=0)
    stage1_progress: Mapped[int] = mapped_column(Integer, default=0)
    stage2_progress: Mapped[int] = mapped_column(Integer, default=0)
    detail_key: Mapped[str] = mapped_column(String(128), default="",
                                           nullable=False)
    detail_params: Mapped[str] = mapped_column(String(512), default="",
                                              nullable=False)
    error: Mapped[str] = mapped_column(String(1024), default="",
                                      nullable=False)
    upload_filename: Mapped[str] = mapped_column(String(255), default="",
                                                nullable=False)
    upload_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    #: 执行次数。恢复与重试各加一。
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    is_deleted: Mapped[int] = mapped_column(Integer, default=0,
                                           nullable=False)
    created_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now())
    updated_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now())
    finished_time: Mapped[Any] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        Index("idx_reading_task_owner_time", "owner_id", "created_time"),
        Index("idx_reading_task_state", "state"),
        Index("idx_reading_task_book", "book_id"),
        Index("idx_reading_task_note", "note_id"),
        Index("idx_reading_task_video", "video_id"),
        Index("idx_reading_task_video_note", "video_note_id"),
    )

    def to_dict(self) -> Dict[str, Any]:
        """转为字典。

        Returns:
            含全部字段的字典。
        """
        return {
            "task_id": self.task_id,
            "owner_id": self.owner_id,
            "submitted_by": self.submitted_by,
            "origin": self.origin,
            "title": self.title,
            "author": self.author,
            "note_language": self.note_language,
            "note_depth": self.note_depth,
            "visibility": self.visibility,
            "book_id": self.book_id,
            "book_version_id": self.book_version_id,
            "note_id": self.note_id,
            "video_id": self.video_id,
            "video_note_id": self.video_note_id,
            "state": self.state,
            "stage": self.stage,
            "progress": self.progress,
            "stage1_progress": self.stage1_progress,
            "stage2_progress": self.stage2_progress,
            "detail_key": self.detail_key,
            "detail_params": self.detail_params,
            "error": self.error,
            "upload_filename": self.upload_filename,
            "upload_bytes": self.upload_bytes,
            "attempt_count": self.attempt_count,
            "is_deleted": self.is_deleted,
            "created_time": str(self.created_time or ""),
            "updated_time": str(self.updated_time or ""),
            "finished_time": str(self.finished_time or ""),
        }


class TaskChunk(Base):
    """任务分块表。

    一行 = 一个任务的一块。块的定位信息（起止页、章节）与产物
    （笔记文件路径、字节数、校验和）都在这里，断点续传以它为准。

    **状态顺序是固定的**：先把块笔记落盘并校验，再把这一行标成
    `done`。反过来会出现「表里说完成了、磁盘上没有文件」。
    """

    __tablename__ = "task_chunk"

    id: Mapped[int] = mapped_column(Integer, primary_key=True,
                                   autoincrement=True)
    task_id: Mapped[str] = mapped_column(String(64), nullable=False)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    #: `pending` / `running` / `done` / `skipped` / `failed`。
    state: Mapped[str] = mapped_column(String(16), default="pending",
                                      nullable=False)
    start_page: Mapped[int] = mapped_column(Integer, default=0)
    end_page: Mapped[int] = mapped_column(Integer, default=0)
    chapter: Mapped[str] = mapped_column(String(255), default="",
                                        nullable=False)
    #: 块笔记的磁盘路径与校验信息。
    note_path: Mapped[str] = mapped_column(String(512), default="",
                                          nullable=False)
    note_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    note_sha256: Mapped[str] = mapped_column(String(64), default="",
                                            nullable=False)
    error: Mapped[str] = mapped_column(String(1024), default="",
                                      nullable=False)
    created_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now())
    updated_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        Index("idx_task_chunk_unique", "task_id", "chunk_index", unique=True),
        Index("idx_task_chunk_state", "task_id", "state"),
    )

    def to_dict(self) -> Dict[str, Any]:
        """转为字典。

        Returns:
            含全部字段的字典。
        """
        return {
            "id": self.id,
            "task_id": self.task_id,
            "chunk_index": self.chunk_index,
            "state": self.state,
            "start_page": self.start_page,
            "end_page": self.end_page,
            "chapter": self.chapter,
            "note_path": self.note_path,
            "note_bytes": self.note_bytes,
            "note_sha256": self.note_sha256,
            "error": self.error,
            "created_time": str(self.created_time or ""),
            "updated_time": str(self.updated_time or ""),
        }


# ===========================================================================
# 视频侧
# ===========================================================================
#
# 业务表与书籍分开：`video → user_video → video_note`，
# 共享的是 CAS 存储、Redis 队列、`reading_task` / `task_chunk`
# 与 LLM 笔记引擎，而不是业务行。
#
# **为什么不复用 `book` / `book_version`**：视频后续要长出
# 时长、播放进度、字幕轨、说话人、OCR 等字段，塞进书籍表会让
# 两边业务的字段互相污染，查询条件也越缠越复杂。


class Video(Base):
    """视频资源表。

    一行 = 一个视频文件资源，**全局唯一**，由文件 SHA256 判定。
    与 `Book` 的区别：视频不做「作品」抽象，一个物理文件就是
    一条资源记录，时长、格式、文件信息都放在这里。
    """

    __tablename__ = "video"

    id: Mapped[int] = mapped_column(Integer, primary_key=True,
                                   autoincrement=True)
    #: 创建者 id。`0` 表示系统公共库。与 `book.owner_id` 同义：
    #: 只是创建者，所有权在 `user_video`。
    owner_id: Mapped[int] = mapped_column(Integer, default=0,
                                         nullable=False)
    #: 原始标题（通常是上传的文件名去掉扩展名）。
    title: Mapped[str] = mapped_column(String(255), default="",
                                      nullable=False)
    #: 文件在 CAS 存储里的路径。
    file_path: Mapped[str] = mapped_column(String(512), default="",
                                          nullable=False)
    file_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    #: 文件内容校验和。相同内容全系统只存一份、只落一行。
    file_sha256: Mapped[Optional[str]] = mapped_column(String(64),
                                                      nullable=True)
    #: 容器格式：`mp4` / `mkv` / `mov` / `webm` 等。
    file_format: Mapped[str] = mapped_column(String(16), default="",
                                            nullable=False)
    #: 视频本身的语言（音轨语言）。
    language: Mapped[str] = mapped_column(String(16), default="und",
                                         nullable=False)
    #: 总时长，毫秒。`0` 表示未知。
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    #: 画面宽高与音轨信息，便于列表页直接展示。
    width: Mapped[int] = mapped_column(Integer, default=0)
    height: Mapped[int] = mapped_column(Integer, default=0)
    has_audio: Mapped[bool] = mapped_column(Boolean, default=True)
    has_subtitle: Mapped[bool] = mapped_column(Boolean, default=False)
    #: 上传者与上传时间。`0` 表示非上传来源。
    uploader_id: Mapped[int] = mapped_column(Integer, default=0,
                                            nullable=False)
    uploaded_time: Mapped[Any] = mapped_column(DateTime, nullable=True)
    created_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now())
    updated_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        # **文件内容是全局身份** —— 同一份文件全系统只落一行。
        # 唯一约束把并发去重交给数据库，而不是先查后插。
        Index("idx_video_sha256", "file_sha256", unique=True),
        Index("idx_video_owner", "owner_id"),
    )

    def to_dict(self) -> Dict[str, Any]:
        """转为字典。

        Returns:
            含全部字段的字典。
        """
        return {
            "id": self.id,
            "owner_id": self.owner_id,
            "title": self.title,
            "file_path": self.file_path,
            "file_bytes": self.file_bytes,
            "file_sha256": self.file_sha256 or "",
            "file_format": self.file_format,
            "language": self.language,
            "duration_ms": self.duration_ms,
            "width": self.width,
            "height": self.height,
            "has_audio": bool(self.has_audio),
            "has_subtitle": bool(self.has_subtitle),
            "uploader_id": self.uploader_id,
            "uploaded_time": str(self.uploaded_time or ""),
            "created_time": str(self.created_time or ""),
            "updated_time": str(self.updated_time or ""),
        }


class UserVideo(Base):
    """用户与视频的关联表。

    与 `UserBook` 完全同构：一行 = 某个用户关联了某个视频，
    `visibility` 只管自己这一行，`is_deleted` 是软删。
    """

    __tablename__ = "user_video"

    id: Mapped[int] = mapped_column(Integer, primary_key=True,
                                   autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    video_id: Mapped[int] = mapped_column(Integer, nullable=False)
    #: `creator` 建立资源记录者，`owner` 后来关联者。
    role: Mapped[str] = mapped_column(
        Enum(*USER_BOOK_ROLE, name="user_video_role"),
        default="owner", nullable=False)
    #: 这个用户自己的可见性选择。
    visibility: Mapped[str] = mapped_column(
        Enum(*BOOK_VISIBILITY, name="user_video_visibility"),
        default="private", nullable=False)
    is_deleted: Mapped[int] = mapped_column(Integer, default=0,
                                           nullable=False)
    created_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now())
    updated_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        Index("idx_user_video_user_video", "user_id", "video_id", unique=True),
        Index("idx_user_video_video", "video_id"),
        Index("idx_user_video_user_active", "user_id", "is_deleted"),
    )

    def to_dict(self) -> Dict[str, Any]:
        """转为字典。

        Returns:
            含全部字段的字典。
        """
        return {
            "id": self.id,
            "user_id": self.user_id,
            "video_id": self.video_id,
            "role": self.role,
            "visibility": self.visibility,
            "is_deleted": self.is_deleted,
            "created_time": str(self.created_time or ""),
            "updated_time": str(self.updated_time or ""),
        }


class VideoTranscript(Base):
    """视频转录表。

    一行 = 某个视频的一种语言转录（可能来自内嵌字幕，也可能是 ASR）。
    与 `Note` 的区别：转录是**内容层**（字幕原文、时间戳），
    笔记是**加工层**（LLM 总结），两者分开存。

    完整转录的 JSON 落在磁盘上（`file_path`），
    段落级数据需要播放同步时才写入 `VideoSegment`。
    """

    __tablename__ = "video_transcript"

    id: Mapped[int] = mapped_column(Integer, primary_key=True,
                                   autoincrement=True)
    video_id: Mapped[int] = mapped_column(Integer, nullable=False)
    #: 转录语言。
    language: Mapped[str] = mapped_column(String(16), default="und",
                                          nullable=False)
    #: 来源，见 `TRANSCRIPT_SOURCE`。
    source: Mapped[str] = mapped_column(
        Enum(*TRANSCRIPT_SOURCE, name="transcript_source"),
        default="asr", nullable=False)
    #: 完成度，见 `TRANSCRIPT_STATUS`。
    status: Mapped[str] = mapped_column(
        Enum(*TRANSCRIPT_STATUS, name="transcript_status"),
        default="none", nullable=False)
    #: 转录 JSON 的磁盘路径与大小。
    file_path: Mapped[Optional[str]] = mapped_column(String(512),
                                                     nullable=True)
    file_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    #: 转录文件的 SHA256，完成时校验用。
    file_sha256: Mapped[str] = mapped_column(String(64), default="",
                                            nullable=False)
    #: 总段数 / 已完成段数。断点续传按段恢复。
    segment_total: Mapped[int] = mapped_column(Integer, default=0)
    segment_done: Mapped[int] = mapped_column(Integer, default=0)
    #: 使用的模型名（ASR 时），内嵌字幕时为空。
    model_name: Mapped[str] = mapped_column(String(64), default="",
                                           nullable=False)
    #: 贡献者 id，与 note 的语义一致。
    contributor_id: Mapped[Optional[int]] = mapped_column(Integer,
                                                          nullable=True)
    created_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now())
    completed_time: Mapped[Any] = mapped_column(DateTime, nullable=True)
    updated_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        # 一个视频一种语言一条转录记录。
        Index("idx_transcript_video_language", "video_id", "language",
              unique=True),
        Index("idx_transcript_status", "status"),
    )

    def to_dict(self) -> Dict[str, Any]:
        """转为字典。

        Returns:
            含全部字段的字典。
        """
        return {
            "id": self.id,
            "video_id": self.video_id,
            "language": self.language,
            "source": self.source,
            "status": self.status,
            "file_path": self.file_path or "",
            "file_bytes": self.file_bytes,
            "file_sha256": self.file_sha256 or "",
            "segment_total": self.segment_total,
            "segment_done": self.segment_done,
            "model_name": self.model_name,
            "contributor_id": self.contributor_id,
            "created_time": str(self.created_time or ""),
            "completed_time": str(self.completed_time or ""),
            "updated_time": str(self.updated_time or ""),
        }


class VideoSegment(Base):
    """视频字幕片段表（按需启用）。

    一行 = 一条带时间戳的字幕。播放器靠它做字幕同步与高亮：
    `currentTime` 落在 `[start_ms, end_ms]` 的段被高亮。

    **为什么按需**：只生成笔记时，转录 JSON 文件就够了；
    要做播放同步、可点击时间码、多字幕切换时才需要逐段落库。
    """

    __tablename__ = "video_segment"

    id: Mapped[int] = mapped_column(Integer, primary_key=True,
                                   autoincrement=True)
    transcript_id: Mapped[int] = mapped_column(Integer, nullable=False)
    #: 段序号，从 0 起，与 JSON 中的顺序一致。
    segment_index: Mapped[int] = mapped_column(Integer, nullable=False)
    #: 起止时间，毫秒。
    start_ms: Mapped[int] = mapped_column(Integer, default=0)
    end_ms: Mapped[int] = mapped_column(Integer, default=0)
    text: Mapped[str] = mapped_column(Text, default="", nullable=False)
    #: 字幕译文（双语字幕的第二行）。空串表示没有译文。
    #: **只存译文，原文仍在 `text`**：显示时只要两行都能拿到，
    #: 又不用为同一段建两行。
    translated_text: Mapped[str] = mapped_column(Text, default="",
                                                nullable=False)
    #: 说话人标签（可选，做说话人分离时填）。
    speaker: Mapped[str] = mapped_column(String(32), default="",
                                        nullable=False)
    created_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now())

    __table_args__ = (
        Index("idx_segment_transcript_index", "transcript_id",
              "segment_index", unique=True),
        Index("idx_segment_transcript_time", "transcript_id", "start_ms"),
    )

    def to_dict(self) -> Dict[str, Any]:
        """转为字典。

        Returns:
            含全部字段的字典。
        """
        return {
            "id": self.id,
            "transcript_id": self.transcript_id,
            "segment_index": self.segment_index,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "text": self.text,
            "translated_text": self.translated_text,
            "speaker": self.speaker,
            "created_time": str(self.created_time or ""),
        }


class VideoNote(Base):
    """视频笔记表。

    一行 = 某个用户对一个视频的一种语言笔记。与 `Note` 的规则
    一致：唯一键 `(video_id, user_id, language)`，名额由
    `db.claim_video_note` 在事务里校验，`visibility` 公开的前提是
    `user_video` 也公开。

    **为什么不和 `note` 合并**：`note` 绑 `book_version_id`，
    视频笔记绑 `video_id` 与转录记录。合并成多态外键
    （`resource_type` + `resource_id`）后 MySQL 无法保证
    `resource_id` 引用正确，拆开反而更容易保证完整性。
    """

    __tablename__ = "video_note"

    id: Mapped[int] = mapped_column(Integer, primary_key=True,
                                   autoincrement=True)
    video_id: Mapped[int] = mapped_column(Integer, nullable=False)
    #: 生成这份笔记所依据的转录记录。
    transcript_id: Mapped[Optional[int]] = mapped_column(Integer,
                                                         nullable=True)
    user_id: Mapped[int] = mapped_column(Integer, default=0,
                                        nullable=False)
    visibility: Mapped[str] = mapped_column(
        Enum(*NOTE_VISIBILITY, name="video_note_visibility"),
        default="private", nullable=False)
    is_deleted: Mapped[int] = mapped_column(Integer, default=0,
                                           nullable=False)
    deleted_time: Mapped[Any] = mapped_column(DateTime, nullable=True)
    language: Mapped[str] = mapped_column(String(16), default="cn",
                                          nullable=False)
    status: Mapped[str] = mapped_column(
        Enum(*NOTE_STATUS, name="video_note_status"),
        default="none", nullable=False)
    file_path: Mapped[Optional[str]] = mapped_column(String(512),
                                                     nullable=True)
    file_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    chunk_total: Mapped[int] = mapped_column(Integer, default=0)
    chunk_done: Mapped[int] = mapped_column(Integer, default=0)
    prompt_version: Mapped[str] = mapped_column(String(16), default="v3",
                                               nullable=False)
    contributor_id: Mapped[Optional[int]] = mapped_column(Integer,
                                                          nullable=True)
    created_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now())
    completed_time: Mapped[Any] = mapped_column(DateTime, nullable=True)
    updated_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        Index("idx_video_note_video_user_language", "video_id", "user_id",
              "language", unique=True),
        Index("idx_video_note_transcript", "transcript_id"),
        Index("idx_video_note_status", "status"),
        Index("idx_video_note_contributor", "contributor_id"),
    )

    def to_dict(self) -> Dict[str, Any]:
        """转为字典。

        Returns:
            含全部字段的字典。
        """
        return {
            "id": self.id,
            "video_id": self.video_id,
            "transcript_id": self.transcript_id,
            "user_id": self.user_id,
            "visibility": self.visibility,
            "is_deleted": self.is_deleted,
            "deleted_time": str(self.deleted_time or ""),
            "language": self.language,
            "status": self.status,
            "file_path": self.file_path or "",
            "file_bytes": self.file_bytes,
            "chunk_total": self.chunk_total,
            "chunk_done": self.chunk_done,
            "prompt_version": self.prompt_version,
            "contributor_id": self.contributor_id,
            "created_time": str(self.created_time or ""),
            "completed_time": str(self.completed_time or ""),
            "updated_time": str(self.updated_time or ""),
        }
