"""Open the first encyclopedia generation for a Wiki knowledge base.

A new `jonex_wiki` KB starts with generation closed. It is no longer opened by a
manual confirmation: the compile step of a document that finished parsing opens
it (see `JonexWikiService.ensure_first_generation`), so "parsed" is enough to
compile. The 「生成百科」 action still opens the same idempotent switch, and
remains the way to pick a composition before the first batch runs.
"""
from sqlalchemy import exists, select, update

from jonex_core.common.database import get_db_session

from ..models import KnowledgeInfo, LlmWikiSchema, STATUS_ACTIVE, SYNC_SYNCED


async def first_generation_pending(session, tenant_id: str, kb_id: str) -> bool:
    result = await session.scalar(select(KnowledgeInfo.wiki_generation_requested).where(
        KnowledgeInfo.id == kb_id, KnowledgeInfo.tenant_id == tenant_id, KnowledgeInfo.is_deleted == 0))
    return result is False


async def request_first_generation(tenant_id: str, kb_id: str, schema_version: int) -> bool:
    """Open dispatch only after the selected settings are synced to the compiler."""
    async with get_db_session() as session:
        synced = exists().where(
            LlmWikiSchema.tenant_id == tenant_id,
            LlmWikiSchema.knowledge_base_id == kb_id,
            LlmWikiSchema.status == STATUS_ACTIVE,
            LlmWikiSchema.schema_version == schema_version,
            LlmWikiSchema.sync_status == SYNC_SYNCED,
        )
        result = await session.execute(update(KnowledgeInfo).where(
            KnowledgeInfo.id == kb_id,
            KnowledgeInfo.tenant_id == tenant_id,
            KnowledgeInfo.is_deleted == 0,
            KnowledgeInfo.kb_type == "jonex_wiki",
            KnowledgeInfo.wiki_generation_requested.is_(False),
            synced,
        ).values(wiki_generation_requested=True))
        return bool(result.rowcount) or not await first_generation_pending(session, tenant_id, kb_id)
