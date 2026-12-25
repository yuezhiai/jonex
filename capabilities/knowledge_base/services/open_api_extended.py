"""开放 API 运行时动作扩展（知识编译/本体/数据源/服务与知识库管理/问数）。

与 ``open_api_service.OpenApiService`` 的现有动作共享同一套授权与实时资源
校验（直接复用其模块级私有助手），本模块只负责领域动作的分发与对外安全投影。
每个函数接收 ``(service, request, data)``，由 ``OpenApiService`` 轻量委托。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from uuid import uuid4

from sqlalchemy.exc import IntegrityError

from jonex_core.capability.models import CapabilityRequest
from jonex_core.common.exceptions import (
    InvalidParameterError,
    JonexException,
    PermissionDeniedError,
    ResourceConflictError,
    ResourceNotFoundError,
    ServiceUnavailableError,
)
from jonex_core.common.i18n import translate
from jonex_core.common.open_api_errors import map_internal_code
from jonex_core.common.open_api_intent import require_intent_token
from jonex_core.common.open_api_space_scope import (
    validate_resource_id,
    validate_space_id,
)
from jonex_core.common.open_api_operation import (
    OPERATION_TTL_DAYS,
    STATUS_FAILED,
    STATUS_PENDING,
    STATUS_SUCCEEDED,
)
from jonex_core.common.tenant import require_tenant

from . import open_api_service as runtime


def _err(key: str, fallback: str) -> str:
    return translate(key, fallback=fallback)


def _redact_internal(value: Any, keys: frozenset[str]) -> Any:
    """递归剔除内部字段（存储路径、内部图 ID、直链等），不修改原对象。"""
    if isinstance(value, dict):
        return {
            k: _redact_internal(v, keys)
            for k, v in value.items()
            if k not in keys
        }
    if isinstance(value, list):
        return [_redact_internal(item, keys) for item in value]
    return value


_DOCUMENT_INTERNAL_KEYS = frozenset({
    "tenant_id", "storage_key", "file_path", "raw_url", "rag_doc_ids",
})
#: 文档详情对外字段白名单（fail-closed）：未列出的键一律不返回。
_PUBLIC_DOCUMENT_KEYS = frozenset({
    "id",
    "file_name",
    "file_size",
    "mime_type",
    "knowledge_base_id",
    "status",
    "archived_at",
    "error_message",
    "error_code",
    "error_params",
    "ontology_status",
    "ontology_error",
    "ontology_retry_count",
    "content_generation",
    "ontology_target_schema_version",
    "ontology_applied_schema_version",
    "ontology_applied_schema_hash",
    "llm_wiki_compile_status",
    "llm_wiki_compile_error",
    "llm_wiki_target_schema_version",
    "llm_wiki_applied_schema_version",
    "folder_id",
    "data_source_type",
    "created_at",
    "updated_at",
})
#: 关系更新允许字段（与仓储 ``update_relation`` 一致）。
_RELATION_UPDATE_FIELDS = frozenset({"relation_type", "attributes"})
_ONTOLOGY_REASONING_LIMIT_MIN = 1
_ONTOLOGY_REASONING_LIMIT_MAX = 1000
_ONTOLOGY_REASONING_LIMIT_DEFAULT = 200
#: 开放 API 推理试跑不接受自定义规则输入（只允许 rule_keys 引用已保存规则）。
#: 键出现即拒绝（含显式 null/空值），fail-closed：公开契约未声明这些字段，
#: 携带它们表明调用方意图传入自定义规则 AST，不得静默忽略。
_ONTOLOGY_REASONING_CUSTOM_RULE_FIELDS = frozenset({
    "rule_ast",
    "rule",
    "rule_mode",
    "structured_rule",
    "dsl",
    "text",
})
_ONTOLOGY_INTERNAL_KEYS = frozenset({
    "tenant_id", "doc_ids", "raw_url", "storage_key", "file_path",
    "element_id", "neo4j_id", "internal_id",
})
_DATA_SOURCE_INTERNAL_KEYS = frozenset({
    "tenant_id", "schedule_task_id", "secret", "token",
})
_SERVICE_INTERNAL_KEYS = frozenset({"tenant_id", "api_keys", "secret"})
_PROGRESS = {
    STATUS_PENDING: 0,
    "running": 50,
    STATUS_SUCCEEDED: 100,
    STATUS_FAILED: 100,
    "cancelled": 100,
}


def _require_nonblank(data: dict[str, Any], key: str, message: str) -> str:
    value = str(data.get(key) or "").strip()
    if not value:
        raise InvalidParameterError(message=message)
    return value


def _require_nonblank_str(data: dict[str, Any], key: str, message: str) -> str:
    """严格必填非空字符串：非字符串（含 list/dict/int）不做 str() 强转，直接 400。"""
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise InvalidParameterError(message=message)
    return value.strip()


def _project_document(result: Any) -> dict[str, Any]:
    """文档详情显式白名单投影：内部存储/图/元数据字段一概不返回。"""
    if not isinstance(result, dict):
        return {}
    return {k: result[k] for k in _PUBLIC_DOCUMENT_KEYS if k in result}


def _operation_hash(action: str, target_type: str, target_id: str, payload: dict) -> str:
    return runtime._operation_request_hash(
        action=action, target_type=target_type, target_id=target_id, payload=payload,
    )


async def _create_operation(
    service,
    *,
    tenant_id: str,
    key_id: str,
    action: str,
    required_permission: str,
    service_id: Optional[str],
    key_space_id: str,
    target_type: str,
    target_id: str,
    request_hash: str,
    idempotency_key: Optional[str],
) -> tuple[str, Optional[dict[str, Any]]]:
    """解析幂等键并写入 pending operation；命中可重放时返回其对外投影。"""
    op_id = uuid4().hex
    expires_at = datetime.now(timezone.utc) + timedelta(days=OPERATION_TTL_DAYS)
    pending_fields = dict(
        operation_id=op_id,
        tenant_id=tenant_id,
        service_id=service_id,
        key_id=key_id,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        action=action,
        required_permission=required_permission,
        target_type=target_type,
        target_id=target_id,
        space_id=key_space_id,
        expires_at=expires_at,
    )

    if idempotency_key:
        existing = await service._resolve_idempotent(
            tenant_id,
            key_id,
            idempotency_key,
            request_hash,
            action=action,
            target_type=target_type,
            target_id=target_id,
        )
        if existing is not None:
            return op_id, runtime._public_operation(existing)

    try:
        await service._create_pending_operation(**pending_fields)
    except IntegrityError:
        existing = await service._resolve_idempotent(
            tenant_id,
            key_id,
            idempotency_key or "",
            request_hash,
            action=action,
            target_type=target_type,
            target_id=target_id,
        )
        if existing is not None:
            return op_id, runtime._public_operation(existing)
        try:
            await service._create_pending_operation(**pending_fields)
        except IntegrityError:
            raise ResourceConflictError(
                message=_err(
                    "err.open_api.idempotency_conflict",
                    "同一 Idempotency-Key 已用于不同的请求载荷",
                )
            )
    return op_id, None


async def _reload_operation(op_id: str, tenant_id: str) -> dict[str, Any]:
    from jonex_core.common import get_db_session

    from ..repository.open_api_operation_repository import OpenApiOperationRepository

    async with get_db_session() as session:
        op = await OpenApiOperationRepository(session).get(op_id, tenant_id)
    if op is None:  # pragma: no cover - 同事务刚写入，正常不会发生
        raise ServiceUnavailableError(
            message=_err("err.open_api.operation_not_found", "任务不存在")
        )
    return runtime._public_operation(op)


# ---------------------------------------------------------------------------
# 知识库管理（knowledge.kb_manage）
# ---------------------------------------------------------------------------
async def manage_knowledge_base(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    from .knowledge_info_service import KnowledgeInfoService

    operation = str(data.get("operation") or "").strip().lower()
    if operation == "delete":
        # 目标态口径：禁止通过开放 API 删除知识库（仅允许创建与受限编辑）。
        raise PermissionDeniedError(
            message=_err("err.open_api.scope_denied", "该开放 API Key 无权执行此操作")
        )
    if operation not in ("create", "update"):
        raise InvalidParameterError(
            message=_err("err.open_api.invalid_operation", "operation 不合法")
        )
    tenant_id, _key_id, key_space_id, grants = (
        await service._require_space_action_scope(
            request,
            data,
            action="open_api_manage_knowledge_base",
            permission="knowledge.kb_manage",
            operation=operation,
        )
    )
    kb_service = KnowledgeInfoService()
    if operation == "create":
        name = _require_nonblank_str(
            data, "name",
            _err("err.open_api.kb_name_required", "缺少知识库名称 name"),
        )
        payload = {
            "space_id": key_space_id,
            "name": name,
            "description": data.get("description"),
            "kb_type": data.get("kb_type"),
            "structured_enabled": data.get("structured_enabled", False),
            "auto_publish_verified_tables": data.get(
                "auto_publish_verified_tables", True
            ),
            "data_source_types": data.get("data_source_types", []),
        }
        result = await kb_service.create(tenant_id, payload)
        return _redact_internal(result, _DOCUMENT_INTERNAL_KEYS)

    kb_id = _require_nonblank(
        data, "knowledge_base_id",
        _err("err.open_api.kb_args", "缺少 service_id 或 knowledge_base_id"),
    )
    kbs = await runtime._load_kbs(tenant_id, [kb_id], key_space_id)
    if kb_id not in kbs:
        raise ResourceNotFoundError(
            message=_err("err.open_api.kb_not_found", "知识库不存在")
        )
    if runtime._uses_live_grants(grants):
        runtime._resource_require(
            grants,
            f"knowledge_base:{kb_id}",
            "knowledge.kb_manage",
            action="open_api_manage_knowledge_base",
        )
    else:
        by_service = grants.get("knowledge_bases")
        mappings = [
            mapping
            for mapping in (by_service.values() if isinstance(by_service, dict) else [])
            if isinstance(mapping, dict)
        ]
        granted = {key for mapping in mappings for key in mapping}
        if kb_id not in granted:
            raise ResourceNotFoundError(
                message=_err("err.open_api.kb_not_found", "知识库不存在")
            )
        can_write = any(
            isinstance(mapping.get(kb_id), dict)
            and bool(mapping[kb_id].get("can_write"))
            for mapping in mappings
        )
        if not can_write:
            raise PermissionDeniedError(
                message=_err("err.open_api.kb_write_denied", "该开放 API Key 无写入权限")
            )
    # 只允许编辑名称与描述；space/owner/status/ingest_backend 等一律不可改。
    payload: dict[str, Any] = {}
    if "name" in data:
        payload["name"] = _require_nonblank_str(
            data, "name",
            _err("err.open_api.kb_name_required", "缺少知识库名称 name"),
        )
    if "description" in data:
        description = data["description"]
        if description is not None and not isinstance(description, str):
            raise InvalidParameterError(
                message=_err("err.open_api.invalid_argument", "请求参数无效")
            )
        payload["description"] = description
    if not payload:
        raise InvalidParameterError(
            message=_err("err.open_api.invalid_argument", "请求参数无效")
        )
    result = await kb_service.update(kb_id, tenant_id, payload)
    return _redact_internal(result, _DOCUMENT_INTERNAL_KEYS)


# ---------------------------------------------------------------------------
# 领域服务读取 / 管理（service.read / service.manage）
# ---------------------------------------------------------------------------
async def get_service(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    from .domain_service import DomainServiceService

    tenant_id = require_tenant(request.tenant_id)
    context = runtime._require_context(request)
    grants = runtime._grants(context)
    runtime._require_action_permission(grants, "open_api_get_service")
    service_id = _require_nonblank(
        data, "service_id",
        _err("err.open_api.service_required", "缺少 service_id"),
    )
    if runtime._uses_live_grants(grants):
        runtime._require_resource_service_member(
            grants, service_id, action="open_api_get_service"
        )
        runtime._resource_require(
            grants,
            f"service:{service_id}",
            "service.read",
            action="open_api_get_service",
        )
    else:
        runtime._require_service_grant(grants, service_id, level="view")
    service_space_id = await runtime._assert_service_available(tenant_id, service_id)
    await runtime._key_space_for_request(
        tenant_id, context, service_space_id=service_space_id,
        requested_space_id=data.get("space_id"),
    )
    result = await DomainServiceService().get(service_id, tenant_id)
    return _redact_internal(result, _SERVICE_INTERNAL_KEYS)


async def manage_service(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    from .domain_service import DomainServiceService

    operation = str(data.get("operation") or "").strip().lower()
    if operation not in ("create", "update", "delete"):
        raise InvalidParameterError(
            message=_err("err.open_api.invalid_operation", "operation 不合法")
        )
    context = runtime._require_context(request)
    tenant_id, _key_id, key_space_id, grants = (
        await service._require_space_action_scope(
            request,
            data,
            action="open_api_manage_service",
            permission="service.manage",
            operation=operation,
        )
    )
    await require_intent_token(request, data, action="open_api_manage_service")
    svc = DomainServiceService()
    if operation == "create":
        name = _require_nonblank(
            data, "name",
            _err("err.open_api.service_name_required", "缺少领域服务名称 name"),
        )
        kb_ids = data.get("kb_ids") or []
        if kb_ids:
            kbs = await runtime._load_kbs(tenant_id, kb_ids, key_space_id)
            if any(kb_id not in kbs for kb_id in kb_ids):
                raise ResourceNotFoundError(
                    message=_err("err.open_api.kb_not_found", "知识库不存在")
                )
        payload = {
            "space_id": key_space_id,
            "name": name,
            "description": data.get("description"),
            "domain_type": data.get("domain_type"),
            "enabled": data.get("enabled", 1),
            "kb_ids": list(kb_ids),
        }
        result = _redact_internal(
            await svc.create(tenant_id, payload), _SERVICE_INTERNAL_KEYS,
        )
        return {
            "operation": "create",
            "service_id": str((result or {}).get("id") or ""),
            "service": result,
        }

    service_id = _require_nonblank(
        data, "service_id",
        _err("err.open_api.service_required", "缺少 service_id"),
    )
    if runtime._uses_live_grants(grants):
        runtime._require_resource_service_member(
            grants, service_id, action="open_api_manage_service"
        )
        runtime._resource_require(
            grants,
            f"service:{service_id}",
            "service.manage",
            action="open_api_manage_service",
        )
    else:
        runtime._require_service_grant(grants, service_id, level="call")
    service_space_id = await runtime._service_space_id(tenant_id, service_id)
    key_space_id = await runtime._key_space_for_request(
        tenant_id, context, service_space_id=service_space_id,
        requested_space_id=key_space_id,
    )
    if operation == "update":
        updatable = {"name", "description", "domain_type", "status", "enabled", "kb_ids"}
        payload = {k: data[k] for k in updatable if k in data}
        if "kb_ids" in payload:
            kbs = await runtime._load_kbs(
                tenant_id, payload["kb_ids"], key_space_id,
            )
            if any(kb_id not in kbs for kb_id in payload["kb_ids"]):
                raise ResourceNotFoundError(
                    message=_err("err.open_api.kb_not_found", "知识库不存在")
                )
        result = _redact_internal(
            await svc.update(service_id, tenant_id, payload), _SERVICE_INTERNAL_KEYS,
        )
        return {
            "operation": "update",
            "service_id": service_id,
            "service": result,
        }
    await svc.delete(service_id, tenant_id)
    return {
        "operation": "delete",
        "service_id": service_id,
        "service": None,
    }


# ---------------------------------------------------------------------------
# 文档读取 / 解析 / 成果（knowledge.resource_read / knowledge.parse / knowledge.result_read）
# ---------------------------------------------------------------------------
def _escape_like_literal(value: str) -> str:
    """LIKE/ILIKE 字面子串转义：反斜杠、百分号、下划线一律按字面匹配。"""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _document_file_type_condition(raw: Any):
    """构造文件类型过滤谓词（扩展名或 MIME 类型，参数绑定且按字面匹配）。"""
    from sqlalchemy import func, or_

    from ..models.document import KnowledgeDocument

    if raw is None:
        return None
    if not isinstance(raw, str):
        raise InvalidParameterError(
            message=_err("err.open_api.invalid_file_type", "file_type 不合法")
        )
    value = raw.strip().lower()
    if not value:
        return None
    if len(value) > 128 or any(ch in value for ch in ("%", "_", " ", "\n", "\r", "\t")):
        raise InvalidParameterError(
            message=_err("err.open_api.invalid_file_type", "file_type 不合法")
        )
    if "/" in value:
        parts = value.split("/")
        if len(parts) != 2 or not all(parts):
            raise InvalidParameterError(
                message=_err("err.open_api.invalid_file_type", "file_type 不合法")
            )
        return func.lower(KnowledgeDocument.mime_type) == value
    if not all(ch.isalnum() or ch in ".+-" for ch in value):
        raise InvalidParameterError(
            message=_err("err.open_api.invalid_file_type", "file_type 不合法")
        )
    escaped = _escape_like_literal(value)
    return func.lower(KnowledgeDocument.file_name).like(
        f"%.{escaped}", escape="\\"
    )


def _document_cursor_decode(cursor: str) -> tuple[datetime, str]:
    raw = runtime._cursor_decode(cursor)
    if "|" not in raw:
        raise InvalidParameterError(
            message=_err("err.open_api.invalid_cursor", "cursor 无效")
        )
    ts_text, document_id = raw.split("|", 1)
    try:
        created_at = datetime.fromisoformat(ts_text)
    except ValueError:
        raise InvalidParameterError(
            message=_err("err.open_api.invalid_cursor", "cursor 无效")
        )
    validate_resource_id(document_id, field="document_id")
    return created_at, document_id


def _public_list_document(
    document: Any,
    *,
    space_id: str,
    knowledge_base_id: str,
    kb_type: str,
) -> dict[str, Any]:
    """列表项：复用文档公开字段白名单并补充自描述公共外壳字段。"""
    projected = _project_document(document.to_dict())
    document_id = projected.get("id")
    return {
        "object": "document",
        "schema_version": "1.0",
        **projected,
        "kind": "document",
        "display_name": projected.get("file_name"),
        "space_id": space_id,
        "knowledge_base_id": knowledge_base_id,
        "kb_type": kb_type,
        "location": {
            "space_id": space_id,
            "knowledge_base_id": knowledge_base_id,
            "document_id": document_id,
        },
    }


async def list_documents(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    from sqlalchemy import func, or_, select

    from jonex_core.common import get_db_session

    from ..models.document import DocStatus, KnowledgeDocument

    tenant_id, _key_id, space_id, kb_id, _grants = (
        await service._require_kb_only_action_scope(
            request,
            data,
            action="open_api_list_documents",
            permission="knowledge.resource_read",
        )
    )

    conditions = [
        KnowledgeDocument.tenant_id == tenant_id,
        KnowledgeDocument.knowledge_base_id == kb_id,
        KnowledgeDocument.is_deleted == 0,
    ]

    raw_status = data.get("status")
    if raw_status is not None and str(raw_status).strip():
        status_value = str(raw_status).strip().lower()
        allowed_statuses = {item.value for item in DocStatus}
        if status_value not in allowed_statuses:
            raise InvalidParameterError(
                message=_err(
                    "err.open_api.invalid_status",
                    "status 不合法",
                )
            )
        conditions.append(KnowledgeDocument.status == status_value)
    else:
        conditions.append(KnowledgeDocument.status != DocStatus.ARCHIVED.value)

    file_type = data.get("file_type")
    if file_type is None and data.get("document_type") is not None:
        file_type = data.get("document_type")
    file_type_condition = _document_file_type_condition(file_type)
    if file_type_condition is not None:
        conditions.append(file_type_condition)

    raw_keyword = data.get("keyword")
    if raw_keyword is not None and str(raw_keyword).strip():
        keyword = str(raw_keyword).strip()
        if len(keyword) > 200:
            raise InvalidParameterError(
                message=_err(
                    "err.open_api.keyword_too_long",
                    "keyword 超过 200 字符",
                )
            )
        escaped = _escape_like_literal(keyword)
        conditions.append(
            KnowledgeDocument.file_name.ilike(f"%{escaped}%", escape="\\")
        )

    page_size = runtime._clamp_int(data.get("page_size"), default=20, low=1, high=100)
    cursor = str(data.get("cursor") or "").strip()
    page_conditions = list(conditions)
    if cursor:
        cursor_dt, cursor_id = _document_cursor_decode(cursor)
        page_conditions.append(
            or_(
                KnowledgeDocument.created_at < cursor_dt,
                (KnowledgeDocument.created_at == cursor_dt)
                & (KnowledgeDocument.id < cursor_id),
            )
        )

    async with get_db_session() as session:
        total = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(KnowledgeDocument)
                    .where(*conditions)
                )
            ).scalar_one()
            or 0
        )
        rows = list(
            (
                await session.execute(
                    select(KnowledgeDocument)
                    .where(*page_conditions)
                    .order_by(
                        KnowledgeDocument.created_at.desc(),
                        KnowledgeDocument.id.desc(),
                    )
                    .limit(page_size + 1)
                )
            ).scalars().all()
        )

    has_more = len(rows) > page_size
    page_rows = rows[:page_size]
    next_cursor = None
    if has_more and page_rows:
        last = page_rows[-1]
        created_at = last.created_at or datetime.min
        next_cursor = runtime._cursor_encode(
            f"{created_at.isoformat()}|{last.id}"
        )

    from .kb_type_service import get_kb_type

    kb_type = await get_kb_type(tenant_id, kb_id)
    return {
        "object": "document_list",
        "schema_version": "1.0",
        "space_id": space_id,
        "knowledge_base_id": kb_id,
        "items": [
            _public_list_document(
                row,
                space_id=space_id,
                knowledge_base_id=kb_id,
                kb_type=kb_type,
            )
            for row in page_rows
        ],
        "next_cursor": next_cursor,
        "total": total,
    }


async def get_document(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    from .document_service import DocumentService

    tenant_id, _key_id, _sid, kb_id, document_id = (
        await service._require_document_action_scope(
            request,
            data,
            action="open_api_get_document",
            permission="knowledge.resource_read",
        )
    )
    await service._load_owned_document(tenant_id, document_id, kb_id)
    result = await DocumentService().get_document(
        tenant_id, document_id, {"knowledge_base_id": kb_id},
    )
    return _project_document(result)


async def parse_document(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    from .document_service import DocumentService

    tenant_id, _key_id, _sid, kb_id, document_id = (
        await service._require_document_action_scope(
            request,
            data,
            action="open_api_parse_document",
            permission="knowledge.parse",
            write=True,
        )
    )
    await service._load_owned_document(tenant_id, document_id, kb_id)
    result = await DocumentService().reparse_document(
        tenant_id,
        document_id,
        user_id=None,
        username="open_api",
        ip=request.ip,
        force=bool(data.get("force", False)),
        reason="open_api",
    )
    return _redact_internal(result, _DOCUMENT_INTERNAL_KEYS)


async def get_document_result(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    from .parse_result_service import ParseResultService

    tenant_id, _key_id, _sid, kb_id, document_id = (
        await service._require_document_action_scope(
            request,
            data,
            action="open_api_get_document_result",
            permission="knowledge.result_read",
        )
    )
    await service._load_owned_document(tenant_id, document_id, kb_id)
    result = await ParseResultService().get_document_parse_result(
        tenant_id,
        {"knowledge_base_id": kb_id, "document_id": document_id},
    )
    return _redact_internal(result, _DOCUMENT_INTERNAL_KEYS)


# ---------------------------------------------------------------------------
# 本体读取 / 推理 / 模型与实例管理 / 动作执行
# ---------------------------------------------------------------------------
async def read_ontology(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    from .ontology_query_service import OntologyQueryService

    tenant_id, _key_id, _sid, kb_id, _space, _grants = (
        await service._require_kb_action_scope(
            request,
            data,
            action="open_api_read_ontology",
            permission="ontology.read",
        )
    )
    await runtime._require_kb_ontology_features(
        tenant_id, kb_id, action="open_api_read_ontology",
    )
    kind = str(data.get("kind") or "entity_types").strip().lower()
    payload: dict[str, Any] = {"knowledge_base_id": kb_id}
    for key in (
        "page", "page_size", "entity_type", "keyword", "include_unknown",
        "document_id", "limit", "relation_type", "source_name", "target_name",
        "source_type", "target_type", "entity_types", "depth", "canonical_name",
    ):
        if data.get(key) is not None and data.get(key) != "":
            payload[key] = data.get(key)
    oq = OntologyQueryService()
    if kind == "entity_types":
        result = await oq.list_entity_types(tenant_id, payload)
    elif kind == "relation_types":
        result = await oq.list_relation_types(tenant_id, payload)
    elif kind == "statistics":
        result = await oq.get_kb_statistics(tenant_id, payload)
    elif kind == "instances":
        result = await oq.list_instances(tenant_id, payload)
    elif kind == "relations":
        result = await oq.list_relations(tenant_id, payload)
    elif kind == "graph":
        result = await oq.get_kb_graph(tenant_id, payload)
    elif kind == "neighbors":
        if not str(payload.get("entity_type") or "").strip() or not str(
            payload.get("canonical_name") or ""
        ).strip():
            raise InvalidParameterError(
                message=_err(
                    "err.open_api.ontology_neighbors_args",
                    "neighbors 需要 entity_type 与 canonical_name",
                )
            )
        result = await oq.expand_ontology_neighbors(tenant_id, payload)
    else:
        raise InvalidParameterError(
            message=_err("err.open_api.ontology_kind_invalid", "kind 不合法")
        )
    return {
        "knowledge_base_id": kb_id,
        "kind": kind,
        "data": _redact_internal(result, _ONTOLOGY_INTERNAL_KEYS),
    }


async def ontology_reasoning(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    from .ontology_reasoning.rule_service import RuleService

    tenant_id, _key_id, _sid, kb_id, _space, _grants = (
        await service._require_kb_action_scope(
            request,
            data,
            action="open_api_ontology_reasoning",
            permission="ontology.reasoning",
        )
    )
    custom_fields = sorted(
        key for key in _ONTOLOGY_REASONING_CUSTOM_RULE_FIELDS if key in data
    )
    if custom_fields:
        raise InvalidParameterError(
            message=_err(
                "err.open_api.ontology_reasoning_custom_rule_not_allowed",
                "开放 API 推理试跑不接受自定义规则（rule_ast 等），仅支持 rule_keys",
            )
        )

    raw_limit = data.get("limit")
    if raw_limit is None:
        limit = _ONTOLOGY_REASONING_LIMIT_DEFAULT
    elif (
        isinstance(raw_limit, bool)
        or not isinstance(raw_limit, int)
        or not (
            _ONTOLOGY_REASONING_LIMIT_MIN
            <= raw_limit
            <= _ONTOLOGY_REASONING_LIMIT_MAX
        )
    ):
        raise InvalidParameterError(
            message=_err("err.open_api.invalid_argument", "请求参数无效")
        )
    else:
        limit = raw_limit

    raw_rule_keys = data.get("rule_keys")
    rule_keys: Optional[list[str]] = None
    if raw_rule_keys is not None:
        if not isinstance(raw_rule_keys, list):
            raise InvalidParameterError(
                message=_err("err.open_api.invalid_argument", "请求参数无效")
            )
        rule_keys = []
        for item in raw_rule_keys:
            if not isinstance(item, str) or not item.strip():
                raise InvalidParameterError(
                    message=_err("err.open_api.invalid_argument", "请求参数无效")
                )
            rule_keys.append(item.strip())

    raw_anchor = data.get("anchor_entity")
    if raw_anchor is not None and not isinstance(raw_anchor, str):
        raise InvalidParameterError(
            message=_err("err.open_api.invalid_argument", "请求参数无效")
        )
    anchor_entity = (raw_anchor or "").strip()

    await runtime._require_kb_ontology_features(
        tenant_id,
        kb_id,
        action="open_api_ontology_reasoning",
        require_reasoning=True,
    )
    result = await RuleService().preview_reasoning(
        tenant_id,
        kb_id,
        rule_keys=rule_keys,
        rule_ast=None,
        anchor_entity=anchor_entity,
        limit=limit,
        timeout=3.0,
    )
    return result


async def manage_ontology_model(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    from .abstract_schema_service import AbstractSchemaService

    tenant_id, _key_id, _sid, kb_id, _space, _grants = (
        await service._require_kb_action_scope(
            request,
            data,
            action="open_api_manage_ontology_model",
            permission="ontology.model_manage",
            write=True,
        )
    )
    await runtime._require_kb_ontology_features(
        tenant_id, kb_id, action="open_api_manage_ontology_model",
    )
    schema = data.get("schema")
    if not isinstance(schema, dict) or not schema:
        raise InvalidParameterError(
            message=_err("err.open_api.ontology_schema_required", "缺少本体模型 schema")
        )
    status = data.get("status")
    if status is None:
        status = "proposed"
    result = await AbstractSchemaService().save(
        tenant_id,
        kb_id,
        schema,
        status=status,
        edited_by="open_api",
        expected_version=data.get("expected_schema_version"),
    )
    return {
        "knowledge_base_id": kb_id,
        "result": _redact_internal(result, _ONTOLOGY_INTERNAL_KEYS),
    }


async def manage_ontology_instance(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    from ..dtos.ontology_crud import (
        CreateOntologyInstanceRequest,
        CreateOntologyRelationRequest,
        DeleteOntologyInstanceRequest,
        DeleteOntologyRelationRequest,
        UpdateOntologyInstanceRequest,
        UpdateOntologyRelationRequest,
    )
    from .ontology_query_service import OntologyQueryService

    try:
        from pydantic.v1 import ValidationError
    except Exception:  # noqa: BLE001
        from pydantic import ValidationError

    tenant_id, _key_id, _sid, kb_id, _space, _grants = (
        await service._require_kb_action_scope(
            request,
            data,
            action="open_api_manage_ontology_instance",
            permission="ontology.instance_manage",
            write=True,
        )
    )
    target = str(data.get("target") or "instance").strip().lower()
    operation = str(data.get("operation") or "").strip().lower()
    if target not in ("instance", "relation") or operation not in (
        "create", "update", "delete",
    ):
        raise InvalidParameterError(
            message=_err("err.open_api.invalid_operation", "operation 不合法")
        )
    if target == "relation" and operation == "update":
        updates = data.get("updates")
        if (
            not isinstance(updates, dict)
            or not updates
            or not (set(updates) & _RELATION_UPDATE_FIELDS)
        ):
            raise InvalidParameterError(
                message=_err("err.open_api.invalid_argument", "请求参数无效")
            )
        if "relation_type" in updates and (
            not isinstance(updates["relation_type"], str)
            or not updates["relation_type"].strip()
        ):
            raise InvalidParameterError(
                message=_err("err.open_api.invalid_argument", "请求参数无效")
            )
        if "attributes" in updates and not isinstance(
            updates["attributes"], dict
        ):
            raise InvalidParameterError(
                message=_err("err.open_api.invalid_argument", "请求参数无效")
            )
    await runtime._require_kb_ontology_features(
        tenant_id, kb_id, action="open_api_manage_ontology_instance",
    )
    oq = OntologyQueryService()
    payload = {k: v for k, v in data.items() if k not in ("target", "operation")}
    payload["knowledge_base_id"] = kb_id
    try:
        def _wrap(res: Any) -> dict[str, Any]:
            return {
                "knowledge_base_id": kb_id,
                "target": target,
                "operation": operation,
                "result": _redact_internal(res, _ONTOLOGY_INTERNAL_KEYS),
            }

        if target == "instance":
            if operation == "create":
                allowed = {
                    "knowledge_base_id", "entity_type", "name", "aliases",
                    "description", "attributes", "document_id",
                }
                req = CreateOntologyInstanceRequest(
                    **{k: v for k, v in payload.items() if k in allowed}
                )
                return _wrap(await oq.create_instance(tenant_id, req, user_id=None))
            if operation == "update":
                allowed = {
                    "knowledge_base_id", "entity_type", "canonical_name",
                    "updates", "merge_target",
                }
                req = UpdateOntologyInstanceRequest(
                    **{k: v for k, v in payload.items() if k in allowed}
                )
                return _wrap(await oq.update_instance(tenant_id, req, user_id=None))
            allowed = {"knowledge_base_id", "entity_type", "canonical_name"}
            req = DeleteOntologyInstanceRequest(
                **{k: v for k, v in payload.items() if k in allowed}
            )
            return _wrap(await oq.delete_instance(tenant_id, req, user_id=None))
        if operation == "create":
            allowed = {
                "knowledge_base_id", "source_entity_type",
                "source_canonical_name", "relation_type",
                "target_entity_type", "target_canonical_name",
                "attributes", "document_id",
            }
            req = CreateOntologyRelationRequest(
                **{k: v for k, v in payload.items() if k in allowed}
            )
            return _wrap(await oq.create_relation(tenant_id, req, user_id=None))
        if operation == "update":
            allowed = {
                "knowledge_base_id", "source_entity_type",
                "source_canonical_name", "relation_type",
                "target_entity_type", "target_canonical_name", "updates",
            }
            req = UpdateOntologyRelationRequest(
                **{k: v for k, v in payload.items() if k in allowed}
            )
            return _wrap(await oq.update_relation(tenant_id, req, user_id=None))
        allowed = {
            "knowledge_base_id", "source_entity_type",
            "source_canonical_name", "relation_type",
            "target_entity_type", "target_canonical_name",
        }
        req = DeleteOntologyRelationRequest(
            **{k: v for k, v in payload.items() if k in allowed}
        )
        return _wrap(await oq.delete_relation(tenant_id, req, user_id=None))
    except ValidationError as exc:
        raise InvalidParameterError(
            message=_err("err.open_api.invalid_argument", "参数验证失败: %s" % exc)
        )
    except ValueError as exc:
        raise InvalidParameterError(
            message=_err("err.open_api.invalid_argument", "参数验证失败: %s" % exc)
        )


async def execute_ontology_action(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    from jonex_core.common.tool_invocation import invoke_tool

    from .ontology_tool_binding_service import OntologyToolBindingService

    tenant_id, _key_id, _sid, kb_id, _space, _grants = (
        await service._require_kb_action_scope(
            request,
            data,
            action="open_api_execute_ontology_action",
            permission="ontology.action_execute",
            write=True,
        )
    )
    await runtime._require_kb_ontology_features(
        tenant_id, kb_id, action="open_api_execute_ontology_action",
    )
    await require_intent_token(request, data, action="open_api_execute_ontology_action")
    action_name = _require_nonblank(
        data, "action_name",
        _err("err.open_api.action_name_required", "缺少 action_name"),
    )
    binding_service = OntologyToolBindingService()
    plan = await binding_service.resolve_action_execution(
        tenant_id,
        {"knowledge_base_id": kb_id, "action_name": action_name},
        user_id=None,
    )
    binding = plan.get("binding")
    decision = plan.get("decision") or {}
    verdict = decision.get("verdict")
    if binding is None:
        return {"status": "not_callable", "decision": decision}
    if not binding.get("binding_enabled") or not binding.get("tool_available"):
        return {"status": "tool_unavailable", "decision": decision}
    if bool(data.get("dry_run", False)):
        return {
            "status": "dry_run",
            "decision": decision,
            "binding": {
                "tool_source": binding.get("tool_source"),
                "tool_name": binding.get("tool_name"),
                "read_only": binding.get("read_only"),
            },
        }
    if verdict != "allow":
        return {
            "status": "needs_confirmation" if verdict == "confirm" else "not_allowed",
            "decision": decision,
        }
    arguments = data.get("arguments")
    if arguments is None:
        arguments = data.get("inputs")
    arguments = arguments if isinstance(arguments, dict) else {}
    provider = str(binding.get("tool_provider") or "")
    tool_id = str(binding.get("tool_id") or "")
    context = {
        "tenant_id": tenant_id,
        "knowledge_base_id": kb_id,
        "tool_name": binding.get("tool_name"),
        "tool_source": binding.get("tool_source"),
        "tool_provider": binding.get("tool_provider"),
        "tool_id": binding.get("tool_id"),
        "action_name": action_name,
        "request_id": getattr(request, "request_id", None),
    }
    if provider == "knowledge_base":
        runtime_info, secret_enc = await binding_service._tool_runtime(
            tenant_id, kb_id, tool_id,
        )
        if not runtime_info:
            return {"status": "tool_unavailable", "decision": decision}
        outcome = await invoke_tool(
            runtime_info,
            secret_enc,
            binding.get("input_schema"),
            arguments,
            context,
        )
    elif provider == "business_domain":
        if not tool_id:
            return {"status": "tool_unavailable", "decision": decision}
        from jonex_core.common.tool_resolve import ToolResolveError

        from . import bd_tool_client

        try:
            outcome = await bd_tool_client.run_catalog_tool(
                tenant_id, tool_id, arguments, context,
            )
        except ToolResolveError:
            return {"status": "tool_unavailable", "decision": decision}
    else:
        return {"status": "tool_unavailable", "decision": decision}
    return {
        k: outcome[k]
        for k in ("status", "ok", "output", "output_truncated", "http_status",
                  "error", "missing_inputs", "duration_ms")
        if outcome.get(k) is not None
    }


# ---------------------------------------------------------------------------
# 数据源读取 / 管理 / 同步（data_source.read / manage / sync）
# ---------------------------------------------------------------------------
async def list_data_sources(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    from .data_source_service import DataSourceService

    tenant_id, _key_id, _sid, kb_id, _space, _grants = (
        await service._require_kb_action_scope(
            request,
            data,
            action="open_api_list_data_sources",
            permission="data_source.read",
        )
    )
    return _redact_internal(
        await DataSourceService().list_sources(tenant_id, kb_id),
        _DATA_SOURCE_INTERNAL_KEYS,
    )


async def _require_source_in_kb(tenant_id: str, ds_id: str, kb_id: str) -> dict:
    from .data_source_service import DataSourceService

    source = await DataSourceService().get_source(tenant_id, ds_id)
    if str((source or {}).get("knowledge_base_id") or "") != kb_id:
        raise ResourceNotFoundError(
            message=_err("err.open_api.resource_not_found", "资源不存在")
        )
    return source


async def manage_data_source(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    from .data_source_service import DataSourceService

    operation = str(data.get("operation") or "").strip().lower()
    if operation not in ("create", "update", "delete"):
        raise InvalidParameterError(
            message=_err("err.open_api.invalid_operation", "operation 不合法")
        )
    tenant_id, _key_id, _sid, kb_id, _space, _grants = (
        await service._require_kb_action_scope(
            request,
            data,
            action="open_api_manage_data_source",
            permission="data_source.manage",
            write=True,
        )
    )
    await require_intent_token(request, data, action="open_api_manage_data_source")
    svc = DataSourceService()
    if operation == "create":
        name = _require_nonblank_str(
            data, "name",
            _err("err.open_api.invalid_argument", "请求参数无效"),
        )
        access_type = data.get("access_type")
        if not isinstance(access_type, str) or not access_type.strip():
            raise InvalidParameterError(
                message=_err("err.open_api.invalid_argument", "请求参数无效")
            )
        cfg_raw = data.get("config_json")
        if cfg_raw is not None and not isinstance(cfg_raw, dict):
            raise InvalidParameterError(
                message=_err("err.open_api.invalid_argument", "请求参数无效")
            )
        payload = dict(data)
        payload["name"] = name
        payload["knowledge_base_id"] = kb_id
        payload.pop("operation", None)
        try:
            created = await svc.create_source(tenant_id, payload)
        except KeyError as exc:
            # 服务层直接下标读取必填字段；缺字段不得外泄为 500。
            raise InvalidParameterError(
                message=_err("err.open_api.invalid_argument", "请求参数无效")
            ) from exc
        result = _redact_internal(created, _DATA_SOURCE_INTERNAL_KEYS)
        return {
            "operation": "create",
            "data_source_id": str((result or {}).get("id") or ""),
            "data_source": result,
        }

    ds_id = _require_nonblank(
        data, "data_source_id",
        _err("err.open_api.data_source_id_required", "缺少 data_source_id"),
    )
    await _require_source_in_kb(tenant_id, ds_id, kb_id)
    if operation == "update":
        payload = {
            k: v for k, v in data.items()
            if k not in ("operation", "service_id", "knowledge_base_id",
                         "data_source_id", "space_id")
        }
        result = _redact_internal(
            await svc.update_source(tenant_id, ds_id, payload),
            _DATA_SOURCE_INTERNAL_KEYS,
        )
        return {
            "operation": "update",
            "data_source_id": ds_id,
            "data_source": result,
        }
    await svc.delete_source(tenant_id, ds_id)
    return {
        "operation": "delete",
        "data_source_id": ds_id,
        "data_source": None,
    }


async def sync_data_source(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    from .data_source_service import DataSourceService

    tenant_id, key_id, service_id, kb_id, key_space_id, _grants = (
        await service._require_kb_action_scope(
            request,
            data,
            action="open_api_sync_data_source",
            permission="data_source.sync",
            write=True,
        )
    )
    await require_intent_token(request, data, action="open_api_sync_data_source")
    ds_id = _require_nonblank(
        data, "data_source_id",
        _err("err.open_api.data_source_id_required", "缺少 data_source_id"),
    )
    await _require_source_in_kb(tenant_id, ds_id, kb_id)
    idempotency_key = runtime._validate_idempotency_key(data.get("idempotency_key"))
    action = "open_api_sync_data_source"
    required_permission = "data_source.sync"
    target_type = "data_source"
    target_id = ds_id
    req_hash = _operation_hash(
        action, target_type, target_id,
        {"service_id": service_id, "knowledge_base_id": kb_id, "data_source_id": ds_id},
    )
    op_id, replay = await _create_operation(
        service,
        tenant_id=tenant_id,
        key_id=key_id,
        action=action,
        required_permission=required_permission,
        service_id=service_id,
        key_space_id=key_space_id,
        target_type=target_type,
        target_id=target_id,
        request_hash=req_hash,
        idempotency_key=idempotency_key,
    )
    if replay is not None:
        return replay

    try:
        result = await DataSourceService().sync_source(tenant_id, ds_id)
    except Exception as exc:  # noqa: BLE001 - 失败要落 operation 再上抛
        if isinstance(exc, JonexException) and 400 <= exc.status_code < 500:
            error_code = map_internal_code(exc.code, http_status=exc.status_code)[0]
        else:
            error_code = "UPSTREAM_ERROR"
        await service._mark_operation(
            op_id,
            status=STATUS_FAILED,
            progress=100,
            error_code=error_code,
            error_message=str(exc)[:2000],
            finished=True,
        )
        if isinstance(exc, JonexException):
            raise
        raise ServiceUnavailableError(
            message=_err("err.open_api.submit_unavailable", "文档提交暂时失败，请稍后重试"),
            cause=exc,
        )

    created = int((result or {}).get("created") or 0)
    failed = int((result or {}).get("failed") or 0)
    status = STATUS_FAILED if failed and not created else STATUS_SUCCEEDED
    await service._mark_operation(
        op_id,
        status=status,
        progress=100,
        result_json={
            "data_source_id": ds_id,
            "knowledge_base_id": kb_id,
            "created": created,
            "failed": failed,
        },
        error_code="UPSTREAM_ERROR" if status == STATUS_FAILED else None,
        finished=True,
    )
    return await _reload_operation(op_id, tenant_id)


# ---------------------------------------------------------------------------
# 问数（knowledge.ask_data）
# ---------------------------------------------------------------------------
async def ask_data(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    from .nl2sql.service import Nl2SqlService

    tenant_id, _key_id, _sid, kb_id, _space, _grants = (
        await service._require_kb_action_scope(
            request,
            data,
            action="open_api_ask_data",
            permission="knowledge.ask_data",
            resource_anchor="service",
        )
    )
    question = _require_nonblank(
        data, "question",
        _err("err.open_api.question_required", "缺少 question"),
    )
    data_source_id = str(data.get("data_source_id") or "").strip()
    if data_source_id:
        await _require_source_in_kb(tenant_id, data_source_id, kb_id)
    result = await Nl2SqlService().ask_data_source(
        tenant_id,
        kb_id,
        question,
        data_source_id=data_source_id,
        entity_name=str(data.get("entity_name") or ""),
        hints=data.get("hints"),
        offset=data.get("offset") or 0,
        user_id="",
        username="open_api",
        ip=request.ip or "",
    )
    return result


__all__ = [
    "ask_data",
    "execute_ontology_action",
    "get_document",
    "get_document_result",
    "get_service",
    "list_data_sources",
    "manage_data_source",
    "manage_ontology_instance",
    "manage_ontology_model",
    "manage_service",
    "manage_knowledge_base",
    "ontology_reasoning",
    "parse_document",
    "read_ontology",
    "sync_data_source",
]
