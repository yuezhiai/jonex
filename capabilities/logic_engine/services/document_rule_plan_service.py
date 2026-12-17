"""DocumentRulePlan 预览（执行计划 §10 R8）。

预览要回答的是「给定这组上下文，每条规则对这份文档是什么状态」，特点是**纯读**：
不建快照、不建 plan 行、不建分类行、不调分类器（那四条都是审查落库时的事）。

所以这里不重写判定：直接调 `planning_service` 的纯函数（`build_entries` /
`plan_status_of` / `plan_hash_of`）—— 审查落库前用的是同一段代码，同一 scope +
同一分类上下文下，预览与审查得到的 `entries` 与 `plan_hash` 必然一致（R8 验收口径）。

分类上下文由调用方给定：`category_codes` 不传 = 用分类字典里的全部分类，并按「已确认」
参与判定，返回体带 `classification_assumed_all=true` 说明这是假设值。预览不去猜文档
当前的分类 —— 猜了就又变成一套口径，而且会和审查里的真实分类对不上。
"""

from __future__ import annotations

from typing import Iterable, Optional

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import InvalidParameterError
from jonex_core.common.tenant import require_tenant

from jonex_core.common.exceptions import ResourceNotFoundError

from ..clients.knowledge_base_client import KnowledgeBaseClient
from .document_service import LogicDocumentService
from ..models.document_classification import STATUS_CONFIRMED
from ..models.document_rule_plan import STATUS_BLOCKED, STATUS_EXECUTED, STATUS_NOT_APPLICABLE
from ..repository.applicability_revision_repository import ApplicabilityRevisionRepository
from ..repository.resolved_ruleset_repository import ResolvedRulesetRepository
from .applicability_service import compute_applicability_revision
from .classification_service import DocumentClassificationService
from .planning_service import build_entries, plan_hash_of, plan_status_of


def _counts(entries: Iterable[dict]) -> dict:
    buckets = {STATUS_EXECUTED: 0, STATUS_NOT_APPLICABLE: 0, STATUS_BLOCKED: 0}
    for entry in entries:
        status = str((entry or {}).get("status") or "")
        if status:
            buckets[status] = buckets.get(status, 0) + 1
    return buckets


def build_preview_documents(
    *,
    ruleset_payload: dict,
    applicability_snapshot: dict,
    documents: list[dict],
    category_codes: list[str],
    resolved_release: Optional[dict] = None,
    applicability_revision: Optional[dict] = None,
    include_general: bool = True,
    classification_status: str = STATUS_CONFIRMED,
) -> list[dict]:
    """纯计算：逐文档产出 entries / plan_status / plan_hash（不落库）。

    `classification_status` 默认 confirmed —— 预览的前提就是「假设分类已确认」，
    否则每条要分类的规则都会是 blocked，看不出真实口径。
    """
    codes = sorted({str(code) for code in category_codes or [] if str(code)})
    release_id = str((resolved_release or {}).get("id") or "")
    revision_id = str((applicability_revision or {}).get("id") or "")
    prepared: list[dict] = []
    for document in documents or []:
        document_id = str(document.get("id") or document.get("document_id") or "")
        if not document_id:
            continue
        version_no = int(document.get("version_no") or 0)
        classification = {
            "document_id": document_id,
            "version_no": version_no,
            "status": classification_status,
            "category_codes": codes,
        }
        entries = build_entries(
            ruleset_payload, applicability_snapshot, classification,
            include_general=include_general,
        )
        prepared.append({
            "document_id": document_id,
            "file_name": str(document.get("file_name") or ""),
            "document_version_no": version_no,
            "classification_snapshot": {
                "status": classification_status,
                "category_codes": codes,
            },
            "entries": entries,
            "plan_status": plan_status_of(entries),
            "plan_hash": plan_hash_of(
                entries,
                document_id=document_id,
                document_version_no=version_no,
                resolved_release_id=release_id,
                applicability_revision_id=revision_id,
                classification=classification,
                include_general=include_general,
            ),
            "counts": _counts(entries),
        })
    return prepared


class DocumentRulePlanService:
    """规则计划预览：与审查同一套判定，只是不落库。"""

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

    async def preview(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        *,
        scope: str,
        document_ids: Optional[list[str]] = None,
        category_codes: Optional[list[str]] = None,
        include_general: bool = True,
    ) -> dict:
        """按给定上下文算出计划预览；不写任何东西。"""
        tenant_id = require_tenant(tenant_id)
        scope = str(scope or "").strip()
        if not scope:
            raise InvalidParameterError(
                message="预览必须指定 scope（多 scope 库上不指定等于换一套口径）",
                details={"knowledge_base_id": knowledge_base_id},
            )

        # 只读当前**已发布**的解析版本。这里不能走 resolve_for_execution：
        # 它内部会 get_or_create_resolved_release —— 内容一变就 supersede 现行版本并插新行，
        # 而这是一个读权限的动作，预览把线上规则集换掉是不可接受的副作用（实测踩到）。
        async with self._session_cm() as session:
            release_row = await ResolvedRulesetRepository(session).get_published(
                tenant_id, knowledge_base_id, scope,
            )
        if release_row is None:
            raise InvalidParameterError(
                message=f"scope 下还没有已发布的解析版本，无法预览计划: {scope}",
                details={"knowledge_base_id": knowledge_base_id, "scope": scope},
            )
        payload = release_row.ruleset_payload or {}
        if not payload.get("rules") and not payload.get("rule_set"):
            raise InvalidParameterError(
                message=f"scope 下的解析版本没有规则集，无法预览计划: {scope}",
                details={"knowledge_base_id": knowledge_base_id, "scope": scope},
            )
        release = release_row.to_dict()
        release_id = str(release_row.id or "")

        computed = await compute_applicability_revision(
            tenant_id, knowledge_base_id, scope,
            session_cm=self._session_cm, resolved_release_id=release_id,
        )
        applicability_snapshot = computed.get("applicability_snapshot") or {}
        revision = await self._matching_revision(
            tenant_id, knowledge_base_id, scope, computed,
        )

        known_codes = sorted(
            str(item.get("code") or "")
            for item in await self._classification.list_categories(
                tenant_id, knowledge_base_id, scope,
            )
            if item.get("code")
        )
        assumed_all = category_codes is None
        codes = known_codes if assumed_all else sorted(
            {str(code).strip() for code in category_codes or [] if str(code).strip()}
        )
        unknown = [] if assumed_all else sorted(set(codes) - set(known_codes))

        documents = await self._resolve_documents(tenant_id, knowledge_base_id, document_ids)
        prepared = build_preview_documents(
            ruleset_payload=payload,
            applicability_snapshot=applicability_snapshot,
            documents=documents,
            category_codes=codes,
            resolved_release=release,
            applicability_revision=revision,
            include_general=include_general,
        )
        totals = _counts([entry for doc in prepared for entry in doc["entries"]])
        return {
            "knowledge_base_id": knowledge_base_id,
            "scope": scope,
            "include_general": bool(include_general),
            # 分类是假设值：不传就等于「这份文档属于全部分类」
            "classification_assumed_all": assumed_all,
            "assumed_category_codes": codes,
            "unknown_category_codes": unknown,
            "resolved_ruleset_release_id": release_id,
            "resolved_ruleset_hash": str(release.get("ruleset_hash") or ""),
            "applicability_revision_id": revision.get("id") or "",
            "applicability_revision_hash": revision.get("hash") or "",
            # 预览不落 revision：库里没有与当前适用范围一致的版本时，hash 只带快照部分
            "applicability_revision_persisted": bool(revision.get("id")),
            "document_count": len(prepared),
            "documents": prepared,
            "counts": totals,
            "persisted": False,
        }

    async def _matching_revision(
        self, tenant_id: str, knowledge_base_id: str, scope: str, computed: dict,
    ) -> dict:
        """库里已有与当前适用范围一致的 revision 就复用它（只读，不创建）。

        这样同上下文下预览与审查的 plan_hash 才对得上；没有就留空 id，
        并在响应里明说没落库（`applicability_revision_persisted`）。
        """
        expected_hash = str(computed.get("applicability_revision_hash") or "")
        async with self._session_cm() as session:
            row = await ApplicabilityRevisionRepository(session).get_active(
                tenant_id, knowledge_base_id, scope,
            )
        if row is not None and str(row.applicability_revision_hash or "") == expected_hash:
            return {"id": row.id, "hash": row.applicability_revision_hash}
        return {"id": "", "hash": expected_hash}

    async def _resolve_documents(
        self, tenant_id: str, knowledge_base_id: str, document_ids: Optional[list[str]],
    ) -> list[dict]:
        """显式给了 document_ids 就只算这些；否则取该知识库全部文档。"""
        wanted = [str(item).strip() for item in document_ids or [] if str(item).strip()]
        if wanted:
            documents: list[dict] = []
            for document_id in wanted:
                try:
                    detail = await self._documents.get_document(tenant_id, document_id)
                except ResourceNotFoundError:
                    continue
                documents.append({
                    "id": detail.get("id") or document_id,
                    "file_name": detail.get("file_name") or "",
                    "version_no": detail.get("version_no"),
                })
            return documents
        # 全库预览也读规则引擎自己的文件表
        return list(await self._documents.list_documents(tenant_id, knowledge_base_id) or [])


__all__ = ["DocumentRulePlanService", "build_preview_documents"]
