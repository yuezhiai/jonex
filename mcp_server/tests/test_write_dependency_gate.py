#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""MCP 知识写入依赖校验测试。

契约：写 Key 调 ``generate_upload_url`` / ``confirm_upload`` 时，除已有的
租户、Key 状态、``write_grants`` 校验外，还必须确认目标知识库的依赖项可用：

- KB 不存在/已软删/跨租户 → ``kb_not_found``
- KB 所属领域空间不存在/软删/非 active → ``space_disabled``
- KB 绑定了领域服务但没有任何启用中的服务 → ``service_disabled``
- KB 未绑定任何领域服务 → 视为不依赖服务，只判空间
- 依赖项查询异常 → fail-open（与 ``service_block_reason`` 口径一致）

失败统一走 MCP 扩展码 ``-32004``，``data`` 形如
``{"kb_id": "...", "reason": "space_disabled"}``。
"""
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from mcp.types import CallToolResult

_project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)


def _tool_error(result):
    """把 ``CallToolResult(isError=True)`` 还原成可断言的 McpToolError 形态。"""
    from mcp_server.tools import McpToolError

    assert isinstance(result, CallToolResult), f"expected CallToolResult, got {type(result)!r}"
    assert result.isError is True
    sc = result.structuredContent or {}
    data = sc.get("data") or {}
    err = McpToolError(sc["code"], sc["message"], data)
    if "status_code" in data:
        err.status_code = data["status_code"]
    return SimpleNamespace(value=err)


# ============================================================================
# 假连接池 —— write_target_block_reason 单条 fetchrow
# ============================================================================


class _Conn:
    def __init__(self, row=None, exc=None):
        self.row = row
        self.exc = exc
        self.calls = []

    async def fetchrow(self, sql, *args):
        self.calls.append((sql, args))
        if self.exc is not None:
            raise self.exc
        return self.row


class _Acquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return _Acquire(self.conn)


def _patch_pool(monkeypatch, conn):
    async def _fake_get_pool():
        return _Pool(conn)

    monkeypatch.setattr("mcp_server.auth.gate.get_pool", _fake_get_pool)


def _row(space_status="active", has_any_service=False, has_enabled_service=False):
    return {
        "space_id": "space-1",
        "space_status": space_status,
        "has_any_service": has_any_service,
        "has_enabled_service": has_enabled_service,
    }


# ============================================================================
# Block 1: write_target_block_reason 单元测试
# ============================================================================


@pytest.mark.asyncio
async def test_kb_missing_returns_kb_not_found(monkeypatch):
    from mcp_server.auth import write_target_block_reason

    _patch_pool(monkeypatch, _Conn(row=None))
    assert await write_target_block_reason("tenant_x", "kb-1") == "kb_not_found"


@pytest.mark.asyncio
async def test_space_disabled_returns_space_disabled(monkeypatch):
    from mcp_server.auth import write_target_block_reason

    _patch_pool(monkeypatch, _Conn(row=_row(space_status="disabled")))
    assert await write_target_block_reason("tenant_x", "kb-1") == "space_disabled"


@pytest.mark.asyncio
async def test_space_missing_returns_space_disabled(monkeypatch):
    """LEFT JOIN 查不到空间时 status 为 NULL，按空间停用拒绝（不暴露细节）。"""
    from mcp_server.auth import write_target_block_reason

    _patch_pool(monkeypatch, _Conn(row=_row(space_status=None)))
    assert await write_target_block_reason("tenant_x", "kb-1") == "space_disabled"


@pytest.mark.asyncio
async def test_kb_without_services_is_allowed(monkeypatch):
    """KB 未绑定任何领域服务 → 不依赖服务，只判空间。"""
    from mcp_server.auth import write_target_block_reason

    _patch_pool(
        monkeypatch,
        _Conn(row=_row(has_any_service=False, has_enabled_service=False)),
    )
    assert await write_target_block_reason("tenant_x", "kb-1") is None


@pytest.mark.asyncio
async def test_bound_services_all_disabled_returns_service_disabled(monkeypatch):
    from mcp_server.auth import write_target_block_reason

    _patch_pool(
        monkeypatch,
        _Conn(row=_row(has_any_service=True, has_enabled_service=False)),
    )
    assert await write_target_block_reason("tenant_x", "kb-1") == "service_disabled"


@pytest.mark.asyncio
async def test_at_least_one_enabled_service_is_allowed(monkeypatch):
    """KB 绑定两个服务、其中至少一个启用 → 放行。"""
    from mcp_server.auth import write_target_block_reason

    _patch_pool(
        monkeypatch,
        _Conn(row=_row(has_any_service=True, has_enabled_service=True)),
    )
    assert await write_target_block_reason("tenant_x", "kb-1") is None


@pytest.mark.asyncio
async def test_db_error_fails_open(monkeypatch):
    """依赖项查询异常 → 放行（与 service_block_reason 的 fail-open 一致）。"""
    from mcp_server.auth import write_target_block_reason

    _patch_pool(monkeypatch, _Conn(exc=RuntimeError("db down")))
    assert await write_target_block_reason("tenant_x", "kb-1") is None


@pytest.mark.asyncio
async def test_sql_predicates_stay_in_sync(monkeypatch):
    """谓词契约：空间匹配 + 启用口径必须写在 SQL 里，防止与能力层漂移。"""
    from mcp_server.auth import write_target_block_reason

    conn = _Conn(row=_row(has_any_service=True, has_enabled_service=True))
    _patch_pool(monkeypatch, conn)
    await write_target_block_reason("tenant_x", "kb-1")

    sql, args = conn.calls[0]
    assert "COALESCE(s.enabled, 1) <> 0" in sql
    assert "status = 'active'" in sql
    assert "s.space_id = ki.space_id" in sql
    assert "skb.is_deleted = 0" in sql
    assert args == ("tenant_x", "kb-1")


# ============================================================================
# Block 2: 写工具 handler 集成
# ============================================================================


def _write_ctx(kb_id="kb-1"):
    from mcp_server.auth import McpAuthContext

    return McpAuthContext(
        key_id="wk1",
        tenant_id="tenant_jonex_demo",
        write_grants=[{"kb": kb_id, "mode": "all", "directories": []}],
        allowed_kb_ids=[kb_id],
    )


@pytest.mark.asyncio
async def test_generate_upload_url_space_disabled_returns_32004():
    from mcp_server.auth import McpAuthContext
    from mcp_server.tools import generate_upload_url

    ctx = _write_ctx()
    token = McpAuthContext.set(ctx)
    try:
        with patch(
            "mcp_server.tools.write_target_block_reason",
            AsyncMock(return_value="space_disabled"),
        ):
            result = await generate_upload_url("svc-1", "kb-1", "test.pdf")
    finally:
        McpAuthContext.reset(token)

    err = _tool_error(result).value
    assert err.code == -32004
    assert err.message == "知识库所属领域空间已停用"
    assert err.data == {"kb_id": "kb-1", "reason": "space_disabled"}


@pytest.mark.asyncio
async def test_confirm_upload_service_disabled_returns_32004():
    from mcp_server.auth import McpAuthContext
    from mcp_server.tools import confirm_upload

    ctx = _write_ctx()
    token = McpAuthContext.set(ctx)
    try:
        with patch(
            "mcp_server.tools.write_target_block_reason",
            AsyncMock(return_value="service_disabled"),
        ):
            result = await confirm_upload(
                service_id="svc-1",
                file_name="test.pdf",
                storage_key="tenant/kb-1/doc-1/test.pdf",
                knowledge_base_id="kb-1",
            )
    finally:
        McpAuthContext.reset(token)

    err = _tool_error(result).value
    assert err.code == -32004
    assert err.message == "知识库关联的领域服务已停用"
    assert err.data == {"kb_id": "kb-1", "reason": "service_disabled"}


@pytest.mark.asyncio
async def test_confirm_upload_kb_not_found_returns_32004():
    from mcp_server.auth import McpAuthContext
    from mcp_server.tools import confirm_upload

    ctx = _write_ctx()
    token = McpAuthContext.set(ctx)
    try:
        with patch(
            "mcp_server.tools.write_target_block_reason",
            AsyncMock(return_value="kb_not_found"),
        ):
            result = await confirm_upload(
                service_id="svc-1",
                file_name="test.pdf",
                storage_key="tenant/kb-1/doc-1/test.pdf",
                knowledge_base_id="kb-1",
            )
    finally:
        McpAuthContext.reset(token)

    err = _tool_error(result).value
    assert err.code == -32004
    assert err.message == "知识库不存在或已删除"
    assert err.data == {"kb_id": "kb-1", "reason": "kb_not_found"}


@pytest.mark.asyncio
async def test_generate_upload_url_allowed_bypasses_to_gateway():
    from mcp_server.auth import McpAuthContext
    from mcp_server.tools import generate_upload_url

    expected = {"doc_id": "doc-1", "storage_key": "k", "upload_url": "u"}
    ctx = _write_ctx()
    token = McpAuthContext.set(ctx)
    try:
        with patch("mcp_server.tools.write_target_block_reason", AsyncMock(return_value=None)):
            with patch("mcp_server.tools.call_gateway", AsyncMock(return_value=expected)):
                result = await generate_upload_url("svc-1", "kb-1", "test.pdf")
    finally:
        McpAuthContext.reset(token)

    assert result == expected


@pytest.mark.asyncio
async def test_get_upload_status_does_not_check_write_dependencies():
    """get_upload_status 是状态查询，不纳入写入依赖校验。"""
    from mcp_server.auth import McpAuthContext
    from mcp_server.tools import get_upload_status

    gate = AsyncMock(return_value="space_disabled")
    ctx = _write_ctx()
    token = McpAuthContext.set(ctx)
    try:
        with patch("mcp_server.tools.write_target_block_reason", gate):
            with patch(
                "mcp_server.tools.call_gateway",
                AsyncMock(return_value={"status": "READY"}),
            ):
                result = await get_upload_status("svc-1", "doc-1")
    finally:
        McpAuthContext.reset(token)

    assert result == {"status": "READY"}
    gate.assert_not_called()


@pytest.mark.asyncio
async def test_gate_runs_after_write_scope():
    """不在写入授权范围的 KB 必须先在 require_write_scope 被拒，不触发依赖查询。"""
    from mcp_server.auth import McpAuthContext
    from mcp_server.tools import generate_upload_url

    gate = AsyncMock(return_value=None)
    ctx = McpAuthContext(
        key_id="wk1",
        tenant_id="tenant_jonex_demo",
        write_grants=[{"kb": "kb-other", "mode": "all", "directories": []}],
    )
    token = McpAuthContext.set(ctx)
    try:
        with patch("mcp_server.tools.write_target_block_reason", gate):
            result = await generate_upload_url("svc-1", "kb-1", "test.pdf")
    finally:
        McpAuthContext.reset(token)

    err = _tool_error(result).value
    assert err.code == -32002
    gate.assert_not_called()
