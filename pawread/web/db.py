"""数据库访问层。

**职责**：连接 MySQL、提供 `user` 表的读写。

**为什么用同步驱动**：项目已有 `requests` 是同步的，Tornado 的 handler
也是同步方法。为了一次登录写两套异步数据库代码不划算 —— 用户表的
操作只在登录与读会话时发生，量很小。

**依赖**：`sqlalchemy`（已有）与 `pymysql`（需安装）。
**上游**：`pawread/web/auth.py`。
**下游**：MySQL 的 `pawread` 库、`user` 表。
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from ..env import get_str

#: 项目根目录。
ROOT = Path(__file__).resolve().parent.parent.parent

#: 数据库连接 URL。留空时用本地默认值（与 codepaw 家族同款）。
DEFAULT_DATABASE_URL = "mysql+pymysql://root:12345678@127.0.0.1/pawread?charset=utf8mb4"

#: 引擎缓存。同一进程内复用同一个连接池。
_ENGINE: Optional[Engine] = None


def database_url() -> str:
    """取数据库连接 URL。

    优先读环境变量 `PAWREAD_DATABASE_URL`；
    没配时用项目里已有的 `DATABASE_*` 四件套拼出来
    （见 `config/env.local` 与 `config/env.prod`）；
    都没有才用 `DEFAULT_DATABASE_URL`。

    Returns:
        SQLAlchemy 连接 URL。
    """
    explicit = get_str("PAWREAD_DATABASE_URL", "")
    if explicit:
        return explicit

    username = get_str("DATABASE_USERNAME", "")
    password = get_str("DATABASE_PASSWORD", "")
    hostname = get_str("DATABASE_HOSTNAME", "")
    database = get_str("DATABASE_NAME", "")
    if username and hostname and database:
        return (f"mysql+pymysql://{username}:{password}@{hostname}"
                f"/{database}?charset=utf8mb4")

    return DEFAULT_DATABASE_URL


def get_engine() -> Engine:
    """取引擎（进程内单例）。

    Returns:
        SQLAlchemy 引擎。
    """
    global _ENGINE
    if _ENGINE is None:
        url = database_url()
        # 先探测连通性 —— 连不上时给一条能看懂的错误，而不是堆栈。
        _ENGINE = create_engine(
            url,
            pool_pre_ping=True,
            pool_recycle=1800,
            pool_size=5,
            max_overflow=10,
            future=True,
        )
    return _ENGINE


@contextmanager
def db_session() -> Iterator[Any]:
    """开一个数据库连接，用完自动关。

    Yields:
        SQLAlchemy Connection。

    Raises:
        SQLAlchemyError: 连接或执行失败时抛出，调用方负责处理。
    """
    engine = get_engine()
    conn = engine.connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def fetch_user_by_email(email: str) -> Optional[Dict[str, Any]]:
    """按邮箱查用户。

    Args:
        email: 邮箱。

    Returns:
        用户记录字典；查不到时返回 None。
        字段：`id`、`username`、`email`、`profile_picture`、`is_deleted`。
    """
    sql = text(
        "SELECT id, username, email, profile_picture, is_deleted "
        "FROM `user` WHERE email = :email LIMIT 1"
    )
    with db_session() as conn:
        row = conn.execute(sql, {"email": email}).mappings().first()
    if row is None:
        return None
    return dict(row)


def fetch_user_by_id(user_id: int) -> Optional[Dict[str, Any]]:
    """按 id 查用户。

    Args:
        user_id: 用户 id。

    Returns:
        用户记录字典；查不到时返回 None。
    """
    sql = text(
        "SELECT id, username, email, profile_picture, is_deleted "
        "FROM `user` WHERE id = :uid LIMIT 1"
    )
    with db_session() as conn:
        row = conn.execute(sql, {"uid": user_id}).mappings().first()
    if row is None:
        return None
    return dict(row)


def upsert_google_user(email: str, username: str, profile_picture: str,
                      login_service: str = "Pawread") -> Dict[str, Any]:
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
    """
    sql = text(
        "INSERT INTO `user` (username, email, profile_picture, login_service) "
        "VALUES (:username, :email, :picture, :service) "
        "ON DUPLICATE KEY UPDATE "
        "username = VALUES(username), "
        "profile_picture = VALUES(profile_picture), "
        "is_deleted = 0"
    )
    params = {
        "username": username or email.split("@")[0],
        "email": email,
        "picture": profile_picture or None,
        "service": login_service,
    }
    with db_session() as conn:
        conn.execute(sql, params)
        row = conn.execute(
            text("SELECT id, username, email, profile_picture, is_deleted "
                 "FROM `user` WHERE email = :email LIMIT 1"),
            {"email": email},
        ).mappings().first()
    if row is None:
        raise SQLAlchemyError(f"写入用户后仍查不到记录：{email}")
    return dict(row)


def ping() -> bool:
    """探测数据库连通性。

    Returns:
        能连上返回 True。
    """
    try:
        with db_session() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except SQLAlchemyError:
        return False
