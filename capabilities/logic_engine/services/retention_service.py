"""快照保留期清理（执行计划 §3.6）。

快照行是 append-only（触发器挡住 DELETE），所以「到期」删的是**输入副本对象**，
并在 `logic_review_retention_events` 里追加事实：删了哪个 key、为什么删、谁触发。
有 active hold（未释放）的快照整份跳过 —— 法务/审计挂单期间不动它。
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta
from typing import Iterable, Optional

from sqlalchemy import select, text

from jonex_core.common.database import get_db_session
from jonex_core.common.object_storage import get_object_storage_for

from ..models.review_snapshot import LogicReviewInput, LogicReviewSnapshot

RETENTION_ENV = "LOGIC_SNAPSHOT_RETENTION_DAYS"


def _align(value: datetime, reference: datetime) -> datetime:
    """统一 tz 口径：库里是 timestamptz（aware），进程里 datetime.now() 是 naive。"""
    if value.tzinfo is None and reference.tzinfo is not None:
        return value.replace(tzinfo=reference.tzinfo)
    if value.tzinfo is not None and reference.tzinfo is None:
        return value.replace(tzinfo=None)
    return value


def select_eligible(
    snapshots: Iterable[dict],
    held_snapshot_ids: set[str],
    *,
    days: int,
    now: datetime,
) -> list[dict]:
    """纯函数：挑出到期且没被 hold 住的快照。days <= 0 表示不清理。"""
    if days <= 0:
        return []
    cutoff = now - timedelta(days=days)
    eligible = []
    for snapshot in snapshots or []:
        if snapshot.get("id") in held_snapshot_ids:
            continue
        created_at = snapshot.get("created_at")
        if created_at is None or _align(created_at, now) > cutoff:
            continue
        eligible.append(snapshot)
    return eligible


class SnapshotRetentionService:
    """按保留天数清理输入副本并记账。"""

    def __init__(self, *, session_cm=get_db_session, storage_for=get_object_storage_for) -> None:
        self._session_cm = session_cm
        self._storage_for = storage_for

    async def apply(
        self,
        tenant_id: Optional[str] = None,
        *,
        days: Optional[int] = None,
        operator: str = "manual",
        now: Optional[datetime] = None,
    ) -> dict:
        days = days if days is not None else int(os.getenv(RETENTION_ENV, "0") or 0)
        if days <= 0:
            return {
                "enabled": False,
                "retention_days": days,
                "note": f"{RETENTION_ENV} 未开启（<=0），未做任何清理",
                "snapshots": 0,
                "objects_deleted": 0,
                "skipped_held": 0,
            }
        now = now or datetime.now().astimezone()

        async with self._session_cm() as session:
            query = select(LogicReviewSnapshot)
            if tenant_id:
                query = query.where(LogicReviewSnapshot.tenant_id == tenant_id)
            snapshots = (await session.execute(query)).scalars().all()
            holds = (await session.execute(
                text(
                    "SELECT DISTINCT snapshot_id FROM logic_engine.logic_review_holds "
                    "WHERE released_at IS NULL"
                ),
            )).scalars().all()

        held = set(holds or [])
        eligible = select_eligible(
            [{"id": row.id, "created_at": row.created_at} for row in snapshots],
            held, days=days, now=now,
        )
        if not eligible:
            return {
                "enabled": True,
                "retention_days": days,
                "snapshots": 0,
                "objects_deleted": 0,
                "skipped_held": len(held),
            }

        eligible_ids = [item["id"] for item in eligible]
        async with self._session_cm() as session:
            inputs = (await session.execute(
                select(LogicReviewInput).where(LogicReviewInput.snapshot_id.in_(eligible_ids)),
            )).scalars().all()

        deleted = 0
        events: list[dict] = []
        for item in inputs:
            key = item.input_key or ""
            backend = item.input_backend or "local"
            if not key:
                continue
            try:
                removed = await self._storage_for(backend).delete(key)
            except Exception as exc:  # 删不掉也要留痕，不能静默
                events.append({"key": key, "type": "retention_failed", "reason": str(exc)[:200]})
                continue
            if removed:
                deleted += 1
            events.append({"key": key, "type": "purged", "reason": f"retention {days}d"})

        async with self._session_cm() as session:
            for event in events:
                await session.execute(
                    text(
                        "INSERT INTO logic_engine.logic_review_retention_events "
                        "(id, input_object_key, event_type, reason, operator, created_at) "
                        "VALUES (:id, :key, :type, :reason, :operator, now())"
                    ),
                    {
                        "id": uuid.uuid4().hex,
                        "key": event["key"],
                        "type": event["type"],
                        "reason": event["reason"],
                        "operator": operator,
                    },
                )
            await session.commit()

        return {
            "enabled": True,
            "retention_days": days,
            "snapshots": len(eligible_ids),
            "objects_deleted": deleted,
            "skipped_held": len(held),
            "events": len(events),
        }
