"""图谱投影对照（J7 current graph projection）。

图谱与文档是**两个事实来源**：reader 从文档读出标签，图上落的是实体。两者不一致时，
要么抽取漏了（图上没有），要么图没更新（文档里没有）。这里只做对照与计数，不改任何一边。
"""

from __future__ import annotations

import re
from typing import Optional

from sqlalchemy import select

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import ResourceNotFoundError
from jonex_core.common.tenant import require_tenant

from ..clients.knowledge_base_client import KnowledgeBaseClient
from ..models.review_ledger import LogicFactObservation, LogicReviewRun

_NON_ALNUM = re.compile(r"[^0-9a-zA-Z\u4e00-\u9fff]+")


def _slug(text: str) -> str:
    return _NON_ALNUM.sub("_", (text or "").strip()).strip("_").lower()


def compare_sources(graph_facts: list[dict], observations: list[dict]) -> dict:
    """对照两个事实来源。

    匹配口径刻意保守：实体名出现在某条观测的原始值里，或观测路径尾段与实体同名，才算「对上了」。
    宁可多报「只在图上」，也不要假装匹配成功 —— 这个对照就是用来发现缺口的。
    """
    observed_values = [str(item.get("raw_value") or "") for item in observations or []]
    observed_paths = [str(item.get("fact_path") or "") for item in observations or []]
    path_tails = {_slug(path.split(".")[-1]) for path in observed_paths if path}

    matched: list[dict] = []
    graph_only: list[dict] = []
    for fact in graph_facts or []:
        name = str(fact.get("canonical_name") or "")
        slug = _slug(name)
        hit_value = bool(name) and any(name in value for value in observed_values)
        hit_path = bool(slug) and slug in path_tails
        item = {
            "path": fact.get("path"),
            "canonical_name": name,
            "entity_type": fact.get("entity_type"),
            "matched_by": "value" if hit_value else ("path" if hit_path else None),
        }
        if hit_value or hit_path:
            matched.append(item)
        else:
            graph_only.append(item)

    # 观测侧：没有对应实体的观测，按路径去重后列出
    graph_slugs = {_slug(str(fact.get("canonical_name") or "")) for fact in graph_facts or []}
    observed_only = sorted({
        path for path in observed_paths
        if path and _slug(path.split(".")[-1]) not in graph_slugs
    })

    return {
        "graph_total": len(graph_facts or []),
        "observed_total": len(observations or []),
        "matched": matched,
        "graph_only": graph_only,
        "observed_only": observed_only,
        "counts": {
            "matched": len(matched),
            "graph_only": len(graph_only),
            "observed_only": len(observed_only),
        },
    }


class GraphProjectionService:
    """取一次图谱投影，与本 run 的观测对照。"""

    def __init__(self, *, session_cm=get_db_session, kb: Optional[KnowledgeBaseClient] = None) -> None:
        self._session_cm = session_cm
        self._kb = kb or KnowledgeBaseClient()

    async def compare(self, tenant_id: str, run_id: str, *, limit: int = 500) -> dict:
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            run = await session.get(LogicReviewRun, run_id)
            if run is None or run.tenant_id != tenant_id:
                raise ResourceNotFoundError(
                    message=f"审查运行不存在: {run_id}", details={"run_id": run_id},
                )
            rows = (
                await session.execute(
                    select(LogicFactObservation).where(LogicFactObservation.run_id == run_id),
                )
            ).scalars().all()
            observations = [
                {
                    "fact_path": row.fact_path,
                    "raw_value": row.raw_value,
                    "value_type": row.value_type,
                    "eligibility": row.eligibility,
                }
                for row in rows
            ]
            kb_id = run.knowledge_base_id

        projection = await self._kb.project_ontology_facts(
            kb_id, tenant_id=tenant_id, limit=limit,
        )
        graph_facts = list((projection or {}).get("facts") or [])
        comparison = compare_sources(graph_facts, observations)
        return {
            "run_id": run_id,
            "knowledge_base_id": kb_id,
            "projection": {
                "version": (projection or {}).get("version"),
                "total": (projection or {}).get("total"),
                "truncated": (projection or {}).get("truncated"),
            },
            **comparison,
        }
