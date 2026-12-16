#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""文档版本链仓储（append-only）。"""

from sqlalchemy import and_, delete, func, select, text

from jonex_core.common.exceptions import ResourceConflictError
from jonex_core.common.repository import BaseRepository

from ..models.document import DocStatus, KnowledgeDocument, KnowledgeDocumentVersion
from ..models.knowledge_info import KnowledgeInfo


# Leave historical recorded wall-clock microseconds below new accepted uploads.
# This boundary also leaves the assigned sequence within JSON's safe integer
# range for the expected lifetime of the application.
_WIKI_UPLOAD_SEQ_START = 4_000_000_000_000_000


class KnowledgeDocumentVersionRepository(BaseRepository[KnowledgeDocumentVersion]):
    model = KnowledgeDocumentVersion

    async def is_wiki_source(self, tenant_id: str, kb_id: str) -> bool:
        kind = await self.session.scalar(select(KnowledgeInfo.kb_type).where(
            KnowledgeInfo.tenant_id == tenant_id,
            KnowledgeInfo.id == kb_id,
            KnowledgeInfo.is_deleted == 0,
        ))
        return kind == "jonex_wiki"

    async def lock_current_document(self, document: KnowledgeDocument) -> None:
        def identity():
            return document.is_deleted, document.status, document.storage_key, document.content_generation

        expected = identity()
        await self.session.refresh(document, with_for_update=True)
        if identity() != expected:
            raise ResourceConflictError(message="文档来源已变化，请重试")

    async def allocate_wiki_upload_seq(
        self, tenant_id: str, kb_id: str, *, current_document: KnowledgeDocument | None = None,
    ) -> int | None:
        """Issue a database-assigned order while all Wiki uploads in this KB serialize."""
        if not await self.is_wiki_source(tenant_id, kb_id):
            return None
        if current_document is not None:
            await self.lock_current_document(current_document)
        # DDL and code use the same reserved range. The transaction lock is
        # held until the version and current document commit together.
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"wiki:upload:{tenant_id}:{kb_id}"},
        )
        return await self.session.scalar(text("SELECT nextval('knowledge_base.wiki_upload_seq')"))

    @staticmethod
    def _recorded_upload_seq(version, epoch_seconds) -> int | None:
        if version.upload_seq is not None:
            return version.upload_seq
        if epoch_seconds is None or version.source == "rollback":
            return None
        value = int(epoch_seconds * 1_000_000)
        return value if 0 < value < _WIKI_UPLOAD_SEQ_START else None

    async def original_upload_seq(self, tenant_id: str, document_id: str, storage_key: str) -> int | None:
        """Find the upload that first provided these bytes, not a later file activation."""
        version = KnowledgeDocumentVersion
        result = await self.session.execute(
            select(version, func.extract("epoch", version.created_at)).where(
                version.tenant_id == tenant_id,
                version.document_id == document_id,
                version.storage_key == storage_key,
                version.source != "rollback",
            ).order_by(version.version_no).limit(1)
        )
        row = result.one_or_none()
        return self._recorded_upload_seq(*row) if row else None

    async def active_upload_seq(
        self, tenant_id: str, kb_id: str, document_id: str, *,
        storage_key: str, content_generation: int | None = None,
    ) -> int | None:
        """Return order only when the delivery still matches the active document version."""
        if not storage_key:
            return None
        document, version = KnowledgeDocument, KnowledgeDocumentVersion
        query = select(version, func.extract("epoch", version.created_at)).join(
            document,
            and_(document.tenant_id == version.tenant_id, document.id == version.document_id,
                 document.storage_key == version.storage_key),
        ).where(
            document.tenant_id == tenant_id,
            document.id == document_id,
            document.knowledge_base_id == kb_id,
            document.storage_key == storage_key,
            document.is_deleted == 0,
            document.status.not_in((
                DocStatus.ARCHIVED.value, DocStatus.DELETING.value, DocStatus.DELETED.value,
            )),
        ).order_by(version.version_no.desc()).limit(1)
        if content_generation is not None:
            query = query.where(document.content_generation == content_generation)
        row = (await self.session.execute(query)).one_or_none()
        if row is None:
            return None
        order = self._recorded_upload_seq(*row)
        if order is None and row[0].source == "rollback":
            return await self.original_upload_seq(tenant_id, document_id, storage_key)
        return order

    async def list_for_document(
        self, tenant_id: str, document_id: str,
    ) -> list[KnowledgeDocumentVersion]:
        result = await self.session.execute(
            select(KnowledgeDocumentVersion)
            .where(
                KnowledgeDocumentVersion.tenant_id == tenant_id,
                KnowledgeDocumentVersion.document_id == document_id,
            )
            .order_by(KnowledgeDocumentVersion.version_no.desc())
        )
        return list(result.scalars())

    async def get_version(
        self, tenant_id: str, document_id: str, version_no: int,
    ) -> KnowledgeDocumentVersion | None:
        result = await self.session.execute(
            select(KnowledgeDocumentVersion).where(
                KnowledgeDocumentVersion.tenant_id == tenant_id,
                KnowledgeDocumentVersion.document_id == document_id,
                KnowledgeDocumentVersion.version_no == version_no,
            )
        )
        return result.scalars().first()

    async def next_version_no(self, tenant_id: str, document_id: str) -> int:
        result = await self.session.execute(
            select(func.max(KnowledgeDocumentVersion.version_no)).where(
                KnowledgeDocumentVersion.tenant_id == tenant_id,
                KnowledgeDocumentVersion.document_id == document_id,
            )
        )
        current = result.scalar_one_or_none()
        return int(current or 0) + 1

    async def delete_by_ids(self, tenant_id: str, ids: list[str]) -> int:
        if not ids:
            return 0
        result = await self.session.execute(
            delete(KnowledgeDocumentVersion).where(
                KnowledgeDocumentVersion.tenant_id == tenant_id,
                KnowledgeDocumentVersion.id.in_(ids),
            )
        )
        return result.rowcount or 0
