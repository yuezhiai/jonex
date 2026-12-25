"""Prevent new queries from using a publication containing deleted sources."""
import json
from functools import lru_cache

from sqlalchemy import select

from jonex_wiki.kernel.errors import ConflictError
from jonex_wiki.storage.models import DocumentRow


@lru_cache(maxsize=32)
def bundle_document_ids(published):
    provenance = json.loads((published / "provenance.json").read_text("utf-8"))
    return frozenset(item["document_id"]
                     for item in provenance["source_inventory"]["entries"])


async def ensure_sources_visible(session, tenant_id, kb_id, published):
    deleted = set((await session.execute(select(DocumentRow.document_id).where(
        DocumentRow.tenant_id == tenant_id, DocumentRow.kb_id == kb_id,
        DocumentRow.deleted_at.isnot(None)))).scalars())
    if deleted and deleted.intersection(bundle_document_ids(published)):
        raise ConflictError("已发布版本包含已删除来源；请等待增量编译完成后阅读或检索")


def ensure_original_visible(view, document_id):
    """All raw downloads, including visual inspection, share the same gate."""
    from jonex_wiki.kernel.errors import NotFoundError
    path = "indexes/authored_edits.json"
    if path in view.list_entries(path):
        if document_id in json.loads(view.read_bytes(path)).get("protected_documents", ()):
            raise NotFoundError("RESOURCE_ORIGINAL_SUPERSEDED")


def ensure_current_facts(layout, tenant_id, kb_id, requested):
    """A historical URL or a queued task cannot undo a newer human decision."""
    current = layout.resolve_published(tenant_id, kb_id)
    if current is None or requested is None or current.name == requested.name:
        return
    def stamp(path):
        edits = path / "indexes/authored_edits.json"
        if not edits.is_file():
            return None
        record = json.loads(edits.read_bytes())
        return record.get("knowledge_sha256") or ("legacy" if record.get("articles") else None)
    active = stamp(current)
    if active == "legacy" or stamp(requested) != active:
        raise ConflictError("此版本包含过期内容，请刷新后使用当前已发布版本")
