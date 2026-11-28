"""数据库连接与初始化。"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import AsyncIterator

from sqlalchemy import event, select, func
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.database.models import Base, ApiUsage, utcnow

logger = logging.getLogger(__name__)

_settings = get_settings()
_db_file = _settings.db_file
_db_file.parent.mkdir(parents=True, exist_ok=True)

engine = create_async_engine(
    f"sqlite+aiosqlite:///{_db_file}",
    echo=False,
    pool_pre_ping=True,
    connect_args={"timeout": 15},
)


@event.listens_for(engine.sync_engine, "connect")
def _set_sqlite_pragma(dbapi_connection, _record):  # pragma: no cover - 驱动回调
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def init_db() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    logger.info("database ready: %s", _db_file)


async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        yield session


async def db_healthy() -> bool:
    try:
        async with SessionLocal() as session:
            await session.execute(select(1))
        return True
    except Exception:  # pragma: no cover
        return False


async def tokens_used_today() -> int:
    """当日已消耗 Token（用于费用保护），按 UTC 自然日统计。"""
    today = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    async with SessionLocal() as session:
        result = await session.execute(
            select(func.coalesce(func.sum(ApiUsage.total_tokens), 0)).where(
                ApiUsage.created_at >= today
            )
        )
        return int(result.scalar_one() or 0)


def database_path() -> Path:
    return _db_file
