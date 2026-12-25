"""开放任务：模板冻结、Key 绑定、签名执行上下文与开放读写动作。

职责拆分为四块（均在本服务内按方法分区，避免与任务中心既有服务堆在一起）：

1. 管理面：创建/更新开放任务模板、Key↔模板绑定（校验同租户同空间与冻结不可变）；
2. 开放读取：``task.read`` 只读本 Key 发起的开放任务，并按模板脱敏规则投影；
3. 开放执行：``task.execute`` 校验绑定、manifest 权限、输入 schema 后复用
   ``TaskService.fire / stop_task / retry_task``；
4. 步骤级授权：为开放任务派活生成 HMAC 签名的执行上下文，并在派活前按
   manifest 对步骤资源与权限码做二次校验（不依赖 ``user_id=None`` 放行）。
"""
from __future__ import annotations

import fnmatch
import hashlib
import hmac
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Optional
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from jonex_core.capability.models import CapabilityRequest
from jonex_core.common.config import get_config
from jonex_core.common.exceptions import (
    InvalidParameterError,
    PermissionDeniedError,
    ResourceConflictError,
    ResourceNotFoundError,
    ServiceUnavailableError,
)
from jonex_core.common.i18n import translate
from jonex_core.common.open_api_operation import (
    STATUS_CANCELLED as OP_CANCELLED,
    STATUS_FAILED as OP_FAILED,
    STATUS_PENDING as OP_PENDING,
    STATUS_RUNNING as OP_RUNNING,
    STATUS_SUCCEEDED as OP_SUCCEEDED,
)
from jonex_core.common.open_api_intent import require_intent_token
from jonex_core.common.open_api_permissions import (
    PERMISSIONS_BY_CODE,
    has_permission_on_anchor,
)
from jonex_core.common.open_api_runtime import (
    effective_permissions,
    require_action_permission,
    require_open_api_context,
    require_permission_code,
)
from jonex_core.common.open_api_space_scope import (
    is_super_admin_context,
    validate_space_id,
)
from jonex_core.common.tenant import require_tenant
from jonex_core.task_protocol.models import TASK_SOURCE_OPEN_API_EXECUTE

from ..repository.definition_repository import (
    TaskDefinitionRepository,
    TaskDefinitionVersionRepository,
)
from ..repository.open_task_repository import (
    OpenTaskBinding,
    OpenTaskBindingRepository,
    OpenTaskKeyRepository,
    OpenTaskOperationRepository,
    OpenTaskTemplate,
    OpenTaskTemplateRepository,
)
from ..repository.space_repository import (
    SPACE_STATUS_ACTIVE,
    SpaceRepository,
)
from .space_guard import require_owned_space, require_space_manager

logger = logging.getLogger(__name__)

MANIFEST_RESOURCE_TYPES = frozenset(
    {"service", "knowledge_base", "document", "data_source", "ontology"}
)
BINDING_ACTIONS = frozenset({"read", "execute", "stop", "retry"})
#: 任务输入里可能出现的具体资源字段 → manifest 资源类型。
RESOURCE_INPUT_FIELD_TYPES = {
    "service_id": "service",
    "knowledge_base_id": "knowledge_base",
    "knowledge_id": "knowledge_base",
    "kb_id": "knowledge_base",
    "document_id": "document",
    "data_source_id": "data_source",
    "ontology_id": "ontology",
}
#: 开放任务 operation 的权限码（execute / stop / retry 走同一运行时动作）。
TASK_OPERATION_PERMISSION = "task.execute"
TASK_EXECUTE_RUNTIME_ACTION = "open_api_task_execute"
#: ``Idempotency-Key`` 重放窗口：24 小时内同键同载荷回原结果。
IDEMPOTENCY_TTL = timedelta(hours=24)
STEP_ACTION_HINTS = {
    "parse": "knowledge.parse",
    "compile": "knowledge.compile",
    "ingest": "document.write",
    "upload": "document.write",
}

#: 导出到开放 API 响应时永远剔除的内部字段（递归匹配键名）。
_INTERNAL_KEYS = frozenset(
    {
        "tenant_id",
        "storage_key",
        "file_path",
        "raw_url",
        "rag_doc_ids",
        "doc_ids",
        "element_id",
        "neo4j_id",
        "internal_id",
        "secret",
        "secrets",
        "token",
        "access_token",
        "refresh_token",
        "api_key",
        "api_keys",
        "password",
        "credential",
        "credentials",
        "access_key",
        "secret_key",
        "secret_id",
        "stack",
        "stack_trace",
        "definition_config",
        "created_by",
        "updated_by",
    }
)
_INTERNAL_VALUE_MARKERS = (
    "/data/",
    "/var/",
    "/tmp/",
    "file://",
    "secret",
    "token",
    "password",
)


def _err(key: str, fallback: str, **params: Any) -> str:
    return translate(key, params=params or None, fallback=fallback)


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    return str(value)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _validate_idempotency_key(value: Any) -> Optional[str]:
    """校验并归一化 ``Idempotency-Key``；空/空白返回 ``None``，超长报 400。"""
    idempotency_key = str(value or "").strip() or None
    if idempotency_key and len(idempotency_key) > 128:
        raise InvalidParameterError(
            message=_err(
                "err.open_api.idempotency_key_too_long",
                "Idempotency-Key 超过 128 字符",
            )
        )
    return idempotency_key


def _task_operation_request_hash(
    *,
    action: str,
    space_id: str,
    target: dict[str, Any],
    inputs: Any,
    name: Any,
) -> str:
    """任务动作幂等请求指纹：纳入运行时动作、body 动作、目标、空间、输入与名称。

    ``idempotency_key`` 与 ``intent_token`` 自身不参与指纹计算。
    """
    payload = {
        "runtime_action": TASK_EXECUTE_RUNTIME_ACTION,
        "action": action,
        "space_id": space_id,
        "target": target,
        "inputs": inputs,
        "name": name,
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _iter_resource_input_ids(inputs: Any) -> list[tuple[str, str, str]]:
    """递归遍历嵌套 dict / list，产出 ``(字段名, 资源类型, 资源 id)``。"""
    found: list[tuple[str, str, str]] = []

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                rtype = RESOURCE_INPUT_FIELD_TYPES.get(key) if isinstance(key, str) else None
                if rtype is not None:
                    if isinstance(value, str):
                        if value.strip():
                            found.append((key, rtype, value))
                    elif isinstance(value, list):
                        for item in value:
                            if isinstance(item, str) and item.strip():
                                found.append((key, rtype, item))
                _walk(value)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(inputs)
    return found


def manifest_permissions(manifest: dict[str, Any]) -> list[str]:
    """提取 manifest 内全部权限码（去重排序）。"""
    codes: set[str] = set()
    for code in manifest.get("permission_codes") or []:
        if isinstance(code, str):
            codes.add(code)
    for resource in manifest.get("resources") or []:
        for code in resource.get("permission_codes") or []:
            if isinstance(code, str):
                codes.add(code)
    return sorted(codes)


def manifest_digest(manifest: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(manifest).encode("utf-8")).hexdigest()


def normalize_manifest(manifest: Any) -> dict[str, Any]:
    """规范化并校验资源清单结构；非法结构抛 InvalidParameterError。"""
    if not isinstance(manifest, dict):
        raise InvalidParameterError(
            message=_err("err.open_api.task_manifest_invalid", "resource_manifest 必须是对象")
        )
    raw_resources = manifest.get("resources")
    if not isinstance(raw_resources, list) or not raw_resources:
        raise InvalidParameterError(
            message=_err("err.open_api.task_manifest_invalid", "resource_manifest.resources 不能为空")
        )
    resources: list[dict[str, Any]] = []
    for item in raw_resources:
        if not isinstance(item, dict):
            raise InvalidParameterError(
                message=_err("err.open_api.task_manifest_invalid", "资源清单条目必须是对象")
            )
        rtype = item.get("type")
        rid = item.get("id")
        if rtype not in MANIFEST_RESOURCE_TYPES:
            raise InvalidParameterError(
                message=_err(
                    "err.open_api.task_manifest_invalid",
                    "资源清单类型不合法：{rtype}",
                    rtype=rtype,
                )
            )
        if not isinstance(rid, str) or not rid.strip():
            raise InvalidParameterError(
                message=_err("err.open_api.task_manifest_invalid", "资源清单 id 不能为空")
            )
        codes = item.get("permission_codes")
        if codes is None:
            codes = item.get("permissions")
        if not isinstance(codes, list) or not codes:
            raise InvalidParameterError(
                message=_err(
                    "err.open_api.task_manifest_invalid",
                    "资源清单条目必须声明 permission_codes",
                )
            )
        normalized_codes: list[str] = []
        for code in codes:
            if not isinstance(code, str) or code not in PERMISSIONS_BY_CODE:
                raise InvalidParameterError(
                    message=_err(
                        "err.open_api.task_manifest_permission_unknown",
                        "资源清单包含未知权限码：{code}",
                        code=code,
                    )
                )
            definition = PERMISSIONS_BY_CODE[code]
            if not definition.implemented:
                raise InvalidParameterError(
                    message=_err(
                        "err.open_api.task_manifest_permission_unimplemented",
                        "资源清单权限码尚未实现：{code}",
                        code=code,
                    )
                )
            if code not in normalized_codes:
                normalized_codes.append(code)
        resources.append(
            {
                "type": rtype,
                "id": rid.strip(),
                "permission_codes": normalized_codes,
            }
        )
    top_codes = manifest.get("permission_codes")
    if top_codes is not None:
        if not isinstance(top_codes, list):
            raise InvalidParameterError(
                message=_err("err.open_api.task_manifest_invalid", "permission_codes 必须是数组")
            )
        for code in top_codes:
            if not isinstance(code, str) or code not in PERMISSIONS_BY_CODE:
                raise InvalidParameterError(
                    message=_err(
                        "err.open_api.task_manifest_permission_unknown",
                        "资源清单包含未知权限码：{code}",
                        code=code,
                    )
                )
            if not PERMISSIONS_BY_CODE[code].implemented:
                raise InvalidParameterError(
                    message=_err(
                        "err.open_api.task_manifest_permission_unimplemented",
                        "资源清单权限码尚未实现：{code}",
                        code=code,
                    )
                )
    normalized: dict[str, Any] = {
        "resources": resources,
        "permission_codes": manifest_permissions({"resources": resources, "permission_codes": top_codes or []}),
    }
    for extra in ("version", "description"):
        if extra in manifest:
            normalized[extra] = manifest[extra]
    return normalized


def _type_matches(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    # 未知 expected type fail-closed：拒绝而不是当作任何类型都匹配。
    return False


def validate_against_schema(value: Any, schema: Optional[dict[str, Any]], *, path: str = "$") -> None:
    """轻量 JSON-Schema 风格校验（required / properties / type / enum / 数组）。"""
    if not schema:
        return
    if not isinstance(schema, dict):
        raise InvalidParameterError(
            message=_err("err.open_api.task_input_invalid", "输入校验 schema 不合法")
        )
    expected_type = schema.get("type")
    if expected_type:
        types = expected_type if isinstance(expected_type, list) else [expected_type]
        if not any(_type_matches(value, item) for item in types):
            raise InvalidParameterError(
                message=_err(
                    "err.open_api.task_input_invalid",
                    "输入字段 {path} 类型不合法",
                    path=path,
                ),
                details={"path": path, "expected": expected_type},
            )
    if "enum" in schema and value not in schema["enum"]:
        raise InvalidParameterError(
            message=_err(
                "err.open_api.task_input_invalid",
                "输入字段 {path} 不在允许取值内",
                path=path,
            ),
            details={"path": path},
        )
    if isinstance(value, dict):
        for required_key in schema.get("required") or []:
            if required_key not in value:
                raise InvalidParameterError(
                    message=_err(
                        "err.open_api.task_input_invalid",
                        "缺少必填输入字段：{field}",
                        field=required_key,
                    ),
                    details={"path": f"{path}.{required_key}", "missing": required_key},
                )
        properties = schema.get("properties") or {}
        if isinstance(properties, dict):
            for key, sub_schema in properties.items():
                if key in value:
                    validate_against_schema(value[key], sub_schema, path=f"{path}.{key}")
        additional = schema.get("additionalProperties")
        if additional is False and isinstance(properties, dict):
            extra = sorted(set(value.keys()) - set(properties.keys()))
            if extra:
                raise InvalidParameterError(
                    message=_err(
                        "err.open_api.task_input_invalid",
                        "存在未允许的输入字段：{fields}",
                        fields="、".join(extra),
                    ),
                    details={"path": path, "unexpected": extra},
                )
        elif isinstance(additional, dict):
            for key, sub_value in value.items():
                if key not in properties:
                    validate_against_schema(sub_value, additional, path=f"{path}.{key}")
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for index, item in enumerate(value):
            validate_against_schema(item, schema["items"], path=f"{path}[{index}]")
    if isinstance(value, str):
        min_len = schema.get("minLength")
        max_len = schema.get("maxLength")
        if isinstance(min_len, int) and len(value) < min_len:
            raise InvalidParameterError(
                message=_err("err.open_api.task_input_invalid", "输入字段 {path} 长度不足", path=path)
            )
        if isinstance(max_len, int) and len(value) > max_len:
            raise InvalidParameterError(
                message=_err("err.open_api.task_input_invalid", "输入字段 {path} 长度超限", path=path)
            )


def _task_signing_secret() -> str:
    """签名密钥：优先环境变量覆盖；空白/缺失回落 JWT_SECRET；仍为空 fail-closed。"""
    override = os.getenv("OPEN_API_TASK_SIGNING_SECRET")
    if isinstance(override, str) and override.strip():
        return override.strip()
    secret = getattr(get_config(), "JWT_SECRET", None)
    if isinstance(secret, str) and secret.strip():
        return secret
    raise ServiceUnavailableError(
        message=_err("err.open_api.task_sign_unavailable", "开放任务签名密钥未配置")
    )


def _normalize_iso(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def sign_execution_context(payload: dict[str, Any]) -> str:
    body = {key: value for key, value in payload.items() if key != "signature"}
    secret = _task_signing_secret().encode("utf-8")
    return hmac.new(secret, _canonical_json(body).encode("utf-8"), hashlib.sha256).hexdigest()


def sign_execution_context_with_extra(payload: dict[str, Any]) -> dict[str, Any]:
    record = {key: value for key, value in payload.items() if key != "signature"}
    record["signature"] = sign_execution_context(record)
    return record


def verify_execution_context(
    context: dict[str, Any],
    *,
    tenant_id: Optional[str] = None,
    key_id: Optional[str] = None,
    template_id: Optional[str] = None,
    action: Optional[str] = None,
) -> dict[str, Any]:
    """校验签名执行上下文；失败统一 403（SCOPE_DENIED / reason）。"""
    if not isinstance(context, dict) or not context.get("signature"):
        raise PermissionDeniedError(
            message=_err("err.open_api.scope_denied", "该开放 API Key 无权执行此操作"),
            details={"reason": "TASK_SIGNATURE_MISSING"},
        )
    expected = sign_execution_context(context)
    if not hmac.compare_digest(str(context.get("signature")), expected):
        raise PermissionDeniedError(
            message=_err("err.open_api.scope_denied", "该开放 API Key 无权执行此操作"),
            details={"reason": "TASK_SIGNATURE_INVALID"},
        )
    expires_at = _normalize_iso(context.get("expires_at"))
    if expires_at is None or expires_at <= datetime.now(timezone.utc):
        raise PermissionDeniedError(
            message=_err("err.open_api.scope_denied", "该开放 API Key 无权执行此操作"),
            details={"reason": "TASK_SIGNATURE_EXPIRED"},
        )
    checks = (
        ("tenant_id", tenant_id),
        ("key_id", key_id),
        ("template_id", template_id),
        ("action", action),
    )
    for field, expected_value in checks:
        if expected_value is not None and context.get(field) != expected_value:
            raise PermissionDeniedError(
                message=_err("err.open_api.scope_denied", "该开放 API Key 无权执行此操作"),
                details={"reason": "TASK_SIGNATURE_MISMATCH", "field": field},
            )
    manifest_digest_value = context.get("manifest_digest")
    if not isinstance(manifest_digest_value, str) or not manifest_digest_value:
        raise PermissionDeniedError(
            message=_err("err.open_api.scope_denied", "该开放 API Key 无权执行此操作"),
            details={"reason": "TASK_SIGNATURE_MISMATCH", "field": "manifest_digest"},
        )
    return context


def _redact_value(
    value: Any,
    *,
    deny_fields: set[str],
    allow_fields: Optional[set[str]],
    patterns: tuple[str, ...],
) -> Any:
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            if key_text in _INTERNAL_KEYS or key_text in deny_fields:
                continue
            if any(fnmatch.fnmatch(key_text.lower(), pat.lower()) for pat in patterns):
                continue
            if allow_fields is not None and key_text not in allow_fields:
                continue
            result[key_text] = _redact_value(
                item,
                deny_fields=deny_fields,
                allow_fields=allow_fields,
                patterns=patterns,
            )
        return result
    if isinstance(value, list):
        return [
            _redact_value(
                item,
                deny_fields=deny_fields,
                allow_fields=allow_fields,
                patterns=patterns,
            )
            for item in value
        ]
    return value


def redact_output(
    value: Any,
    rules: Optional[dict[str, Any]],
    *,
    allow_fields: Optional[set[str]] = None,
) -> Any:
    """按模板脱敏规则投影任务输入/输出/子任务结果。"""
    rules = rules if isinstance(rules, dict) else {}
    deny_fields = {
        str(item) for item in (rules.get("deny_fields") or []) if isinstance(item, str)
    }
    patterns = tuple(
        str(item)
        for item in (rules.get("redact_patterns") or rules.get("patterns") or [])
        if isinstance(item, str)
    )
    allowed = rules.get("allow_fields")
    allow_set = (
        {str(item) for item in allowed if isinstance(item, str)}
        if isinstance(allowed, list)
        else allow_fields
    )
    return _redact_value(
        value,
        deny_fields=deny_fields,
        allow_fields=allow_set,
        patterns=patterns,
    )


def sanitize_error_message(message: Any) -> Optional[str]:
    if message is None:
        return None
    text_value = str(message)
    lowered = text_value.lower()
    if any(marker in lowered for marker in _INTERNAL_VALUE_MARKERS) or "\\" in text_value:
        return _err("err.open_api.task_failed_generic", "任务执行失败")
    return text_value[:300]


def map_task_status_to_operation(status: Optional[str]) -> str:
    mapping = {
        "pending": OP_PENDING,
        "running": OP_RUNNING,
        "completed": OP_SUCCEEDED,
        "failed": OP_FAILED,
        "stopped": OP_CANCELLED,
    }
    return mapping.get(status or "", OP_PENDING)


class OpenTaskService:
    """开放任务模板/绑定管理、开放读执行与步骤授权。"""

    def __init__(self, session):
        self.session = session
        self.templates = OpenTaskTemplateRepository(session)
        self.bindings = OpenTaskBindingRepository(session)
        self.keys = OpenTaskKeyRepository(session)
        self.operations = OpenTaskOperationRepository(session)

    # ------------------------------------------------------------------
    # 管理面：模板与绑定
    # ------------------------------------------------------------------
    async def create_template(
        self,
        tenant_id: str,
        space_id: str,
        *,
        user_id: Optional[str],
        data: dict[str, Any],
    ) -> dict[str, Any]:
        tenant_id = require_tenant(tenant_id)
        space_id = str(space_id or "").strip()
        if not space_id:
            raise InvalidParameterError(message="space_id 不能为空")
        await require_owned_space(self.session, tenant_id, space_id)
        await require_space_manager(self.session, tenant_id, space_id, user_id)
        name = str(data.get("name") or "").strip()
        definition_id = str(data.get("definition_id") or "").strip()
        if not name or not definition_id:
            raise InvalidParameterError(message="name 与 definition_id 不能为空")
        definition = await TaskDefinitionRepository(self.session).get_visible(
            definition_id, tenant_id
        )
        if definition is None:
            raise ResourceNotFoundError(message="任务定义不存在")
        definition_space = getattr(definition, "space_id", None)
        if definition_space and definition_space != space_id:
            raise ResourceNotFoundError(message="任务定义不存在")
        version_no = data.get("version_no", getattr(definition, "current_version_no", None))
        if version_no is None:
            raise InvalidParameterError(message="任务定义尚未发布可用版本")
        version = await TaskDefinitionVersionRepository(self.session).get_version(
            definition_id, int(version_no)
        )
        if version is None or version.status != "published":
            raise InvalidParameterError(message="任务定义版本不存在或未发布")
        manifest = normalize_manifest(data.get("resource_manifest"))
        await self._validate_manifest_resources(tenant_id, space_id, manifest)
        input_schema = data.get("input_schema")
        if input_schema is not None and not isinstance(input_schema, dict):
            raise InvalidParameterError(message="input_schema 必须是对象")
        redaction_rules = data.get("output_redaction_rules")
        if redaction_rules is not None and not isinstance(redaction_rules, dict):
            raise InvalidParameterError(message="output_redaction_rules 必须是对象")
        template = await self.templates.create(
            tenant_id=tenant_id,
            space_id=space_id,
            name=name,
            description=data.get("description"),
            definition_id=definition_id,
            definition_version_no=int(version_no),
            definition_config=dict(getattr(version, "config", {}) or {}),
            resource_manifest=manifest,
            input_schema=input_schema,
            output_redaction_rules=redaction_rules,
            enabled=bool(data.get("enabled", True)),
            version=1,
            created_by=user_id,
            updated_by=user_id,
        )
        return template.to_dict()

    async def update_template(
        self,
        tenant_id: str,
        template_id: str,
        *,
        user_id: Optional[str],
        data: dict[str, Any],
    ) -> dict[str, Any]:
        tenant_id = require_tenant(tenant_id)
        template = await self.templates.get(template_id, tenant_id)
        if template is None:
            raise ResourceNotFoundError(message="开放任务模板不存在")
        await require_space_manager(self.session, tenant_id, template.space_id, user_id)
        frozen = (
            "definition_id",
            "definition_version_no",
            "definition_config",
            "resource_manifest",
            "input_schema",
            "output_redaction_rules",
        )
        for field in frozen:
            if field in data:
                current = getattr(template, field)
                if data[field] != current:
                    raise ResourceConflictError(
                        message="开放任务模板冻结字段不可修改，请创建新模板版本"
                    )
        updates: dict[str, Any] = {}
        if "name" in data:
            name = str(data.get("name") or "").strip()
            if not name:
                raise InvalidParameterError(message="name 不能为空")
            updates["name"] = name
        if "description" in data:
            updates["description"] = data.get("description")
        if "enabled" in data:
            updates["enabled"] = bool(data.get("enabled"))
        if not updates:
            return template.to_dict()
        if updates.get("enabled") is True and not template.enabled:
            await self._ensure_template_enable_unique(tenant_id, template)
        updates["version"] = int(template.version or 1) + 1
        updates["updated_by"] = user_id
        updated = await self.templates.update(template_id, tenant_id, **updates)
        return updated.to_dict()

    async def list_templates(
        self,
        tenant_id: str,
        space_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        tenant_id = require_tenant(tenant_id)
        space = str(space_id or "").strip()
        if not space:
            raise InvalidParameterError(message="space_id 不能为空")
        await require_owned_space(self.session, tenant_id, space)
        rows = await self.templates.list_by_space(tenant_id, space)
        return [row.to_dict() for row in rows]

    async def bind_key(
        self,
        tenant_id: str,
        *,
        user_id: Optional[str],
        data: dict[str, Any],
    ) -> dict[str, Any]:
        tenant_id = require_tenant(tenant_id)
        key_id = str(data.get("key_id") or "").strip()
        template_id = str(data.get("template_id") or "").strip()
        if not key_id or not template_id:
            raise InvalidParameterError(message="key_id 与 template_id 不能为空")
        template = await self.templates.get(template_id, tenant_id)
        if template is None:
            raise ResourceNotFoundError(message="开放任务模板不存在")
        await require_space_manager(self.session, tenant_id, template.space_id, user_id)
        key = await self.keys.get_active(tenant_id, key_id)
        if key is None:
            raise ResourceNotFoundError(message="开放 API Key 不存在")
        if key.get("space_id") != template.space_id:
            raise InvalidParameterError(message="Key 与开放任务模板必须属于同一空间")
        raw_actions = data.get("allowed_actions")
        if raw_actions is None:
            actions = ["read", "execute", "stop", "retry"]
        else:
            if not isinstance(raw_actions, list) or not raw_actions:
                raise InvalidParameterError(message="allowed_actions 不能为空")
            actions = []
            for action in raw_actions:
                if not isinstance(action, str) or action not in BINDING_ACTIONS:
                    raise InvalidParameterError(message="allowed_actions 含非法动作")
                if action not in actions:
                    actions.append(action)
        input_constraints = data.get("input_constraints")
        if input_constraints is not None and not isinstance(input_constraints, dict):
            raise InvalidParameterError(message="input_constraints 必须是对象")
        binding_enabled = bool(data.get("enabled", True))
        if binding_enabled and template.enabled:
            await self._ensure_unique_enabled_template_for_definition(
                tenant_id, key_id, template, exclude_template_id=template_id
            )
        binding = await self.bindings.create(
            key_id=key_id,
            template_id=template_id,
            tenant_id=tenant_id,
            space_id=template.space_id,
            enabled=binding_enabled,
            allowed_actions=actions,
            input_constraints=input_constraints,
            created_by=user_id,
            updated_by=user_id,
        )
        return binding.to_dict()

    async def _ensure_unique_enabled_template_for_definition(
        self,
        tenant_id: str,
        key_id: str,
        template: OpenTaskTemplate,
        *,
        exclude_template_id: Optional[str] = None,
    ) -> None:
        """同一个 Key 下同 `definition_id + version_no` 只允许一个「启用模板 + 启用绑定」。

        任务只记录 `open_api_key_id` 与定义/版本、不记录发起时模板 ID，`_template_for_task`
        靠定义/版本反查模板；若同一 Key 有两个同定义版本的启用模板，任务的读取、控制与
        步骤授权归属会随模板启停漂移（禁用其一仍会被另一个匹配）。这里在写入侧收口。
        """
        bindings = await self.bindings.list_by_key(tenant_id, key_id, enabled_only=True)
        for binding in bindings:
            if binding.template_id == exclude_template_id:
                continue
            other = await self.templates.get(binding.template_id, tenant_id)
            if other is None or not other.enabled:
                continue
            if (
                other.definition_id == template.definition_id
                and int(other.definition_version_no)
                == int(template.definition_version_no)
            ):
                raise ResourceConflictError(
                    message=(
                        "该 Key 已绑定同一定义版本的启用模板，"
                        "同一 Key 同一任务定义版本只能启用一个模板"
                    ),
                    details={"conflicting_template_id": other.template_id},
                )

    async def _ensure_template_enable_unique(
        self, tenant_id: str, template: OpenTaskTemplate
    ) -> None:
        """重新启用模板前，校验其每个启用绑定对应的 Key 没有同定义版本的启用模板。"""
        bindings = await self.bindings.list_by_template(
            tenant_id, template.template_id, enabled_only=True
        )
        for binding in bindings:
            await self._ensure_unique_enabled_template_for_definition(
                tenant_id,
                binding.key_id,
                template,
                exclude_template_id=template.template_id,
            )

    async def list_bindings(self, tenant_id: str, key_id: str) -> list[dict[str, Any]]:
        tenant_id = require_tenant(tenant_id)
        rows = await self.bindings.list_by_key(tenant_id, key_id)
        return [row.to_dict() for row in rows]

    # ------------------------------------------------------------------
    # 资源清单与模板匹配
    # ------------------------------------------------------------------
    async def _validate_manifest_resources(
        self, tenant_id: str, space_id: str, manifest: dict[str, Any]
    ) -> None:
        for resource in manifest.get("resources") or []:
            exists = await self._resource_exists(
                tenant_id, space_id, resource["type"], resource["id"]
            )
            if not exists:
                raise ResourceNotFoundError(
                    message=_err(
                        "err.open_api.task_manifest_resource_not_found",
                        "资源清单引用的资源不存在或不在当前空间",
                    ),
                    details={"type": resource["type"], "id": resource["id"]},
                )

    async def _resource_exists(
        self, tenant_id: str, space_id: str, rtype: str, rid: str
    ) -> bool:
        if rid == "*":
            return True
        queries = {
            "service": (
                "SELECT 1 FROM knowledge_base.services "
                "WHERE id = :rid AND tenant_id = :tenant_id "
                "AND space_id = :space_id AND is_deleted = 0 LIMIT 1"
            ),
            "knowledge_base": (
                "SELECT 1 FROM knowledge_base.knowledge_info "
                "WHERE id = :rid AND tenant_id = :tenant_id "
                "AND space_id = :space_id AND is_deleted = 0 LIMIT 1"
            ),
            "ontology": (
                "SELECT 1 FROM knowledge_base.knowledge_info "
                "WHERE id = :rid AND tenant_id = :tenant_id "
                "AND space_id = :space_id AND is_deleted = 0 LIMIT 1"
            ),
            "document": (
                "SELECT 1 FROM knowledge_base.knowledge_documents d "
                "JOIN knowledge_base.knowledge_info k ON d.knowledge_base_id = k.id "
                "WHERE d.id = :rid AND d.tenant_id = :tenant_id "
                "AND k.space_id = :space_id AND d.is_deleted = 0 AND k.is_deleted = 0 LIMIT 1"
            ),
            "data_source": (
                "SELECT 1 FROM knowledge_base.knowledge_data_sources ds "
                "JOIN knowledge_base.knowledge_info k ON ds.knowledge_base_id = k.id "
                "WHERE ds.id = :rid AND ds.tenant_id = :tenant_id "
                "AND k.space_id = :space_id AND ds.is_deleted = 0 AND k.is_deleted = 0 LIMIT 1"
            ),
        }
        sql = queries.get(rtype)
        if sql is None:
            return False
        try:
            result = await self.session.execute(
                text(sql),
                {"rid": rid, "tenant_id": tenant_id, "space_id": space_id},
            )
            return result.first() is not None
        except SQLAlchemyError:
            logger.warning("校验开放任务模板资源失败 type=%s id=%s", rtype, rid, exc_info=True)
            return False

    async def _template_for_task(
        self,
        tenant_id: str,
        key_id: str,
        task: Any,
        *,
        super_admin: bool = False,
    ) -> Optional[OpenTaskTemplate]:
        definition_id = getattr(task, "definition_id", None)
        version_no = getattr(task, "definition_version_no", None)
        if not definition_id or version_no is None:
            return None
        if super_admin:
            space_id = str(getattr(task, "space_id", "") or "")
            if not space_id:
                return None
            for template in await self.templates.list_by_space(
                tenant_id, space_id, enabled_only=True
            ):
                if (
                    template.definition_id == definition_id
                    and int(template.definition_version_no) == int(version_no)
                ):
                    return template
            return None
        bindings = await self.bindings.list_by_key(tenant_id, key_id, enabled_only=True)
        for binding in bindings:
            template = await self.templates.get(binding.template_id, tenant_id)
            if template is None or not template.enabled:
                continue
            if (
                template.definition_id == definition_id
                and int(template.definition_version_no) == int(version_no)
            ):
                return template
        return None

    async def _require_bound_template(
        self,
        tenant_id: str,
        key_id: str,
        key_space_id: str,
        template_id: str,
        action: str,
        *,
        super_admin: bool = False,
    ) -> tuple[OpenTaskTemplate, Any]:
        template = await self.templates.get(template_id, tenant_id)
        if (
            template is None
            or template.space_id != key_space_id
            or not template.enabled
        ):
            raise ResourceNotFoundError(message="开放任务模板不存在")
        if super_admin:
            # 租户超管 Key 在本租户空间内视同拥有所有启用模板的绑定动作。
            binding = SimpleNamespace(
                enabled=True,
                space_id=key_space_id,
                allowed_actions=["read", "execute", "stop", "retry"],
                input_constraints=None,
            )
            return template, binding
        binding = await self.bindings.get(key_id, template_id)
        if (
            binding is None
            or not binding.enabled
            or binding.space_id != key_space_id
            or action not in (binding.allowed_actions or [])
        ):
            raise ResourceNotFoundError(message="开放任务模板不存在")
        return template, binding

    # ------------------------------------------------------------------
    # 空间解析与可用性（开放任务所有入口共用）
    # ------------------------------------------------------------------
    @staticmethod
    def _resolve_open_task_space(
        context: dict[str, Any], data: dict[str, Any]
    ) -> str:
        """解析本次开放任务请求的生效空间（只做格式与 Key 绑定归属，不查库）。"""
        requested_space = str(data.get("space_id") or "").strip()
        if is_super_admin_context(context):
            if not requested_space:
                raise InvalidParameterError(message="缺少必填参数: space_id")
            return validate_space_id(requested_space)
        key_space_id = str(context["open_api_key_space_id"])
        if not requested_space or requested_space != key_space_id:
            raise ResourceNotFoundError(message="请求的资源不存在")
        return key_space_id

    async def _require_active_open_task_space(
        self,
        tenant_id: str,
        context: dict[str, Any],
        data: dict[str, Any],
    ) -> str:
        """解析空间并校验存在且处于 active；空间停用时对外 503。"""
        space_id = self._resolve_open_task_space(context, data)
        try:
            status = await SpaceRepository(self.session).get_space_status(
                tenant_id, space_id
            )
        except SQLAlchemyError as exc:
            logger.warning("开放任务空间状态校验失败: %s", type(exc).__name__)
            raise ServiceUnavailableError(
                message=_err("err.open_api.upstream_unavailable", "服务暂时不可用")
            ) from exc
        if status is None:
            raise ResourceNotFoundError(message="请求的资源不存在")
        if status != SPACE_STATUS_ACTIVE:
            raise ServiceUnavailableError(
                message=_err("err.open_api.space_disabled", "领域空间已停用")
            )
        return space_id

    # ------------------------------------------------------------------
    # 开放读取
    # ------------------------------------------------------------------
    async def read_tasks(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        """读取本 Key 发起的开放任务；读取要求绑定 ``allowed_actions`` 显式包含 ``read``。

        只绑 ``execute``（或 ``stop`` / ``retry``）的绑定**不隐含读取权限**：
        没有 ``read`` 就既看不到模板也读不到自己发起过的任务（用户已选定该语义）。
        指定 ``task_id`` 时任务不可见统一返回 404，不泄露任务是否存在。
        """
        tenant_id = require_tenant(request.tenant_id)
        context = require_open_api_context(request)
        grants = context.get("open_api_grants") or {}
        require_action_permission(grants, "open_api_task_read")
        key_id = str(context["open_api_key_id"])
        key_space_id = await self._require_active_open_task_space(
            tenant_id, context, data
        )

        super_admin = is_super_admin_context(context)
        bound_templates: list[OpenTaskTemplate] = []
        if super_admin:
            bound_templates = await self.templates.list_by_space(
                tenant_id, key_space_id, enabled_only=True
            )
        else:
            bindings = await self.bindings.list_by_key(
                tenant_id, key_id, enabled_only=True
            )
            for binding in bindings:
                if "read" not in (binding.allowed_actions or []):
                    continue
                template = await self.templates.get(binding.template_id, tenant_id)
                if (
                    template is None
                    or not template.enabled
                    or template.space_id != key_space_id
                ):
                    continue
                bound_templates.append(template)
        by_template = {template.template_id: template for template in bound_templates}

        template_filter = data.get("template_id")
        if template_filter is not None:
            template_filter = str(template_filter).strip()
            if template_filter not in by_template:
                raise ResourceNotFoundError(message="开放任务模板不存在")

        task_id = data.get("task_id")
        if task_id is not None:
            task_id = str(task_id).strip()
            if not task_id:
                raise InvalidParameterError(message="task_id 不能为空")

        rows = await self._fetch_owned_tasks(
            tenant_id, key_id, key_space_id, task_id=task_id
        )
        items: list[dict[str, Any]] = []
        for row in rows:
            if super_admin:
                template = await self._template_for_task(
                    tenant_id, key_id, _RowTask(row), super_admin=True
                )
            else:
                template = await self._template_for_task(
                    tenant_id, key_id, _RowTask(row)
                )
            visible = (
                template is not None
                and template.template_id in by_template
                and (not template_filter or template.template_id == template_filter)
            )
            if not visible:
                if task_id is not None:
                    # 单任务查询：任务行存在但模板/绑定被禁用、绑定无 read、或被
                    # 模板过滤排除时统一 404，不把「看不见」降级成 200 空列表。
                    raise ResourceNotFoundError(message="任务不存在")
                continue
            subtasks = None
            if task_id is not None:
                subtasks = await self._fetch_task_subtasks(
                    tenant_id, row["id"], template.output_redaction_rules
                )
            items.append(
                self._project_task(row, template, subtasks=subtasks)
            )
        return {
            "templates": [self._public_template(t) for t in bound_templates],
            "items": items,
            "total": len(items),
        }

    async def _fetch_owned_tasks(
        self,
        tenant_id: str,
        key_id: str,
        space_id: str,
        *,
        task_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        conditions = [
            "tenant_id = :tenant_id",
            "open_api_key_id = :key_id",
            "space_id = :space_id",
            "is_deleted = 0",
        ]
        params: dict[str, Any] = {
            "tenant_id": tenant_id,
            "key_id": key_id,
            "space_id": space_id,
        }
        if task_id is not None:
            conditions.append("id = :task_id")
            params["task_id"] = task_id
        sql = (
            "SELECT id, tenant_id, definition_id, definition_version_no, space_id, "
            "task_name, task_source, open_api_key_id, inputs, status, error_message, "
            "error_code, error_params, current_attempt, created_at, started_at, "
            "finished_at, updated_at "
            "FROM task_center.tasks WHERE " + " AND ".join(conditions)
        )
        try:
            result = await self.session.execute(text(sql), params)
            rows = [dict(row) for row in result.mappings().all()]
        except SQLAlchemyError as exc:
            # 只记录异常类型，不打印 SQL 参数/语句；对外 5xx，绝不伪装成 200 空列表。
            logger.warning("读取开放任务失败: %s", type(exc).__name__)
            raise ServiceUnavailableError(
                message=_err("err.open_api.upstream_unavailable", "服务暂时不可用")
            ) from exc
        if task_id is not None and not rows:
            raise ResourceNotFoundError(message="任务不存在")
        return rows

    async def _fetch_task_subtasks(
        self, tenant_id: str, task_id: str, rules: Optional[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        sql = (
            "SELECT id, node_id, step_code, subtask_name, status, inputs, outputs, "
            "error_message, error_code, current_attempt, started_at, finished_at, "
            "created_at, updated_at "
            "FROM task_center.subtasks "
            "WHERE tenant_id = :tenant_id AND task_id = :task_id AND is_deleted = 0 "
            "ORDER BY sort NULLS LAST, created_at ASC"
        )
        try:
            result = await self.session.execute(
                text(sql), {"tenant_id": tenant_id, "task_id": task_id}
            )
            rows = [dict(row) for row in result.mappings().all()]
        except SQLAlchemyError as exc:
            logger.warning("读取开放任务子任务失败: %s", type(exc).__name__)
            raise ServiceUnavailableError(
                message=_err("err.open_api.upstream_unavailable", "服务暂时不可用")
            ) from exc
        projected: list[dict[str, Any]] = []
        for row in rows:
            projected.append(
                {
                    "subtask_id": row.get("id"),
                    "node_id": row.get("node_id"),
                    "step_code": row.get("step_code"),
                    "name": row.get("subtask_name"),
                    "status": row.get("status"),
                    "inputs": redact_output(row.get("inputs") or {}, rules),
                    "outputs": redact_output(row.get("outputs") or {}, rules),
                    "error_code": row.get("error_code"),
                    "error_message": sanitize_error_message(row.get("error_message")),
                    "current_attempt": row.get("current_attempt"),
                    "started_at": _iso(row.get("started_at")),
                    "finished_at": _iso(row.get("finished_at")),
                    "created_at": _iso(row.get("created_at")),
                    "updated_at": _iso(row.get("updated_at")),
                }
            )
        return projected

    def _project_task(
        self,
        row: dict[str, Any],
        template: OpenTaskTemplate,
        *,
        subtasks: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        rules = template.output_redaction_rules
        projected = {
            "task_id": row.get("id"),
            "template_id": template.template_id,
            "status": row.get("status"),
            "task_source": row.get("task_source"),
            "task_name": row.get("task_name"),
            "inputs": redact_output(row.get("inputs") or {}, rules),
            "error_code": row.get("error_code"),
            "error_message": sanitize_error_message(row.get("error_message")),
            "current_attempt": row.get("current_attempt"),
            "created_at": _iso(row.get("created_at")),
            "started_at": _iso(row.get("started_at")),
            "finished_at": _iso(row.get("finished_at")),
            "updated_at": _iso(row.get("updated_at")),
        }
        if subtasks is not None:
            projected["subtasks"] = subtasks
        return projected

    def _public_template(self, template: OpenTaskTemplate) -> dict[str, Any]:
        return {
            "template_id": template.template_id,
            "name": template.name,
            "description": template.description,
            "version": template.version,
            "definition_id": template.definition_id,
            "definition_version_no": template.definition_version_no,
            "input_schema": template.input_schema,
            "resource_manifest": template.resource_manifest,
            "enabled": bool(template.enabled),
        }

    # ------------------------------------------------------------------
    # 开放执行 / 停止 / 重试
    # ------------------------------------------------------------------
    async def execute_task(
        self,
        request: CapabilityRequest,
        data: dict[str, Any],
        *,
        task_service: Any,
    ) -> dict[str, Any]:
        tenant_id = require_tenant(request.tenant_id)
        context = require_open_api_context(request)
        grants = context.get("open_api_grants") or {}
        require_action_permission(grants, "open_api_task_execute")
        key_id = str(context["open_api_key_id"])
        key_space_id = await self._require_active_open_task_space(
            tenant_id, context, data
        )
        action = str(data.get("action") or "").strip().lower()
        if action not in {"execute", "stop", "retry"}:
            raise InvalidParameterError(message="action 必须是 execute / stop / retry")
        await require_intent_token(request, data, action="open_api_task_execute")
        idempotency_key = _validate_idempotency_key(data.get("idempotency_key"))
        super_admin = is_super_admin_context(context)

        if action == "execute":
            return await self._execute_template_action(
                tenant_id,
                key_id,
                key_space_id,
                grants,
                data,
                task_service=task_service,
                idempotency_key=idempotency_key,
                super_admin=super_admin,
            )
        return await self._control_owned_task(
            tenant_id,
            key_id,
            key_space_id,
            grants,
            action,
            data,
            task_service=task_service,
            idempotency_key=idempotency_key,
            super_admin=super_admin,
        )

    async def _execute_template_action(
        self,
        tenant_id: str,
        key_id: str,
        key_space_id: str,
        grants: dict[str, Any],
        data: dict[str, Any],
        *,
        task_service: Any,
        idempotency_key: Optional[str] = None,
        super_admin: bool = False,
    ) -> dict[str, Any]:
        template_id = str(data.get("template_id") or "").strip()
        if not template_id:
            raise InvalidParameterError(message="template_id 不能为空")
        if super_admin:
            template, binding = await self._require_bound_template(
                tenant_id,
                key_id,
                key_space_id,
                template_id,
                "execute",
                super_admin=True,
            )
        else:
            template, binding = await self._require_bound_template(
                tenant_id, key_id, key_space_id, template_id, "execute"
            )
        if not super_admin:
            key = await self.keys.get_active(tenant_id, key_id)
            if key is None or key.get("space_id") != key_space_id:
                raise PermissionDeniedError(message="开放 API Key 不可用")
        for code in manifest_permissions(template.resource_manifest or {}):
            require_permission_code(grants, code, action=TASK_EXECUTE_RUNTIME_ACTION)
        await self._validate_manifest_resources(
            tenant_id, key_space_id, normalize_manifest(template.resource_manifest)
        )
        raw_inputs = data.get("inputs")
        if raw_inputs is None:
            inputs: dict[str, Any] = {}
        elif isinstance(raw_inputs, dict):
            inputs = raw_inputs
        else:
            raise InvalidParameterError(
                message=_err("err.open_api.task_input_invalid", "inputs 必须是对象")
            )
        validate_against_schema(inputs, template.input_schema)
        constraints = binding.input_constraints
        if isinstance(constraints, dict):
            schema = constraints.get("schema") if "schema" in constraints else constraints
            if isinstance(schema, dict):
                validate_against_schema(inputs, schema)
        self._validate_input_resources_against_manifest(inputs, template.resource_manifest)
        await self._authorize_task_resource_anchors(
            tenant_id,
            key_space_id,
            grants,
            template.resource_manifest or {},
            inputs,
        )
        request_hash = _task_operation_request_hash(
            action="execute",
            space_id=key_space_id,
            target={"template_id": template.template_id},
            inputs=inputs,
            name=data.get("name"),
        )
        replay, operation_id = await self._reserve_operation(
            tenant_id=tenant_id,
            key_id=key_id,
            action=TASK_EXECUTE_RUNTIME_ACTION,
            space_id=key_space_id,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            template_id=template.template_id,
            task_source_default=TASK_SOURCE_OPEN_API_EXECUTE,
        )
        if replay is not None:
            return replay
        # operation 记录与任务创建同事务：fire 失败会整体回滚，并显式清理 pending 行。
        try:
            task = await task_service.fire(
                tenant_id,
                template.definition_id,
                key_space_id,
                inputs=inputs,
                version_no=template.definition_version_no,
                name=data.get("name"),
                origin="open_api",
                operator_id=None,
                task_source=TASK_SOURCE_OPEN_API_EXECUTE,
                open_api_key_id=key_id,
            )
            status = map_task_status_to_operation(task.status)
            await self.operations.finalize(
                operation_id,
                tenant_id,
                task_id=task.id,
                status=status,
                result_json={
                    "task_id": task.id,
                    "template_id": template.template_id,
                    "status": task.status,
                    "task_source": TASK_SOURCE_OPEN_API_EXECUTE,
                },
            )
        except Exception:
            await self._discard_pending_operation(operation_id, tenant_id)
            raise
        return {
            "operation_id": operation_id,
            "task_id": task.id,
            "template_id": template.template_id,
            "status": task.status,
            "task_source": TASK_SOURCE_OPEN_API_EXECUTE,
        }

    async def _control_owned_task(
        self,
        tenant_id: str,
        key_id: str,
        key_space_id: str,
        grants: dict[str, Any],
        action: str,
        data: dict[str, Any],
        *,
        task_service: Any,
        idempotency_key: Optional[str] = None,
        super_admin: bool = False,
    ) -> dict[str, Any]:
        task_id = str(data.get("task_id") or "").strip()
        if not task_id:
            raise InvalidParameterError(message="task_id 不能为空")
        task = await self._load_owned_task(tenant_id, key_id, key_space_id, task_id)
        if super_admin:
            template = await self._template_for_task(
                tenant_id, key_id, _RowTask(task), super_admin=True
            )
        else:
            template = await self._template_for_task(
                tenant_id, key_id, _RowTask(task)
            )
        if template is None:
            raise ResourceNotFoundError(message="任务不存在")
        if not super_admin:
            binding = await self.bindings.get(key_id, template.template_id)
            if (
                binding is None
                or not binding.enabled
                or binding.space_id != key_space_id
                or action not in (binding.allowed_actions or [])
            ):
                raise ResourceNotFoundError(message="任务不存在")
        await self._authorize_task_resource_anchors(
            tenant_id,
            key_space_id,
            grants,
            template.resource_manifest or {},
            task.get("inputs") or {},
        )
        op_action = "open_api_task_stop" if action == "stop" else "open_api_task_retry"
        request_hash = _task_operation_request_hash(
            action=action,
            space_id=key_space_id,
            target={"task_id": task_id},
            inputs=data.get("inputs"),
            name=data.get("name"),
        )
        replay, operation_id = await self._reserve_operation(
            tenant_id=tenant_id,
            key_id=key_id,
            action=op_action,
            space_id=key_space_id,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            template_id=template.template_id,
            task_source_default=None,
        )
        if replay is not None:
            return replay
        try:
            if action == "stop":
                result = await task_service.stop_task(
                    task_id,
                    tenant_id,
                    operator_id=None,
                    open_api_key_id=key_id,
                )
            else:
                result = await task_service.retry_task(
                    task_id,
                    tenant_id,
                    open_api_key_id=key_id,
                )
            task_source = getattr(result, "task_source", None)
            status = map_task_status_to_operation(result.status)
            await self.operations.finalize(
                operation_id,
                tenant_id,
                task_id=task_id,
                status=status,
                result_json={
                    "task_id": task_id,
                    "template_id": template.template_id,
                    "status": result.status,
                    "task_source": task_source,
                },
            )
        except Exception:
            await self._discard_pending_operation(operation_id, tenant_id)
            raise
        return {
            "operation_id": operation_id,
            "task_id": task_id,
            "template_id": template.template_id,
            "status": result.status,
            "task_source": task_source,
        }

    async def _resolve_idempotent_operation(
        self,
        tenant_id: str,
        key_id: str,
        idempotency_key: str,
        request_hash: str,
        *,
        action: str,
        template_id: str,
        task_source_default: Optional[str],
    ) -> Optional[dict[str, Any]]:
        """幂等键解析：可重放 → 返回原响应；跨 Key/动作/载荷冲突 → 409；超 24h 释放。"""
        if not idempotency_key:
            return None
        existing = await self.operations.get_by_idempotency_key(
            tenant_id, idempotency_key
        )
        if existing is None:
            return None
        conflict = ResourceConflictError(
            message=_err(
                "err.open_api.idempotency_conflict",
                "同一 Idempotency-Key 已用于不同的请求载荷",
            )
        )
        if existing.get("key_id") != key_id:
            # 幂等唯一键按租户维度，绝不能把别的 Key 的 operation 明细回出去。
            raise conflict
        created = _normalize_iso(existing.get("created_at"))
        if created is not None and created < datetime.now(timezone.utc) - IDEMPOTENCY_TTL:
            await self.operations.clear_idempotency_key(
                existing["operation_id"], tenant_id
            )
            return None
        existing_action = existing.get("action")
        if existing_action and existing_action != action:
            raise conflict
        if existing.get("request_hash") == request_hash:
            return self._replay_operation_response(
                existing,
                template_id=template_id,
                task_source_default=task_source_default,
            )
        raise conflict

    def _replay_operation_response(
        self,
        existing: dict[str, Any],
        *,
        template_id: str,
        task_source_default: Optional[str],
    ) -> dict[str, Any]:
        result = existing.get("result_json")
        result = result if isinstance(result, dict) else {}
        task_id = (
            result.get("task_id")
            or existing.get("internal_task_id")
            or existing.get("target_id")
        )
        resolved_template = result.get("template_id") or template_id
        status = result.get("status") or existing.get("status")
        if "task_source" in result:
            task_source = result.get("task_source")
        else:
            task_source = task_source_default
        return {
            "operation_id": existing.get("operation_id"),
            "task_id": task_id,
            "template_id": resolved_template,
            "status": status,
            "task_source": task_source,
        }

    async def _insert_pending_operation(self, **values: Any) -> str:
        nested_factory = getattr(self.session, "begin_nested", None)
        if values.get("idempotency_key") and callable(nested_factory):
            # 用 savepoint 隔离唯一键冲突，冲突后外层事务仍可继续查询既有行。
            async with nested_factory():
                return await self.operations.create(**values)
        return await self.operations.create(**values)

    async def _discard_pending_operation(self, operation_id: str, tenant_id: str) -> None:
        delete_pending = getattr(self.operations, "delete_pending", None)
        try:
            if callable(delete_pending):
                await delete_pending(operation_id, tenant_id)
            else:
                clear_key = getattr(self.operations, "clear_idempotency_key", None)
                if callable(clear_key):
                    await clear_key(operation_id, tenant_id)
        except Exception:  # noqa: BLE001 - 清理失败不掩盖原始业务/数据库异常
            logger.warning("清理开放任务 pending operation 失败: %s", operation_id)

    async def _reserve_operation(
        self,
        *,
        tenant_id: str,
        key_id: str,
        action: str,
        space_id: str,
        idempotency_key: Optional[str],
        request_hash: str,
        template_id: str,
        task_source_default: Optional[str],
    ) -> tuple[Optional[dict[str, Any]], Optional[str]]:
        """返回 ``(replay_response, operation_id)``；命中幂等重放时不写新行。"""
        if idempotency_key:
            replay = await self._resolve_idempotent_operation(
                tenant_id,
                key_id,
                idempotency_key,
                request_hash,
                action=action,
                template_id=template_id,
                task_source_default=task_source_default,
            )
            if replay is not None:
                return replay, None
        pending_values = dict(
            tenant_id=tenant_id,
            key_id=key_id,
            task_id=None,
            action=action,
            space_id=space_id,
            status=OP_PENDING,
            result_json=None,
            idempotency_key=idempotency_key,
            request_hash=request_hash if idempotency_key else None,
            required_permission=TASK_OPERATION_PERMISSION,
        )
        try:
            operation_id = await self._insert_pending_operation(**pending_values)
        except IntegrityError:
            if not idempotency_key:
                raise
            replay = await self._resolve_idempotent_operation(
                tenant_id,
                key_id,
                idempotency_key,
                request_hash,
                action=action,
                template_id=template_id,
                task_source_default=task_source_default,
            )
            if replay is not None:
                return replay, None
            try:
                operation_id = await self._insert_pending_operation(**pending_values)
            except IntegrityError as exc:
                raise ResourceConflictError(
                    message=_err(
                        "err.open_api.idempotency_conflict",
                        "同一 Idempotency-Key 已用于不同的请求载荷",
                    )
                ) from exc
        return None, operation_id

    async def _load_owned_task(
        self, tenant_id: str, key_id: str, space_id: str, task_id: str
    ) -> dict[str, Any]:
        result = await self.session.execute(
            text(
                "SELECT id, tenant_id, definition_id, definition_version_no, space_id, "
                "open_api_key_id, status, task_source, inputs FROM task_center.tasks "
                "WHERE id = :task_id AND tenant_id = :tenant_id "
                "AND open_api_key_id = :key_id AND space_id = :space_id "
                "AND is_deleted = 0 LIMIT 1"
            ),
            {
                "task_id": task_id,
                "tenant_id": tenant_id,
                "key_id": key_id,
                "space_id": space_id,
            },
        )
        row = result.mappings().first()
        if row is None:
            raise ResourceNotFoundError(message="任务不存在")
        return dict(row)

    def _validate_input_resources_against_manifest(
        self, inputs: dict[str, Any], manifest: dict[str, Any]
    ) -> None:
        allowed_by_type: dict[str, set[str]] = {}
        for resource in manifest.get("resources") or []:
            allowed_by_type.setdefault(resource["type"], set()).add(resource["id"])
        for field, rtype, value in _iter_resource_input_ids(inputs):
            allowed = allowed_by_type.get(rtype, set())
            if value not in allowed and "*" not in allowed:
                raise PermissionDeniedError(
                    message=_err(
                        "err.open_api.scope_denied",
                        "该开放 API Key 无权执行此操作",
                    ),
                    details={
                        "reason": "manifest_resource_denied",
                        "field": field,
                        "resource_id": value,
                    },
                )

    # ------------------------------------------------------------------
    # 任务运行时资源锚点授权（resource 模型）
    # ------------------------------------------------------------------
    async def _resolve_resource_kb_id(
        self,
        tenant_id: str,
        space_id: str,
        rtype: str,
        rid: str,
    ) -> Optional[str]:
        """把 document / data_source 解析到所属知识库 id；参数全部绑定。"""
        if rtype in ("knowledge_base", "ontology"):
            return rid
        queries = {
            "document": (
                "SELECT d.knowledge_base_id FROM knowledge_base.knowledge_documents d "
                "JOIN knowledge_base.knowledge_info k ON d.knowledge_base_id = k.id "
                "WHERE d.id = :rid AND d.tenant_id = :tenant_id "
                "AND d.is_deleted = 0 AND k.tenant_id = :tenant_id "
                "AND k.space_id = :space_id AND k.is_deleted = 0 LIMIT 1"
            ),
            "data_source": (
                "SELECT ds.knowledge_base_id FROM knowledge_base.knowledge_data_sources ds "
                "JOIN knowledge_base.knowledge_info k ON ds.knowledge_base_id = k.id "
                "WHERE ds.id = :rid AND ds.tenant_id = :tenant_id "
                "AND ds.is_deleted = 0 AND k.tenant_id = :tenant_id "
                "AND k.space_id = :space_id AND k.is_deleted = 0 LIMIT 1"
            ),
        }
        sql = queries.get(rtype)
        if sql is None:
            return None
        try:
            result = await self.session.execute(
                text(sql),
                {"rid": rid, "tenant_id": tenant_id, "space_id": space_id},
            )
            row = result.mappings().first()
        except SQLAlchemyError as exc:
            logger.warning(
                "解析开放任务资源归属失败 type=%s id=%s: %s",
                rtype,
                rid,
                type(exc).__name__,
            )
            raise ServiceUnavailableError(
                message=_err("err.open_api.upstream_unavailable", "服务暂时不可用")
            ) from exc
        if row is None:
            return None
        kb_id = row.get("knowledge_base_id")
        return kb_id if isinstance(kb_id, str) and kb_id.strip() else None

    def _raise_resource_anchor_denied(self, resource_key: str) -> None:
        raise PermissionDeniedError(
            message=_err("err.open_api.scope_denied", "该开放 API Key 无权执行此操作"),
            details={
                "reason": "resource_permission_denied",
                "action": TASK_EXECUTE_RUNTIME_ACTION,
                "resource": resource_key,
                "required_permission": TASK_OPERATION_PERMISSION,
            },
        )

    async def _require_resource_anchor(
        self,
        tenant_id: str,
        space_id: str,
        grants: dict[str, Any],
        rtype: str,
        rid: str,
        checked: set[str],
    ) -> None:
        if rtype == "service":
            anchor = "service"
            resource_key = f"service:{rid}"
        elif rtype in ("knowledge_base", "document", "data_source", "ontology"):
            anchor = "knowledge_base"
            if rtype in ("document", "data_source"):
                kb_id = await self._resolve_resource_kb_id(
                    tenant_id, space_id, rtype, rid
                )
                if not kb_id:
                    # 无法解析所属知识库时 fail-closed，不臆造放行。
                    self._raise_resource_anchor_denied(
                        f"knowledge_base:{rid}"
                    )
                resource_key = f"knowledge_base:{kb_id}"
            else:
                resource_key = f"knowledge_base:{rid}"
        else:
            return
        if resource_key in checked:
            return
        checked.add(resource_key)
        if not has_permission_on_anchor(
            grants,
            anchor,
            TASK_OPERATION_PERMISSION,
            resource_key=resource_key,
        ):
            self._raise_resource_anchor_denied(resource_key)

    async def _authorize_task_resource_anchors(
        self,
        tenant_id: str,
        space_id: str,
        grants: dict[str, Any],
        manifest: dict[str, Any],
        inputs: Any,
    ) -> None:
        """resource 模型下按 manifest 涉及资源校验 ``task.execute`` 锚点权限。

        legacy 模型没有资源快照，维持现有全局权限码 + manifest 权限码校验。
        manifest 中的 ``"*"`` 通配资源按 inputs 中出现的对应资源 id 校验；
        无法对应到具体资源 id 时不额外臆造放行已明确的资源。
        """
        if not isinstance(grants, dict) or grants.get("permission_model") != "resource":
            return
        resources = manifest.get("resources") if isinstance(manifest, dict) else None
        if not isinstance(resources, list):
            return
        checked: set[str] = set()
        wildcard_types: set[str] = set()
        for resource in resources:
            if not isinstance(resource, dict):
                continue
            rtype = resource.get("type")
            rid = resource.get("id")
            if not isinstance(rtype, str) or not isinstance(rid, str):
                continue
            rid = rid.strip()
            if not rid:
                continue
            if rid == "*":
                wildcard_types.add(rtype)
                continue
            await self._require_resource_anchor(
                tenant_id, space_id, grants, rtype, rid, checked
            )
        if wildcard_types:
            for _field, rtype, value in _iter_resource_input_ids(inputs):
                if rtype not in wildcard_types:
                    continue
                await self._require_resource_anchor(
                    tenant_id, space_id, grants, rtype, value, checked
                )

    # ------------------------------------------------------------------
    # 步骤级签名授权与校验
    # ------------------------------------------------------------------
    async def build_step_authorization(
        self,
        tenant_id: str,
        task: Any,
        subtask: Any,
        execution_id: str,
    ) -> Optional[dict[str, Any]]:
        """开放任务派活前构造签名上下文，并按 manifest 对步骤做二次校验。"""
        key_id = getattr(task, "open_api_key_id", None)
        if not key_id:
            return None
        super_admin = await self.keys.is_super_admin(tenant_id, key_id)
        template = await self._template_for_task(
            tenant_id,
            key_id,
            _RowTask(
                {
                    "space_id": getattr(task, "space_id", None),
                    "definition_id": getattr(task, "definition_id", None),
                    "definition_version_no": getattr(task, "definition_version_no", None),
                }
            ),
            super_admin=super_admin,
        )
        if template is None or not template.enabled:
            raise PermissionDeniedError(
                message=_err("err.open_api.scope_denied", "该开放 API Key 无权执行此操作"),
                details={"reason": "TASK_TEMPLATE_UNBOUND"},
            )
        if not super_admin:
            binding = await self.bindings.get(key_id, template.template_id)
            if binding is None or not binding.enabled or binding.space_id != task.space_id:
                raise PermissionDeniedError(
                    message=_err("err.open_api.scope_denied", "该开放 API Key 无权执行此操作"),
                    details={"reason": "TASK_BINDING_DISABLED"},
                )
        manifest = normalize_manifest(template.resource_manifest or {})
        step_inputs = getattr(subtask, "inputs", None) or getattr(task, "inputs", None) or {}
        target_ids, matched_resources = self._validate_step_against_manifest(
            subtask, step_inputs, manifest
        )
        authorized = manifest_permissions(manifest)
        now = datetime.now(timezone.utc)
        payload = {
            "execution_id": execution_id,
            "tenant_id": tenant_id,
            "key_id": key_id,
            "template_id": template.template_id,
            "action": "step.dispatch",
            "target_ids": target_ids,
            "authorized_permissions": authorized,
            "manifest_digest": manifest_digest(manifest),
            "issued_at": now.isoformat(),
            "expires_at": (now + timedelta(minutes=10)).isoformat(),
            "nonce": str(uuid4()),
            "task_id": getattr(task, "id", None),
            "node_id": getattr(subtask, "node_id", None),
            "step_code": getattr(subtask, "step_code", None),
            "resource_ids": [r["id"] for r in matched_resources],
        }
        signed = sign_execution_context_with_extra(payload)
        verify_execution_context(
            signed,
            tenant_id=tenant_id,
            key_id=key_id,
            template_id=template.template_id,
            action="step.dispatch",
        )
        return signed

    def _validate_step_against_manifest(
        self,
        subtask: Any,
        step_inputs: dict[str, Any],
        manifest: dict[str, Any],
    ) -> tuple[list[str], list[dict[str, Any]]]:
        resources = manifest.get("resources") or []
        by_type: dict[str, list[dict[str, Any]]] = {}
        for resource in resources:
            by_type.setdefault(resource["type"], []).append(resource)
        field_types = {
            "service_id": "service",
            "knowledge_base_id": "knowledge_base",
            "knowledge_id": "knowledge_base",
            "kb_id": "knowledge_base",
            "document_id": "document",
            "data_source_id": "data_source",
            "ontology_id": "ontology",
        }
        target_ids: list[str] = []
        matched: list[dict[str, Any]] = []
        input_values: dict[str, list[str]] = {}
        for field, rtype in field_types.items():
            values: list[str] = []
            if isinstance(step_inputs, dict):
                raw = step_inputs.get(field)
                if isinstance(raw, str) and raw.strip():
                    values.append(raw.strip())
                elif isinstance(raw, list):
                    values.extend(v.strip() for v in raw if isinstance(v, str) and v.strip())
            if not values:
                continue
            input_values[rtype] = values
            for value in values:
                allowed_entries = by_type.get(rtype, [])
                entry = next(
                    (r for r in allowed_entries if r["id"] in {value, "*"}),
                    None,
                )
                if entry is None:
                    raise PermissionDeniedError(
                        message=_err(
                            "err.open_api.scope_denied",
                            "该开放 API Key 无权执行此操作",
                        ),
                        details={
                            "reason": "step_resource_denied",
                            "field": field,
                            "resource_id": value,
                        },
                    )
                if value not in target_ids:
                    target_ids.append(value)
                if entry["id"] != "*" and entry not in matched:
                    matched.append(entry)
        step_code = getattr(subtask, "step_code", None)
        required_code = STEP_ACTION_HINTS.get(step_code)
        if required_code:
            allowed_codes = set(manifest_permissions(manifest))
            if required_code not in allowed_codes:
                raise PermissionDeniedError(
                    message=_err(
                        "err.open_api.scope_denied",
                        "该开放 API Key 无权执行此操作",
                    ),
                    details={
                        "reason": "step_permission_denied",
                        "step_code": step_code,
                        "required_permission": required_code,
                    },
                )
            required_resources = [
                r for rtype, vals in input_values.items()
                for r in by_type.get(rtype, [])
                if r["id"] == "*" or r["id"] in vals
            ]
            for resource in required_resources:
                if required_code not in (resource.get("permission_codes") or []):
                    raise PermissionDeniedError(
                        message=_err(
                            "err.open_api.scope_denied",
                            "该开放 API Key 无权执行此操作",
                        ),
                        details={
                            "reason": "step_permission_denied",
                            "step_code": step_code,
                            "required_permission": required_code,
                        },
                    )
        return target_ids, matched


class _RowTask:
    """给只读 dict 任务行补属性访问，复用模板匹配/授权方法。"""

    def __init__(self, row: dict[str, Any]):
        self._row = row

    def __getattr__(self, name: str) -> Any:
        return self._row.get(name)
