"""审查执行：快照 → 输入副本 → 证据物化 → 计划校验 → RuleSet 求值 → 账本 + 报告
（执行计划 §3.4、§9 R7）。

执行分成四段，每段都是 job 上的一个可重试状态：

```text
capturing_inputs → materializing_evidence → planning → running
```

前一段做完的东西后一段只读不改（快照、观测、计划行），所以某一段抛错时，
重试按同一份快照从**失败的那一段**续跑：已到 planning 的 job 不再调 capture，
已物化的证据不再重跑 reader。这是「重试不产生第二套口径」的落地方式。

执行不写 Neo4j、不写 KB 的表；产物只有 append-only 账本与运行汇总。
"""

from __future__ import annotations

import os
import uuid

from datetime import datetime
from typing import Optional

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import ResourceConflictError, ResourceNotFoundError
from jonex_core.common.object_storage import get_object_storage_for

from ..fact_catalog import FactCatalog, referenced_fact_paths
from ..job_state import (
    STATUS_MATERIALIZING_EVIDENCE,
    STATUS_PLANNING,
    STATUS_RUNNING,
    STATUS_ENRICHING_ONTOLOGY,
    resume_stage,
    stage_rank,
)
from ..models.review_ledger import LogicReviewRun, LogicRuleEvaluation
from ..reader import READER_PROFILE_HASH
from ..repository.logic_config_repository import (
    ReviewProfileRepository,
    DomainRepository,
    RegulationRepository,
)
from ..repository.review_queue_repository import ReviewJobRepository
from ..ruleset_eval import evaluate_ruleset
from ..ruleset_ir import RuleSet, load_ruleset
from .capture_service import ReviewCaptureService, load_frozen_context
from .evidence_service import ReviewEvidenceService
from .planning_service import (
    document_outcome,
    load_plans,
    verify_plan_set,
)
from .review_ontology_projection import build_review_instances


ENHANCEMENT_ENV = "LOGIC_ONTOLOGY_ENHANCEMENT_ENABLED"


def _enhancement_enabled() -> bool:
    """只读本体增强解释的开关（默认开：它只展示语义依据，不参与判定）。"""
    import os

    return str(os.getenv(ENHANCEMENT_ENV, "true")).strip().lower() in ("1", "true", "yes", "on")


def build_ontology_explanation(manifest: dict) -> dict:
    """从快照 manifest 装配只读解释：**不改结论**，只是把语义依据摊开给人看。"""
    if not _enhancement_enabled():
        return {"enabled": False}
    semantic = (manifest or {}).get("semantic_context") or {}
    return {
        "enabled": True,
        "note": "只读：本体语义仅用于解释，不覆盖 reader 事实、不改变自动结论",
        "semantic_fingerprint": semantic.get("semantic_fingerprint") or "",
        "axiom_fingerprint": semantic.get("axiom_fingerprint") or "",
        "rule_fingerprint": semantic.get("rule_fingerprint") or "",
        "fact_catalog_hash": semantic.get("fact_catalog_hash") or "",
        "canonicalizer_version": semantic.get("canonicalizer_version") or "",
        "counts": semantic.get("counts") or {},
    }


def _sha(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


class ReviewExecutionService:
    """跑一次审查：捕获 → 物化 → 计划校验 → 求值 → 落账本。"""

    def __init__(
        self,
        *,
        session_cm=get_db_session,
        capture: Optional[ReviewCaptureService] = None,
        evidence: Optional[ReviewEvidenceService] = None,
        enrichment: Optional[object] = None,
        queue: Optional[object] = None,
        storage_for=get_object_storage_for,
    ) -> None:
        self._session_cm = session_cm
        self._capture = capture or ReviewCaptureService()
        self._evidence = evidence or ReviewEvidenceService(
            session_cm=session_cm, storage_for=storage_for,
        )
        self._enrichment = enrichment
        self._queue = queue
        self._storage_for = storage_for

    def _queue_service(self):
        if self._queue is None:
            from .review_queue_service import ReviewQueueService

            self._queue = ReviewQueueService(session_cm=self._session_cm)
        return self._queue

    def _enrichment_service(self):
        if self._enrichment is None:
            from .ontology_enrichment_service import OntologyEnrichmentService

            self._enrichment = OntologyEnrichmentService(session_cm=self._session_cm)
        return self._enrichment

    async def _load_job(self, job_id: str) -> dict:
        async with self._session_cm() as session:
            row = await ReviewJobRepository(session).get_by_id_shared(job_id)
            if row is None:
                raise ResourceNotFoundError(message=f"job 不存在: {job_id}", details={"job_id": job_id})
            payload = row.to_dict()
            # to_dict 面向 api 不暴露 tenant_id，但读快照要按租户收口，内部补一份
            payload["tenant_id"] = row.tenant_id
            return payload

    async def _frozen_context(self, job: dict) -> Optional[dict]:
        """按 job.snapshot_id 直读冻结件；没有快照返回 None。

        这是「已到 planning 就不再调 capture」的落点：捕获阶段做完之后，
        快照、输入副本、分类与计划行都已经在库里，再进一次捕获纯属浪费，
        而且一旦重新冻结就会产出第二套口径。
        """
        snapshot_id = str(job.get("snapshot_id") or "")
        if not snapshot_id:
            return None
        return await load_frozen_context(
            self._session_cm, snapshot_id, tenant_id=job["tenant_id"],
        )

    async def execute(
        self, job_id: str, lease_id: str, *, start_stage: Optional[str] = None,
    ) -> dict:
        queue = self._queue_service()
        job = await self._load_job(job_id)
        stage = resume_stage(start_stage or job.get("stage"))

        async def goto(target: str) -> None:
            """只往前走：重试时不会把已经跑过的阶段写回去。"""
            nonlocal stage
            if stage_rank(stage) < stage_rank(target):
                await queue.enter_stage(job_id, lease_id, target)
                stage = target

        # ── 阶段 1：冻结输入 ────────────────────────────────────────────────
        captured = await self._frozen_context(job)
        if captured is None:
            captured = await self._capture.capture(job_id, lease_id)
        snapshot = captured.get("snapshot") or {}
        manifest = captured.get("manifest") or {}
        ontology_explanation = build_ontology_explanation(manifest)
        inputs = captured.get("inputs") or []
        issues = list(captured.get("issues") or [])
        if not snapshot.get("id"):
            return {"executed": False, "issues": issues, "stats": {}}

        tenant_id = snapshot["tenant_id"]
        kb_id = snapshot["knowledge_base_id"]
        ruleset_meta = snapshot.get("ruleset") or {}
        async with self._session_cm() as session:
            regulation = None
            if ruleset_meta.get("id"):
                regulation = await RegulationRepository(session).get_scoped(
                    tenant_id, ruleset_meta["id"],
                )
            scope = ruleset_meta.get("scope") or (regulation.scope if regulation is not None else "")

            # 规则集优先用冻结的那份：期间有人改规制并发布，也不能改变这次运行的口径。
            # 冻结正本是 manifest（capture 把 payload 写在那里）。
            frozen_ruleset = (manifest.get("ruleset") or {}).get("payload") or ruleset_meta.get("payload") or {}
            if frozen_ruleset:
                ruleset = load_ruleset(frozen_ruleset)
                ruleset_source = "snapshot"
            elif regulation is not None:
                ruleset = load_ruleset(regulation.ruleset or {})
                ruleset_source = "db"
            else:
                raise ResourceNotFoundError(
                    message="没有可执行的已发布规则集",
                    details={"knowledge_base_id": kb_id, "snapshot_id": snapshot["id"]},
                )

            domain = await DomainRepository(session).get_by_scope(tenant_id, kb_id, scope) if scope else None
            package = None
            # 审查方案：读优先 profile_id（切换期旧行只有 package_id）
            profile_id = (domain.profile_id or domain.package_id) if domain is not None else None
            if profile_id:
                package = await ReviewProfileRepository(session).get_by_id_shared(profile_id)
            if package is None and scope:
                package = await ReviewProfileRepository(session).latest_for_scope(tenant_id, scope)
            if package is None:
                raise ResourceNotFoundError(
                    message=f"领域包不存在: {scope}", details={"scope": scope},
                )
            catalog = FactCatalog.from_dict(manifest.get("review_fact_catalog"))
            constants = (manifest.get("domain_package") or {}).get("constants") or {}

        await goto(STATUS_MATERIALIZING_EVIDENCE)

        # ── 阶段 2：证据物化 ────────────────────────────────────────────────
        # run_id 在物化前定下来并写回 job：观测行的 run_id 列非空，重试必须沿用同一个，
        # 否则账本里会出现两批指向不同 run 的观测。
        run_id = str(job.get("run_id") or "") or uuid.uuid4().hex
        await queue.attach_run(job_id, lease_id, run_id)
        # 物化**每次都跑**，幂等由它自己保证（已有观测的输入直接复用，一条不写）：
        # 账本才是"这一步做完了没有"的权威。按 stage 跳过会踩两个坑 ——
        # 旧版本留下的 stage=planning/running 其实一条观测都没写（空报告记 succeeded），
        # 以及"读到了但零事实"的文档在续跑时被丢掉、文档结论被悄悄放宽。
        # 缺口补抽只针对「规则真正引用的事实」：required_paths 从冻结的规则集反推，
        # 因此同一份材料两次跑算出的缺口集合一致（可复算），不会时调时不调模型。
        required_paths = referenced_fact_paths(frozen_ruleset)
        materialized = await self._evidence.materialize(
            snapshot_id=snapshot["id"],
            run_id=run_id,
            inputs=inputs,
            catalog=catalog,
            tenant_id=tenant_id,
            knowledge_base_id=kb_id,
            required_paths=required_paths,
        )
        issues.extend(materialized.get("issues") or [])

        # ── 阶段 3：计划校验 ────────────────────────────────────────────────
        # 计划集合每次执行都复核（读写各校验一次是 R7 的硬要求）：它是只读校验，
        # 不因为「上次验过」就跳过，否则被删掉一行 plan 的快照能一路跑到求值。
        await goto(STATUS_PLANNING)
        plans = await load_plans(snapshot["id"], session_cm=self._session_cm)
        verify_plan_set(manifest, plans)
        plans_by_document = {str(plan["document_id"]): plan for plan in plans}

        # ── 阶段 4：求值 + 落账本 ───────────────────────────────────────────
        await goto(STATUS_RUNNING)
        existing_run = await self._load_run(run_id)
        if existing_run is not None:
            # 上一轮写完 run 但没走到 finish：同一个 run 直接复用，不重复求值
            return {
                "executed": True,
                "run": existing_run,
                "snapshot_id": snapshot["id"],
                "issues": issues,
                "overall": existing_run.get("overall"),
            }

        materials = await self._evidence.load(snapshot["id"], catalog)
        facts_by_input = materials.get("documents") or {}
        documents: list[dict] = []
        evaluation_rows: list[LogicRuleEvaluation] = []
        observation_total = 0
        reader_profile = READER_PROFILE_HASH
        # 审查完成后投影成本体实例（编译资产）用的载荷：按文档收集，run 落账后统一送 KB
        ontology_projections: list[dict] = []

        for item in inputs:
            input_id = str(item.get("id") or "")
            material = facts_by_input.get(input_id) or {}
            observations = material.get("observations") or {}
            observation_ids = material.get("ids") or {}
            document_id = item.get("document_id")
            if not input_id:
                issues.append({"code": "input_key_missing", "document_id": document_id})
                continue
            materialized_doc = (materialized.get("documents") or {}).get(input_id)
            if materialized_doc is None:
                # 物化阶段没能产出这份输入（副本读不到 / 解析文本缺失）：报告里不出现，
                # 与捕获阶段跳过它的口径一致。读到了但一条事实都没抽到的文档有记录、照样入报告。
                continue

            plan = plans_by_document.get(str(document_id or ""))
            if plan is None:
                # 快照缺这份文档的计划：manifest 校验通过但库里有洞 → 拒绝，不静默降级
                raise ResourceConflictError(
                    message="快照缺少该文档的规则计划，已拒绝执行（snapshot_corrupt）",
                    details={"code": "snapshot_corrupt", "document_id": document_id},
                )
            executables = {
                entry["rule_id"] for entry in plan.get("entries") or []
                if entry.get("status") == "executed"
            }
            # 只把 executed 的规则交给求值器：not_applicable / blocked 的规则不进求值，
            # 否则"不适用"规则的结论会混进文档结论里（no_applicable_rules 更不该调求值器）。
            active_rules = tuple(rule for rule in ruleset.rules if rule.id in executables)
            decisions: list = []
            evaluation = None
            if active_rules:
                active_ruleset = RuleSet(
                    id=ruleset.id, version=ruleset.version, status=ruleset.status,
                    rules=active_rules,
                )
                evaluation = evaluate_ruleset(active_ruleset, observations, constants)
                decisions = list(evaluation.decisions)

            for decision in decisions:
                evaluation_rows.append(LogicRuleEvaluation(
                    id=uuid.uuid4().hex,
                    run_id=run_id,
                    snapshot_id=snapshot["id"],
                    document_input_id=input_id,
                    rule_id=decision.rule_id,
                    rule_content_hash=_sha(decision.rule_id),
                    ruleset_hash=(snapshot.get("ruleset") or {}).get("hash") or "",
                    status=decision.decision,
                    action=ruleset_action(ruleset, decision.rule_id),
                    reason=decision.reason,
                    observation_ids=[
                        obs_id
                        for path in decision.used_facts
                        for obs_id in observation_ids.get(path, [])
                    ],
                    created_at=datetime.now(),
                ))

            observation_total += int(material.get("count") or len(observations))
            reader_profile = materialized_doc.get("reader") or reader_profile
            skipped_values = list(materialized_doc.get("skipped") or [])
            ontology_projections.append({
                "document_id": str(document_id or ""),
                "file_name": str(item.get("file_name") or ""),
                "instances": build_review_instances(
                    catalog, observations, file_name=str(item.get("file_name") or ""),
                ),
            })
            documents.append({
                "ontology_explanation": ontology_explanation,
                "document_id": document_id,
                "file_name": item.get("file_name"),
                "observations": int(material.get("count") or len(observations)),
                "skipped_values": skipped_values,
                "overall": document_outcome(
                    plan,
                    {decision.rule_id: decision.decision for decision in decisions},
                ),
                "plan_status": plan.get("plan_status"),
                "plan_id": plan.get("id"),
                "decisions": [
                    {"rule_id": d.rule_id, "decision": d.decision, "reason": d.reason,
                     "used_facts": list(d.used_facts)}
                    for d in decisions
                ],
            })

        # ── 阶段 5：可选 OWL 语义增强 ────────────────────────────────
        # 增强永远在确定性 RuleSet 之后运行。失败只写 unavailable，不把 job 变成失败。
        await goto(STATUS_ENRICHING_ONTOLOGY)
        try:
            enrichment = await self._enrichment_service().enrich(
                tenant_id=tenant_id,
                knowledge_base_id=kb_id,
                scope=scope,
                snapshot_id=snapshot["id"],
                manifest=manifest,
                inputs=inputs,
            )
        except Exception as exc:  # noqa: BLE001
            enrichment = {"mode": "off", "by_document": {}}
            issues.append({"code": "ontology_enrichment_unavailable", "message": str(exc)[:200]})
        for document in documents:
            semantic = (enrichment.get("by_document") or {}).get(
                str(document.get("document_id") or ""),
            )
            if not semantic:
                continue
            document["ontology_enrichment"] = semantic
            # assist 只能把基础 pass 升为人工复核；reject/manually_review 都不被覆盖。
            from .ontology_enrichment_service import merge_assist_overall
            merged_overall = merge_assist_overall(str(document.get("overall") or ""), semantic)
            if merged_overall != document.get("overall"):
                document["overall"] = merged_overall
                document["ontology_assist"] = True

        overalls = [doc["overall"] for doc in documents]
        if "reject" in overalls:
            overall = "reject"
        elif "manual_review" in overalls:
            overall = "manual_review"
        elif not overalls:
            overall = "empty"
        else:
            overall = "pass"

        summary = {
            "ontology_explanation": ontology_explanation,
            "documents": documents,
            "stats": {
                "documents": len(documents),
                "observations": observation_total,
                "evaluations": len(evaluation_rows),
                "ruleset_hash": (snapshot.get("ruleset") or {}).get("hash"),
                "ruleset_source": ruleset_source,
                "reader": reader_profile,
                # 两段式抽取的取证口径：确定性档抽了什么、为缺口调了几次模型、补出几条
                "readers": materialized.get("readers") or {},
                "stage": stage,
                "ontology_enrichment_mode": enrichment.get("mode") or "off",
                # 0 表示这四个阶段这一轮什么都没重写（整段从账本复用）
                "materialization_wrote_inputs": int(materialized.get("wrote_inputs") or 0),
            },
        }

        async with self._session_cm() as session:
            for row in evaluation_rows:
                session.add(row)
            run = LogicReviewRun(
                id=run_id,
                tenant_id=tenant_id,
                knowledge_base_id=kb_id,
                batch_id=snapshot["batch_id"],
                job_id=job_id,
                snapshot_id=snapshot["id"],
                status="succeeded",
                overall=overall,
                summary_json=summary,
            )
            session.add(run)
            await session.commit()
            run_payload = run.to_dict()

        # ── 阶段 6：合格事实 → 本体实例（编译资产）──────────────────────
        # 审查落账后把每份文档的合格观测投影成 KB 本体图里的实体实例；
        # 投影失败只记 issue，不回滚已完成的审查（结论在账本里，投影可重放）。
        try:
            from ..clients.knowledge_base_client import KnowledgeBaseClient

            kb_client = KnowledgeBaseClient()
            for projection in ontology_projections:
                if not projection["document_id"]:
                    continue
                await kb_client.project_logic_review_instances(
                    kb_id,
                    tenant_id=tenant_id,
                    document_id=projection["document_id"],
                    run_id=run_id,
                    file_name=projection["file_name"],
                    instances=projection["instances"],
                )
        except Exception as exc:  # noqa: BLE001
            issues.append({"code": "ontology_projection_failed", "message": str(exc)[:200]})

        return {
            "executed": True,
            "run": run_payload,
            "snapshot_id": snapshot["id"],
            "issues": issues,
            "overall": overall,
        }

    async def _load_run(self, run_id: str) -> Optional[dict]:
        async with self._session_cm() as session:
            row = await session.get(LogicReviewRun, run_id)
            return row.to_dict() if row is not None else None


def ruleset_action(ruleset, rule_id: str) -> str:
    for rule in ruleset.rules:
        if rule.id == rule_id:
            return rule.action
    return ""
