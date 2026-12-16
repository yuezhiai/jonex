"""Atomic publication of a frozen Platform draft batch."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shutil
import uuid

from pydantic import ValidationError as ModelValidationError
from sqlalchemy import select

from jonex_wiki.adapters.artifact_store import ArtifactStoreAdapter
from jonex_wiki.domain.reading.authored_edits import (
    AuthoredPublication, EDITS, OUTLINE, encoded, metadata, normalized_outline, prepare_edits,
)
from jonex_wiki.kernel.errors import ConflictError, NotFoundError, ValidationError
from jonex_wiki.kernel.task import TaskStatus
from jonex_wiki.storage.models import QueryTaskRow

log = logging.getLogger(__name__)


def _receipt(path, request_sha, batch_id):
    if not path.is_file():
        return None
    value = json.loads(path.read_bytes())
    if value.pop("request_sha256") != request_sha:
        raise ConflictError("这批发布已有不同内容，无法重用其批次号")
    value["batch_id"] = batch_id
    return value


async def publish_authored(app, tenant_id, kb_id, payload):
    try:
        request = AuthoredPublication.model_validate(payload)
    except ModelValidationError as exc:
        fields = "、".join(".".join(map(str, item["loc"])) for item in exc.errors()[:5])
        raise ValidationError(f"批量发布参数无效：{fields}") from exc
    if not request.articles and request.outline is None:
        raise ValidationError("没有需要发布的改动")

    layout = app.layout
    root = layout.kb_dir(tenant_id, kb_id) / "compile"
    path = root / "authored-published" / f"{request.batch_id}.json"
    request_sha = hashlib.sha256(encoded(request.model_dump(mode="json"))).hexdigest()
    store = ArtifactStoreAdapter(layout, tenant_id=tenant_id, kb_id=kb_id)
    async with layout.version_lock(tenant_id, kb_id):
        published = layout.resolve_published(tenant_id, kb_id)
        if published is None or not published.is_dir():
            raise NotFoundError("知识库尚无可编辑的发布版本")
        await app._ensure_read_visible(tenant_id, kb_id, published)
        prior = _receipt(path, request_sha, request.batch_id)
        if prior is not None:
            return prior
        # Reconcile a successful pointer switch if its response/receipt write
        # was interrupted. Never activate an already published batch again.
        for version in (published, layout.previous_publication(tenant_id, kb_id)):
            if version is None:
                continue
            record = metadata(store.open_revision(version.name))
            if record.get("batch_id") == request.batch_id:
                if record.get("request_sha256") != request_sha:
                    raise ConflictError("这批发布已有不同内容，无法重用其批次号")
                return {"batch_id": request.batch_id, "bundle_sha": version.name,
                        "previous_bundle_sha": record["previous_bundle_sha"], "status": "published"}
        if published.name != request.base_bundle_sha:
            raise ConflictError("发布版本已变化，请检查最新版本后重新提交")
        view = store.open_revision(published.name)
        outline_view = await app._outline_service().get_view(tenant_id, kb_id, pub=published)
        current_outline = outline_view["outline"]
        if (request.outline is not None and "base_outline" in request.model_fields_set
                and request.base_outline != current_outline):
            raise ConflictError("目录已变化，请检查并合并最新目录")
        outline = (normalized_outline(request.outline, outline_view["pages"])
                   if request.outline is not None else None)
        legacy_base = current_outline
        layout.pin_publication_read(tenant_id, kb_id, published.name)

    key = "authored-" + uuid.uuid4().hex
    revision_id = "rev_" + hashlib.sha256(encoded([published.name, request_sha])).hexdigest()[:40]
    def prepare_candidate():
        overlays, removed = prepare_edits(view, request, outline, legacy_base=legacy_base)
        previous_records = metadata(view)
        next_records = json.loads(overlays[EDITS])
        article_changes = (bool(removed) or previous_records["articles"] != next_records["articles"]
                           or any(name.startswith("articles/authored/") for name in overlays))
        directory_changes = outline is not None and outline != current_outline
        if not article_changes and not directory_changes:
            raise ValidationError("没有需要发布的净改动")
        return store.stage_human_revision(key, view, overlays, removed, revision_id)

    work = asyncio.create_task(asyncio.to_thread(prepare_candidate))
    try:
        # Cancellation must not race cleanup against the worker still writing
        # the private candidate. The visible pointer cannot be changed here.
        try:
            expected_sha = await asyncio.shield(work)
        except asyncio.CancelledError:
            await asyncio.gather(work, return_exceptions=True)
            raise
        async with layout.version_lock(tenant_id, kb_id):
            prior = _receipt(path, request_sha, request.batch_id)
            if prior is not None:
                return prior
            current = layout.resolve_published(tenant_id, kb_id)
            if current != published:
                if current is not None and current.name == expected_sha:
                    return {"batch_id": request.batch_id, "bundle_sha": expected_sha,
                            "previous_bundle_sha": published.name, "status": "published"}
                raise ConflictError("发布期间已有新版本生效，草稿可以重新发布")
            await app._ensure_read_visible(tenant_id, kb_id, published)
            if legacy_base is not None and OUTLINE not in view.list_entries(OUTLINE):
                snapshot = root / "activation-outlines" / published.name
                if not snapshot.is_file():
                    layout.atomic_write(snapshot, encoded(legacy_base))
            # Reusing the regular atomic publish makes all readers see the new
            # article, index, directory and attachment set together.
            sha = await store.publish_revision(
                key, tenant_id=tenant_id, context_id=kb_id, revision_id=revision_id)
            result = {"bundle_sha": sha, "previous_bundle_sha": published.name, "status": "published"}
            try:
                layout.atomic_write(path, encoded({**result, "request_sha256": request_sha}))
            except OSError:
                log.exception("Could not write authored publication receipt kb=%s batch=%s",
                              kb_id, request.batch_id)
            try:
                async with app.session_factory() as session:
                    pins = set((await session.execute(select(QueryTaskRow.bundle_sha).where(
                        QueryTaskRow.tenant_id == tenant_id, QueryTaskRow.kb_id == kb_id,
                        QueryTaskRow.status.in_([TaskStatus.queued.value, TaskStatus.running.value]),
                        QueryTaskRow.bundle_sha.isnot(None),
                    ))).scalars())
                await asyncio.to_thread(layout.prune_versions, tenant_id, kb_id, 1, pins)
            except Exception:
                log.exception("Could not prune older authored publications kb=%s", kb_id)
            return {**result, "batch_id": request.batch_id}
    finally:
        async with layout.version_lock(tenant_id, kb_id):
            layout.release_publication_read(tenant_id, kb_id, published.name)
        await asyncio.to_thread(shutil.rmtree, layout.staging_dir(tenant_id, kb_id, key), True)
