"""异步引擎与会话工厂。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from jonex_anything.infra.settings import get_settings


class Base(DeclarativeBase):
    pass


_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        _engine = create_async_engine(get_settings().database_url, pool_pre_ping=True)
    return _engine


def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    global _sessionmaker
    if _sessionmaker is None:
        _sessionmaker = async_sessionmaker(
            get_engine(), expire_on_commit=False, class_=AsyncSession
        )
    return _sessionmaker


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """事务边界：正常退出 COMMIT，异常 ROLLBACK。

    必须带 `@asynccontextmanager`：裸 async generator **不支持** async CM 协议
    （`TypeError: 'async_generator' object does not support the asynchronous
    context manager protocol`），而两个路由都写作 `async with session_scope()`。
    装饰器不改变事务语义，只是把生成器包成 async CM。
    """
    async with get_sessionmaker()() as session:
        async with session.begin():
            yield session


@asynccontextmanager
async def delivery_read_scope() -> AsyncIterator[AsyncSession]:
    """交付面专用读事务：**显式 REPEATABLE READ**（design §4.2）。

    引擎其余路径是 PG 默认 READ COMMITTED，不变量 2 只保证**写**替换原子 ——
    交付面的多条 SELECT（任务行 / 投影聚合 / chunk+span / 计数）必须在同一快照上读，
    否则并发替换会让一次交付混出两个版本。

    ⚠ 只交付读走这条路；**不要**改 `get_engine()` 的全局隔离级别（会波及写路径）。
    ⚠ `SET TRANSACTION` 必须是本事务的第一条语句：`session_scope` 的
    `session.begin()` 是惰性的（首条语句才发 BEGIN），紧随其后执行是合法的。
    """
    async with session_scope() as session:
        await session.execute(sa_text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        yield session
