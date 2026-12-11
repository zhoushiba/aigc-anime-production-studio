"""数据库引擎与会话。

默认 SQLite（文件库），通过 DATABASE_URL 可切换 MySQL / PostgreSQL。
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import settings


class Base(DeclarativeBase):
    """所有 ORM 模型的基类。"""


def _engine_kwargs() -> dict:
    kwargs: dict = {"pool_pre_ping": True, "echo": settings.db_echo, "future": True}
    if settings.database_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    return kwargs


engine = create_engine(settings.database_url, **_engine_kwargs())
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


if settings.database_url.startswith("sqlite"):

    @event.listens_for(engine, "connect")
    def _sqlite_pragma(dbapi_connection, _record):  # noqa: ANN001
        """SQLite 打开 WAL 与外键，兼顾并发读写与数据完整性。"""
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


def get_db() -> Iterator[Session]:
    """FastAPI 依赖：请求级会话。"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def session_scope() -> Iterator[Session]:
    """后台线程 / 脚本使用的事务上下文。"""
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _ensure_legacy_columns() -> None:
    """V1.1：给已存在的 SQLite 老库补 generation_tasks 新列。

    create_all 只建缺失的表、不会 ALTER 已有表，所以这里用 ALTER TABLE 做增量迁移。
    其他数据库（MySQL/PostgreSQL）请按 docs/database.md 执行 DDL 后启动。
    """
    if not settings.database_url.startswith("sqlite"):
        return
    additions = {
        "material_asset_url": "VARCHAR(1024)",
        "reuse_score": "FLOAT",
        "cost_saved": "FLOAT DEFAULT 0",
        "error_class": "VARCHAR(32)",
    }
    with engine.begin() as conn:
        rows = conn.exec_driver_sql("PRAGMA table_info(generation_tasks)").fetchall()
        existing = {row[1] for row in rows}
        for column, ddl in additions.items():
            if column not in existing:
                conn.exec_driver_sql(f"ALTER TABLE generation_tasks ADD COLUMN {column} {ddl}")


def init_db() -> None:
    """建表（幂等），并兼容升级 V1.1 之前创建的 SQLite 老库。"""
    from app import models  # noqa: F401  确保模型已注册

    Base.metadata.create_all(bind=engine)
    _ensure_legacy_columns()
