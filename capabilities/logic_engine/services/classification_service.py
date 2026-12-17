"""文档分类：字典维护、候选生成、人工确认与版本继承（R6）。

三条不可越界的规则：

1. **候选永不自动变 confirmed**：`suggest` 只写 `status=suggested`，
   确认必须走 `confirm_categories`（权限门要求空间管理 AND `logic:classification:confirm`）。
2. **新版本不静默继承为 confirmed**：上一版是 confirmed 时复制成 `suggested` +
   `source=inherited` + `inherited_from_version_no`，仍需人工确认。
3. **version_no 归一**：NULL 与 0 是同一版，写入前一律归一到 0，
   唯一键 `(tenant, kb, scope, document_id, document_version_no)` 保证不会两行。

分类是治理输入，不影响 rule/ruleset 的任何 hash；它只决定"这份文档该跑哪些规则"（R7 的 plan）。
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import text

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import InvalidParameterError, ResourceNotFoundError
from jonex_core.common.tenant import require_tenant

from ..models.document_classification import (
    SOURCE_CLASSIFIER,
    SOURCE_INHERITED,
    SOURCE_MANUAL,
    STATUS_CONFIRMED,
    STATUS_MISSING,
    STATUS_SUGGESTED,
    LogicDocumentCategory,
    LogicDocumentClassification,
)
from ..repository.document_classification_repository import (
    DocumentCategoryRepository,
    DocumentClassificationRepository,
)

logger = logging.getLogger(__name__)

#: 候选分类器的版本号：冻结进分类快照，便于解释"当时的建议是谁给的"
CLASSIFIER_VERSION = "filename-keyword-v1"

#: 文件名关键词 → 分类码（基线规则；分类字典里没有的码不会产出候选）
FILENAME_HINTS: dict[str, tuple[str, ...]] = {
    "nutrition_label": ("营养", "nutrition", "标签", "label", "成分"),
    "contract": ("合同", "contract", "协议", "agreement"),
    "invoice": ("发票", "invoice", "结算", "账单"),
}


def normalize_version(version_no: Optional[int]) -> int:
    """NULL 与 0 是同一版：分类与计划一律记 0。"""
    return int(version_no or 0)


def _normalize_codes(codes: object) -> list[str]:
    return sorted({str(code) for code in (codes or []) if str(code)})


class DocumentClassificationService:
    """分类字典与文档分类。"""

    def __init__(self, *, session_cm=get_db_session) -> None:
        self._session_cm = session_cm

    # ── 字典 ────────────────────────────────────────────────

    async def list_categories(
        self, tenant_id: str, knowledge_base_id: str, scope: str, *, enabled_only: bool = False,
    ) -> list[dict]:
        async with self._session_cm() as session:
            rows = await DocumentCategoryRepository(session).list_by_scope(
                tenant_id, knowledge_base_id, scope, enabled_only=enabled_only,
            )
        return [row.to_dict() for row in rows]

    async def upsert_category(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        scope: str,
        code: str,
        *,
        name: str = "",
        description: str = "",
        enabled: bool = True,
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        code = str(code or "").strip()
        if not code:
            raise InvalidParameterError(message="分类码不能为空")
        async with self._session_cm() as session:
            repo = DocumentCategoryRepository(session)
            row = await repo.get_by_code(tenant_id, knowledge_base_id, scope, code)
            if row is None:
                row = LogicDocumentCategory(
                    id=uuid.uuid4().hex,
                    tenant_id=tenant_id,
                    knowledge_base_id=knowledge_base_id,
                    scope=scope,
                    code=code,
                )
                session.add(row)
            row.name = name or row.name or code
            row.description = description or row.description or ""
            row.enabled = bool(enabled)
            await session.commit()
            return row.to_dict()

    async def set_categories(
        self, tenant_id: str, knowledge_base_id: str, scope: str, categories: list[dict],
    ) -> list[dict]:
        """整份替换该 scope 的分类字典（未列出的置为停用，不物理删除）。"""
        tenant_id = require_tenant(tenant_id)
        seen: set[str] = set()
        for item in categories or []:
            code = str((item or {}).get("code") or "").strip()
            if not code:
                raise InvalidParameterError(message="分类码不能为空")
            if code in seen:
                raise InvalidParameterError(message=f"分类码重复: {code}")
            seen.add(code)
        async with self._session_cm() as session:
            repo = DocumentCategoryRepository(session)
            existing = {row.code: row for row in await repo.list_by_scope(tenant_id, knowledge_base_id, scope)}
            for item in categories or []:
                code = str(item.get("code")).strip()
                row = existing.get(code)
                if row is None:
                    row = LogicDocumentCategory(
                        id=uuid.uuid4().hex,
                        tenant_id=tenant_id,
                        knowledge_base_id=knowledge_base_id,
                        scope=scope,
                        code=code,
                    )
                    session.add(row)
                row.name = str(item.get("name") or code)
                row.description = str(item.get("description") or "")
                row.enabled = bool(item.get("enabled", True))
            for code, row in existing.items():
                if code not in seen:
                    row.enabled = False
            await session.commit()
            rows = await repo.list_by_scope(tenant_id, knowledge_base_id, scope)
        return [row.to_dict() for row in rows]

    # ── 候选 ────────────────────────────────────────────────

    async def suggest_categories(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        scope: str,
        document_id: str,
        *,
        version_no: Optional[int] = None,
        file_name: str = "",
        content_sha256: str = "",
    ) -> dict:
        """生成候选分类。**只写 suggested**，绝不自动 confirmed。

        例外只有一种：**同一份内容**（`content_sha256` 相同）的另一次审查可以复用
        已确认分类 —— 那不是"建议变确认"，是同一份文档的既有结论。
        """
        tenant_id = require_tenant(tenant_id)
        version = normalize_version(version_no)
        if content_sha256:
            reused = await self.reuse_confirmed_by_content(
                tenant_id, knowledge_base_id, scope, document_id,
                version_no=version, content_sha256=content_sha256,
            )
            if reused["reused"]:
                return reused["classification"]
        async with self._session_cm() as session:
            categories = await DocumentCategoryRepository(session).list_by_scope(
                tenant_id, knowledge_base_id, scope, enabled_only=True,
            )
        known = {row.code for row in categories}
        haystack = (file_name or "").lower()
        matched = [
            code for code in known
            if any(hint.lower() in haystack for hint in FILENAME_HINTS.get(code, ()))
        ]
        suggestions = [
            {"code": code, "reason": "filename_hint", "classifier_version": CLASSIFIER_VERSION}
            for code in sorted(matched)
        ]

        async with self._session_cm() as session:
            repo = DocumentClassificationRepository(session)
            row = await repo.get_one(tenant_id, knowledge_base_id, scope, document_id, version)
            if row is None:
                row = LogicDocumentClassification(
                    id=uuid.uuid4().hex,
                    tenant_id=tenant_id,
                    knowledge_base_id=knowledge_base_id,
                    scope=scope,
                    document_id=document_id,
                    document_version_no=version,
                )
                session.add(row)
            if content_sha256:
                row.content_sha256 = content_sha256
            if row.status == STATUS_CONFIRMED:
                # 已确认的分类不被候选覆盖，只更新候选记录
                row.suggestions_json = suggestions
                row.classifier_version = CLASSIFIER_VERSION
            else:
                row.suggestions_json = suggestions
                row.classifier_version = CLASSIFIER_VERSION
                row.status = STATUS_SUGGESTED if suggestions else STATUS_MISSING
                row.source = SOURCE_CLASSIFIER
                row.category_codes = [item["code"] for item in suggestions]
            await session.commit()
            return row.to_dict()

    # ── 确认 ────────────────────────────────────────────────

    async def confirm_categories(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        scope: str,
        document_id: str,
        category_codes: list[str],
        *,
        version_no: Optional[int] = None,
        operator: str = "",
        source: str = SOURCE_MANUAL,
        content_sha256: str = "",
    ) -> dict:
        """人工确认分类（权限门已要求空间管理 AND logic:classification:confirm）。"""
        tenant_id = require_tenant(tenant_id)
        version = normalize_version(version_no)
        codes = _normalize_codes(category_codes)
        if not codes:
            raise InvalidParameterError(
                message="确认分类至少要给一个分类码",
                details={"document_id": document_id},
            )
        async with self._session_cm() as session:
            categories = {
                row.code for row in await DocumentCategoryRepository(session).list_by_scope(
                    tenant_id, knowledge_base_id, scope, enabled_only=True,
                )
            }
            unknown = [code for code in codes if code not in categories]
            if unknown:
                raise InvalidParameterError(
                    message=f"分类码不在字典中: {', '.join(unknown)}",
                    details={"scope": scope, "known": sorted(categories)[:20]},
                )
            repo = DocumentClassificationRepository(session)
            row = await repo.get_one(tenant_id, knowledge_base_id, scope, document_id, version)
            if row is None:
                row = LogicDocumentClassification(
                    id=uuid.uuid4().hex,
                    tenant_id=tenant_id,
                    knowledge_base_id=knowledge_base_id,
                    scope=scope,
                    document_id=document_id,
                    document_version_no=version,
                )
                session.add(row)
            row.category_codes = codes
            row.status = STATUS_CONFIRMED
            row.source = source
            row.invalidated_at = None
            if content_sha256:
                row.content_sha256 = content_sha256
            row.confirmed_by = operator
            row.confirmed_at = datetime.now().astimezone()
            await session.commit()
            return row.to_dict()

    # ── 继承 ────────────────────────────────────────────────

    async def inherit_for_new_version(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        scope: str,
        document_id: str,
        new_version_no: Optional[int],
    ) -> dict:
        """新版本继承上一版分类：**复制成 suggested，不复制 confirmed**。"""
        tenant_id = require_tenant(tenant_id)
        new_version = normalize_version(new_version_no)
        async with self._session_cm() as session:
            repo = DocumentClassificationRepository(session)
            history = await repo.list_by_document(tenant_id, knowledge_base_id, document_id)
            previous = next(
                (row for row in reversed(list(history)) if row.scope == scope and row.document_version_no < new_version),
                None,
            )
            if previous is None or previous.status != STATUS_CONFIRMED:
                return {"inherited": False, "classification": None}
            row = await repo.get_one(tenant_id, knowledge_base_id, scope, document_id, new_version)
            if row is not None and row.status == STATUS_CONFIRMED:
                # 新版本已经人工确认过：不覆盖
                return {"inherited": False, "classification": row.to_dict()}
            if row is None:
                row = LogicDocumentClassification(
                    id=uuid.uuid4().hex,
                    tenant_id=tenant_id,
                    knowledge_base_id=knowledge_base_id,
                    scope=scope,
                    document_id=document_id,
                    document_version_no=new_version,
                )
                session.add(row)
            row.category_codes = list(previous.category_codes or [])
            row.status = STATUS_SUGGESTED
            row.source = SOURCE_INHERITED
            row.suggestions_json = list(previous.category_codes or [])
            row.classifier_version = previous.classifier_version
            row.inherited_from_version_no = previous.document_version_no
            row.confirmed_by = None
            row.confirmed_at = None
            await session.commit()
            return {"inherited": True, "classification": row.to_dict()}

    async def invalidate_document(
        self, tenant_id: str, knowledge_base_id: str, document_id: str,
    ) -> dict:
        """文档删除后让当前分类失效。

        **不删行**：历史 plan / snapshot 按 id 读分类，行没了回放就断。
        失效只影响"当前分类"，不影响历史。
        """
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            # 用 SQL now() 而不是 Python datetime：列是 timestamptz，
            # 由数据库自己取时间可以避免 naive/aware 的时区转换问题。
            result = await session.execute(
                text(
                    "UPDATE logic_engine.logic_document_classifications "
                    "   SET invalidated_at = now(), updated_at = now() "
                    " WHERE tenant_id = :tenant AND knowledge_base_id = :kb "
                    "   AND document_id = :doc AND invalidated_at IS NULL"
                ),
                {"tenant": tenant_id, "kb": knowledge_base_id, "doc": document_id},
            )
            await session.commit()
            affected = int(result.rowcount or 0)
        return {"document_id": document_id, "invalidated": affected}

    async def reuse_confirmed_by_content(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        scope: str,
        document_id: str,
        *,
        version_no: Optional[int],
        content_sha256: str,
    ) -> dict:
        """内容相同的重试：直接复用已确认分类（同一份字节就是同一份文档）。"""
        tenant_id = require_tenant(tenant_id)
        if not content_sha256:
            return {"reused": False, "classification": None}
        version = normalize_version(version_no)
        async with self._session_cm() as session:
            rows = await DocumentClassificationRepository(session).list_by_document(
                tenant_id, knowledge_base_id, document_id,
            )
            source_row = next(
                (
                    row for row in rows
                    if row.scope == scope
                    and row.invalidated_at is None
                    and (row.content_sha256 or "") == content_sha256
                    and row.status == STATUS_CONFIRMED
                ),
                None,
            )
            if source_row is None or source_row.document_version_no == version:
                return {"reused": False, "classification": None}
            repo = DocumentClassificationRepository(session)
            row = await repo.get_one(tenant_id, knowledge_base_id, scope, document_id, version)
            if row is not None and row.status == STATUS_CONFIRMED:
                return {"reused": True, "classification": row.to_dict()}
            if row is None:
                row = LogicDocumentClassification(
                    id=uuid.uuid4().hex,
                    tenant_id=tenant_id,
                    knowledge_base_id=knowledge_base_id,
                    scope=scope,
                    document_id=document_id,
                    document_version_no=version,
                )
                session.add(row)
            row.category_codes = list(source_row.category_codes or [])
            row.status = STATUS_CONFIRMED
            row.source = SOURCE_INHERITED
            row.content_sha256 = content_sha256
            row.inherited_from_version_no = source_row.document_version_no
            row.confirmed_by = source_row.confirmed_by
            row.confirmed_at = source_row.confirmed_at
            await session.commit()
            return {"reused": True, "classification": row.to_dict()}

    # ── 读取 ────────────────────────────────────────────────

    async def get_classification(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        scope: str,
        document_id: str,
        *,
        version_no: Optional[int] = None,
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        version = normalize_version(version_no)
        async with self._session_cm() as session:
            row = await DocumentClassificationRepository(session).get_one(
                tenant_id, knowledge_base_id, scope, document_id, version,
            )
        if row is not None and row.invalidated_at is not None:
            # 文档已删除：当前分类失效，历史行仍保留（plan 按 id 读得到）
            return {
                "document_id": document_id,
                "document_version_no": version,
                "scope": scope,
                "status": STATUS_MISSING,
                "invalidated_at": row.invalidated_at.isoformat(),
                "category_codes": [],
                "source": row.source,
                "suggestions": [],
            }
        if row is None:
            return {
                "document_id": document_id,
                "document_version_no": version,
                "scope": scope,
                "status": STATUS_MISSING,
                "category_codes": [],
                "source": "",
                "suggestions": [],
            }
        return row.to_dict()

    async def list_classifications(
        self, tenant_id: str, knowledge_base_id: str, document_id: str,
    ) -> list[dict]:
        async with self._session_cm() as session:
            rows = await DocumentClassificationRepository(session).list_by_document(
                require_tenant(tenant_id), knowledge_base_id, document_id,
            )
        return [row.to_dict() for row in rows]


__all__ = [
    "CLASSIFIER_VERSION",
    "DocumentClassificationService",
    "normalize_version",
]
