"""Alembic 环境。URL 优先从环境变量读（JONEX_ANYTHING_DATABASE_URL），回落到 Settings。"""

from __future__ import annotations

import asyncio
import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import async_engine_from_config

from jonex_anything.infra.settings import get_settings
from jonex_anything.storage.models import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)


def _database_url() -> str:
    """迁移只需 DB URL，不应被 Settings 的 api_key 强校验挡住。

    全新 clone / CI / 容器里没有 .env，此时 get_settings() 会因缺 API key 直接抛错，
    导致一条与鉴权无关的 `alembic upgrade head` 无法执行。
    """
    return os.environ.get("JONEX_ANYTHING_DATABASE_URL") or get_settings().database_url


# % 需要转义，否则 configparser 会做插值
config.set_main_option("sqlalchemy.url", _database_url().replace("%", "%%"))

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
