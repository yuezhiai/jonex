"""适用范围版本的构建与发布（R5）。

职责边界（设计 §5.3）：

- **ResolvedRuleSetRelease** 决定"能执行哪些规则"；
- **ApplicabilityRevision** 决定"这些规则对哪些文档分类适用"；
- 技术标签 / 抽取质量的变化**不**产生 revision，只有 applicability 变化才产生。

历史 plan / snapshot / replay 按 `applicability_revision_id` 主键直读，不按 status 过滤，
所以 superseded 行不删除；回滚永远新增行并让 `rollback_of_id` 指向历史版本。
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from typing import Optional

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import InvalidParameterError, ResourceConflictError, ResourceNotFoundError
from jonex_core.common.tenant import require_tenant

from ..models.applicability_revision import (
    STATUS_ACTIVE,
    LogicApplicabilityRevision,
)
from ..regulation_metadata import (
    DEFAULT_APPLICABILITY,
    applicability_hash,
    normalize_rule_metadata,
)
from ..repository.applicability_revision_repository import ApplicabilityRevisionRepository
from ..repository.regulation_release_repository import RegulationReleaseRepository
from ..repository.resolved_ruleset_repository import ResolvedRulesetRepository
from ..repository.rule_source_binding_repository import RuleSourceBindingRepository

logger = logging.getLogger(__name__)


def _canonical(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256(payload: object) -> str:
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def normalize_applicability(raw: object) -> dict:
    data = raw if isinstance(raw, dict) else {}
    mode = str(data.get("mode") or "general")
    codes = sorted({str(code) for code in data.get("document_category_codes") or [] if str(code)})
    return {"mode": mode, "document_category_codes": codes}


def build_applicability_snapshot(
    sources: list[dict],
) -> dict:
    """把各来源规制与规则的 applicability 拍成一份快照。

    `sources` 每条含 regulation_id、release_id、applicability（规制级）、
    rule_ids（该来源的全部规则 id）与 rule_metadata（rule_id → 元数据，其中的
    applicability 是规则级）。

    **规则级缺省继承规制级** —— 这是设计 §3.5 的口径，缺字段不能被解释成"不适用"。
    每个规则都要在快照里出现（显式写 inherit_regulation=true），否则下游 plan 只能靠"查不到"
    来推断继承，等于把缺省语义藏进空值。
    """
    regulations: list[dict] = []
    rules: dict[str, dict] = {}
    for source in sources:
        regulation_app = normalize_applicability(
            source.get("applicability") or DEFAULT_APPLICABILITY
        )
        regulations.append({
            "regulation_id": source.get("regulation_id", ""),
            "release_id": source.get("release_id", ""),
            "mode": regulation_app["mode"],
            "document_category_codes": regulation_app["document_category_codes"],
        })
        metadata = normalize_rule_metadata(source.get("rule_metadata") or {})
        rule_ids = [str(rule_id) for rule_id in source.get("rule_ids") or [] if str(rule_id)]
        for rule_id in rule_ids:
            entry = metadata.get(rule_id) or {}
            rule_app = entry.get("applicability")
            if rules.get(rule_id) is not None and rule_app is None:
                continue
            if rule_app is None:
                rules[rule_id] = {
                    "inherit_regulation": True,
                    "regulation_id": source.get("regulation_id", ""),
                    "mode": regulation_app["mode"],
                    "document_category_codes": regulation_app["document_category_codes"],
                }
                continue
            codes = sorted({str(code) for code in rule_app.get("document_category_codes") or [] if str(code)})
            if rule_app.get("inherit_regulation", True) and not codes:
                rules[rule_id] = {
                    "inherit_regulation": True,
                    "regulation_id": source.get("regulation_id", ""),
                    "mode": regulation_app["mode"],
                    "document_category_codes": regulation_app["document_category_codes"],
                }
            else:
                rules[rule_id] = {
                    "inherit_regulation": False,
                    "regulation_id": source.get("regulation_id", ""),
                    "mode": "categories" if codes else regulation_app["mode"],
                    "document_category_codes": codes,
                }
    return {
        "regulations": sorted(regulations, key=lambda item: item["regulation_id"]),
        "rules": {rule_id: rules[rule_id] for rule_id in sorted(rules)},
    }


def applicability_revision_hash(snapshot: dict, resolved_ruleset_release_id: str) -> str:
    """适用范围指纹：只含适用范围与它挂靠的解析版本，不含时间/操作者。"""
    payload = {
        "resolved_ruleset_release_id": resolved_ruleset_release_id,
        "regulations": snapshot.get("regulations") or [],
        "rules": snapshot.get("rules") or {},
    }
    return _sha256(payload)


async def compute_applicability_revision(
    tenant_id: str,
    knowledge_base_id: str,
    scope: str,
    *,
    session_cm=get_db_session,
    resolved_release_id: str = "",
    resolved_release_hash: str = "",
) -> dict:
    """计算当前适用范围（纯读，不写库）。

    `resolved_release_hash` 只在"发布/回滚时刚插进去、还没提交的 release"场景传：
    那种行在别的会话里查不到，不传就会把 hash 算成空、revision 直接落不下去。
    """
    tenant_id = require_tenant(tenant_id)
    scope = str(scope or "")
    if not scope:
        raise InvalidParameterError(
            message="缺少 scope：适用范围版本必须按 (知识库, scope) 计算",
            details={"knowledge_base_id": knowledge_base_id},
        )

    async with session_cm() as session:
        bindings = await RuleSourceBindingRepository(session).list_by_scope(
            tenant_id, knowledge_base_id, scope, enabled_only=True,
        )
        sources: list[dict] = []
        release_repo = RegulationReleaseRepository(session)
        for binding in bindings:
            release = await release_repo.get_by_id(
                binding.regulation_release_id, tenant_id=tenant_id,
            )
            if release is None:
                continue
            payload_rules = (release.ruleset_payload or {}).get("rules") or []
            sources.append({
                "regulation_id": release.regulation_id,
                "release_id": release.id,
                "applicability": release.applicability_json or DEFAULT_APPLICABILITY,
                "rule_ids": [str(rule.get("id")) for rule in payload_rules if rule.get("id")],
                "rule_metadata": release.rule_metadata_json or {},
                "rule_metadata_hash": release.rule_metadata_hash or "",
            })
        resolved = None
        if resolved_release_id:
            resolved = await ResolvedRulesetRepository(session).get_by_id(resolved_release_id)

    if not sources:
        raise ResourceNotFoundError(
            message="该 scope 没有可用的规则来源，无法确定适用范围",
            details={"knowledge_base_id": knowledge_base_id, "scope": scope},
        )

    snapshot = build_applicability_snapshot(sources)
    release_id = resolved.id if resolved is not None else resolved_release_id
    release_hash = resolved.ruleset_hash if resolved is not None else resolved_release_hash
    revision_hash = (
        applicability_revision_hash(snapshot, release_id) if release_id else ""
    )
    return {
        "tenant_id": tenant_id,
        "knowledge_base_id": knowledge_base_id,
        "scope": scope,
        "resolved_ruleset_release_id": release_id,
        "resolved_ruleset_hash": release_hash or "",
        "source_governance_manifest": [
            {
                "regulation_id": source["regulation_id"],
                "release_id": source["release_id"],
                "rule_metadata_hash": source["rule_metadata_hash"],
                "applicability_hash": applicability_hash(source["applicability"]),
            }
            for source in sorted(sources, key=lambda item: item["regulation_id"])
        ],
        "applicability_snapshot": snapshot,
        "applicability_revision_hash": revision_hash,
    }


async def get_or_create_applicability_revision(
    computed: dict,
    *,
    operator: str = "",
    session_cm=get_db_session,
    expected_active_revision_id: Optional[str] = None,
    expected_resolved_release_id: Optional[str] = None,
    session: Optional[object] = None,
) -> dict:
    """把当前适用范围落成 active revision。

    - active hash 相同 → 复用（不产生新行）；
    - 历史有相同 hash 但当前 active 不同 → 新建 active，`rollback_of_id` 指向历史行；
    - 否则新建 active 并 supersede 旧行。
    - 传入 expected_* 时做乐观并发校验：对不上返回业务 409，而不是把唯一约束错误抛给调用方。
    - 传入 `session` 时不自己开事务、也不提交：发布与回滚要把 release 与 revision
      放进同一个事务（两个指针只动一个就会互相矛盾）。
    """
    tenant_id = require_tenant(computed.get("tenant_id"))
    kb_id = str(computed.get("knowledge_base_id") or "")
    scope = str(computed.get("scope") or "")
    revision_hash = str(computed.get("applicability_revision_hash") or "")
    resolved_release_id = str(computed.get("resolved_ruleset_release_id") or "")
    if not kb_id or not scope:
        raise InvalidParameterError(message="适用范围版本缺少知识库或 scope")
    if not resolved_release_id:
        raise InvalidParameterError(
            message="适用范围版本必须挂靠一个已发布的解析版本",
            details={"knowledge_base_id": kb_id, "scope": scope},
        )
    if not revision_hash:
        raise InvalidParameterError(message="适用范围版本缺少 hash")

    from .resolution_service import _session_scope

    async with _session_scope(session, session_cm) as (session, owns_session):
        repo = ApplicabilityRevisionRepository(session)
        current = await repo.get_active(tenant_id, kb_id, scope, for_update=True)

        if expected_active_revision_id is not None:
            actual = current.id if current is not None else ""
            if (expected_active_revision_id or "") != actual:
                raise ResourceConflictError(
                    message="适用范围已被他人修改，请刷新后重试",
                    details={
                        "expected_active_applicability_revision_id": expected_active_revision_id,
                        "current_active_applicability_revision_id": actual,
                    },
                )
        if expected_resolved_release_id is not None:
            # 比的是"当前发布的可执行规则版本"，不是 active revision 里记的那个 ——
            # 规则版本可能已经前进而适用范围还没跟上，那种情况同样要提示刷新。
            published = await ResolvedRulesetRepository(session).get_published(
                tenant_id, kb_id, scope,
            )
            current_release = published.id if published is not None else ""
            if (expected_resolved_release_id or "") != (current_release or ""):
                raise ResourceConflictError(
                    message="可执行规则版本已变化，请刷新后重试",
                    details={
                        "expected_resolved_release_id": expected_resolved_release_id,
                        "current_resolved_release_id": current_release,
                    },
                )

        if current is not None and (current.applicability_revision_hash or "") == revision_hash:
            return {"reused": True, "revision": current.to_dict(), "status": current.status}

        history = await repo.find_by_hash(tenant_id, kb_id, scope, revision_hash)
        rollback_of_id = None
        if history is not None and (current is None or history.id != current.id):
            # 回到一个历史适用范围：新增行指回历史版本，绝不复活旧行
            rollback_of_id = history.id

        # 先 supersede 旧的再插入新的：部分唯一索引在插入瞬间就会校验，
        # 顺序反了会把数据库约束错误抛给调用方。
        new_id = uuid.uuid4().hex
        if current is not None:
            current.status = "superseded"
            current.superseded_by = new_id
            await session.flush()

        row = LogicApplicabilityRevision(
            id=new_id,
            tenant_id=tenant_id,
            knowledge_base_id=kb_id,
            scope=scope,
            resolved_ruleset_release_id=resolved_release_id,
            resolved_ruleset_hash=str(computed.get("resolved_ruleset_hash") or ""),
            source_governance_manifest=computed.get("source_governance_manifest") or [],
            applicability_snapshot=computed.get("applicability_snapshot") or {},
            applicability_revision_hash=revision_hash,
            status=STATUS_ACTIVE,
            rollback_of_id=rollback_of_id,
        )
        session.add(row)
        await session.execute(
            text(
                "INSERT INTO logic_engine.logic_applicability_revision_events "
                "(id, tenant_id, knowledge_base_id, scope, event_type, revision_id, "
                " superseded_revision_id, rollback_of_id, resolved_ruleset_release_id, "
                " applicability_revision_hash, operator, detail) "
                "VALUES (:id, :tenant, :kb, :scope, :event, :revision, :superseded, :rollback, "
                "        :release, :hash, :operator, CAST(:detail AS jsonb))"
            ),
            {
                "id": uuid.uuid4().hex,
                "tenant": tenant_id,
                "kb": kb_id,
                "scope": scope,
                "event": "rollback" if rollback_of_id else "publish",
                "revision": new_id,
                "superseded": current.id if current is not None else None,
                "rollback": rollback_of_id,
                "release": resolved_release_id,
                "hash": revision_hash,
                "operator": operator,
                "detail": _canonical({
                    "source_count": len(computed.get("source_governance_manifest") or []),
                    "rule_count": len(
                        (computed.get("applicability_snapshot") or {}).get("rules") or {}
                    ),
                }),
            },
        )
        if not owns_session:
            # 事务由调用方管（发布/回滚要和 release 一起提交），这里只落行
            return {"reused": False, "revision": row.to_dict(), "status": row.status}
        try:
            await session.commit()
        except IntegrityError as exc:
            # 并发首次发布：两个事务都读到"没有 active"（FOR UPDATE 锁不住不存在的行），
            # 后插入的那个会撞部分唯一索引。约束错误不能泄漏给调用方，转成业务 409。
            await session.rollback()
            if "logic_applicability_revisions_active_uk" in str(getattr(exc, "orig", exc)):
                raise ResourceConflictError(
                    message="适用范围已被他人发布，请刷新后重试",
                    details={"knowledge_base_id": kb_id, "scope": scope},
                ) from exc
            raise
        return {"reused": False, "revision": row.to_dict(), "status": row.status}


async def publish_applicability_revision(
    tenant_id: str,
    knowledge_base_id: str,
    scope: str,
    *,
    operator: str = "",
    expected_resolved_release_id: Optional[str] = None,
    expected_active_applicability_revision_id: Optional[str] = None,
    session_cm=get_db_session,
) -> dict:
    """发布当前适用范围：读 active 解析版本 → 计算快照 → 落成 active revision。"""
    tenant_id = require_tenant(tenant_id)
    async with session_cm() as session:
        resolved = await ResolvedRulesetRepository(session).get_published(
            tenant_id, knowledge_base_id, scope,
        )
    if resolved is None:
        raise ResourceNotFoundError(
            message="该 scope 还没有已发布的解析版本，先发布规则",
            details={"knowledge_base_id": knowledge_base_id, "scope": scope},
        )

    computed = await compute_applicability_revision(
        tenant_id, knowledge_base_id, scope,
        session_cm=session_cm, resolved_release_id=resolved.id,
    )
    result = await get_or_create_applicability_revision(
        computed,
        operator=operator,
        session_cm=session_cm,
        expected_active_revision_id=expected_active_applicability_revision_id,
        expected_resolved_release_id=expected_resolved_release_id,
    )
    return {
        **result,
        "knowledge_base_id": knowledge_base_id,
        "scope": scope,
        "applicability_snapshot": computed.get("applicability_snapshot") or {},
    }


async def get_applicability_revision(
    tenant_id: str, revision_id: str, *, session_cm=get_db_session,
) -> dict:
    """按 id 直读一个适用范围版本（历史 plan / replay 用）。

    **不过滤 status**：superseded 的版本正是历史计划要复现的那一版，
    按 active 过滤会让旧计划回放时找不到自己的适用范围。
    """
    tenant_id = require_tenant(tenant_id)
    async with session_cm() as session:
        row = await ApplicabilityRevisionRepository(session).get_by_id(revision_id)
        if row is None or row.tenant_id != tenant_id:
            raise ResourceNotFoundError(
                message=f"适用范围版本不存在: {revision_id}", details={"revision_id": revision_id},
            )
        data = row.to_dict(with_snapshot=True)
    data["source_governance_manifest"] = row.source_governance_manifest or []
    return data


async def list_applicability_revision_events(
    tenant_id: str,
    knowledge_base_id: str,
    scope: str,
    *,
    limit: int = 20,
    session_cm=get_db_session,
) -> list[dict]:
    """适用范围版本的发布/回滚事件（最近 limit 条）。"""
    tenant_id = require_tenant(tenant_id)
    async with session_cm() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT id, event_type, revision_id, superseded_revision_id, rollback_of_id, "
                    "       applicability_revision_hash, operator, detail, created_at "
                    "  FROM logic_engine.logic_applicability_revision_events "
                    " WHERE tenant_id = :tenant AND knowledge_base_id = :kb AND scope = :scope "
                    " ORDER BY created_at DESC LIMIT :limit"
                ),
                {"tenant": tenant_id, "kb": knowledge_base_id, "scope": scope, "limit": limit},
            )
        ).all()
    return [
        {
            "id": row[0],
            "event_type": row[1],
            "revision_id": row[2],
            "superseded_revision_id": row[3],
            "rollback_of_id": row[4],
            "applicability_revision_hash": row[5],
            "operator": row[6],
            "detail": row[7] or {},
            "created_at": row[8].isoformat() if row[8] else None,
        }
        for row in rows
    ]


async def rule_metadata_drift_summary(
    tenant_id: str, knowledge_base_id: str, scope: str, *, session_cm=get_db_session,
) -> dict:
    """当前已发布规制的元数据漂移汇总（R9 规则页与「当前态」用）。

    漂移是按**每份已发布规制自己的** ruleset 与 rule_metadata 判的：已发布规制的元数据
    随发布冻结，所以漂移只可能来自"基线标签的推导口径变了"（抽取器/规则结构升级）。
    """
    from ..regulation_metadata import rule_metadata_drift
    from ..repository.logic_config_repository import RegulationRepository

    tenant_id = require_tenant(tenant_id)
    async with session_cm() as session:
        rows = await RegulationRepository(session).list_published(tenant_id, knowledge_base_id)
    regulations: list[dict] = []
    for row in rows:
        if scope and str(row.scope or "") != scope:
            continue
        drift = rule_metadata_drift(row.ruleset or {}, row.rule_metadata_json or {})
        if not drift:
            continue
        regulations.append({
            "regulation_id": row.id,
            "regulation_name": row.name,
            "rules": drift,
        })
    return {
        "scope": scope,
        "drift_rule_count": sum(len(item["rules"]) for item in regulations),
        "drift_fields": sorted({
            field
            for item in regulations
            for detail in item["rules"].values()
            for field in detail.get("drift_fields") or []
        }),
        "regulations": regulations,
    }


async def get_current_ruleset_state(
    tenant_id: str, knowledge_base_id: str, scope: str, *, session_cm=get_db_session,
) -> dict:
    """当前规则集状态：解析版本 + 适用范围版本 + 元数据漂移（界面与计划预览用）。"""
    tenant_id = require_tenant(tenant_id)
    async with session_cm() as session:
        repo = ResolvedRulesetRepository(session)
        resolved = await repo.get_published(tenant_id, knowledge_base_id, scope)
        revision = await ApplicabilityRevisionRepository(session).get_active(
            tenant_id, knowledge_base_id, scope,
        )
        # 只读区要看的另外三样：来源 release 清单、冲突状态、历史摘要
        history = await repo.list_by_scope(tenant_id, knowledge_base_id, scope, limit=10)
    release_payload = resolved.to_dict() if resolved is not None else None
    resolution_manifest = (release_payload or {}).get("resolution_manifest") or {}
    return {
        "knowledge_base_id": knowledge_base_id,
        "scope": scope,
        "resolved_ruleset_release": release_payload,
        "applicability_revision": revision.to_dict(with_snapshot=True) if revision is not None else None,
        "rule_metadata_drift": await rule_metadata_drift_summary(
            tenant_id, knowledge_base_id, scope, session_cm=session_cm,
        ),
        # 来源 release：每份规制在这个 scope 上冻的是哪个 release
        "source_releases": [
            {
                "regulation_id": str(item.get("regulation_id") or ""),
                "rule_metadata_hash": str(item.get("rule_metadata_hash") or ""),
                "regulation_applicability_hash": str(
                    item.get("regulation_applicability_hash") or ""
                ),
            }
            for item in (release_payload or {}).get("governance_manifest", {}).get("sources", []) or []
        ],
        # 冲突/未裁决/被拒：当前这个解析版本的解析摘要（R10 才做裁决交互，这里先只读展示）
        "conflicts": {
            "conflicts": list(resolution_manifest.get("conflicts") or []),
            "unresolved": list(resolution_manifest.get("unresolved") or []),
            "rejected": list(resolution_manifest.get("rejected") or []),
            "ignored": list(resolution_manifest.get("ignored") or []),
            "human_selected": int(resolution_manifest.get("human_selected") or 0),
        },
        "release_history": [
            {
                "id": row.id,
                "status": row.status,
                "ruleset_hash": row.ruleset_hash,
                # rule_count 是 to_dict 里的派生值，不是列
                "rule_count": len((row.ruleset_payload or {}).get("rules") or []),
                "published_at": row.published_at.isoformat() if row.published_at else None,
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in history
        ],
    }


__all__ = [
    "applicability_revision_hash",
    "rule_metadata_drift_summary",
    "build_applicability_snapshot",
    "compute_applicability_revision",
    "get_applicability_revision",
    "get_current_ruleset_state",
    "list_applicability_revision_events",
    "get_or_create_applicability_revision",
    "normalize_applicability",
    "publish_applicability_revision",
]
