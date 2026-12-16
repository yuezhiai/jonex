"""MCP 上下文可信化闸门单测。

覆盖上下文一致性、Key 状态、目标空间/KB/服务授权、存量 Key fail-closed、
审计落点与执行入口接线。依赖全部 monkeypatch，不打真实 DB。
"""
from __future__ import annotations

import asyncio

import pytest

from capabilities.knowledge_base import capability as capability_mod
from capabilities.knowledge_base.services import mcp_context_guard as guard_mod
from jonex_core.capability.models import CapabilityRequest
from jonex_core.common.exceptions import InvalidApiKeyError, PermissionDeniedError
from jonex_core.common.tenant_status import MCP_KEY_AUTHORIZATION_SQL

TENANT = "tenant_jonex_demo"
SPACE = "space-1"
KB = "kb-1"
KB2 = "kb-2"
SERVICE = "svc-1"
DOC = "doc-1"
KEY = "key-1"


def _authz(**overrides):
    data = {
        "space_id": SPACE,
        "allowed_kb_ids": [],
        "write_kb_ids": {KB},
        "service_permissions": {SERVICE: "call"},
    }
    data.update(overrides)
    return data


class _Env:
    def __init__(self):
        self.authz = _authz()
        self.kb_spaces = {KB: SPACE, KB2: SPACE}
        self.service_spaces = {SERVICE: SPACE}
        self.document_targets = {DOC: (KB, SPACE)}
        self.audits = []
        self.authz_error = None

    async def fake_authz(self, *, tenant_id, mcp_key_id, session=None):
        if self.authz_error is not None:
            raise self.authz_error
        return self.authz

    async def fake_kb_space(self, tenant_id, kb_id):
        return self.kb_spaces.get(kb_id)

    async def fake_service_space(self, tenant_id, service_id):
        return self.service_spaces.get(service_id)

    async def fake_document_target(self, tenant_id, document_id):
        return self.document_targets.get(document_id)


@pytest.fixture
def env(monkeypatch):
    e = _Env()

    def fake_audit(entry):
        e.audits.append(entry)

    monkeypatch.setattr(guard_mod, "get_mcp_key_authorization", e.fake_authz)
    monkeypatch.setattr(guard_mod, "fetch_kb_space", e.fake_kb_space)
    monkeypatch.setattr(guard_mod, "fetch_service_space", e.fake_service_space)
    monkeypatch.setattr(guard_mod, "fetch_document_target", e.fake_document_target)
    monkeypatch.setattr(guard_mod, "schedule_emit", fake_audit)
    return e


def _run(context, *, action="search_mix", data=None, is_write=False):
    asyncio.run(
        guard_mod.enforce_mcp_context(
            tenant_id=TENANT,
            context=context,
            action=action,
            data=data or {"service_id": SERVICE, "knowledge_base_ids": [KB]},
            is_write=is_write,
        )
    )


def _mcp_context(**overrides):
    data = {"mcp_key_id": KEY, "source": "mcp"}
    data.update(overrides)
    return data


# ── A. 正常路径 ─────────────────────────────────────────────────────


def test_valid_retrieval_passes(env):
    _run(_mcp_context())


def test_valid_write_passes(env):
    _run(
        _mcp_context(),
        action="upload_document",
        data={"knowledge_base_id": KB},
        is_write=True,
    )


def test_empty_whitelist_means_unrestricted_within_space(env):
    """allowed_kb_ids 为空 = 不限：空间内其它库同样可读。"""
    _run(_mcp_context(), data={"knowledge_base_ids": [KB, KB2]})


def test_internal_check_action_without_source_passes(env):
    """get_service 是内部前置调用：有 Key、无 source，仍复核服务授权。"""
    _run(_mcp_context(source=None), action="get_service", data={"service_id": SERVICE})


def test_non_mcp_request_untouched(env):
    _run({}, action="search", data={"knowledge_base_id": KB})
    assert env.audits == []


# ── B. 异常路径 ─────────────────────────────────────────────────────


def test_source_mcp_without_key_rejected(env):
    with pytest.raises(InvalidApiKeyError):
        _run({"source": "mcp"})
    assert env.audits[0]["request_params"]["reason"] == "missing_key"


def test_key_without_source_rejected_outside_internal_actions(env):
    with pytest.raises(InvalidApiKeyError):
        _run({"mcp_key_id": KEY})
    assert env.audits[0]["request_params"]["reason"] == "source_mismatch"


def test_unknown_or_cross_tenant_key_rejected(env):
    env.authz = None
    with pytest.raises(InvalidApiKeyError):
        _run(_mcp_context())
    assert env.audits[0]["request_params"]["reason"] == "key_unavailable"


def test_authorization_lookup_failure_fails_closed(env):
    env.authz_error = RuntimeError("db down")
    with pytest.raises(InvalidApiKeyError):
        _run(_mcp_context())
    assert env.audits[0]["request_params"]["reason"] == "lookup_failed"


def test_legacy_key_without_space_rejected(env):
    env.authz = _authz(space_id=None)
    with pytest.raises(PermissionDeniedError):
        _run(_mcp_context())
    assert env.audits[0]["request_params"]["reason"] == "key_space_missing"


def test_cross_space_kb_rejected(env):
    env.kb_spaces[KB] = "space-2"
    with pytest.raises(PermissionDeniedError):
        _run(_mcp_context(), data={"knowledge_base_ids": [KB]})
    assert env.audits[0]["request_params"]["reason"] == "kb_space_mismatch"


def test_kb_outside_whitelist_rejected(env):
    env.authz = _authz(allowed_kb_ids=[KB2])
    with pytest.raises(PermissionDeniedError):
        _run(_mcp_context(), data={"knowledge_base_ids": [KB]})
    assert env.audits[0]["request_params"]["reason"] == "kb_not_whitelisted"


def test_multi_kb_with_one_unauthorized_rejects_whole_request(env):
    """多 KB 混入越权库：整单拒绝，不返回部分结果。"""
    env.authz = _authz(allowed_kb_ids=[KB])
    with pytest.raises(PermissionDeniedError):
        _run(_mcp_context(), data={"knowledge_base_ids": [KB, KB2]})
    assert env.audits[0]["request_params"]["reason"] == "kb_not_whitelisted"


def test_write_kb_not_in_grants_rejected(env):
    env.authz = _authz(write_kb_ids=set())
    with pytest.raises(PermissionDeniedError):
        _run(
            _mcp_context(),
            action="upload_document",
            data={"knowledge_base_id": KB},
            is_write=True,
        )
    assert env.audits[0]["request_params"]["reason"] == "kb_not_writable"


def test_service_not_granted_rejected(env):
    env.authz = _authz(service_permissions={})
    with pytest.raises(PermissionDeniedError):
        _run(_mcp_context())
    assert env.audits[0]["request_params"]["reason"] == "service_not_granted"


def test_service_in_another_space_rejected(env):
    env.service_spaces[SERVICE] = "space-2"
    with pytest.raises(PermissionDeniedError):
        _run(_mcp_context())
    assert env.audits[0]["request_params"]["reason"] == "service_space_mismatch"


def test_document_in_another_space_rejected(env):
    env.document_targets[DOC] = (KB2, "space-2")
    with pytest.raises(PermissionDeniedError):
        _run(
            _mcp_context(),
            action="read_source",
            data={"document_id": DOC},
        )
    assert env.audits[0]["request_params"]["reason"] == "kb_space_mismatch"


def test_unresolvable_document_rejected(env):
    with pytest.raises(PermissionDeniedError):
        _run(
            _mcp_context(),
            action="read_source",
            data={"document_id": "doc-missing"},
        )
    assert env.audits[0]["request_params"]["reason"] == "unresolved_target"


def test_request_without_any_target_rejected(env):
    with pytest.raises(PermissionDeniedError):
        _run(_mcp_context(), data={"query": "x"})
    assert env.audits[0]["request_params"]["reason"] == "missing_target"


def test_explicit_space_mismatch_rejected(env):
    with pytest.raises(PermissionDeniedError):
        _run(
            _mcp_context(),
            action="list_services",
            data={"space_id": "space-2"},
        )
    assert env.audits[0]["request_params"]["reason"] == "cross_space"


def test_audit_entry_shape(env):
    """审计记录带租户、Key、action、目标 KB 与原因，可追溯。"""
    env.authz = _authz(allowed_kb_ids=[KB2])
    with pytest.raises(PermissionDeniedError):
        _run(_mcp_context(), data={"knowledge_base_ids": [KB]})
    entry = env.audits[0]
    assert entry["action"] == "mcp.access_denied"
    assert entry["outcome"] == "FAILED"
    assert entry["tenant_id"] == TENANT
    params = entry["request_params"]
    assert params["mcp_key_id"] == KEY
    assert params["action"] == "search_mix"
    assert params["knowledge_base_ids"] == [KB]
    assert params["reason"] == "kb_not_whitelisted"


# ── 执行入口接线 ───────────────────────────────────────────────────


def _request(data, *, action="search", context=None):
    return CapabilityRequest(
        tenant_id=TENANT,
        capability_id="business.knowledge_base.v1",
        payload={"action": action, "data": dict(data)},
        request_id="req-mcp-context-guard",
        context=context,
    )


def _bare_capability(action="search"):
    cap = object.__new__(capability_mod.KnowledgeBaseCapability)

    async def _handler(_request, _data):
        return {"results": []}

    async def _noop(*_args, **_kwargs):
        return None

    cap._dispatch = {action: _handler}
    cap._record_search_request = _noop
    return cap


def test_execute_rejects_unavailable_mcp_key_before_dispatch(env, monkeypatch):
    """入口接线：guard 在 handler 之前执行，失败直接回错误信封。"""
    env.authz = None
    from capabilities.knowledge_base.services import (
        classification_access_guard as classification_mod,
    )
    from capabilities.knowledge_base.services import (
        space_permission_service as space_perm_mod,
    )

    async def _passthrough_guard(tenant_id, actor, action, data, **_kwargs):
        return data

    async def _not_admin(*_args, **_kwargs):
        return False

    monkeypatch.setattr(
        classification_mod, "guard_capability_request", _passthrough_guard
    )
    monkeypatch.setattr(space_perm_mod, "is_tenant_admin", _not_admin)

    resp = asyncio.run(
        _bare_capability().execute(
            _request(
                {"knowledge_base_ids": [KB]},
                context={"mcp_key_id": KEY, "source": "mcp"},
            )
        )
    )

    assert resp.success is False
    assert resp.code == 3002


# ── 内核 SQL 口径 ───────────────────────────────────────────────────


def test_authorization_sql_covers_key_state_and_tenant():
    """Key 状态与租户 active 必须在同一条 SQL 内判定。"""
    sql = str(MCP_KEY_AUTHORIZATION_SQL)
    assert "k.tenant_id = :tenant_id" in sql
    assert "k.revoked_at IS NULL" in sql
    assert "k.disabled_at IS NULL" in sql
    assert "k.is_deleted = 0" in sql
    assert "k.expires_at" in sql
    assert "t.status = 1" in sql
