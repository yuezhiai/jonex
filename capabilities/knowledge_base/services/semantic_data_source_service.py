# -*- coding: utf-8 -*-
"""[jonex] 阶段一：semantic schema 的只读数据源登记。

发布后的 semantic 表必须能被现有 catalog 读取与 NL2SQL 使用，同时满足
「reader 只能读本 KB semantic schema」：

- 每个 KB 一个只读角色 `kb_sem_reader_<kb_hash8>`；
- 角色只有本 KB semantic schema 的 `USAGE` + `SELECT`；
- 数据源以该角色登记（`readonly_use_main=true`：主账号本身即只读），
  不把平台写账号交给 NL2SQL；
- schema / 角色 / 授权都幂等（重复发布只补授权，不轮换密码）。

⚠️ 生产环境 `DB_USERNAME` 需要 `CREATEROLE` 权限；无权限时发布直接失败
（fail-closed），不退回「用平台写账号跑用户 SQL」。
"""
from __future__ import annotations

import logging
import os
import re
import secrets
from typing import Optional

from sqlalchemy import text

from jonex_core.common.database import get_db_session
from jonex_core.common.tenant import require_tenant

from ..repository.data_source_repository import KnowledgeDataSourceRepository
from .data_source_service import DataSourceService
from .db_config import resolve_database_config

logger = logging.getLogger(__name__)

SEMANTIC_DATA_SOURCE_NAME = "语义发布库"
_IDENT_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")


def _quote_ident(name: str) -> str:
    if not _IDENT_RE.match(name or ""):
        raise ValueError(f"非法标识符: {name}")
    return f'"{name}"'


def _quote_literal(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _reader_role(schema: str) -> str:
    suffix = (schema or "").rsplit("_", 1)[-1] or "default"
    role = f"kb_sem_reader_{suffix}"
    if not _IDENT_RE.match(role):
        raise ValueError(f"非法 reader 角色名: {role}")
    return role


def _connection_config() -> dict:
    try:
        port = int(os.getenv("DB_PORT", "5432"))
    except ValueError:
        port = 5432
    return {
        "engine": "postgres",
        "host": os.getenv("DB_HOST", "postgres"),
        "port": port,
        "database": os.getenv("DB_NAME", "jonex"),
    }


async def ensure_semantic_data_source(
    tenant_id: str,
    knowledge_base_id: str,
    schema: str,
    *,
    space_id: str = "",
) -> dict:
    """确保 semantic schema + reader 角色 + KB 数据源存在；返回登记信息。"""
    tenant_id = require_tenant(tenant_id)
    role = _reader_role(schema)
    schema_q = _quote_ident(schema)
    role_q = _quote_ident(role)

    async with get_db_session() as session:
        sources = await KnowledgeDataSourceRepository(session).list_by_kb(
            tenant_id, knowledge_base_id,
        )
        existing = next(
            (
                source for source in sources
                if str(getattr(source, "access_type", "")) == "database"
                and (source.config_json or {}).get("semantic_store") is True
            ),
            None,
        )
        existing_config = dict(existing.config_json or {}) if existing else {}
        existing_id = existing.id if existing else ""

    password = ""
    if existing_config:
        resolved = resolve_database_config(existing_config)
        password = str(resolved.get("password") or "")
        if not password:
            password = secrets.token_urlsafe(24)
    else:
        password = secrets.token_urlsafe(24)

    # schema + role + 授权（幂等；失败向上抛，由发布流程失败处理）
    async with get_db_session() as session:
        await session.execute(text(f"CREATE SCHEMA IF NOT EXISTS {schema_q}"))
        role_exists = (
            await session.execute(
                text("SELECT 1 FROM pg_roles WHERE rolname = :role"),
                {"role": role},
            )
        ).scalar()
        if role_exists:
            await session.execute(text(
                f"ALTER ROLE {role_q} LOGIN PASSWORD {_quote_literal(password)}"
            ))
        else:
            await session.execute(text(
                f"CREATE ROLE {role_q} LOGIN PASSWORD {_quote_literal(password)}"
            ))
        await session.execute(text(
            f"GRANT USAGE ON SCHEMA {schema_q} TO {role_q}"
        ))
        await session.execute(text(
            f"GRANT SELECT ON ALL TABLES IN SCHEMA {schema_q} TO {role_q}"
        ))
        # 未来由本服务（当前 DB 用户）在该 schema 建的表，自动给 reader SELECT
        await session.execute(text(
            f"ALTER DEFAULT PRIVILEGES IN SCHEMA {schema_q} "
            f"GRANT SELECT ON TABLES TO {role_q}"
        ))

    if existing_id:
        data_source_id = existing_id
    else:
        conn = _connection_config()
        created = await DataSourceService().create_source(tenant_id, {
            "knowledge_base_id": knowledge_base_id,
            "access_type": "database",
            "name": SEMANTIC_DATA_SOURCE_NAME,
            "config_json": {
                **conn,
                "user": role,
                "password": password,
                "schemas": [schema],
                "semantic_store": True,
                # 主账号就是只读 reader；NL2SQL 直接用它，fail-closed。
                "readonly_use_main": True,
            },
        })
        data_source_id = created["id"]
        logger.info(
            "semantic data source created: kb=%s ds=%s schema=%s role=%s",
            knowledge_base_id, data_source_id, schema, role,
        )
    return {
        "data_source_id": data_source_id,
        "role": role,
        "schema": schema,
    }


__all__ = [
    "SEMANTIC_DATA_SOURCE_NAME",
    "ensure_semantic_data_source",
]
