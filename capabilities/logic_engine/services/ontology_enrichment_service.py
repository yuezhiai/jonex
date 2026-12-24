"""审核后的可选 OWL 语义增强（R11）。

RuleSet 先完成确定性审核。本服务只读取冻结 snapshot、账本事实和本体上下文，
将 realization 结果作为 shadow / assist 增强保存；reasoner 不可用不抛出到主审核链。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections import defaultdict
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import select

from jonex_core.common.database import get_db_session
from jonex_core.common.tenant import require_tenant

from ..clients.knowledge_base_client import KnowledgeBaseClient
from ..fact_catalog import FactCatalog
from ..models.ontology_enrichment import (
    ENRICHMENT_MODES,
    LogicOntologyEnrichment,
    LogicOntologyEnrichmentConfig,
    MODE_ASSIST,
    MODE_OFF,
    STATUS_SKIPPED,
    STATUS_SUCCEEDED,
    STATUS_UNAVAILABLE,
)
from ..models.review_ledger import LogicFactObservation
from ..repository.ontology_enrichment_repository import (
    OntologyEnrichmentConfigRepository,
    OntologyEnrichmentRepository,
)

ENRICHMENT_VERSION = "logic-owl-enrichment-v1"
DEFAULT_MIN_CONFIDENCE = 0.8


def _canonical(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _sha(payload: Any) -> str:
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _mapping_by_path(raw: object) -> dict[str, dict]:
    data = raw if isinstance(raw, dict) else {}
    # 两种写法都要认：{"fact_mappings": {...}}（旧）与扁平的 {path: spec}（配置接口实际写入的）。
    # 之前只认前者，于是 set_config 存进去的扁平映射在读取侧被静默忽略 ——
    # 断言全部退回默认映射（class=实体名），disjoint 冲突永远造不出来。
    items = data.get("fact_mappings")
    if items is None:
        items = data.get("mappings")
    if items is None:
        items = data
    result: dict[str, dict] = {}
    if isinstance(items, dict):
        for path, spec in items.items():
            if isinstance(spec, str):
                result[str(path)] = {"class": spec}
            elif isinstance(spec, dict):
                result[str(path)] = dict(spec)
    elif isinstance(items, list):
        for spec in items:
            if not isinstance(spec, dict):
                continue
            path = str(spec.get("fact_path") or "")
            if path:
                result[path] = dict(spec)
    return result


def merge_assist_overall(base_overall: str, enrichment: Optional[dict]) -> str:
    """assist 只能把确定性 pass 升为人工复核，永不覆盖 reject。"""
    if str(base_overall or "") == "pass" and bool((enrichment or {}).get("assist")):
        return "manual_review"
    return str(base_overall or "")


class OntologyEnrichmentService:
    def __init__(
        self,
        *,
        session_cm=get_db_session,
        kb_client: Optional[KnowledgeBaseClient] = None,
    ) -> None:
        self._session_cm = session_cm
        self._kb = kb_client or KnowledgeBaseClient(timeout=90.0)

    async def get_config(self, tenant_id: str, knowledge_base_id: str, scope: str) -> dict:
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await OntologyEnrichmentConfigRepository(session).get_by_scope(
                tenant_id, knowledge_base_id, scope,
            )
        if row is not None:
            return row.to_dict()
        return {
            "knowledge_base_id": knowledge_base_id,
            "scope": scope,
            "mode": MODE_OFF,
            "min_confidence": DEFAULT_MIN_CONFIDENCE,
            "enabled_conflict_codes": [],
            "mappings": {},
        }

    async def set_config(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        scope: str,
        *,
        mode: str,
        min_confidence: Optional[float] = None,
        enabled_conflict_codes: Optional[list[str]] = None,
        mappings: Optional[dict] = None,
        operator: str = "",
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        mode = str(mode or "").strip().lower()
        if mode not in ENRICHMENT_MODES:
            from jonex_core.common.exceptions import InvalidParameterError
            raise InvalidParameterError(message="OWL 语义增强模式必须是 off、shadow 或 assist")
        confidence = DEFAULT_MIN_CONFIDENCE if min_confidence is None else float(min_confidence)
        if not 0 <= confidence <= 1:
            from jonex_core.common.exceptions import InvalidParameterError
            raise InvalidParameterError(message="OWL 语义增强最小置信度必须在 0 到 1 之间")
        normalized_mappings = mappings if isinstance(mappings, dict) else {}
        # 提前检查映射结构；class 是否存在由 KB action 在与冻结 TBox 对齐时复核。
        for path, spec in _mapping_by_path(normalized_mappings).items():
            if not str(spec.get("class") or spec.get("class_name") or "").strip():
                from jonex_core.common.exceptions import InvalidParameterError
                raise InvalidParameterError(message=f"ontology mapping 缺少 class: {path}")
        async with self._session_cm() as session:
            repo = OntologyEnrichmentConfigRepository(session)
            row = await repo.get_by_scope(tenant_id, knowledge_base_id, scope)
            if row is None:
                row = LogicOntologyEnrichmentConfig(
                    id=uuid.uuid4().hex,
                    tenant_id=tenant_id,
                    knowledge_base_id=knowledge_base_id,
                    scope=scope,
                )
                session.add(row)
            row.mode = mode
            row.min_confidence = confidence
            row.enabled_conflict_codes = sorted({str(item) for item in (enabled_conflict_codes or []) if str(item)})
            row.mappings_json = normalized_mappings
            row.updated_by = operator
            await session.commit()
            return row.to_dict()

    async def list_by_snapshot(self, tenant_id: str, snapshot_id: str) -> list[dict]:
        tenant_id = require_tenant(tenant_id)
        from ..repository.review_snapshot_repository import InputRepository

        async with self._session_cm() as session:
            rows = await OntologyEnrichmentRepository(session).list_by_snapshot(tenant_id, snapshot_id)
            inputs = await InputRepository(session).list_by_snapshot(snapshot_id)
        document_by_input = {str(item.id): str(item.document_id) for item in inputs}
        return [
            {**row.to_dict(with_payload=True), "document_id": document_by_input.get(str(row.document_input_id), "")}
            for row in rows
        ]

    async def enrich(
        self,
        *,
        tenant_id: str,
        knowledge_base_id: str,
        scope: str,
        snapshot_id: str,
        manifest: dict,
        inputs: list[dict],
    ) -> dict:
        """对冻结账本做 realization；任何增强错误均降级为结果状态。"""
        tenant_id = require_tenant(tenant_id)
        config = await self.get_config(tenant_id, knowledge_base_id, scope)
        mode = str(config.get("mode") or MODE_OFF)
        if mode == MODE_OFF:
            return {"mode": MODE_OFF, "by_document": {}, "items": []}

        semantic_manifest = manifest.get("semantic_context") or {}
        ontology_hash = str(semantic_manifest.get("semantic_fingerprint") or "")
        snapshot_canonicalizer_version = str(
            semantic_manifest.get("canonicalizer_version") or ""
        )
        by_input = {str(item.get("id") or ""): item for item in inputs if item.get("id")}
        mappings = _mapping_by_path(config.get("mappings") or {})
        catalog = FactCatalog.from_dict(manifest.get("review_fact_catalog"))
        min_confidence = float(config.get("min_confidence") or DEFAULT_MIN_CONFIDENCE)
        async with self._session_cm() as session:
            rows = (await session.execute(
                select(LogicFactObservation).where(
                    LogicFactObservation.snapshot_id == snapshot_id,
                ).order_by(
                    LogicFactObservation.document_input_id,
                    LogicFactObservation.fact_path,
                    LogicFactObservation.observation_ordinal,
                )
            )).scalars().all()
        observations: dict[str, list[LogicFactObservation]] = defaultdict(list)
        for row in rows:
            observations[row.document_input_id].append(row)

        items: list[dict] = []
        by_document: dict[str, dict] = {}
        for input_id, item in by_input.items():
            assertions = self._abox_assertions(
                snapshot_id=snapshot_id,
                input_id=input_id,
                rows=observations.get(input_id) or [],
                catalog=catalog,
                mappings=mappings,
                min_confidence=min_confidence,
            )
            abox_payload = {"assertions": assertions}
            abox_hash = _sha(abox_payload)
            async with self._session_cm() as session:
                repo = OntologyEnrichmentRepository(session)
                existing = await repo.get_existing(
                    tenant_id,
                    snapshot_id=snapshot_id,
                    document_input_id=input_id,
                    ontology_context_hash=ontology_hash,
                    abox_hash=abox_hash,
                    mode=mode,
                    enrichment_version=ENRICHMENT_VERSION,
                )
            if existing is not None:
                payload = existing.to_dict(with_payload=True)
                items.append(payload)
                by_document[str(item.get("document_id") or input_id)] = self._document_summary(
                    payload, mode, config,
                )
                continue

            if not ontology_hash:
                payload = await self._store(
                    tenant_id=tenant_id, knowledge_base_id=knowledge_base_id, scope=scope,
                    snapshot_id=snapshot_id, input_id=input_id, mode=mode,
                    ontology_context_hash="", abox_payload=abox_payload, abox_hash=abox_hash,
                    status=STATUS_UNAVAILABLE, result={}, conflicts=[],
                    error_code="ontology_context_missing",
                    error_message="快照未冻结 ontology semantic context",
                )
            elif not assertions:
                payload = await self._store(
                    tenant_id=tenant_id, knowledge_base_id=knowledge_base_id, scope=scope,
                    snapshot_id=snapshot_id, input_id=input_id, mode=mode,
                    ontology_context_hash=ontology_hash, abox_payload=abox_payload, abox_hash=abox_hash,
                    status=STATUS_SKIPPED, result={}, conflicts=[],
                    error_code="ontology_fact_or_mapping_missing",
                    error_message="没有可映射且证据合格的 ontology-backed 冻结事实",
                )
            else:
                try:
                    result = await self._kb.realize_logic_review_abox(
                        knowledge_base_id,
                        tenant_id=tenant_id,
                        scope=scope,
                        snapshot_id=snapshot_id,
                        ontology_context_hash=ontology_hash,
                        snapshot_canonicalizer_version=snapshot_canonicalizer_version,
                        abox_assertions=assertions,
                        mode=mode,
                    )
                    payload = await self._store(
                        tenant_id=tenant_id, knowledge_base_id=knowledge_base_id, scope=scope,
                        snapshot_id=snapshot_id, input_id=input_id, mode=mode,
                        ontology_context_hash=ontology_hash, abox_payload=abox_payload, abox_hash=abox_hash,
                        status=STATUS_SUCCEEDED, result=result,
                        conflicts=list(result.get("conflicts") or []),
                    )
                except Exception as exc:  # 语义增强降级，绝不拖垮确定性审核。
                    payload = await self._store(
                        tenant_id=tenant_id, knowledge_base_id=knowledge_base_id, scope=scope,
                        snapshot_id=snapshot_id, input_id=input_id, mode=mode,
                        ontology_context_hash=ontology_hash, abox_payload=abox_payload, abox_hash=abox_hash,
                        status=STATUS_UNAVAILABLE, result={}, conflicts=[],
                        error_code="ontology_realization_unavailable",
                        error_message=str(exc)[:500],
                    )
            items.append(payload)
            by_document[str(item.get("document_id") or input_id)] = self._document_summary(
                payload, mode, config,
            )
        return {"mode": mode, "items": items, "by_document": by_document}

    @staticmethod
    def _abox_assertions(
        *,
        snapshot_id: str,
        input_id: str,
        rows: list[LogicFactObservation],
        catalog: FactCatalog,
        mappings: dict[str, dict],
        min_confidence: float,
    ) -> list[dict]:
        assertions: list[dict] = []
        for row in rows:
            entry = catalog.get(row.fact_path)
            mapping = mappings.get(row.fact_path)
            if mapping is None and entry is not None and entry.ontology_kind in {"entity", "attribute"} and entry.entity:
                mapping = {
                    "class": entry.entity,
                    "individual_key": entry.entity,
                    "mapping_key": entry.path,
                }
            if mapping is None:
                continue
            if str(row.eligibility or "") != "qualified":
                continue
            if float(row.confidence or 0.0) < min_confidence:
                continue
            class_name = str(mapping.get("class") or mapping.get("class_name") or "")
            if not class_name:
                continue
            mapping_key = str(mapping.get("mapping_key") or row.fact_path.replace(".", "_"))
            individual_key = str(mapping.get("individual_key") or mapping_key)
            assertions.append({
                "individual_id": (
                    f"urn:jonex:logic:{snapshot_id}:{input_id}:{individual_key}:0"
                ),
                "class": class_name,
                "fact_path": row.fact_path,
                "observation_id": row.id,
            })
        return assertions

    @staticmethod
    def _document_summary(payload: dict, mode: str, config: dict) -> dict:
        conflicts = list(payload.get("conflicts") or [])
        enabled = {str(code) for code in (config.get("enabled_conflict_codes") or [])}
        assist = bool(
            mode == MODE_ASSIST
            and payload.get("status") == STATUS_SUCCEEDED
            and any(str(item.get("code") or "") in enabled for item in conflicts)
        )
        return {
            "id": payload.get("id"),
            "mode": mode,
            "status": payload.get("status"),
            "entities": ((payload.get("result") or {}).get("entities") or []),
            "explanations": ((payload.get("result") or {}).get("explanations") or []),
            "conflicts": conflicts,
            "assist": assist,
            "error_code": payload.get("error_code") or "",
            "error_message": payload.get("error_message") or "",
        }

    async def _store(
        self,
        *,
        tenant_id: str,
        knowledge_base_id: str,
        scope: str,
        snapshot_id: str,
        input_id: str,
        mode: str,
        ontology_context_hash: str,
        abox_payload: dict,
        abox_hash: str,
        status: str,
        result: dict,
        conflicts: list[dict],
        error_code: str = "",
        error_message: str = "",
    ) -> dict:
        async with self._session_cm() as session:
            repo = OntologyEnrichmentRepository(session)
            existing = await repo.get_existing(
                tenant_id,
                snapshot_id=snapshot_id,
                document_input_id=input_id,
                ontology_context_hash=ontology_context_hash,
                abox_hash=abox_hash,
                mode=mode,
                enrichment_version=ENRICHMENT_VERSION,
            )
            if existing is not None:
                return existing.to_dict(with_payload=True)
            now = datetime.now()
            row = LogicOntologyEnrichment(
                id=uuid.uuid4().hex,
                snapshot_id=snapshot_id,
                document_input_id=input_id,
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                scope=scope,
                mode=mode,
                status=status,
                ontology_context_hash=ontology_context_hash,
                tbox_version=str((result.get("tbox_manifest") or {}).get("schema_fingerprint") or ""),
                tbox_hash=str(
                    (result.get("tbox_manifest") or {}).get("tbox_hash")
                    or (result.get("tbox_manifest") or {}).get("axiom_fingerprint")
                    or ""
                ),
                tbox_manifest=result.get("tbox_manifest") or {},
                reasoner_engine=str(result.get("reasoner_engine") or ""),
                reasoner_version=str(result.get("reasoner_version") or ""),
                abox_payload_json=abox_payload,
                abox_hash=abox_hash,
                result_json=result or {},
                result_hash=_sha(result or {}),
                conflicts_json=conflicts,
                enrichment_version=ENRICHMENT_VERSION,
                started_at=now,
                finished_at=now,
                error_code=error_code,
                error_message=error_message,
            )
            session.add(row)
            await session.commit()
            return row.to_dict(with_payload=True)


__all__ = [
    "DEFAULT_MIN_CONFIDENCE",
    "ENRICHMENT_VERSION",
    "OntologyEnrichmentService",
    "merge_assist_overall",
]
