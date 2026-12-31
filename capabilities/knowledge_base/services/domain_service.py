"""
知识库能力 — 领域服务管理
"""
from __future__ import annotations

import asyncio
import hashlib
import httpx
import logging
import uuid

from sqlalchemy import select

from jonex_core.common import get_db_session
from jonex_core.common.exceptions import (
    JonexException,
    ResourceConflictError,
    ServiceUnavailableError,
)
from jonex_core.common.i18n import translate
from jonex_core.common.tenant import require_tenant

from ..repository import (
    DomainServiceRepository,
    ServiceKnowledgeBaseRepository,
    ServiceApiKeyRepository,
)
from ..models.domain_service import (
    DomainService,
    ServiceKnowledgeBase,
    ServiceApiKey,
)
from .kb_type_service import DEFAULT_KB_TYPE, get_kb_types

logger = logging.getLogger(__name__)


def _hash_key(raw: str) -> str:
    """凭证指纹：sha256 hex。

    随机 Key（`uuid4().hex`，128 bit 熵）不可枚举，无盐 sha256 足以防反推，
    且数据库迁移脚本可用 `encode(sha256(...), 'hex')` 算出同样结果。
    """
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _mask_key(raw: str) -> str:
    """列表展示用的脱敏串：`****` + 后 6 位。

    保留后 6 位是为了让使用者能区分不同 Key；前缀不可还原。
    """
    return "****" + raw[-6:]


class DomainServiceService:
    """领域服务 CRUD + 知识库关联 + API Key + 配置 + 权限"""

    async def _ensure_name_unique(
        self,
        session,
        tenant_id: str,
        space_id: str,
        name: str,
        exclude_id: str | None = None,
    ) -> None:
        """校验领域服务名称在同一领域空间内唯一（仅约束未删除记录）。"""
        name = (name or "").strip()
        conditions = [
            DomainService.tenant_id == tenant_id,
            DomainService.space_id == space_id,
            DomainService.name == name,
            DomainService.is_deleted == 0,
        ]
        if exclude_id:
            conditions.append(DomainService.id != exclude_id)
        result = await session.execute(
            select(DomainService.id).where(*conditions).limit(1)
        )
        if result.scalar_one_or_none() is not None:
            raise ResourceConflictError(
                message=translate(
                    "err.service.name_exists",
                    params={"name": name},
                    fallback=f"领域服务名称已存在: {name}",
                )
            )

    async def create(self, tenant_id: str, data: dict) -> dict:
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            repo = DomainServiceRepository(session)
            name = (data.get("name") or "").strip()
            await self._ensure_name_unique(session, tenant_id, data["space_id"], name)
            service_id = uuid.uuid4().hex
            obj = await repo.create(
                id=service_id,
                tenant_id=tenant_id,
                space_id=data["space_id"],
                name=name,
                description=data.get("description"),
                domain_type=data.get("domain_type"),
                enabled=data.get("enabled", 1),
            )
            # Handle KB associations
            kb_ids = data.get("kb_ids", [])
            if kb_ids:
                kb_repo = ServiceKnowledgeBaseRepository(session)
                for kb_id in kb_ids:
                    await kb_repo.create(
                        id=uuid.uuid4().hex,
                        tenant_id=tenant_id,
                        service_id=service_id,
                        kb_id=kb_id,
                    )
            await session.commit()
            return obj.to_dict(include_kb_ids=kb_ids)

    async def get(self, service_id: str, tenant_id: str) -> dict:
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            from ..models.space import Space
            from ..models.knowledge_info import KnowledgeInfo

            repo = DomainServiceRepository(session)
            obj = await repo.get_required(service_id, tenant_id)
            kb_ids = await self._get_kb_ids(session, service_id, tenant_id)

            # Fetch space name
            space_name = ""
            space_row = await session.execute(
                select(Space.name).where(
                    Space.id == obj.space_id,
                    Space.tenant_id == tenant_id,
                    Space.is_deleted == 0,
                )
            )
            space_result = space_row.scalar()
            if space_result:
                space_name = space_result

            # Fetch KB names
            kb_name_map: dict[str, str] = {}
            if kb_ids:
                kb_rows = await session.execute(
                    select(KnowledgeInfo.id, KnowledgeInfo.name).where(
                        KnowledgeInfo.id.in_(kb_ids),
                        KnowledgeInfo.tenant_id == tenant_id,
                        KnowledgeInfo.is_deleted == 0,
                    )
                )
                kb_name_map = {row[0]: row[1] for row in kb_rows.all()}

            # Fetch KB pipeline types (lightrag/openkb) aligned with kb_ids
            type_map: dict[str, str] = await get_kb_types(tenant_id, kb_ids)

            return obj.to_dict(
                include_kb_ids=kb_ids,
                space_name=space_name,
                kb_names=kb_name_map,
                kb_types=[type_map.get(k, DEFAULT_KB_TYPE) for k in kb_ids],
            )

    @staticmethod
    async def _get_kb_ids(session, service_id: str, tenant_id: str) -> list[str]:
        from ..models.knowledge_info import KnowledgeInfo

        result = await session.execute(
            select(ServiceKnowledgeBase.kb_id)
            .select_from(ServiceKnowledgeBase)
            .join(
                KnowledgeInfo,
                (ServiceKnowledgeBase.kb_id == KnowledgeInfo.id)
                & (KnowledgeInfo.is_deleted == 0),
            )
            .where(
                ServiceKnowledgeBase.service_id == service_id,
                ServiceKnowledgeBase.tenant_id == tenant_id,
                ServiceKnowledgeBase.is_deleted == 0,
            )
        )
        return [row[0] for row in result.all()]

    async def list(self, tenant_id: str, space_id: str = None, offset: int = 0, limit: int = 20,
                   user_id: str | None = None, scope: str = "manage") -> dict:
        tenant_id = require_tenant(tenant_id)
        from .space_permission_service import get_visible_space_ids

        async with get_db_session() as session:
            from ..models.space import Space
            from ..models.knowledge_info import KnowledgeInfo

            repo = DomainServiceRepository(session)
            conditions = [DomainService.space_id == space_id] if space_id else []
            # [jonex] 检索面候选过滤：只返回可用服务（status/enabled）。
            # ⚠️ 必须放在 `visible is not None` 分支**之外** —— 租户管理员
            # （visible 为 None）同样不能在检索下拉看到停用服务。
            if scope == "search":
                from .service_availability import searchable_service_conditions
                conditions.extend(searchable_service_conditions(DomainService))
            # [jonex] 空间隔离：不传 space_id 的租户级列表也只返回可见空间的服务
            visible = await get_visible_space_ids(tenant_id, user_id)
            if visible is not None:
                if scope == "search":
                    # 候选集 = accessible_kb 关联的服务（空间可见 ∪ KB 授权）
                    from sqlalchemy import exists, or_
                    from .kb_permission_service import get_granted_kb_ids
                    granted = await get_granted_kb_ids(tenant_id, user_id)
                    conditions.append(
                        exists().where(
                            ServiceKnowledgeBase.service_id == DomainService.id,
                            ServiceKnowledgeBase.tenant_id == tenant_id,
                            ServiceKnowledgeBase.is_deleted == 0,
                            ServiceKnowledgeBase.kb_id == KnowledgeInfo.id,
                            KnowledgeInfo.is_deleted == 0,
                            or_(
                                KnowledgeInfo.space_id.in_(visible),
                                KnowledgeInfo.id.in_(granted),
                            ),
                        )
                    )
                else:
                    conditions.append(DomainService.space_id.in_(visible))
            items = await repo.list_all(tenant_id, offset, limit, extra_conditions=conditions)
            total = await repo.count(tenant_id, extra_conditions=conditions)

            # Fetch KB associations for all services
            service_ids = [o.id for o in items]
            kb_map: dict[str, list[str]] = {}
            if service_ids:
                result = await session.execute(
                    select(ServiceKnowledgeBase.service_id, ServiceKnowledgeBase.kb_id)
                    .select_from(ServiceKnowledgeBase)
                    .join(
                        KnowledgeInfo,
                        (ServiceKnowledgeBase.kb_id == KnowledgeInfo.id)
                        & (KnowledgeInfo.is_deleted == 0),
                    )
                    .where(
                        ServiceKnowledgeBase.service_id.in_(service_ids),
                        ServiceKnowledgeBase.tenant_id == tenant_id,
                        ServiceKnowledgeBase.is_deleted == 0,
                    )
                )
                for service_id, kb_id in result.all():
                    kb_map.setdefault(service_id, []).append(kb_id)

            # [jonex] Gap 3：返回的 kb_ids 明细按 accessible_kb 裁剪（SQL 只决定服务可见性）
            from .kb_permission_service import get_accessible_kb_ids
            accessible = await get_accessible_kb_ids(tenant_id, user_id, visible)
            if accessible is not None:
                kb_map = {
                    sid: [k for k in kbs if k in accessible]
                    for sid, kbs in kb_map.items()
                }

            # Batch fetch space names
            space_ids = list({o.space_id for o in items})
            space_name_map: dict[str, str] = {}
            if space_ids:
                space_rows = await session.execute(
                    select(Space.id, Space.name).where(
                        Space.id.in_(space_ids),
                        Space.tenant_id == tenant_id,
                        Space.is_deleted == 0,
                    )
                )
                space_name_map = {row[0]: row[1] for row in space_rows.all()}

            # Batch fetch knowledge base names
            all_kb_ids: list[str] = []
            for kbs in kb_map.values():
                all_kb_ids.extend(kbs)
            kb_name_map: dict[str, str] = {}
            if all_kb_ids:
                kb_rows = await session.execute(
                    select(KnowledgeInfo.id, KnowledgeInfo.name).where(
                        KnowledgeInfo.id.in_(all_kb_ids),
                        KnowledgeInfo.tenant_id == tenant_id,
                        KnowledgeInfo.is_deleted == 0,
                    )
                )
                kb_name_map = {row[0]: row[1] for row in kb_rows.all()}

            # Batch fetch KB pipeline types (lightrag/openkb) aligned with kb_ids
            type_map: dict[str, str] = await get_kb_types(tenant_id, all_kb_ids)

            return {
                "items": [
                    o.to_dict(
                        include_kb_ids=kb_map.get(o.id, []),
                        space_name=space_name_map.get(o.space_id, ""),
                        kb_names=kb_name_map,
                        kb_types=[type_map.get(k, DEFAULT_KB_TYPE) for k in kb_map.get(o.id, [])],
                    )
                    for o in items
                ],
                "total": total, "offset": offset, "limit": limit,
            }

    async def update(self, service_id: str, tenant_id: str, data: dict) -> dict:
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            repo = DomainServiceRepository(session)
            obj = await repo.get_required(service_id, tenant_id)
            updatable = {"name", "description", "domain_type", "status", "enabled"}
            values = {k: v for k, v in data.items() if k in updatable and v is not None}
            if "name" in values:
                await self._ensure_name_unique(
                    session, tenant_id, obj.space_id, values["name"], exclude_id=service_id
                )
            if values:
                obj = await repo.update(service_id, tenant_id, **values)

            # Handle KB associations update
            if "kb_ids" in data:
                kb_repo = ServiceKnowledgeBaseRepository(session)
                # Remove existing KB associations
                existing = await session.execute(
                    select(ServiceKnowledgeBase).where(
                        ServiceKnowledgeBase.service_id == service_id,
                        ServiceKnowledgeBase.tenant_id == tenant_id,
                        ServiceKnowledgeBase.is_deleted == 0,
                    )
                )
                for skb in existing.scalars().all():
                    await session.delete(skb)

                # Add new KB associations
                new_kb_ids = data.get("kb_ids", [])
                for kb_id in new_kb_ids:
                    await kb_repo.create(
                        id=uuid.uuid4().hex,
                        tenant_id=tenant_id,
                        service_id=service_id,
                        kb_id=kb_id,
                    )

            await session.commit()
            kb_ids = await self._get_kb_ids(session, service_id, tenant_id)
            return obj.to_dict(include_kb_ids=kb_ids)

    async def delete(self, service_id: str, tenant_id: str) -> bool:
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            repo = DomainServiceRepository(session)
            await repo.get_required(service_id, tenant_id)
            await repo.delete_soft(service_id, tenant_id)

            # Cascade delete KB associations
            existing_kb = await session.execute(
                select(ServiceKnowledgeBase).where(
                    ServiceKnowledgeBase.service_id == service_id,
                    ServiceKnowledgeBase.tenant_id == tenant_id,
                    ServiceKnowledgeBase.is_deleted == 0,
                )
            )
            for skb in existing_kb.scalars().all():
                await session.delete(skb)

            await session.commit()
            return True

    async def enable(self, service_id: str, tenant_id: str) -> dict:
        """启用领域服务"""
        return await self.update(service_id, tenant_id, {"enabled": 1})

    async def disable(self, service_id: str, tenant_id: str) -> dict:
        """停用领域服务"""
        return await self.update(service_id, tenant_id, {"enabled": 0})

    async def rotate_api_key(self, service_id: str, tenant_id: str) -> dict:
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            repo = DomainServiceRepository(session)
            await repo.get_required(service_id, tenant_id)
            new_key = uuid.uuid4().hex
            await repo.update(service_id, tenant_id, api_key_hash=_hash_key(new_key))
            await session.commit()
            # 明文仅在本次响应出现一次，不落库、不入审计
            return {"key_plaintext": new_key, "key_hint": _mask_key(new_key)}

    # ── API Key multi-key management ──

    async def list_api_keys(self, service_id: str, tenant_id: str) -> dict:
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            result = await session.execute(
                select(ServiceApiKey).where(
                    ServiceApiKey.service_id == service_id,
                    ServiceApiKey.tenant_id == tenant_id,
                    ServiceApiKey.is_deleted == 0,
                ).order_by(ServiceApiKey.created_at.desc())
            )
            items = [row.to_dict() for row in result.scalars().all()]
            return {"items": items, "total": len(items)}

    async def create_api_key(self, service_id: str, tenant_id: str, data: dict) -> dict:
        from datetime import datetime, timedelta

        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            repo = DomainServiceRepository(session)
            await repo.get_required(service_id, tenant_id)

            key_repo = ServiceApiKeyRepository(session)
            new_key = uuid.uuid4().hex
            prefix = data.get("key_prefix", "sk")
            expires_in_days = data.get("expires_in_days", 365)
            expires_at = datetime.utcnow() + timedelta(days=int(expires_in_days))

            obj = await key_repo.create(
                id=uuid.uuid4().hex,
                tenant_id=tenant_id,
                service_id=service_id,
                key_prefix=prefix,
                key_hash=_hash_key(new_key),
                key_hint=_mask_key(new_key),
                expires_at=expires_at,
                is_active=1,
            )
            await session.commit()
            # 明文仅在创建响应出现一次；列表后续只返回 key_hint
            return {**obj.to_dict(), "key_plaintext": new_key}

    async def delete_api_key(self, key_id: str, service_id: str, tenant_id: str) -> bool:
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            key_repo = ServiceApiKeyRepository(session)
            await key_repo.get_required(key_id, tenant_id)
            # Ensure the key belongs to the given service
            key_obj = await session.get(ServiceApiKey, key_id)
            if not key_obj or key_obj.service_id != service_id:
                raise JonexException(message=translate("err.service.api_key_not_belong", fallback="API Key 不属于该服务"))
            await key_repo.delete_soft(key_id, tenant_id)
            await session.commit()
            return True

    async def get_configs(self, service_id: str, tenant_id: str) -> dict:
        require_tenant(tenant_id)
        return {"items": [], "total": 0}

    async def update_configs(self, service_id: str, tenant_id: str, configs: dict) -> bool:
        require_tenant(tenant_id)
        return True

    async def search(self, service_id: str, tenant_id: str, query: str,
                     actor_user_id: str | None = None, trace_id: str = "") -> dict:
        """领域服务检索：对关联的 N 个 KB 各检索一次，合并结果。

        [jonex] 数据运营二期 §3.1：`trace_id` 由 capability 层透传（原先**硬编码
        `""`**），一次服务检索落下的 N 条 history 因此共享同一个 trace ——
        否则 N 条 history 的 `request_id` 全为空，事件侧完全关联不上。
        """
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            repo = DomainServiceRepository(session)
            await repo.get_required(service_id, tenant_id)
            kb_ids = await self._get_kb_ids(session, service_id, tenant_id)

        # actor_user_id is None = MCP / 内部链路：遵循 MCP Key 自身授权，不套用户 KB 过滤
        if actor_user_id:
            from .space_permission_service import get_visible_space_ids
            from .kb_permission_service import get_accessible_kb_ids
            visible = await get_visible_space_ids(tenant_id, actor_user_id)
            accessible = await get_accessible_kb_ids(tenant_id, actor_user_id, visible)
            if accessible is not None:
                kb_ids = [k for k in kb_ids if k in accessible]
            # [jonex] B6 §5.1：在 KB 可见性之上再叠一层密级过滤。
            # actor 为 None（MCP/内部链路）时保持原口径，上面整块不进入。
            if actor_user_id != "anonymous":
                from jonex_core.security import classification_access as policy
                from .space_permission_service import is_tenant_admin

                if not await is_tenant_admin(tenant_id, actor_user_id):
                    async with get_db_session() as session:
                        max_ranks = await policy.kb_max_level_rank(
                            session, tenant_id, kb_ids,
                        )
                        user_rank = await policy.get_user_max_rank(
                            session, tenant_id, actor_user_id,
                            is_tenant_admin=False,
                        )
                    if user_rank is not None:
                        kept = [
                            k for k in kb_ids
                            if max_ranks.get(k, 0) <= user_rank
                        ]
                        if len(kept) < len(kb_ids):
                            logger.info(
                                "服务检索批量跳过：%d 个知识库超密级（service=%s）",
                                len(kb_ids) - len(kept), service_id,
                            )
                        kb_ids = kept

        if not kb_ids:
            return {
                "service_id": service_id,
                "query": query,
                "items": [],
                "total": 0,
                "references": [],
                "kb_count": 0,
            }

        from ..services.search_service import (
            SearchService,
            jonex_wiki_engine_failed_kb_ids,
        )

        kb_failed: list[str] = []

        async def _search_kb(kb_id: str) -> dict | None:
            try:
                return await SearchService().search(
                    tenant_id=tenant_id,
                    # [jonex] 归属真实检索人：写死 "mcp" 会让领域服务检索**不记在用户名下**，
                    # 检索历史查不到，排障时被误判成「用户压根没检索过」。
                    # actor_user_id 为 None（MCP / 内部链路）时保持 "mcp" 不变。
                    user_id=actor_user_id or "mcp",
                    request={
                        "knowledge_base_id": kb_id,
                        "query": query,
                        "mode": "hybrid",
                        "top_k": 5,
                    },
                    trace_id=trace_id,
                )
            except (JonexException, httpx.HTTPError, asyncio.TimeoutError) as e:
                logger.warning(
                    "DomainService search: KB %s search failed for service %s: %s",
                    kb_id, service_id, e,
                )
                kb_failed.append(kb_id)
                return None

        tasks = [_search_kb(kb_id) for kb_id in kb_ids]
        results = await asyncio.gather(*tasks)

        failed_engine_kbs = {
            kb_id
            for kb_id, result in zip(kb_ids, results)
            if isinstance(result, dict) and kb_id in jonex_wiki_engine_failed_kb_ids(result)
        }
        for kb_id in kb_ids:
            if kb_id in failed_engine_kbs:
                logger.warning(
                    "DomainService search: KB %s jonex_wiki 引擎不可用 for service %s",
                    kb_id, service_id,
                )
                if kb_id not in kb_failed:
                    kb_failed.append(kb_id)

        all_refs = SearchService._merge_references(*[
            result.get("references", [])
            for kb_id, result in zip(kb_ids, results)
            if isinstance(result, dict) and kb_id not in failed_engine_kbs
        ])
        all_items: list = []
        total: int = 0
        answers: list[str] = []

        for kb_id, result in zip(kb_ids, results):
            if result is None or kb_id in failed_engine_kbs:
                continue
            items = result.get("items", [])
            if items:
                all_items.extend(items)
            total += result.get("total", 0)
            answer = result.get("answer")
            if answer:
                answers.append(SearchService._remap_mixed_citations(
                    str(answer), result.get("references") or [], all_refs))

        result_dict: dict = {
            "service_id": service_id,
            "query": query,
            "references": all_refs,
            "items": all_items,
            "total": total,
            "kb_count": len(kb_ids),
        }
        outcomes = [item for result in results if isinstance(result, dict)
                    for item in (result.get("query_outcomes") or [])]
        if outcomes:
            result_dict["query_outcomes"] = outcomes
        if any(isinstance(result, dict) and result.get("incomplete") is True for result in results):
            result_dict["incomplete"] = True
        if kb_failed:
            result_dict["degraded"] = True
            result_dict["failed_knowledge_base_ids"] = kb_failed
        if answers:
            result_dict["answer"] = "\n\n".join(answers)
        elif kb_failed and len(kb_failed) == len(kb_ids):
            # [jonex] 全 KB 失败时**不要把「成功但全空」交出去**：这个响应没有 answer 字段，
            # 前端只能渲染成「服务暂时不可用」，把可诊断的原因（哪个 KB、哪条管线）全丢掉。
            # 让失败显式化，排障才有着力点。
            # ⚠️ 只在**全部** KB 都异常时才报不可用：部分成功、或某库合法空命中，都不是故障。
            raise ServiceUnavailableError(
                message=translate(
                    "msg.search.mix_unavailable",
                    fallback="知识库检索服务暂时不可用，请稍后重试；若持续出现请联系管理员。",
                ),
                details={"service_id": service_id, "kb_failed": kb_failed},
            )

        return result_dict
