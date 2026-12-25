"""Platform reading projection for retained Wiki publications."""

import asyncio
import re

from datetime import timezone

from sqlalchemy import func, select

from jonex_wiki.adapters.bundle_view import DirectoryBundleView, read_revision_header
from jonex_wiki.domain.reading import list_page_documents, list_pages, read_page
from jonex_wiki.kernel.errors import ConflictError, NotFoundError, ValidationError
from jonex_wiki.kernel.task import TaskKind, TaskStatus
from jonex_wiki.storage.models import TaskRow


_BUNDLE_SHA = re.compile(r"[0-9a-f]{64}")


def _measured_usage(work, restart_count):
    """Use only gateway measurements from the whole compile task."""
    if not isinstance(work, dict):
        return None
    phases = [
        key.removesuffix("_attempts")
        for key in work
        if key.startswith("compile_") and key.endswith("_gateway_attempts")
    ]
    measured = sum(work[phase + "_attempts"] - work.get(phase + "_missing_usage", 0) for phase in phases)
    if measured <= 0:
        return None
    return {
        "tokens": sum(work.get(phase + "_prompt_tokens", 0) + work.get(phase + "_completion_tokens", 0)
                      for phase in phases),
        "input": sum(work.get(phase + "_prompt_tokens", 0) for phase in phases),
        "output": sum(work.get(phase + "_completion_tokens", 0) for phase in phases),
        "partial": bool(restart_count or any(work.get(phase + "_missing_usage", 0) for phase in phases)),
    }


def _reader_versions(app, tenant_id, kb_id):
    active = app.layout.resolve_published(tenant_id, kb_id)
    previous = app.layout.previous_publication(tenant_id, kb_id)
    versions = (app.layout.kb_dir(tenant_id, kb_id) / "compile/versions").resolve()
    return {
        path.name: path for path in (active, previous)
        if path and _BUNDLE_SHA.fullmatch(path.name) and path.is_dir()
        and not path.is_symlink() and path.resolve().parent == versions
    }


async def _retained_versions(app, tenant_id, kb_id, paths):
    if not paths:
        return {"versions": []}
    active = app.layout.resolve_published(tenant_id, kb_id)
    bundle = TaskRow.summary["bundle_sha"].as_string()
    reuse = TaskRow.summary["reuse_mode"].as_string()
    async with app.session_factory() as session:
        rows = (await session.execute(
            select(bundle.label("bundle_sha"), TaskRow.updated_at,
                   reuse.label("kind"), TaskRow.summary["wall_ms"].as_integer().label("wall_ms"),
                   TaskRow.summary["work_counts"].label("work"),
                   TaskRow.summary["input_restart_count"].as_integer().label("restarts"))
            .where(TaskRow.tenant_id == tenant_id, TaskRow.kb_id == kb_id,
                   TaskRow.kind == TaskKind.compile.value, TaskRow.status == TaskStatus.done.value,
                   bundle.in_(list(paths)), func.coalesce(reuse, "") != "unchanged")
            .order_by(TaskRow.updated_at, TaskRow.task_id)
        )).all()
    first_publication = {}
    for row in rows:
        first_publication.setdefault(row.bundle_sha, row)
    items = []
    for sha, path in paths.items():
        preview = True
        try:
            await app._ensure_read_visible(tenant_id, kb_id, path)
        except ConflictError:
            # No historical content through the ordinary reader when a
            # newer manual correction supersedes it. Keep an explicit
            # restore target only if its sources have not been withdrawn.
            if path == active:
                continue
            from jonex_wiki.domain.source_visibility import ensure_sources_visible
            async with app.session_factory() as session:
                try:
                    await ensure_sources_visible(session, tenant_id, kb_id, path)
                except ConflictError:
                    continue
            preview = False
        header = read_revision_header(path)
        row = first_publication.get(sha)
        items.append({
            "bundle_sha": sha,
            "active": active is not None and sha == active.name,
            "published_at": row.updated_at.replace(tzinfo=row.updated_at.tzinfo or timezone.utc).isoformat() if row else None,
            "source_count": header.get("source_count"),
            "page_count": header.get("page_count"),
            "preview": preview,
            "kind": row.kind if row else None,
            "wall_ms": row.wall_ms if row else None,
            "usage": _measured_usage(row.work, row.restarts) if row else None,
        })
        if (path.parent.parent / "authored-semantic" / (sha + ".json")).is_file():
            from jonex_wiki.domain.reading.semantic_review import read_result
            view = DirectoryBundleView(tenant_id=tenant_id, context_id=kb_id, revision_dir=path)
            status = read_result(view).get("status", {})
            if status:
                items[-1]["review"] = {field: status[field] for field in
                                       ("state", "calls", "tokens", "elapsed_ms", "attempt", "truncated")
                                       if field in status}
    return {"versions": items}


def _read_revision(pub, *, revision, document_id, path):
    pages = sorted(list_pages(pub), key=lambda page: page.get("type") != "article")
    if document_id:
        membership = list_page_documents(pub)
        pages = [page for page in pages if document_id in membership.get(page["path"], [])]
    if not path:
        return {"revision": revision, "pages": [
            {"path": page["path"], "title": page.get("title") or page["path"]} for page in pages
        ]}
    if not any(page["path"] == path for page in pages):
        raise NotFoundError("该版本中没有此 Wiki 页面")
    page = read_page(pub, path)
    return {"revision": revision, "page": {
        "path": path,
        "title": (page.get("index") or {}).get("title") or path,
        "content": page["body"],
    }}


async def read_compile_history(app, tenant_id, kb_id, options):
    if set(options) - {"revision", "document_id", "path"}:
        raise ValidationError("无效的 Wiki 编译记录参数")
    revision = options.get("revision", "")
    path = options.get("path", "")
    document_id = options.get("document_id", "")
    if (not all(isinstance(item, str) for item in (revision, path, document_id))
            or (revision and not _BUNDLE_SHA.fullmatch(revision))
            or (path and not revision) or len(path) > 512 or len(document_id) > 64):
        raise ValidationError("无效的 Wiki 发布版本或页面路径")

    async with app.layout.version_lock(tenant_id, kb_id):
        paths = _reader_versions(app, tenant_id, kb_id)
        if not revision:
            return await _retained_versions(app, tenant_id, kb_id, paths)
        pub = paths.get(revision)
        if pub is None:
            raise NotFoundError("该 Wiki 发布版本已不可用")
        view = DirectoryBundleView(tenant_id=tenant_id, context_id=kb_id, revision_dir=pub)
        if (view.manifest_hash, view.tenant_id, view.context_id) != (revision, tenant_id, kb_id):
            raise NotFoundError("该 Wiki 发布版本已不可用")
        await app._ensure_read_visible(tenant_id, kb_id, pub)
        return await asyncio.to_thread(
            _read_revision, pub, revision=revision, document_id=document_id, path=path,
        )
