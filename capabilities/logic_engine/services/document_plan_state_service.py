"""文档当前态：把「最近一次冻结的计划」与「现在生效的配置」摆在一起比（执行计划 §11 R9）。

R9 的硬要求（也是这一层的存在理由）：`plan_stale` 只能由**同一函数**产出 —— 文件页清单与
文件详情各判一次的结果是"同一份文档在两个页面 stale 状态不一样"，那比没有这个标记更糟。

四个原因（文档里就这四个，不再加）：

```text
classification      最近 plan 的分类快照 ≠ 当前 confirmed 分类
resolved_release    最近 plan 的 resolved release ≠ 当前 published resolved release
applicability       最近 plan 的 applicability revision ≠ 当前 active revision
version             最近 plan 的 document_version_no ≠ 当前文档版本
```

"从没审过"不是 stale 原因，是独立状态 `never_reviewed`：把没跑过的文档说成"过期"会让人
以为它有过结论。
"""

from __future__ import annotations

from typing import Optional

from sqlalchemy import select

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import ResourceNotFoundError
from jonex_core.common.tenant import require_tenant

from ..clients.knowledge_base_client import KnowledgeBaseClient
from .document_service import LogicDocumentService
from ..models.document_rule_plan import LogicDocumentRulePlan
from ..models.fact_decision import LogicFactDecision
from ..models.review_ledger import LogicFactObservation, LogicReviewRun
from ..repository.review_snapshot_repository import InputRepository
from .applicability_service import get_current_ruleset_state
from .fact_decision_service import apply_decisions
from .classification_service import DocumentClassificationService

STALE_CLASSIFICATION = "classification"
STALE_RESOLVED_RELEASE = "resolved_release"
STALE_APPLICABILITY = "applicability"
STALE_VERSION = "version"

STALE_REASONS = (STALE_CLASSIFICATION, STALE_RESOLVED_RELEASE, STALE_APPLICABILITY, STALE_VERSION)

STATUS_NEVER_REVIEWED = "never_reviewed"
STATUS_FRESH = "fresh"
STATUS_STALE = "stale"


def stale_reasons_of(*, plan: Optional[dict], current: dict) -> list[str]:
    """最近一次冻结的计划 vs 当前配置。没有 plan 返回空（那是 never_reviewed）。"""
    if not plan:
        return []
    reasons: list[str] = []
    frozen_classification = (plan.get("classification_snapshot") or {})
    current_classification = (current or {}).get("classification") or {}
    frozen_codes = sorted(str(code) for code in frozen_classification.get("category_codes") or [])
    current_codes = sorted(str(code) for code in current_classification.get("category_codes") or [])
    if (
        str(frozen_classification.get("status") or "") != str(current_classification.get("status") or "")
        or frozen_codes != current_codes
    ):
        reasons.append(STALE_CLASSIFICATION)
    if str(plan.get("resolved_ruleset_release_id") or "") != str(
        (current or {}).get("resolved_ruleset_release_id") or ""
    ):
        reasons.append(STALE_RESOLVED_RELEASE)
    if str(plan.get("applicability_revision_id") or "") != str(
        (current or {}).get("applicability_revision_id") or ""
    ):
        reasons.append(STALE_APPLICABILITY)
    if int(plan.get("document_version_no") or 0) != int((current or {}).get("version_no") or 0):
        reasons.append(STALE_VERSION)
    return reasons


def plan_state_of(*, plan: Optional[dict], current: dict) -> dict:
    """清单与详情共用的那一个判定：状态 + 原因 + 两侧指针。"""
    if not plan:
        return {
            "plan_state": STATUS_NEVER_REVIEWED,
            "plan_stale": False,
            "stale_reasons": [],
        }
    reasons = stale_reasons_of(plan=plan, current=current)
    return {
        "plan_state": STATUS_STALE if reasons else STATUS_FRESH,
        "plan_stale": bool(reasons),
        "stale_reasons": reasons,
    }


def _document_run(run: Optional[dict], document_id: str) -> Optional[dict]:
    """把"整批 run"收敛成"这份材料的运行结果"：overall 取该文档自己的结论。

    批次级 overall 是所有文档的汇总，直接展示会让"通过的那份"也显示待复核。
    """
    if not run:
        return None
    per_document = (run.get("documents") or {}).get(document_id) or ""
    counts = (run.get("decision_counts") or {}).get(document_id) or {}
    return {**run, "overall": per_document or run.get("overall") or "", "counts": counts}


class DocumentPlanStateService:
    """按 (KB, scope) 汇总文档的当前态；只读。"""

    def __init__(
        self,
        *,
        session_cm=get_db_session,
        kb_client: Optional[KnowledgeBaseClient] = None,
        documents: Optional[LogicDocumentService] = None,
        classification: Optional[DocumentClassificationService] = None,
    ) -> None:
        self._session_cm = session_cm
        self._kb = kb_client or KnowledgeBaseClient()
        self._documents = documents or LogicDocumentService(session_cm=session_cm)
        self._classification = classification or DocumentClassificationService(session_cm=session_cm)

    async def _current_pointers(self, tenant_id: str, knowledge_base_id: str, scope: str) -> dict:
        state = await get_current_ruleset_state(
            tenant_id, knowledge_base_id, scope, session_cm=self._session_cm,
        )
        release = (state.get("resolved_ruleset_release") or {}) if isinstance(state, dict) else {}
        revision = (state.get("applicability_revision") or {}) if isinstance(state, dict) else {}
        return {
            "resolved_ruleset_release_id": str((release or {}).get("id") or ""),
            "resolved_ruleset_hash": str((release or {}).get("ruleset_hash") or ""),
            "applicability_revision_id": str((revision or {}).get("id") or ""),
            "applicability_revision_hash": str((revision or {}).get("applicability_revision_hash") or ""),
        }

    async def _latest_plans(self, tenant_id: str, knowledge_base_id: str, scope: str) -> dict[str, dict]:
        """每个文档最近一次冻结的计划（跨快照、跨批次）。"""
        async with self._session_cm() as session:
            rows = (await session.execute(
                select(LogicDocumentRulePlan)
                .where(
                    LogicDocumentRulePlan.tenant_id == tenant_id,
                    LogicDocumentRulePlan.knowledge_base_id == knowledge_base_id,
                    LogicDocumentRulePlan.scope == scope,
                )
                .order_by(LogicDocumentRulePlan.created_at.desc())
            )).scalars().all()
        latest: dict[str, dict] = {}
        for row in rows:
            if row.document_id in latest:
                continue  # 已按时间倒序：第一次见到的就是最近一次
            latest[row.document_id] = row.to_dict(with_entries=True)
        return latest

    async def _latest_runs(self, tenant_id: str, snapshot_ids: list[str]) -> dict[str, dict]:
        if not snapshot_ids:
            return {}
        async with self._session_cm() as session:
            rows = (await session.execute(
                select(LogicReviewRun)
                .where(
                    LogicReviewRun.tenant_id == tenant_id,
                    LogicReviewRun.snapshot_id.in_(snapshot_ids),
                    # 只看真正的审查 run：回放 run 的 summary 里没有 used_facts，
                    # 拿它当"最近一次运行"会让文件详情的证据列全空（踩过）
                    LogicReviewRun.kind == "review",
                )
                .order_by(LogicReviewRun.created_at.desc())
            )).scalars().all()
        decisions = await self._decisions_by_run(tenant_id, [row.id for row in rows])
        runs: dict[str, dict] = {}
        for row in rows:
            if row.snapshot_id in runs:
                continue
            # 每份文档自己的结论（pass / reject / manual_review）在 summary 里；
            # run.overall 是整批汇总，直接拿它当材料结果会让"通过的那份"也显示待复核。
            # 人工改判必须在这里就叠加：否则材料列表永远显示"待复核"，
            # 报告页却已经按改判显示了 —— 同一个 run 两处口径。
            summary = apply_decisions(
                (row.summary_json or {}), decisions.get(row.id) or [],
            )
            per_document = {
                str(item.get("document_id") or ""): str(item.get("overall") or "")
                for item in (summary.get("documents") or [])
                if isinstance(item, dict) and item.get("document_id")
            }
            # 每份文档的规则结论计数（通过/不通过/待复核/不适用）：材料列表要显示
            # 「异常 N 项」，只有一个 overall 词给不出数量
            decision_counts: dict[str, dict[str, int]] = {}
            for item in (summary.get("documents") or []):
                if not isinstance(item, dict) or not item.get("document_id"):
                    continue
                counts: dict[str, int] = {}
                for decision in item.get("decisions") or []:
                    key = str((decision or {}).get("decision") or "")
                    if key:
                        counts[key] = counts.get(key, 0) + 1
                decision_counts[str(item.get("document_id"))] = counts
            # 抽取口径（确定性档 / 补抽条数）在 run 的 stats 里：材料详情要能回答
            # "这条事实是确定性读到的还是模型补抽的"
            stats = summary.get("stats") or {}
            overall = row.overall
            if decisions.get(row.id):
                states = [
                    str(item.get("overall") or "")
                    for item in (summary.get("documents") or [])
                    if isinstance(item, dict)
                ]
                if "reject" in states:
                    overall = "reject"
                elif "manual_review" in states:
                    overall = "manual_review"
                elif states:
                    overall = "pass"
            runs[row.snapshot_id] = {
                "run_id": row.id,
                "kind": row.kind or "review",
                "status": row.status,
                "overall": overall,
                "documents": per_document,
                "decision_counts": decision_counts,
                "reader": stats.get("reader") or "",
                "readers": stats.get("readers") or {},
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
        return runs

    async def _decisions_by_run(self, tenant_id: str, run_ids: list[str]) -> dict[str, list[dict]]:
        """一次把这些 run 的改判事件取齐（按 run 分组），避免逐 run 查库。"""
        if not run_ids:
            return {}
        async with self._session_cm() as session:
            rows = (await session.execute(
                select(LogicFactDecision)
                .where(
                    LogicFactDecision.tenant_id == tenant_id,
                    LogicFactDecision.run_id.in_(run_ids),
                )
                .order_by(LogicFactDecision.created_at.asc())
            )).scalars().all()
        grouped: dict[str, list[dict]] = {}
        for row in rows:
            grouped.setdefault(row.run_id, []).append(row.to_dict())
        return grouped

    async def list_documents(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        *,
        scope: str,
        folder_id: str = "",
    ) -> dict:
        """该 KB 的全部文档（含从未审查的），每个带当前态。"""
        tenant_id = require_tenant(tenant_id)
        scope = str(scope or "").strip()
        # 文件清单读规则引擎自己的文件表（不再问 KB 要），这样页面与执行侧看的是同一份数据
        documents = list(await self._documents.list_documents(
            tenant_id, knowledge_base_id, folder_id=folder_id,
        ) or [])
        pointers = await self._current_pointers(tenant_id, knowledge_base_id, scope)
        plans = await self._latest_plans(tenant_id, knowledge_base_id, scope)
        runs = await self._latest_runs(
            tenant_id, sorted({str(plan.get("snapshot_id") or "") for plan in plans.values()} - {""}),
        )

        items: list[dict] = []
        counts = {
            STATUS_FRESH: 0, STATUS_STALE: 0, STATUS_NEVER_REVIEWED: 0,
        }
        for document in documents:
            document_id = str(document.get("id") or "")
            if not document_id:
                continue
            version_no = document.get("version_no")
            plan = plans.get(document_id)
            classification = await self._classification.get_classification(
                tenant_id, knowledge_base_id, scope, document_id, version_no=version_no,
            ) if scope else {"status": "", "category_codes": []}
            current = {
                **pointers,
                "classification": {
                    "status": str(classification.get("status") or ""),
                    "category_codes": sorted(
                        str(code) for code in classification.get("category_codes") or []
                    ),
                },
                "version_no": version_no,
            }
            state = plan_state_of(plan=plan, current=current)
            counts[state["plan_state"]] = counts.get(state["plan_state"], 0) + 1
            items.append({
                "document_id": document_id,
                "file_name": str(document.get("file_name") or ""),
                "version_no": version_no,
                "folder_id": str(document.get("folder_id") or ""),
                "classification": current["classification"],
                "frozen_classification": (plan or {}).get("classification_snapshot") or None,
                "plan_id": (plan or {}).get("id"),
                "plan_status": (plan or {}).get("plan_status"),
                "plan_created_at": (plan or {}).get("created_at"),
                "document_version_no": (plan or {}).get("document_version_no"),
                "resolved_ruleset_hash": (plan or {}).get("resolved_ruleset_hash"),
                "resolved_ruleset_release_id": (plan or {}).get("resolved_ruleset_release_id"),
                "applicability_revision_id": (plan or {}).get("applicability_revision_id"),
                "last_run": _document_run(
                    runs.get(str((plan or {}).get("snapshot_id") or "")), document_id,
                ),
                **state,
            })
        items.sort(key=lambda item: (item["plan_state"] != STATUS_STALE, item["document_id"]))
        return {
            "knowledge_base_id": knowledge_base_id,
            "scope": scope,
            "folder_id": folder_id,
            "document_count": len(items),
            "counts": counts,
            "current": pointers,
            "documents": items,
        }

    async def get_document(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        *,
        scope: str,
        document_id: str,
    ) -> dict:
        """文件详情：当前 vs 冻结两侧 + 计划 entries + 最近一次运行的决策与证据。"""
        tenant_id = require_tenant(tenant_id)
        scope = str(scope or "").strip()
        document = await self._documents.get_document(tenant_id, document_id)
        if not document:
            raise ResourceNotFoundError(
                message=f"文档不存在: {document_id}",
                details={"knowledge_base_id": knowledge_base_id, "document_id": document_id},
            )
        version_no = document.get("version_no")
        pointers = await self._current_pointers(tenant_id, knowledge_base_id, scope)
        plans = await self._latest_plans(tenant_id, knowledge_base_id, scope)
        plan = plans.get(document_id)
        classification = await self._classification.get_classification(
            tenant_id, knowledge_base_id, scope, document_id, version_no=version_no,
        ) if scope else {"status": "", "category_codes": []}
        current = {
            **pointers,
            "classification": {
                "status": str(classification.get("status") or ""),
                "category_codes": sorted(str(code) for code in classification.get("category_codes") or []),
            },
            "version_no": version_no,
        }
        state = plan_state_of(plan=plan, current=current)
        snapshot_id = str((plan or {}).get("snapshot_id") or "")
        runs = await self._latest_runs(tenant_id, [snapshot_id] if snapshot_id else [])
        run = _document_run(runs.get(snapshot_id), document_id)
        return {
            "knowledge_base_id": knowledge_base_id,
            "scope": scope,
            "document": {
                "document_id": document_id,
                "file_name": str(document.get("file_name") or ""),
                "version_no": version_no,
                "folder_id": str(document.get("folder_id") or ""),
            },
            "current": current,
            "frozen": {
                "plan_id": (plan or {}).get("id"),
                "snapshot_id": (plan or {}).get("snapshot_id"),
                "plan_status": (plan or {}).get("plan_status"),
                "plan_hash": (plan or {}).get("plan_hash"),
                "document_version_no": (plan or {}).get("document_version_no"),
                "resolved_ruleset_release_id": (plan or {}).get("resolved_ruleset_release_id"),
                "resolved_ruleset_hash": (plan or {}).get("resolved_ruleset_hash"),
                "applicability_revision_id": (plan or {}).get("applicability_revision_id"),
                "applicability_revision_hash": (plan or {}).get("applicability_revision_hash"),
                "classification": (plan or {}).get("classification_snapshot"),
            } if plan else None,
            "entries": (plan or {}).get("entries") or [],
            "last_run": run,
            "decisions": await self._decisions(
                tenant_id, run.get("run_id") if run else None, document_id,
            ),
            **state,
        }

    async def _decisions(
        self, tenant_id: str, run_id: Optional[str], document_id: str,
    ) -> list[dict]:
        """最近一次运行里这份文档的规则结论 + 用到的证据额度（R9 文件详情要摊开给人看）。

        人工改判在这里也叠加（否则结果页点完「通过」刷新后还是「待复核」）。
        """
        if not run_id:
            return []
        async with self._session_cm() as session:
            run = await session.get(LogicReviewRun, run_id)
            if run is None:
                return []
            summary = run.summary_json or {}
            event_rows = (await session.execute(
                select(LogicFactDecision)
                .where(
                    LogicFactDecision.tenant_id == tenant_id,
                    LogicFactDecision.run_id == run_id,
                )
                .order_by(LogicFactDecision.created_at.asc())
            )).scalars().all()
            if event_rows:
                summary = apply_decisions(summary, [row.to_dict() for row in event_rows])
            document = next(
                (doc for doc in summary.get("documents") or []
                 if str(doc.get("document_id")) == document_id),
                None,
            )
            if document is None:
                return []
            decisions = list(document.get("decisions") or [])
            quotes = await self._evidence_quotes(
                session, str(run.snapshot_id or ""), document_id,
                {path for decision in decisions for path in decision.get("used_facts") or []},
            )
        return [
            {
                **decision,
                "evidence": [
                    {"fact_path": path, **(quotes.get(path) or {})}
                    for path in decision.get("used_facts") or []
                ],
            }
            for decision in decisions
        ]

    async def _evidence_quotes(
        self, session, snapshot_id: str, document_id: str, paths: set[str],
    ) -> dict[str, dict]:
        if not snapshot_id or not paths:
            return {}
        inputs = await InputRepository(session).list_by_snapshot(snapshot_id)
        input_row = next(
            (row for row in inputs if str(row.document_id) == document_id), None,
        )
        if input_row is None:
            return {}
        rows = (await session.execute(
            select(LogicFactObservation).where(
                LogicFactObservation.snapshot_id == snapshot_id,
                LogicFactObservation.document_input_id == input_row.id,
                LogicFactObservation.fact_path.in_(sorted(paths)),
            ).order_by(LogicFactObservation.observation_ordinal)
        )).scalars().all()
        quotes: dict[str, dict] = {}
        for row in rows:
            evidence = row.evidence_json if isinstance(row.evidence_json, dict) else {}
            locator = evidence.get("locator") if isinstance(evidence.get("locator"), dict) else {}
            span = locator.get("text_span") if isinstance(locator.get("text_span"), dict) else {}
            quotes[row.fact_path] = {
                "quote": str(span.get("quote") or evidence.get("quote") or ""),
                "value": row.normalized_value if row.normalized_value is not None else row.raw_value,
                "eligibility": row.eligibility,
                "eligibility_reason": row.eligibility_reason or "",
            }
        return quotes


__all__ = [
    "DocumentPlanStateService",
    "STALE_APPLICABILITY",
    "STALE_CLASSIFICATION",
    "STALE_REASONS",
    "STALE_RESOLVED_RELEASE",
    "STALE_VERSION",
    "STATUS_FRESH",
    "STATUS_NEVER_REVIEWED",
    "STATUS_STALE",
    "plan_state_of",
    "stale_reasons_of",
]
