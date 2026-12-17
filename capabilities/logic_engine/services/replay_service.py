"""回放：用某次运行的快照重算一遍，验证结论可复现（执行计划 §9 J7）。

回放**只读快照**：规则集取自 manifest 里冻结的 payload、输入取自副本对象、事实目录取自
manifest 记录的领域包。任何一项取不到就明确报出「无法回放」，绝不悄悄用当前配置凑一份结果。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import select

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import ResourceConflictError, ResourceNotFoundError
from jonex_core.common.object_storage import get_object_storage_for
from jonex_core.common.tenant import require_tenant

from ..fact_catalog import FactCatalog
from ..models.review_ledger import LogicReviewRun
from ..reader import READER_PROFILE_HASH
from ..fact_derivation import derive
from ..reader import _coerce
from ..reader_profiles import read_document
from ..models.review_ledger import LogicFactObservation
from ..repository.document_rule_plan_repository import DocumentRulePlanRepository
from ..repository.ontology_enrichment_repository import OntologyEnrichmentRepository
from ..repository.review_snapshot_repository import InputRepository, SnapshotRepository
from .planning_service import verify_plan_set
from ..ruleset_eval import FactObservation, evaluate_ruleset
from ..ruleset_ir import load_ruleset


def compare_decisions(original: dict, replayed: dict) -> dict:
    """逐文档逐规则比对，返回 {match, documents:[{document_id, diffs:[...]}]}。

    纯函数：只要 order 无关的判定签名相同就算一致 —— 回放要证明的是「同输入同规则，同结论」。
    """
    def signature(document: dict) -> dict:
        return {
            str(decision.get("rule_id")): (
                decision.get("decision"),
                decision.get("reason"),
            )
            for decision in document.get("decisions") or []
        }

    original_docs = {str(d.get("document_id")): d for d in original.get("documents") or []}
    replayed_docs = {str(d.get("document_id")): d for d in replayed.get("documents") or []}

    diffs: list[dict] = []
    for document_id in sorted(set(original_docs) | set(replayed_docs)):
        before = original_docs.get(document_id)
        after = replayed_docs.get(document_id)
        if before is None or after is None:
            diffs.append({
                "document_id": document_id,
                "kind": "document_missing",
                "in_original": before is not None,
                "in_replay": after is not None,
            })
            continue
        if before.get("overall") != after.get("overall"):
            diffs.append({
                "document_id": document_id,
                "kind": "overall_changed",
                "original": before.get("overall"),
                "replayed": after.get("overall"),
            })
        left, right = signature(before), signature(after)
        for rule_id in sorted(set(left) | set(right)):
            if left.get(rule_id) != right.get(rule_id):
                diffs.append({
                    "document_id": document_id,
                    "kind": "decision_changed",
                    "rule_id": rule_id,
                    "original": list(left.get(rule_id) or []),
                    "replayed": list(right.get(rule_id) or []),
                })
    return {"match": not diffs, "diffs": diffs}


class ReviewReplayService:
    """按快照重算。不写账本、不改原 run —— 只产出一条 kind=replay 的对比记录。"""

    def __init__(
        self,
        *,
        session_cm=get_db_session,
        storage_for=get_object_storage_for,
    ) -> None:
        self._session_cm = session_cm
        self._storage_for = storage_for

    async def _load_ledger_observations(self, run_id: str) -> list[dict]:
        """取原 run 落账的事实（qualified 的那些），用于回放复用。"""
        async with self._session_cm() as session:
            rows = (await session.execute(
                select(LogicFactObservation).where(
                    LogicFactObservation.run_id == run_id,
                    LogicFactObservation.eligibility == "qualified",
                ),
            )).scalars().all()
        return [
            {
                "document_input_id": row.document_input_id,
                "fact_path": row.fact_path,
                "raw_value": row.raw_value,
                "confidence": row.confidence,
            }
            for row in rows
        ]

    async def replay(self, tenant_id: str, run_id: str) -> dict:
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            run = await session.get(LogicReviewRun, run_id)
            if run is None or run.tenant_id != tenant_id:
                raise ResourceNotFoundError(
                    message=f"审查运行不存在: {run_id}", details={"run_id": run_id},
                )
            snapshot = await SnapshotRepository(session).get_scoped(tenant_id, run.snapshot_id)
            if snapshot is None:
                raise ResourceNotFoundError(
                    message=f"快照不存在: {run.snapshot_id}",
                    details={"snapshot_id": run.snapshot_id},
                )
            manifest = snapshot.manifest_json or {}
            # 回放同样复核计划集合：计划被删/改过就拒绝回放
            plan_rows = await DocumentRulePlanRepository(session).list_by_snapshot(snapshot.id)
            verify_plan_set(manifest, [row.to_dict(with_entries=True) for row in plan_rows])
            enrichment_rows = await OntologyEnrichmentRepository(session).list_by_snapshot(
                tenant_id, snapshot.id,
            )
            frozen_enrichments = [row.to_dict(with_payload=True) for row in enrichment_rows]
            inputs = await InputRepository(session).list_by_snapshot(snapshot.id)
            original = run.to_dict()

        ruleset_meta = manifest.get("ruleset") or {}
        frozen_payload = ruleset_meta.get("payload") or {}
        if not frozen_payload:
            raise ResourceConflictError(
                message="该快照未冻结规则集，无法回放（早期快照只记了 id/hash）",
                details={"snapshot_id": snapshot.id, "run_id": run_id},
            )
        ruleset = load_ruleset(frozen_payload)
        catalog = FactCatalog.from_dict(manifest.get("review_fact_catalog"))
        constants = (manifest.get("domain_package") or {}).get("constants") or {}
        documents: list[dict] = []
        # 回放的契约是「规则与判定可复现」，不是「再抽一次事实」。
        # 语义档 reader 每次调 LLM 天然有抖动（实测同一快照能差 19 处），
        # 所以这里直接复用原 run 落在账本里的观测；只有账本里没有观测时才回退重跑 reader。
        ledger_observations = await self._load_ledger_observations(run_id)
        used_profile = (original.get("summary") or {}).get("stats", {}).get("reader") or READER_PROFILE_HASH

        if ledger_observations:
            grouped: dict[str, dict[str, FactObservation]] = {}
            for row in ledger_observations:
                entry = catalog.get(row["fact_path"])
                value = _coerce(row["raw_value"], entry.value_type) if entry else row["raw_value"]
                if value is None:
                    continue
                grouped.setdefault(row["document_input_id"], {})[row["fact_path"]] = FactObservation(
                    path=row["fact_path"], value=value,
                    confidence=float(row["confidence"] or 1.0), qualified=True,
                )
            names = {item.id: item for item in inputs}
            for document_input_id, observations in grouped.items():
                evaluation = evaluate_ruleset(ruleset, observations, constants)
                meta = names.get(document_input_id)
                documents.append({
                    "document_id": (meta.document_id if meta else document_input_id),
                    "file_name": (meta.file_name if meta else ""),
                    "observations": len(observations),
                    "overall": evaluation.overall,
                    "decisions": [
                        {"rule_id": d.rule_id, "decision": d.decision, "reason": d.reason}
                        for d in evaluation.decisions
                    ],
                })
            used_profile = f"reused-ledger:{used_profile}"

        issues: list[dict] = []
        for item in ([] if ledger_observations else inputs):
            key = item.input_key or ""
            if not key:
                issues.append({"code": "input_key_missing", "document_id": item.document_id})
                continue
            try:
                data = await self._storage_for(item.input_backend or "local").get_bytes(key)
            except Exception as exc:
                issues.append({
                    "code": "input_read_failed",
                    "document_id": item.document_id,
                    "message": str(exc)[:200],
                })
                continue
            profile = (original.get("summary") or {}).get("stats", {}).get("reader") or READER_PROFILE_HASH
            result, used_profile = read_document(
                data.decode("utf-8", errors="replace"),
                catalog,
                profile=profile,
                document_input_id=item.id,
                content_sha256=item.content_sha256 or "",
            )
            observations = {obs.path: obs for obs in result.observations}
            observations, _derived = derive(observations, catalog)
            evaluation = evaluate_ruleset(ruleset, observations, constants)
            documents.append({
                "document_id": item.document_id,
                "file_name": item.file_name,
                "observations": len(result.observations),
                "overall": evaluation.overall,
                "decisions": [
                    {"rule_id": d.rule_id, "decision": d.decision, "reason": d.reason}
                    for d in evaluation.decisions
                ],
            })

        comparison = compare_decisions(original.get("summary") or {}, {"documents": documents})

        replay_run_id = uuid.uuid4().hex
        async with self._session_cm() as session:
            session.add(LogicReviewRun(
                id=replay_run_id,
                tenant_id=tenant_id,
                knowledge_base_id=original.get("knowledge_base_id") or snapshot.knowledge_base_id,
                batch_id=original.get("batch_id") or "",
                job_id=original.get("job_id") or "",
                snapshot_id=snapshot.id,
                status="succeeded",
                overall=(documents[0]["overall"] if len(documents) == 1 else ""),
                summary_json={
                    "kind": "replay",
                    "replay_of": run_id,
                    "match": comparison["match"],
                    "documents": documents,
                    "issues": issues,
                    "ruleset_source": "snapshot",
                    "ontology_enrichments": frozen_enrichments,
                    "reader": used_profile,
                },
                kind="replay",
                replay_of=run_id,
                replay_match=comparison["match"],
                created_at=datetime.now(),
            ))
            await session.commit()

        return {
            "replayed": True,
            "replay_run_id": replay_run_id,
            "replay_of": run_id,
            "match": comparison["match"],
            "diffs": comparison["diffs"],
            "documents": len(documents),
            "ontology_enrichments": len(frozen_enrichments),
            "issues": issues,
        }
