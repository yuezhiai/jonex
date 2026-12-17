"""来源准备态、解析版本发布与回滚（执行计划 §12 R10）。

三条口径（本次梳理定下）：

1. **改 binding 只是准备**：启停、切换 release 只改 binding，不动线上口径；
   只有「发布解析版本」才切线上，并且可以先看差异预览。
2. **release 与 applicability revision 成对更新**：两者在同一个事务里换，
   否则 plan 冻结的 revision 会指向一个不是当前 published 的 release，两个指针互相矛盾。
3. **回滚永远新增 row**：release 是 append-only，回滚 = 复制目标版本的内容插一条新行
   并把旧的那条 supersede，`rollback_of_id` 指回目标；绝不复活旧行。

乐观锁：发布与回滚都要求 `expected_release_id`（当前 published 的 id），对不上返回 409。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import (
    InvalidParameterError,
    ResourceConflictError,
    ResourceNotFoundError,
)
from jonex_core.common.tenant import require_tenant

from ..models.resolved_ruleset_release import STATUS_PUBLISHED
from ..repository.regulation_release_repository import RegulationReleaseRepository
from ..repository.resolved_ruleset_repository import ResolvedRulesetRepository
from ..repository.rule_source_binding_repository import RuleSourceBindingRepository
from .applicability_service import compute_applicability_revision, get_or_create_applicability_revision
from .resolution_service import compute_ruleset_resolution, get_or_create_resolved_release


def _published_or_conflict(published, expected_release_id: str, *, scope: str, kb_id: str) -> None:
    """乐观锁：调用方看到的 published 版本必须还是这一个。"""
    actual = published.id if published is not None else ""
    if (expected_release_id or "") != actual:
        raise ResourceConflictError(
            message="解析版本已变化，请刷新后重试",
            details={
                "expected_release_id": expected_release_id,
                "current_release_id": actual,
                "scope": scope,
                "knowledge_base_id": kb_id,
            },
        )


class RulesetReleaseService:
    """来源准备 + 发布 + 回滚。"""

    def __init__(self, *, session_cm=get_db_session) -> None:
        self._session_cm = session_cm

    # ── 读：来源与可切换版本 ────────────────────────────────────────────────
    async def list_sources(self, tenant_id: str, knowledge_base_id: str, *, scope: str) -> dict:
        tenant_id = require_tenant(tenant_id)
        scope = str(scope or "").strip()
        if not scope:
            raise InvalidParameterError(message="缺少 scope", details={"knowledge_base_id": knowledge_base_id})
        async with self._session_cm() as session:
            bindings = await RuleSourceBindingRepository(session).list_by_scope(
                tenant_id, knowledge_base_id, scope, enabled_only=False,
            )
            release_repo = RegulationReleaseRepository(session)
            resolved_repo = ResolvedRulesetRepository(session)
            published = await resolved_repo.get_published(tenant_id, knowledge_base_id, scope)
            sources: list[dict] = []
            for binding in bindings:
                releases = await release_repo.list_by_regulation(
                    tenant_id, binding.regulation_id,
                )
                sources.append({
                    "regulation_id": binding.regulation_id,
                    "binding_release_id": binding.regulation_release_id,
                    "enabled": bool(binding.enabled),
                    "activated_at": binding.activated_at.isoformat() if binding.activated_at else None,
                    "available_releases": [
                        {
                            "release_id": row.id,
                            "release_version": int(row.release_version or 1),
                            "ruleset_hash": row.ruleset_hash,
                            "rule_count": len((row.ruleset_payload or {}).get("rules") or []),
                            # 规制 release 没有 status 列：superseded_by 有值就说明已被替换
                            "superseded_by": row.superseded_by,
                            "released_at": row.released_at.isoformat() if row.released_at else None,
                        }
                        for row in releases
                    ],
                })
        return {
            "knowledge_base_id": knowledge_base_id,
            "scope": scope,
            "current_release_id": published.id if published is not None else "",
            "sources": sources,
        }

    async def preview_update(self, tenant_id: str, knowledge_base_id: str, *, scope: str) -> dict:
        """发布会变成什么（纯计算，不写库）。"""
        tenant_id = require_tenant(tenant_id)
        scope = str(scope or "").strip()
        try:
            computed = await compute_ruleset_resolution(
                tenant_id, knowledge_base_id, scope,
                session_cm=self._session_cm, operator="logic-preview",
            )
        except ResourceNotFoundError as exc:
            # 来源全关掉时"发布会是什么"就是"没有可执行规则集"——这是预览的一种结果，不是异常
            async with self._session_cm() as session:
                published = await ResolvedRulesetRepository(session).get_published(
                    tenant_id, knowledge_base_id, scope,
                )
            return {
                "knowledge_base_id": knowledge_base_id,
                "scope": scope,
                "status": "no_enabled_source",
                "message": getattr(exc, "message", str(exc)),
                "current_release_id": published.id if published is not None else "",
                "current_ruleset_hash": published.ruleset_hash if published is not None else "",
                "next_ruleset_hash": "",
                "unchanged": False,
                "rule_count_current": len((published.ruleset_payload or {}).get("rules") or [])
                if published is not None else 0,
                "rule_count_next": 0,
                "only_in_current": [],
                "only_in_next": [],
                "source_count": 0,
                "conflicts": [],
                "unresolved": [],
            }
        async with self._session_cm() as session:
            published = await ResolvedRulesetRepository(session).get_published(
                tenant_id, knowledge_base_id, scope,
            )
        current_rules = {
            str(rule.get("id")) for rule in (published.ruleset_payload or {}).get("rules") or []
        } if published is not None else set()
        next_rules = {
            str(rule.get("id")) for rule in (computed.get("payload") or {}).get("rules") or []
        }
        return {
            "knowledge_base_id": knowledge_base_id,
            "scope": scope,
            "status": computed.get("status") or "",
            "current_release_id": published.id if published is not None else "",
            "current_ruleset_hash": published.ruleset_hash if published is not None else "",
            "next_ruleset_hash": computed.get("ruleset_hash") or "",
            "unchanged": (
                published is not None
                and (published.ruleset_hash or "") == (computed.get("ruleset_hash") or "")
                and (published.source_manifest_hash or "") == (computed.get("source_manifest_hash") or "")
            ),
            "rule_count_current": len(current_rules),
            "rule_count_next": len(next_rules),
            "only_in_current": sorted(current_rules - next_rules)[:20],
            "only_in_next": sorted(next_rules - current_rules)[:20],
            "source_count": int(computed.get("regulation_count") or 0),
            "conflicts": list((computed.get("resolution_manifest") or {}).get("conflicts") or []),
            "unresolved": list(computed.get("unresolved") or []),
        }

    # ── 写：准备态 ─────────────────────────────────────────────────────────
    async def set_source_enabled(
        self, tenant_id: str, knowledge_base_id: str, *,
        scope: str, regulation_id: str, enabled: bool, operator: str = "",
    ) -> dict:
        """只改 binding 的启停 —— 不动线上口径，要生效得显式发布。"""
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            binding = await RuleSourceBindingRepository(session).set_enabled(
                tenant_id, knowledge_base_id, scope, regulation_id, bool(enabled),
                activated_by=operator,
            )
            if binding is None:
                raise ResourceNotFoundError(
                    message=f"该 scope 下没有这份规制的来源: {regulation_id}",
                    details={"scope": scope, "regulation_id": regulation_id},
                )
            await session.commit()
            return {"binding": binding.to_dict(), "applied": False, "note": "binding_prepared"}

    async def switch_source_release(
        self, tenant_id: str, knowledge_base_id: str, *,
        scope: str, regulation_id: str, release_id: str, operator: str = "",
    ) -> dict:
        """把这份规制的来源指向它的某个历史 release（准备态，不发布）。"""
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            release = await RegulationReleaseRepository(session).get_by_id(
                release_id, tenant_id=tenant_id,
            )
            if release is None or str(release.regulation_id) != str(regulation_id):
                raise ResourceNotFoundError(
                    message=f"release 不属于这份规制: {release_id}",
                    details={"regulation_id": regulation_id, "release_id": release_id},
                )
            binding = await RuleSourceBindingRepository(session).point_to_release(
                binding_id=uuid.uuid4().hex,
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                scope=scope,
                regulation_id=regulation_id,
                regulation_release_id=release_id,
                activated_by=operator,
            )
            await session.commit()
            return {"binding": binding.to_dict(), "applied": False, "note": "binding_prepared"}

    # ── 写：生效 ───────────────────────────────────────────────────────────
    async def publish(
        self, tenant_id: str, knowledge_base_id: str, *,
        scope: str, expected_release_id: str = "", operator: str = "",
    ) -> dict:
        """把当前 binding 解析结果切成线上版本（release 与 revision 同事务）。"""
        tenant_id = require_tenant(tenant_id)
        scope = str(scope or "").strip()
        computed = await compute_ruleset_resolution(
            tenant_id, knowledge_base_id, scope, session_cm=self._session_cm, operator=operator,
        )
        if str(computed.get("status") or "") != STATUS_PUBLISHED:
            raise ResourceConflictError(
                message="解析结果不可发布：存在未裁决冲突或没有可用来源",
                details={
                    "scope": scope,
                    "status": computed.get("status"),
                    "unresolved": list(computed.get("unresolved") or [])[:20],
                    "reason": computed.get("reason") or "",
                },
            )
        async with self._session_cm() as session:
            published = await ResolvedRulesetRepository(session).get_published(
                tenant_id, knowledge_base_id, scope,
            )
            _published_or_conflict(
                published, expected_release_id, scope=scope, kb_id=knowledge_base_id,
            )
            result = await get_or_create_resolved_release(
                computed, operator=operator, session=session,
            )
            revision = await self._rebuild_revision(
                session, tenant_id, knowledge_base_id, scope, result, operator=operator,
            )
            await session.commit()
        return {
            "release": result.get("release"),
            "reused": bool(result.get("reused")),
            "applicability_revision": revision,
            "applied": True,
        }

    async def rollback(
        self, tenant_id: str, knowledge_base_id: str, *,
        scope: str, target_release_id: str, expected_release_id: str = "", operator: str = "",
    ) -> dict:
        """回滚到某个历史解析版本：新增一条内容相同的 release（rollback_of_id 指回目标）。"""
        tenant_id = require_tenant(tenant_id)
        scope = str(scope or "").strip()
        async with self._session_cm() as session:
            repo = ResolvedRulesetRepository(session)
            published = await repo.get_published(tenant_id, knowledge_base_id, scope)
            _published_or_conflict(
                published, expected_release_id, scope=scope, kb_id=knowledge_base_id,
            )
            target = await repo.get_by_id(target_release_id)
            if target is None or target.tenant_id != tenant_id or str(target.scope or "") != scope:
                raise ResourceNotFoundError(
                    message=f"要回滚到的解析版本不存在或不属于该 scope: {target_release_id}",
                    details={"scope": scope, "target_release_id": target_release_id},
                )
            computed = {
                "tenant_id": tenant_id,
                "knowledge_base_id": knowledge_base_id,
                "scope": scope,
                "payload": target.ruleset_payload or {},
                "ruleset_hash": target.ruleset_hash or "",
                "source_manifest": target.source_manifest or [],
                "source_manifest_hash": target.source_manifest_hash or "",
                "resolution_manifest": target.resolution_manifest or {},
                "resolution_hash": target.resolution_hash or "",
                "governance_manifest": target.governance_manifest or {},
                "rule_metadata_hash": target.rule_metadata_hash or "",
                "status": STATUS_PUBLISHED,
            }
            result = await get_or_create_resolved_release(
                computed, operator=operator, session=session, rollback_of_id=target.id,
            )
            revision = await self._rebuild_revision(
                session, tenant_id, knowledge_base_id, scope, result, operator=operator,
            )
            await session.commit()
        return {
            "release": result.get("release"),
            "reused": bool(result.get("reused")),
            "rollback_of_id": target_release_id,
            "applicability_revision": revision,
            "applied": True,
        }

    async def _rebuild_revision(
        self, session, tenant_id: str, knowledge_base_id: str, scope: str, result: dict,
        *, operator: str,
    ) -> Optional[dict]:
        """按新 release 重算并激活适用范围版本（与 release 同一事务）。"""
        if result.get("reused"):
            # 内容没变（回滚到一个与当前相同的版本）：不动 revision，避免白造一条新行
            return None
        release = result.get("release") or {}
        release_id = str(release.get("id") or "")
        computed = await compute_applicability_revision(
            tenant_id, knowledge_base_id, scope,
            session_cm=self._session_cm,
            resolved_release_id=release_id,
            # 这个 release 还没提交，别的会话查不到；hash 直接取算出来的那个
            resolved_release_hash=str(release.get("ruleset_hash") or ""),
        )
        stored = await get_or_create_applicability_revision(
            computed, operator=operator, session=session,
        )
        return {
            "id": (stored.get("revision") or {}).get("id"),
            "hash": (stored.get("revision") or {}).get("applicability_revision_hash"),
            "reused": stored.get("reused"),
        }


__all__ = ["RulesetReleaseService"]
