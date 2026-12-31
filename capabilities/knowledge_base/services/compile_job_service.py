"""开放 API 知识编译作业（CompileJob）适配层。

CompileJob 是 ``knowledge_base`` 内统一的知识编译作业抽象，适配三类引擎：
``lightrag_ontology`` / ``openkb`` / ``jonex_wiki``。对外只通过
``ecosystem_management.open_api_operations`` 暴露状态（``job_id`` 与 ``operation_id`` 同值），
本模块负责引擎分派、按 scope 提交、冲突判定与状态归并。

关键语义：
- ``scope=document`` 默认：只处理指定文档；JonexWiki 文档级直接 claim + 提交单文档
  产物，**不走** ``ensure_parsed_sources_current`` 的整库解析自愈；
- ``scope=knowledge_base`` 显式：整库编译，由调用方做高确认与并发限流；
- 同一 ``(tenant, kb, scope, target, engine)`` 进行中的作业唯一；
- 状态映射为统一 operation 状态机（pending/running/succeeded/failed/cancelled）。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import select

from jonex_core.common import get_db_session, get_logger
from jonex_core.common.exceptions import (
    InvalidParameterError,
    JonexException,
    ResourceConflictError,
    ResourceNotFoundError,
    ServiceUnavailableError,
)
from jonex_core.common.i18n import translate
from jonex_core.common.open_api_operation import (
    STATUS_FAILED,
    STATUS_PENDING,
    STATUS_RUNNING,
    STATUS_SUCCEEDED,
    TERMINAL_STATUSES,
)
from jonex_core.common.tenant import require_tenant

from ..models import DocStatus, KnowledgeDocument
from ..repository.open_api_compile_job_repository import (
    OpenApiCompileJob,
    OpenApiCompileJobRepository,
)
from .kb_type_service import get_kb_type_or_none

logger = get_logger("knowledge_base.compile_job")

ENGINE_LIGHTRAG = "lightrag_ontology"
ENGINE_OPENKB = "openkb"
ENGINE_JONEX_WIKI = "jonex_wiki"
ENGINES = frozenset({ENGINE_LIGHTRAG, ENGINE_OPENKB, ENGINE_JONEX_WIKI})
SCOPE_DOCUMENT = "document"
SCOPE_KNOWLEDGE_BASE = "knowledge_base"
SCOPES = frozenset({SCOPE_DOCUMENT, SCOPE_KNOWLEDGE_BASE})

_KB_TYPE_TO_ENGINE = {
    "lightrag": ENGINE_LIGHTRAG,
    "openkb": ENGINE_OPENKB,
    "jonex_wiki": ENGINE_JONEX_WIKI,
}


def _err(key: str, fallback: str, **params: Any) -> str:
    return translate(key, params=params or None, fallback=fallback)


def engine_for_kb_type(kb_type: Optional[str]) -> str:
    engine = _KB_TYPE_TO_ENGINE.get(str(kb_type or "").strip().lower())
    if engine is None:
        raise InvalidParameterError(
            message=_err(
                "err.open_api.compile_engine_unsupported",
                "该知识库类型不支持开放 API 编译",
            )
        )
    return engine


async def resolve_engine(tenant_id: str, kb_id: str) -> str:
    kb_type = await get_kb_type_or_none(require_tenant(tenant_id), kb_id)
    if kb_type is None:
        raise ResourceNotFoundError(
            message=_err("err.open_api.kb_not_found", "知识库不存在")
        )
    return engine_for_kb_type(kb_type)


def _operation_result(job: OpenApiCompileJob, status: str) -> dict[str, Any]:
    return {
        "job_id": job.job_id,
        "scope": job.scope,
        "knowledge_base_id": job.knowledge_base_id,
        "document_id": job.document_id,
        "engine": job.engine,
        "status": status,
    }


class CompileJobService:
    """CompileJob 的持久化、引擎派发与状态归并。"""

    # ── 持久化 ──
    async def get_job(
        self, job_id: str, tenant_id: str
    ) -> Optional[OpenApiCompileJob]:
        async with get_db_session() as session:
            return await OpenApiCompileJobRepository(session).get(job_id, tenant_id)

    async def find_active_job(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        scope: str,
        target_id: str,
        engine: str,
    ) -> Optional[OpenApiCompileJob]:
        async with get_db_session() as session:
            return await OpenApiCompileJobRepository(session).get_active(
                tenant_id, knowledge_base_id, scope, target_id, engine,
            )

    async def create_job(
        self,
        *,
        job_id: str,
        tenant_id: str,
        space_id: str,
        knowledge_base_id: str,
        scope: str,
        target_id: str,
        engine: str,
        idempotency_key: Optional[str],
        document_id: Optional[str],
        expires_at: datetime,
    ) -> OpenApiCompileJob:
        async with get_db_session() as session:
            job = await OpenApiCompileJobRepository(session).create(
                job_id=job_id,
                tenant_id=tenant_id,
                space_id=space_id,
                knowledge_base_id=knowledge_base_id,
                scope=scope,
                target_id=target_id,
                engine=engine,
                status=STATUS_PENDING,
                progress=0,
                idempotency_key=idempotency_key,
                document_id=document_id,
                expires_at=expires_at,
            )
            await session.commit()
            return job

    async def update_state(
        self,
        job_id: str,
        status: str,
        *,
        progress: Optional[int] = None,
        internal_task_id: Optional[str] = None,
        document_id: Optional[str] = None,
        error_code: Optional[str] = None,
        conflict_reason: Optional[str] = None,
        finished: bool = False,
    ) -> None:
        async with get_db_session() as session:
            await OpenApiCompileJobRepository(session).update_state(
                job_id,
                status,
                progress=progress,
                internal_task_id=internal_task_id,
                document_id=document_id,
                error_code=error_code,
                conflict_reason=conflict_reason,
                finished_at=datetime.now(timezone.utc) if finished else None,
            )
            await session.commit()

    # ── 派发 ──
    async def submit_job(self, job: OpenApiCompileJob) -> tuple[Optional[str], str]:
        """按 scope 提交编译；返回 ``(internal_task_id, initial_status)``。"""
        tenant_id = require_tenant(job.tenant_id)
        if job.scope == SCOPE_DOCUMENT:
            if not job.document_id:
                raise InvalidParameterError(
                    message=_err("err.open_api.compile_document_required", "缺少 document_id")
                )
            return await self._submit_document(
                tenant_id, job.knowledge_base_id, job.document_id, job.engine,
            )
        if job.scope == SCOPE_KNOWLEDGE_BASE:
            return await self._submit_knowledge_base(
                tenant_id, job.knowledge_base_id, job.engine,
            )
        raise InvalidParameterError(
            message=_err("err.open_api.compile_scope_invalid", "scope 不合法")
        )

    async def _wiki_task_id(self, tenant_id: str, document_id: str) -> Optional[str]:
        """读取文档行上的 LLM-Wiki 引擎任务号（recompile 返回值不暴露该列）。"""
        from ..repository import KnowledgeDocumentRepository

        async with get_db_session() as session:
            doc = await KnowledgeDocumentRepository(session).get_by_id(
                document_id, tenant_id,
            )
        return str(getattr(doc, "llm_wiki_task_id", "") or "") or None

    async def _submit_document(
        self, tenant_id: str, kb_id: str, document_id: str, engine: str
    ) -> tuple[Optional[str], str]:
        if engine == ENGINE_LIGHTRAG:
            from .ontology_service import OntologyService

            result = await OntologyService().retry_extract(
                tenant_id, document_id, kb_id, strict=True,
            )
            task_id = str((result or {}).get("rag_task_id") or "") or None
            if not task_id:
                raise InvalidParameterError(
                    message=_err(
                        "err.open_api.compile_submit_failed",
                        "编译任务未能提交",
                    )
                )
            return task_id, STATUS_RUNNING

        if engine == ENGINE_OPENKB:
            from .openkb_service import KnowledgeCompilerService

            result = await KnowledgeCompilerService().recompile_openkb(
                tenant_id, document_id, kb_id, from_task_chain=True,
            )
            task_id = str(
                (result or {}).get("llm_wiki_task_id")
                or (result or {}).get("task_id")
                or ""
            ) or None
            if not task_id:
                task_id = await self._wiki_task_id(tenant_id, document_id)
            if not task_id:
                raise InvalidParameterError(
                    message=_err(
                        "err.open_api.compile_submit_failed",
                        "编译任务未能提交",
                    )
                )
            return task_id, STATUS_RUNNING

        if engine == ENGINE_JONEX_WIKI:
            return await self._submit_jonex_wiki_document(
                tenant_id, kb_id, document_id,
            )
        raise InvalidParameterError(
            message=_err("err.open_api.compile_engine_unsupported", "该知识库类型不支持开放 API 编译")
        )

    async def _submit_jonex_wiki_document(
        self, tenant_id: str, kb_id: str, document_id: str
    ) -> tuple[Optional[str], str]:
        """JonexWiki 文档级编译：只提交该文档，不触发整库解析自愈/整库占用。

        与 ``JonexWikiService.recompile_jonex_wiki`` 的差异：**不调用**
        ``ensure_parsed_sources_current``（那会整库 refresh/self-heal），仅对目标
        文档执行 claim → 产物构造 → 单文档 compile_document → 记录 task_id。
        """
        from ..repository import KnowledgeDocumentRepository
        from .jonex_wiki_service import JonexWikiService

        async with get_db_session() as session:
            doc = await KnowledgeDocumentRepository(session).get_by_id(
                document_id, tenant_id,
            )
        if doc is None or doc.knowledge_base_id != kb_id:
            raise ResourceNotFoundError(
                message=_err("err.open_api.document_not_found", "知识文档不存在")
            )
        busy = {
            DocStatus.PENDING.value,
            DocStatus.PARSING.value,
            DocStatus.INGESTING.value,
            "deleting",
            "archived",
        }
        if (doc.status or "") in busy:
            raise ResourceConflictError(
                message=_err(
                    "err.open_api.compile_document_busy",
                    "文档当前状态不允许编译",
                )
            )

        svc = JonexWikiService()
        if not await svc.ensure_first_generation(tenant_id, kb_id):
            raise ResourceConflictError(
                message=_err(
                    "err.open_api.compile_first_generation_unavailable",
                    "编译设置尚未同步到引擎，无法开始编译",
                )
            )
        target_version = await svc.get_active_schema_version(tenant_id, kb_id)
        if not await svc.claim_compile(
            tenant_id, document_id, target_schema_version=target_version,
        ):
            raise ResourceConflictError(
                message=_err(
                    "err.open_api.compile_already_running",
                    "该文档正在编译中，请等待完成后再重试",
                )
            )
        try:
            artifact = await svc.parsed_ingest_artifact(
                document_id=document_id,
                file_name=doc.file_name or "",
                storage_key=doc.storage_key or "",
                storage_backend=(doc.storage_backend or "local").strip().lower(),
                source_file_path=doc.file_path or "",
                source_name=doc.file_name or document_id,
                tenant_id=tenant_id,
                kb_id=kb_id,
            )
            result = await svc.compile_document(
                kb_name=kb_id, tenant_id=tenant_id, kb_id=kb_id,
                parsed_artifact=artifact,
            )
            task_id = str((result or {}).get("task_id") or "") or None
            if not task_id:
                raise InvalidParameterError(
                    message=_err(
                        "err.open_api.compile_submit_failed",
                        "编译任务未能提交",
                    )
                )
            await svc.set_task_id(tenant_id, document_id, task_id)
            return task_id, STATUS_RUNNING
        except Exception as exc:  # noqa: BLE001 - 失败回滚编译状态再上抛
            try:
                await svc._record_openkb_status(
                    tenant_id, document_id, status="failed",
                    error=f"OPEN_API_COMPILE_SUBMIT_FAILED: {exc}"[:1000],
                )
            except Exception:  # noqa: BLE001 - 状态回滚失败不掩盖主错误
                logger.exception("CompileJob 失败状态回写失败 doc=%s", document_id)
            if isinstance(exc, JonexException):
                raise
            raise ServiceUnavailableError(
                message=_err("err.open_api.compile_submit_failed", "编译任务未能提交"),
                cause=exc,
            )

    async def _ready_documents(self, tenant_id: str, kb_id: str) -> list[Any]:
        async with get_db_session() as session:
            rows = (
                await session.execute(
                    select(
                        KnowledgeDocument.id,
                        KnowledgeDocument.file_name,
                        KnowledgeDocument.storage_key,
                        KnowledgeDocument.storage_backend,
                        KnowledgeDocument.file_path,
                        KnowledgeDocument.ontology_status,
                        KnowledgeDocument.llm_wiki_compile_status,
                    ).where(
                        KnowledgeDocument.tenant_id == tenant_id,
                        KnowledgeDocument.knowledge_base_id == kb_id,
                        KnowledgeDocument.is_deleted == 0,
                        KnowledgeDocument.status == DocStatus.READY.value,
                    )
                )
            ).all()
        return list(rows)

    async def _submit_knowledge_base(
        self, tenant_id: str, kb_id: str, engine: str
    ) -> tuple[Optional[str], str]:
        docs = await self._ready_documents(tenant_id, kb_id)
        if not docs:
            return None, STATUS_SUCCEEDED

        if engine == ENGINE_LIGHTRAG:
            from .ontology_service import OntologyService

            result = await OntologyService().reextract_kb_documents(
                tenant_id, kb_id, only_outdated=False, only_ready=True,
            )
            reset = int((result or {}).get("reset") or 0)
            return None, (STATUS_RUNNING if reset > 0 else STATUS_SUCCEEDED)

        if engine == ENGINE_OPENKB:
            from .openkb_service import KnowledgeCompilerService

            compiler = KnowledgeCompilerService()
            task_id: Optional[str] = None
            for row in docs:
                result = await compiler.recompile_openkb(
                    tenant_id, row.id, kb_id, from_task_chain=True,
                )
                task_id = task_id or str(
                    (result or {}).get("llm_wiki_task_id")
                    or (result or {}).get("task_id")
                    or ""
                ) or None
                if not task_id:
                    task_id = await self._wiki_task_id(tenant_id, row.id)
            if not task_id:
                raise InvalidParameterError(
                    message=_err("err.open_api.compile_submit_failed", "编译任务未能提交")
                )
            return task_id, STATUS_RUNNING

        if engine == ENGINE_JONEX_WIKI:
            from .jonex_wiki_service import JonexWikiService

            svc = JonexWikiService()
            if not await svc.ensure_first_generation(tenant_id, kb_id):
                raise ResourceConflictError(
                    message=_err(
                        "err.open_api.compile_first_generation_unavailable",
                        "编译设置尚未同步到引擎，无法开始编译",
                    )
                )
            artifacts: list[dict[str, Any]] = []
            for row in docs:
                artifacts.append(
                    await svc.parsed_ingest_artifact(
                        document_id=row.id,
                        file_name=row.file_name or "",
                        storage_key=row.storage_key or "",
                        storage_backend=(row.storage_backend or "local").strip().lower(),
                        source_file_path=row.file_path or "",
                        source_name=row.file_name or row.id,
                        tenant_id=tenant_id,
                        kb_id=kb_id,
                    )
                )
            result = await svc.compile_documents(
                kb_name=kb_id, tenant_id=tenant_id, kb_id=kb_id,
                parsed_artifacts=artifacts,
            )
            task_id = str((result or {}).get("task_id") or "") or None
            if not task_id:
                raise InvalidParameterError(
                    message=_err("err.open_api.compile_submit_failed", "编译任务未能提交")
                )
            return task_id, STATUS_RUNNING

        raise InvalidParameterError(
            message=_err("err.open_api.compile_engine_unsupported", "该知识库类型不支持开放 API 编译")
        )

    # ── 状态归并 ──
    async def evaluate_job(self, job: OpenApiCompileJob) -> Optional[dict[str, Any]]:
        """根据引擎/文档真实状态推导作业终态；无变化返回 ``None``。"""
        if job.status in TERMINAL_STATUSES:
            return None
        tenant_id = require_tenant(job.tenant_id)
        if job.scope == SCOPE_DOCUMENT:
            return await self._evaluate_document_job(job, tenant_id)
        return await self._evaluate_kb_job(job, tenant_id)

    async def _evaluate_document_job(
        self, job: OpenApiCompileJob, tenant_id: str
    ) -> Optional[dict[str, Any]]:
        from ..repository import KnowledgeDocumentRepository

        if not job.document_id:
            return None
        async with get_db_session() as session:
            doc = await KnowledgeDocumentRepository(session).get_by_id(
                job.document_id, tenant_id,
            )
        if doc is None:
            return {
                "status": STATUS_FAILED,
                "progress": 100,
                "error_code": "RESOURCE_NOT_FOUND",
                "result": _operation_result(job, STATUS_FAILED),
            }
        if job.engine == ENGINE_LIGHTRAG:
            state = self._lightrag_state(doc.ontology_status)
        else:
            state = self._wiki_state(doc.llm_wiki_compile_status)
        status, progress = state
        if status == job.status and progress == job.progress:
            return None
        result = _operation_result(job, status)
        outcome: dict[str, Any] = {
            "status": status,
            "progress": progress,
            "result": result,
        }
        if status == STATUS_FAILED:
            outcome["error_code"] = "UPSTREAM_ERROR"
        return outcome

    @staticmethod
    def _lightrag_state(ontology_status: Optional[str]) -> tuple[str, int]:
        value = str(ontology_status or "").strip().lower()
        if value == "ready":
            return STATUS_SUCCEEDED, 100
        if value == "failed":
            return STATUS_FAILED, 100
        if value in ("pending", "extracting"):
            return STATUS_RUNNING, 50
        # 未知/空值按运行中处理，由看门狗/终态兜底，不误判成功。
        return STATUS_RUNNING, 50

    @staticmethod
    def _wiki_state(compile_status: Optional[str]) -> tuple[str, int]:
        value = str(compile_status or "").strip().lower()
        if value == "compiled":
            return STATUS_SUCCEEDED, 100
        if value == "failed":
            return STATUS_FAILED, 100
        return STATUS_RUNNING, 50

    async def _evaluate_kb_job(
        self, job: OpenApiCompileJob, tenant_id: str
    ) -> Optional[dict[str, Any]]:
        docs = await self._ready_documents(tenant_id, job.knowledge_base_id)
        if not docs:
            if job.status == STATUS_SUCCEEDED:
                return None
            return {
                "status": STATUS_SUCCEEDED,
                "progress": 100,
                "result": _operation_result(job, STATUS_SUCCEEDED),
            }
        active = failed = 0
        for row in docs:
            if job.engine == ENGINE_LIGHTRAG:
                status, _ = self._lightrag_state(row.ontology_status)
            else:
                status, _ = self._wiki_state(row.llm_wiki_compile_status)
            if status == STATUS_RUNNING:
                active += 1
            elif status == STATUS_FAILED:
                failed += 1
        if active > 0:
            status, progress = STATUS_RUNNING, 50
        elif failed > 0:
            status, progress = STATUS_FAILED, 100
        else:
            status, progress = STATUS_SUCCEEDED, 100
        if status == job.status and progress == job.progress:
            return None
        outcome: dict[str, Any] = {
            "status": status,
            "progress": progress,
            "result": _operation_result(job, status),
        }
        if status == STATUS_FAILED:
            outcome["error_code"] = "UPSTREAM_ERROR"
        return outcome


__all__ = [
    "CompileJobService",
    "ENGINE_LIGHTRAG",
    "ENGINE_OPENKB",
    "ENGINE_JONEX_WIKI",
    "ENGINES",
    "SCOPES",
    "SCOPE_DOCUMENT",
    "SCOPE_KNOWLEDGE_BASE",
    "engine_for_kb_type",
    "resolve_engine",
]
