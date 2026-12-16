"""开放 API 运行时一次性确认令牌（IntentToken）。

触发范围（仅破坏性 / 高影响运行时动作）：
- ``document.delete``（归档）、``document.restore``
- ``data_source.manage`` / ``data_source.sync``
- ``service.manage``
- ``task.execute``（含 stop / retry）
- ``ontology.action_execute``

令牌绑定 ``tenant_id``、``key_id``、``action``、``payload_hash``、
``expires_at`` 与 ``jti``，默认存 Redis、TTL 5 分钟（可配置，非法值 fail-closed
回落默认 300 秒），消费即删防重放。校验失败统一抛 403 ``SCOPE_DENIED``，
``details.reason`` 为 ``INTENT_REQUIRED``（缺失）或 ``INTENT_INVALID``（过期、
绑定不符、重放、存储异常）。审计只记录 ``jti``，绝不记录令牌原文。
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Tuple
from uuid import uuid4

from jonex_core.common.exceptions import PermissionDeniedError
from jonex_core.common.i18n import translate

HEADER_NAME = "X-Intent-Token"
TOKEN_PREFIX = "yxi_"
KEY_PREFIX = "open_api:intent:"
TTL_ENV = "OPEN_API_INTENT_TTL_SECONDS"
DEFAULT_TTL_SECONDS = 300

INTENT_REQUIRED_ACTIONS = frozenset(
    {
        "open_api_archive_document",
        "open_api_restore_document",
        "open_api_manage_data_source",
        "open_api_sync_data_source",
        "open_api_manage_service",
        "open_api_task_execute",
        "open_api_execute_ontology_action",
    }
)

#: 按权限码判定（供服务层按 permission 兜底；与动作名单保持一致）。
INTENT_REQUIRED_PERMISSIONS = frozenset(
    {
        "document.delete",
        "document.restore",
        "data_source.manage",
        "data_source.sync",
        "service.manage",
        "task.execute",
        "ontology.action_execute",
    }
)

_DELETE_LUA = (
    "local v = redis.call('GET', KEYS[1])\n"
    "if v then redis.call('DEL', KEYS[1]) end\n"
    "return v"
)


def _err(key: str, fallback: str) -> str:
    return translate(key, fallback=fallback)


def intent_ttl_seconds() -> int:
    """TTL 四态解析：缺失 / 空串 / 非法 / <=0 一律回落默认 300（fail-closed）。"""
    raw = os.getenv(TTL_ENV)
    if raw is None:
        return DEFAULT_TTL_SECONDS
    text = raw.strip()
    if not text:
        return DEFAULT_TTL_SECONDS
    try:
        value = int(text)
    except (TypeError, ValueError):
        return DEFAULT_TTL_SECONDS
    if value <= 0:
        return DEFAULT_TTL_SECONDS
    return value


def intent_required_for_action(action: Optional[str]) -> bool:
    return bool(action) and action in INTENT_REQUIRED_ACTIONS


def intent_payload_hash(payload: Any) -> str:
    """规范化业务载荷哈希；忽略令牌自身字段，避免自引用。"""
    if isinstance(payload, dict):
        cleaned = {
            k: v for k, v in payload.items()
            if k not in ("intent_token", "X-Intent-Token", "x-intent-token")
        }
    else:
        cleaned = payload
    dumped = json.dumps(
        cleaned, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
    )
    return hashlib.sha256(dumped.encode("utf-8")).hexdigest()


def _store_key(token: str) -> str:
    return KEY_PREFIX + hashlib.sha256(token.encode("utf-8")).hexdigest()


def _invalid(reason: str = "INTENT_INVALID", **details: Any) -> PermissionDeniedError:
    payload = {"reason": reason}
    payload.update({k: v for k, v in details.items() if v is not None})
    return PermissionDeniedError(
        message=_err("err.open_api.scope_denied", "该开放 API Key 无权执行此操作"),
        details=payload,
    )


def _redis_client(redis_client: Any = None):
    if redis_client is not None:
        return redis_client
    from jonex_core.common.cache import get_redis_client

    return get_redis_client()


async def issue_intent_record(
    *,
    tenant_id: str,
    key_id: str,
    action: str,
    payload_hash: str,
    ttl_seconds: Optional[int] = None,
    redis_client: Any = None,
    jti: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Tuple[str, dict[str, Any]]:
    """签发一次性令牌并写入 Redis；返回 (令牌原文, 记录)。"""
    if not tenant_id or not key_id or not action or not payload_hash:
        raise ValueError("tenant_id/key_id/action/payload_hash 均为必填")
    ttl = ttl_seconds if isinstance(ttl_seconds, int) and ttl_seconds > 0 else intent_ttl_seconds()
    moment = now or datetime.now(timezone.utc)
    expires_at = moment + timedelta(seconds=ttl)
    record_jti = jti or str(uuid4())
    record = {
        "jti": record_jti,
        "tenant_id": tenant_id,
        "key_id": key_id,
        "action": action,
        "payload_hash": payload_hash,
        "issued_at": moment.isoformat(),
        "expires_at": expires_at.isoformat(),
    }
    # 令牌 = yxi_<jti>.<随机段>：jti 可被审计安全记录，随机段才是凭据原文。
    token = f"{TOKEN_PREFIX}{record_jti}.{secrets.token_urlsafe(32)}"
    client = _redis_client(redis_client)
    try:
        await client.set(
            _store_key(token),
            json.dumps(record, ensure_ascii=False),
            ex=ttl,
        )
    finally:
        if redis_client is None and hasattr(client, "aclose"):
            await client.aclose()
    return token, record


async def issue_intent_token(
    *,
    tenant_id: str,
    key_id: str,
    action: str,
    payload: Any = None,
    payload_hash: Optional[str] = None,
    ttl_seconds: Optional[int] = None,
    redis_client: Any = None,
    jti: Optional[str] = None,
    now: Optional[datetime] = None,
) -> str:
    """签发一次性 IntentToken，返回令牌原文。"""
    digest = payload_hash or intent_payload_hash(payload if payload is not None else {})
    token, _ = await issue_intent_record(
        tenant_id=tenant_id,
        key_id=key_id,
        action=action,
        payload_hash=digest,
        ttl_seconds=ttl_seconds,
        redis_client=redis_client,
        jti=jti,
        now=now,
    )
    return token


async def _consume_from_redis(client: Any, key: str) -> Any:
    """原子读取并删除（GET+DEL）；不支持 eval 的客户端退化为 get/delete。"""
    try:
        return await client.eval(_DELETE_LUA, 1, key)
    except AttributeError:
        value = await client.get(key)
        if value is not None:
            await client.delete(key)
        return value


async def consume_intent_token(
    token: Any,
    *,
    tenant_id: str,
    key_id: str,
    action: str,
    payload: Any = None,
    payload_hash: Optional[str] = None,
    redis_client: Any = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """校验并消费一次性令牌；成功返回记录（含 jti），失败抛 403 SCOPE_DENIED。"""
    if token is None or (isinstance(token, str) and not token.strip()):
        raise _invalid("INTENT_REQUIRED")
    if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX):
        raise _invalid("INTENT_INVALID")
    token = token.strip()
    client = _redis_client(redis_client)
    try:
        raw = await _consume_from_redis(client, _store_key(token))
    except Exception:  # noqa: BLE001 - 安全令牌存储异常按 fail-closed 拒绝
        raise _invalid("INTENT_INVALID")
    finally:
        if redis_client is None and hasattr(client, "aclose"):
            await client.aclose()
    if raw is None:
        raise _invalid("INTENT_INVALID")
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    try:
        record = json.loads(raw)
    except (TypeError, ValueError):
        raise _invalid("INTENT_INVALID")
    if not isinstance(record, dict):
        raise _invalid("INTENT_INVALID")
    expected_hash = payload_hash or intent_payload_hash(payload if payload is not None else {})
    if (
        record.get("tenant_id") != tenant_id
        or record.get("key_id") != key_id
        or record.get("action") != action
        or record.get("payload_hash") != expected_hash
    ):
        raise _invalid("INTENT_INVALID")
    expires_raw = record.get("expires_at")
    try:
        expires = datetime.fromisoformat(str(expires_raw).replace("Z", "+00:00"))
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        raise _invalid("INTENT_INVALID")
    moment = now or datetime.now(timezone.utc)
    if expires <= moment:
        raise _invalid("INTENT_INVALID")
    if not record.get("jti"):
        raise _invalid("INTENT_INVALID")
    return {
        "jti": record["jti"],
        "tenant_id": record["tenant_id"],
        "key_id": record["key_id"],
        "action": record["action"],
        "payload_hash": record["payload_hash"],
        "expires_at": record["expires_at"],
    }


def extract_intent_jti(token: Any) -> Optional[str]:
    """从令牌中解析 jti 供审计记录（绝不记录令牌原文）。"""
    if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX):
        return None
    body = token[len(TOKEN_PREFIX):]
    if "." not in body:
        return None
    jti = body.split(".", 1)[0].strip()
    if not jti or len(jti) > 64:
        return None
    return jti


def extract_intent_token(request: Any, data: Optional[dict[str, Any]] = None) -> Any:
    """从请求取令牌：网关注入的 data / 可信 context，兜底原始请求头。"""
    if isinstance(data, dict) and data.get("intent_token"):
        return data.get("intent_token")
    context = getattr(request, "context", None) or {}
    if context.get("open_api_intent_token"):
        return context.get("open_api_intent_token")
    headers = getattr(request, "headers", None)
    if headers:
        try:
            token = headers.get(HEADER_NAME) or headers.get(HEADER_NAME.lower())
        except Exception:  # noqa: BLE001 - 非映射请求头按缺失处理
            token = None
        if token:
            return token
    return None


async def require_intent_token(
    request: Any,
    data: Optional[dict[str, Any]],
    *,
    action: str,
    payload: Optional[Any] = None,
    redis_client: Any = None,
) -> Optional[dict[str, Any]]:
    """对触发范围内的动作强制校验 IntentToken；成功后把 jti 写入 context 供审计。"""
    if not intent_required_for_action(action):
        return None
    context = getattr(request, "context", None) or {}
    tenant_id = str(getattr(request, "tenant_id", "") or context.get("tenant_id") or "")
    key_id = str(context.get("open_api_key_id") or "")
    token = extract_intent_token(request, data)
    record = await consume_intent_token(
        token,
        tenant_id=tenant_id,
        key_id=key_id,
        action=action,
        payload=payload if payload is not None else (data or {}),
        redis_client=redis_client,
    )
    if isinstance(getattr(request, "context", None), dict):
        request.context["open_api_intent_jti"] = record["jti"]
    try:
        from jonex_core.common.audit import set_audit_intent_jti

        set_audit_intent_jti(record["jti"])
    except Exception:  # noqa: BLE001 - 审计上下文补全失败不影响业务
        pass
    return record


__all__ = [
    "DEFAULT_TTL_SECONDS",
    "HEADER_NAME",
    "INTENT_REQUIRED_ACTIONS",
    "INTENT_REQUIRED_PERMISSIONS",
    "TOKEN_PREFIX",
    "TTL_ENV",
    "consume_intent_token",
    "extract_intent_jti",
    "extract_intent_token",
    "intent_payload_hash",
    "intent_required_for_action",
    "intent_ttl_seconds",
    "issue_intent_record",
    "issue_intent_token",
    "require_intent_token",
]
