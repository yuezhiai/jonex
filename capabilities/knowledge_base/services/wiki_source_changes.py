"""Apply a confirmed set of Wiki source additions and withdrawals as one publication."""

import logging
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, text

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import (
    InvalidParameterError, PermissionDeniedError, ResourceConflictError, ResourceNotFoundError,
)
from jonex_core.common.tenant import require_tenant, tenant_scope

from ..models import DocStatus, KnowledgeDocument, KnowledgeInfo, WikiSourceChange
from ..models.wiki_source_change import OPEN_WIKI_SOURCE_CHANGE_STATES
from ..repository.task_center_repository import TaskCenterDocumentRepository
from ..models.task_center import ACTIVE_STATES
from .kb_type_service import get_kb_type_or_none

logger = logging.getLogger(__name__)
WIKI_SOURCE_CHANGE_MARKER = "wiki_source_change_id"
_WAIT_LIMIT = timedelta(minutes=30)
_MAX_MEMBERS = 50
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_BUNDLE = re.compile(r"[a-f0-9]{64}")
_INCOMING_STATES = (DocStatus.PENDING.value, DocStatus.PARSING.value, DocStatus.INGESTING.value, DocStatus.READY.value)


def _source_identity(row):
    return {"document_id": row.id, "content_generation": row.content_generation,
            "storage_key": row.storage_key or row.file_path}


def _has_expected_version(row, expected):
    return row is not None and _source_identity(row) == expected


def _abort_unapplied(change, rows, error):
    # Only an explicit rejection can restore reads after the durable handoff.
    for expected in change.removed_sources:
        row = rows.get(expected["document_id"])
        if _has_expected_version(row, expected) and row.status == DocStatus.DELETING.value:
            row.status = DocStatus.READY.value
    change.status, change.error = "failed", error[:1000]


def _response(change):
    return {
        "knowledge_base_id": change.knowledge_base_id,
        "change_id": change.change_id,
        "status": change.status,
        "parent_bundle": change.parent_bundle,
        "add_document_ids": [item["document_id"] for item in change.added_sources],
        "remove_document_ids": [item["document_id"] for item in change.removed_sources],
        "compile_task_id": change.compile_task_id,
        "published_bundle": change.published_bundle,
        "error": change.error,
    }


async def _lock_upload_window(session, tenant_id, kb_id, *, wait=False):
    function = "pg_advisory_xact_lock" if wait else "pg_try_advisory_xact_lock"
    result = await session.execute(text(f"SELECT {function}(hashtext(:key))"),
                                   {"key": f"jonex-upload-window:{tenant_id}:{kb_id}"})
    return wait or bool(result.scalar())


async def _documents(session, tenant_id, kb_id, ids):
    rows = (await session.execute(select(KnowledgeDocument).where(
        KnowledgeDocument.tenant_id == tenant_id,
        KnowledgeDocument.knowledge_base_id == kb_id,
        KnowledgeDocument.is_deleted == 0,
        KnowledgeDocument.id.in_(ids),
    ).order_by(KnowledgeDocument.id).with_for_update())).scalars()
    return {row.id: row for row in rows}


async def _may_withdraw(session, row):
    if row is None or row.status != DocStatus.READY.value or row.llm_wiki_compile_status != "compiled":
        return False
    tasks = TaskCenterDocumentRepository(session)
    return not (await tasks.exists_active(row.id, row.tenant_id)
                or await tasks.exists_released_with_active_task(row.id, row.tenant_id))


async def _read_change(session, tenant_id, kb_id, change_id):
    return await session.get(WikiSourceChange, (tenant_id, kb_id, change_id))


async def reserved_wiki_additions(session, tenant_id, kb_id):
    """Exclude confirmed additions from the ordinary upload patrol until this operation owns them."""
    row = (await session.execute(select(WikiSourceChange.added_sources).where(
        WikiSourceChange.tenant_id == tenant_id, WikiSourceChange.knowledge_base_id == kb_id,
        WikiSourceChange.status.in_(OPEN_WIKI_SOURCE_CHANGE_STATES),
    ))).scalar_one_or_none()
    return {item["document_id"] for item in row or []}


async def ensure_wiki_source_member_mutable(session, tenant_id, kb_id, document_id, *, wait=True):
    """Serialize a prospective independent mutation with confirmation and intake."""
    kind = (await session.execute(select(KnowledgeInfo.kb_type).where(
        KnowledgeInfo.tenant_id == tenant_id, KnowledgeInfo.id == kb_id, KnowledgeInfo.is_deleted == 0,
    ))).scalar_one_or_none()
    if kind != "jonex_wiki":
        return
    if not await _lock_upload_window(session, tenant_id, kb_id, wait=wait):
        raise ResourceConflictError(message="WIKI_MIXED_KB_BUSY")
    operation = (await session.execute(select(
        WikiSourceChange.added_sources, WikiSourceChange.removed_sources, WikiSourceChange.status,
    ).where(
        WikiSourceChange.tenant_id == tenant_id, WikiSourceChange.knowledge_base_id == kb_id,
        WikiSourceChange.status.in_(OPEN_WIKI_SOURCE_CHANGE_STATES),
    ))).one_or_none()
    if operation is None:
        return
    additions, withdrawals, status = operation
    if any(item["document_id"] == document_id for side in (additions, withdrawals) for item in side):
        raise ResourceConflictError(message="WIKI_MIXED_MEMBER_RESERVED")
    if status != "preparing":
        raise ResourceConflictError(message="WIKI_MIXED_KB_BUSY")


async def _can_submit(session, change):
    from .kb_permission_service import KB_MANAGER, get_kb_grant_role
    from .space_permission_service import SPACE_MANAGER, has_space_role, is_tenant_admin, require_space_active

    tenant_id, actor = change.tenant_id, change.actor_id
    kb = (await session.execute(select(KnowledgeInfo.space_id, KnowledgeInfo.kb_type).where(
        KnowledgeInfo.id == change.knowledge_base_id, KnowledgeInfo.tenant_id == tenant_id,
        KnowledgeInfo.is_deleted == 0,
    ))).one_or_none()
    if kb is None or kb.kb_type != "jonex_wiki":
        return False
    if kb.space_id:
        try:
            await require_space_active(tenant_id, kb.space_id)
        except (PermissionDeniedError, ResourceNotFoundError):
            return False
        if await has_space_role(tenant_id, kb.space_id, actor, SPACE_MANAGER):
            return True
    return await is_tenant_admin(tenant_id, actor) or (
        bool(kb.space_id) and await get_kb_grant_role(tenant_id, change.knowledge_base_id, actor) == KB_MANAGER
    )


class WikiSourceChangeService:
    async def confirm(self, tenant_id, data, *, actor_id):
        from .jonex_wiki_service import JonexWikiService

        tenant_id = require_tenant(tenant_id)
        kb_id, change_id = data["knowledge_base_id"], data["change_id"]
        additions, withdrawals = data.get("add_document_ids"), data.get("remove_document_ids")
        if not actor_id or actor_id == "anonymous":
            raise InvalidParameterError(message="需要登录后确认 Wiki 来源变更")
        if (not isinstance(change_id, str) or not _ID.fullmatch(change_id)
                or not all(isinstance(items, list) and 0 < len(items) <= _MAX_MEMBERS for items in (additions, withdrawals))
                or not all(isinstance(item, str) and _ID.fullmatch(item) for item in additions + withdrawals)
                or len(set(additions + withdrawals)) != len(additions) + len(withdrawals)):
            raise InvalidParameterError(message="Wiki 来源变更需包含唯一、互不重叠的新增和撤回文档")
        additions, withdrawals = sorted(additions), sorted(withdrawals)
        if await get_kb_type_or_none(tenant_id, kb_id) != "jonex_wiki":
            raise ResourceNotFoundError(message="Jonex Wiki 知识库不存在")
        compiler = JonexWikiService()
        async with get_db_session() as session:
            await _lock_upload_window(session, tenant_id, kb_id, wait=True)
            previous = await _read_change(session, tenant_id, kb_id, change_id)
            if previous is not None:
                result = _response(previous)
                if ((result["add_document_ids"], result["remove_document_ids"]) != (additions, withdrawals)
                        or data.get("parent_bundle") not in (None, result["parent_bundle"])):
                    raise ResourceConflictError(message="WIKI_MIXED_CHANGE_ID_REUSED")
                return result
            if await reserved_wiki_additions(session, tenant_id, kb_id):
                raise ResourceConflictError(message="该知识库另有一批来源变更正在处理")
            rows = await _documents(session, tenant_id, kb_id, additions + withdrawals)
            if len(rows) != len(additions) + len(withdrawals):
                raise ResourceNotFoundError(message="部分指定文档不存在")
            if (any(rows[doc].status not in _INCOMING_STATES
                    or rows[doc].llm_wiki_compile_status not in (None, "stale") for doc in additions)
                    or not all([await _may_withdraw(session, rows[doc]) for doc in withdrawals])):
                raise ResourceConflictError(message="新增须尚未编译，撤回须为已发布且没有在途任务的文档")
            active = (await compiler.get_compilation_state(tenant_id, kb_id)).get("active_bundle")
            expected = data.get("parent_bundle")
            if (not isinstance(active, str) or not _BUNDLE.fullmatch(active)
                    or (expected is not None and expected != active)):
                raise ResourceConflictError(message="WIKI_MIXED_PARENT_CHANGED")
            for document_id in additions:
                row = rows[document_id]
                if (row.extra_metadata or {}).get(WIKI_SOURCE_CHANGE_MARKER):
                    row.extra_metadata = {**row.extra_metadata, WIKI_SOURCE_CHANGE_MARKER: change_id}
            now = datetime.now(timezone.utc)
            change = WikiSourceChange(tenant_id=tenant_id, knowledge_base_id=kb_id, change_id=change_id,
                parent_bundle=active, status="preparing", actor_id=str(actor_id), created_at=now,
                expires_at=now + _WAIT_LIMIT, added_sources=[_source_identity(rows[doc]) for doc in additions],
                removed_sources=[_source_identity(rows[doc]) for doc in withdrawals])
            session.add(change)
            return _response(change)

    async def get(self, tenant_id, kb_id, change_id):
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            change = await _read_change(session, tenant_id, kb_id, change_id)
            if change is None:
                raise ResourceNotFoundError(message="Wiki 来源变更不存在")
            return _response(change)

    async def patrol(self, limit=20):
        async with get_db_session() as session:
            scopes = (await session.execute(select(
                WikiSourceChange.tenant_id, WikiSourceChange.knowledge_base_id, WikiSourceChange.change_id,
            ).where(WikiSourceChange.status.in_(OPEN_WIKI_SOURCE_CHANGE_STATES))
                .order_by(WikiSourceChange.created_at, WikiSourceChange.change_id).limit(limit))).all()
        for tenant_id, kb_id, change_id in scopes:
            try:
                with tenant_scope(tenant_id):
                    await self._advance(tenant_id, kb_id, change_id)
            except Exception:
                logger.exception("Wiki source change patrol failed kb=%s change=%s", kb_id, change_id)
        return len(scopes)

    async def _advance(self, tenant_id, kb_id, change_id):
        from .jonex_wiki_service import JonexWikiService

        compiler = JonexWikiService()
        # Commit the exact delivery and compile model before sending an engine request.
        async with get_db_session() as session:
            if not await _lock_upload_window(session, tenant_id, kb_id):
                return
            change = await _read_change(session, tenant_id, kb_id, change_id)
            if change is None or change.status not in OPEN_WIKI_SOURCE_CHANGE_STATES:
                return
            if change.status == "preparing":
                await self._prepare(session, compiler, change)
                if change.status != "submitting":
                    return
        async with get_db_session() as session:
            if not await _lock_upload_window(session, tenant_id, kb_id):
                return
            change = await _read_change(session, tenant_id, kb_id, change_id)
            if change.status == "submitting":
                await self._submit(session, compiler, change)
            if change.status != "compiling":
                return
        # A later transaction owns cleanup only after PG recorded the engine acknowledgement.
        async with get_db_session() as session:
            if not await _lock_upload_window(session, tenant_id, kb_id):
                return
            change = await _read_change(session, tenant_id, kb_id, change_id)
            if change.status != "compiling":
                return
            result = await compiler.get_compile_status(kb_id, tenant_id, kb_id, change.compile_task_id)
            if result.get("status") == "completed":
                bundle = (result.get("summary") or {}).get("bundle_sha")
                if not isinstance(bundle, str) or not _BUNDLE.fullmatch(bundle):
                    return
                change.status, change.published_bundle = "done", bundle
            elif result.get("status") in ("failed", "cancelled"):
                change.status, change.error = "failed", str(result.get("error") or "WIKI_MIXED_COMPILE_FAILED")[:1000]
            else:
                return
            # Source withdrawal was durably accepted with the task. Do not
            # delete in-flight inputs or strand DELETING rows on a failed run.
            await self._finish_withdrawals(tenant_id, kb_id,
                [(item["document_id"], change.actor_id) for item in change.removed_sources])

    async def _prepare(self, session, compiler, change):
        from .jonex_wiki_service import stage_jonex_wiki_ingest_source

        now = datetime.now(timezone.utc)
        if now >= change.expires_at:
            change.status, change.error = "failed", "WIKI_MIXED_DELIVERY_EXPIRED"
            return
        tenant_id, kb_id = change.tenant_id, change.knowledge_base_id
        expected = change.added_sources + change.removed_sources
        rows = await _documents(session, tenant_id, kb_id, [item["document_id"] for item in expected])
        if not all(_has_expected_version(rows.get(item["document_id"]), item) for item in expected):
            change.status, change.error = "failed", "WIKI_MIXED_GENERATION_CHANGED"
            return
        incoming = [rows[item["document_id"]] for item in change.added_sources]
        if (any(row.status not in _INCOMING_STATES or row.llm_wiki_compile_status not in (None, "stale")
                for row in incoming)
                or not all([await _may_withdraw(session, rows[item["document_id"]])
                            for item in change.removed_sources])):
            change.status, change.error = "failed", "WIKI_MIXED_MEMBER_UNAVAILABLE"
            return
        waiting = any(row.status != DocStatus.READY.value for row in incoming)
        pending = [row for row in incoming if row.status == DocStatus.PENDING.value]
        if waiting and not pending:
            return
        if not await _can_submit(session, change):
            change.status, change.error = "failed", "WIKI_MIXED_PERMISSION_CHANGED"
            return
        if waiting:
            from .document_service import DocumentService

            space_id = (await session.execute(select(KnowledgeInfo.space_id).where(
                KnowledgeInfo.tenant_id == tenant_id, KnowledgeInfo.id == kb_id,
                KnowledgeInfo.is_deleted == 0,
            ))).scalar_one_or_none()
            if not space_id:
                change.status, change.error = "failed", "WIKI_MIXED_MEMBER_UNAVAILABLE"
                return
            for row in pending:
                await DocumentService.arm_confirmed_wiki_upload(
                    session, row, space_id=space_id, operator_id=change.actor_id, change_id=change.change_id,
                )
            return
        documents = []
        for doc in incoming:
            relative = await stage_jonex_wiki_ingest_source(
                doc.id, file_name=doc.file_name, storage_key=doc.storage_key or "",
                file_path=doc.file_path or "", storage_backend=doc.storage_backend,
                content_generation=doc.content_generation, tenant_id=tenant_id, kb_id=kb_id,
            )
            documents.append({"document_id": doc.id, "source_name": doc.file_name,
                              "source_path": relative, "content_generation": doc.content_generation})
        change.delivery = {"documents": documents, "model": await compiler.get_compile_model(tenant_id, kb_id),
                           "schema_version": await compiler.get_active_schema_version(tenant_id, kb_id)}
        for item in change.removed_sources:
            rows[item["document_id"]].status = DocStatus.DELETING.value
        change.status = "submitting"

    async def _submit(self, session, compiler, change):
        tenant_id, kb_id = change.tenant_id, change.knowledge_base_id
        withdrawals = [item["document_id"] for item in change.removed_sources]
        additions = [item["document_id"] for item in change.added_sources]
        rows = await _documents(session, tenant_id, kb_id, additions + withdrawals)
        if not all(_has_expected_version(rows.get(item["document_id"]), item)
                   for item in change.added_sources + change.removed_sources):
            _abort_unapplied(change, rows, "WIKI_MIXED_GENERATION_CHANGED")
            return
        try:
            result = await compiler.apply_document_changes(
                tenant_id, kb_id, change_id=change.change_id, parent_bundle=change.parent_bundle,
                documents=change.delivery["documents"], remove_document_ids=withdrawals, model=change.delivery["model"],
            )
        except ResourceConflictError as exc:
            if exc.message == "WIKI_MIXED_KB_BUSY":
                if datetime.now(timezone.utc) >= change.expires_at:
                    _abort_unapplied(change, rows, "WIKI_MIXED_DELIVERY_EXPIRED")
                return
            _abort_unapplied(change, rows, str(exc.message))
            return
        except (InvalidParameterError, ResourceNotFoundError) as exc:
            _abort_unapplied(change, rows, str(exc.message))
            return
        accepted = {d["document_id"]: d for d in result["documents"]}
        task_id = result.get("task_id")
        if not task_id or set(withdrawals) != set(result["removed_document_ids"]) or set(accepted) != set(additions):
            raise RuntimeError("WIKI_MIXED_ENGINE_RECEIPT_MISMATCH")
        owners = TaskCenterDocumentRepository(session)
        for document_id in additions:
            row = rows[document_id]
            metadata = dict(row.extra_metadata or {})
            if metadata.get(WIKI_SOURCE_CHANGE_MARKER) == change.change_id:
                metadata.pop(WIKI_SOURCE_CHANGE_MARKER)
            owner = await owners.read(document_id, tenant_id)
            if (owner is not None and owner.state in ACTIVE_STATES and owner.current_step == "parse"
                    and owner.execution_id is None and owner.handled_execution_id is not None):
                metadata["jonex_wiki_compile_parse_execution_id"] = owner.handled_execution_id
            if metadata != (row.extra_metadata or {}):
                row.extra_metadata = metadata
            row.llm_wiki_compile_status = "compiling"
            row.llm_wiki_task_id = task_id
            row.llm_wiki_compile_requested_at = datetime.now(timezone.utc).replace(tzinfo=None)
            row.llm_wiki_compile_error = None
            row.llm_wiki_compile_warnings = accepted[document_id].get("warnings") or []
            row.llm_wiki_target_schema_version = change.delivery["schema_version"]
        change.compile_task_id, change.status = task_id, "compiling"

    async def _finish_withdrawals(self, tenant_id, kb_id, removals):
        from .document_service import DocumentService

        service = DocumentService()
        for document_id, actor_id in removals:
            try:
                await service.delete_document(tenant_id, document_id, {"knowledge_base_id": kb_id},
                    user_id=actor_id, audit_action="wiki_source_change", _resume_deleting=True)
            except ResourceNotFoundError:
                continue
