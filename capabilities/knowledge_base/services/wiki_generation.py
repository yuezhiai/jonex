"""Open the first encyclopedia generation for a Wiki knowledge base.

A new `jonex_wiki` KB starts with generation closed. It is no longer opened by a
manual confirmation: the compile step of a document that finished parsing opens
it (see `JonexWikiService.ensure_first_generation`), so "parsed" is enough to
compile. The 「生成百科」 action still opens the same idempotent switch, and
remains the way to pick a composition before the first batch runs.
"""
from sqlalchemy import exists, or_, select, update

from jonex_core.common.database import get_db_session

from ..models import KnowledgeDocument, KnowledgeInfo, LlmWikiSchema, STATUS_ACTIVE, SYNC_SYNCED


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
        return bool(result.rowcount) or bool(await session.scalar(select(synced)))


async def track_schema_compile(tenant_id, kb_id, version, prompt, requested_at):
    """Attach ready sources to the exact task accepted by the prompt endpoint.

    Uploaded sources awaiting dispatch and newer requests keep their own owner.
    A superseded schema response must not claim any documents.
    """
    ids = prompt.get("compile_source_ids") or []
    task_id = prompt.get("compile_task_id")
    if not task_id or not ids:
        return
    async with get_db_session() as session:
        active = await session.scalar(select(LlmWikiSchema.id).where(
            LlmWikiSchema.tenant_id == tenant_id, LlmWikiSchema.knowledge_base_id == kb_id,
            LlmWikiSchema.status == STATUS_ACTIVE, LlmWikiSchema.schema_version == version,
            LlmWikiSchema.sync_status == SYNC_SYNCED,
        ).with_for_update())
        if active is None:
            return
        doc = KnowledgeDocument
        for start in range(0, len(ids), 500):
            await session.execute(update(doc).where(
                doc.tenant_id == tenant_id, doc.knowledge_base_id == kb_id,
                doc.is_deleted == 0, doc.status == "ready", doc.id.in_(ids[start:start+500]),
                doc.llm_wiki_compile_status.in_(("compiled", "failed", "compiling")),
                doc.llm_wiki_task_id.is_not(None),
                or_(doc.llm_wiki_compile_requested_at.is_(None),
                    doc.llm_wiki_compile_requested_at <= requested_at),
                or_(doc.llm_wiki_target_schema_version.is_(None),
                    doc.llm_wiki_target_schema_version <= version),
            ).values(llm_wiki_task_id=task_id, llm_wiki_compile_status="compiling",
                     llm_wiki_compile_error=None, llm_wiki_compile_requested_at=requested_at,
                     llm_wiki_target_schema_version=version))
