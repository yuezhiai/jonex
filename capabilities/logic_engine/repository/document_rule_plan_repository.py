"""文档规则计划仓储：按快照读取全部计划行。"""

from __future__ import annotations

from typing import Sequence

from sqlalchemy import select

from jonex_core.common.repository import BaseRepository

from ..models.document_rule_plan import LogicDocumentRulePlan


class DocumentRulePlanRepository(BaseRepository[LogicDocumentRulePlan]):
    model = LogicDocumentRulePlan

    async def list_by_snapshot(self, snapshot_id: str) -> Sequence[LogicDocumentRulePlan]:
        result = await self.session.execute(
            select(LogicDocumentRulePlan)
            .where(LogicDocumentRulePlan.snapshot_id == snapshot_id)
            .order_by(LogicDocumentRulePlan.document_id)
        )
        return result.scalars().all()

    async def get_by_document(self, snapshot_id: str, document_id: str):
        result = await self.session.execute(
            select(LogicDocumentRulePlan).where(
                LogicDocumentRulePlan.snapshot_id == snapshot_id,
                LogicDocumentRulePlan.document_id == document_id,
            )
        )
        return result.scalars().first()
