"""开放任务模板、Key 绑定与开放 operation 仓储（Core Table，不注册全局 MetaData）。

模板表归属 ``task_center`` schema，绑定表与 operation 表归属 ``ecosystem_management``
schema（开放 API Key 数据随能力迁移）；跨 schema 不建外键，由应用层校验同租户
同空间。用独立 ``MetaData`` 避免与各能力 ORM 在同一进程里重复映射同名表。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from uuid import uuid4

from sqlalchemy import (
    Boolean,
    Column,
    Integer,
    MetaData,
    SmallInteger,
    String,
    TIMESTAMP,
    Table,
    Text,
    delete,
    insert,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from jonex_core.common.exceptions import ResourceAlreadyExistsError, ResourceNotFoundError
from jonex_core.common.open_api_operation import (
    STATUS_FAILED as OP_FAILED,
    STATUS_PENDING as OP_PENDING,
    TERMINAL_STATUSES as OP_TERMINAL_STATUSES,
)
from jonex_core.common.tenant import require_tenant

_task_meta = MetaData(schema="task_center")
ecosystem_meta = MetaData(schema="ecosystem_management")

open_task_templates = Table(
    "open_task_templates",
    _task_meta,
    Column("template_id", String(64), primary_key=True),
    Column("tenant_id", String(64), nullable=False),
    Column("space_id", String(64), nullable=False),
    Column("name", String(255), nullable=False),
    Column("description", String(1024), nullable=True),
    Column("definition_id", String(64), nullable=False),
    Column("definition_version_no", Integer, nullable=False),
    Column("definition_config", JSONB, nullable=False),
    Column("resource_manifest", JSONB, nullable=False),
    Column("input_schema", JSONB, nullable=True),
    Column("output_redaction_rules", JSONB, nullable=True),
    Column("enabled", Boolean, nullable=False, server_default="true"),
    Column("version", Integer, nullable=False, server_default="1"),
    Column("created_by", String(128), nullable=True),
    Column("updated_by", String(128), nullable=True),
    Column("created_at", TIMESTAMP(timezone=True), nullable=False),
    Column("updated_at", TIMESTAMP(timezone=True), nullable=False),
    Column("is_deleted", SmallInteger, nullable=False, server_default="0"),
)

open_api_key_task_bindings = Table(
    "open_api_key_task_bindings",
    ecosystem_meta,
    Column("key_id", String(64), primary_key=True),
    Column("template_id", String(64), primary_key=True),
    Column("tenant_id", String(64), nullable=False),
    Column("space_id", String(64), nullable=False),
    Column("enabled", Boolean, nullable=False, server_default="true"),
    Column("allowed_actions", JSONB, nullable=False),
    Column("input_constraints", JSONB, nullable=True),
    Column("created_by", String(128), nullable=True),
    Column("updated_by", String(128), nullable=True),
    Column("created_at", TIMESTAMP(timezone=True), nullable=False),
    Column("updated_at", TIMESTAMP(timezone=True), nullable=False),
)

open_api_keys = Table(
    "open_api_keys",
    ecosystem_meta,
    Column("id", String(64), primary_key=True),
    Column("tenant_id", String(64), nullable=False),
    Column("space_id", String(64), nullable=False),
    Column("expires_at", TIMESTAMP(timezone=True), nullable=True),
    Column("disabled_at", TIMESTAMP(timezone=True), nullable=True),
    Column("revoked_at", TIMESTAMP(timezone=True), nullable=True),
    Column("is_deleted", Integer, nullable=False, server_default="0"),
)

open_api_tenant_super_keys = Table(
    "open_api_tenant_super_keys",
    ecosystem_meta,
    Column("id", String(64), primary_key=True),
    Column("tenant_id", String(64), nullable=False),
    Column("is_deleted", Integer, nullable=False, server_default="0"),
)

open_api_operations = Table(
    "open_api_operations",
    ecosystem_meta,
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


def _row_to_dict(row: Any) -> dict[str, Any]:
    return dict(row)


@dataclass
class OpenTaskTemplate:
    template_id: str
    tenant_id: str
    space_id: str
    name: str
    description: Optional[str]
    definition_id: str
    definition_version_no: int
    definition_config: dict[str, Any]
    resource_manifest: dict[str, Any]
    input_schema: Optional[dict[str, Any]]
    output_redaction_rules: Optional[dict[str, Any]]
    enabled: bool
    version: int
    created_by: Optional[str]
    updated_by: Optional[str]
    created_at: datetime
    updated_at: datetime
    is_deleted: int = 0

    @classmethod
    def from_row(cls, row: Any) -> "OpenTaskTemplate":
        values = _row_to_dict(row)
        return cls(**values)

    def to_dict(self) -> dict[str, Any]:
        return {
            "template_id": self.template_id,
            "tenant_id": self.tenant_id,
            "space_id": self.space_id,
            "name": self.name,
            "description": self.description,
            "definition_id": self.definition_id,
            "definition_version_no": self.definition_version_no,
            "resource_manifest": self.resource_manifest or {},
            "input_schema": self.input_schema,
            "output_redaction_rules": self.output_redaction_rules,
            "enabled": bool(self.enabled),
            "version": self.version,
            "created_by": self.created_by,
            "updated_by": self.updated_by,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass
class OpenTaskBinding:
    key_id: str
    template_id: str
    tenant_id: str
    space_id: str
    enabled: bool
    allowed_actions: list[str]
    input_constraints: Optional[dict[str, Any]]
    created_by: Optional[str]
    updated_by: Optional[str]
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_row(cls, row: Any) -> "OpenTaskBinding":
        return cls(**_row_to_dict(row))

    def to_dict(self) -> dict[str, Any]:
        return {
            "key_id": self.key_id,
            "template_id": self.template_id,
            "tenant_id": self.tenant_id,
            "space_id": self.space_id,
            "enabled": bool(self.enabled),
            "allowed_actions": list(self.allowed_actions or []),
            "input_constraints": self.input_constraints,
            "created_by": self.created_by,
            "updated_by": self.updated_by,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class OpenTaskTemplateRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def get(
        self, template_id: str, tenant_id: str
    ) -> Optional[OpenTaskTemplate]:
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(open_task_templates).where(
                open_task_templates.c.template_id == template_id,
                open_task_templates.c.tenant_id == tenant_id,
                open_task_templates.c.is_deleted == 0,
            )
        )
        row = result.mappings().first()
        return OpenTaskTemplate.from_row(row) if row else None

    async def list_by_space(
        self, tenant_id: str, space_id: str, *, enabled_only: bool = False
    ) -> list[OpenTaskTemplate]:
        tenant_id = require_tenant(tenant_id)
        conditions = [
            open_task_templates.c.tenant_id == tenant_id,
            open_task_templates.c.space_id == space_id,
            open_task_templates.c.is_deleted == 0,
        ]
        if enabled_only:
            conditions.append(open_task_templates.c.enabled.is_(True))
        result = await self.session.execute(
            select(open_task_templates)
            .where(*conditions)
            .order_by(open_task_templates.c.created_at.asc())
        )
        return [OpenTaskTemplate.from_row(row) for row in result.mappings().all()]

    async def create(self, **values: Any) -> OpenTaskTemplate:
        now = datetime.now(timezone.utc)
        values.setdefault("template_id", str(uuid4()))
        values.setdefault("enabled", True)
        values.setdefault("version", 1)
        values.setdefault("is_deleted", 0)
        values.setdefault("created_at", now)
        values.setdefault("updated_at", now)
        await self.session.execute(insert(open_task_templates).values(**values))
        await self.session.flush()
        return await self.get(values["template_id"], values["tenant_id"])

    async def update(
        self, template_id: str, tenant_id: str, **changes: Any
    ) -> OpenTaskTemplate:
        tenant_id = require_tenant(tenant_id)
        changes["updated_at"] = datetime.now(timezone.utc)
        await self.session.execute(
            update(open_task_templates)
            .where(
                open_task_templates.c.template_id == template_id,
                open_task_templates.c.tenant_id == tenant_id,
                open_task_templates.c.is_deleted == 0,
            )
            .values(**changes)
        )
        await self.session.flush()
        template = await self.get(template_id, tenant_id)
        if template is None:
            raise ResourceNotFoundError(message="开放任务模板不存在")
        return template


class OpenTaskBindingRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def get(self, key_id: str, template_id: str) -> Optional[OpenTaskBinding]:
        result = await self.session.execute(
            select(open_api_key_task_bindings).where(
                open_api_key_task_bindings.c.key_id == key_id,
                open_api_key_task_bindings.c.template_id == template_id,
            )
        )
        row = result.mappings().first()
        return OpenTaskBinding.from_row(row) if row else None

    async def list_by_key(
        self, tenant_id: str, key_id: str, *, enabled_only: bool = False
    ) -> list[OpenTaskBinding]:
        tenant_id = require_tenant(tenant_id)
        conditions = [
            open_api_key_task_bindings.c.tenant_id == tenant_id,
            open_api_key_task_bindings.c.key_id == key_id,
        ]
        if enabled_only:
            conditions.append(open_api_key_task_bindings.c.enabled.is_(True))
        result = await self.session.execute(
            select(open_api_key_task_bindings)
            .where(*conditions)
            .order_by(open_api_key_task_bindings.c.created_at.asc())
        )
        return [OpenTaskBinding.from_row(row) for row in result.mappings().all()]

    async def list_by_template(
        self, tenant_id: str, template_id: str, *, enabled_only: bool = False
    ) -> list[OpenTaskBinding]:
        """按模板反查绑定（租户隔离）；模板启用冲突校验使用。"""
        tenant_id = require_tenant(tenant_id)
        conditions = [
            open_api_key_task_bindings.c.tenant_id == tenant_id,
            open_api_key_task_bindings.c.template_id == template_id,
        ]
        if enabled_only:
            conditions.append(open_api_key_task_bindings.c.enabled.is_(True))
        result = await self.session.execute(
            select(open_api_key_task_bindings)
            .where(*conditions)
            .order_by(open_api_key_task_bindings.c.created_at.asc())
        )
        return [OpenTaskBinding.from_row(row) for row in result.mappings().all()]

    async def create(self, **values: Any) -> OpenTaskBinding:
        now = datetime.now(timezone.utc)
        values.setdefault("enabled", True)
        values.setdefault("allowed_actions", ["read", "execute", "stop", "retry"])
        values.setdefault("created_at", now)
        values.setdefault("updated_at", now)
        try:
            await self.session.execute(
                insert(open_api_key_task_bindings).values(**values)
            )
            await self.session.flush()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ResourceAlreadyExistsError(message="该 Key 已绑定此开放任务模板") from exc
        return await self.get(values["key_id"], values["template_id"])


class OpenTaskKeyRepository:
    """只读查询开放 API Key 的租户/空间归属（用于绑定校验）。"""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_active(
        self, tenant_id: str, key_id: str
    ) -> Optional[dict[str, Any]]:
        tenant_id = require_tenant(tenant_id)
        now = datetime.now(timezone.utc)
        result = await self.session.execute(
            select(open_api_keys).where(
                open_api_keys.c.id == key_id,
                open_api_keys.c.tenant_id == tenant_id,
                open_api_keys.c.is_deleted == 0,
                or_(
                    open_api_keys.c.expires_at.is_(None),
                    open_api_keys.c.expires_at > now,
                ),
            )
        )
        row = result.mappings().first()
        if row is None:
            return None
        data = dict(row)
        if data.get("is_deleted"):
            return None
        if data.get("revoked_at") or data.get("disabled_at"):
            return None
        expires_at = data.get("expires_at")
        if expires_at is not None:
            if isinstance(expires_at, datetime):
                # 库中可能存 naive 时间（无时区），统一按 UTC 解释；到期即不可用。
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=timezone.utc)
                if expires_at <= now:
                    return None
            elif isinstance(expires_at, str):
                try:
                    parsed = datetime.fromisoformat(
                        expires_at.replace("Z", "+00:00")
                    )
                except ValueError:
                    return None
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                if parsed <= now:
                    return None
        return data

    async def is_super_admin(self, tenant_id: str, key_id: str) -> bool:
        """按租户内 key_id 判定是否为租户超管 Key（只读，无跨能力 import）。"""
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(open_api_tenant_super_keys.c.id).where(
                open_api_tenant_super_keys.c.id == key_id,
                open_api_tenant_super_keys.c.tenant_id == tenant_id,
                open_api_tenant_super_keys.c.is_deleted == 0,
            )
        )
        return result.first() is not None


class OpenTaskOperationRepository:
    """开放任务在 ecosystem_management.open_api_operations 中登记的状态凭据。"""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def create(
        self,
        *,
        tenant_id: str,
        key_id: str,
        task_id: Optional[str],
        action: str,
        space_id: str,
        status: str = OP_PENDING,
        result_json: Optional[dict[str, Any]] = None,
        idempotency_key: Optional[str] = None,
        request_hash: Optional[str] = None,
        required_permission: str = "task.execute",
    ) -> str:
        tenant_id = require_tenant(tenant_id)
        operation_id = str(uuid4())
        now = datetime.now(timezone.utc)
        await self.session.execute(
            insert(open_api_operations).values(
                operation_id=operation_id,
                tenant_id=tenant_id,
                service_id=None,
                key_id=key_id,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
                status=status,
                progress=0,
                result_json=result_json,
                error_code=None,
                error_message=None,
                internal_task_id=task_id,
                document_id=None,
                created_at=now,
                updated_at=now,
                finished_at=None,
                expires_at=now + timedelta(days=30),
                action=action,
                required_permission=required_permission,
                target_type="task",
                target_id=task_id,
                space_id=space_id,
                state_version=0,
            )
        )
        await self.session.flush()
        return operation_id

    async def get_by_idempotency_key(
        self, tenant_id: str, idempotency_key: str
    ) -> Optional[dict[str, Any]]:
        """按 ``(tenant_id, idempotency_key)`` 查询已有 operation 行。"""
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(open_api_operations).where(
                open_api_operations.c.tenant_id == tenant_id,
                open_api_operations.c.idempotency_key == idempotency_key,
            )
        )
        row = result.mappings().first()
        return dict(row) if row is not None else None

    async def clear_idempotency_key(
        self, operation_id: str, tenant_id: str
    ) -> None:
        """释放超过 24h 重放窗口的幂等键（operation 行与结果保留）。"""
        tenant_id = require_tenant(tenant_id)
        await self.session.execute(
            update(open_api_operations)
            .where(
                open_api_operations.c.operation_id == operation_id,
                open_api_operations.c.tenant_id == tenant_id,
            )
            .values(
                idempotency_key=None,
                updated_at=datetime.now(timezone.utc),
            )
        )
        await self.session.flush()

    async def delete_pending(self, operation_id: str, tenant_id: str) -> None:
        """同步任务动作失败时清理尚未完成的 pending operation，避免占用幂等键。"""
        tenant_id = require_tenant(tenant_id)
        await self.session.execute(
            delete(open_api_operations).where(
                open_api_operations.c.operation_id == operation_id,
                open_api_operations.c.tenant_id == tenant_id,
            )
        )
        await self.session.flush()

    async def finalize(
        self,
        operation_id: str,
        tenant_id: str,
        *,
        task_id: str,
        status: str,
        result_json: Optional[dict[str, Any]],
    ) -> None:
        """任务动作完成后回填 operation 的任务 id、状态与结果。

        若动作同步收口到终态（如 stop 返回 stopped → cancelled），必须同步写
        ``progress=100`` 与 ``finished_at``：轮询出口会跳过已终态行的刷新，否则
        对外会一直显示 progress=0、finished_at=null（与终态契约不一致）。
        failed 终态同时补 ``error_code=UPSTREAM_ERROR``，保证错误投影稳定。
        """
        tenant_id = require_tenant(tenant_id)
        now = datetime.now(timezone.utc)
        values: dict[str, Any] = {
            "internal_task_id": task_id,
            "target_id": task_id,
            "status": status,
            "result_json": result_json,
            "updated_at": now,
        }
        if status in OP_TERMINAL_STATUSES:
            values["progress"] = 100
            values["finished_at"] = now
            if status == OP_FAILED:
                values["error_code"] = "UPSTREAM_ERROR"
        await self.session.execute(
            update(open_api_operations)
            .where(
                open_api_operations.c.operation_id == operation_id,
                open_api_operations.c.tenant_id == tenant_id,
            )
            .values(**values)
        )
        await self.session.flush()
