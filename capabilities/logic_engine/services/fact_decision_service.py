"""人工改判：只追加事件，报告展示时叠加（执行计划 §9 J7）。

边界：**自动结论永不被改写**。账本里记的仍是机器判定，人工改判是另一条事件流；
报告读出来时按「最新事件优先」叠加，并标注 decided_by / reason，审的人知道谁改的、为什么。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import select

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import InvalidParameterError, ResourceNotFoundError
from jonex_core.common.tenant import require_tenant

from ..models.fact_decision import LogicFactDecision
from ..models.review_ledger import LogicReviewRun


#: document_rule = 「某份材料的某条规则」，改判只影响这一份材料（target_key = "<document_id>:<rule_id>"）；
#: rule = 旧版「规则级」改判（对整次 run 所有材料生效）——已停用，账本里的历史事件不再叠加。
TARGET_TYPES = ("document", "document_rule", "fact")


def apply_decisions(summary: dict, events: list[dict]) -> dict:
    """把改判事件叠加到自动结论上，返回新 dict（不改原对象）。

    每类目标各取**最新一条**事件；auto_* 字段保留机器原判，便于对照。
    """
    latest: dict[tuple[str, str], dict] = {}
    for event in events or []:
        key = (str(event.get("target_type") or ""), str(event.get("target_key") or ""))
        previous = latest.get(key)
        # created_at 升序时后到的赢；不依赖调用方排序，比较字符串时间戳即可
        if previous is None or str(event.get("created_at") or "") >= str(previous.get("created_at") or ""):
            latest[key] = event

    documents = []
    for document in summary.get("documents") or []:
        item = {**document, "decisions": [dict(d) for d in document.get("decisions") or []]}
        document_id = str(item.get("document_id") or "")

        document_event = latest.get(("document", document_id))
        if document_event:
            item["auto_overall"] = document.get("overall")
            item["overall"] = document_event.get("decision") or document.get("overall")
            item["manual_override"] = {
                "decided_by": document_event.get("decided_by"),
                "reason": document_event.get("reason"),
                "decided_at": document_event.get("created_at"),
            }

        for decision in item["decisions"]:
            rule_id = str(decision.get("rule_id") or "")
            # 只认「材料+规则」级；旧的 rule 级事件（对全 run 生效）已停用，不再叠加
            rule_event = latest.get(("document_rule", f"{document_id}:{rule_id}"))
            if rule_event:
                decision["auto_decision"] = decision.get("decision")
                decision["decision"] = rule_event.get("decision") or decision.get("decision")
                decision["manual_override"] = {
                    "decided_by": rule_event.get("decided_by"),
                    "reason": rule_event.get("reason"),
                    "decided_at": rule_event.get("created_at"),
                }

        # 规则级改判后按求值器同一口径重算这份文档的 overall（reject > manual_review > not_applicable > pass），
        # 否则规则都改判成 pass 了，文档/批次结论还停在「待复核」。
        if not document_event:
            states = [str((d or {}).get("decision") or "") for d in item["decisions"]]
            if states:
                if "reject" in states:
                    recomputed = "reject"
                elif "manual_review" in states:
                    recomputed = "manual_review"
                elif all(state == "not_applicable" for state in states):
                    recomputed = "not_applicable"
                else:
                    recomputed = "pass"
                if recomputed != str(item.get("overall") or ""):
                    item["auto_overall"] = item.get("overall")
                    item["overall"] = recomputed

        item["fact_decisions"] = [
            event
            for (target_type, _key), event in latest.items()
            if target_type == "fact"
        ]
        documents.append(item)

    return {**summary, "documents": documents, "manual_decisions": list(events or [])}


def apply_decisions_to_run(run: dict, events: list[dict]) -> dict:
    """run dict（含 summary）叠加改判，并按文档结论重算整批 overall。

    口径与求值器一致：任何文档 reject → reject；否则有 manual_review → manual_review；
    否则（有文档）→ pass。机器结论保留在 auto_overall / auto_decision。
    """
    summary = apply_decisions(run.get("summary") or {}, events)
    overalls = [
        str(item.get("overall") or "")
        for item in summary.get("documents") or []
        if isinstance(item, dict)
    ]
    if "reject" in overalls:
        overall = "reject"
    elif "manual_review" in overalls:
        overall = "manual_review"
    elif overalls:
        overall = "pass"
    else:
        overall = str(run.get("overall") or "")
    result = {**run, "summary": summary, "overall": overall}
    if run.get("overall") and overall != run.get("overall"):
        result["auto_overall"] = run.get("overall")
    return result


class FactDecisionService:
    """改判事件的写入与读取。"""

    def __init__(self, *, session_cm=get_db_session) -> None:
        self._session_cm = session_cm

    async def record(
        self,
        tenant_id: str,
        *,
        run_id: str,
        target_type: str,
        target_key: str,
        decision: str,
        reason: str = "",
        decided_by: str = "",
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        if target_type not in TARGET_TYPES:
            raise InvalidParameterError(
                message=f"未知改判目标: {target_type}",
                details={"allowed": list(TARGET_TYPES)},
            )
        if not (decision or "").strip():
            raise InvalidParameterError(message="改判必须给出 decision")
        async with self._session_cm() as session:
            run = await session.get(LogicReviewRun, run_id)
            if run is None or run.tenant_id != tenant_id:
                raise ResourceNotFoundError(
                    message=f"审查运行不存在: {run_id}", details={"run_id": run_id},
                )
            row = LogicFactDecision(
                id=uuid.uuid4().hex,
                tenant_id=tenant_id,
                knowledge_base_id=run.knowledge_base_id,
                run_id=run_id,
                target_type=target_type,
                target_key=target_key,
                decision=decision.strip(),
                reason=reason or "",
                decided_by=decided_by or "",
                created_at=datetime.now(),
            )
            session.add(row)
            await session.commit()
            return row.to_dict()

    async def list_for_run(self, tenant_id: str, run_id: str) -> list[dict]:
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            rows = (
                await session.execute(
                    select(LogicFactDecision)
                    .where(
                        LogicFactDecision.tenant_id == tenant_id,
                        LogicFactDecision.run_id == run_id,
                    )
                    .order_by(LogicFactDecision.created_at.asc()),
                )
            ).scalars().all()
            return [row.to_dict() for row in rows]

    async def report(self, tenant_id: str, run_id: str) -> dict:
        """原始 run 汇总 + 改判叠加；自动结论作为 auto_* 保留。"""
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            run = await session.get(LogicReviewRun, run_id)
            if run is None or run.tenant_id != tenant_id:
                raise ResourceNotFoundError(
                    message=f"审查运行不存在: {run_id}", details={"run_id": run_id},
                )
            original = run.to_dict()
        events = await self.list_for_run(tenant_id, run_id)
        applied = apply_decisions_to_run(original, events)
        from .report_enrichment import enrich_report

        enriched = await enrich_report(tenant_id, applied, session_cm=self._session_cm)
        return {
            "run": enriched,
            "report": enriched.get("summary") or {},
        }
