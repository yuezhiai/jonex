"""开放 API 与 API Key 仓储。

与 ``mcp_key_repository.py`` 同构：

* ``OpenApiKeyRepository``          — 继承 ``BaseRepository``（有 tenant_id / is_deleted）
* ``OpenApiServiceGrantRepository`` — 无父类（关联表，无 tenant_id、无软删除）
* ``OpenApiKbGrantRepository``      — 无父类（同上）
* ``OpenApiOperationRepository``    — 无父类（主键是 ``operation_id``，不是 ``id``）

约定：所有写操作后 ``flush()``，事务边界由 service 层持有。
"""

from datetime import datetime, timezone
from typing import Iterable, Optional

from sqlalchemy import delete, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from capabilities.platform.models.open_api_key import (
    OpenApiKbGrant,
    OpenApiKey,
    OpenApiOperation,
    OpenApiServiceGrant,
)
from capabilities.platform.repository.base import BaseRepository
from jonex_core.common.exceptions import InvalidParameterError
from jonex_core.common.tenant import require_tenant

_PERMISSION_LEVELS = frozenset({"call", "view"})


class OpenApiKeyRepository(BaseRepository[OpenApiKey]):
    model = OpenApiKey

    async def list_by_tenant(
        self,
        tenant_id: str,
        *,
        space_ids: Optional[set[str]],
        created_by: str | None = None,
    ) -> list[OpenApiKey]:
        """返回租户下的 Key（含已撤销），按创建时间降序。

        不过滤 ``revoked_at``（撤销后仍需在管理列表可见），过滤 ``is_deleted == 0``。
        ``created_by`` 非空时只返回该创建者的 Key —— 供「只有查看权」的调用方
        收窄可见范围；范围判定在服务层，不接受客户端指定。

        ``space_ids`` 是**必填关键字**（无默认值，漏传直接 ``TypeError``）：领域空间
        隔离要求「看得见哪个空间才看得见哪个空间的 Key」，把过滤写成必填参数是让
        「忘记传」在开发期立刻炸掉，而不是静默退化成「返回全租户 Key」。
        - ``None``：不过滤空间（仅租户管理员、内部链路、dev 测试 token 可达）；
        - 空集：调用方没有任何可见空间 → 直接返回空列表（不拼 ``IN ()``）。
        """
        tenant_id = require_tenant(tenant_id)
        if space_ids is not None and not space_ids:
            return []
        conditions = [
            OpenApiKey.tenant_id == tenant_id,
            OpenApiKey.is_deleted == 0,
        ]
        if space_ids is not None:
            conditions.append(OpenApiKey.space_id.in_(space_ids))
        if created_by is not None:
            conditions.append(OpenApiKey.created_by == created_by)
        result = await self.session.execute(
            select(OpenApiKey)
            .where(*conditions)
            .order_by(OpenApiKey.created_at.desc())
        )
        return list(result.scalars().all())

    async def get_by_key_hash(self, key_hash: str) -> Optional[OpenApiKey]:
        """按哈希单点查询（Sidecar 自省链路）。

        ⚠️ 不过滤 tenant_id —— 自省时正是要**从 Key 反推租户**。
        调用方必须自己按 ``_derive_status`` 与 ``is_deleted`` 判定可用性；
        本方法只负责「按唯一索引命中一行」。
        """
        result = await self.session.execute(
            select(OpenApiKey).where(OpenApiKey.key_hash == key_hash)
        )
        return result.scalar_one_or_none()

    async def get_by_client_request_id(
        self, tenant_id: str, client_request_id: str
    ) -> Optional[OpenApiKey]:
        """创建幂等预查：同 (tenant_id, client_request_id) 已存在则返回，否则 None。

        不过滤 is_deleted / revoked_at —— 编号终身占用，与唯一索引语义一致。
        """
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(OpenApiKey).where(
                OpenApiKey.tenant_id == tenant_id,
                OpenApiKey.client_request_id == client_request_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_for_update(self, key_id: str, tenant_id: str) -> Optional[OpenApiKey]:
        """``SELECT ... FOR UPDATE`` 行锁查询，供状态迁移（启停/撤销）串行化。

        必须在活跃事务内调用。
        """
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(OpenApiKey)
            .where(OpenApiKey.id == key_id, OpenApiKey.tenant_id == tenant_id)
            .with_for_update()
        )
        return result.scalar_one_or_none()

    async def revoke(self, key_id: str, tenant_id: str, revoked_by: str | None = None) -> bool:
        """写 ``revoked_at`` + ``revoked_by``；返回是否命中行。

        幂等：对已撤销 Key 再次调用 SET 同值无副作用。
        时间用 Python datetime（async ORM 禁 func.now()）。
        """
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            update(OpenApiKey)
            .where(OpenApiKey.id == key_id, OpenApiKey.tenant_id == tenant_id)
            .values(revoked_at=datetime.now(timezone.utc), revoked_by=revoked_by)
        )
        await self.session.flush()
        return result.rowcount > 0

    async def touch_last_used(self, key_id: str, ip: str | None = None) -> None:
        """更新最近使用时间/ IP。

        只按 ``key_id`` 定位、不带租户条件——调用发生在自省之后，租户已由 Key 确定。
        """
        await self.session.execute(
            update(OpenApiKey)
            .where(OpenApiKey.id == key_id)
            .values(last_used_at=datetime.now(timezone.utc), last_used_ip=ip)
        )
        await self.session.flush()

    async def lock_tenant_quota(self, tenant_id: str) -> None:
        """按租户取事务级 advisory lock，串行化配额的「计数 + 插入」。

        不加锁的话，两个并发创建会同时读到 99、各插入一把，上限被突破。
        锁随事务结束自动释放，不跨请求持有。
        """
        tenant_id = require_tenant(tenant_id)
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
            {"lock_key": f"open_api_keys:{tenant_id}"},
        )

    async def count_quota_usage(self, tenant_id: str) -> int:
        """计入配额的 Key 数：未软删 + 未撤销 + 未过期。

        **停用仍然占用配额** —— 停用可逆，若不计入，租户可以「停用一批 → 再建
        一批 → 全部启用」绕过上限。只有不可逆的撤销、到期的失效、软删才释放名额。
        """
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(func.count(OpenApiKey.id)).where(
                OpenApiKey.tenant_id == tenant_id,
                OpenApiKey.is_deleted == 0,
                OpenApiKey.revoked_at.is_(None),
                or_(
                    OpenApiKey.expires_at.is_(None),
                    OpenApiKey.expires_at > datetime.now(timezone.utc),
                ),
            )
        )
        return int(result.scalar() or 0)

    async def count_active_by_service(self, tenant_id: str, service_id: str) -> int:
        """统计当前仍可用的开放 API Key 数量（按服务授权维度）。

        可用 = 未软删 + 未撤销 + 未停用 + 未过期。已撤销 / 停用的 Key 留在管理
        列表是为了审计与重建，但不代表还有调用方在跑，不能计入这个数量。
        """
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(func.count(OpenApiKey.id))
            .join(
                OpenApiServiceGrant,
                OpenApiServiceGrant.api_key_id == OpenApiKey.id,
            )
            .where(
                OpenApiServiceGrant.service_id == service_id,
                OpenApiKey.tenant_id == tenant_id,
                OpenApiKey.is_deleted == 0,
                OpenApiKey.revoked_at.is_(None),
                OpenApiKey.disabled_at.is_(None),
                or_(
                    OpenApiKey.expires_at.is_(None),
                    OpenApiKey.expires_at > datetime.now(timezone.utc),
                ),
            )
        )
        return int(result.scalar() or 0)

    async def list_by_creator(self, tenant_id: str, created_by: str) -> list[OpenApiKey]:
        """列出某操作者创建的 Key（操作者降权后标记「待复核」用）。"""
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(OpenApiKey).where(
                OpenApiKey.tenant_id == tenant_id,
                OpenApiKey.created_by == created_by,
                OpenApiKey.is_deleted == 0,
            )
        )
        return list(result.scalars().all())

    async def mark_creator_keys_needs_review(
        self, tenant_id: str, created_by: str
    ) -> int:
        """把某操作者创建的全部 Key 标记为待复核；返回命中行数。

        只改 ``review_status``，不动授权与生命周期状态。已撤销 / 已停用的 Key
        一并标记——管理员复核时可以顺手处理，不必逐条回查创建者。
        """
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            update(OpenApiKey)
            .where(
                OpenApiKey.tenant_id == tenant_id,
                OpenApiKey.created_by == created_by,
                OpenApiKey.is_deleted == 0,
                OpenApiKey.review_status != "needs_review",
            )
            .values(review_status="needs_review")
        )
        await self.session.flush()
        return result.rowcount

    async def set_review_status(
        self, key_id: str, tenant_id: str, review_status: str
    ) -> bool:
        """写入复核状态；返回是否命中行。"""
        if review_status not in ("normal", "needs_review"):
            raise InvalidParameterError(
                f"无效的复核状态: {review_status!r}，必须为 normal / needs_review"
            )
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            update(OpenApiKey)
            .where(OpenApiKey.id == key_id, OpenApiKey.tenant_id == tenant_id)
            .values(review_status=review_status)
        )
        await self.session.flush()
        return result.rowcount > 0


class OpenApiServiceGrantRepository:
    """Key ↔ 服务授权仓储（联合主键 ``(api_key_id, service_id)``）。"""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_grants(self, key_id: str) -> list[tuple[str, str]]:
        """返回全部 ``(service_id, permission_level)`` 对（不过滤服务软删状态）。"""
        result = await self.session.execute(
            select(
                OpenApiServiceGrant.service_id,
                OpenApiServiceGrant.permission_level,
            ).where(OpenApiServiceGrant.api_key_id == key_id)
        )
        return [(row[0], row[1]) for row in result.all()]

    async def get_grants_batch(
        self, key_ids: list[str]
    ) -> dict[str, list[tuple[str, str]]]:
        """批量查询多个 Key 的 ``(service_id, permission_level)``，一次 SQL 避免 N+1。

        保证每个入参 key 都有键（无授权 → 空列表）。
        """
        mapping: dict[str, list[tuple[str, str]]] = {k: [] for k in key_ids}
        if not key_ids:
            return mapping
        result = await self.session.execute(
            select(
                OpenApiServiceGrant.api_key_id,
                OpenApiServiceGrant.service_id,
                OpenApiServiceGrant.permission_level,
            ).where(OpenApiServiceGrant.api_key_id.in_(key_ids))
        )
        for row in result.all():
            mapping.setdefault(row[0], []).append((row[1], row[2]))
        return mapping

    async def get_permission_level(self, key_id: str, service_id: str) -> str | None:
        """查询单条服务授权的权限等级；None 表示未授权。"""
        result = await self.session.execute(
            select(OpenApiServiceGrant.permission_level).where(
                OpenApiServiceGrant.api_key_id == key_id,
                OpenApiServiceGrant.service_id == service_id,
            )
        )
        row = result.first()
        return row[0] if row else None

    async def get_key_ids(self, service_id: str) -> list[str]:
        """按服务反查关联的 api_key_id 列表（服务详情聚合计数用）。"""
        result = await self.session.execute(
            select(OpenApiServiceGrant.api_key_id).where(
                OpenApiServiceGrant.service_id == service_id
            )
        )
        return [row[0] for row in result.all()]

    async def set_grants(self, key_id: str, grants: Iterable[tuple[str, str]]) -> None:
        """全量替换该 Key 的服务授权：先删旧 → 再写新。在事务内调用。"""
        await self.session.execute(
            delete(OpenApiServiceGrant).where(OpenApiServiceGrant.api_key_id == key_id)
        )
        for service_id, permission_level in grants:
            self._validate_level(permission_level)
            self.session.add(
                OpenApiServiceGrant(
                    api_key_id=key_id,
                    service_id=service_id,
                    permission_level=permission_level,
                )
            )
        await self.session.flush()

    async def upsert_grant(
        self, key_id: str, service_id: str, permission_level: str = "call"
    ) -> None:
        """新增或更新单条服务授权。"""
        self._validate_level(permission_level)
        stmt = (
            pg_insert(OpenApiServiceGrant)
            .values(
                api_key_id=key_id,
                service_id=service_id,
                permission_level=permission_level,
            )
            .on_conflict_do_update(
                index_elements=["api_key_id", "service_id"],
                set_={"permission_level": permission_level},
            )
        )
        await self.session.execute(stmt)
        await self.session.flush()

    async def remove_grant(self, key_id: str, service_id: str) -> bool:
        """删除单条服务授权；返回是否命中行。

        知识库授权（按服务维度）由调用方在同一事务内一并清理。
        """
        result = await self.session.execute(
            delete(OpenApiServiceGrant).where(
                OpenApiServiceGrant.api_key_id == key_id,
                OpenApiServiceGrant.service_id == service_id,
            )
        )
        await self.session.flush()
        return result.rowcount > 0

    @staticmethod
    def _validate_level(permission_level: str) -> None:
        if permission_level not in _PERMISSION_LEVELS:
            raise InvalidParameterError(
                f"无效的权限级别: {permission_level!r}，"
                f"必须为 {sorted(_PERMISSION_LEVELS)} 之一"
            )


class OpenApiKbGrantRepository:
    """Key ↔ 服务 ↔ 知识库授权仓储（联合主键三元组）。"""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_grants(
        self, key_id: str, service_id: str | None = None
    ) -> list[tuple[str, str, int]]:
        """返回 ``(service_id, knowledge_base_id, can_write)`` 列表，可按服务过滤。"""
        stmt = select(
            OpenApiKbGrant.service_id,
            OpenApiKbGrant.knowledge_base_id,
            OpenApiKbGrant.can_write,
        ).where(OpenApiKbGrant.api_key_id == key_id)
        if service_id is not None:
            stmt = stmt.where(OpenApiKbGrant.service_id == service_id)
        result = await self.session.execute(stmt)
        return [(row[0], row[1], row[2]) for row in result.all()]

    async def get_grants_batch(
        self, key_ids: list[str]
    ) -> dict[str, list[tuple[str, str, int]]]:
        """批量查询多个 Key 的 ``(service_id, knowledge_base_id, can_write)``。"""
        mapping: dict[str, list[tuple[str, str, int]]] = {k: [] for k in key_ids}
        if not key_ids:
            return mapping
        result = await self.session.execute(
            select(
                OpenApiKbGrant.api_key_id,
                OpenApiKbGrant.service_id,
                OpenApiKbGrant.knowledge_base_id,
                OpenApiKbGrant.can_write,
            ).where(OpenApiKbGrant.api_key_id.in_(key_ids))
        )
        for row in result.all():
            mapping.setdefault(row[0], []).append((row[1], row[2], row[3]))
        return mapping

    async def get_writable_kb_ids(self, key_id: str, service_id: str) -> list[str]:
        """某 Key 在指定服务下**可写**的知识库 ID 列表。"""
        result = await self.session.execute(
            select(OpenApiKbGrant.knowledge_base_id).where(
                OpenApiKbGrant.api_key_id == key_id,
                OpenApiKbGrant.service_id == service_id,
                OpenApiKbGrant.can_write == 1,
            )
        )
        return [row[0] for row in result.all()]

    async def get_key_ids(self, knowledge_base_id: str) -> list[str]:
        """按知识库反查关联的 api_key_id 列表（服务详情聚合计数用）。"""
        result = await self.session.execute(
            select(OpenApiKbGrant.api_key_id).where(
                OpenApiKbGrant.knowledge_base_id == knowledge_base_id
            )
        )
        return [row[0] for row in result.all()]

    async def set_grants(
        self, key_id: str, service_id: str, grants: Iterable[tuple[str, int]]
    ) -> None:
        """全量替换某 Key 在**指定服务下**的知识库授权。

        ``grants`` 为 ``(knowledge_base_id, can_write)`` 对；其它服务的授权不受影响。
        """
        await self.session.execute(
            delete(OpenApiKbGrant).where(
                OpenApiKbGrant.api_key_id == key_id,
                OpenApiKbGrant.service_id == service_id,
            )
        )
        for knowledge_base_id, can_write in grants:
            self.session.add(
                OpenApiKbGrant(
                    api_key_id=key_id,
                    service_id=service_id,
                    knowledge_base_id=knowledge_base_id,
                    can_write=1 if can_write else 0,
                )
            )
        await self.session.flush()

    async def upsert_grant(
        self, key_id: str, service_id: str, knowledge_base_id: str, can_write: int = 0
    ) -> None:
        """新增或更新单条知识库授权。"""
        stmt = (
            pg_insert(OpenApiKbGrant)
            .values(
                api_key_id=key_id,
                service_id=service_id,
                knowledge_base_id=knowledge_base_id,
                can_write=1 if can_write else 0,
            )
            .on_conflict_do_update(
                index_elements=["api_key_id", "service_id", "knowledge_base_id"],
                set_={"can_write": 1 if can_write else 0},
            )
        )
        await self.session.execute(stmt)
        await self.session.flush()

    async def remove_grant(self, key_id: str, service_id: str, knowledge_base_id: str) -> bool:
        """删除单条知识库授权；返回是否命中行。"""
        result = await self.session.execute(
            delete(OpenApiKbGrant).where(
                OpenApiKbGrant.api_key_id == key_id,
                OpenApiKbGrant.service_id == service_id,
                OpenApiKbGrant.knowledge_base_id == knowledge_base_id,
            )
        )
        await self.session.flush()
        return result.rowcount > 0

    async def remove_service_grants(self, key_id: str, service_id: str) -> int:
        """按服务维度删除该 Key 的全部知识库授权（取消服务授权时级联清理）。"""
        result = await self.session.execute(
            delete(OpenApiKbGrant).where(
                OpenApiKbGrant.api_key_id == key_id,
                OpenApiKbGrant.service_id == service_id,
            )
        )
        await self.session.flush()
        return result.rowcount


class OpenApiOperationRepository:
    """对外异步任务凭据仓储（主键 ``operation_id``，无软删除）。"""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_by_operation_id(
        self, operation_id: str, tenant_id: str | None = None
    ) -> Optional[OpenApiOperation]:
        """按 ``operation_id`` 查询；传 ``tenant_id`` 时同时校验归属。

        跨租户查询返回 None（对外统一 ``RESOURCE_NOT_FOUND``，不泄露存在性）。
        """
        conditions = [OpenApiOperation.operation_id == operation_id]
        if tenant_id is not None:
            conditions.append(OpenApiOperation.tenant_id == require_tenant(tenant_id))
        result = await self.session.execute(select(OpenApiOperation).where(*conditions))
        return result.scalar_one_or_none()

    async def get_by_idempotency_key(
        self, tenant_id: str, idempotency_key: str
    ) -> Optional[OpenApiOperation]:
        """按幂等键查询（同租户内唯一）。"""
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(OpenApiOperation).where(
                OpenApiOperation.tenant_id == tenant_id,
                OpenApiOperation.idempotency_key == idempotency_key,
            )
        )
        return result.scalar_one_or_none()

    async def create(self, **values) -> OpenApiOperation:
        """新建任务凭据行。``status`` 未给时默认 ``pending``。"""
        obj = OpenApiOperation(**values)
        self.session.add(obj)
        await self.session.flush()
        return obj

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
    ) -> bool:
        """更新任务状态与可选字段；只写显式传入的字段。返回是否命中行。"""
        if status not in OpenApiOperation.STATUSES:
            raise InvalidParameterError(
                f"无效的任务状态: {status!r}，"
                f"必须为 {sorted(OpenApiOperation.STATUSES)} 之一"
            )
        values: dict = {"status": status, "updated_at": datetime.now(timezone.utc)}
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
        result = await self.session.execute(
            update(OpenApiOperation)
            .where(OpenApiOperation.operation_id == operation_id)
            .values(**values)
        )
        await self.session.flush()
        return result.rowcount > 0

    async def delete_expired(self, before: datetime) -> int:
        """物理删除 ``expires_at < before`` 的过期任务凭据；返回删除行数（保留期清理）。"""
        result = await self.session.execute(
            delete(OpenApiOperation).where(OpenApiOperation.expires_at < before)
        )
        await self.session.flush()
        return result.rowcount
