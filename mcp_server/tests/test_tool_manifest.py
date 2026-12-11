#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""tool_manifest.json 漂移校验与公开描述 lint。

manifest 是 ``tools/list`` 的紧凑摘要（name / title / 两个哈希 / readOnlyHint），
用于在不展开 43KB golden 快照的情况下发现公开契约漂移，并为后续平台级注册位
提供稳定版本号。

刷新 manifest（确认变更符合预期后执行）::

    UPDATE_TOOL_MANIFEST=1 .venv/bin/python -m pytest tests/test_tool_manifest.py
"""
import os
import sys

import pytest

_project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_mcp_server_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _path in (_project_root, _mcp_server_dir):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import tool_manifest as tm  # noqa: E402

_UPDATE_ENV = "UPDATE_TOOL_MANIFEST"


def _tool(
    *,
    name="demo",
    title="示例",
    description="返回：ok",
    schema=None,
    annotations=None,
):
    tool = {
        "name": name,
        "title": title,
        "description": description,
        "inputSchema": (
            schema
            if schema is not None
            else {"type": "object", "properties": {}}
        ),
    }
    if annotations is not None:
        tool["annotations"] = annotations
    return tool


def test_build_manifest_is_stable_across_key_order():
    """inputSchema 的键序不影响哈希（规范化 JSON 后再摘要）。"""
    first = _tool(
        schema={
            "type": "object",
            "properties": {
                "b": {"type": "integer"},
                "a": {"type": "string"},
            },
        }
    )
    second = _tool(
        schema={
            "properties": {
                "a": {"type": "string"},
                "b": {"type": "integer"},
            },
            "type": "object",
        }
    )

    assert tm.build_manifest([first]) == tm.build_manifest([second])


def test_build_manifest_records_expected_fields():
    manifest = tm.build_manifest([_tool(annotations={"readOnlyHint": True})])
    entry = manifest["tools"][0]

    assert set(entry) == {
        "name",
        "title",
        "description_sha256",
        "input_schema_sha256",
        "read_only_hint",
    }
    assert manifest["schema_version"] == tm.MANIFEST_SCHEMA_VERSION
    assert manifest["tool_count"] == 1
    assert entry["read_only_hint"] is True


def test_lint_flags_hard_rule_violations():
    """空/重复 name、空/超长 title、空/超长 description、tenant_id、控制字符都是硬错误。"""
    bad_tools = [
        _tool(name="", title="", description=""),
        _tool(name="dup"),
        _tool(name="dup"),
        _tool(name="long_title", title="超" * 21),
        _tool(name="long_desc", description="返回：" + "x" * 1500),
        _tool(name="tenant_leak", description="返回：错误码 tenant_id"),
        _tool(name="control", description="返回：\x00"),
    ]

    report = tm.lint_tools(bad_tools)
    messages = "\n".join(report.errors)

    assert "name 不能为空" in messages
    assert "name 重复" in messages
    assert "title 不能为空" in messages
    assert "title 超过" in messages
    assert "description 不能为空" in messages
    assert "description 超过" in messages
    assert "tenant_id" in messages
    assert "控制字符" in messages


def test_lint_treats_missing_sections_as_warnings():
    """缺「何时用」与「返回」只告警，不阻断。"""
    report = tm.lint_tools([_tool(description="列出该租户下所有领域服务。")])

    assert report.errors == []
    assert len(report.warnings) == 2
    assert any("何时用" in item for item in report.warnings)
    assert any("返回" in item for item in report.warnings)


def test_lint_accepts_usage_synonym():
    """「适用场景」与「何时用」等价。"""
    report = tm.lint_tools(
        [_tool(description="适用场景：需要清单时。\n返回：服务列表。")]
    )

    assert report.errors == []
    assert report.warnings == []


async def test_manifest_matches_runtime_tools_list():
    """manifest 必须与实时 ``tools/list`` 生成的摘要完全一致。"""
    payload = await tm.fetch_runtime_tools()
    actual = tm.build_manifest(payload)

    if os.environ.get(_UPDATE_ENV):
        tm.write_manifest(actual)
        pytest.skip(f"已刷新 manifest：{tm.MANIFEST_PATH}")

    assert actual == tm.load_manifest(), (
        "tool_manifest.json 与实时 tools/list 不一致。若变更为预期，执行 "
        f"`{_UPDATE_ENV}=1 .venv/bin/python -m pytest tests/test_tool_manifest.py` "
        "刷新并评审 diff。"
    )


async def test_manifest_shape_is_consistent():
    """顶层版本、工具数、名字唯一性。"""
    manifest = tm.load_manifest()
    names = [tool["name"] for tool in manifest["tools"]]

    assert manifest["schema_version"] == tm.MANIFEST_SCHEMA_VERSION
    assert manifest["tool_count"] == len(manifest["tools"]) == 25
    assert len(names) == len(set(names))


async def test_description_lint_passes_on_runtime_tools():
    """线上 25 条公开描述满足硬规则；软告警仅打印不失败。"""
    payload = await tm.fetch_runtime_tools()
    report = tm.lint_tools(payload)

    assert report.errors == []
    for warning in report.warnings:
        print(f"WARN {warning}")
