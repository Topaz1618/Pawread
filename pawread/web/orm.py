"""数据库模型（SQLAlchemy 2.0 声明式）。

**职责**：定义 `user`、`book`、`book_version`、`note` 四张表的 ORM 映射。

**为什么用 ORM 而不是裸 SQL**：本项目原来用 `text()` 拼 SQL，
表一多（用户、书籍、版本、笔记）字段映射就要在多处重复维护，
拼错字段名只能在运行时炸。ORM 让字段名只有一处定义。

**为什么 `owner_id = 0` 表示公共库**：MySQL 的唯一索引里
`NULL` 不参与唯一性判断 —— 用 `NULL` 表示公共书籍会让唯一键失效，
同一本书能被重复插入。用 `0` 表示「系统公共库」，唯一键才真正生效。

**表关系**：

```
book 1 ──< book_version 1 ──< note
```

一本书（作品）可以有多个版本（中译本、原版、不同版次），
每个版本可以有多种语言的笔记。笔记必须挂在版本上 ——
「第 42 块对应原文第 187 到 203 页」这种定位只在具体版本里成立。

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

#: 笔记完成度。
#: - `none`     —— 还没开始生成
#: - `partial`  —— 生成到一半中断了，可续传
#: - `complete` —— 已完成，可直接复用
NOTE_STATUS = ("none", "partial", "complete")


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

    def to_dict(self) -> Dict[str, Any]:
        """转为字典。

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
        }


class Book(Base):
    """书籍表。

    一行 = 一个「作品」，与具体文件无关。
    同一本书可以有多个版本 —— 见 `BookVersion`。
    """

    __tablename__ = "book"

    id: Mapped[int] = mapped_column(Integer, primary_key=True,
                                     autoincrement=True)
    #: 所有者 id。`0` 表示系统公共库。
    owner_id: Mapped[int] = mapped_column(Integer, default=0,
                                          nullable=False)
    #: 原始书名。用户输入的样子。
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    #: 归一后的标题。检索时用它做模糊匹配。
    normalized_title: Mapped[str] = mapped_column(String(255), default="",
                                                   nullable=False)
    author: Mapped[str] = mapped_column(String(255), default="",
                                        nullable=False)
    #: 书籍本身的语言。英文原书是 `en`，中文原书是 `zh`。
    book_language: Mapped[str] = mapped_column(String(16), default="cn",
                                                nullable=False)
    visibility: Mapped[str] = mapped_column(
        Enum(*BOOK_VISIBILITY, name="book_visibility"),
        default="private", nullable=False)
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
        Index("idx_book_owner_title", "owner_id", "normalized_title",
              unique=True),
        Index("idx_book_visibility_title", "visibility",
              "normalized_title"),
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
            "visibility": self.visibility,
            "description": self.description or "",
            "uploader_id": self.uploader_id,
            "uploaded_time": str(self.uploaded_time or ""),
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
        Index("idx_version_sha256", "file_sha256"),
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

    一行 = 某个版本的一种语言笔记。
    唯一键 `version_language` 保证「每个版本每种语言只有一份笔记」。
    """

    __tablename__ = "note"

    id: Mapped[int] = mapped_column(Integer, primary_key=True,
                                     autoincrement=True)
    #: 所属版本 id。
    book_version_id: Mapped[int] = mapped_column(Integer, nullable=False)
    #: 冗余的书籍 id。便于按书查笔记而不必连表。
    book_id: Mapped[int] = mapped_column(Integer, nullable=False)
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
    #: 笔记贡献者。与版本的上传者可能是两个人。
    contributor_id: Mapped[Optional[int]] = mapped_column(Integer,
                                                          nullable=True)
    created_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now())
    completed_time: Mapped[Any] = mapped_column(DateTime, nullable=True)
    updated_time: Mapped[Any] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        Index("idx_note_version_language", "book_version_id", "language",
              unique=True),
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
