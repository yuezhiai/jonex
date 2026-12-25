"""开放 API 异步任务凭据（``ecosystem_management.open_api_operations``）的 KB 侧仓储。

⚠️ **为什么用 Core Table 而不是 ORM 模型**：知识库镜像不包含
``capabilities/business_domain``（见 ``deploy/docker/capability.Dockerfile`` 与
``evolution/audit.py`` 的同类说明），而生态管理能力侧已经有一个同表的 ORM 模型。
如果再声明一个同名的 declarative 映射，**同一个进程里同时 import 两边**
（测试套件就是这种进程）会撞 SQLAlchemy 的「表已定义」错误。这里用独立的
``MetaData`` + Core ``Table``，不注册进全局 ``Base.metadata``，两边可以共存。

表本身由 ``deploy/postgres/migrations/013_ecosystem_management.sql`` 创建，两个能力
共享同一个数据库、不同 schema。列名与生态管理能力模型必须保持一致；守卫见
``tests/unit/test_open_api_operation.py`` 的列集断言。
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
    Text,
    delete,
    insert,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from jonex_core.common.exceptions import InvalidParameterError
from jonex_core.common.open_api_operation import (
    STATUSES as OP_STATUSES,
    STATUS_CANCELLED as OP_STATUS_CANCELLED,
    STATUS_FAILED as OP_STATUS_FAILED,
    STATUS_PENDING as OP_STATUS_PENDING,
    STATUS_RUNNING as OP_STATUS_RUNNING,
    STATUS_SUCCEEDED as OP_STATUS_SUCCEEDED,
    TERMINAL_STATUSES as OP_TERMINAL_STATUSES,
)
from jonex_core.common.tenant import require_tenant

_open_api_metadata = MetaData(schema="ecosystem_management")

open_api_operations = Table(
    "open_api_operations",
    _open_api_metadata,
    Column("operation_id", String(64), primary_key=True),
    Column("tenant_id", String(64), nullable=False),
    Column("service_id", String(64), nullable=True),
    Column("key_id", String(64), nullable=False),
    Column("idempotency_key", String(128), nullable=True),
    Column("request_hash", String(64), nullable=True),
    Column("status", String(16), nullable=False),
    Column("progress", Integer, nullable=False),
    Column("result_json", JSONB, nullable=True),
    Column("error_code", String(64), nullable=True),
    Column("error_message", Text, nullable=True),
    Column("internal_task_id", String(64), nullable=True),
    Column("document_id", String(64), nullable=True),
    Column("created_at", TIMESTAMP(timezone=True), nullable=False),
    Column("updated_at", TIMESTAMP(timezone=True), nullable=False),
    Column("finished_at", TIMESTAMP(timezone=True), nullable=True),
    Column("expires_at", TIMESTAMP(timezone=True), nullable=True),
    Column("action", String(64), nullable=True),
    Column("required_permission", String(128), nullable=True),
    Column("target_type", String(32), nullable=True),
    Column("target_id", String(64), nullable=True),
    Column("space_id", String(64), nullable=True),
    Column("state_version", Integer, nullable=False, server_default="0"),
)


@dataclass
class OpenApiOperation:
    """一行 operation 的只读快照（Core Row → dataclass，避免 ORM 冲突）。"""

    STATUS_PENDING = OP_STATUS_PENDING
    STATUS_RUNNING = OP_STATUS_RUNNING
    STATUS_SUCCEEDED = OP_STATUS_SUCCEEDED
    STATUS_FAILED = OP_STATUS_FAILED
    STATUS_CANCELLED = OP_STATUS_CANCELLED
    STATUSES = OP_STATUSES
    TERMINAL_STATUSES = OP_TERMINAL_STATUSES

    operation_id: str
    tenant_id: str
    service_id: Optional[str]
    key_id: str
    status: str
    progress: int
    created_at: datetime
    updated_at: datetime
    idempotency_key: Optional[str] = None
    request_hash: Optional[str] = None
    result_json: Optional[dict[str, Any]] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    internal_task_id: Optional[str] = None
    document_id: Optional[str] = None
    finished_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    action: Optional[str] = None
    required_permission: Optional[str] = None
    target_type: Optional[str] = None
    target_id: Optional[str] = None
    space_id: Optional[str] = None
    state_version: int = 0


def _record(row: Any) -> OpenApiOperation:
    values = dict(row)
    return OpenApiOperation(**values)


class OpenApiOperationRepository:
    """operation 读写。所有写操作后 ``flush()``，事务边界由 service 持有。"""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def get(
        self, operation_id: str, tenant_id: str
    ) -> Optional[OpenApiOperation]:
        """按 ``operation_id`` 查询并校验租户归属；跨租户返回 ``None``。"""
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(open_api_operations).where(
                open_api_operations.c.operation_id == operation_id,
                open_api_operations.c.tenant_id == tenant_id,
            )
        )
        row = result.mappings().first()
        return _record(row) if row is not None else None

    async def get_by_idempotency_key(
        self, tenant_id: str, idempotency_key: str
    ) -> Optional[OpenApiOperation]:
        """按 ``(tenant_id, idempotency_key)`` 查询（库上有部分唯一索引）。"""
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(open_api_operations).where(
                open_api_operations.c.tenant_id == tenant_id,
                open_api_operations.c.idempotency_key == idempotency_key,
            )
        )
        row = result.mappings().first()
        return _record(row) if row is not None else None

    async def create(self, **values) -> OpenApiOperation:
        now = datetime.now(timezone.utc)
        values.setdefault("created_at", now)
        values.setdefault("updated_at", now)
        values.setdefault("status", OpenApiOperation.STATUS_PENDING)
        values.setdefault("progress", 0)
        values.setdefault("state_version", 0)
        result = await self.session.execute(
            insert(open_api_operations).values(**values).returning(
                *open_api_operations.c
            )
        )
        await self.session.flush()
        row = result.mappings().first()
        return _record(row)

    async def update_status(
        self,
        operation_id: str,
        status: str,
        *,
        progress: int | None = None,
        result_json: dict | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        internal_task_id: str | None = None,
        document_id: str | None = None,
        finished_at: datetime | None = None,
        expected_version: int | None = None,
    ) -> bool:
        """推进状态与可选字段；终态不可覆盖，成功时 ``state_version`` +1。

        ``expected_version`` 可选：传入时要求当前版本严格相等（乐观并发控制），
        防止 worker / 清理任务并发覆盖。返回是否命中并更新了行。
        """
        if status not in OP_STATUSES:
            raise InvalidParameterError(
                f"无效的任务状态: {status!r}，"
                f"必须为 {sorted(OP_STATUSES)} 之一"
            )
        values: dict = {
            "status": status,
            "updated_at": datetime.now(timezone.utc),
            "state_version": open_api_operations.c.state_version + 1,
        }
        for name, val in (
            ("progress", progress),
            ("result_json", result_json),
            ("error_code", error_code),
            ("error_message", error_message),
            ("internal_task_id", internal_task_id),
            ("document_id", document_id),
            ("finished_at", finished_at),
        ):
            if val is not None:
                values[name] = val
        conditions = [
            open_api_operations.c.operation_id == operation_id,
            open_api_operations.c.status.notin_(tuple(sorted(OP_TERMINAL_STATUSES))),
        ]
        if expected_version is not None:
            conditions.append(
                open_api_operations.c.state_version == expected_version
            )
        result = await self.session.execute(
            update(open_api_operations).where(*conditions).values(**values)
        )
        await self.session.flush()
        return result.rowcount > 0

    async def clear_idempotency_key(self, operation_id: str) -> bool:
        """释放幂等键（超过 24 小时重放窗口后允许同键新载荷）。

        只清 ``idempotency_key``，operation 本身与结果保留到 ``expires_at``。
        """
        result = await self.session.execute(
            update(open_api_operations)
            .where(open_api_operations.c.operation_id == operation_id)
            .values(
                idempotency_key=None,
                updated_at=datetime.now(timezone.utc),
            )
        )
        await self.session.flush()
        return result.rowcount > 0

    async def delete_expired(self, before: datetime) -> int:
        """物理删除 ``expires_at < before`` 的过期凭据；返回删除行数。"""
        result = await self.session.execute(
            delete(open_api_operations).where(
                open_api_operations.c.expires_at < before,
            )
        )
        await self.session.flush()
        return result.rowcount


__all__ = [
    "OpenApiOperation",
    "OpenApiOperationRepository",
    "open_api_operations",
]
