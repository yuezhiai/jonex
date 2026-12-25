"""Reader-visible activations and restoration of a complete publication."""

import asyncio
import logging
import re

from sqlalchemy import select

from jonex_wiki.adapters.artifact_store import ArtifactStoreAdapter
from jonex_wiki.adapters.bundle_view import read_revision_header
from jonex_wiki.kernel.errors import ConflictError, NotFoundError, ValidationError
from jonex_wiki.kernel.task import TaskKind, TaskStatus
from jonex_wiki.storage.models import QueryTaskRow, TaskRow

log = logging.getLogger(__name__)


async def list_publications(app, tenant_id, kb_id):
    layout = app.layout
    async with layout.version_lock(tenant_id, kb_id):
        current = layout.resolve_published(tenant_id, kb_id)
        if current is None or not current.is_dir():
            raise NotFoundError(f"知识库 {kb_id} 无已发布版本")
        previous = layout.previous_publication(tenant_id, kb_id)
        versions = []
        for path in (current, previous):
            if path is None:
                continue
            try:
                header = read_revision_header(path)
            except (OSError, ValueError):
                header = {}
            versions.append({"bundle_sha": path.name, "active": path == current,
                             "revision_id": header.get("revision_id"), "page_count": header.get("page_count"),
                             "source_count": header.get("source_count")})
        return {"active_bundle_sha": current.name,
                "previous_bundle_sha": previous.name if previous is not None else None,
                "versions": versions}


async def restore_publication(app, tenant_id, kb_id, bundle_sha, expected_current=""):
    if not re.fullmatch(r"[0-9a-f]{64}", bundle_sha):
        raise ValidationError("bundle_sha 必须是 64 位十六进制哈希")
    layout = app.layout
    async with layout.version_lock(tenant_id, kb_id):
        current = layout.resolve_published(tenant_id, kb_id)
        previous = layout.previous_publication(tenant_id, kb_id)
        if current is None:
            raise NotFoundError("知识库无已发布版本")
        if expected_current and current.name != expected_current:
            raise ConflictError("知识库的当前版本已变化")
        if current.name == bundle_sha:
            return {"bundle_sha": current.name, "previous_bundle_sha": previous.name if previous else None,
                    "status": "active"}
        if previous is None or previous.name != bundle_sha:
            raise NotFoundError("该版本已不在可恢复的两次发布内")

        from jonex_wiki.domain.source_visibility import ensure_sources_visible, ensure_current_facts
        # Only an explicit, compare-and-swap restore may undo a newer
        # editorial decision. Ordinary reads, old links and unguarded legacy
        # callers must still reject superseded knowledge.
        if not expected_current:
            ensure_current_facts(layout, tenant_id, kb_id, previous)
        async with app.session_factory() as session:
            check_backend = getattr(app, "_require_no_mixed_compile", None)
            if check_backend is not None:
                await check_backend(session, tenant_id, kb_id)
            await ensure_sources_visible(session, tenant_id, kb_id, previous)
            running = (await session.execute(select(TaskRow.task_id).where(
                TaskRow.tenant_id == tenant_id, TaskRow.kb_id == kb_id,
                TaskRow.kind == TaskKind.compile.value,
                TaskRow.status.in_([TaskStatus.queued.value, TaskStatus.compiling.value]),
            ))).first()
            if running is not None:
                raise ConflictError("编译进行中，无法切换版本")
            pins = set((await session.execute(select(QueryTaskRow.bundle_sha).where(
                QueryTaskRow.tenant_id == tenant_id, QueryTaskRow.kb_id == kb_id,
                QueryTaskRow.status.in_([TaskStatus.queued.value, TaskStatus.running.value]),
                QueryTaskRow.bundle_sha.isnot(None),
            ))).scalars())

        def validate_target():
            view = ArtifactStoreAdapter(layout, tenant_id=tenant_id, kb_id=kb_id).open_revision(bundle_sha)
            if (view.tenant_id, view.context_id, view.manifest_hash) != (tenant_id, kb_id, bundle_sha):
                raise ValueError("版本归属或哈希不匹配")
            view.verify_integrity()
            from jonex_wiki.domain.reading.authored_edits import metadata
            metadata(view)  # also validate the private editorial state

        try:
            await asyncio.to_thread(validate_target)
        except (OSError, ValueError, KeyError) as exc:
            raise ValidationError("版本完整性校验失败") from exc
        try:
            layout.activate_version(tenant_id, kb_id, bundle_sha, expected_parent=current.name)
        except FileExistsError as exc:
            raise ConflictError("校验期间已有新版本生效，请刷新后重新选择") from exc
        try:
            await asyncio.to_thread(layout.prune_versions, tenant_id, kb_id, 1, pins)
        except OSError:
            log.exception("bundle retention cleanup failed after restore kb=%s", kb_id)
    return {"bundle_sha": bundle_sha, "previous_bundle_sha": current.name, "status": "active"}
