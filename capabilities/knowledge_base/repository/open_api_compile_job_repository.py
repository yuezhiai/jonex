"""开放 API 知识编译作业（CompileJob）的 KB 侧仓储。

使用独立 ``MetaData`` + Core ``Table``，不注册进全局 ORM ``Base.metadata``，
避免与 platform/其它能力同名表冲突（同 ``open_api_operation_repository``）。

表由 ``deploy/postgres/migrations/003_knowledge_base.sql`` 创建，存量库由
``deploy/postgres/update/20261216120000_open_api_compile_jobs.sql`` 升级。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import (
    Column,
    Integer,
    MetaData,
    String,
    TIMESTAMP,
    Table,
    insert,
    select,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession

from jonex_core.common.open_api_operation import (
    STATUSES as OP_STATUSES,
    STATUS_FAILED,
    STATUS_PENDING,
    STATUS_RUNNING,
    STATUS_SUCCEEDED,
    TERMINAL_STATUSES,
)
from jonex_core.common.tenant import require_tenant

_compile_job_metadata = MetaData(schema="knowledge_base")

open_api_compile_jobs = Table(
    "open_api_compile_jobs",
    _compile_job_metadata,
    Column("job_id", String(64), primary_key=True),
    Column("tenant_id", String(64), nullable=False),
    Column("space_id", String(64), nullable=True),
    Column("knowledge_base_id", String(64), nullable=False),
    Column("scope", String(16), nullable=False),
    Column("target_id", String(64), nullable=False),
    Column("engine", String(32), nullable=False),
    Column("status", String(16), nullable=False),
    Column("progress", Integer, nullable=False),
    Column("idempotency_key", String(128), nullable=True),
    Column("internal_task_id", String(64), nullable=True),
    Column("document_id", String(64), nullable=True),
    Column("error_code", String(64), nullable=True),
    Column("conflict_reason", String(128), nullable=True),
    Column("created_at", TIMESTAMP(timezone=True), nullable=False),
    Column("updated_at", TIMESTAMP(timezone=True), nullable=False),
    Column("finished_at", TIMESTAMP(timezone=True), nullable=True),
    Column("expires_at", TIMESTAMP(timezone=True), nullable=True),
)


@dataclass
class OpenApiCompileJob:
    """一行 CompileJob 的只读快照。"""

    STATUS_PENDING = STATUS_PENDING
    STATUS_RUNNING = STATUS_RUNNING
    STATUS_SUCCEEDED = STATUS_SUCCEEDED
    STATUS_FAILED = STATUS_FAILED
    STATUSES = OP_STATUSES
    TERMINAL_STATUSES = TERMINAL_STATUSES

    job_id: str
    tenant_id: str
    knowledge_base_id: str
    scope: str
    target_id: str
    engine: str
    status: str
    progress: int
    created_at: datetime
    updated_at: datetime
    space_id: Optional[str] = None
    idempotency_key: Optional[str] = None
    internal_task_id: Optional[str] = None
    document_id: Optional[str] = None
    error_code: Optional[str] = None
    conflict_reason: Optional[str] = None
    finished_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None


def _record(row: Any) -> OpenApiCompileJob:
    return OpenApiCompileJob(**dict(row))


class OpenApiCompileJobRepository:
    """CompileJob 读写。所有写操作后 ``flush()``，事务边界由 service 持有。"""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def get(self, job_id: str, tenant_id: str) -> Optional[OpenApiCompileJob]:
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(open_api_compile_jobs).where(
                open_api_compile_jobs.c.job_id == job_id,
                open_api_compile_jobs.c.tenant_id == tenant_id,
            )
        )
        row = result.mappings().first()
        return _record(row) if row is not None else None

    async def get_active(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        scope: str,
        target_id: str,
        engine: str,
    ) -> Optional[OpenApiCompileJob]:
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(open_api_compile_jobs).where(
                open_api_compile_jobs.c.tenant_id == tenant_id,
                open_api_compile_jobs.c.knowledge_base_id == knowledge_base_id,
                open_api_compile_jobs.c.scope == scope,
                open_api_compile_jobs.c.target_id == target_id,
                open_api_compile_jobs.c.engine == engine,
                open_api_compile_jobs.c.status.in_(tuple(sorted((STATUS_PENDING, STATUS_RUNNING)))),
            )
        )
        row = result.mappings().first()
        return _record(row) if row is not None else None

    async def create(self, **values) -> OpenApiCompileJob:
        now = datetime.now(timezone.utc)
        values.setdefault("created_at", now)
        values.setdefault("updated_at", now)
        values.setdefault("status", STATUS_PENDING)
        values.setdefault("progress", 0)
        result = await self.session.execute(
            insert(open_api_compile_jobs).values(**values).returning(
                *open_api_compile_jobs.c
            )
        )
        await self.session.flush()
        row = result.mappings().first()
        return _record(row)

    async def update_state(
        self,
        job_id: str,
        status: str,
        *,
        progress: Optional[int] = None,
        internal_task_id: Optional[str] = None,
        document_id: Optional[str] = None,
        error_code: Optional[str] = None,
        conflict_reason: Optional[str] = None,
        finished_at: Optional[datetime] = None,
    ) -> bool:
        """推进作业状态；终态不可覆盖。"""
        if status not in OP_STATUSES:
            raise ValueError(f"无效的编译作业状态: {status!r}")
        values: dict[str, Any] = {
            "status": status,
            "updated_at": datetime.now(timezone.utc),
        }
        for name, val in (
            ("progress", progress),
            ("internal_task_id", internal_task_id),
            ("document_id", document_id),
            ("error_code", error_code),
            ("conflict_reason", conflict_reason),
            ("finished_at", finished_at),
        ):
            if val is not None:
                values[name] = val
        result = await self.session.execute(
            update(open_api_compile_jobs)
            .where(
                open_api_compile_jobs.c.job_id == job_id,
                open_api_compile_jobs.c.status.notin_(tuple(sorted(TERMINAL_STATUSES))),
            )
            .values(**values)
        )
        await self.session.flush()
        return result.rowcount > 0


__all__ = [
    "OpenApiCompileJob",
    "OpenApiCompileJobRepository",
    "open_api_compile_jobs",
]
