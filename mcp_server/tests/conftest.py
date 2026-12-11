#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""MCP Server test fixtures — mock HTTP client and auth context.

This conftest also unifies dual-import paths: mcp_server internals (rate_limit.py,
tools.py, app.py) use ``from auth import ...``, while external test files use
``from mcp_server.auth import ...``.  Without unification these resolve to two
separate module objects, each with its own ``ContextVar`` — so context injections
from tests never reach production code.  Force them into the same ``sys.modules``
slot so ``McpAuthContext.set()`` in a test is visible to ``McpAuthContext.get()``
inside rate_limit.py.
"""

import os
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

# Ensure project root AND mcp_server/ are on sys.path.
_project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_mcp_server_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _path in (_project_root, _mcp_server_dir):
    if _path not in sys.path:
        sys.path.insert(0, _path)

# ── Unify dual import paths ────────────────────────────────────────────────
# mcp_server source files import ``from auth import McpAuthContext`` (plain
# top-level module) while tests import ``from mcp_server.auth import
# McpAuthContext`` (package-qualified).  If we don't force alias them they
# become two different module objects with independent ContextVar slots and
# test-side contextvar injections silently miss the runtime code.
if "auth" not in sys.modules:
    import mcp_server.auth
    sys.modules["auth"] = mcp_server.auth

# 拆包后子模块也要统一：``from auth.context import ...`` 与
# ``mcp_server.auth.context`` 若各执行一次，会各自持有独立的 ContextVar。
_auth_pkg = sys.modules["auth"]
for _sub in ("context", "key", "middleware", "guards", "gate"):
    sys.modules.setdefault(f"auth.{_sub}", getattr(_auth_pkg, _sub))

# 单层注册后 tools.py 通过 ``from registry import register_tool`` 注册工具；
# 若 registry / tools 也出现双模块对象，装饰器会跑两遍，后注册者被 SDK 静默丢弃。
# 统一别名，保证 ``import tools`` 与 ``mcp_server.tools`` 是同一模块。
if "registry" not in sys.modules:
    import mcp_server.registry
    sys.modules["registry"] = mcp_server.registry
if "tools" not in sys.modules:
    import mcp_server.tools
    sys.modules["tools"] = mcp_server.tools


# ── Deterministic secret env ───────────────────────────────────────────────
# crypto._current_hash_secret() 优先读 MCP_KEY_SECRET，未设置才回退
# JWT_SECRET，且每次调用现读进程环境、无缓存。因此开发者机器上导出
# MCP_KEY_SECRET（如 source deploy/.env.mcp）会改变所有哈希的盐，令黄金值
# 用例对不上；而完全干净的环境又会让依赖「至少有一个盐」的鉴权用例报错。
# 这里为每个用例钉死一对基线值，套件不再受宿主环境影响；需要特定盐的用例
# 仍可用 monkeypatch 覆盖。
_TEST_JWT_SECRET = "test_secret_for_crypto"


@pytest.fixture(autouse=True)
def _pin_mcp_secrets(monkeypatch):
    """隔离 crypto 的盐来源：清掉 MCP_KEY_SECRET(*) 并钉住 JWT_SECRET。"""
    for _name in ("MCP_KEY_SECRET", "MCP_KEY_SECRET_LEGACY"):
        monkeypatch.delenv(_name, raising=False)
    monkeypatch.setenv("JWT_SECRET", _TEST_JWT_SECRET)


@pytest.fixture(autouse=True)
def _pin_startup_guard(monkeypatch):
    """隔离启动配置守卫：宿主导出的逃生阀不能让 fail-closed 用例假通过。"""
    monkeypatch.delenv("ALLOW_INSECURE_MCP_CONFIG", raising=False)


@pytest.fixture
def mock_http_client():
    """Return a mock ``httpx.AsyncClient`` pre-configured to return 200 OK."""
    client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"success": True, "data": {}}
    mock_resp.raise_for_status = MagicMock()
    client.post = AsyncMock(return_value=mock_resp)
    return client


@pytest.fixture
def mock_auth_context():
    """Inject a valid ``McpAuthContext`` into the contextvar and clean up after.

    Returns the context object; resets the contextvar after the test.
    """
    from mcp_server.auth import McpAuthContext

    ctx = McpAuthContext(
        key_id="test-key-001",
        tenant_id="tenant_jonex_demo",
        allowed_kb_ids=["kb_001", "kb_002"],
        service_permissions={"svc-1": "call"},
        write_grants=[],
    )
    token = McpAuthContext.set(ctx)
    yield ctx
    McpAuthContext.reset(token)


@pytest.fixture
def sample_record():
    """统一 MCP Key 记录（platform.mcp_keys 查询结果，无写入授权）。"""
    return {
        "id": "k1",
        "tenant_id": "tenant_jonex_demo",
        "allowed_kb_ids": ["kb_001"],
        "space_id": None,
        "write_grants": None,
    }


@pytest.fixture
def sample_record_all_kb():
    """统一 MCP Key 记录（allowed_kb_ids 为空 = 全 KB 放行）。"""
    return {
        "id": "k1",
        "tenant_id": "tenant_jonex_demo",
        "allowed_kb_ids": [],
        "space_id": None,
        "write_grants": None,
    }


@pytest.fixture
def mock_require_mcp_auth(mock_auth_context):
    """Patch ``require_mcp_auth`` to return ``mock_auth_context`` without DB lookup."""
    from unittest.mock import patch

    with patch(
        "mcp_server.auth.require_mcp_auth",
        return_value=mock_auth_context,
    ):
        yield mock_auth_context


@pytest.fixture
def mock_require_kb_scope():
    """Patch ``require_kb_scope`` to be a no-op (scope always allowed)."""
    from unittest.mock import patch

    with patch("mcp_server.auth.require_kb_scope"):
        yield


@pytest.fixture
def mock_service_scope_db():
    """No-op 保留 fixture（服务级权限现由 ctx.service_permissions 承载）。

    ``_check_service_scope`` 不再查 DB，直接读 auth.service_permissions；
    服务级权限由 ``mock_auth_context`` 的 service_permissions 提供，故此处
    无需再 patch get_pool / get_service_permission_level。保留签名以兼容既有测试。
    """
    yield


@pytest.fixture
def fake_key_plaintext():
    """Return a fixed test plaintext for MCP Key crypto tests."""
    return "yxm_test_fake_plaintext_key_abcdef123456"


@pytest.fixture
def fake_key_hash():
    """Return a pre-computed hash of ``fake_key_plaintext`` for verify tests.

    The plaintext is ``yxm_test_fake_plaintext_key_abcdef123456``, hashed with
    ``JWT_SECRET=test_secret_for_crypto`` using HMAC-SHA256.
    """
    import hashlib
    import hmac

    secret = b"test_secret_for_crypto"
    plaintext = "yxm_test_fake_plaintext_key_abcdef123456"
    return hmac.new(secret, plaintext.encode(), hashlib.sha256).hexdigest()
