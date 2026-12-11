#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""tools/list 全量 golden 快照回归。

用 SDK 自带的内存传输（``create_connected_server_and_client_session``）走真实
JSON-RPC 链路，把 25 个工具的完整定义（``name`` / ``description`` / ``inputSchema``）
与 ``tests/golden/tools-list.json`` 逐字段比对。

这是注册层重构（单层注册 / 删包装 / 迁移注解）的先决闸门：任何 ``inputSchema``、
公开描述或工具顺序的静默漂移都会在这里先红，而不是等到线上客户端发现契约变化。

刷新 golden（确认变更符合预期后执行）::

    UPDATE_TOOLS_LIST_GOLDEN=1 .venv/bin/python -m pytest tests/test_tools_list_snapshot.py

注意：
- ``JWT_SECRET`` 仅在 import ``app`` 期间临时设置（app 启动守卫只读校验），
  与 ``test_tool_error_wire_format.py`` 的做法一致，避免污染其它测试基线。
- 会话在测试内部 ``async with`` 打开；pytest-asyncio 的 fixture 与测试可能落在
  不同 task，anyio 的 cancel scope 不允许跨 task 退出。
"""
import json
import os
import sys
from pathlib import Path

import pytest

_project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

_JWT_SECRET_ADDED = not os.environ.get("JWT_SECRET")
if _JWT_SECRET_ADDED:
    os.environ["JWT_SECRET"] = "e2e_tools_list_snapshot_5c1d8e2f"
# app.py 模块级 assert_startup_config 要求 INTERNAL_API_KEY / MCP_KEY_SECRET 非空；
# 本文件只验证工具清单快照，与启动配置无关，导入期用逃生阀跳过。仅临时设置。
_STARTUP_GUARD_ADDED = not os.environ.get("ALLOW_INSECURE_MCP_CONFIG")
if _STARTUP_GUARD_ADDED:
    os.environ["ALLOW_INSECURE_MCP_CONFIG"] = "1"

import app as mcp_app  # noqa: E402
from mcp.shared.memory import create_connected_server_and_client_session  # noqa: E402

if _JWT_SECRET_ADDED:
    os.environ.pop("JWT_SECRET", None)
if _STARTUP_GUARD_ADDED:
    os.environ.pop("ALLOW_INSECURE_MCP_CONFIG", None)

_GOLDEN_PATH = Path(__file__).parent / "golden" / "tools-list.json"
_UPDATE_ENV = "UPDATE_TOOLS_LIST_GOLDEN"


def _dump_tools(tools) -> list[dict]:
    """把 SDK Tool 对象转成稳定的 JSON 结构（字段齐全、顺序固定）。"""
    return [tool.model_dump(mode="json", exclude_none=True) for tool in tools]


async def _fetch_tools_payload() -> list[dict]:
    async with create_connected_server_and_client_session(mcp_app.mcp) as client:
        result = await client.list_tools()
    return _dump_tools(result.tools)


def _load_golden() -> list[dict]:
    with _GOLDEN_PATH.open(encoding="utf-8") as fh:
        return json.load(fh)


def _write_golden(payload: list[dict]) -> None:
    _GOLDEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _GOLDEN_PATH.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


async def test_tools_list_matches_golden():
    """25 个工具的完整定义与 golden 逐字段一致（含顺序）。"""
    payload = await _fetch_tools_payload()

    if os.environ.get(_UPDATE_ENV):
        _write_golden(payload)
        pytest.skip(f"已刷新 golden：{_GOLDEN_PATH}")

    assert payload == _load_golden(), (
        f"tools/list 与 golden 不一致。若变更为预期，执行 "
        f"`{_UPDATE_ENV}=1 .venv/bin/python -m pytest "
        f"tests/test_tools_list_snapshot.py` 刷新并评审 diff。"
    )


async def test_tools_list_has_expected_count_and_unique_names():
    """公开面固定 25 个工具，名字不重复。"""
    payload = await _fetch_tools_payload()
    names = [tool["name"] for tool in payload]

    assert len(names) == 25
    assert len(names) == len(set(names)), f"工具名重复：{names}"


async def test_no_tool_exposes_tenant_id_parameter():
    """任何工具的 inputSchema 都不得暴露 tenant_id（租户来自认证上下文）。"""
    payload = await _fetch_tools_payload()

    offenders = [
        tool["name"]
        for tool in payload
        if "tenant_id" in (tool.get("inputSchema", {}).get("properties") or {})
    ]
    assert offenders == [], f"以下工具暴露了 tenant_id 参数：{offenders}"
