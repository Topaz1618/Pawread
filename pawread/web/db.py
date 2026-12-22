"""数据库访问层（异步）。

**职责**：连接 MySQL、提供 `user` / `book` / `task` 三张表的读写。

**为什么用异步驱动**：Tornado 的 handler 是异步的，
用同步驱动会让每次数据库查询都阻塞事件循环 ——
一个慢查询会把所有 WebSocket 推送卡住。

**为什么用 `asyncmy` 而不是 `aiomysql`**：`asyncmy` 是 Cython 实现的，
比纯 Python 的 `aiomysql` 快 2-4 倍，行为与 `mysqlclient` 一致。
Pawrune 用的是同一个驱动。

**依赖**：`sqlalchemy` 2.x 与 `asyncmy`。
**上游**：`pawread/web/auth.py`、`pawread/web/api.py`、
`pawread/web/orm.py`。
**下游**：MySQL 的 `pawread` 库。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional

from sqlalchemy import LargeBinary, Text, func, or_, select, text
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
    BookFavorite,
    BookVersion,
    Note,
    NoteLike,
    ReadingTask,
    TaskChunk,
    UsageLog,
    User,
    UserBook,
    UserUsage,
    UserVideo,
    Video,
    VideoNote,
    VideoSegment,
    VideoTranscript,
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


def reset_engine() -> None:
    """丢弃缓存的引擎与会话工厂。

    **两者必须一起清**：只清 `_ENGINE` 的话，`get_session_factory`
    仍会返回绑定在旧引擎上的工厂，下一次查询会连到旧目标库。

    Returns:
        无。
    """
    global _ENGINE, _SESSION_FACTORY
    _ENGINE = None
    _SESSION_FACTORY = None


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
    # **MySQL 不允许 TEXT / BLOB / JSON 列带默认值**（错误 1101）：
    # `BLOB, TEXT, GEOMETRY or JSON column 'x' can't have a default value`。
    # 这类列直接省略 DEFAULT 子句，由 MySQL 用隐式默认值填充已有行。
    if isinstance(column.type, (Text, LargeBinary)):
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


async def fetch_user_record(user_id: int) -> Optional[Dict[str, Any]]:
    """按 id 取用户的完整记录（含模型配置字段）。

    **与 `fetch_user_by_id` 分开**：那个只返回对外可展示的字典，
    这个要带上 `llm_*` 字段给配置读写用。`to_dict()` 不含密钥，
    所以这里单独取需要的列。

    Args:
        user_id: 用户 id。

    Returns:
        字段字典；查不到时返回 None。
    """
    async with db_session() as session:
        row = await session.execute(
            select(User).where(User.id == user_id).limit(1))
        record = row.scalars().first()
        if record is None:
            return None
        return {
            "id": record.id,
            "username": record.username,
            "email": record.email,
            "profile_picture": record.profile_picture or "",
            "created_time": str(record.created_time or ""),
            "role": int(record.role or 0),
            "llm_provider": record.llm_provider or "",
            "llm_base_url": record.llm_base_url or "",
            "llm_api_key": record.llm_api_key or "",
            "llm_models": record.llm_models or "",
            "llm_updated_time": str(record.llm_updated_time or ""),
        }


async def save_user_llm_config(user_id: int, provider: str, base_url: str,
                               api_key_cipher: str, models_json: str) -> bool:
    """保存用户的模型配置。

    Args:
        user_id: 用户 id。
        provider: 服务商标识。
        base_url: 接口地址。
        api_key_cipher: Key 的密文。
        models_json: 模型顺序的 JSON 字符串。

    Returns:
        用户存在并写入成功返回 True。
    """
    from datetime import datetime

    async with db_session() as session:
        row = await session.execute(
            select(User).where(User.id == user_id).limit(1))
        record = row.scalars().first()
        if record is None:
            return False
        record.llm_provider = provider
        record.llm_base_url = base_url
        record.llm_api_key = api_key_cipher
        record.llm_models = models_json
        record.llm_updated_time = datetime.now()
    return True


# ------------------------------------------------------------------ usage

async def get_user_usage(user_id: int) -> Optional[Dict[str, Any]]:
    """取用户的累计用量。

    Args:
        user_id: 用户 id。

    Returns:
        汇总字典；还没有用量记录时返回 None。
    """
    async with db_session() as session:
        row = await session.execute(
            select(UserUsage).where(UserUsage.user_id == user_id).limit(1))
        record = row.scalars().first()
    return record.to_dict() if record else None


async def add_user_usage(user_id: int, prompt_tokens: int,
                         completion_tokens: int, total_tokens: int,
                         cost_micro_cny: int) -> None:
    """累加一次任务的用量到汇总行。

    **增量更新而不是重算**：明细表会越来越长，
    每次都对它求和代价随数据量增长。这里只做一次主键读写。

    Args:
        user_id: 用户 id。
        prompt_tokens: 本次输入 token。
        completion_tokens: 本次输出 token。
        total_tokens: 本次总 token。
        cost_micro_cny: 本次成本（微元人民币）。

    Returns:
        无。
    """
    async with db_session() as session:
        row = await session.execute(
            select(UserUsage).where(UserUsage.user_id == user_id).limit(1))
        record = row.scalars().first()
        if record is None:
            record = UserUsage(user_id=user_id)
            session.add(record)
        record.prompt_tokens += max(0, prompt_tokens)
        record.completion_tokens += max(0, completion_tokens)
        record.total_tokens += max(0, total_tokens)
        record.cost_micro_cny += max(0, cost_micro_cny)
        record.task_count += 1


async def add_usage_log(user_id: int, task_id: str, title: str,
                        language: str, models: str, prompt_tokens: int,
                        completion_tokens: int, total_tokens: int,
                         cost_micro_cny: int, duration_ms: int = 0,
                         book_id: Optional[int] = None,
                         used_own_key: bool = False,
                         note_depth: str = "key") -> None:
    """写一条用量明细。

    Args:
        user_id: 用户 id。
        task_id: 任务 id。
        title: 书名快照。
        language: 笔记语言。
        models: 用到的模型，逗号分隔。
        prompt_tokens: 输入 token。
        completion_tokens: 输出 token。
        total_tokens: 总 token。
        cost_micro_cny: 成本（微元人民币）。
        duration_ms: 任务耗时毫秒。
        book_id: 书籍 id。
        used_own_key: 是否用了用户自带的 Key。
        note_depth: 笔记详细程度。

    Returns:
        无。
    """
    async with db_session() as session:
        session.add(UsageLog(
            user_id=user_id,
            task_id=task_id,
            book_id=book_id,
            title=title,
            language=language,
            note_depth=note_depth,
            models=models,
            prompt_tokens=max(0, prompt_tokens),
            completion_tokens=max(0, completion_tokens),
            total_tokens=max(0, total_tokens),
            cost_micro_cny=max(0, cost_micro_cny),
            duration_ms=max(0, duration_ms),
            used_own_key=used_own_key,
        ))


async def list_usage_logs(user_id: int, since: Optional[Any] = None,
                          limit: int = 50) -> List[Dict[str, Any]]:
    """列出用户的用量明细，最新的在前。

    Args:
        user_id: 用户 id。
        since: 只取这个时间之后的记录。`None` 表示不限。
        limit: 最多返回条数。

    Returns:
        明细字典列表。
    """
    async with db_session() as session:
        conditions = [UsageLog.user_id == user_id]
        if since is not None:
            conditions.append(UsageLog.created_time >= since)
        row = await session.execute(
            select(UsageLog)
            .where(*conditions)
            .order_by(UsageLog.id.desc())
            .limit(limit))
        records = row.scalars().all()
    return [r.to_dict() for r in records]


async def update_username(user_id: int, username: str) -> bool:
    """更新用户名。

    Args:
        user_id: 用户 id。
        username: 新用户名（调用方已去空格并校验非空）。

    Returns:
        用户存在并写入成功返回 True。
    """
    async with db_session() as session:
        row = await session.execute(
            select(User).where(User.id == user_id).limit(1))
        record = row.scalars().first()
        if record is None:
            return False
        record.username = username
    return True


async def get_profile_stats(user_id: int) -> Dict[str, Any]:
    """取资料页原型统计卡需要的聚合数据。

    Args:
        user_id: 用户 id。

    Returns:
        本月/本周/累计用量、耗时、笔记语言与公开笔记数、最近活跃时间。
    """
    from datetime import datetime, timedelta

    now = datetime.now()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    week_start = now - timedelta(days=7)
    async with db_session() as session:
        month_row = (await session.execute(
            select(func.coalesce(func.sum(UsageLog.prompt_tokens), 0),
                   func.coalesce(func.sum(UsageLog.completion_tokens), 0),
                   func.coalesce(func.sum(UsageLog.total_tokens), 0))
            .where(UsageLog.user_id == user_id,
                   UsageLog.created_time >= month_start))).first()
        week_row = (await session.execute(
            select(func.coalesce(func.sum(UsageLog.duration_ms), 0))
            .where(UsageLog.user_id == user_id,
                   UsageLog.created_time >= week_start))).first()
        total_row = (await session.execute(
            select(func.coalesce(func.sum(UsageLog.duration_ms), 0),
                   func.coalesce(func.count(UsageLog.id), 0),
                   func.max(UsageLog.created_time))
            .where(UsageLog.user_id == user_id))).first()
        note_row = (await session.execute(
            select(func.count(func.distinct(Note.book_id)))
            .where(Note.contributor_id == user_id,
                   Note.status == "complete"))).first()
        public_row = (await session.execute(
            select(func.count(func.distinct(Note.book_id)))
            .where(Note.contributor_id == user_id,
                   Note.status == "complete",
                   Note.book_id.in_(
                       select(UserBook.book_id).where(
                           or_(UserBook.user_id == PUBLIC_OWNER_ID,
                               UserBook.visibility == "public"),
                           UserBook.is_deleted == 0))))).first()
        lang_rows = (await session.execute(
            select(func.distinct(Note.language))
            .where(Note.contributor_id == user_id,
                   Note.status == "complete")
            .order_by(Note.language))).scalars().all()
    total_ms = int(total_row[0] or 0) if total_row else 0
    log_count = int(total_row[1] or 0) if total_row else 0
    return {
        "month_prompt_tokens": int(month_row[0] or 0) if month_row else 0,
        "month_completion_tokens": int(month_row[1] or 0) if month_row else 0,
        "month_total_tokens": int(month_row[2] or 0) if month_row else 0,
        "week_duration_ms": int(week_row[0] or 0) if week_row else 0,
        "total_duration_ms": total_ms,
        "avg_duration_ms": (total_ms // log_count) if log_count else 0,
        "last_active": str(total_row[2] or "") if total_row and total_row[2] else "",
        "note_book_count": int(note_row[0] or 0) if note_row else 0,
        "public_note_count": int(public_row[0] or 0) if public_row else 0,
        "note_languages": [str(x) for x in lang_rows if x],
    }


async def count_notes_by_contributor(user_id: int) -> int:
    """统计某个用户完成的笔记数。

    Args:
        user_id: 用户 id。

    Returns:
        已完成的笔记数量。
    """
    async with db_session() as session:
        result = await session.execute(
            select(func.count(Note.id)).where(
                Note.contributor_id == user_id,
                Note.status == "complete"))
        total = result.scalar() or 0
    return int(total)

async def upsert_book(owner_id: int, title: str,
                       author: str = "",
                       book_language: str = "cn",
                       normalized_title: str = "",
                       description: str = "",
                       uploader_id: int = 0,
                       match_by_title: bool = True) -> Dict[str, Any]:
    """写入一条作品记录。

    **书的身份是文件内容，不是书名**（业务逻辑第 3、4 条）：
    同名不同内容各自成书，同内容不同名是同一本。
    所以真正判重发生在 `book_version.file_sha256`，
    见 `pipeline.ensure_version`。

    Args:
        match_by_title: 为真时（旧调用方）按归一书名复用已有行；
            为假时（文件已确认的路径）总是新建一行。
            **迁移结束后所有调用方都应为假**，按书名复用会
            把两本同名书错误合并。
        owner_id: 建立这条记录的创建者 id。`0` 表示公共库/系统。
            **这是创建者，不是所有者** —— 所有权在 `user_book`。
        title: 原始书名。
        author: 作者。
        book_language: 书籍本身的语言。
        normalized_title: 归一后的标题。缺省用原始书名。
        description: 简介。
        uploader_id: 上传者 id。

    Returns:
        书籍记录字典。
    """
    key = normalized_title or title
    async with db_session() as session:
        record = None
        if match_by_title:
            row = await session.execute(
                select(Book).where(Book.normalized_title == key).limit(1))
            record = row.scalars().first()
        if record is None:
            record = Book(
                owner_id=owner_id,
                title=title,
                normalized_title=key,
                author=author,
                book_language=book_language,
                description=description or None,
                uploader_id=uploader_id or owner_id,
            )
            session.add(record)
        else:
            record.title = title or record.title
            record.author = author or record.author
            record.book_language = book_language or record.book_language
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


async def list_books_by_ids(book_ids: List[int]) -> List[Dict[str, Any]]:
    """按 id 批量查书籍。

    **侧边栏要它补上「只有任务、还没有权限关联」的书**：
    任务已经建了，但书可能不在 `list_accessible_books` 的结果里，
    这时按任务上的 `book_id` 直接取书名。

    Args:
        book_ids: 书籍 id 列表。

    Returns:
        书籍记录字典列表；不存在的 id 自动跳过。
    """
    if not book_ids:
        return []
    async with db_session() as session:
        row = await session.execute(
            select(Book).where(Book.id.in_(book_ids)))
        records = row.scalars().all()
    return [r.to_dict() for r in records]


async def list_books_by_title(title: Any) -> List[Dict[str, Any]]:
    """按归一后的书名列出全部书籍。

    **同一书名可以有多条记录** —— 公共库一条（`owner_id = 0`），
    每个上传过它的用户各一条。只取第一条会选错：
    `find_book_by_title` 按 `owner_id` 排序，公共库永远排最前，
    于是用户点开自己的书，看到的却是公共库里的空壳记录。

    **`title` 可以是一个键或一组键** —— 迁移期内新旧归一规则
    并存，库里既有 `the_art_of_strategy` 也有 `theartofstrategy`，
    调用方一次把候选键都传进来才能都命中。

    Args:
        title: 归一书名，或归一候选键的列表 / 集合。

    Returns:
        书籍记录字典列表，按 `owner_id`、`id` 升序；没有时返回空列表。
    """
    keys = [title] if isinstance(title, str) else [k for k in title if k]
    if not keys:
        return []
    async with db_session() as session:
        row = await session.execute(
            select(Book)
            .where(Book.normalized_title.in_(keys))
            .order_by(Book.owner_id, Book.id))
        records = row.scalars().all()
    return [r.to_dict() for r in records]


async def find_book_by_title(title: Any) -> Optional[Dict[str, Any]]:
    """按书名查作品。

    **一部作品全局只有一行**，所以这里不需要按 `owner_id` 打分挑选。
    谁能看这本书由 `user_book` 决定，调用方应在拿到结果后用
    `pipeline.book_is_accessible` 校验。

    **`title` 可以是一个键或一组键** —— 迁移期内新旧归一规则
    并存，库里既有 `the_art_of_strategy` 也有 `theartofstrategy`。

    Args:
        title: 归一书名，或归一候选键的列表 / 集合。

    Returns:
        书籍记录字典；查不到时返回 None。
    """
    keys = [title] if isinstance(title, str) else [k for k in title if k]
    if not keys:
        return None
    async with db_session() as session:
        row = await session.execute(
            select(Book)
            .where(Book.normalized_title.in_(keys))
            .order_by(Book.id)
            .limit(1))
        record = row.scalars().first()
    return record.to_dict() if record else None


async def list_books_for_owner(owner_id: int) -> List[Dict[str, Any]]:
    """列出某个用户建立的书（按 `book.owner_id`）。

    **这是「他创建了这些 book 行」** —— 不等于「他的书架里有这些书」。
    书架条目见 `list_books_for_user`，那才是按 `user_book` 查的。

    Args:
        owner_id: 创建者 id。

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
    """列出当前用户书架上的书。

    **数据源是 `user_book`** —— 书的归属不再由 `book.owner_id` 表达。
    一个用户能看到某本书，是因为 `user_book` 里有一行指向它：

    - `user_id = 当前用户` 且未软删 —— 他自己的书架条目；
    - `user_id = 公共库` 且未软删 —— 公共库的书，任何人可见；
    - `visibility = public` 且未软删 —— 别人公开的书。

    未登录时 `owner_id = 0`，此时第一条与第二条重合 ——
    未登录者只能看公共库，这与他没有自己的书架条目一致。

    Args:
        owner_id: 当前用户 id。未登录时传 `0`。

    Returns:
        书籍记录字典列表，按 id 升序；每行带上这个用户自己的
        `user_visibility` 与 `is_deleted`。
    """
    async with db_session() as session:
        shared = select(UserBook.book_id).where(
            UserBook.user_id == PUBLIC_OWNER_ID,
            UserBook.is_deleted == 0)
        if owner_id and owner_id != PUBLIC_OWNER_ID:
            shared = select(UserBook.book_id).where(
                or_(
                    UserBook.user_id == PUBLIC_OWNER_ID,
                    UserBook.user_id == owner_id,
                    UserBook.visibility == "public",
                ),
                UserBook.is_deleted == 0)
        row = await session.execute(
            select(Book)
            .where(Book.id.in_(shared))
            .order_by(Book.id))
        records = row.scalars().all()
    return [r.to_dict() for r in records]


# ---------------------------------------------------------------- user_book

async def link_user_book(user_id: int, book_id: int, role: str = "owner",
                         visibility: str = "private",
                         created_time: Optional[Any] = None
                         ) -> Dict[str, Any]:
    """把一本书放进某个用户的书架（幂等）。

    同一用户对同一本书只有一行 —— 已有就更新可见性、清掉软删标记，
    没有才新增。重复上传、重复关联都不会插出多行。

    Args:
        user_id: 用户 id。`0` 表示公共库这一特殊条目。
        book_id: 书籍 id。
        role: `creator` 或 `owner`。已有行时不改角色。
        visibility: 这个用户自己的可见性设置。
        created_time: 保留原创建时间。迁移时用来还原历史顺序。

    Returns:
        `user_book` 记录字典。
    """
    async with db_session() as session:
        row = await session.execute(
            select(UserBook).where(
                UserBook.user_id == user_id,
                UserBook.book_id == book_id,
            ).limit(1))
        record = row.scalars().first()
        if record is None:
            record = UserBook(
                user_id=user_id,
                book_id=book_id,
                role=role,
                visibility=visibility,
                is_deleted=0,
            )
            if created_time is not None:
                record.created_time = created_time
            session.add(record)
        else:
            record.visibility = visibility or record.visibility
            record.is_deleted = 0
            if role == "creator":
                record.role = "creator"
        await session.flush()
        await session.refresh(record)
        result = record.to_dict()
    return result


async def fetch_user_book(user_id: int, book_id: int
                          ) -> Optional[Dict[str, Any]]:
    """查某个用户对某本书的书架条目。

    Args:
        user_id: 用户 id。
        book_id: 书籍 id。

    Returns:
        `user_book` 记录字典；没有时返回 None。软删的行照样返回，
        调用方自己看 `is_deleted`。
    """
    async with db_session() as session:
        row = await session.execute(
            select(UserBook).where(
                UserBook.user_id == user_id,
                UserBook.book_id == book_id,
            ).limit(1))
        record = row.scalars().first()
    return record.to_dict() if record else None


async def list_user_books(user_id: int, include_deleted: bool = False
                          ) -> List[Dict[str, Any]]:
    """列出某个用户的全部书架条目。

    Args:
        user_id: 用户 id。
        include_deleted: 是否连软删的行一起返回。

    Returns:
        `user_book` 记录字典列表，按 id 升序。
    """
    async with db_session() as session:
        conditions = [UserBook.user_id == user_id]
        if not include_deleted:
            conditions.append(UserBook.is_deleted == 0)
        row = await session.execute(
            select(UserBook).where(*conditions).order_by(UserBook.id))
        records = row.scalars().all()
    return [r.to_dict() for r in records]


async def list_book_user_books(book_id: int, include_deleted: bool = False
                               ) -> List[Dict[str, Any]]:
    """列出某本书的全部书架条目（谁关联了它）。

    Args:
        book_id: 书籍 id。
        include_deleted: 是否连软删的行一起返回。

    Returns:
        `user_book` 记录字典列表，按 id 升序。
    """
    async with db_session() as session:
        conditions = [UserBook.book_id == book_id]
        if not include_deleted:
            conditions.append(UserBook.is_deleted == 0)
        row = await session.execute(
            select(UserBook).where(*conditions).order_by(UserBook.id))
        records = row.scalars().all()
    return [r.to_dict() for r in records]


async def list_user_books_for_books(book_ids: List[int],
                                    include_deleted: bool = False
                                    ) -> List[Dict[str, Any]]:
    """批量列出多本书的书架条目。

    侧边栏要判断每本书「是不是我的」「是不是公开的」，逐本查
    会产生 N+1 次查询，所以一次查回。

    Args:
        book_ids: 书籍 id 列表。
        include_deleted: 是否连软删的行一起返回。

    Returns:
        `user_book` 记录字典列表，按 id 升序。
    """
    if not book_ids:
        return []
    async with db_session() as session:
        conditions = [UserBook.book_id.in_(book_ids)]
        if not include_deleted:
            conditions.append(UserBook.is_deleted == 0)
        row = await session.execute(
            select(UserBook).where(*conditions).order_by(UserBook.id))
        records = row.scalars().all()
    return [r.to_dict() for r in records]


async def set_user_book_visibility(user_id: int, book_id: int,
                                   visibility: str
                                   ) -> Optional[Dict[str, Any]]:
    """改某个用户自己那条书架条目的可见性。

    **只动这一行** —— 同一本书别的用户的条目、`book` 行、
    版本都不受影响。这就是「用户公开自己关联的书，
    只操作自己的记录」。

    **笔记跟着书走**：笔记公开的前提是书籍公开，所以书从
    `public` 改成 `private` 时，在同一事务里把这个用户在这本书上
    的公开笔记一并改成私密。反向不自动公开 —— 用户公开书不代表
    他愿意公开笔记。

    Args:
        user_id: 用户 id。
        book_id: 书籍 id。
        visibility: `private` 或 `public`。

    Returns:
        改后的 `user_book` 记录；没有这条关联时返回 None。
    """
    if visibility not in ("private", "public"):
        return None
    async with db_session() as session:
        row = await session.execute(
            select(UserBook).where(
                UserBook.user_id == user_id,
                UserBook.book_id == book_id,
            ).limit(1))
        record = row.scalars().first()
        if record is None or record.is_deleted:
            return None
        record.visibility = visibility
        if visibility == "private":
            notes = await session.execute(
                select(Note).where(
                    Note.book_id == book_id,
                    Note.user_id == user_id,
                    Note.visibility == "public",
                ))
            for note in notes.scalars().all():
                note.visibility = "private"
        await session.commit()
        await session.refresh(record)
        result = record.to_dict()
    return result


async def soft_delete_user_book(user_id: int, book_id: int
                                ) -> Optional[Dict[str, Any]]:
    """把一本书从某个用户的书架移除（软删）。

    **只置 `is_deleted = 1`** —— `book` 行、`book_version`、笔记、
    磁盘文件、其他用户的条目全部保留。

    Args:
        user_id: 用户 id。
        book_id: 书籍 id。

    Returns:
        改后的 `user_book` 记录；没有这条关联时返回 None。
    """
    async with db_session() as session:
        row = await session.execute(
            select(UserBook).where(
                UserBook.user_id == user_id,
                UserBook.book_id == book_id,
            ).limit(1))
        record = row.scalars().first()
        if record is None:
            return None
        record.is_deleted = 1
        await session.commit()
        await session.refresh(record)
        result = record.to_dict()
    return result


async def restore_user_book(user_id: int, book_id: int
                            ) -> Optional[Dict[str, Any]]:
    """把一本已软删的书放回某个用户的书架。

    Args:
        user_id: 用户 id。
        book_id: 书籍 id。

    Returns:
        改后的 `user_book` 记录；没有这条关联时返回 None。
    """
    async with db_session() as session:
        row = await session.execute(
            select(UserBook).where(
                UserBook.user_id == user_id,
                UserBook.book_id == book_id,
            ).limit(1))
        record = row.scalars().first()
        if record is None:
            return None
        record.is_deleted = 0
        await session.commit()
        await session.refresh(record)
        result = record.to_dict()
    return result


async def list_accessible_book_ids(owner_id: int) -> List[int]:
    """列出当前用户书架上的书籍 id。

    判断条件与 `list_accessible_books` 完全一致，供需要 id 列表
    的调用方使用（避免把整行书目拉出来再取 id）。

    Args:
        owner_id: 当前用户 id。未登录时传 `0`。

    Returns:
        书籍 id 列表，升序。
    """
    async with db_session() as session:
        if owner_id and owner_id != PUBLIC_OWNER_ID:
            conditions = or_(
                UserBook.user_id == PUBLIC_OWNER_ID,
                UserBook.user_id == owner_id,
                UserBook.visibility == "public",
            )
        else:
            conditions = UserBook.user_id == PUBLIC_OWNER_ID
        row = await session.execute(
            select(UserBook.book_id)
            .where(conditions, UserBook.is_deleted == 0)
            .order_by(UserBook.book_id))
        ids = row.scalars().all()
    return sorted({int(x) for x in ids})


async def book_access_user_ids(book_id: int) -> List[int]:
    """列出当前能访问这本书的用户 id。

    **用于权限判断** —— `pipeline.book_is_accessible` 需要知道
    「这个用户是不是关联了这本书」，或「这本书是不是被谁公开了」。

    Args:
        book_id: 书籍 id。

    Returns:
        能访问的用户 id 列表：`0`（公共库）出现在里面就表示人人可看。
    """
    async with db_session() as session:
        row = await session.execute(
            select(UserBook.user_id)
            .where(UserBook.book_id == book_id,
                   UserBook.is_deleted == 0))
        user_ids = row.scalars().all()
        public_row = await session.execute(
            select(UserBook.id)
            .where(UserBook.book_id == book_id,
                   UserBook.visibility == "public",
                   UserBook.is_deleted == 0)
            .limit(1))
        has_public = public_row.scalars().first() is not None
    result = {int(x) for x in user_ids}
    if has_public:
        result.add(PUBLIC_OWNER_ID)
    return sorted(result)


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
    判重依据是文件的校验和，且**全局判重**：内容相同就是同一份文件，
    全系统只有一行，文件名不同但内容一致时更新原记录，不新增行。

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
            # **按内容全局查，不限定 book_id** —— 同一份文件全系统只有
            # 一行版本。限定书内会让同一文件在不同书下各存一行，
            # 而 `file_sha256` 的唯一索引会直接拒绝第二次插入。
            row = await session.execute(
                select(BookVersion).where(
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


async def find_version_by_sha256(file_sha256: str,
                                 book_id: Optional[int] = None
                                 ) -> Optional[Dict[str, Any]]:
    """按文件校验和找版本。

    **这是书籍身份的主查询** —— 业务逻辑第 3、4 条：同名不同内容
    是两本书，同内容不同名是一本书。`book_version.file_sha256`
    上有全局唯一索引，所以不传 `book_id` 时结果也唯一。

    Args:
        file_sha256: 文件校验和。
        book_id: 可选。限定在某本书内查找，用于校验归属一致性。

    Returns:
        版本记录字典；查不到时返回 None。
    """
    async with db_session() as session:
        conditions = [BookVersion.file_sha256 == file_sha256]
        if book_id is not None:
            conditions.append(BookVersion.book_id == book_id)
        row = await session.execute(
            select(BookVersion)
            .where(*conditions)
            .order_by(BookVersion.owner_id, BookVersion.id)
            .limit(1))
        record = row.scalars().first()
    return record.to_dict() if record else None


# --------------------------------------------------------------------- note

class NoteQuotaError(Exception):
    """笔记名额已被占用。

    业务逻辑规定：同一个全局 book、同一种语言，
    - 当前用户已经有该语言的有效笔记，不能再建；
    - 其他用户已经有该语言的公开笔记，不能再建。
    """

    def __init__(self, reason: str, holder: Optional[Dict[str, Any]] = None):
        """记录原因与占用名额的那条笔记。

        Args:
            reason: `own`（自己已有）或 `public`（他人已公开）。
            holder: 占用名额的笔记记录。
        """
        super().__init__(reason)
        self.reason = reason
        self.holder = holder or {}


async def claim_note(book_version_id: int, book_id: int, user_id: int,
                     language: str = "cn",
                     prompt_version: str = "v3",
                     note_depth: str = "key",
                     ) -> Dict[str, Any]:
    """按名额规则取得一份笔记记录。

    **名额校验必须在同一个事务里做**，否则两个并发请求都会
    「查到没有 → 插入」。这里先锁住这本书在该语言下的笔记行
    （`SELECT ... FOR UPDATE`），再判断名额。

    规则（docs/book-ownership-business-logic.md 第四节）：

    1. 当前用户该语言已有未删除笔记 → 复用这一行，重置状态。
    2. 全局已有该语言未删除的公开笔记 → 拒绝，抛 `NoteQuotaError`。
    3. 否则新建一行；若存在当前用户已软删的旧行，复用它。

    Args:
        book_version_id: 所属版本 id。
        book_id: 书籍 id。
        user_id: 笔记所有者 id。
        language: 笔记输出语言。
        prompt_version: 提示词版本。
        note_depth: 笔记详细程度。

    Returns:
        笔记记录字典。

    Raises:
        NoteQuotaError: 名额已被自己或他人的公开笔记占用。
    """
    async with db_session() as session:
        # 锁住这本书、这个语言的全部笔记行，防并发抢名额。
        row = await session.execute(
            select(Note)
            .where(Note.book_id == book_id, Note.language == language)
            .with_for_update())
        existing = row.scalars().all()

        mine = next((n for n in existing
                     if n.user_id == user_id and not n.is_deleted), None)
        if mine is not None:
            mine.book_version_id = book_version_id
            mine.prompt_version = prompt_version or mine.prompt_version
            mine.note_depth = note_depth or mine.note_depth
            await session.flush()
            await session.refresh(mine)
            return mine.to_dict()

        public = next((n for n in existing
                       if n.visibility == "public" and not n.is_deleted), None)
        if public is not None:
            holder = public.to_dict()
            raise NoteQuotaError("public", holder)

        # 复用自己已软删的旧行，避免唯一键被历史行挡住。
        record = next((n for n in existing
                       if n.user_id == user_id and n.is_deleted), None)
        if record is None:
            record = Note(book_id=book_id, user_id=user_id,
                          language=language)
            session.add(record)
        record.book_version_id = book_version_id
        record.status = "none"
        record.is_deleted = 0
        record.deleted_time = None
        record.chunk_done = 0
        record.prompt_version = prompt_version
        record.note_depth = note_depth
        await session.flush()
        await session.refresh(record)
        return record.to_dict()


async def upsert_note(book_version_id: int, book_id: int,
                      language: str = "cn",
                      prompt_version: str = "v3",
                      contributor_id: Optional[int] = None,
                      note_depth: str = "key",
                      ) -> Dict[str, Any]:
    """写入或更新一条笔记记录（不带名额校验）。

    **测试与迁移专用**。正常业务流程走 `claim_note`。

    Args:
        book_version_id: 所属版本 id。
        book_id: 书籍 id。
        language: 笔记输出语言。
        prompt_version: 提示词版本。
        contributor_id: 笔记贡献者 id，同时作为笔记所有者。
        note_depth: 笔记详细程度。

    Returns:
        笔记记录字典。
    """
    async with db_session() as session:
        row = await session.execute(
            select(Note).where(
                Note.book_id == book_id,
                Note.user_id == (contributor_id or 0),
                Note.language == language,
            ).limit(1))
        record = row.scalars().first()
        if record is None:
            record = Note(
                book_version_id=book_version_id,
                book_id=book_id,
                user_id=contributor_id or 0,
                language=language,
                status="none",
                prompt_version=prompt_version,
                note_depth=note_depth,
                contributor_id=contributor_id,
            )
            session.add(record)
        else:
            record.book_version_id = book_version_id
            record.is_deleted = 0
            record.deleted_time = None
            record.prompt_version = prompt_version or record.prompt_version
            record.note_depth = note_depth or record.note_depth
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


#: 只有已经完成的笔记才能公开。`noted` 是旧数据里的完成态。
PUBLIC_NOTE_STATUSES = ("complete", "noted")
#: 一份笔记被视为 100% 完成时的块进度。
PUBLIC_NOTE_PROGRESS = 100


class NoteNotCompleteError(Exception):
    """笔记尚未完成，不能设为公开。"""


class BookNotPublicError(Exception):
    """书籍尚未公开，不能把笔记设为公开。"""


async def set_note_visibility(note_id: int, user_id: int,
                              visibility: str) -> Optional[Dict[str, Any]]:
    """改一份笔记自己的可见性。

    **只有笔记所有者能改**。查询条件里带上 `user_id`，别人的笔记
    查不到，返回 None。

    **公开有两个前提**：笔记已经 100% 完成，且这个用户对这本书的
    `user_book` 条目是公开且未软删。私密永远允许。

    Raises:
        NoteNotCompleteError: 要公开但笔记状态或进度未完成。
        BookNotPublicError: 要公开但书籍还没公开。

    Returns:
        改后的笔记字典；笔记不存在或不属于该用户时返回 None。
    """
    if visibility not in ("private", "public"):
        return None
    async with db_session() as session:
        row = await session.execute(
            select(Note).where(
                Note.id == note_id,
                Note.user_id == user_id,
            ).limit(1))
        record = row.scalars().first()
        if record is None or record.is_deleted:
            return None
        if visibility == "public":
            if record.status not in PUBLIC_NOTE_STATUSES:
                raise NoteNotCompleteError()
            if record.chunk_total > 0:
                completed_chunks = int(record.chunk_done or 0)
                total_chunks = int(record.chunk_total or 0)
                if completed_chunks < total_chunks:
                    raise NoteNotCompleteError()
            link_row = await session.execute(
                select(UserBook).where(
                    UserBook.user_id == user_id,
                    UserBook.book_id == record.book_id,
                ).limit(1))
            link = link_row.scalars().first()
            if (link is None or link.is_deleted
                    or link.visibility != "public"):
                raise BookNotPublicError()
        record.visibility = visibility
        await session.commit()
        await session.refresh(record)
        result = record.to_dict()
    return result


async def finalize_note_and_task(note_id: int, task_id: str = "",
                                 usage: Optional[Dict[str, Any]] = None,
                                 **note_fields: Any
                                 ) -> Optional[Dict[str, Any]]:
    """在一个事务里把笔记标完成、任务标完成、并记用量。

    业务逻辑规则 2：最终 Markdown 保存成功之后，才通过 MySQL
    事务把笔记和任务标记为完成。三处分开写会出现半截状态。

    磁盘文件由调用方先写好，本函数只写数据库。

    Args:
        note_id: 笔记 id。
        task_id: 任务 id。空串表示没有对应的持久化任务。
        usage: `_collect_usage` 的返回值，含用户、token 与成本。
        **note_fields: 要写进 `note` 的其它字段。

    Returns:
        更新后的笔记字典；笔记不存在时返回 None。
    """
    async with db_session() as session:
        row = await session.execute(
            select(Note).where(Note.id == note_id).limit(1))
        record = row.scalars().first()
        if record is None:
            return None
        for key, value in note_fields.items():
            if hasattr(record, key):
                setattr(record, key, value)
        record.status = "complete"

        if task_id:
            task_row = await session.execute(
                select(ReadingTask).where(ReadingTask.task_id == task_id)
                .limit(1))
            task = task_row.scalars().first()
            if task is not None:
                # 与 task_state.STATE_NOTED 同名。db 不导入 task_state
                # 是为了避免循环依赖，测试守着两处保持一致。
                task.state = "noted"
                task.progress = 100
                task.stage2_progress = 100

        if usage:
            user_id = int(usage["user_id"])
            usage_row = await session.execute(
                select(UserUsage).where(UserUsage.user_id == user_id)
                .limit(1))
            summary = usage_row.scalars().first()
            if summary is None:
                summary = UserUsage(user_id=user_id)
                session.add(summary)
            # 新建的行在 flush 前字段还是 None（默认值在 INSERT 时
            # 才生效），所以统一按 0 处理。
            summary.prompt_tokens = (summary.prompt_tokens or 0) + max(
                0, int(usage["prompt_tokens"]))
            summary.completion_tokens = (summary.completion_tokens or 0) + max(
                0, int(usage["completion_tokens"]))
            summary.total_tokens = (summary.total_tokens or 0) + max(
                0, int(usage["total_tokens"]))
            summary.cost_micro_cny = (summary.cost_micro_cny or 0) + max(
                0, int(usage["cost_micro_cny"]))
            summary.task_count = (summary.task_count or 0) + 1
            session.add(UsageLog(
                user_id=user_id,
                task_id=usage["task_id"],
                book_id=usage.get("book_id"),
                title=usage["title"],
                language=usage["language"],
                note_depth=usage.get("note_depth", "key"),
                models=usage["models"],
                prompt_tokens=max(0, int(usage["prompt_tokens"])),
                completion_tokens=max(0, int(usage["completion_tokens"])),
                total_tokens=max(0, int(usage["total_tokens"])),
                cost_micro_cny=max(0, int(usage["cost_micro_cny"])),
                duration_ms=max(0, int(usage["duration_ms"])),
                used_own_key=bool(usage.get("used_own_key")),
            ))
        await session.flush()
        await session.refresh(record)
        return record.to_dict()


async def soft_delete_note(note_id: int, user_id: int
                           ) -> Optional[Dict[str, Any]]:
    """软删一份笔记。

    **只置 `is_deleted = 1` 并记删除时间**，行与磁盘文件都保留，
    磁盘空间由定期巡检回收。删除后该语言的名额立即释放。

    **只有笔记所有者能删**。

    Args:
        note_id: 笔记 id。
        user_id: 当前用户 id。

    Returns:
        改后的笔记字典；笔记不存在或不属于该用户时返回 None。
    """
    async with db_session() as session:
        row = await session.execute(
            select(Note).where(
                Note.id == note_id,
                Note.user_id == user_id,
            ).limit(1))
        record = row.scalars().first()
        if record is None or record.is_deleted:
            return None
        from datetime import datetime
        record.is_deleted = 1
        record.deleted_time = datetime.now()
        await session.commit()
        await session.refresh(record)
        result = record.to_dict()
    return result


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


async def list_usernames(user_ids: List[int]) -> Dict[int, str]:
    """批量查询用户显示名。

    Args:
        user_ids: 用户 id 列表。

    Returns:
        用户 id 到显示名的映射；查不到的用户不出现在结果里。
    """
    if not user_ids:
        return {}
    async with db_session() as session:
        rows = await session.execute(
            select(User.id, User.username, User.email)
            .where(User.id.in_(user_ids)))
        names = {}
        for user_id, username, email in rows.all():
            display_name = str(username or "")
            if str(email or "").strip().lower() == "topaz1668@gmail.com":
                display_name = "Pawread"
            names[int(user_id)] = display_name
        return names


async def sum_usage_tokens_by_task(user_id: int, task_id: str
                                   ) -> Dict[str, int]:
    """按任务汇总当前用户的输入 / 输出 token。

    Args:
        user_id: 任务主人 id。
        task_id: 任务 id。

    Returns:
        `prompt_tokens`、`completion_tokens`、`total_tokens` 三项统计。
    """
    if not user_id or not task_id:
        return {"prompt_tokens": 0, "completion_tokens": 0,
                "total_tokens": 0}
    async with db_session() as session:
        row = (await session.execute(
            select(func.coalesce(func.sum(UsageLog.prompt_tokens), 0),
                   func.coalesce(func.sum(UsageLog.completion_tokens), 0),
                   func.coalesce(func.sum(UsageLog.total_tokens), 0))
            .where(UsageLog.user_id == user_id,
                   UsageLog.task_id == task_id))).first()
    return {"prompt_tokens": int(row[0] or 0),
            "completion_tokens": int(row[1] or 0),
            "total_tokens": int(row[2] or 0)}


async def list_liked_note_ids(user_id: int, note_ids: List[int]) -> set[int]:
    """查询当前用户已经点赞的笔记。

    Args:
        user_id: 用户 id；未登录传 `0`。
        note_ids: 笔记 id 列表。

    Returns:
        已点赞的笔记 id 集合。
    """
    if not user_id or not note_ids:
        return set()
    async with db_session() as session:
        rows = await session.execute(
            select(NoteLike.note_id).where(
                NoteLike.user_id == user_id,
                NoteLike.note_id.in_(note_ids)))
        return {int(note_id) for note_id in rows.scalars().all()}


async def count_note_likes(note_ids: List[int]) -> Dict[int, int]:
    """统计一组笔记的点赞数。

    Args:
        note_ids: 笔记 id 列表。

    Returns:
        笔记 id 到点赞数的映射；没有点赞的笔记不出现在结果里。
    """
    if not note_ids:
        return {}
    async with db_session() as session:
        rows = await session.execute(
            select(NoteLike.note_id, func.count(NoteLike.id))
            .where(NoteLike.note_id.in_(note_ids))
            .group_by(NoteLike.note_id))
        return {int(note_id): int(count) for note_id, count in rows.all()}


async def is_note_liked_by(user_id: int, note_id: int) -> bool:
    """判断用户是否已点赞某份笔记。

    Args:
        user_id: 用户 id；未登录传 `0`。
        note_id: 笔记 id。

    Returns:
        已点赞返回 True。
    """
    if not user_id or not note_id:
        return False
    async with db_session() as session:
        row = await session.execute(
            select(NoteLike.id).where(
                NoteLike.user_id == user_id,
                NoteLike.note_id == note_id).limit(1))
        return row.scalars().first() is not None


async def toggle_note_like(user_id: int, note_id: int) -> bool:
    """切换用户对一份笔记的点赞。

    Args:
        user_id: 点赞者 id。
        note_id: 被点赞的笔记 id。

    Returns:
        操作完成后是否已点赞。
    """
    async with db_session() as session:
        row = await session.execute(
            select(NoteLike).where(
                NoteLike.user_id == user_id,
                NoteLike.note_id == note_id).limit(1))
        record = row.scalars().first()
        if record is None:
            session.add(NoteLike(user_id=user_id, note_id=note_id))
            await session.commit()
            return True
        await session.delete(record)
        await session.commit()
        return False


async def find_note_for_user(book_id: int, user_id: int,
                             language: str
                             ) -> Optional[Dict[str, Any]]:
    """按书、用户、语言查笔记。

    Args:
        book_id: 书籍 id。
        user_id: 笔记所有者 id。
        language: 笔记输出语言。

    Returns:
        笔记记录字典（含已软删的）；查不到时返回 None。
    """
    async with db_session() as session:
        row = await session.execute(
            select(Note).where(
                Note.book_id == book_id,
                Note.user_id == user_id,
                Note.language == language,
            ).limit(1))
        record = row.scalars().first()
    return record.to_dict() if record else None


async def find_public_note(book_id: int, language: str
                           ) -> Optional[Dict[str, Any]]:
    """找这本书该语言下公开且未删除的笔记。

    Args:
        book_id: 书籍 id。
        language: 笔记输出语言。

    Returns:
        笔记记录字典；没有时返回 None。
    """
    async with db_session() as session:
        row = await session.execute(
            select(Note).where(
                Note.book_id == book_id,
                Note.language == language,
                Note.visibility == "public",
                Note.is_deleted == 0,
            ).order_by(Note.id).limit(1))
        record = row.scalars().first()
    return record.to_dict() if record else None


async def find_note_by_version_language(book_version_id: int,
                                        language: str
                                        ) -> Optional[Dict[str, Any]]:
    """按版本与语言查笔记。

    **仅用于迁移与兼容旧数据**。新逻辑按书、用户、语言查，
    见 `find_note_for_user` 与 `find_public_note`。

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
            ).order_by(Note.id).limit(1))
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


# ------------------------------------------------------------- library 页面

async def list_library_books(owner_id: int) -> List[Dict[str, Any]]:
    """列出书库页要展示的书。

    **范围与 `list_accessible_books` 一致** —— 全部由 `user_book` 决定：
    公共库条目、他自己的条目、别人设成公开的条目。未登录时只有公共库。

    Args:
        owner_id: 当前用户 id。未登录时传 `0`。

    Returns:
        书籍记录字典列表，按 id 升序。
    """
    return await list_accessible_books(owner_id)


async def list_versions_for_books(book_ids: List[int]
                                  ) -> List[Dict[str, Any]]:
    """批量列出多本书的版本。

    书库页每张卡片要显示格式、页数与原书语言，逐个版本查会产生
    N+1 次查询，所以一次查回。

    Args:
        book_ids: 书籍 id 列表。

    Returns:
        版本记录字典列表，按 id 升序。
    """
    if not book_ids:
        return []
    async with db_session() as session:
        row = await session.execute(
            select(BookVersion)
            .where(BookVersion.book_id.in_(book_ids))
            .order_by(BookVersion.id))
        records = row.scalars().all()
    return [r.to_dict() for r in records]


async def list_notes_for_books(book_ids: List[int],
                               include_deleted: bool = False
                               ) -> List[Dict[str, Any]]:
    """批量列出多本书的笔记。

    书库页要按语言汇总每本书已有的笔记、并按语言筛选，
    逐本查询同样是 N+1。

    Args:
        book_ids: 书籍 id 列表。
        include_deleted: 是否连软删的笔记一起返回。
            笔记页侧边栏默认不返回，软删的笔记不该算成「有笔记」。

    Returns:
        笔记记录字典列表，按 id 升序。
    """
    if not book_ids:
        return []
    async with db_session() as session:
        conditions = [Note.book_id.in_(book_ids)]
        if not include_deleted:
            conditions.append(Note.is_deleted == 0)
        row = await session.execute(
            select(Note)
            .where(*conditions)
            .order_by(Note.id))
        records = row.scalars().all()
    return [r.to_dict() for r in records]


async def list_favorite_book_ids(user_id: int) -> List[int]:
    """列出某个用户收藏的书籍 id。

    Args:
        user_id: 用户 id。

    Returns:
        书籍 id 列表。
    """
    if not user_id:
        return []
    async with db_session() as session:
        row = await session.execute(
            select(BookFavorite.book_id)
            .where(BookFavorite.user_id == user_id)
            .order_by(BookFavorite.id))
        ids = row.scalars().all()
    return [int(i) for i in ids]


async def toggle_book_favorite(user_id: int, book_id: int) -> bool:
    """切换收藏状态。

    已收藏则取消，未收藏则加入。

    Args:
        user_id: 用户 id。
        book_id: 书籍 id。

    Returns:
        操作之后是否处于收藏状态。
    """
    async with db_session() as session:
        row = await session.execute(
            select(BookFavorite).where(
                BookFavorite.user_id == user_id,
                BookFavorite.book_id == book_id,
            ).limit(1))
        record = row.scalars().first()
        if record is not None:
            await session.delete(record)
            favorited = False
        else:
            session.add(BookFavorite(user_id=user_id, book_id=book_id))
            favorited = True
        await session.commit()
    return favorited


async def update_book_visibility(book_id: int, owner_id: int,
                                 visibility: str) -> Optional[Dict[str, Any]]:
    """改某个用户自己书架条目的可见性。

    **只改 `user_book.visibility`** —— 不碰 `book` 行，也不碰别人
    对同一本书的关联。用户公开一本书只是「让别人也能看到我关联的
    这本书」，书本身、版本、笔记都不变。

    Args:
        book_id: 书籍 id。
        owner_id: 当前用户 id。
        visibility: `private` 或 `public`。

    Returns:
        改后的 `user_book` 记录；这个用户没有关联这本书时返回 None。
    """
    if visibility not in ("private", "public"):
        return None
    return await set_user_book_visibility(owner_id, book_id, visibility)


async def transfer_book_to_public(book_id: int, owner_id: int
                                  ) -> Optional[Dict[str, Any]]:
    """把一本书从某个用户的书架移除（软删）。

    **同名但语义已变** —— 旧实现把 `book.owner_id` 改成公共库，
    即「转交所有权」。多对多之后书不归任何人所有，用户点删除
    只该把自己那条 `user_book` 标成软删，书与别人的关联保持不动。

    **保留这个函数名是为了不让调用方一次性全断** —— `api.py`
    的删除接口与既有测试都按它调用。语义见 `soft_delete_user_book`。

    Args:
        book_id: 书籍 id。
        owner_id: 当前用户 id。

    Returns:
        改后的 `user_book` 记录；没有这条关联时返回 None。
    """
    return await soft_delete_user_book(owner_id, book_id)


# ------------------------------------------------------ reading_task / chunk

async def upsert_reading_task(task_id: str, **fields: Any) -> Dict[str, Any]:
    """写入或更新一条任务记录。

    **MySQL 是任务的持久化事实**：先写这里，再更新 Redis 缓存。
    不存在的字段取默认值，已有字段只覆盖传入的那些。

    Args:
        task_id: 任务 id。
        **fields: 要写入的字段，例如 `state`、`progress`、`book_id`。

    Returns:
        任务记录字典。
    """
    async with db_session() as session:
        row = await session.execute(
            select(ReadingTask).where(ReadingTask.task_id == task_id)
            .limit(1))
        record = row.scalars().first()
        if record is None:
            record = ReadingTask(task_id=task_id)
            session.add(record)
        for key, value in fields.items():
            if value is not None and hasattr(record, key):
                setattr(record, key, value)
        await session.flush()
        await session.refresh(record)
        return record.to_dict()


async def fetch_reading_task(task_id: str) -> Optional[Dict[str, Any]]:
    """按 id 查任务。

    Args:
        task_id: 任务 id。

    Returns:
        任务记录字典；查不到时返回 None。
    """
    async with db_session() as session:
        row = await session.execute(
            select(ReadingTask).where(ReadingTask.task_id == task_id)
            .limit(1))
        record = row.scalars().first()
    return record.to_dict() if record else None


async def reading_task_exists(task_id: str) -> bool:
    """这个任务在 `reading_task` 里有没有行。

    **给启动对账与 `resume` 用**：确认有行之后才登记为「需要同步
    写 `task_chunk`」，否则 Redis 里只剩缓存的任务会被引去连库。

    Args:
        task_id: 任务 id。

    Returns:
        存在返回 True。
    """
    async with db_session() as session:
        result = await session.execute(
            select(func.count(ReadingTask.task_id))
            .where(ReadingTask.task_id == task_id))
        return bool(result.scalar() or 0)


async def list_unfinished_reading_tasks() -> List[Dict[str, Any]]:
    """列出未终结且未删除的任务。

    **启动对账读它**：进程重启后，Redis 里还标着「正在跑」的任务
    实际上没有 worker 在跑，必须改成 `interrupted` 再重建队列。

    Returns:
        任务记录列表，按创建时间升序。
    """
    terminal = ("noted", "unavailable", "failed")
    async with db_session() as session:
        row = await session.execute(
            select(ReadingTask)
            .where(ReadingTask.is_deleted == 0,
                   ReadingTask.state.notin_(terminal))
            .order_by(ReadingTask.created_time, ReadingTask.task_id))
        records = row.scalars().all()
    return [r.to_dict() for r in records]


#: 阅读页侧边栏任务卡片排除的状态。
#:
#: `unavailable` 与 `cancelled` 对用户没有继续操作价值；
#: `noted` 是已完成，已经有笔记入口。
#: **`paused` / `interrupted` 保留**：它们还在列表里，用户可以继续。
#: **`failed` 保留**：用户自己的失败任务也要能看到，失败占比要能
#: 在侧边栏里体现；前端会把它显示成「失败」，而不是「进行中」。
_SIDEBAR_TASK_EXCLUDED_STATES = (
    "noted", "unavailable", "cancelled")


async def list_in_progress_book_tasks(owner_id: int) -> List[Dict[str, Any]]:
    """列出当前用户的书籍任务，供侧边栏显示。

    **只返回书籍任务**：`video_id` 非空的是视频任务，视频有自己的
    页面（`/videonotes`），不能混进书籍侧边栏。

    **只返回自己的任务**：按 `owner_id` 过滤，不看 `submitted_by`。

    返回进行中、暂停、中断和失败的任务；已完成、不可得、已取消和
    已删除的任务不返回。前端根据 `state` 区分显示。

    Args:
        owner_id: 当前用户 id。未登录时传 `0`，直接返回空列表。

    Returns:
        任务记录字典列表，按更新时间降序；同一本书同一语言
        只保留最新的一条。
    """
    if not owner_id:
        return []
    async with db_session() as session:
        row = await session.execute(
            select(ReadingTask)
            .where(ReadingTask.owner_id == owner_id,
                   # **书籍任务的 `video_id` 是 0，不是 NULL** ——
                   # 只判 `is_(None)` 会把书籍任务全部排除。
                   or_(ReadingTask.video_id.is_(None),
                       ReadingTask.video_id == 0),
                   ReadingTask.book_id.is_not(None),
                   ReadingTask.is_deleted == 0,
                   ReadingTask.state.notin_(_SIDEBAR_TASK_EXCLUDED_STATES))
            .order_by(ReadingTask.updated_time.desc(),
                      ReadingTask.task_id.desc()))
        records = row.scalars().all()
    latest_by_key: Dict[tuple, Dict[str, Any]] = {}
    for record in records:
        task = record.to_dict()
        key = (int(task.get("book_id") or 0),
               task.get("note_language") or "")
        if key not in latest_by_key:
            latest_by_key[key] = task
    return list(latest_by_key.values())


async def find_running_video_task(video_id: int, note_language: str,
                                  owner_id: int) -> Optional[Dict[str, Any]]:
    """找一个同视频同语言、仍在跑的任务。

    **去重不能只看内存**：`JobRunner._jobs` 在进程重启后就空了，
    重启后同一个按钮能再建一串一模一样的任务。MySQL 的
    `reading_task` 是持久化事实，按它查才可靠。

    Args:
        video_id: 视频 id。
        note_language: 笔记语言。
        owner_id: 发起者 id。

    Returns:
        未终结的任务记录；没有时返回 None。
    """
    # 只有取消/删除释放名额。已完成、暂停、失败、中断都仍然占用，
    # 否则同一语言会重新建出一个并行任务。
    terminal = ("cancelled",)
    async with db_session() as session:
        row = await session.execute(
            select(ReadingTask)
            .where(ReadingTask.video_id == video_id,
                   ReadingTask.owner_id == owner_id,
                   ReadingTask.note_language == note_language,
                   ReadingTask.is_deleted == 0,
                   ReadingTask.state.notin_(terminal))
            .order_by(ReadingTask.created_time.desc())
            .limit(1))
        record = row.scalars().first()
    return record.to_dict() if record is not None else None


async def soft_delete_reading_task(task_id: str) -> Optional[Dict[str, Any]]:
    """软删一个任务。

    **行与块记录都保留**，只置 `is_deleted = 1`。磁盘文件由巡检
    在确认没有任何引用之后再清理。

    Args:
        task_id: 任务 id。

    Returns:
        改后的任务记录；任务不存在时返回 None。
    """
    async with db_session() as session:
        row = await session.execute(
            select(ReadingTask).where(ReadingTask.task_id == task_id)
            .limit(1))
        record = row.scalars().first()
        if record is None:
            return None
        record.is_deleted = 1
        await session.flush()
        await session.refresh(record)
        return record.to_dict()


async def upsert_task_chunk(task_id: str, chunk_index: int,
                            **fields: Any) -> Dict[str, Any]:
    """写入或更新一个分块。

    Args:
        task_id: 任务 id。
        chunk_index: 块序号。
        **fields: 要写入的字段，例如 `state`、`note_path`、`note_sha256`。

    Returns:
        分块记录字典。
    """
    async with db_session() as session:
        row = await session.execute(
            select(TaskChunk).where(
                TaskChunk.task_id == task_id,
                TaskChunk.chunk_index == chunk_index,
            ).limit(1))
        record = row.scalars().first()
        if record is None:
            record = TaskChunk(task_id=task_id, chunk_index=chunk_index)
            session.add(record)
        for key, value in fields.items():
            if value is not None and hasattr(record, key):
                setattr(record, key, value)
        await session.flush()
        await session.refresh(record)
        return record.to_dict()


async def list_task_chunks(task_id: str) -> List[Dict[str, Any]]:
    """列出一个任务的全部分块。

    Args:
        task_id: 任务 id。

    Returns:
        分块记录列表，按块序号升序。
    """
    async with db_session() as session:
        row = await session.execute(
            select(TaskChunk).where(TaskChunk.task_id == task_id)
            .order_by(TaskChunk.chunk_index))
        records = row.scalars().all()
    return [r.to_dict() for r in records]


async def count_finished_task_chunks(task_id: str) -> int:
    """数出已完成（`done` 或 `skipped`）的块数。

    Args:
        task_id: 任务 id。

    Returns:
        已完成块数。
    """
    async with db_session() as session:
        result = await session.execute(
            select(func.count(TaskChunk.id)).where(
                TaskChunk.task_id == task_id,
                TaskChunk.state.in_(("done", "skipped")),
            ))
        total = result.scalar() or 0
    return int(total)


# ------------------------------------------------------------------- video
#
# 视频业务与书籍业务分开建模，但共享 `reading_task` / `task_chunk`、
# CAS 存储与 LLM 笔记引擎。这里的函数与书籍侧一一对应：
#   upsert_video            ↔ upsert_book
#   link_user_video         ↔ link_user_book
#   claim_video_note        ↔ claim_note
#   upsert_video_transcript ↔ ensure_note 之外的转录管理

async def upsert_video(owner_id: int, title: str,
                        file_path: str = "", file_bytes: int = 0,
                        file_sha256: Optional[str] = None,
                        file_format: str = "", language: str = "und",
                        duration_ms: int = 0, width: int = 0, height: int = 0,
                        has_audio: bool = True, has_subtitle: bool = False,
                        uploader_id: int = 0) -> Dict[str, Any]:
    """写入或复用一条视频资源记录。

    **判重依据是文件 SHA256**，与书籍一致：同一份文件全系统只落
    一行。校验和为 NULL 时（旧数据）按新行插入，唯一索引不约束 NULL。

    Args:
        owner_id: 建立这条记录的创建者 id。`0` 表示公共库。
        title: 视频标题，通常是去掉扩展名的文件名。
        file_path: CAS 存储里的路径。
        file_bytes: 文件字节数。
        file_sha256: 文件校验和。
        file_format: 容器格式，例如 `mp4`。
        language: 音轨语言，未知为 `und`。
        duration_ms: 总时长，毫秒。
        width: 画面宽度。
        height: 画面高度。
        has_audio: 是否含音轨。
        has_subtitle: 是否含内嵌字幕。
        uploader_id: 上传者 id。

    Returns:
        视频记录字典。
    """
    async with db_session() as session:
        record = None
        if file_sha256:
            row = await session.execute(
                select(Video).where(Video.file_sha256 == file_sha256)
                .limit(1))
            record = row.scalars().first()
        if record is None:
            record = Video(
                owner_id=owner_id,
                title=title,
                file_path=file_path,
                file_bytes=file_bytes,
                file_sha256=file_sha256,
                file_format=file_format,
                language=language or "und",
                duration_ms=duration_ms,
                width=width,
                height=height,
                has_audio=has_audio,
                has_subtitle=has_subtitle,
                uploader_id=uploader_id or owner_id,
            )
            session.add(record)
        else:
            # 同一份文件被再次上传：只补全缺失的探测信息。
            record.title = title or record.title
            record.file_path = file_path or record.file_path
            record.duration_ms = duration_ms or record.duration_ms
            record.width = width or record.width
            record.height = height or record.height
            record.has_audio = has_audio or record.has_audio
            record.has_subtitle = has_subtitle or record.has_subtitle
            record.file_format = file_format or record.file_format
        await session.flush()
        await session.refresh(record)
        result = record.to_dict()
    return result


async def fetch_video(video_id: int) -> Optional[Dict[str, Any]]:
    """按 id 查视频。

    Args:
        video_id: 视频 id。

    Returns:
        视频记录字典；查不到时返回 None。
    """
    async with db_session() as session:
        row = await session.execute(
            select(Video).where(Video.id == video_id).limit(1))
        record = row.scalars().first()
    return record.to_dict() if record else None


async def find_video_by_sha256(file_sha256: str
                               ) -> Optional[Dict[str, Any]]:
    """按文件校验和查视频。

    Args:
        file_sha256: 文件校验和。

    Returns:
        视频记录字典；查不到时返回 None。
    """
    async with db_session() as session:
        row = await session.execute(
            select(Video).where(Video.file_sha256 == file_sha256).limit(1))
        record = row.scalars().first()
    return record.to_dict() if record else None


async def link_user_video(user_id: int, video_id: int, role: str = "owner",
                          visibility: str = "private"
                          ) -> Dict[str, Any]:
    """把视频放进某个用户的书架（幂等）。

    与 `link_user_book` 同构：同一用户对同一视频只有一行，
    已有就更新可见性并清掉软删标记。

    Args:
        user_id: 用户 id。`0` 表示公共库条目。
        video_id: 视频 id。
        role: `creator` 或 `owner`。已有行时不改角色。
        visibility: 这个用户自己的可见性设置。

    Returns:
        `user_video` 记录字典。
    """
    async with db_session() as session:
        row = await session.execute(
            select(UserVideo).where(
                UserVideo.user_id == user_id,
                UserVideo.video_id == video_id,
            ).limit(1))
        record = row.scalars().first()
        if record is None:
            record = UserVideo(user_id=user_id, video_id=video_id,
                               role=role, visibility=visibility,
                               is_deleted=0)
            session.add(record)
        else:
            record.visibility = visibility or record.visibility
            record.is_deleted = 0
            if role == "creator":
                record.role = "creator"
        await session.flush()
        await session.refresh(record)
        result = record.to_dict()
    return result


async def fetch_user_video(user_id: int, video_id: int
                           ) -> Optional[Dict[str, Any]]:
    """查某个用户对某个视频的关联条目。

    Args:
        user_id: 用户 id。
        video_id: 视频 id。

    Returns:
        `user_video` 记录字典；没有关联时返回 None。
    """
    async with db_session() as session:
        row = await session.execute(
            select(UserVideo).where(
                UserVideo.user_id == user_id,
                UserVideo.video_id == video_id,
            ).limit(1))
        record = row.scalars().first()
    return record.to_dict() if record else None


async def video_is_accessible(video_id: int, user_id: int) -> bool:
    """判断某个用户能否访问某个视频。

    规则与 `book_is_accessible` 一致：公共库条目（`user_id = 0`）
    人人可见；否则需要该用户自己有未删除的关联，或有关联者把视频
    设为公开。

    Args:
        video_id: 视频 id。
        user_id: 访问者 id。

    Returns:
        可访问返回 True。
    """
    async with db_session() as session:
        row = await session.execute(
            select(UserVideo).where(
                UserVideo.video_id == video_id,
                UserVideo.is_deleted == 0,
            ))
        links = row.scalars().all()
    for link in links:
        if link.user_id == user_id or link.user_id == 0:
            return True
        if link.visibility == "public":
            return True
    return False


async def upsert_video_transcript(video_id: int, language: str = "und",
                                 source: str = "asr",
                                 model_name: str = "",
                                 contributor_id: Optional[int] = None,
                                 **fields: Any) -> Dict[str, Any]:
    """写入或更新一条转录记录。

    Args:
        video_id: 视频 id。
        language: 转录语言。
        source: `embedded_subtitle` / `external_subtitle` / `asr`。
        model_name: ASR 使用的模型名。
        contributor_id: 转录贡献者 id。
        **fields: 其他列，例如 `status`、`file_path`、
            `segment_total`、`segment_done`。

    Returns:
        转录记录字典。
    """
    async with db_session() as session:
        row = await session.execute(
            select(VideoTranscript).where(
                VideoTranscript.video_id == video_id,
                VideoTranscript.language == language,
            ).limit(1))
        record = row.scalars().first()
        if record is None:
            record = VideoTranscript(video_id=video_id, language=language,
                                     source=source,
                                     model_name=model_name,
                                     contributor_id=contributor_id)
            session.add(record)
        else:
            record.source = source or record.source
            record.model_name = model_name or record.model_name
            if contributor_id is not None:
                record.contributor_id = contributor_id
        for key, value in fields.items():
            if value is not None and hasattr(record, key):
                setattr(record, key, value)
        await session.flush()
        await session.refresh(record)
        result = record.to_dict()
    return result


async def list_video_transcripts(video_id: int) -> List[Dict[str, Any]]:
    """列出一个视频的全部转录记录（多字幕进度）。

    Args:
        video_id: 视频 id。

    Returns:
        转录记录列表，按创建时间升序。
    """
    async with db_session() as session:
        row = await session.execute(
            select(VideoTranscript)
            .where(VideoTranscript.video_id == video_id)
            .order_by(VideoTranscript.created_time,
                      VideoTranscript.id))
        records = row.scalars().all()
    return [r.to_dict() for r in records]


async def count_video_segments(transcript_id: int) -> int:
    """数一个转录在数据库里还有多少段字幕。

    **用于判断旧数据**：新链路只写磁盘 JSONL，这个计数为 0 而
    `video_transcript.file_path` 有值，说明字幕在文件里。

    Args:
        transcript_id: 转录 id。

    Returns:
        段数。
    """
    from sqlalchemy import func

    async with db_session() as session:
        row = await session.execute(
            select(func.count()).select_from(VideoSegment)
            .where(VideoSegment.transcript_id == transcript_id))
        return int(row.scalar() or 0)


async def replace_video_segments(transcript_id: int,
                                 segments: List[Dict[str, Any]],
                                 append: bool = False) -> int:
    """写入一个转录的字幕片段。

    **默认先删后插，在同一事务里** —— 片段是转录的派生物，
    重跑转录时整体覆盖比逐段比对简单，也不会留下旧段。

    **`append=True` 时只插入不删除** —— 边提取边落库的增量路径
    用它：已经写进去的段不能因为下一批写入而被删掉。

    Args:
        transcript_id: 转录 id。
        segments: 每项含 `segment_index`、`start_ms`、`end_ms`、
            `text`，可选 `speaker`。
        append: 是否增量追加而不是整体替换。

    Returns:
        写入的段数。
    """
    from sqlalchemy import delete

    async with db_session() as session:
        if not append:
            await session.execute(
                delete(VideoSegment).where(
                    VideoSegment.transcript_id == transcript_id))
        for item in segments:
            session.add(VideoSegment(
                transcript_id=transcript_id,
                segment_index=int(item["segment_index"]),
                start_ms=int(item.get("start_ms", 0)),
                end_ms=int(item.get("end_ms", 0)),
                text=item.get("text", ""),
                translated_text=item.get("translated_text", ""),
                speaker=item.get("speaker", ""),
            ))
        await session.flush()
    return len(segments)


async def update_video_segment_translation(segment_id: int,
                                           translated_text: str) -> None:
    """给一条字幕片段写入译文。

    **只改译文列**：原文、时间戳、说话人都不动，重复执行也安全。

    Args:
        segment_id: 片段 id。
        translated_text: 译文；空串表示清除译文。
    """
    from sqlalchemy import update

    async with db_session() as session:
        await session.execute(
            update(VideoSegment)
            .where(VideoSegment.id == segment_id)
            .values(translated_text=translated_text))


async def list_video_segments(transcript_id: int) -> List[Dict[str, Any]]:
    """列出一个转录的全部字幕片段。

    Args:
        transcript_id: 转录 id。

    Returns:
        片段记录列表，按段序号升序。
    """
    async with db_session() as session:
        row = await session.execute(
            select(VideoSegment)
            .where(VideoSegment.transcript_id == transcript_id)
            .order_by(VideoSegment.segment_index))
        records = row.scalars().all()
    return [r.to_dict() for r in records]


async def claim_video_note(video_id: int, user_id: int,
                           transcript_id: Optional[int] = None,
                           language: str = "cn",
                           prompt_version: str = "v3",
                           ) -> Dict[str, Any]:
    """按名额规则取得一份视频笔记记录。

    规则与 `claim_note` 完全一致（见 docs/book-ownership-business-logic.md
    第四节）：

    1. 当前用户该语言已有未删除笔记 → 复用，重置状态。
    2. 全局已有该语言未删除的公开笔记 → 拒绝，抛 `NoteQuotaError`。
    3. 否则新建；存在自己已软删的旧行时复用它。

    **名额校验在同一事务内**，先 `SELECT ... FOR UPDATE` 锁住该视频
    该语言的全部笔记行，避免并发「查到没有 → 插入」。

    Args:
        video_id: 视频 id。
        user_id: 笔记所有者 id。
        transcript_id: 依据的转录 id。
        language: 笔记输出语言。
        prompt_version: 提示词版本。

    Returns:
        视频笔记记录字典。

    Raises:
        NoteQuotaError: 名额已被自己或他人的公开笔记占用。
    """
    async with db_session() as session:
        row = await session.execute(
            select(VideoNote)
            .where(VideoNote.video_id == video_id,
                   VideoNote.language == language)
            .with_for_update())
        existing = row.scalars().all()

        mine = next((n for n in existing
                     if n.user_id == user_id and not n.is_deleted), None)
        if mine is not None:
            if transcript_id is not None:
                mine.transcript_id = transcript_id
            mine.prompt_version = prompt_version or mine.prompt_version
            await session.flush()
            await session.refresh(mine)
            return mine.to_dict()

        public = next((n for n in existing
                       if n.visibility == "public" and not n.is_deleted),
                      None)
        if public is not None:
            raise NoteQuotaError("public", public.to_dict())

        record = next((n for n in existing
                       if n.user_id == user_id and n.is_deleted), None)
        if record is None:
            record = VideoNote(video_id=video_id, user_id=user_id,
                               language=language)
            session.add(record)
        record.transcript_id = transcript_id
        record.status = "none"
        record.is_deleted = 0
        record.deleted_time = None
        record.chunk_done = 0
        record.prompt_version = prompt_version
        await session.flush()
        await session.refresh(record)
        return record.to_dict()


async def fetch_video_note(note_id: int) -> Optional[Dict[str, Any]]:
    """按 id 查视频笔记。

    Args:
        note_id: 视频笔记 id。

    Returns:
        笔记记录字典；查不到时返回 None。
    """
    async with db_session() as session:
        row = await session.execute(
            select(VideoNote).where(VideoNote.id == note_id).limit(1))
        record = row.scalars().first()
    return record.to_dict() if record else None


async def find_completed_video_note(video_id: int, language: str,
                                    user_id: int
                                    ) -> Optional[Dict[str, Any]]:
    """找一个用户已有的、已完成的某语言视频笔记。

    **换语言重做笔记前先查它**：同一用户同一视频同一语言只有一行
    （唯一键 `(video_id, user_id, language)`），已完成的笔记重跑会
    复用这一行，不需要再占名额，也不必让用户先删再建。

    Args:
        video_id: 视频 id。
        language: 笔记语言。
        user_id: 笔记所有者 id。

    Returns:
        笔记记录；没有时返回 None。
    """
    async with db_session() as session:
        row = await session.execute(
            select(VideoNote)
            .where(VideoNote.video_id == video_id,
                   VideoNote.language == language,
                   VideoNote.user_id == user_id,
                   VideoNote.is_deleted == 0,
                   VideoNote.status == "complete")
            .order_by(VideoNote.id.desc())
            .limit(1))
        record = row.scalars().first()
    return record.to_dict() if record is not None else None


async def update_video_note(note_id: int, **fields: Any
                            ) -> Optional[Dict[str, Any]]:
    """更新一条视频笔记。

    Args:
        note_id: 视频笔记 id。
        **fields: 要更新的列。

    Returns:
        更新后的记录；笔记不存在时返回 None。
    """
    async with db_session() as session:
        row = await session.execute(
            select(VideoNote).where(VideoNote.id == note_id).limit(1))
        record = row.scalars().first()
        if record is None:
            return None
        for key, value in fields.items():
            if value is not None and hasattr(record, key):
                setattr(record, key, value)
        await session.flush()
        await session.refresh(record)
        return record.to_dict()


async def reset_video_derived_state(video_id: int) -> Dict[str, int]:
    """清掉一个视频派生的字幕、笔记和任务（测试辅助）。

    **只删派生物，不删视频本身**：`video` 与 `user_video` 保持不动。
    重置后这个视频的所有 `reading_task` 都被软删，取消、失败、
    中断、完成的任务也不再占同视频同语言的创建名额。

    Args:
        video_id: 视频 id。

    Returns:
        每张表影响的行数。
    """
    from sqlalchemy import delete, update

    counts: Dict[str, int] = {}
    async with db_session() as session:
        result = await session.execute(
            update(ReadingTask)
            .where(ReadingTask.video_id == video_id,
                   ReadingTask.is_deleted == 0)
            .values(is_deleted=1, state="cancelled"))
        counts["tasks"] = result.rowcount or 0
        transcript_ids = (await session.execute(
            select(VideoTranscript.id)
            .where(VideoTranscript.video_id == video_id))).scalars().all()
        if transcript_ids:
            result = await session.execute(
                delete(VideoSegment)
                .where(VideoSegment.transcript_id.in_(transcript_ids)))
            counts["segments"] = result.rowcount or 0
        else:
            counts["segments"] = 0
        result = await session.execute(
            delete(VideoTranscript)
            .where(VideoTranscript.video_id == video_id))
        counts["transcripts"] = result.rowcount or 0
        result = await session.execute(
            delete(VideoNote).where(VideoNote.video_id == video_id))
        counts["notes"] = result.rowcount or 0
    return counts

async def list_video_notes(video_id: int, include_deleted: bool = False
                           ) -> List[Dict[str, Any]]:
    """列出一个视频的全部笔记。

    Args:
        video_id: 视频 id。
        include_deleted: 是否包含已软删的笔记。

    Returns:
        笔记记录列表，按创建时间升序。
    """
    async with db_session() as session:
        query = select(VideoNote).where(VideoNote.video_id == video_id)
        if not include_deleted:
            query = query.where(VideoNote.is_deleted == 0)
        row = await session.execute(query.order_by(VideoNote.created_time,
                                                   VideoNote.id))
        records = row.scalars().all()
    return [r.to_dict() for r in records]


async def list_video_user_videos(video_id: int) -> List[Dict[str, Any]]:
    """列出一个视频的全部用户关联。

    Args:
        video_id: 视频 id。

    Returns:
        `user_video` 记录列表，按 id 升序。
    """
    async with db_session() as session:
        row = await session.execute(
            select(UserVideo)
            .where(UserVideo.video_id == video_id)
            .order_by(UserVideo.id))
        records = row.scalars().all()
    return [r.to_dict() for r in records]


async def list_accessible_videos(owner_id: int) -> List[Dict[str, Any]]:
    """列出当前用户书架上的视频。

    **数据源是 `user_video`**，规则与 `list_accessible_books` 一致：

    - `user_id = 当前用户` 且未软删；
    - `user_id = 公共库` 且未软删；
    - `visibility = public` 且未软删。

    Args:
        owner_id: 当前用户 id。未登录时传 `0`。

    Returns:
        视频记录列表，按 id 升序。
    """
    async with db_session() as session:
        shared = select(UserVideo.video_id).where(
            UserVideo.user_id == PUBLIC_OWNER_ID,
            UserVideo.is_deleted == 0)
        if owner_id and owner_id != PUBLIC_OWNER_ID:
            shared = select(UserVideo.video_id).where(
                or_(
                    UserVideo.user_id == PUBLIC_OWNER_ID,
                    UserVideo.user_id == owner_id,
                    UserVideo.visibility == "public",
                ),
                UserVideo.is_deleted == 0)
        row = await session.execute(
            select(Video)
            .where(Video.id.in_(shared))
            .order_by(Video.id))
        records = row.scalars().all()
    return [r.to_dict() for r in records]
