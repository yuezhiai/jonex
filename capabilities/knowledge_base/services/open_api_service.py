"""开放 API 运行时（``/open/v1``）的动作实现。

这一层只做**授权收敛 + 资源实时校验 + 复用既有业务服务**：

* 授权摘要来自 Sidecar 构造的 ``context["open_api_grants"]``（不是客户端可写
  body，也不在请求时回查 Key 表）；
* 服务 / 知识库的存在性、租户、软删、停用状态**实时查库**，不信任授权表快照
  （授权表只回答「授过没有」，不回答「资源现在还能不能用」）；
* 检索复用 ``SearchService``、入库复用 ``DocumentService``、operation 表由
  ``OpenApiOperationRepository`` 读写（KB 镜像不含 platform 代码，见该仓储注释）。

安全口径：

* 未授权的服务 / 知识库 / operation 一律 ``RESOURCE_NOT_FOUND``（不泄露存在性）；
* 有授权但档位不够（``view`` 调检索、只读库写入）→ ``SCOPE_DENIED``；
* 机器身份密级 fail closed：取租户默认等级（= 最低启用等级），KB 内最高生效
  等级超出即拒绝；显式请求的 KB 超密级直接拒绝，默认范围则静默剔除。
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional
from uuid import uuid4

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from jonex_core.capability.models import CapabilityRequest
from jonex_core.common import get_db_session
from jonex_core.common.env_config import env_int
from jonex_core.common.exceptions import (
    InvalidParameterError,
    JonexException,
    OpenApiPayloadTooLargeError,
    PermissionDeniedError,
    ResourceConflictError,
    ResourceNotFoundError,
    ServiceUnavailableError,
)
from jonex_core.common.document_archive import ARCHIVE_ORIGIN_OPEN_API
from jonex_core.common.i18n import translate
from jonex_core.common.open_api_base_url import resolve_open_api_base_url
from jonex_core.common.open_api_contract import SUPER_KEY_PERMISSION_MODEL
from jonex_core.common.open_api_space_scope import (
    is_super_admin_context,
    resolve_space_id_for_context,
    validate_resource_id,
    validate_space_id,
)
from jonex_core.common.open_api_errors import map_internal_code
from jonex_core.common.open_api_intent import require_intent_token
from jonex_core.common.open_api_operation import (
    LEGACY_ACTION,
    LEGACY_REQUIRED_PERMISSION,
    OPERATION_TTL_DAYS as _COMMON_OPERATION_TTL_DAYS,
)
from jonex_core.common.open_api_runtime import (
    CONTEXT_SOURCE,
    permission_enforcement_enabled,
    permission_model as _permission_model,
    require_action_permission as _require_action_permission,
    require_open_api_context as _require_context,
    require_permission_code as _require_permission_code,
    resource_snapshot_problem as _resource_snapshot_problem,
    effective_permissions as _effective_permissions,
)
from jonex_core.common.object_storage import (
    build_object_key,
    build_staging_key,
    discard_staging,
    get_object_storage,
)
from jonex_core.common.tenant import require_tenant
from jonex_core.security import classification_access as policy

from ..models import DocStatus, DomainService, KnowledgeInfo, ServiceKnowledgeBase
from ..repository.document_repository import KnowledgeDocumentRepository
from ..repository.open_api_operation_repository import (
    OpenApiOperation,
    OpenApiOperationRepository,
)
from .open_api_projection import project_open_api_items
from .service_availability import require_service_searchable

logger = logging.getLogger(__name__)

#: 对外 operation 状态（与内部 task 状态映射，见 `_map_document_status`）。
OP_PENDING = OpenApiOperation.STATUS_PENDING
OP_RUNNING = OpenApiOperation.STATUS_RUNNING
OP_SUCCEEDED = OpenApiOperation.STATUS_SUCCEEDED
OP_FAILED = OpenApiOperation.STATUS_FAILED
OP_CANCELLED = OpenApiOperation.STATUS_CANCELLED
_TERMINAL_STATUSES = frozenset({OP_SUCCEEDED, OP_FAILED, OP_CANCELLED})

#: 非终态时可通过文档状态刷新的操作动作集合（文档提交 / 文档恢复）。
_DOCUMENT_OPERATION_ACTIONS = frozenset({
    LEGACY_ACTION,
    "open_api_restore_document",
})

#: 开放任务类 operation 动作（惰性从 task_center.tasks 刷新状态）。
_TASK_OPERATION_ACTIONS = frozenset(
    {"open_api_task_execute", "open_api_task_stop", "open_api_task_retry"}
)

#: operation 保留 30 天（对外契约）。
OPERATION_TTL_DAYS = _COMMON_OPERATION_TTL_DAYS

#: ``Idempotency-Key`` 重放窗口：24 小时内同键同载荷回原结果。
IDEMPOTENCY_TTL = timedelta(hours=24)

#: 暂存对象允许的最大字节数，同时也是预签名直传的单文件上限。
#: 字节不经网关，上限只受对象存储单次上传能力约束（COS/S3 预签名 PUT 均为
#: 5 GB），默认取 1 GiB。multipart 入口的 50 MiB 上限由网关侧
#: ``OPEN_API_MAX_UPLOAD_BYTES`` 单独执行，两者互不覆盖。
#: 缺失/空串/非法/``<=0`` 回落默认 1 GiB（``<=0`` 会拒绝所有上传）；导入期不抛错。
_MAX_PRESIGNED_BYTES = env_int(
    "OPEN_API_MAX_PRESIGNED_BYTES",
    1024 * 1024 * 1024,
    min_value=1,
    allow_zero=False,
    fail_closed=True,
)

#: 预签名 URL 有效期（秒）。行业共识是分钟级：签名 URL 本身就是 bearer 凭证。
_PRESIGN_EXPIRES_SECONDS = 300


def _public_kb(row: KnowledgeInfo) -> dict[str, Any]:
    """公共知识库字段（不要把内部配置/凭据带出去；时间统一 ISO）。"""
    return {
        "id": row.id,
        "name": row.name,
        "description": row.description,
        "space_id": row.space_id,
        "kb_type": row.kb_type,
        "document_count": row.document_count,
        "status": row.status,
        "created_at": _iso(row.created_at),
    }


def _err(key: str, fallback: str, **params: Any) -> str:
    return translate(key, params=params or None, fallback=fallback)


#: 对外错误文案表：``error.code`` → (i18n 键, 兜底文案)。
#:
#: ``open_api_operations.error_message`` 存的是内部排障原文（可能含对象存储
#: 路径、上游 requestId），**绝不能**回传给外部调用方；出口一律按稳定错误码
#: 取这里的固定文案。
_PUBLIC_ERROR_MESSAGES: dict[str, tuple[str, str]] = {
    "UPSTREAM_ERROR": ("err.open_api.document_failed", "文档处理失败"),
    "RESOURCE_NOT_FOUND": ("err.open_api.document_missing", "文档已不存在"),
    "INVALID_ARGUMENT": ("err.open_api.submit_invalid", "文档参数不合法"),
    "DUPLICATE_REQUEST": (
        "err.open_api.duplicate_content",
        "同一知识库中已存在内容完全相同的文档",
    ),
    "SCOPE_DENIED": ("err.open_api.scope_denied", "该开放 API Key 无权执行此操作"),
    "PAYLOAD_TOO_LARGE": ("err.open_api.payload_too_large", "文件超过开放接口大小上限"),
}

#: 检索服务无命中时的内部兜底文案标记；命中即视为「没有答案」，不下发。
_INTERNAL_ANSWER_MARKERS = ("[no-context]",)

#: 部分知识库检索失败时的稳定原因码（对外可判定的机器值，不回显内部异常文本）。
_DEGRADED_REASON_PARTIAL = "partial_kb_failure"


def _public_error_message(code: str) -> str:
    key, fallback = _PUBLIC_ERROR_MESSAGES.get(
        code, ("err.open_api.document_failed", "文档处理失败")
    )
    return translate(key, fallback=fallback)


def _is_internal_fallback_answer(answer: str) -> bool:
    """是否内部无答案兜底文案（``[no-context]`` 或 OpenKB 固定兜底前缀）。

    统一复用 ``search_service.is_openkb_effective_answer`` 判据，避免开放 API
    与检索服务两处口径漂移；同时对 ``[no-context]`` 保留任意位置匹配，确保
    内部标记绝不外泄。延迟导入避免模块加载期依赖检索服务。
    """
    if any(marker in answer for marker in _INTERNAL_ANSWER_MARKERS):
        return True
    from .search_service import is_openkb_effective_answer

    return not is_openkb_effective_answer(answer)


# ---------------------------------------------------------------------------
# context / 授权摘要
# ---------------------------------------------------------------------------
#: 每资源权限模型取值（与内核 ``open_api_runtime`` 保持一致）。
_MODEL_LEGACY = "legacy"
_MODEL_RESOURCE = "resource"


def _grants(context: dict[str, Any]) -> dict[str, Any]:
    grants = context.get("open_api_grants")
    return grants if isinstance(grants, dict) else {}


def _service_level(grants: dict[str, Any], service_id: str) -> Optional[str]:
    services = grants.get("services")
    if not isinstance(services, dict):
        return None
    level = services.get(service_id)
    return str(level) if level else None


def _kb_grant(
    grants: dict[str, Any], service_id: str, kb_id: str
) -> Optional[dict[str, Any]]:
    by_service = grants.get("knowledge_bases")
    if not isinstance(by_service, dict):
        return None
    mapping = by_service.get(service_id)
    if not isinstance(mapping, dict):
        return None
    grant = mapping.get(kb_id)
    return grant if isinstance(grant, dict) else None


def _is_resource_model(grants: dict[str, Any]) -> bool:
    """自省结果是否为每资源权限模型；缺省 / 旧形态按 legacy 兼容。"""
    return _permission_model(grants) == _MODEL_RESOURCE


def _resource_permission_map(grants: dict[str, Any]) -> dict[str, set[str]]:
    """把 resource 模型的每资源快照解析为 ``resource_key -> 权限码集合``。

    任何结构异常都按空集合处理（fail-closed），绝不退化成「不限制」。
    """
    raw = grants.get("resource_permissions")
    mapping: dict[str, set[str]] = {}
    if not isinstance(raw, list):
        return mapping
    for item in raw:
        if not isinstance(item, dict):
            continue
        rtype = item.get("resource_type")
        perms = item.get("permissions")
        if not isinstance(perms, list):
            continue
        codes = {code for code in perms if isinstance(code, str)}
        if rtype == "service" and item.get("service_id"):
            key = f"service:{item['service_id']}"
        elif rtype == "knowledge_base" and item.get("knowledge_base_id"):
            key = f"knowledge_base:{item['knowledge_base_id']}"
        else:
            continue
        mapping.setdefault(key, set()).update(codes)
    return mapping


def _resource_codes(
    grants: dict[str, Any], resource_key: str
) -> set[str]:
    return _resource_permission_map(grants).get(resource_key, set())


def _resource_require(
    grants: dict[str, Any],
    resource_key: str,
    permission_code: str,
    *,
    action: str,
) -> None:
    """resource 模型下按资源判定权限码；缺失统一 403（fail-closed）。"""
    if _is_super_admin(grants):
        return
    if permission_code not in _resource_codes(grants, resource_key):
        raise PermissionDeniedError(
            message=_err("err.open_api.scope_denied", "该开放 API Key 无权执行此操作"),
            details={
                "reason": "resource_permission_denied",
                "action": action,
                "resource": resource_key,
                "required_permission": permission_code,
            },
        )


def _resource_service_has_permission(
    grants: dict[str, Any], service_id: str, permission_code: str
) -> bool:
    """resource 模型下服务节点是否持有指定权限。"""
    if _is_super_admin(grants):
        return True
    return permission_code in _resource_codes(grants, f"service:{service_id}")


def _resource_any_kb_has_permission(
    grants: dict[str, Any], permission_code: str
) -> bool:
    """resource 模型下是否任一知识库节点持有指定权限（存量无目标操作兜底）。"""
    if _is_super_admin(grants):
        return True
    return any(
        permission_code in codes
        for key, codes in _resource_permission_map(grants).items()
        if key.startswith("knowledge_base:")
    )


def _resource_service_has_write(grants: dict[str, Any], service_id: str) -> bool:
    """resource 模型下服务成员是否同时存在可写知识库节点（存量操作兜底）。"""
    if _is_super_admin(grants):
        return True
    if not _resource_service_member(grants, service_id):
        return False
    return _resource_any_kb_has_permission(grants, "document.write")


def _resource_service_member(grants: dict[str, Any], service_id: str) -> bool:
    """resource 模型下服务是否为 Key 的资源成员（仅 ``service`` 节点）。"""
    return f"service:{service_id}" in _resource_permission_map(grants)


def _require_resource_service_member(
    grants: dict[str, Any], service_id: str, *, action: str
) -> None:
    """resource 模型服务成员闸门：非成员统一 404（不泄露服务存在性）。"""
    if _is_super_admin(grants):
        return
    if not _resource_service_member(grants, service_id):
        raise ResourceNotFoundError(
            message=_err("err.open_api.service_not_found", "领域服务不存在"),
            details={"reason": "resource_service_not_member", "action": action},
        )


def _granted_kb_ids(
    grants: dict[str, Any],
    service_id: str,
    *,
    permission_code: Optional[str] = None,
) -> list[str]:
    """legacy 模型按服务取知识库授权集合；resource 模型由服务节点 + 实时绑定
    决定可覆盖知识库，不再从资源快照枚举组合键，因此返回空列表（调用方分支处理）。"""
    if _uses_live_grants(grants):
        return []
    by_service = grants.get("knowledge_bases")
    if not isinstance(by_service, dict):
        return []
    mapping = by_service.get(service_id)
    return list(mapping) if isinstance(mapping, dict) else []


def _legacy_kb_authorized_any_service(
    grants: dict[str, Any], kb_id: str
) -> bool:
    """legacy 授权模型下知识库是否被任一服务授权引用（新能力面不绑定服务）。"""
    by_service = grants.get("knowledge_bases")
    if not isinstance(by_service, dict):
        return False
    for mapping in by_service.values():
        if isinstance(mapping, dict) and isinstance(mapping.get(kb_id), dict):
            return True
    return False


def _require_service_grant(
    grants: dict[str, Any], service_id: str, *, level: str = "call"
) -> None:
    """服务授权：没授 → 404（不泄露存在性）；授了但档位不足 → 403。"""
    if _is_super_admin(grants):
        return
    granted = _service_level(grants, service_id)
    if granted is None:
        raise ResourceNotFoundError(
            message=_err("err.open_api.service_not_found", "领域服务不存在")
        )
    if level == "call" and granted != "call":
        raise PermissionDeniedError(
            message=_err("err.open_api.scope_denied", "该开放 API Key 无权执行此操作")
        )


def _require_kb_grant(
    grants: dict[str, Any], service_id: str, kb_id: str, *, write: bool = False
) -> dict[str, Any]:
    if _is_super_admin(grants):
        return {"can_write": True}
    grant = _kb_grant(grants, service_id, kb_id)
    if grant is None:
        raise ResourceNotFoundError(
            message=_err("err.open_api.kb_not_found", "知识库不存在")
        )
    if write and not grant.get("can_write"):
        raise PermissionDeniedError(
            message=_err("err.open_api.kb_write_denied", "该开放 API Key 无写入权限")
        )
    return grant


def _authorize_grants(
    grants: dict[str, Any],
    service_id: str,
    *,
    level: str = "call",
    kb_id: Optional[str] = None,
    write: bool = False,
) -> None:
    """授权摘要判定：服务档位 +（可选）知识库写入档位。

    三处入口（检索 / 文档写入 / 知识库列表）的差异只在参数：
    ``level="view"`` 用于列表，``kb_id + write=True`` 用于写入；判定顺序
    固定为「先服务、后 KB」，与对外错误码（404 不泄露存在性、403 档位不足）
    保持一致。
    """
    if _is_super_admin(grants):
        return
    _require_service_grant(grants, service_id, level=level)
    if kb_id is not None:
        _require_kb_grant(grants, service_id, kb_id, write=write)


# ---------------------------------------------------------------------------
# 资源实时校验 / 密级
# ---------------------------------------------------------------------------
async def _service_space_id(tenant_id: str, service_id: str) -> Optional[str]:
    """服务所属空间（实时）；服务不存在时返回 ``None``（由可用性闸门报错）。"""
    from sqlalchemy import text

    async with get_db_session() as session:
        row = (
            await session.execute(
                text(
                    "SELECT space_id FROM knowledge_base.services "
                    "WHERE id = :sid AND tenant_id = :tid AND is_deleted = 0"
                ),
                {"sid": service_id, "tid": tenant_id},
            )
        ).first()
    return row[0] if row and row[0] else None


async def _assert_service_available(
    tenant_id: str, service_id: str
) -> Optional[str]:
    """服务必须存在/同租户/未删/已发布且未停用；否则 3028 → 外部 503。

    服务可用之后再看**所在空间**：空间被禁用或删除时，服务即使仍标 active
    也不该继续对外提供服务（与「禁用空间不产出业务数据」同口径）。

    返回服务当前所在空间，供调用方与 Key 所属空间比对（不在这里判定，
    空间隔离与可用性是两个职责）。
    """
    await require_service_searchable(tenant_id, service_id)
    space_id = await _service_space_id(tenant_id, service_id)
    if space_id:
        from .space_permission_service import require_space_active

        try:
            await require_space_active(tenant_id, space_id)
        except PermissionDeniedError:
            # 空间停用属于「资源当前不可用」，不是「调用方没权限」：对外必须
            # 表达为 503，否则集成方会误以为是 Key 授权配置问题去改授权。
            raise ServiceUnavailableError(
                message=_err(
                    "err.open_api.space_disabled", "领域空间已停用"
                )
            )
    return space_id


def _assert_key_space_matches(
    service_space_id: Optional[str], key_space_id: Optional[str]
) -> None:
    """Key 所属空间必须等于服务当前所在空间；否则统一 404（不泄露存在性）。

    这是「授权后资源被迁出空间」的运行时兜底：授权快照只在创建时校验同空间，
    资源搬迁后快照不能继续命中。任一侧缺失/空串都不视为「不限空间」，
    一律按不一致处理（fail-closed）。
    """
    if (
        not service_space_id
        or not key_space_id
        or service_space_id != key_space_id
    ):
        raise ResourceNotFoundError(
            message=_err("err.open_api.service_not_found", "领域服务不存在")
        )


def _is_super_admin(grants: dict[str, Any]) -> bool:
    """超管 Key 授权摘要（permission_model=super_admin）。"""
    return _permission_model(grants) == SUPER_KEY_PERMISSION_MODEL


def _uses_live_grants(grants: dict[str, Any]) -> bool:
    """resource 模型或超管 Key 均按「服务实时绑定知识库」解析授权范围。"""
    return _is_resource_model(grants) or _is_super_admin(grants)


async def _key_space_for_request(
    tenant_id: str,
    context: dict[str, Any],
    *,
    service_id: Optional[str] = None,
    requested_space_id: Optional[str] = None,
    service_space_id: Optional[str] = None,
) -> str:
    """解析本次请求生效空间 ID（普通 Key 绑定空间 / 超管 Key 显式或由服务确定）。"""
    if is_super_admin_context(context):
        if requested_space_id:
            requested = validate_space_id(requested_space_id)
            if service_space_id and service_space_id != requested:
                raise ResourceNotFoundError(
                    message=_err("err.open_api.resource_not_found", "资源不存在")
                )
            return requested
        if service_space_id:
            return validate_space_id(service_space_id)
        if service_id:
            resolved = await _service_space_id(tenant_id, service_id)
            if not resolved:
                raise ResourceNotFoundError(
                    message=_err("err.open_api.service_not_found", "领域服务不存在")
                )
            return validate_space_id(resolved)
        raise InvalidParameterError(
            message=_err("err.open_api.context_missing", "缺少空间标识 space_id"),
            details={"field": "space_id", "reason": "space_required"},
        )
    key_space_id = context.get("open_api_key_space_id")
    if not isinstance(key_space_id, str) or not key_space_id.strip():
        raise PermissionDeniedError(
            message=_err("err.open_api.context_missing", "缺少开放 API 调用上下文")
        )
    key_space_id = key_space_id.strip()
    if requested_space_id and requested_space_id != key_space_id:
        raise ResourceNotFoundError(
            message=_err("err.open_api.resource_not_found", "资源不存在")
        )
    if service_space_id is not None:
        _assert_key_space_matches(service_space_id, key_space_id)
    return key_space_id


async def _service_kb_ids(
    tenant_id: str, service_id: str, key_space_id: str
) -> set[str]:
    """服务当前真实关联、且仍在 Key 所属空间内的知识库（实时，不看授权表）。"""
    async with get_db_session() as session:
        rows = (
            await session.execute(
                select(ServiceKnowledgeBase.kb_id)
                .join(
                    KnowledgeInfo,
                    (ServiceKnowledgeBase.kb_id == KnowledgeInfo.id)
                    & (KnowledgeInfo.is_deleted == 0)
                    & (KnowledgeInfo.space_id == key_space_id),
                )
                .where(
                    ServiceKnowledgeBase.service_id == service_id,
                    ServiceKnowledgeBase.tenant_id == tenant_id,
                    ServiceKnowledgeBase.is_deleted == 0,
                )
            )
        ).all()
    return {row[0] for row in rows}


async def _kb_live_service_ids(
    tenant_id: str, kb_id: str, key_space_id: str
) -> set[str]:
    """知识库当前实时绑定且可用的领域服务（按租户 + 空间收敛）。"""
    async with get_db_session() as session:
        rows = (
            await session.execute(
                select(ServiceKnowledgeBase.service_id)
                .join(
                    DomainService,
                    (DomainService.id == ServiceKnowledgeBase.service_id)
                    & (DomainService.tenant_id == tenant_id)
                    & (DomainService.space_id == key_space_id)
                    & (DomainService.is_deleted == 0)
                    & (DomainService.enabled == 1)
                    & (DomainService.status == "active"),
                )
                .where(
                    ServiceKnowledgeBase.kb_id == kb_id,
                    ServiceKnowledgeBase.tenant_id == tenant_id,
                    ServiceKnowledgeBase.is_deleted == 0,
                )
            )
        ).all()
    return {str(row[0]) for row in rows if row[0]}


def _granted_service_ids(grants: dict[str, Any]) -> set[str]:
    """当前 Key 授权的领域服务 ID 集合（resource 取 service 节点，legacy 取 services）。"""
    if _uses_live_grants(grants):
        return {
            key.split(":", 1)[1]
            for key in _resource_permission_map(grants)
            if key.startswith("service:") and key.split(":", 1)[1]
        }
    services = grants.get("services")
    if not isinstance(services, dict):
        return set()
    return {str(service_id) for service_id in services if service_id}


async def _require_kb_live_service_binding(
    tenant_id: str,
    kb_id: str,
    key_space_id: str,
    grants: dict[str, Any],
) -> None:
    """普通 Key 的 KB-only 能力面：KB 必须实时绑定可用领域服务且与 Key 授权收敛。

    至少存在一个启用中的服务绑定；resource 模型若配置了服务节点授权，则必须有
    交集（KB 直接授权节点不要求服务节点，但 KB 自身不能脱离所有服务）。
    """
    if _is_super_admin(grants):
        return
    bound = await _kb_live_service_ids(tenant_id, kb_id, key_space_id)
    if not bound:
        raise ResourceNotFoundError(
            message=_err("err.open_api.kb_not_found", "知识库不存在")
        )
    granted = _granted_service_ids(grants)
    if not granted and not _uses_live_grants(grants):
        kb_map = grants.get("knowledge_bases")
        if isinstance(kb_map, dict):
            granted = {str(service_id) for service_id in kb_map if service_id}
    if granted and not bound.intersection(granted):
        raise ResourceNotFoundError(
            message=_err("err.open_api.kb_not_found", "知识库不存在")
        )


async def _load_kbs(
    tenant_id: str, kb_ids: Iterable[str], key_space_id: str
) -> dict[str, KnowledgeInfo]:
    ids = [str(k) for k in kb_ids if k]
    if not ids:
        return {}
    async with get_db_session() as session:
        rows = (
            await session.execute(
                select(KnowledgeInfo).where(
                    KnowledgeInfo.id.in_(ids),
                    KnowledgeInfo.tenant_id == tenant_id,
                    KnowledgeInfo.space_id == key_space_id,
                    KnowledgeInfo.is_deleted == 0,
                )
            )
        ).scalars().all()
    return {row.id: row for row in rows}


async def _machine_rank(tenant_id: str, *, super_admin: bool = False) -> Optional[int]:
    """机器身份可读最高等级。

    普通 Key = 租户默认（最低启用）等级，fail closed；超管 Key 等同租户管理员，
    返回 ``None`` 表示不限密级。
    """
    async with get_db_session() as session:
        rank = await policy.get_user_max_rank(
            session, tenant_id, None, is_tenant_admin=super_admin,
        )
    if rank is None:
        return None
    return int(rank)


async def _kb_ranks(tenant_id: str, kb_ids: list[str]) -> dict[str, int]:
    if not kb_ids:
        return {}
    async with get_db_session() as session:
        return await policy.kb_max_level_rank(session, tenant_id, kb_ids)


def _partition_by_clearance(
    kb_ids: list[str], ranks: dict[str, int], machine_rank: Optional[int]
) -> tuple[list[str], list[str]]:
    """返回 ``(allowed, over_ranked)``；rank 0（未分级）恒放行，``None`` 表示不限。"""
    if machine_rank is None:
        return list(kb_ids), []
    allowed: list[str] = []
    over: list[str] = []
    for kb_id in kb_ids:
        if ranks.get(kb_id, 0) > machine_rank:
            over.append(kb_id)
        else:
            allowed.append(kb_id)
    return allowed, over


async def _live_kbs(
    tenant_id: str,
    service_id: str,
    key_space_id: str,
    kb_ids: list[str],
    *,
    explicit_request: bool,
) -> list[str]:
    """把授权/请求的 KB 收敛为「服务当前真实关联且在 Key 空间内」的列表。

    ``explicit_request=True``（调用方显式指定）：任一 KB 不在实时集合内 → 404，
    不能把「显式要了但已经不可用」静默变成部分结果；
    ``False``（默认范围）：静默剔除已解绑 / 迁出空间的 KB。

    返回值去重保序。
    """
    real_ids = await _service_kb_ids(tenant_id, service_id, key_space_id)
    if explicit_request:
        missing = [k for k in kb_ids if k not in real_ids]
        if missing:
            raise ResourceNotFoundError(
                message=_err("err.open_api.kb_not_found", "知识库不存在")
            )
        resolved = list(kb_ids)
    else:
        resolved = [k for k in kb_ids if k in real_ids]
    return list(dict.fromkeys(resolved))


async def _require_kb_ontology_features(
    tenant_id: str,
    kb_id: str,
    *,
    action: str,
    require_reasoning: bool = False,
) -> None:
    """本体库级闸门：读取 ``knowledge_info`` 的库级开关，关闭即 403。

    五个开放本体动作都受 ``ontology_enabled`` 约束；推理试跑额外要求
    ``reasoning_enabled``。查询失败 / 行缺失一律 fail-closed 视为关闭。
    SQL 参数全部绑定，禁止拼接。
    """
    row = None
    try:
        async with get_db_session() as session:
            row = (
                await session.execute(
                    text(
                        "SELECT ontology_enabled, reasoning_enabled "
                        "FROM knowledge_base.knowledge_info "
                        "WHERE id = :kb_id AND tenant_id = :tenant_id "
                        "AND is_deleted = 0"
                    ),
                    {"kb_id": kb_id, "tenant_id": tenant_id},
                )
            ).first()
    except Exception:  # noqa: BLE001 - 读不到开关按关闭处理，禁止放行
        logger.warning(
            "开放 API 读取本体开关失败，按关闭处理: kb=%s action=%s",
            kb_id,
            action,
            exc_info=True,
        )
        row = None

    ontology_enabled = bool(row is not None and row[0] is True)
    if not ontology_enabled:
        raise PermissionDeniedError(
            message=_err("err.open_api.scope_denied", "该开放 API Key 无权执行此操作"),
            details={"reason": "ontology_disabled", "action": action},
        )
    if require_reasoning:
        reasoning_enabled = bool(row is not None and row[1] is True)
        if not reasoning_enabled:
            raise PermissionDeniedError(
                message=_err(
                    "err.open_api.scope_denied", "该开放 API Key 无权执行此操作"
                ),
                details={"reason": "reasoning_disabled", "action": action},
            )


async def _filter_clearance(
    tenant_id: str,
    kb_ids: list[str],
    *,
    explicit_request: bool,
    super_admin: bool = False,
) -> list[str]:
    """机器身份密级过滤。

    ``explicit_request=True``：显式请求了超密级 KB → 403（真实拒绝）；
    ``False``：默认范围里的超密级 KB 静默剔除。差异由参数显式表达，调用方
    不能靠「传空列表」隐式切换语义。``super_admin=True`` 时按租户管理员最高档
    处理（不限密级）。
    """
    machine_rank = await _machine_rank(tenant_id, super_admin=super_admin)
    ranks = await _kb_ranks(tenant_id, kb_ids)
    allowed, over = _partition_by_clearance(kb_ids, ranks, machine_rank)
    if explicit_request and over:
        raise PermissionDeniedError(
            message=_err("err.open_api.scope_denied", "该开放 API Key 无权执行此操作")
        )
    return allowed


def _is_real_search_denial(exc: BaseException) -> bool:
    """是否为「真实拒绝」而非瞬时检索失败。

    权限 / 密级 / 服务可用性拒绝都以 ``JonexException`` 的 4xx 表达；这类
    异常必须上抛，不能像单库超时那样降级成「部分结果」，否则调用方会把
    403/404 误读成「有些库暂时没查到」。5xx（能力调用失败/超时/依赖不可用）
    属于瞬时失败，按降级处理。
    """
    return isinstance(exc, JonexException) and 400 <= int(exc.status_code) < 500


# ---------------------------------------------------------------------------
# 对外形状
# ---------------------------------------------------------------------------
def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value is not None else None


def _public_operation(op: OpenApiOperation) -> dict[str, Any]:
    error = None
    if op.error_code or op.error_message:
        code = op.error_code or "UPSTREAM_ERROR"
        # 只回固定文案：op.error_message 是内部排障原文，不能透给调用方。
        error = {"code": code, "message": _public_error_message(code)}
    return {
        "operation_id": op.operation_id,
        "service_id": op.service_id,
        "status": op.status,
        "progress": int(op.progress or 0),
        "result": op.result_json,
        "error": error,
        "created_at": _iso(op.created_at),
        "updated_at": _iso(op.updated_at),
        "finished_at": _iso(op.finished_at),
        "expires_at": _iso(op.expires_at),
    }


def _map_document_status(document_status: str) -> str:
    """内部文档状态 → 对外 operation 状态（对外契约的状态映射）。

    ``pending → pending``、``running → running``、``completed → succeeded``、
    ``failed → failed``、``stopped → cancelled``。文档链路里的
    ``parsing / ingesting`` 属运行中，``ready`` 属完成；``archived / deleted /
    deleting`` 视为被取消（不会再产出新结果）。
    """
    if document_status == DocStatus.PENDING.value:
        return OP_PENDING
    if document_status in (DocStatus.PARSING.value, DocStatus.INGESTING.value):
        return OP_RUNNING
    if document_status == DocStatus.READY.value:
        return OP_SUCCEEDED
    if document_status == DocStatus.FAILED.value:
        return OP_FAILED
    return OP_CANCELLED


_PROGRESS = {
    OP_PENDING: 0,
    OP_RUNNING: 50,
    OP_SUCCEEDED: 100,
    OP_FAILED: 100,
    OP_CANCELLED: 100,
}


def _items_from_references(
    references: list[dict[str, Any]],
    *,
    public_base_url: Optional[str] = None,
) -> list[dict[str, Any]]:
    """引用（按文档聚合）→ 对外 items（按命中位置展开）。

    出口收口规则（剥离原文直链、``location`` 白名单、平台短链绝对化）在
    ``open_api_projection`` 模块；本函数只负责接线。
    """
    return project_open_api_items(references, public_base_url=public_base_url)


def _require_staging_key(value: Any, tenant_id: str) -> str:
    """校验暂存对象键的来源，只接受两种前缀。

    - ``{prefix}/staging/``：multipart 入口，网关不知道租户，用全局暂存前缀
    - ``{prefix}/kb/{本租户}/_staging/``：预签名入口，租户内暂存（STS 临时密钥
      的 policy 只覆盖租户前缀，写不到全局暂存区）

    能力层随后会把对象复制到规范键位，若不限定前缀，调用方就能借 ``storage_key``
    让平台去「复制」任意已有对象（跨租户越权读取的变体）。前缀校验是这条链路唯一
    可用的来源证明，因此租户内前缀还要逐字比对租户段。
    """
    if not isinstance(value, str) or not value:
        raise InvalidParameterError(
            message=_err("err.open_api.content_required", "缺少暂存文件 staging_key")
        )
    prefix = os.getenv("COS_KEY_PREFIX", "jonex").strip("/")
    global_prefix = f"{prefix}/staging/"
    tenant_prefix = f"{prefix}/kb/{tenant_id}/_staging/"
    if ".." in value:
        raise InvalidParameterError(
            message=_err("err.open_api.invalid_staging_key", "staging_key 不合法")
        )
    if value.startswith(global_prefix) or value.startswith(tenant_prefix):
        return value
    raise InvalidParameterError(
        message=_err("err.open_api.invalid_staging_key", "staging_key 不合法")
    )


def _validate_file_name(value: Any) -> str:
    """校验并归一化 ``file_name``（文档写入两条入口共用）。

    空值文案沿用已有的「缺少三个字段」聚合文案，避免同一缺失在两条入口
    给出不同错误码；超长单独报 400。
    """
    file_name = str(value or "").strip()
    if not file_name:
        raise InvalidParameterError(
            message=_err(
                "err.open_api.submit_args",
                "缺少 service_id、knowledge_base_id 或 file_name",
            )
        )
    if len(file_name) > 512:
        raise InvalidParameterError(
            message=_err("err.open_api.file_name_too_long", "file_name 超过 512 字符")
        )
    return file_name


def _validate_mime_type(value: Any) -> Optional[str]:
    """校验并归一化 ``mime_type``；空值返回 ``None``，超长报 400。"""
    mime_type = str(value or "").strip() or None
    if mime_type and len(mime_type) > 128:
        raise InvalidParameterError(
            message=_err("err.open_api.mime_type_too_long", "mime_type 超过 128 字符")
        )
    return mime_type


def _validate_idempotency_key(value: Any) -> Optional[str]:
    """校验并归一化 ``Idempotency-Key``；空值返回 ``None``，超长报 400。"""
    idempotency_key = str(value or "").strip() or None
    if idempotency_key and len(idempotency_key) > 128:
        raise InvalidParameterError(
            message=_err(
                "err.open_api.idempotency_key_too_long", "Idempotency-Key 超过 128 字符"
            )
        )
    return idempotency_key


def _validate_content_sha256(value: Any) -> str:
    """校验 ``content_sha256``：必须是 64 位小写十六进制摘要。"""
    content_sha256 = str(value or "").strip().lower()
    if len(content_sha256) != 64 or any(
        c not in "0123456789abcdef" for c in content_sha256
    ):
        raise InvalidParameterError(
            message=_err("err.open_api.content_hash_required", "缺少 content_sha256")
        )
    return content_sha256


def _request_hash(
    *,
    action: str = LEGACY_ACTION,
    target_type: str = "knowledge_base",
    target_id: str = "",
    service_id: str,
    kb_id: str,
    file_name: str,
    mime_type: Optional[str],
    content_sha256: str,
) -> str:
    """幂等请求指纹：纳入动作、目标与规范化业务载荷。

    不同 action / 目标即使业务载荷完全相同也必须得到不同哈希，防止跨动作重放。
    """
    payload = {
        "action": action,
        "target_type": target_type,
        "target_id": target_id,
        "service_id": service_id,
        "knowledge_base_id": kb_id,
        "file_name": file_name,
        "mime_type": mime_type or "",
        "content_sha256": content_sha256,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _legacy_request_hash(
    *, service_id: str, kb_id: str, file_name: str,
    mime_type: Optional[str], content_sha256: str,
) -> str:
    """扩展前的旧哈希算法：仅用于升级窗口内旧 operation 行的幂等重放兼容。"""
    payload = {
        "service_id": service_id,
        "knowledge_base_id": kb_id,
        "file_name": file_name,
        "mime_type": mime_type or "",
        "content_sha256": content_sha256,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _operation_request_hash(
    *,
    action: str,
    target_type: str,
    target_id: str,
    payload: dict[str, Any],
) -> str:
    """通用异步 operation 的幂等请求指纹（纳入动作、目标与规范化载荷）。"""
    canonical = {
        "action": action,
        "target_type": target_type,
        "target_id": target_id,
        "payload": payload,
    }
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _clamp_int(value: Any, *, default: int, low: int, high: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, parsed))


def _cursor_encode(value: str) -> str:
    return base64.urlsafe_b64encode(value.encode()).decode().rstrip("=")


def _cursor_decode(value: str) -> str:
    try:
        padded = value + "=" * (-len(value) % 4)
        return base64.urlsafe_b64decode(padded.encode()).decode()
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise InvalidParameterError(
            message=_err("err.open_api.invalid_cursor", "cursor 无效")
        )


# ---------------------------------------------------------------------------
# 运行时动作
# ---------------------------------------------------------------------------
def _empty_search_payload(
    service_id: str, query: str, with_answer: bool
) -> dict[str, Any]:
    """空结果载荷（无授权库 / 全部被密级剔除）。

    ``answer`` 与主路径同口径：只在请求生成答案（``with_answer=true``）时出现，
    值为空串；否则字段整体不出现，便利外部按「存在与否」断言。
    """
    payload: dict[str, Any] = {
        "service_id": service_id,
        "query": query,
        "items": [],
        "total": 0,
        "kb_count": 0,
    }
    if with_answer:
        payload["answer"] = ""
    return payload


class OpenApiService:
    """开放 API 运行时动作。"""

    async def search(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        tenant_id = require_tenant(request.tenant_id)
        context = _require_context(request)
        grants = _grants(context)
        _require_action_permission(grants, "open_api_search")
        service_id = str(data.get("service_id") or "").strip()
        query = str(data.get("query") or "").strip()
        if not service_id or not query:
            raise InvalidParameterError(
                message=_err("err.open_api.search_args", "缺少 service_id 或 query")
            )
        if len(query) > 2000:
            raise InvalidParameterError(
                message=_err("err.open_api.query_too_long", "query 超过 2000 字符")
            )
        key_space_id = await _key_space_for_request(
            tenant_id, context, service_id=service_id,
            requested_space_id=data.get("space_id"),
        )
        # 开放 API 不提供流式检索；请求体出现 stream 字段即明确拒绝，
        # 不静默忽略（避免调用方误认为流式已生效）。
        if "stream" in data:
            raise InvalidParameterError(
                message=_err(
                    "err.open_api.stream_not_supported",
                    "开放 API 不支持流式返回，请移除 stream 参数",
                ),
                details={"field": "stream", "reason": "stream_not_supported"},
            )

        if _uses_live_grants(grants):
            # 两层模型：检索问答按领域服务节点统一开关；服务开启后覆盖该服务
            # 当前绑定且仍在 Key 空间内的全部知识库（再由密级过滤）。
            _require_resource_service_member(
                grants, service_id, action="open_api_search"
            )
            _resource_require(
                grants,
                f"service:{service_id}",
                "knowledge.search_qa",
                action="open_api_search",
            )
        else:
            _authorize_grants(grants, service_id, level="call")
        service_space_id = await _assert_service_available(tenant_id, service_id)
        _assert_key_space_matches(service_space_id, key_space_id)

        top_k = _clamp_int(data.get("top_k"), default=10, low=1, high=50)
        with_answer = data.get("with_answer") is True

        kb_ids = await self._resolve_search_kb_ids(
            tenant_id, grants, service_id, key_space_id, data,
        )
        if not kb_ids:
            return _empty_search_payload(service_id, query, with_answer)

        successes, degraded = await self._fan_out_search(
            tenant_id, service_id, kb_ids, query, top_k,
        )
        if not successes:
            raise ServiceUnavailableError(
                message=_err("err.open_api.search_all_failed", "检索服务暂时不可用")
            )
        return self._build_search_payload(
            service_id=service_id,
            query=query,
            kb_ids=kb_ids,
            successes=successes,
            top_k=top_k,
            with_answer=with_answer,
            public_base_url=resolve_open_api_base_url(),
            degraded=degraded,
        )

    async def _resolve_search_kb_ids(
        self,
        tenant_id: str,
        grants: dict[str, Any],
        service_id: str,
        key_space_id: str,
        data: dict[str, Any],
    ) -> list[str]:
        """授权 → 实时关联 → 密级三层收敛，返回本次可检索的 KB 列表。

        显式 ``knowledge_base_ids`` 与默认授权范围走同一段收敛，只在
        ``explicit_request`` 上分叉：显式请求任何一层不通过都直接报错，
        默认范围则静默剔除。
        """
        if _uses_live_grants(grants):
            granted = sorted(
                await _service_kb_ids(tenant_id, service_id, key_space_id)
            )
        else:
            granted = _granted_kb_ids(grants, service_id)
        explicit = data.get("knowledge_base_ids")
        if explicit is not None and not isinstance(explicit, list):
            raise InvalidParameterError(
                message=_err(
                    "err.open_api.kb_ids_not_array", "knowledge_base_ids 必须是数组"
                )
            )
        explicit_request = bool(explicit)
        if explicit_request:
            kb_ids = [str(k).strip() for k in explicit if str(k).strip()]
            granted_set = set(granted)
            missing_grant = [k for k in kb_ids if k not in granted_set]
            if missing_grant:
                raise ResourceNotFoundError(
                    message=_err("err.open_api.kb_not_found", "知识库不存在")
                )
        else:
            kb_ids = list(granted)

        kb_ids = await _live_kbs(
            tenant_id, service_id, key_space_id, kb_ids,
            explicit_request=explicit_request,
        )
        if not kb_ids:
            # 没有可检索的库就不必再查密级（与原实现「先判空再取 rank」一致）。
            return []
        return await _filter_clearance(
            tenant_id,
            kb_ids,
            explicit_request=explicit_request,
            super_admin=_is_super_admin(grants),
        )

    async def _search_kb(
        self,
        search: Any,
        tenant_id: str,
        service_id: str,
        kb_id: str,
        query: str,
        top_k: int,
    ) -> Optional[dict[str, Any]]:
        """单库检索：只吞瞬时失败，真实拒绝（权限/密级/可用性等 4xx）上抛。"""
        try:
            result = await search.search(
                tenant_id,
                "open_api",
                {
                    "knowledge_base_id": kb_id,
                    "query": query,
                    "mode": "hybrid",
                    "top_k": top_k,
                    "save_history": False,
                },
            )
        except Exception as exc:  # noqa: BLE001 - 先分类，再决定降级还是上抛
            if _is_real_search_denial(exc):
                raise
            logger.warning(
                "开放 API 检索：KB %s 瞬时失败（service=%s）: %s",
                kb_id, service_id, exc,
            )
            return None

        # jonex_wiki 引擎故障会被 search_jonex_wiki 收敛为正常 dict；
        # 用 SearchService 的语义判断识别，避免把失败计为成功。
        from .search_service import jonex_wiki_engine_failed_kb_ids

        if kb_id in jonex_wiki_engine_failed_kb_ids(result):
            logger.warning(
                "开放 API 检索：KB %s jonex_wiki 引擎不可用（service=%s），按失败计入",
                kb_id, service_id,
            )
            return None
        return result

    async def _fan_out_search(
        self,
        tenant_id: str,
        service_id: str,
        kb_ids: list[str],
        query: str,
        top_k: int,
    ) -> tuple[list[dict[str, Any]], bool]:
        """并发扇出各 KB，返回 ``(成功结果, 是否降级)``。

        ``_search_kb`` 只把瞬时失败收敛成 ``None``；真实拒绝会以异常形式留在
        gather 结果里。这里**先上抛真实拒绝**，再统计降级，避免 403/404 被
        包装成「部分结果」。
        """
        from .search_service import SearchService

        search = SearchService()
        results = await _gather([
            self._search_kb(search, tenant_id, service_id, kb_id, query, top_k)
            for kb_id in kb_ids
        ])
        for result in results:
            if isinstance(result, BaseException) and _is_real_search_denial(result):
                raise result
        successes = [r for r in results if isinstance(r, dict)]
        return successes, len(successes) < len(kb_ids)

    def _build_search_payload(
        self,
        *,
        service_id: str,
        query: str,
        kb_ids: list[str],
        successes: list[dict[str, Any]],
        top_k: int,
        with_answer: bool,
        public_base_url: Optional[str],
        degraded: bool,
    ) -> dict[str, Any]:
        """合并成功结果并投影为对外载荷（排序 / answer 过滤口径保持原样）。"""
        from .search_service import SearchService

        references = SearchService._merge_references(
            *[r.get("references") or [] for r in successes]
        )
        items = _items_from_references(
            references, public_base_url=public_base_url,
        )[:top_k]
        payload: dict[str, Any] = {
            "service_id": service_id,
            "query": query,
            "items": items,
            "total": len(items),
            "kb_count": len(kb_ids),
        }
        if degraded:
            payload["degraded"] = True
            # 稳定原因码：只说明「部分库失败」，不回显内部异常文本。
            payload["degraded_reason"] = _DEGRADED_REASON_PARTIAL
        if with_answer:
            # 检索服务无命中时会返回内部兜底串（``[no-context]`` 或 OpenKB
            # 中文兜底文案），不能原样透给外部调用方；统一复用
            # ``is_openkb_effective_answer`` 判据，过滤后无答案就是空串。
            answers = [
                str(answer)
                for answer in (r.get("answer") for r in successes)
                if answer and not _is_internal_fallback_answer(str(answer))
            ]
            payload["answer"] = "\n\n".join(answers)
        return payload

    async def _require_document_write_scope(
        self,
        request: CapabilityRequest,
        data: dict[str, Any],
        *,
        action: str = "open_api_submit_document",
    ) -> tuple[str, str, str, str, str]:
        """文档写入两条入口（multipart 提交 / 申请预签名）共用的授权与资源校验。

        返回 ``(tenant_id, key_id, service_id, kb_id, file_name)`` 五元组。
        授权口径刻意逐字一致：申请上传地址也要求「服务 call 授权 + 该 KB 写入
        授权」，否则调用方能骗到一张写别家 KB 的 URL。``file_name`` 的格式校验
        由 :func:`_validate_file_name` 承担（两条入口共用同一套规则）。
        """
        tenant_id = require_tenant(request.tenant_id)
        context = _require_context(request)
        grants = _grants(context)
        _require_action_permission(grants, action)
        key_id = str(context["open_api_key_id"])
        service_id = str(data.get("service_id") or "").strip()
        kb_id = str(data.get("knowledge_base_id") or "").strip()
        file_name = _validate_file_name(data.get("file_name"))
        if not service_id or not kb_id:
            raise InvalidParameterError(
                message=_err(
                    "err.open_api.submit_args",
                    "缺少 service_id、knowledge_base_id 或 file_name",
                )
            )
        key_space_id = await _key_space_for_request(
            tenant_id, context, service_id=service_id,
            requested_space_id=data.get("space_id"),
        )

        if _uses_live_grants(grants):
            _require_resource_service_member(
                grants, service_id, action=action
            )
            _resource_require(
                grants,
                f"knowledge_base:{kb_id}",
                "document.write",
                action=action,
            )
        else:
            _authorize_grants(
                grants, service_id, level="call", kb_id=kb_id, write=True,
            )
        service_space_id = await _assert_service_available(tenant_id, service_id)
        _assert_key_space_matches(service_space_id, key_space_id)

        # 显式写入单个 KB：实时不可用/已解绑 → 404，不能静默跳过。
        await _live_kbs(
            tenant_id, service_id, key_space_id, [kb_id],
            explicit_request=True,
        )
        kbs = await _load_kbs(tenant_id, [kb_id], key_space_id)
        if kb_id not in kbs:
            raise ResourceNotFoundError(
                message=_err("err.open_api.kb_not_found", "知识库不存在")
            )
        # 显式请求的 KB 超密级 → 403（不是默认范围的静默剔除）。
        await _filter_clearance(
            tenant_id,
            [kb_id],
            explicit_request=True,
            super_admin=_is_super_admin(grants),
        )
        return tenant_id, key_id, service_id, kb_id, file_name

    async def request_upload(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        """申请预签名上传地址：字节由调用方直接写对象存储，不过网关。

        key 落暂存前缀（不含租户信息），确认时再由 :meth:`submit_document`
        复制到规范键位 —— 与 multipart 入口共用同一条转正链路。
        """
        tenant_id, _key_id, _service_id, _kb_id, file_name = (
            await self._require_document_write_scope(
                request, data, action="open_api_request_upload"
            )
        )
        raw_size = data.get("file_size")
        try:
            file_size = int(raw_size)
        except (TypeError, ValueError):
            raise InvalidParameterError(
                message=_err("err.open_api.file_size_required", "缺少合法的 file_size")
            )
        if file_size <= 0:
            raise InvalidParameterError(
                message=_err("err.open_api.file_size_required", "file_size 必须大于 0")
            )
        if file_size > _MAX_PRESIGNED_BYTES:
            raise OpenApiPayloadTooLargeError(
                message=_err(
                    "err.open_api.payload_too_large", "文件超过开放接口大小上限"
                )
            )
        mime_type = _validate_mime_type(data.get("mime_type"))

        upload_id = uuid4().hex
        # 租户内暂存：STS 临时密钥的 policy 只覆盖 {prefix}/kb/{tenant}/*，
        # 写到全局 staging/ 会被 COS 403。
        staging_key = build_staging_key(upload_id, file_name, tenant_id)
        # 把 Content-Length 纳入签名：客户端必须上传这个精确字节数，签名 URL 因此
        # 不能被拿去传一个任意大的文件（local 后端返回空串，由网关转成明确报错）。
        upload_url = await get_object_storage().presigned_put_url(
            staging_key,
            tenant_id=tenant_id,
            expires=_PRESIGN_EXPIRES_SECONDS,
            content_length=file_size,
        )
        headers = {"Content-Length": str(file_size)}
        if mime_type:
            headers["Content-Type"] = mime_type
        return {
            "upload_id": upload_id,
            "storage_key": staging_key,
            "upload_url": upload_url,
            "expires_in": _PRESIGN_EXPIRES_SECONDS,
            "headers": headers,
            "file_size": file_size,
        }

    async def submit_document(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        tenant_id, key_id, service_id, kb_id, file_name = (
            await self._require_document_write_scope(
                request, data, action="open_api_submit_document"
            )
        )

        staging_key = _require_staging_key(data.get("staging_key"), tenant_id)
        mime_type = _validate_mime_type(data.get("mime_type"))
        idempotency_key = _validate_idempotency_key(data.get("idempotency_key"))
        content_sha256 = _validate_content_sha256(data.get("content_sha256"))
        action = LEGACY_ACTION
        required_permission = LEGACY_REQUIRED_PERMISSION
        target_type = "knowledge_base"
        target_id = kb_id
        key_space_id = await _key_space_for_request(
            tenant_id, _require_context(request), service_id=service_id,
            requested_space_id=data.get("space_id"),
        )
        req_hash = _request_hash(
            action=action,
            target_type=target_type,
            target_id=target_id,
            service_id=service_id,
            kb_id=kb_id,
            file_name=file_name,
            mime_type=mime_type,
            content_sha256=content_sha256,
        )
        legacy_req_hash = _legacy_request_hash(
            service_id=service_id,
            kb_id=kb_id,
            file_name=file_name,
            mime_type=mime_type,
            content_sha256=content_sha256,
        )

        if idempotency_key:
            existing = await self._resolve_idempotent(
                tenant_id,
                key_id,
                idempotency_key,
                req_hash,
                action=action,
                target_type=target_type,
                target_id=target_id,
                legacy_req_hash=legacy_req_hash,
            )
            if existing is not None:
                # 重放不落库，但网关这次仍然写了一份新的暂存对象：必须顺手删掉，
                # 否则每次重放都留一个孤儿等生命周期规则兜底。
                await discard_staging(
                    staging_key, storage=get_object_storage(),
                )
                return _public_operation(existing)

        op_id = uuid4().hex
        expires_at = datetime.now(timezone.utc) + timedelta(days=OPERATION_TTL_DAYS)
        pending_fields = dict(
            operation_id=op_id,
            tenant_id=tenant_id,
            service_id=service_id,
            key_id=key_id,
            idempotency_key=idempotency_key,
            request_hash=req_hash,
            action=action,
            required_permission=required_permission,
            target_type=target_type,
            target_id=target_id,
            space_id=key_space_id,
            expires_at=expires_at,
        )
        # try 必须包住建行调用：IntegrityError 之后事务已失效，若在上下文
        # 内部吞掉异常，退出时 commit 会再抛 PendingRollbackError。
        try:
            await self._create_pending_operation(**pending_fields)
        except IntegrityError:
            # 并发下同键同载荷：唯一索引兜底，回读已存在的那条。
            existing = await self._resolve_idempotent(
                tenant_id,
                key_id,
                idempotency_key or "",
                req_hash,
                action=action,
                target_type=target_type,
                target_id=target_id,
                legacy_req_hash=legacy_req_hash,
            )
            if existing is not None:
                await discard_staging(
                    staging_key, storage=get_object_storage(),
                )
                return _public_operation(existing)
            # 只可能是「过期键刚被释放」：再试一次；仍冲突就按并发重复拒掉。
            try:
                await self._create_pending_operation(**pending_fields)
            except IntegrityError:
                raise ResourceConflictError(
                    message=_err(
                        "err.open_api.idempotency_conflict",
                        "同一 Idempotency-Key 已用于不同的请求载荷",
                    )
                )

        doc_id = uuid4().hex
        storage_backend = (
            os.getenv("OBJECT_STORAGE_BACKEND", "local") or "local"
        ).strip().lower()
        storage_key = build_object_key(tenant_id, kb_id, doc_id, file_name)
        copied = False

        try:
            storage = get_object_storage()
            # 先按存储元数据复核真实字节数：网关的声明不可全信，且此时还没复制，
            # 超限可直接拒掉，不会留下规范键位上的大对象。
            file_size = await storage.head_object_size(staging_key)
            if file_size is None:
                raise ServiceUnavailableError(
                    message=_err(
                        "err.open_api.staging_missing", "暂存文件不存在或已被清理"
                    )
                )
            # 暂存对象可能来自 multipart（网关已按 50 MiB 挡过）或预签名直传，
            # 这里按两者中更宽的那个兜底，真正的上限判定各自入口已做过。
            if file_size > _MAX_PRESIGNED_BYTES:
                raise OpenApiPayloadTooLargeError(
                    message=_err(
                        "err.open_api.payload_too_large", "文件超过开放接口大小上限"
                    )
                )
            # 暂存 → 规范键位：对象存储内部复制，字节不经本进程搬运。
            await storage.copy_object(staging_key, storage_key)
            copied = True
            await storage.delete(staging_key)
            from .document_service import DocumentService

            doc = await DocumentService().upload_document(
                tenant_id,
                {
                    "knowledge_base_id": kb_id,
                    "doc_id": doc_id,
                    "file_name": file_name,
                    "file_size": file_size,
                    "mime_type": mime_type,
                    "storage_key": storage_key,
                    "storage_backend": storage_backend,
                    "file_path": storage_key,
                },
                user_id=None,
                username="open_api",
                ip=request.ip,
            )
        except Exception as exc:  # noqa: BLE001 - 失败要落 operation 再上抛
            logger.exception("开放 API 提交文档失败: op=%s doc=%s", op_id, doc_id)
            if not copied:
                # 还没复制就失败：暂存对象没人会再碰，当场清掉。
                await discard_staging(
                    staging_key, storage=get_object_storage(),
                )
            # 失败原因只落库供排障；对外文案由 _public_error_message 按错误码生成。
            # 业务错误走统一映射表，不在这里粗分类：硬编码 INVALID_ARGUMENT 会让
            # 同一次失败在同步响应（原样上抛，按码表得 DUPLICATE_REQUEST/409）与
            # operation 记录里出现两种说法。
            if isinstance(exc, JonexException) and 400 <= exc.status_code < 500:
                error_code = map_internal_code(
                    exc.code, http_status=exc.status_code
                )[0]
            else:
                error_code = "UPSTREAM_ERROR"
            await self._mark_operation(
                op_id,
                status=OP_FAILED,
                progress=100,
                error_code=error_code,
                error_message=str(exc)[:2000],
                finished=True,
            )
            # 失败在 24h 幂等窗口内固定：同键重放返回这条 failed，不自动重试；
            # 调用方必须换一个新的 Idempotency-Key 才能发起新的提交。
            if isinstance(exc, JonexException):
                # 业务异常自带 4xx/5xx 语义，原样上抛由能力层映射。
                raise
            # 存储 / 数据库 / 网络等未知故障属于瞬时失败，对外统一 503。
            raise ServiceUnavailableError(
                message=_err(
                    "err.open_api.submit_unavailable", "文档提交暂时失败，请稍后重试"
                ),
                cause=exc,
            )

        status = _map_document_status(str(doc.get("status") or ""))
        result = {
            "document_id": doc.get("id") or doc_id,
            "file_name": doc.get("file_name") or file_name,
            "status": doc.get("status"),
        }
        await self._mark_operation(
            op_id,
            status=status,
            progress=_PROGRESS.get(status, 0),
            result_json=result if status != OP_PENDING else None,
            internal_task_id=doc.get("rag_task_id") or doc.get("id") or doc_id,
            document_id=doc.get("id") or doc_id,
            finished=status in _TERMINAL_STATUSES,
        )
        async with get_db_session() as session:
            op = await OpenApiOperationRepository(session).get(op_id, tenant_id)
        if op is None:  # pragma: no cover - 同事务刚写入，正常不会发生
            raise ServiceUnavailableError(
                message=_err("err.open_api.operation_not_found", "任务不存在")
            )
        return _public_operation(op)

    async def get_operation(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        tenant_id = require_tenant(request.tenant_id)
        context = _require_context(request)
        grants = _grants(context)
        key_id = str(context["open_api_key_id"])
        operation_id = str(data.get("operation_id") or "").strip()
        if not operation_id:
            raise InvalidParameterError(
                message=_err("err.open_api.operation_args", "缺少 operation_id")
            )

        # 判定顺序固定（决策 5）：归属/过期 404 → 记录 required_permission 403 →
        # 目标资源实时授权；不再按服务档位粗判，也不在查询时判服务可用性。
        async with get_db_session() as session:
            op = await OpenApiOperationRepository(session).get(
                operation_id, tenant_id,
            )
        if op is None or op.key_id != key_id:
            # 跨租户 / 别人的 operation / 不存在，统一 404，不泄露存在性。
            raise ResourceNotFoundError(
                message=_err("err.open_api.operation_not_found", "任务不存在")
            )
        key_space_id = await _key_space_for_request(
            tenant_id, context,
            service_id=getattr(op, "service_id", None),
            requested_space_id=getattr(op, "space_id", None),
        )
        now = datetime.now(timezone.utc)
        expires = op.expires_at
        if expires is not None:
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
            if expires < now:
                raise ResourceNotFoundError(
                    message=_err("err.open_api.operation_not_found", "任务不存在")
                )

        required_permission = (
            getattr(op, "required_permission", None) or LEGACY_REQUIRED_PERMISSION
        )
        _require_permission_code(
            grants, required_permission, action="open_api_get_operation"
        )
        await self._authorize_operation_target(
            tenant_id,
            op,
            grants,
            key_space_id=key_space_id,
            action="open_api_get_operation",
            required_permission=required_permission,
        )

        op_action = getattr(op, "action", None) or LEGACY_ACTION
        if op.status not in _TERMINAL_STATUSES and op_action == "open_api_compile_knowledge":
            await self._refresh_compile_job(op)
            async with get_db_session() as session:
                refreshed = await OpenApiOperationRepository(session).get(
                    operation_id, tenant_id,
                )
            if refreshed is not None:
                op = refreshed
        elif (
            op.status not in _TERMINAL_STATUSES
            and op_action in _TASK_OPERATION_ACTIONS
        ):
            await self._refresh_task_operation(op)
            async with get_db_session() as session:
                refreshed = await OpenApiOperationRepository(session).get(
                    operation_id, tenant_id,
                )
            if refreshed is not None:
                op = refreshed
        elif (
            op.status not in _TERMINAL_STATUSES
            and op.document_id
            and op_action in _DOCUMENT_OPERATION_ACTIONS
        ):
            await self._refresh_from_document(op)
            async with get_db_session() as session:
                refreshed = await OpenApiOperationRepository(session).get(
                    operation_id, tenant_id,
                )
            if refreshed is not None:
                op = refreshed
        return _public_operation(op)

    async def _authorize_operation_target(
        self,
        tenant_id: str,
        op: OpenApiOperation,
        grants: dict[str, Any],
        *,
        key_space_id: str,
        action: str,
        required_permission: str,
    ) -> None:
        """按 operation 记录的目标做实时授权（空间一致、服务-KB 绑定、锚点权限）。

        存量行（无 ``target_type``）保持按服务维度的旧校验；新行不再做服务档位
        粗判。这里只取空间，不判服务可用性 —— 在途任务查询不因服务停用而 503。
        """
        service_id = getattr(op, "service_id", None)
        op_space_id = getattr(op, "space_id", None)
        if op_space_id:
            _assert_key_space_matches(op_space_id, key_space_id)

        resource_model = _is_resource_model(grants)
        full_grant = _is_super_admin(grants)
        target_type = getattr(op, "target_type", None)
        target_id = getattr(op, "target_id", None)
        if not target_type:
            if service_id:
                if full_grant:
                    pass
                elif resource_model:
                    if not _resource_service_member(grants, service_id) or not (
                        _resource_service_has_write(grants, service_id)
                    ):
                        raise ResourceNotFoundError(
                            message=_err("err.open_api.operation_not_found", "任务不存在")
                        )
                elif _service_level(grants, service_id) is None:
                    raise ResourceNotFoundError(
                        message=_err("err.open_api.operation_not_found", "任务不存在")
                    )
                _assert_key_space_matches(
                    await _service_space_id(tenant_id, service_id), key_space_id
                )
            return

        if service_id:
            if full_grant:
                pass
            elif resource_model:
                if not _resource_service_member(grants, service_id):
                    raise ResourceNotFoundError(
                        message=_err("err.open_api.operation_not_found", "任务不存在")
                    )
            elif _service_level(grants, service_id) is None:
                raise ResourceNotFoundError(
                    message=_err("err.open_api.operation_not_found", "任务不存在")
                )
            _assert_key_space_matches(
                await _service_space_id(tenant_id, service_id), key_space_id
            )

        if target_type == "knowledge_base":
            if not target_id:
                raise ResourceNotFoundError(
                    message=_err("err.open_api.kb_not_found", "知识库不存在")
                )
            if service_id and not full_grant and not resource_model:
                _require_kb_grant(
                    grants,
                    service_id,
                    target_id,
                    write=required_permission == LEGACY_REQUIRED_PERMISSION,
                )
            if resource_model and not full_grant:
                _resource_require(
                    grants,
                    f"knowledge_base:{target_id}",
                    required_permission,
                    action=action,
                )
            if service_id:
                await _live_kbs(
                    tenant_id,
                    service_id,
                    key_space_id,
                    [target_id],
                    explicit_request=True,
                )
            return

        if target_type == "document":
            if not target_id:
                raise ResourceNotFoundError(
                    message=_err("err.open_api.document_not_found", "知识文档不存在")
                )
            async with get_db_session() as session:
                docs = await KnowledgeDocumentRepository(session).get_by_ids(
                    [target_id], tenant_id,
                )
            doc = docs[0] if docs else None
            if doc is None or not doc.knowledge_base_id:
                raise ResourceNotFoundError(
                    message=_err("err.open_api.document_not_found", "知识文档不存在")
                )
            kb_id = doc.knowledge_base_id
            if service_id and not full_grant and not resource_model:
                _require_kb_grant(
                    grants,
                    service_id,
                    kb_id,
                    write=required_permission == LEGACY_REQUIRED_PERMISSION,
                )
            if resource_model and not full_grant:
                _resource_require(
                    grants,
                    f"knowledge_base:{kb_id}",
                    required_permission,
                    action=action,
                )
            if service_id:
                await _live_kbs(
                    tenant_id,
                    service_id,
                    key_space_id,
                    [kb_id],
                    explicit_request=True,
                )
            return

        if target_type == "data_source":
            if not target_id:
                raise ResourceNotFoundError(
                    message=_err("err.open_api.resource_not_found", "资源不存在")
                )
            from .data_source_service import DataSourceService

            source = await DataSourceService().get_source(tenant_id, target_id)
            kb_id = str((source or {}).get("knowledge_base_id") or "")
            if not kb_id:
                raise ResourceNotFoundError(
                    message=_err("err.open_api.resource_not_found", "资源不存在")
                )
            if service_id and not full_grant and not resource_model:
                _require_kb_grant(grants, service_id, kb_id)
            if resource_model and not full_grant:
                _resource_require(
                    grants,
                    f"knowledge_base:{kb_id}",
                    required_permission,
                    action=action,
                )
            if service_id:
                await _live_kbs(
                    tenant_id,
                    service_id,
                    key_space_id,
                    [kb_id],
                    explicit_request=True,
                )
            return

        if target_type == "service":
            if not target_id:
                raise ResourceNotFoundError(
                    message=_err("err.open_api.service_not_found", "领域服务不存在")
                )
            if resource_model:
                if not _resource_service_member(grants, target_id):
                    raise ResourceNotFoundError(
                        message=_err("err.open_api.service_not_found", "领域服务不存在")
                    )
                _resource_require(
                    grants,
                    f"service:{target_id}",
                    required_permission,
                    action=action,
                )
            else:
                _require_service_grant(grants, target_id, level="view")
            _assert_key_space_matches(
                await _service_space_id(tenant_id, target_id), key_space_id
            )
            return

        if target_type == "task":
            if not target_id:
                raise ResourceNotFoundError(
                    message=_err("err.open_api.operation_not_found", "任务不存在")
                )
            async with get_db_session() as session:
                result = await session.execute(
                    text(
                        "SELECT id, space_id, open_api_key_id, is_deleted "
                        "FROM task_center.tasks WHERE id = :task_id "
                        "AND tenant_id = :tenant_id LIMIT 1"
                    ),
                    {"task_id": target_id, "tenant_id": tenant_id},
                )
                task_row = result.mappings().first()
            if (
                task_row is None
                or task_row.get("is_deleted")
                or task_row.get("open_api_key_id") != op.key_id
            ):
                raise ResourceNotFoundError(
                    message=_err("err.open_api.operation_not_found", "任务不存在")
                )
            _assert_key_space_matches(task_row.get("space_id"), key_space_id)
            return

        # 其它目标类型：required_permission 与空间归属已校验，资源级锚点由后续
        # 动作批次按各自 target 类型补齐。

    async def _require_kb_action_scope(
        self,
        request: CapabilityRequest,
        data: dict[str, Any],
        *,
        action: str,
        permission: str,
        write: bool = False,
        resource_anchor: str = "knowledge_base",
    ) -> tuple[str, str, str, str, str, dict[str, Any]]:
        """知识库/服务锚定动作共用的授权与实时资源校验。

        返回 ``(tenant_id, key_id, service_id, kb_id, key_space_id, grants)``。
        统一链路：动作权限 →（resource 模型）服务成员 + 锚点节点权限 /
        （legacy 模型）服务与 KB 授权 → 服务可用/空间一致/实时绑定/密级。

        ``resource_anchor="service"`` 用于智能问数：权限落在领域服务节点，
        目标知识库仍须属于该服务实时绑定。``write=True`` 仅影响 legacy 模型
        KB 授权 ``can_write`` 校验。
        """
        tenant_id = require_tenant(request.tenant_id)
        context = _require_context(request)
        grants = _grants(context)
        _require_action_permission(grants, action)
        key_id = str(context["open_api_key_id"])
        service_id = str(data.get("service_id") or "").strip()
        kb_id = str(data.get("knowledge_base_id") or "").strip()
        if not service_id or not kb_id:
            raise InvalidParameterError(
                message=_err(
                    "err.open_api.kb_args",
                    "缺少 service_id 或 knowledge_base_id",
                )
            )
        key_space_id = await _key_space_for_request(
            tenant_id, context, service_id=service_id,
            requested_space_id=data.get("space_id"),
        )

        if _uses_live_grants(grants):
            _require_resource_service_member(grants, service_id, action=action)
            anchor = "service" if resource_anchor == "service" else "knowledge_base"
            resource_key = (
                f"service:{service_id}"
                if anchor == "service"
                else f"knowledge_base:{kb_id}"
            )
            _resource_require(
                grants,
                resource_key,
                permission,
                action=action,
            )
        elif write:
            _authorize_grants(
                grants, service_id, level="call", kb_id=kb_id, write=True,
            )
        else:
            _authorize_grants(grants, service_id, level="call", kb_id=kb_id)
        service_space_id = await _assert_service_available(tenant_id, service_id)
        _assert_key_space_matches(service_space_id, key_space_id)

        await _live_kbs(
            tenant_id, service_id, key_space_id, [kb_id],
            explicit_request=True,
        )
        kbs = await _load_kbs(tenant_id, [kb_id], key_space_id)
        if kb_id not in kbs:
            raise ResourceNotFoundError(
                message=_err("err.open_api.kb_not_found", "知识库不存在")
            )
        await _filter_clearance(
            tenant_id,
            [kb_id],
            explicit_request=True,
            super_admin=_is_super_admin(grants),
        )
        return tenant_id, key_id, service_id, kb_id, key_space_id, grants

    async def _require_kb_only_action_scope(
        self,
        request: CapabilityRequest,
        data: dict[str, Any],
        *,
        action: str,
        permission: str,
    ) -> tuple[str, str, str, str, dict[str, Any]]:
        """空间作用域新能力面（不要求服务绑定）共用的授权与资源校验。

        返回 ``(tenant_id, key_id, space_id, kb_id, grants)``。
        路径 ``space_id`` 必填并先过格式白名单；普通 Key 必须与绑定空间一致，
        超管 Key 可访问本租户任意可用空间；知识库须实时属于该空间且通过密级。
        """
        tenant_id = require_tenant(request.tenant_id)
        context = _require_context(request)
        grants = _grants(context)
        _require_action_permission(grants, action)
        raw_space = data.get("space_id")
        if not isinstance(raw_space, str) or not raw_space.strip():
            raise InvalidParameterError(
                message=_err("err.open_api.context_missing", "缺少空间标识 space_id"),
                details={"field": "space_id", "reason": "space_required"},
            )
        requested_space = validate_space_id(raw_space.strip())
        kb_id = validate_resource_id(
            data.get("knowledge_base_id"), field="knowledge_base_id"
        )
        key_space_id = resolve_space_id_for_context(context, requested_space)

        from .space_permission_service import require_space_active

        try:
            await require_space_active(tenant_id, key_space_id)
        except PermissionDeniedError:
            raise ServiceUnavailableError(
                message=_err("err.open_api.space_disabled", "领域空间已停用")
            )

        if _uses_live_grants(grants):
            if not _is_super_admin(grants):
                codes = _resource_codes(grants, f"knowledge_base:{kb_id}")
                if not codes:
                    raise ResourceNotFoundError(
                        message=_err("err.open_api.kb_not_found", "知识库不存在")
                    )
                _resource_require(
                    grants, f"knowledge_base:{kb_id}", permission, action=action
                )
        elif not _legacy_kb_authorized_any_service(grants, kb_id):
            raise ResourceNotFoundError(
                message=_err("err.open_api.kb_not_found", "知识库不存在")
            )

        kbs = await _load_kbs(tenant_id, [kb_id], key_space_id)
        if kb_id not in kbs:
            raise ResourceNotFoundError(
                message=_err("err.open_api.kb_not_found", "知识库不存在")
            )
        await _require_kb_live_service_binding(
            tenant_id, kb_id, key_space_id, grants
        )
        await _filter_clearance(
            tenant_id,
            [kb_id],
            explicit_request=True,
            super_admin=_is_super_admin(grants),
        )
        key_id = str(context["open_api_key_id"])
        return tenant_id, key_id, key_space_id, kb_id, grants

    async def _require_document_action_scope(
        self,
        request: CapabilityRequest,
        data: dict[str, Any],
        *,
        action: str,
        permission: str,
        write: bool = False,
    ) -> tuple[str, str, str, str, str]:
        """文档级动作（归档/恢复/解析/结果读取）共用的授权与实时资源校验。

        返回 ``(tenant_id, key_id, service_id, kb_id, document_id)``，KB 级校验
        复用 :meth:`_require_kb_action_scope`。
        """
        tenant_id, key_id, service_id, kb_id, _space, _grants_map = (
            await self._require_kb_action_scope(
                request, data, action=action, permission=permission, write=write,
            )
        )
        document_id = str(data.get("document_id") or "").strip()
        if not document_id:
            raise InvalidParameterError(
                message=_err(
                    "err.open_api.document_args",
                    "缺少 service_id、knowledge_base_id 或 document_id",
                )
            )
        return tenant_id, key_id, service_id, kb_id, document_id

    async def _require_space_action_scope(
        self,
        request: CapabilityRequest,
        data: dict[str, Any],
        *,
        action: str,
        permission: str,
        operation: Optional[str] = None,
    ) -> tuple[str, str, str, dict[str, Any]]:
        """Key 空间锚定动作（KB/服务空间级管理）共用的授权与空间校验。

        返回 ``(tenant_id, key_id, key_space_id, grants)``。不允许借 body 的
        ``space_id`` 跨出 Key 所属空间（越界资源统一 404 不泄露存在性）。
        """
        tenant_id = require_tenant(request.tenant_id)
        context = _require_context(request)
        grants = _grants(context)
        _require_action_permission(grants, action, operation=operation)
        key_id = str(context["open_api_key_id"])
        requested_space = str(data.get("space_id") or "").strip()
        key_space_id = await _key_space_for_request(
            tenant_id, context, requested_space_id=requested_space or None,
        )
        from .space_permission_service import require_space_active

        try:
            await require_space_active(tenant_id, key_space_id)
        except PermissionDeniedError:
            raise ServiceUnavailableError(
                message=_err("err.open_api.space_disabled", "领域空间已停用")
            )
        return tenant_id, key_id, key_space_id, grants

    async def _load_owned_document(
        self, tenant_id: str, document_id: str, kb_id: str
    ):
        """实时读取文档并校验归属；不存在或不属于声明 KB 统一 404。"""
        async with get_db_session() as session:
            docs = await KnowledgeDocumentRepository(session).get_by_ids(
                [document_id], tenant_id,
            )
        doc = docs[0] if docs else None
        if doc is None or doc.knowledge_base_id != kb_id:
            raise ResourceNotFoundError(
                message=_err("err.open_api.document_not_found", "知识文档不存在")
            )
        return doc

    async def archive_document(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        """开放 API 归档文档：对外语义是归档（可恢复），永不物理销毁。"""
        tenant_id, _key_id, _service_id, kb_id, document_id = (
            await self._require_document_action_scope(
                request,
                data,
                action="open_api_archive_document",
                permission="document.delete",
                write=True,
            )
        )
        await self._load_owned_document(tenant_id, document_id, kb_id)
        await require_intent_token(request, data, action="open_api_archive_document")
        from .document_service import DocumentService

        result = await DocumentService().archive_document(
            tenant_id,
            document_id,
            kb_id,
            reason="open_api",
            user_id=None,
            username="open_api",
            ip=request.ip,
            archive_origin=ARCHIVE_ORIGIN_OPEN_API,
        )
        return {
            "document_id": document_id,
            "knowledge_base_id": kb_id,
            "status": (result or {}).get("status") or "archived",
            "archived": True,
        }

    async def restore_document(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        """开放 API 恢复已归档文档：异步完整重解析，返回 operation 投影。"""
        tenant_id, key_id, service_id, kb_id, document_id = (
            await self._require_document_action_scope(
                request,
                data,
                action="open_api_restore_document",
                permission="document.restore",
                write=True,
            )
        )
        await self._load_owned_document(tenant_id, document_id, kb_id)
        await require_intent_token(request, data, action="open_api_restore_document")
        idempotency_key = _validate_idempotency_key(data.get("idempotency_key"))
        key_space_id = await _key_space_for_request(
            tenant_id, _require_context(request), service_id=service_id,
            requested_space_id=data.get("space_id"),
        )
        action = "open_api_restore_document"
        required_permission = "document.restore"
        target_type = "document"
        target_id = document_id
        req_hash = _operation_request_hash(
            action=action,
            target_type=target_type,
            target_id=target_id,
            payload={
                "service_id": service_id,
                "knowledge_base_id": kb_id,
                "document_id": document_id,
            },
        )
        if idempotency_key:
            existing = await self._resolve_idempotent(
                tenant_id,
                key_id,
                idempotency_key,
                req_hash,
                action=action,
                target_type=target_type,
                target_id=target_id,
            )
            if existing is not None:
                return _public_operation(existing)

        op_id = uuid4().hex
        expires_at = datetime.now(timezone.utc) + timedelta(days=OPERATION_TTL_DAYS)
        pending_fields = dict(
            operation_id=op_id,
            tenant_id=tenant_id,
            service_id=service_id,
            key_id=key_id,
            idempotency_key=idempotency_key,
            request_hash=req_hash,
            action=action,
            required_permission=required_permission,
            target_type=target_type,
            target_id=target_id,
            space_id=key_space_id,
            expires_at=expires_at,
        )
        try:
            await self._create_pending_operation(**pending_fields)
        except IntegrityError:
            existing = await self._resolve_idempotent(
                tenant_id,
                key_id,
                idempotency_key or "",
                req_hash,
                action=action,
                target_type=target_type,
                target_id=target_id,
            )
            if existing is not None:
                return _public_operation(existing)
            try:
                await self._create_pending_operation(**pending_fields)
            except IntegrityError:
                raise ResourceConflictError(
                    message=_err(
                        "err.open_api.idempotency_conflict",
                        "同一 Idempotency-Key 已用于不同的请求载荷",
                    )
                )

        from .document_service import DocumentService

        try:
            result = await DocumentService().restore_document(
                tenant_id,
                document_id,
                kb_id,
                user_id=None,
                username="open_api",
                ip=request.ip,
            )
        except Exception as exc:  # noqa: BLE001 - 失败要落 operation 再上抛
            logger.exception(
                "开放 API 恢复文档失败: op=%s doc=%s", op_id, document_id,
            )
            if isinstance(exc, JonexException) and 400 <= exc.status_code < 500:
                error_code = map_internal_code(
                    exc.code, http_status=exc.status_code
                )[0]
            else:
                error_code = "UPSTREAM_ERROR"
            await self._mark_operation(
                op_id,
                status=OP_FAILED,
                progress=100,
                error_code=error_code,
                error_message=str(exc)[:2000],
                document_id=document_id,
                finished=True,
            )
            if isinstance(exc, JonexException):
                raise
            raise ServiceUnavailableError(
                message=_err(
                    "err.open_api.submit_unavailable", "文档提交暂时失败，请稍后重试"
                ),
                cause=exc,
            )

        status = _map_document_status(str((result or {}).get("status") or ""))
        async with get_db_session() as session:
            docs = await KnowledgeDocumentRepository(session).get_by_ids(
                [document_id], tenant_id,
            )
        file_name = docs[0].file_name if docs else None
        op_result = {
            "document_id": document_id,
            "file_name": file_name,
            "status": (result or {}).get("status"),
        }
        await self._mark_operation(
            op_id,
            status=status,
            progress=_PROGRESS.get(status, 0),
            result_json=op_result,
            document_id=document_id,
            finished=status in _TERMINAL_STATUSES,
        )
        async with get_db_session() as session:
            op = await OpenApiOperationRepository(session).get(op_id, tenant_id)
        if op is None:  # pragma: no cover - 同事务刚写入，正常不会发生
            raise ServiceUnavailableError(
                message=_err("err.open_api.operation_not_found", "任务不存在")
            )
        return _public_operation(op)

    async def compile_knowledge(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        """开放 API 知识编译：创建 CompileJob + operation，返回任务投影。"""
        from .compile_job_service import (
            SCOPE_DOCUMENT,
            SCOPE_KNOWLEDGE_BASE,
            SCOPES,
            CompileJobService,
            engine_for_kb_type,
        )
        from .kb_type_service import get_kb_type_or_none

        tenant_id, key_id, service_id, kb_id, key_space_id, _grants = (
            await self._require_kb_action_scope(
                request,
                data,
                action="open_api_compile_knowledge",
                permission="knowledge.compile",
                write=True,
            )
        )
        scope = str(data.get("scope") or SCOPE_DOCUMENT).strip().lower()
        if scope not in SCOPES:
            raise InvalidParameterError(
                message=_err(
                    "err.open_api.compile_scope_invalid",
                    "scope 必须是 document 或 knowledge_base",
                )
            )
        document_id: Optional[str] = None
        if scope == SCOPE_DOCUMENT:
            document_id = str(data.get("document_id") or "").strip()
            if not document_id:
                raise InvalidParameterError(
                    message=_err(
                        "err.open_api.compile_document_required",
                        "文档级编译必须提供 document_id",
                    )
                )
            await self._load_owned_document(tenant_id, document_id, kb_id)
        else:
            if data.get("confirm_kb_scope") is not True:
                raise InvalidParameterError(
                    message=_err(
                        "err.open_api.compile_kb_scope_confirm_required",
                        "整库编译（scope=knowledge_base）需要显式确认 confirm_kb_scope=true",
                    )
                )

        kb_type = await get_kb_type_or_none(tenant_id, kb_id)
        if kb_type is None:
            raise ResourceNotFoundError(
                message=_err("err.open_api.kb_not_found", "知识库不存在")
            )
        engine = engine_for_kb_type(kb_type)
        action = "open_api_compile_knowledge"
        required_permission = "knowledge.compile"
        target_type = "document" if scope == SCOPE_DOCUMENT else "knowledge_base"
        target_id = document_id if document_id else kb_id
        req_hash = _operation_request_hash(
            action=action,
            target_type=target_type,
            target_id=target_id,
            payload={
                "service_id": service_id,
                "knowledge_base_id": kb_id,
                "scope": scope,
                "document_id": document_id or "",
                "engine": engine,
            },
        )
        idempotency_key = _validate_idempotency_key(data.get("idempotency_key"))
        if idempotency_key:
            existing = await self._resolve_idempotent(
                tenant_id,
                key_id,
                idempotency_key,
                req_hash,
                action=action,
                target_type=target_type,
                target_id=target_id,
            )
            if existing is not None:
                return _public_operation(existing)

        jobs = CompileJobService()
        active = await jobs.find_active_job(
            tenant_id, kb_id, scope, target_id, engine,
        )
        if active is not None:
            raise ResourceConflictError(
                message=_err(
                    "err.open_api.compile_in_progress_conflict",
                    "同一目标已有进行中的编译作业",
                )
            )

        op_id = uuid4().hex
        expires_at = datetime.now(timezone.utc) + timedelta(days=OPERATION_TTL_DAYS)
        pending_fields = dict(
            operation_id=op_id,
            tenant_id=tenant_id,
            service_id=service_id,
            key_id=key_id,
            idempotency_key=idempotency_key,
            request_hash=req_hash,
            action=action,
            required_permission=required_permission,
            target_type=target_type,
            target_id=target_id,
            space_id=key_space_id,
            expires_at=expires_at,
        )
        try:
            await self._create_pending_operation(**pending_fields)
        except IntegrityError:
            existing = await self._resolve_idempotent(
                tenant_id,
                key_id,
                idempotency_key or "",
                req_hash,
                action=action,
                target_type=target_type,
                target_id=target_id,
            )
            if existing is not None:
                return _public_operation(existing)
            try:
                await self._create_pending_operation(**pending_fields)
            except IntegrityError:
                raise ResourceConflictError(
                    message=_err(
                        "err.open_api.idempotency_conflict",
                        "同一 Idempotency-Key 已用于不同的请求载荷",
                    )
                )

        try:
            job = await jobs.create_job(
                job_id=op_id,
                tenant_id=tenant_id,
                space_id=key_space_id,
                knowledge_base_id=kb_id,
                scope=scope,
                target_id=target_id,
                engine=engine,
                idempotency_key=idempotency_key,
                document_id=document_id,
                expires_at=expires_at,
            )
        except IntegrityError:
            await jobs.update_state(
                op_id,
                OP_FAILED,
                progress=100,
                conflict_reason="compile_conflict",
                finished=True,
            )
            await self._mark_operation(
                op_id,
                status=OP_FAILED,
                progress=100,
                error_code="DUPLICATE_REQUEST",
                error_message=_err(
                    "err.open_api.compile_in_progress_conflict",
                    "同一目标已有进行中的编译作业",
                ),
                finished=True,
            )
            raise ResourceConflictError(
                message=_err(
                    "err.open_api.compile_in_progress_conflict",
                    "同一目标已有进行中的编译作业",
                )
            )

        try:
            task_id, initial_status = await jobs.submit_job(job)
        except Exception as exc:  # noqa: BLE001 - 失败要落 job/operation 再上抛
            logger.exception(
                "开放 API 编译提交失败: op=%s kb=%s scope=%s", op_id, kb_id, scope,
            )
            if isinstance(exc, JonexException) and 400 <= exc.status_code < 500:
                error_code = map_internal_code(
                    exc.code, http_status=exc.status_code
                )[0]
            else:
                error_code = "UPSTREAM_ERROR"
            await jobs.update_state(
                op_id,
                OP_FAILED,
                progress=100,
                error_code=error_code,
                conflict_reason=(
                    "compile_conflict" if isinstance(exc, ResourceConflictError) else None
                ),
                finished=True,
            )
            await self._mark_operation(
                op_id,
                status=OP_FAILED,
                progress=100,
                error_code=error_code,
                error_message=str(exc)[:2000],
                document_id=document_id,
                finished=True,
            )
            if isinstance(exc, JonexException):
                raise
            raise ServiceUnavailableError(
                message=_err(
                    "err.open_api.compile_submit_failed", "编译任务未能提交"
                ),
                cause=exc,
            )

        terminal = initial_status in _TERMINAL_STATUSES
        progress = _PROGRESS.get(initial_status, 50)
        result_json = {
            "job_id": op_id,
            "scope": scope,
            "knowledge_base_id": kb_id,
            "document_id": document_id,
            "engine": engine,
            "status": initial_status,
        }
        await jobs.update_state(
            op_id,
            initial_status,
            progress=progress,
            internal_task_id=task_id,
            document_id=document_id,
            finished=terminal,
        )
        await self._mark_operation(
            op_id,
            status=initial_status,
            progress=progress,
            result_json=result_json,
            internal_task_id=task_id,
            document_id=document_id,
            finished=terminal,
        )
        async with get_db_session() as session:
            op = await OpenApiOperationRepository(session).get(op_id, tenant_id)
        if op is None:  # pragma: no cover - 同事务刚写入，正常不会发生
            raise ServiceUnavailableError(
                message=_err("err.open_api.operation_not_found", "任务不存在")
            )
        return _public_operation(op)

    async def _refresh_compile_job(self, op: OpenApiOperation) -> None:
        """非终态编译 operation 的惰性状态刷新（状态来自 CompileJob 引擎归并）。"""
        from .compile_job_service import CompileJobService

        jobs = CompileJobService()
        job = await jobs.get_job(op.operation_id, op.tenant_id)
        if job is None:
            return
        outcome = await jobs.evaluate_job(job)
        if outcome is None:
            return
        status = outcome["status"]
        terminal = status in _TERMINAL_STATUSES
        await jobs.update_state(
            op.operation_id,
            status,
            progress=outcome.get("progress"),
            error_code=outcome.get("error_code"),
            finished=terminal,
        )
        await self._mark_operation(
            op.operation_id,
            status=status,
            progress=int(outcome.get("progress") or 0),
            result_json=outcome.get("result"),
            error_code=outcome.get("error_code"),
            finished=terminal,
        )

    async def list_knowledge_bases(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        tenant_id = require_tenant(request.tenant_id)
        context = _require_context(request)
        grants = _grants(context)
        _require_action_permission(grants, "open_api_list_knowledge_bases")
        service_id = str(data.get("service_id") or "").strip()
        if not service_id:
            raise InvalidParameterError(
                message=_err("err.open_api.service_required", "缺少 service_id")
            )
        key_space_id = await _key_space_for_request(
            tenant_id, context, service_id=service_id,
            requested_space_id=data.get("space_id"),
        )

        # 列表只要求「有这个服务的授权」，view 档也允许。
        if _uses_live_grants(grants):
            _require_resource_service_member(
                grants, service_id, action="open_api_list_knowledge_bases"
            )
            _resource_require(
                grants,
                f"service:{service_id}",
                "knowledge.resource_read",
                action="open_api_list_knowledge_bases",
            )
        else:
            _authorize_grants(grants, service_id, level="view")
        service_space_id = await _assert_service_available(tenant_id, service_id)
        _assert_key_space_matches(service_space_id, key_space_id)

        if _uses_live_grants(grants):
            granted = sorted(
                await _service_kb_ids(tenant_id, service_id, key_space_id)
            )
        else:
            granted = await _live_kbs(
                tenant_id, service_id, key_space_id,
                _granted_kb_ids(grants, service_id),
                explicit_request=False,
            )
        kbs = await _load_kbs(tenant_id, granted, key_space_id)
        ordered = [kbs[k] for k in sorted(kbs) if k in kbs]

        allowed = await _filter_clearance(
            tenant_id,
            [row.id for row in ordered],
            explicit_request=False,
            super_admin=_is_super_admin(grants),
        )
        allowed_set = set(allowed)
        ordered = [row for row in ordered if row.id in allowed_set]

        page_size = _clamp_int(data.get("page_size"), default=20, low=1, high=100)
        cursor = str(data.get("cursor") or "").strip()
        start = 0
        if cursor:
            last_id = _cursor_decode(cursor)
            start = next(
                (i + 1 for i, row in enumerate(ordered) if row.id == last_id),
                len(ordered),
            )

        page = ordered[start:start + page_size]
        has_more = start + page_size < len(ordered)
        return {
            "items": [_public_kb(row) for row in page],
            "next_cursor": _cursor_encode(page[-1].id) if has_more and page else None,
            "total": len(ordered),
        }

    async def list_documents(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_extended as extended  # noqa: PLC0415

        return await extended.list_documents(self, request, data)

    async def list_compile_assets(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_compile_assets as compile_assets  # noqa: PLC0415

        return await compile_assets.list_compile_assets(self, request, data)

    async def get_compile_asset(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_compile_assets as compile_assets  # noqa: PLC0415

        return await compile_assets.get_compile_asset(self, request, data)

    async def list_data_assets(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_data_assets as data_assets  # noqa: PLC0415

        return await data_assets.list_data_assets(self, request, data)

    async def get_data_asset(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_data_assets as data_assets  # noqa: PLC0415

        return await data_assets.get_data_asset(self, request, data)

    async def get_data_asset_columns(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_data_assets as data_assets  # noqa: PLC0415

        return await data_assets.get_data_asset_columns(self, request, data)

    async def get_data_asset_lineage(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_data_assets as data_assets  # noqa: PLC0415

        return await data_assets.get_data_asset_lineage(self, request, data)

    async def get_data_asset_profile(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_data_assets as data_assets  # noqa: PLC0415

        return await data_assets.get_data_asset_profile(self, request, data)

    async def manage_data_asset(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_data_assets as data_assets  # noqa: PLC0415

        return await data_assets.manage_data_asset(self, request, data)

    async def publish_data_asset(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_data_assets as data_assets  # noqa: PLC0415

        return await data_assets.publish_data_asset(self, request, data)

    async def archive_data_asset(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_data_assets as data_assets  # noqa: PLC0415

        return await data_assets.archive_data_asset(self, request, data)

    async def delete_data_asset(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_data_assets as data_assets  # noqa: PLC0415

        return await data_assets.delete_data_asset(self, request, data)


    async def list_search_feedback(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_tracking as tracking  # noqa: PLC0415

        return await tracking.list_search_feedback(self, request, data)

    async def get_search_feedback_stats(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_tracking as tracking  # noqa: PLC0415

        return await tracking.get_search_feedback_stats(self, request, data)

    async def toggle_search_feedback_adopted(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_tracking as tracking  # noqa: PLC0415

        return await tracking.toggle_search_feedback_adopted(self, request, data)

    async def delete_search_feedback(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_tracking as tracking  # noqa: PLC0415

        return await tracking.delete_search_feedback(self, request, data)

    async def list_answer_feedback(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_tracking as tracking  # noqa: PLC0415

        return await tracking.list_answer_feedback(self, request, data)

    async def get_answer_feedback_stats(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_tracking as tracking  # noqa: PLC0415

        return await tracking.get_answer_feedback_stats(self, request, data)

    async def toggle_answer_feedback_adopted(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_tracking as tracking  # noqa: PLC0415

        return await tracking.toggle_answer_feedback_adopted(self, request, data)

    async def delete_answer_feedback(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_tracking as tracking  # noqa: PLC0415

        return await tracking.delete_answer_feedback(self, request, data)

    async def get_document(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_extended as extended  # noqa: PLC0415

        return await extended.get_document(self, request, data)

    async def parse_document(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_extended as extended  # noqa: PLC0415

        return await extended.parse_document(self, request, data)

    async def get_document_result(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_extended as extended  # noqa: PLC0415

        return await extended.get_document_result(self, request, data)

    async def manage_knowledge_base(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_extended as extended  # noqa: PLC0415

        return await extended.manage_knowledge_base(self, request, data)

    async def read_ontology(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_extended as extended  # noqa: PLC0415

        return await extended.read_ontology(self, request, data)

    async def manage_ontology_model(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_extended as extended  # noqa: PLC0415

        return await extended.manage_ontology_model(self, request, data)

    async def manage_ontology_instance(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_extended as extended  # noqa: PLC0415

        return await extended.manage_ontology_instance(self, request, data)

    async def ontology_reasoning(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_extended as extended  # noqa: PLC0415

        return await extended.ontology_reasoning(self, request, data)

    async def execute_ontology_action(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_extended as extended  # noqa: PLC0415

        return await extended.execute_ontology_action(self, request, data)

    async def list_data_sources(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_extended as extended  # noqa: PLC0415

        return await extended.list_data_sources(self, request, data)

    async def manage_data_source(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_extended as extended  # noqa: PLC0415

        return await extended.manage_data_source(self, request, data)

    async def sync_data_source(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_extended as extended  # noqa: PLC0415

        return await extended.sync_data_source(self, request, data)

    async def get_service(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_extended as extended  # noqa: PLC0415

        return await extended.get_service(self, request, data)

    async def manage_service(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_extended as extended  # noqa: PLC0415

        return await extended.manage_service(self, request, data)

    async def ask_data(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_extended as extended  # noqa: PLC0415

        return await extended.ask_data(self, request, data)

    async def issue_intent(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        from . import open_api_intent_service as intent_service  # noqa: PLC0415

        return await intent_service.issue_intent(request, data)

    # ------------------------------------------------------------------
    # 内部辅助
    # ------------------------------------------------------------------
    async def _create_pending_operation(
        self,
        *,
        operation_id: str,
        tenant_id: str,
        service_id: Optional[str],
        key_id: str,
        idempotency_key: Optional[str],
        request_hash: str,
        expires_at: datetime,
        action: Optional[str] = None,
        required_permission: Optional[str] = None,
        target_type: Optional[str] = None,
        target_id: Optional[str] = None,
        space_id: Optional[str] = None,
    ) -> None:
        """写入一条 ``pending`` operation（正常路径与过期键重试共用同一段 SQL）。

        必须让 ``IntegrityError`` 越过 ``async with`` 边界：事务失效后再在上下文
        内部吞异常，退出时 commit 会抛 ``PendingRollbackError``，掩盖唯一索引
        冲突这个真实原因。
        """
        async with get_db_session() as session:
            await OpenApiOperationRepository(session).create(
                operation_id=operation_id,
                tenant_id=tenant_id,
                service_id=service_id,
                key_id=key_id,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
                status=OP_PENDING,
                progress=0,
                action=action,
                required_permission=required_permission,
                target_type=target_type,
                target_id=target_id,
                space_id=space_id,
                expires_at=expires_at,
            )

    async def _get_idempotent_operation(
        self, tenant_id: str, idempotency_key: str
    ) -> Optional[OpenApiOperation]:
        if not idempotency_key:
            return None
        async with get_db_session() as session:
            return await OpenApiOperationRepository(session).get_by_idempotency_key(
                tenant_id, idempotency_key,
            )

    async def _resolve_idempotent(
        self,
        tenant_id: str,
        key_id: str,
        idempotency_key: str,
        req_hash: str,
        *,
        action: Optional[str] = None,
        target_type: Optional[str] = None,
        target_id: Optional[str] = None,
        legacy_req_hash: Optional[str] = None,
    ) -> Optional[OpenApiOperation]:
        """幂等键解析：可重放 → 返回原 operation；不同动作/目标/载荷 → 409；过期 → 释放。

        * 唯一索引是 ``(tenant_id, idempotency_key)``，**不是按 Key** —— 同租户
          另一个 Key 撞了同一个幂等键时不能把对方的 operation 明细回出去，
          按 ``DUPLICATE_REQUEST`` 拒绝。
        * 重放窗口 24 小时：过期后释放该键，本次按新提交处理。
        * 24 小时窗口内失败行同样固定（不自动重试），重试需新的 Idempotency-Key。
        """
        if not idempotency_key:
            return None
        existing = await self._get_idempotent_operation(tenant_id, idempotency_key)
        if existing is None:
            return None
        conflict = ResourceConflictError(
            message=_err(
                "err.open_api.idempotency_conflict",
                "同一 Idempotency-Key 已用于不同的请求载荷",
            )
        )
        if existing.key_id != key_id:
            raise conflict
        created = existing.created_at
        if created is not None:
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if created < datetime.now(timezone.utc) - IDEMPOTENCY_TTL:
                await self._clear_idempotency_key(existing.operation_id)
                return None
        existing_action = getattr(existing, "action", None)
        if action and existing_action and existing_action != action:
            raise conflict
        existing_target_type = getattr(existing, "target_type", None)
        if (
            target_type
            and existing_target_type
            and existing_target_type != target_type
        ):
            raise conflict
        existing_target_id = getattr(existing, "target_id", None)
        if target_id and existing_target_id and existing_target_id != target_id:
            raise conflict
        if existing.request_hash == req_hash:
            return existing
        # 升级窗口兼容：扩展前写入的旧行使用旧哈希算法；只对同一文档动作、
        # 同一 KB 目标的默认提交路径放行，避免跨动作/跨目标误重放。
        if (
            legacy_req_hash
            and existing.request_hash == legacy_req_hash
            and (existing_action in (None, LEGACY_ACTION))
            and action == LEGACY_ACTION
            and target_type == "knowledge_base"
            and existing_target_type in (None, "knowledge_base")
            and existing_target_id in (None, target_id)
        ):
            return existing
        raise conflict

    async def _clear_idempotency_key(self, operation_id: str) -> None:
        try:
            async with get_db_session() as session:
                await OpenApiOperationRepository(session).clear_idempotency_key(
                    operation_id,
                )
        except Exception:  # noqa: BLE001 - 释放失败最多导致后续按冲突拒绝
            logger.exception("开放 API 释放幂等键失败: %s", operation_id)

    async def _mark_operation(
        self,
        operation_id: str,
        *,
        status: str,
        progress: int,
        result_json: Optional[dict] = None,
        error_code: Optional[str] = None,
        error_message: Optional[str] = None,
        internal_task_id: Optional[str] = None,
        document_id: Optional[str] = None,
        finished: bool = False,
    ) -> None:
        finished_at = datetime.now(timezone.utc) if finished else None
        try:
            async with get_db_session() as session:
                await OpenApiOperationRepository(session).update_status(
                    operation_id,
                    status,
                    progress=progress,
                    result_json=result_json,
                    error_code=error_code,
                    error_message=error_message,
                    internal_task_id=internal_task_id,
                    document_id=document_id,
                    finished_at=finished_at,
                )
        except Exception:  # noqa: BLE001 - 状态回写在主流程之后，失败只告警
            logger.exception("开放 API operation 状态回写失败: %s", operation_id)

    async def _refresh_from_document(self, op: OpenApiOperation) -> None:
        """从文档行刷新 operation 状态（惰性刷新，不额外起轮询任务）。"""
        tenant_id = require_tenant(op.tenant_id)
        async with get_db_session() as session:
            docs = await KnowledgeDocumentRepository(session).get_by_ids(
                [op.document_id], tenant_id,
            )
        if not docs:
            await self._mark_operation(
                op.operation_id,
                status=OP_FAILED,
                progress=100,
                error_code="RESOURCE_NOT_FOUND",
                error_message=_err(
                    "err.open_api.document_missing", "文档已不存在",
                ),
                finished=True,
            )
            return
        doc = docs[0]
        status = _map_document_status(str(doc.status or ""))
        result = {
            "document_id": doc.id,
            "file_name": doc.file_name,
            "status": doc.status,
        }
        error_code = "UPSTREAM_ERROR" if status == OP_FAILED else None
        error_message = (
            (doc.error_message or _err(
                "err.open_api.document_failed", "文档处理失败",
            ))[:2000]
            if status == OP_FAILED else None
        )
        await self._mark_operation(
            op.operation_id,
            status=status,
            progress=_PROGRESS.get(status, op.progress or 0),
            result_json=result,
            error_code=error_code,
            error_message=error_message,
            finished=status in _TERMINAL_STATUSES,
        )


    async def _refresh_task_operation(self, op: OpenApiOperation) -> None:
        """从 task_center.tasks 刷新开放任务 operation 状态（惰性刷新）。"""
        tenant_id = require_tenant(op.tenant_id)
        task_id = getattr(op, "target_id", None) or getattr(op, "internal_task_id", None)
        if not task_id:
            return
        status = None
        error_code = None
        async with get_db_session() as session:
            try:
                result = await session.execute(
                    text(
                        "SELECT status, error_code FROM task_center.tasks "
                        "WHERE id = :task_id AND tenant_id = :tenant_id "
                        "AND is_deleted = 0 LIMIT 1"
                    ),
                    {"task_id": task_id, "tenant_id": tenant_id},
                )
                row = result.mappings().first()
            except Exception:  # noqa: BLE001 - 刷新失败保持原状态
                logger.warning("刷新开放任务 operation 失败: %s", op.operation_id, exc_info=True)
                return
        if row is None:
            await self._mark_operation(
                op.operation_id,
                status=OP_FAILED,
                progress=100,
                error_code="RESOURCE_NOT_FOUND",
                finished=True,
            )
            return
        raw_status = str(row.get("status") or "")
        mapping = {
            "pending": OP_PENDING,
            "running": OP_RUNNING,
            "completed": OP_SUCCEEDED,
            "failed": OP_FAILED,
            "stopped": OP_CANCELLED,
        }
        status = mapping.get(raw_status, OP_RUNNING)
        error_code = "UPSTREAM_ERROR" if status == OP_FAILED else None
        await self._mark_operation(
            op.operation_id,
            status=status,
            progress=100 if status in _TERMINAL_STATUSES else 50,
            error_code=error_code,
            finished=status in _TERMINAL_STATUSES,
        )


async def _gather(coros: list) -> list:
    """``asyncio.gather(..., return_exceptions=True)`` 的小包装。"""
    import asyncio

    return await asyncio.gather(*coros, return_exceptions=True)


__all__ = [
    "CONTEXT_SOURCE",
    "OpenApiService",
    "OPERATION_TTL_DAYS",
    "permission_enforcement_enabled",
]
