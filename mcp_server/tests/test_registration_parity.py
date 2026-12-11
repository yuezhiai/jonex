#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""单层注册一致性回归。

包装层删除后，``tools.py`` 的 handler 就是唯一签名源。本文件锁定三件事：

1. 注册对象与 handler 对象同一（不存在第二处需要同步的签名/转调）；
2. 原先由包装层承担的 16 个参数契约已迁到 handler，且 ``tools/list`` schema 不变：
   - 7 个 ``knowledge_base_ids`` 用 ``Any`` 接收原始值（不能被 SDK 补成 string）；
   - 6 个严格整数用 ``Annotated[Any, WithJsonSchema]``（非法值仍走 -32602）；
   - ``submit_search_feedback`` 3 个可选项默认空串（保持对外 default=""）。
3. 任何工具都不暴露 ``tenant_id`` 参数。
"""
import importlib.util
import inspect
import os
import sys
from pathlib import Path
from typing import Any

_project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

from mcp_server import tools as mcp_tools  # noqa: E402
from registry import mcp  # noqa: E402

_KB_IDS_TOOLS = (
    "list_ontology_entity_types",
    "list_ontology_instances",
    "expand_ontology_neighbors",
    "list_wiki_topics",
    "list_wiki_pages",
    "expand_wiki_links",
    "list_wiki_claims",
)

_STRICT_INT_PARAMS = {
    "expand_ontology_neighbors": {
        "depth": {"type": "integer", "default": 1, "title": "Depth"},
        "limit": {"type": "integer", "default": 50, "title": "Limit"},
    },
    "list_ontology_instances": {
        "page": {"type": "integer", "default": 1, "title": "Page"},
        "page_size": {"type": "integer", "default": 20, "title": "Page Size"},
    },
    "read_wiki_page": {
        "offset": {"type": "integer", "default": 0, "title": "Offset"},
        "max_chars": {"type": "integer", "default": 12000, "title": "Max Chars"},
    },
    "list_wiki_pages": {
        "page": {"type": "integer", "default": 1, "title": "Page"},
        "page_size": {"type": "integer", "default": 20, "title": "Page size"},
    },
    "expand_wiki_links": {
        "depth": {"type": "integer", "default": 1, "title": "Depth"},
        "limit": {"type": "integer", "default": 50, "title": "Limit"},
    },
    "list_wiki_claims": {
        "limit": {"type": "integer", "default": 200, "title": "Limit"},
    },
    "search_ontology": {"top_k": {"type": "integer", "default": 5, "title": "Top K"}},
    "search_deep": {"top_k": {"type": "integer", "default": 5, "title": "Top K"}},
    "search_llmwiki": {"top_k": {"type": "integer", "default": 5, "title": "Top K"}},
    "search_mix": {"top_k": {"type": "integer", "default": 5, "title": "Top K"}},
    "generate_upload_url": {
        "file_size": {"type": "integer", "default": 0, "title": "File Size"},
    },
    "submit_search_feedback": {
        "version": {"type": "integer", "default": 1, "title": "Version"},
    },
    "ask_data": {"offset": {"type": "integer", "default": 0, "title": "Offset"}},
    "ask_metric": {
        "limit": {"type": "integer", "default": 0, "title": "Limit"},
        "offset": {"type": "integer", "default": 0, "title": "Offset"},
    },
}

# 每个工具构造合法调用所需的最小参数，用于验证严格整数参数保留原始值。
_MINIMAL_ARGS = {
    "expand_ontology_neighbors": {"service_id": "svc-1"},
    "list_ontology_instances": {"service_id": "svc-1"},
    "read_wiki_page": {
        "service_id": "svc-1",
        "knowledge_base_id": "kb-1",
        "path": "p.md",
    },
    "list_wiki_pages": {"service_id": "svc-1"},
    "expand_wiki_links": {"service_id": "svc-1"},
    "list_wiki_claims": {"service_id": "svc-1"},
    "search_ontology": {"service_id": "svc-1", "query": "q"},
    "search_deep": {"service_id": "svc-1", "query": "q"},
    "search_llmwiki": {"service_id": "svc-1", "query": "q"},
    "search_mix": {"service_id": "svc-1", "query": "q"},
    "generate_upload_url": {
        "service_id": "svc-1",
        "knowledge_base_id": "kb-1",
        "file_name": "a.pdf",
    },
    "submit_search_feedback": {
        "request_id": "r-1",
        "service_id": "svc-1",
        "feedback_type": "like",
    },
    "ask_data": {"service_id": "svc-1", "question": "q"},
    "ask_metric": {"service_id": "svc-1", "question": "q"},
}

_OPTIONAL_FEEDBACK_PARAMS = ("feedback_reason", "feedback_comment", "operation_id")


def _registered_tools() -> list:
    return mcp._tool_manager.list_tools()


def test_every_registered_tool_is_the_handler_object():
    """注册到 FastMCP 的函数必须就是 tools.py 中的 handler（单层注册）。"""
    registered = {tool.name: tool.fn for tool in _registered_tools()}
    marked = {
        name
        for name in dir(mcp_tools)
        if getattr(getattr(mcp_tools, name), "__mcp_tool_name__", None)
    }

    assert set(registered) == marked
    assert len(registered) == 25
    for name, fn in registered.items():
        assert fn is getattr(mcp_tools, name)


def _kernel_public_tool_names() -> frozenset[str]:
    """按文件路径加载内核常量，不触发 jonex_core.common 包的重依赖初始化。"""
    path = Path(_project_root) / "jonex_core" / "common" / "mcp_tool_names.py"
    spec = importlib.util.spec_from_file_location("_mcp_tool_names_contract", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.MCP_PUBLIC_TOOL_NAMES


def test_registered_tools_match_kernel_namespace_contract():
    """注册的工具集必须与内核公开清单逐名一致；增删/改名时两处同步。"""
    registered = {tool.name for tool in _registered_tools()}
    assert registered == _kernel_public_tool_names()


def test_knowledge_base_ids_keeps_raw_value():
    """7 个知识库选择参数必须用 Any，SDK 不得补成 string。"""
    for name in _KB_IDS_TOOLS:
        param = inspect.signature(getattr(mcp_tools, name)).parameters["knowledge_base_ids"]
        assert param.annotation is Any, f"{name}.knowledge_base_ids 注解应为 Any"
        assert param.default is None


def test_strict_integer_params_keep_integer_schema():
    """6 个严格整数参数在 tools/list 中仍是 integer，且拒绝 lax 转换。"""
    registered = {tool.name: tool for tool in _registered_tools()}

    for tool_name, expected in _STRICT_INT_PARAMS.items():
        schema = registered[tool_name].parameters["properties"]
        for param_name, expected_schema in expected.items():
            assert schema[param_name] == expected_schema, (
                f"{tool_name}.{param_name} schema 漂移: {schema[param_name]}"
            )

    from mcp.server.fastmcp.utilities.func_metadata import func_metadata

    meta = func_metadata(mcp_tools.expand_ontology_neighbors)
    parsed = meta.arg_model.model_validate(
        {
            "service_id": "svc-1",
            "knowledge_base_id": "kb-1",
            "entity_type": "设备",
            "canonical_name": "A",
            "depth": "2",
        }
    )
    assert parsed.depth == "2", "raw 值必须留给 handler 严格校验"


def test_every_strict_integer_param_keeps_raw_value():
    """所有严格整数参数都必须把原始值交给 handler，不能被 lax 模式转换。"""
    from mcp.server.fastmcp.utilities.func_metadata import func_metadata

    for tool_name, params in _STRICT_INT_PARAMS.items():
        meta = func_metadata(getattr(mcp_tools, tool_name))
        for param_name in params:
            payload = dict(_MINIMAL_ARGS[tool_name])
            payload[param_name] = "3"
            parsed = meta.arg_model.model_validate(payload)
            assert getattr(parsed, param_name) == "3", (
                f"{tool_name}.{param_name} 被 SDK 转换，handler 无法严格校验"
            )


def test_feedback_optional_params_keep_empty_string_defaults():
    """submit_search_feedback 的可选项默认空串，handler 内部按未提供处理。"""
    params = inspect.signature(mcp_tools.submit_search_feedback).parameters
    for name in _OPTIONAL_FEEDBACK_PARAMS:
        assert params[name].annotation is str, f"{name} 注解应为 str"
        assert params[name].default == "", f"{name} 默认值应为空串"


def test_every_tool_has_title_and_readonly_annotation():
    """25 个工具都有 title 与 ToolAnnotations；写操作 3 个标非只读。"""
    write_tools = {
        "confirm_upload",
        "generate_upload_url",
        "submit_search_feedback",
    }
    tools = _registered_tools()

    assert len(tools) == 25
    for tool in tools:
        assert tool.title, f"{tool.name} 缺 title"
        assert tool.annotations is not None, f"{tool.name} 缺 annotations"
        assert tool.annotations.readOnlyHint is (tool.name not in write_tools), tool.name
        if tool.name in write_tools:
            assert tool.annotations.destructiveHint is False, tool.name


def test_no_tool_exposes_tenant_id():
    offenders = [
        tool.name
        for tool in _registered_tools()
        if "tenant_id" in (tool.parameters.get("properties") or {})
    ]
    assert offenders == []
