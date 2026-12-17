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


TARGET_TYPES = ("document", "rule", "fact")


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
            rule_event = latest.get(("rule", str(decision.get("rule_id") or "")))
            if rule_event:
                decision["auto_decision"] = decision.get("decision")
                decision["decision"] = rule_event.get("decision") or decision.get("decision")
                decision["manual_override"] = {
                    "decided_by": rule_event.get("decided_by"),
                    "reason": rule_event.get("reason"),
                    "decided_at": rule_event.get("created_at"),
                }

        item["fact_decisions"] = [
            event
            for (target_type, _key), event in latest.items()
            if target_type == "fact"
        ]
        documents.append(item)

    return {**summary, "documents": documents, "manual_decisions": list(events or [])}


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
        return {
            "run": original,
            "report": apply_decisions(original.get("summary") or {}, events),
        }
