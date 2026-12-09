"""数据库访问层（异步）。

**职责**：连接 MySQL、提供 `user` / `book` / `task` 三张表的读写。

**为什么用异步驱动**：Tornado 的 handler 是异步的，
用同步驱动会让每次数据库查询都阻塞事件循环 ——
一个慢查询会把所有 WebSocket 推送卡住。

**为什么用 `asyncmy` 而不是 `aiomysql`**：`asyncmy` 是 Cython 实现的，
比纯 Python 的 `aiomysql` 快 2-4 倍，行为与 `mysqlclient` 一致。
Pawrune 用的是同一个驱动。

**依赖**：`sqlalchemy` 2.x 与 `asyncmy`。
    10|**上游**：`pawread/web/auth.py`、`pawread/web/api.py`、
`pawread/web/orm.py`。
**下游**：MySQL 的 `pawread` 库。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional

from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from ..env import get_int, get_str
from .orm import (
    PUBLIC_OWNER_ID,
    Base,
    Book,
    BookVersion,
    Note,
    User,
)

#: 项目根目录。
ROOT = Path(__file__).resolve().parent.parent.parent

#: 数据库连接 URL 的默认值。与 codepaw 家族同款。
DEFAULT_DATABASE_URL = (
    "mysql+asyncmy://root:12345678@127.0.0.1/pawread?charset=utf8mb4")

#: 引擎缓存。同一进程内复用同一个连接池。
_ENGINE: Optional[AsyncEngine] = None

#: 会话工厂缓存。
_SESSION_FACTORY: Optional[async_sessionmaker] = None


def database_url() -> str:
    """取数据库连接 URL。

    优先读环境变量 `PAWREAD_DATABASE_URL`；
    没配时用项目里已有的 `DATABASE_*` 四件套拼出来
    （见 `config/env.local` 与 `config/env.prod`）；
    都没有才用 `DEFAULT_DATABASE_URL`。

    **驱动名**：显式配置的 URL 原样使用；用四件套拼的时候
    强制用 `asyncmy` —— 同步的 `pymysql` 驱动在异步引擎下不可用。

    Returns:
        SQLAlchemy 异步连接 URL。
    """
    explicit = get_str("PAWREAD_DATABASE_URL", "")
    if explicit:
        return explicit

    username = get_str("DATABASE_USERNAME", "")
    password = get_str("DATABASE_PASSWORD", "")
    hostname = get_str("DATABASE_HOSTNAME", "")
    database = get_str("DATABASE_NAME", "")
    if username and hostname and database:
        return (f"mysql+asyncmy://{username}:{password}@{hostname}"
                f"/{database}?charset=utf8mb4")

    return DEFAULT_DATABASE_URL


def get_engine() -> AsyncEngine:
    """取引擎（进程内单例）。

    **连接池大小按书级并发算** —— 16 本书并发落库时，
    `pool_size=5, max_overflow=10`（15 个连接）不够用，
    多出来的协程会堵在连接池里等，表现就是「任务不动了」。

    **不无限放大** —— 连接数受 MySQL 的 `max_connections` 限制。
    32 + 32 = 64 个连接对一般的 MySQL 实例是安全的。

    **事务要短** —— 异步代码不能因为等 LLM 响应就一直占着连接。
    LLM 调用都在事务之外。

    Returns:
        SQLAlchemy 异步引擎。
    """
    global _ENGINE, _SESSION_FACTORY
    if _ENGINE is None:
        pool_size = max(5, get_int("PAWREAD_DB_POOL_SIZE", 32))
        max_overflow = max(5, get_int("PAWREAD_DB_MAX_OVERFLOW", 32))
        _ENGINE = create_async_engine(
            database_url(),
            pool_pre_ping=True,
            pool_recycle=1800,
            pool_size=pool_size,
            max_overflow=max_overflow,
            future=True,
        )
        _SESSION_FACTORY = async_sessionmaker(
            _ENGINE, class_=AsyncSession, expire_on_commit=False)
    return _ENGINE


def get_session_factory() -> async_sessionmaker:
    """取会话工厂（进程内单例）。

    Returns:
        `async_sessionmaker` 实例。
    """
    get_engine()
    assert _SESSION_FACTORY is not None
    return _SESSION_FACTORY


@asynccontextmanager
async def db_session() -> AsyncIterator[AsyncSession]:
    """开一个数据库会话，用完自动关。

    正常结束时提交，异常时回滚。

    Yields:
        SQLAlchemy `AsyncSession`。

    Raises:
        SQLAlchemyError: 连接或执行失败时抛出，调用方负责处理。
    """
    factory = get_session_factory()
    session = factory()
    try:
        yield session
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    finally:
        await session.close()


async def create_all() -> None:
    """按 ORM 定义建表（表不存在时创建）。

    供启动时调用与测试使用。生产环境用 `data/schema.sql` 管理版本。

    Returns:
        无。
    """
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def add_missing_columns() -> List[str]:
    """给已存在的表补上缺失的列。

    **`create_all()` 不会改已存在的表** —— 表在的时候它直接跳过，
    新加的字段不会自动出现。这里按 ORM 定义逐列检查，缺哪个补哪个。

    **只加列，不改列、不删列、不动数据** —— 已有行的默认值就是
    建表语句里写的默认值。

    Returns:
        实际补上的列名列表。
    """
    added: List[str] = []
    engine = get_engine()
    async with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            # 表不存在就跳过 —— `create_all()` 会建它。
            res = await conn.execute(
                text("SELECT TABLE_NAME FROM information_schema.TABLES "
                     "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :name"),
                {"name": table.name})
            if not res.fetchall():
                continue

            res = await conn.exec_driver_sql(
                f"SHOW COLUMNS FROM `{table.name}`")
            existing = {row[0] for row in res.fetchall()}

            for column in table.columns:
                if column.name in existing:
                    continue
                ddl = _column_ddl(table.name, column, engine.dialect)
                await conn.exec_driver_sql(ddl)
                added.append(f"{table.name}.{column.name}")
    return added


def _column_ddl(table_name: str, column, dialect) -> str:
    """生成一条 `ALTER TABLE ... ADD COLUMN` 语句。

    Args:
        table_name: 表名。
        column: ORM 的列对象。
        dialect: 数据库方言。类型编译要靠它出正确的 MySQL 类型名。

    Returns:
        DDL 语句字符串。
    """
    column_type = column.type.compile(dialect=dialect)
    parts = [f"ALTER TABLE `{table_name}` ADD COLUMN `{column.name}`",
             f"{column_type}"]
    if column.nullable is False:
        parts.append("NOT NULL")
    default = _column_default_sql(column, dialect)
    if default is not None:
        parts.append(f"DEFAULT {default}")
    return " ".join(parts)


def _column_default_sql(column, dialect) -> Optional[str]:
    """把列的默认值渲染成 SQL 字面量。

    **ORM 里的默认值是包装对象** —— `default=False` 存的是
    `ScalarElementColumnDefault(False)`，直接拼进 SQL 会报语法错。
    这里拆出真正的值再交给方言渲染。

    Args:
        column: ORM 的列对象。
        dialect: 数据库方言。

    Returns:
        SQL 字面量；没有默认值时返回 None。
    """
    default = getattr(column, "default", None)
    if default is None:
        return None
    # `ColumnDefault` 把真正的值包在 `arg` 里。
    value = getattr(default, "arg", default)
    if callable(value):
        return None
    literal = column.type.literal_processor(dialect=dialect)
    return literal(value)


# --------------------------------------------------------------------- user

async def fetch_user_by_email(email: str) -> Optional[Dict[str, Any]]:
    """按邮箱查用户。

    Args:
        email: 邮箱。

    Returns:
        用户记录字典；查不到时返回 None。
    """
    async with db_session() as session:
        row = await session.execute(
            select(User).where(User.email == email).limit(1))
        record = row.scalars().first()
    return record.to_dict() if record else None


async def fetch_user_by_id(user_id: int) -> Optional[Dict[str, Any]]:
    """按 id 查用户。

    Args:
        user_id: 用户 id。

    Returns:
        用户记录字典；查不到时返回 None。
    """
    async with db_session() as session:
        row = await session.execute(
            select(User).where(User.id == user_id).limit(1))
        record = row.scalars().first()
    return record.to_dict() if record else None


async def upsert_google_user(email: str, username: str,
                              profile_picture: str,
                              login_service: str = "Pawread"
                              ) -> Dict[str, Any]:
    """按邮箱写入或更新 Google 登录的用户。

    首次登录插入记录；再次登录更新用户名与头像。
    邮箱是唯一键，所以并发两次回调不会插出两条。

    Args:
        email: 邮箱。
        username: 显示名。
        profile_picture: 头像地址。
        login_service: 登录来源服务名。

    Returns:
        用户记录字典，含 `id`、`username`、`email`、`profile_picture`。

    Raises:
        SQLAlchemyError: 写入后仍查不到记录时抛出。
    """
    async with db_session() as session:
        row = await session.execute(
            select(User).where(User.email == email).limit(1))
        record = row.scalars().first()
        if record is None:
            record = User(
                email=email,
                username=username or email.split("@")[0],
                profile_picture=profile_picture or None,
                login_service=login_service,
            )
            session.add(record)
        else:
            record.username = username or record.username
            record.profile_picture = profile_picture or \
                record.profile_picture
            record.is_deleted = 0
        await session.flush()
        await session.refresh(record)
        result = record.to_dict()
    return result


# --------------------------------------------------------------------- book

async def upsert_book(owner_id: int, title: str,
                       author: str = "",
                       book_language: str = "cn",
                       visibility: str = "private",
                       normalized_title: str = "",
                       description: str = "",
                       uploader_id: int = 0) -> Dict[str, Any]:
    """写入或更新一条书籍记录。

    同一所有者下「同一归一书名」只保留一条 —— 重复上传更新原记录，
    不新增行。版本信息在 `book_version` 表里，不在这里。

    Args:
        owner_id: 所有者 id。`0` 表示公共库。
        title: 原始书名。
        author: 作者。
        book_language: 书籍本身的语言。
        visibility: `private` 或 `public`。
        normalized_title: 归一后的标题。缺省用原始书名。
        description: 简介。
        uploader_id: 上传者 id。

    Returns:
        书籍记录字典。
    """
    key = normalized_title or title
    async with db_session() as session:
        row = await session.execute(
            select(Book).where(
                Book.owner_id == owner_id,
                Book.normalized_title == key,
            ).limit(1))
        record = row.scalars().first()
        if record is None:
            record = Book(
                owner_id=owner_id,
                title=title,
                normalized_title=key,
                author=author,
                book_language=book_language,
                visibility=visibility,
                description=description or None,
                uploader_id=uploader_id or owner_id,
            )
            session.add(record)
        else:
            record.title = title or record.title
            record.author = author or record.author
            record.book_language = book_language or record.book_language
            record.visibility = visibility or record.visibility
            record.description = description or record.description
        await session.flush()
        # `created_time` / `updated_time` 用的是数据库端默认值
        # （`server_default=func.now()`），flush 之后这些属性处于过期状态，
        # 直接读会触发一次惰性加载 —— 而惰性加载在异步会话里
        # 会因为缺少 greenlet 上下文抛 `MissingGreenlet`。
        # refresh 一次把服务端生成的值取回来。
        await session.refresh(record)
        result = record.to_dict()
    return result


async def fetch_book(book_id: int) -> Optional[Dict[str, Any]]:
    """按 id 查书籍。

    Args:
        book_id: 书籍 id。

    Returns:
        书籍记录字典；查不到时返回 None。
    """
    async with db_session() as session:
        row = await session.execute(
            select(Book).where(Book.id == book_id).limit(1))
        record = row.scalars().first()
    return record.to_dict() if record else None


async def list_books_by_title(title: str) -> List[Dict[str, Any]]:
    """按归一后的书名列出全部书籍。

    **同一书名可以有多条记录** —— 公共库一条（`owner_id = 0`），
    每个上传过它的用户各一条。只取第一条会选错：
    `find_book_by_title` 按 `owner_id` 排序，公共库永远排最前，
    于是用户点开自己的书，看到的却是公共库里的空壳记录。

    Args:
        title: 归一后的书名。

    Returns:
        书籍记录字典列表，按 `owner_id`、`id` 升序；没有时返回空列表。
    """
    async with db_session() as session:
        row = await session.execute(
            select(Book)
            .where(Book.normalized_title == title)
            .order_by(Book.owner_id, Book.id))
        records = row.scalars().all()
    return [r.to_dict() for r in records]


async def find_book_by_title(title: str,
                             visibility: Optional[str] = None
                             ) -> Optional[Dict[str, Any]]:
    """按书名查书籍。

    **可见性优先**：公共库（`owner_id = 0`）排在用户自己的前面。
    公共库里已有当前语言的完整笔记时，调用方直接复用，不重跑 LLM。

    Args:
        title: 归一后的书名。
        visibility: 限定可见性。`None` 表示不限。

    Returns:
        书籍记录字典；查不到时返回 None。
    """
    async with db_session() as session:
        conditions = [Book.normalized_title == title]
        if visibility is not None:
            conditions.append(Book.visibility == visibility)
        row = await session.execute(
            select(Book)
            .where(*conditions)
            .order_by(Book.owner_id, Book.id)
            .limit(1))
        record = row.scalars().first()
    return record.to_dict() if record else None


async def list_books_for_owner(owner_id: int) -> List[Dict[str, Any]]:
    """列出某个用户的书。

    Args:
        owner_id: 所有者 id。

    Returns:
        书籍记录字典列表。
    """
    async with db_session() as session:
        row = await session.execute(
            select(Book)
            .where(Book.owner_id == owner_id)
            .order_by(Book.id))
        records = row.scalars().all()
    return [r.to_dict() for r in records]


async def list_accessible_books(owner_id: int) -> List[Dict[str, Any]]:
    """列出当前用户能看到的书。

    **能看到的定义** —— 公共库的书，加上自己的书：
    - `owner_id = 公共库所有者`（`0`）—— 公共库的书，
      任何人都能看。**这条与 `pipeline.find_public_book` 一致**
      —— 那里也是按 `owner_id` 判定的，不看 `visibility`。
    - `owner_id = 当前用户` —— 用户自己上传的

    **未登录时只看得到公共库** —— 未登录不允许上传，
    也就没有「自己的书」可言。

    Args:
        owner_id: 当前用户 id。未登录时传 `0`。

    Returns:
        书籍记录字典列表，按 id 升序。
    """
    async with db_session() as session:
        conditions = [Book.owner_id == PUBLIC_OWNER_ID]
        if owner_id:
            # 登录用户还能看自己的书。
            conditions.append(Book.owner_id == owner_id)
        row = await session.execute(
            select(Book)
            .where(or_(*conditions))
            .order_by(Book.id))
        records = row.scalars().all()
    return [r.to_dict() for r in records]


# ------------------------------------------------------------- book_version

async def upsert_book_version(book_id: int, owner_id: int,
                               file_path: str, file_bytes: int = 0,
                               file_sha256: str = "",
                               file_format: str = "",
                               language: str = "cn",
                               version_label: str = "",
                               source_type: str = "uploaded",
                               source: str = "",
                               source_url: str = "",
                               license: str = "",
                               isbn: str = "",
                               page_count: int = 0,
                               uploader_id: int = 0) -> Dict[str, Any]:
    """写入或更新一条书籍版本记录。

    **同一本书可以有多条版本记录** —— 中译本、原版、不同版次。
    判重依据是文件的校验和：内容相同就是同一个版本，
    文件名不同但内容一致时更新原记录，不新增行。

    Args:
        book_id: 所属书籍 id。
        owner_id: 所有者 id。`0` 表示公共库。
        file_path: 文件磁盘路径。
        file_bytes: 文件字节数。
        file_sha256: 文件校验和。
        file_format: 文件格式。
        language: 这个版本的语言。
        version_label: 版本标识，如「中译本」。
        source_type: `uploaded` / `downloaded` / `public`。
        source: 来源站点。
        source_url: 来源地址。
        license: 许可协议。
        isbn: ISBN。
        page_count: 总页数。
        uploader_id: 上传者 id。

    Returns:
        版本记录字典。
    """
    async with db_session() as session:
        record = None
        if file_sha256:
            row = await session.execute(
                select(BookVersion).where(
                    BookVersion.book_id == book_id,
                    BookVersion.file_sha256 == file_sha256,
                ).limit(1))
            record = row.scalars().first()
        if record is None:
            record = BookVersion(
                book_id=book_id,
                owner_id=owner_id,
                version_label=version_label,
                source_type=source_type,
                file_path=file_path,
                file_bytes=file_bytes,
                file_sha256=file_sha256 or None,
                file_format=file_format,
                language=language,
                isbn=isbn or None,
                page_count=page_count,
                source=source,
                source_url=source_url,
                license=license,
                uploader_id=uploader_id or owner_id,
            )
            session.add(record)
        else:
            record.file_path = file_path or record.file_path
            record.file_bytes = file_bytes or record.file_bytes
            record.file_format = file_format or record.file_format
            record.language = language or record.language
            record.version_label = version_label or record.version_label
            record.source_type = source_type or record.source_type
            record.source = source or record.source
            record.source_url = source_url or record.source_url
            record.license = license or record.license
            record.isbn = isbn or record.isbn
            record.page_count = page_count or record.page_count
        await session.flush()
        await session.refresh(record)
        result = record.to_dict()
    return result


async def fetch_book_version(version_id: int) -> Optional[Dict[str, Any]]:
    """按 id 查版本。

    Args:
        version_id: 版本 id。

    Returns:
        版本记录字典；查不到时返回 None。
    """
    async with db_session() as session:
        row = await session.execute(
            select(BookVersion).where(BookVersion.id == version_id).limit(1))
        record = row.scalars().first()
    return record.to_dict() if record else None


async def mark_version_verified(version_id: int) -> Optional[Dict[str, Any]]:
    """把版本标记为「用户已确认可用」。

    **只有用户点「✓ 确认」才调这个** —— 系统检索到的源
    默认 `user_verified = 0`，用户认可之后才置 1。
    下次检索同一本书时优先复用已确认的版本。

    Args:
        version_id: 版本 id。

    Returns:
        版本记录字典；版本不存在时返回 None。
    """
    async with db_session() as session:
        row = await session.execute(
            select(BookVersion).where(BookVersion.id == version_id).limit(1))
        record = row.scalars().first()
        if record is None:
            return None
        record.user_verified = True
        await session.flush()
        await session.refresh(record)
        result = record.to_dict()
    return result


async def list_book_versions(book_id: int) -> List[Dict[str, Any]]:
    """列出某本书的全部版本。

    **用户确认过的版本排在前面** —— 检索命中时优先复用它们，
    不再重新去找。

    Args:
        book_id: 书籍 id。

    Returns:
        版本记录字典列表。
    """
    async with db_session() as session:
        row = await session.execute(
            select(BookVersion)
            .where(BookVersion.book_id == book_id)
            .order_by(BookVersion.user_verified.desc(), BookVersion.id))
        records = row.scalars().all()
    return [r.to_dict() for r in records]


async def find_version_by_sha256(file_sha256: str) -> Optional[Dict[str, Any]]:
    """按文件校验和找版本。

    用于「这个文件已经在库里了」的场景 —— 公共库复用、
    重复上传。

    Args:
        file_sha256: 文件校验和。

    Returns:
        版本记录字典；查不到时返回 None。
    """
    async with db_session() as session:
        row = await session.execute(
            select(BookVersion)
            .where(BookVersion.file_sha256 == file_sha256)
            .order_by(BookVersion.owner_id, BookVersion.id)
            .limit(1))
        record = row.scalars().first()
    return record.to_dict() if record else None


# --------------------------------------------------------------------- note

async def upsert_note(book_version_id: int, book_id: int,
                      language: str = "cn",
                      prompt_version: str = "v3",
                      contributor_id: Optional[int] = None
                      ) -> Dict[str, Any]:
    """写入或更新一条笔记记录。

    唯一键是「版本 + 语言」—— 每个版本每种语言只有一份笔记。
    已存在的记录保留原有的完成度与贡献者，除非显式更新。

    Args:
        book_version_id: 所属版本 id。
        book_id: 书籍 id。
        language: 笔记输出语言。
        prompt_version: 提示词版本。
        contributor_id: 笔记贡献者 id。

    Returns:
        笔记记录字典。
    """
    async with db_session() as session:
        row = await session.execute(
            select(Note).where(
                Note.book_version_id == book_version_id,
                Note.language == language,
            ).limit(1))
        record = row.scalars().first()
        if record is None:
            record = Note(
                book_version_id=book_version_id,
                book_id=book_id,
                language=language,
                status="none",
                prompt_version=prompt_version,
                contributor_id=contributor_id,
            )
            session.add(record)
        else:
            record.book_id = book_id
            record.prompt_version = prompt_version or record.prompt_version
            if contributor_id is not None:
                record.contributor_id = contributor_id
        await session.flush()
        await session.refresh(record)
        result = record.to_dict()
    return result


async def update_note(note_id: int, **fields: Any) -> Optional[Dict[str, Any]]:
    """更新笔记状态。

    只更新传入的字段。

    Args:
        note_id: 笔记 id。
        **fields: 要更新的字段，如 `status`、`file_path`、`chunk_done`。

    Returns:
        更新后的笔记字典；笔记不存在时返回 None。
    """
    async with db_session() as session:
        row = await session.execute(
            select(Note).where(Note.id == note_id).limit(1))
        record = row.scalars().first()
        if record is None:
            return None
        for key, value in fields.items():
            if hasattr(record, key):
                setattr(record, key, value)
        await session.flush()
        await session.refresh(record)
        return record.to_dict()


async def fetch_note(note_id: int) -> Optional[Dict[str, Any]]:
    """按 id 查笔记。

    Args:
        note_id: 笔记 id。

    Returns:
        笔记记录字典；查不到时返回 None。
    """
    async with db_session() as session:
        row = await session.execute(
            select(Note).where(Note.id == note_id).limit(1))
        record = row.scalars().first()
    return record.to_dict() if record else None


async def find_note_by_version_language(book_version_id: int,
                                        language: str
                                        ) -> Optional[Dict[str, Any]]:
    """按版本与语言查笔记。

    **这是「公共库命中且当前语言已有笔记」的核心查询** ——
    命中且 `status` 为 `complete` 就直接复用，不重跑 LLM。

    Args:
        book_version_id: 版本 id。
        language: 笔记输出语言。

    Returns:
        笔记记录字典；查不到时返回 None。
    """
    async with db_session() as session:
        row = await session.execute(
            select(Note).where(
                Note.book_version_id == book_version_id,
                Note.language == language,
            ).limit(1))
        record = row.scalars().first()
    return record.to_dict() if record else None


async def list_notes_for_book(book_id: int) -> List[Dict[str, Any]]:
    """列出某本书的全部笔记。

    Args:
        book_id: 书籍 id。

    Returns:
        笔记记录字典列表。
    """
    async with db_session() as session:
        row = await session.execute(
            select(Note)
            .where(Note.book_id == book_id)
            .order_by(Note.id))
        records = row.scalars().all()
    return [r.to_dict() for r in records]


async def count_books() -> int:
    """统计书籍总数。

    Returns:
        书籍数量。
    """
    async with db_session() as session:
        result = await session.execute(select(func.count(Book.id)))
        total = result.scalar() or 0
    return int(total)


async def ping() -> bool:
    """探测数据库连通性。

    Returns:
        能连上返回 True。
    """
    try:
        async with db_session() as session:
            await session.execute(text("SELECT 1"))
        return True
    except SQLAlchemyError:
        return False
