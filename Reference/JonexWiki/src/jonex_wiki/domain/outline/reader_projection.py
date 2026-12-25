"""Narrow catalogue used only while reading or editing the article directory.

The Platform opts into the same projection for optimistic comparison and
publication. The scope lives in the current async task, never on the shared
application or in a mutable global flag. Legacy and table directories retain
their full catalogue and normal validation.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import json

from .outline import MAX_DESCRIPTION_LEN, _clean_title, _clip, build_topic_edges

_scope = ContextVar("wiki_article_directory_scope", default=None)


@contextmanager
def article_directory(tenant_id, kb_id, revision=""):
    token = _scope.set((tenant_id, kb_id, revision))
    try:
        yield
    finally:
        _scope.reset(token)


def requested(tenant_id, kb_id, pub):
    scope = _scope.get()
    return scope and scope[:2] == (tenant_id, kb_id) and (not scope[2] or scope[2] == pub.name)


def _catalog(pub):
    from jonex_wiki.domain.reading.authored_articles import authored_articles
    from jonex_wiki.domain.reading.bundle_reader import load_navigation

    articles = authored_articles(pub)
    if not articles:
        return None
    # Keep the complete route whenever a compiled table could be visible.
    # Loading only the page index skips page graph expansion, claims scans,
    # document joins and construction of thousands of hidden fallback entries.
    index = load_navigation(pub).get("page_index", {})
    if any(path.startswith("tables/") for path in index):
        return None
    info = {}
    try:
        info = json.loads((pub / "compile_agent.json").read_bytes())
    except (ValueError, OSError):
        pass
    sources = info.get("article_sources") or {}
    subjects = info.get("article_subjects") or {}
    pages = []
    for item in articles:
        path = item["path"]
        reading = dict(item.get("reading") or {})
        if sources.get(path):
            reading["source"] = sources[path]
        if subjects.get(path):
            reading["subject"] = subjects[path]
        pages.append(dict(path=path, title=_clean_title(item.get("title"), path),
                          type="article", category=path.split("/", 1)[0],
                          description=_clip(item.get("description"), MAX_DESCRIPTION_LEN),
                          aliases=[str(a) for a in (item.get("aliases") or [])][:10],
                          tags=[str(t) for t in (item.get("tags") or [])][:10],
                          reading=reading))
    return sorted(pages, key=lambda page: (page["category"], page["title"]))


def article_view(service, tenant_id, kb_id, pub):
    pages = _catalog(pub)
    if not pages:
        return None
    snapshot = service._version_outline(tenant_id, kb_id, pub, pages)
    if snapshot is None:
        return None
    outline, source = snapshot
    # Earlier directory versions appended an automatic bucket containing only
    # internal concepts. Do not resurrect that bucket as an empty user folder.
    if source == "authored":
        outline = {**outline, "topics": [
            node for node in outline["topics"] if not (
                node.get("id") == "authored-unassigned" and node.get("kind") == "unclassified"
                and node.get("title") == "其他条目" and not node.get("entries") and not node.get("children")
            )
        ]}
    payload = service._view_payload(kb_id, pages, None)
    payload.update(outline=outline, source=source, topic_edges=build_topic_edges(outline, pages))
    usage = service._compile_usage(tenant_id, kb_id, pub)
    if usage is not None:
        payload["compile_usage"] = usage
    return payload
