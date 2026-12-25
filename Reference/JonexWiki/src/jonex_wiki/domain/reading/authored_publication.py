"""Atomic publication of a frozen Platform draft batch."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shutil
import uuid
from dataclasses import dataclass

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


def _fingerprint(request):
    return hashlib.sha256(encoded(request.model_dump(mode="json"))).hexdigest()


def _plan(view, request, outline, current_outline):
    overlays, removed = prepare_edits(view, request, outline)
    if (request.decisions or removed or any(name.startswith("articles/authored/") for name in overlays)
            or (outline is not None and outline != current_outline)):
        return overlays, removed
    # The ordinary Markdown edit already proves a net change. Decode the
    # potentially large private ledger only for decision-only/no-op edits.
    records = json.loads(overlays[EDITS])
    if not (records.get("pending") or metadata(view)["articles"] != records["articles"]):
        raise ValidationError("没有需要发布的净改动")
    return overlays, removed


def _build(store, key, view, request, outline, current_outline, revision_id):
    overlays, removed = _plan(view, request, outline, current_outline)
    return store.stage_human_revision(key, view, overlays, removed, revision_id)


@dataclass
class _Prepared:
    signature: str
    key: str
    store: ArtifactStoreAdapter
    batch: str
    base: str
    task: asyncio.Task | None = None
    timer: asyncio.TimerHandle | None = None
    retired: bool = False
    manifest_digest: bytes | None = None
    preview: dict | None = None
    confirming: asyncio.Event | None = None


def _revision(base, signature):
    return "rev_" + hashlib.sha256(encoded([base, signature])).hexdigest()[:40]


def _background(app, coroutine):
    tasks = app.__dict__.setdefault("_authored_cleanup", set())
    task = asyncio.create_task(coroutine)
    tasks.add(task)
    task.add_done_callback(tasks.discard)


def _retire(app, scope, candidate, editor=False):
    candidates = app._editor_bases if editor else app._authored_candidates
    if candidates.get(scope) is not candidate:
        return
    candidates.pop(scope)
    candidate.timer.cancel()
    candidate.retired = True
    if candidate.confirming:
        candidate.confirming.set()

    async def clean():
        await asyncio.gather(candidate.task, return_exceptions=True)
        from jonex_wiki.adapters.editor_layer import remove_retired
        await asyncio.to_thread(remove_retired, app.layout.staging_dir(*scope, candidate.key), scope, draft=True)

    _background(app, clean())


async def discard_prepared(app):
    for scope, candidate in list(getattr(app, "_editor_bases", {}).items()):
        _retire(app, scope, candidate, True)
    for scope, candidate in list(getattr(app, "_authored_candidates", {}).items()):
        _retire(app, scope, candidate)
    await asyncio.gather(*getattr(app, "_authored_cleanup", ()), return_exceptions=True)
    await asyncio.gather(*getattr(app, "_reserve_jobs", {}).values(), return_exceptions=True)


def prime_editor(app, tenant_id, kb_id, view, path):
    """Called on an authorized edit read. No user input is published or saved."""
    files = view._manifest_raw["files"]
    if len(files) < 256 or "catalog.sqlite" not in files:
        return
    from jonex_wiki.adapters.editor_reserve import available
    if available(view):
        return
    scope = tenant_id, kb_id
    if (*scope, view.manifest_hash) in getattr(app, "_reserve_jobs", {}):
        return
    bases = app.__dict__.setdefault("_editor_bases", {})
    prior = bases.get(scope)
    if prior:
        if prior.base == view.manifest_hash and prior.batch == path:
            return
        _retire(app, scope, prior, True)
    if (scope in getattr(app, "_authored_candidates", {}) or
            len(bases) + len(getattr(app, "_authored_cleanup", ())) >= 2):
        return
    store = ArtifactStoreAdapter(app.layout, tenant_id=tenant_id, kb_id=kb_id)
    job = _Prepared("", "editor-" + uuid.uuid4().hex, store, path, view.manifest_hash)

    async def warm():
        try:
            async with app.layout.version_lock(*scope):
                current = app.layout.resolve_published(*scope)
                if job.retired or not current or current.name != job.base:
                    return None
                app.layout.pin_publication_read(*scope, current.name)
            try:
                return await asyncio.to_thread(store.prime_editor, job.key, view, path)
            finally:
                async with app.layout.version_lock(*scope):
                    app.layout.release_publication_read(*scope, current.name)
        except Exception as exc:
            log.info("Editor preparation skipped kb=%s type=%s", kb_id, type(exc).__name__)
            return None

    bases[scope] = job
    job.task = asyncio.create_task(warm())
    job.timer = asyncio.get_running_loop().call_later(180, _retire, app, scope, job, True)

    def drop_failed(task):
        if task.cancelled() or task.exception() or task.result() is None:
            _retire(app, scope, job, True)

    job.task.add_done_callback(drop_failed)


async def _build_for_editor(app, scope, store, key, view, request, outline, current_outline, revision_id, *, draft=None):
    from .semantic_review import admission
    with admission(app, scope).foreground():
        return await _prepare_editor(app, scope, store, key, view, request, outline, current_outline,
                                     revision_id, draft=draft)


async def _prepare_editor(app, scope, store, key, view, request, outline, current_outline, revision_id, *, draft=None):
    bases = getattr(app, "_editor_bases", {})
    job = bases.get(scope)
    if (not job or job.base != view.manifest_hash or len(request.articles) != 1
            or request.articles[0].path != job.batch or request.articles[0].operations
            or request.assets or request.outline is not None):
        job = None
    try:
        from jonex_wiki.adapters.editor_reserve import available
        refill = getattr(app, "_reserve_jobs", {}).get((*scope, view.manifest_hash))
        if not job and refill and not refill.done() and not available(view):
            # Never start a second heavy copy while the matching one is
            # nearly complete. The edit plan needs only the pinned parent.
            changes = await asyncio.to_thread(_plan, view, request, outline, current_outline)
            deadline = asyncio.get_running_loop().time() + .38
            while not refill.done() and not available(view) and asyncio.get_running_loop().time() < deadline:
                await asyncio.wait({refill}, timeout=.02)
            if draft and draft.retired:
                return None
            return await asyncio.to_thread(store.stage_human_revision, key, view, *changes, revision_id)
        if job:
            bases.pop(scope)
            job.timer.cancel()
            # The frozen draft and source comparison only use the published
            # view. They can run while storage for the new version is built.
            try:
                changes = await asyncio.to_thread(_plan, view, request, outline, current_outline)
            finally:
                store.editor_base = await job.task
            return await asyncio.to_thread(store.stage_human_revision, key, view, *changes, revision_id)
        if draft and available(view):
            changes = await asyncio.to_thread(_plan, view, request, outline, current_outline)
            # Debounce consumption of a single-use reserve, not the
            # validation of the latest save. Confirmation wakes it now.
            from jonex_wiki.adapters.editor_layer import ready
            if not ready(view):
                try:
                    await asyncio.wait_for(draft.confirming.wait(), .8)
                except TimeoutError:
                    pass
            if draft.retired:
                return None
            return await asyncio.to_thread(store.stage_human_revision, key, view, *changes, revision_id)
        return await asyncio.to_thread(_build, store, key, view, request, outline, current_outline, revision_id)
    finally:
        if job:
            path = app.layout.staging_dir(*scope, job.key)
            if path.exists():
                _background(app, asyncio.to_thread(shutil.rmtree, path, True))


def _draft_preview(job):
    """Only excerpts of current manual differences, never private merge history."""
    from jonex_wiki.domain.engine.compile.authored_conflicts import PREFIX

    content, = job.store.deferred_private.values()
    state = json.loads(content)
    cases = [case for key, case in state.get("reviews", {}).items() if key.startswith(PREFIX)]
    items = []
    for case in cases[:12]:
        evidence = case["evidence"]
        excerpts = [{"path": e["source_path"], "line": e["line"], "value": e["original"],
                     "quote": e["text"][slice(*e["span"])]} for e in evidence[:8]]
        items.append({"title": case["title"], "state": case["state"], "evidence": excerpts,
                      "evidence_count": len(evidence), "answer_policy": "pending_review"})
    return {"state": "ready", "manual_conflict_count": len(cases), "items": items,
            "table_warnings": state.get("table_warnings", [])}


async def preparation_status(app, tenant_id, kb_id, batch):
    scope = (tenant_id, kb_id)
    unavailable = {"state": "unavailable"}
    async with app.layout.version_lock(*scope):
        published = app.layout.resolve_published(*scope)
        if not published:
            return unavailable
        await app._ensure_read_visible(*scope, published)
        job = getattr(app, "_authored_candidates", {}).get(scope)
        if not job or job.batch != batch or job.base != published.name:
            return unavailable
        if not job.task.done():
            return {"state": "preparing"}
        return job.preview or unavailable


def _manifest_digest(job):
    store = job.store
    path = store._layout.staging_dir(store._tenant_id, store._kb_id, job.key) / "indexes" / "manifest.json"
    return hashlib.sha256(path.read_bytes()).digest()


async def prepare_authored(app, tenant_id, kb_id, payload):
    """Speculative, process-local and incapable of moving a publication pointer."""
    scope = (tenant_id, kb_id)
    candidates = app.__dict__.setdefault("_authored_candidates", {})
    request = AuthoredPublication.model_validate(payload) if payload else None
    signature = _fingerprint(request) if request else None
    prior = candidates.get(scope)
    if prior:
        if prior.signature == signature:
            return {"queued": True}
        _retire(app, scope, prior)
    if (not request or not (request.articles or request.decisions) or request.outline is not None
            or request.assets or len(candidates) + len(getattr(app, "_authored_cleanup", ())) >= 3):
        return {"queued": False}
    layout = app.layout
    store = ArtifactStoreAdapter(layout, tenant_id=tenant_id, kb_id=kb_id)
    store.deferred_private = {}  # no draft ledger in durable history before confirmation
    job = _Prepared(signature, "authored-" + uuid.uuid4().hex, store, request.batch_id, request.base_bundle_sha)
    job.confirming = asyncio.Event()

    def finish():
        job.manifest_digest = _manifest_digest(job)
        job.preview = _draft_preview(job)

    async def warm():
        try:
            reserve = layout.kb_dir(*scope) / "compile" / "editor-reserve" / request.base_bundle_sha
            if (not (reserve / "seal.json").is_file() and not (reserve / "layer.json").is_file()
                    and not (layout.versions_dir(*scope, request.base_bundle_sha) / "editor-layer.json").is_file()
                    and scope not in getattr(app, "_editor_bases", {})):
                try:
                    await asyncio.wait_for(job.confirming.wait(), .15)
                except TimeoutError:
                    pass
            if job.retired:
                return None
            async with layout.version_lock(*scope):
                base = layout.resolve_published(*scope)
                if base is None or base.name != request.base_bundle_sha:
                    return None
                await app._ensure_read_visible(*scope, base)
                layout.pin_publication_read(*scope, base.name)
            try:
                view = await asyncio.to_thread(store.open_revision, base.name)
                result = await _build_for_editor(app, scope, store, job.key, view, request,
                                                 None, None, _revision(base.name, signature), draft=job)
                if result:
                    await asyncio.to_thread(finish)
                return result
            finally:
                async with layout.version_lock(*scope):
                    layout.release_publication_read(*scope, base.name)
        except Exception as exc:
            log.info("Wiki draft preparation skipped kb=%s type=%s", kb_id, type(exc).__name__)
            return None

    candidates[scope] = job
    job.task = asyncio.create_task(warm())
    job.timer = asyncio.get_running_loop().call_later(90, _retire, app, scope, job)
    return {"queued": True}


def _accept_prepared(job, expected, decisions):
    # Staging is mutable storage. Check the manifest and the files again.
    view = job.store.open_staged_revision(job.key)
    if view.manifest_hash != expected or _manifest_digest(job) != job.manifest_digest:
        raise ConflictError("预备版本已变化，请重新发布")
    view.verify_publication()
    if decisions:
        return job.store.confirm_review_time(job.key, view, decisions)
    return expected


def _reuse_outline_review(layout, store, parent, sha):
    """Only for a verified outline-only fork. Never turn a partial check into a clean one."""
    from .semantic_review import CORRECTIONS, read_result, _write

    before = parent._manifest_raw["files"].get(CORRECTIONS)
    if not before:
        return
    previous = read_result(parent)
    status = previous.get("status", {})
    if (status.get("state") != "ready" or status.get("truncated") or status.get("unchecked_rows")
            or status.get("followups") or status.get("blocked_rows") or status.get("drained") is False
            or previous.get("pairs") != [] or status.get("matches") != 0):
        return
    current = store.open_revision(sha)
    if ((current.tenant_id, current.context_id) != (parent.tenant_id, parent.context_id)
            or current.manifest_hash != sha or current._manifest_raw["files"].get(CORRECTIONS) != before
            or read_result(current)):
        return
    # Copy the checked coordinates and query terms, never duplicate model usage.
    inherited = {k: status[k] for k in ("checked_rows", "search_terms", "input_digest", "model") if k in status}
    _write(layout, current, dict(inherited, state="ready", matches=0, calls=0, tokens=0, elapsed_ms=0,
                                 drained=True, phase="complete", total_calls=0, total_tokens=0,
                                 confirmed_count=0, unchecked_rows=[], followups=[],
                                 truncated=False, reused_from=parent.manifest_hash), [])


async def publish_authored(app, tenant_id, kb_id, payload):
    from .semantic_review import admission
    with admission(app, (tenant_id, kb_id)).foreground():
        return await _commit_authored(app, tenant_id, kb_id, payload)


async def _commit_authored(app, tenant_id, kb_id, payload):
    try:
        request = AuthoredPublication.model_validate(payload)
    except ModelValidationError as exc:
        fields = "、".join(".".join(map(str, item["loc"])) for item in exc.errors()[:5])
        raise ValidationError(f"批量发布参数无效：{fields}") from exc
    if not request.articles and request.outline is None and not request.decisions:
        raise ValidationError("没有需要发布的改动")

    layout = app.layout
    root = layout.kb_dir(tenant_id, kb_id) / "compile"
    path = root / "authored-published" / f"{request.batch_id}.json"
    request_sha = _fingerprint(request)
    if (root / "publish-intent.json").exists():
        await asyncio.to_thread(layout.recover_publication, tenant_id, kb_id)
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
        view = store.open_revision(published.name)
        for version in (published, layout.previous_publication(tenant_id, kb_id)):
            if version is None:
                continue
            record = metadata(view if version == published else store.open_revision(version.name))
            if record.get("batch_id") == request.batch_id:
                if record.get("request_sha256") != request_sha:
                    raise ConflictError("这批发布已有不同内容，无法重用其批次号")
                return {"batch_id": request.batch_id, "bundle_sha": version.name,
                        "previous_bundle_sha": record["previous_bundle_sha"], "status": "published"}
        if published.name != request.base_bundle_sha:
            raise ConflictError("发布版本已变化，请检查最新版本后重新提交")
        del record
        # An immutable generated directory can be read again from the same
        # version at rollback. Only a mutable legacy DB outline needs freezing.
        need_outline = request.outline is not None
        if not need_outline and OUTLINE not in view.list_entries(OUTLINE):
            from jonex_wiki.storage.repos import OutlineRepo
            async with app.session_factory() as session:
                need_outline = await OutlineRepo().get_active(session, tenant_id, kb_id) is not None
        outline_view = (await app._outline_service().get_view(tenant_id, kb_id, pub=published)
                        if need_outline else {"outline": None})
        current_outline = outline_view["outline"]
        if (request.outline is not None and "base_outline" in request.model_fields_set
                and request.base_outline != current_outline):
            raise ConflictError("目录已变化，请检查并合并最新目录")
        outline = (normalized_outline(request.outline, outline_view["pages"])
                   if request.outline is not None else None)
        legacy_base = current_outline
        layout.pin_publication_read(tenant_id, kb_id, published.name)

    scope = (tenant_id, kb_id)
    candidates = getattr(app, "_authored_candidates", {})
    job = candidates.get(scope)
    if job and job.signature != request_sha:
        _retire(app, scope, job)
        job = None
    if job:
        candidates.pop(scope)
        job.timer.cancel()
        job.confirming.set()
    preparation = "ready" if job and job.task.done() else "preparing"
    key = job.key if job else "authored-" + uuid.uuid4().hex
    revision_id = _revision(published.name, request_sha)

    async def prepare_candidate():
        nonlocal preparation
        if job:
            expected = await job.task
            if expected:
                return await asyncio.to_thread(_accept_prepared, job, expected, request.decisions)
            from jonex_wiki.adapters.editor_layer import remove_retired
            await asyncio.to_thread(remove_retired, layout.staging_dir(*scope, key), scope, draft=True)
            job.store.deferred_private.clear()
            preparation = "fallback"
        return await _build_for_editor(app, scope, store, key, view, request, outline, current_outline, revision_id)

    work = asyncio.create_task(prepare_candidate())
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
            if job:
                for private_path, content in job.store.deferred_private.items():
                    await asyncio.to_thread(layout.atomic_write, private_path, content)
            if legacy_base is not None and OUTLINE not in view.list_entries(OUTLINE):
                snapshot = root / "activation-outlines" / published.name
                if not snapshot.is_file():
                    layout.atomic_write(snapshot, encoded(legacy_base))
            result = {"bundle_sha": expected_sha, "previous_bundle_sha": published.name, "status": "published"}
            completed = job.store if job and preparation != "fallback" else store
            if completed.layered_edit:
                result["edit_base"] = "immutable_base"
                if (request.outline is not None and not request.articles and not request.decisions
                        and getattr(completed, "outline_parent", None) == published.name):
                    result["unchanged_articles_from"] = published.name
            elif completed.reserve_proofs:
                result["edit_base"] = "verified_reserve"
            if job:
                result["preparation"] = preparation
            transaction = dict(result, batch_id=request.batch_id, request_sha256=request_sha)
            commit = asyncio.create_task(store.publish_revision(
                key, tenant_id=tenant_id, context_id=kb_id, revision_id=revision_id,
                transaction=transaction))
            try:
                sha = await asyncio.shield(commit)
            except asyncio.CancelledError:
                # Never let the finalizer delete a stage under an in-flight commit.
                await asyncio.gather(commit, return_exceptions=True)
                raise
            except FileExistsError as exc:
                prior = _receipt(path, request_sha, request.batch_id)
                if prior is not None:
                    return prior
                raise ConflictError("发布期间已有新版本生效，草稿可以重新发布") from exc
            if "unchanged_articles_from" in result:
                try:
                    await asyncio.to_thread(_reuse_outline_review, layout, store, view, sha)
                except Exception:
                    # Publication has completed. A miss falls back to the ordinary worker.
                    log.warning("Outline review reuse skipped kb=%s", kb_id, exc_info=True)
            _schedule_retention(app, scope, sha, completed.layered_edit)
            from jonex_wiki.adapters.editor_reserve import MIN_FILES
            if len(view._manifest_raw["files"]) >= MIN_FILES and not completed.layered_edit:
                _replenish(app, scope, sha, completed.reserve_source)
            return {**result, "batch_id": request.batch_id}
    finally:
        async with layout.version_lock(tenant_id, kb_id):
            layout.release_publication_read(tenant_id, kb_id, published.name)
        from jonex_wiki.adapters.editor_layer import remove_retired
        await asyncio.to_thread(remove_retired, layout.staging_dir(*scope, key), scope, draft=True)


def _schedule_retention(app, scope, sha, layered):
    """One pending sweep per KB. Never make confirmation wait for task pins."""
    pending = app.__dict__.setdefault("_authored_retention", {})
    queued = scope in pending
    pending[scope] = (sha, layered)
    if queued:
        return

    async def sweep():
        # Leave the just-committed reader and back-to-back saves priority.
        await asyncio.sleep(.25)
        tenant_id, kb_id = scope
        retired = []
        async with app.layout.version_lock(*scope):
            expected, is_layer = pending.pop(scope)
            current = app.layout.resolve_published(*scope)
            if not current or current.name != expected:
                return
            try:
                async with app.session_factory() as session:
                    pins = set((await session.execute(select(QueryTaskRow.bundle_sha).where(
                        QueryTaskRow.tenant_id == tenant_id, QueryTaskRow.kb_id == kb_id,
                        QueryTaskRow.status.in_([TaskStatus.queued.value, TaskStatus.running.value]),
                        QueryTaskRow.bundle_sha.isnot(None),
                    ))).scalars())
                worker = asyncio.create_task(asyncio.to_thread(
                    app.layout.prune_versions, *scope, 1, pins, retired=retired))
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    await asyncio.gather(worker, return_exceptions=True)
                    raise
            except Exception:
                log.exception("Could not prune older authored publications kb=%s", kb_id)
        if retired:
            await _remove_retired(app, scope, retired, is_layer)

    _background(app, sweep())


async def _remove_retired(app, scope, directories, layered):
    """Retiring a complete sibling invalidates the base's hard-link ctimes."""
    from jonex_wiki.adapters.editor_layer import has_bulk, remove_retired
    refresh = layered and any(has_bulk(path) for path in directories)
    for path in directories:
        await asyncio.to_thread(remove_retired, path, scope)
    if refresh:
        async with app.layout.version_lock(*scope):
            current = app.layout.resolve_published(*scope)
            if current:
                _replenish(app, scope, current.name)


def _replenish(app, scope, sha, carried=None):
    """Only the latest publication needs a replacement. Do not hold the version lock during IO."""
    from jonex_wiki.adapters.editor_reserve import backup, build, _root
    layout = app.layout
    budget = app.__dict__.setdefault("_reserve_builders", asyncio.Semaphore(1))
    jobs = app.__dict__.setdefault("_reserve_jobs", {})
    identity = (*scope, sha)
    if identity in jobs or len(jobs) >= 8:
        if carried:
            _background(app, asyncio.to_thread(carried["temp"].cleanup))
        return

    async def fill():
        async with budget:
            async with layout.version_lock(*scope):
                current = layout.resolve_published(*scope)
                if not current or current != layout.versions_dir(*scope, sha) or layout.compilation_paused(*scope):
                    return
                layout.pin_publication_read(*scope, sha)
            work = None
            try:
                owner = ArtifactStoreAdapter(layout, tenant_id=scope[0], kb_id=scope[1])
                view = await asyncio.to_thread(owner.open_revision, sha)
                from jonex_wiki.adapters.editor_layer import ready, finalize_proofs
                if ready(view):
                    await asyncio.to_thread(finalize_proofs, owner, sha)
                    return
                try:
                    work = await asyncio.to_thread(build, view, carried)
                except (OSError, ValueError):
                    if not carried:
                        raise
                    work = await asyncio.to_thread(build, view)
                if work:
                    async with layout.version_lock(*scope):
                        if layout.resolve_published(*scope) == current and not _root(view).exists():
                            work.rename(_root(view))
                    if not work.exists() and (_root(view) / "backup-pending").is_file():
                        await asyncio.to_thread(backup, _root(view))
            except Exception as exc:
                log.info("Could not replenish edit reserve type=%s", type(exc).__name__)
            finally:
                async with layout.version_lock(*scope):
                    layout.release_publication_read(*scope, sha)
                if work and work.exists():
                    await asyncio.to_thread(shutil.rmtree, work, True)

    jobs[identity] = asyncio.create_task(fill())
    jobs[identity].add_done_callback(lambda _: jobs.pop(identity, None))
    if carried:
        jobs[identity].add_done_callback(lambda _: _background(app, asyncio.to_thread(carried["temp"].cleanup)))
