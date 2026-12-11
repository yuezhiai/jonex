#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""MCP 工具清单（tool_manifest.json）的生成、校验与公开描述 lint。

清单是 ``tools/list`` 的紧凑摘要：每个工具只保留 name / title / description
哈希 / inputSchema 哈希 / readOnlyHint，供 drift 校验与后续平台级注册位使用。
哈希口径固定为：

- ``description``：UTF-8 原文字节的 SHA-256；
- ``inputSchema``：规范化 JSON（``sort_keys``、紧凑分隔符、``ensure_ascii=False``）
  的 SHA-256，保证键序变化不产生假漂移。

本模块只做纯数据转换与规则判定；运行时抓取（``fetch_runtime_tools``）延迟
导入 ``app``，避免模块导入期触发 MCP Server 的启动守卫。命令行用法::

    python tool_manifest.py            # 重新生成 tool_manifest.json
    python tool_manifest.py --check    # 只校验，漂移或硬规则失败时退出码 1
"""
import asyncio
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

MANIFEST_SCHEMA_VERSION = 1
MANIFEST_PATH = Path(__file__).with_name("tool_manifest.json")

TITLE_MAX_CHARS = 20
DESCRIPTION_MAX_CHARS = 1500

_USAGE_MARKERS = ("何时用", "适用场景")
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# 仅用于本地抓取时满足 app 启动守卫（JWT_SECRET 非空即通过）。
_IMPORT_JWT_SECRET = "tool_manifest_local_check_9b1f0a"


@dataclass(frozen=True)
class LintReport:
    """描述 lint 结果：errors 阻断，warnings 只提示。"""

    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def canonical_json(value: Any) -> str:
    """稳定 JSON 文本：键序固定、无多余空白、保留中文原文。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def build_manifest(tools: Iterable[dict]) -> dict:
    """把 ``tools/list`` 的工具定义转成紧凑摘要。"""
    entries = []
    for tool in tools:
        annotations = tool.get("annotations") or {}
        entries.append(
            {
                "name": tool.get("name"),
                "title": tool.get("title"),
                "description_sha256": sha256_hex(tool.get("description") or ""),
                "input_schema_sha256": sha256_hex(
                    canonical_json(tool.get("inputSchema") or {})
                ),
                "read_only_hint": annotations.get("readOnlyHint"),
            }
        )
    return {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "tool_count": len(entries),
        "tools": entries,
    }


def lint_tools(tools: Iterable[dict]) -> LintReport:
    """公开描述 lint。

    硬规则（errors）：name 非空且唯一、title 非空且不超长、description 非空
    且不超长、不暴露 tenant_id、不含控制字符。

    软规则（warnings）：缺少「返回」说明、缺少「何时用 / 适用场景」说明。
    它们反映既有描述的文案欠账，只提示、不阻断契约发布。
    """
    errors: list[str] = []
    warnings: list[str] = []
    seen_names: set[str] = set()

    for tool in tools:
        name = (tool.get("name") or "").strip()
        label = name or "<unnamed>"
        title = tool.get("title") or ""
        description = tool.get("description") or ""

        if not name:
            errors.append(f"{label}: name 不能为空")
        elif name in seen_names:
            errors.append(f"{label}: name 重复")
        else:
            seen_names.add(name)

        if not title.strip():
            errors.append(f"{label}: title 不能为空")
        elif len(title) > TITLE_MAX_CHARS:
            errors.append(
                f"{label}: title 超过 {TITLE_MAX_CHARS} 字符（当前 {len(title)}）"
            )

        if not description.strip():
            errors.append(f"{label}: description 不能为空")
        else:
            if len(description) > DESCRIPTION_MAX_CHARS:
                errors.append(
                    f"{label}: description 超过 {DESCRIPTION_MAX_CHARS} 字符"
                    f"（当前 {len(description)}）"
                )
            if "tenant_id" in description:
                errors.append(f"{label}: description 暴露 tenant_id")
            if "返回" not in description:
                warnings.append(f"{label}: description 缺少「返回」说明")
            if not any(marker in description for marker in _USAGE_MARKERS):
                warnings.append(
                    f"{label}: description 缺少「何时用 / 适用场景」说明"
                )

        for field_name, value in (("title", title), ("description", description)):
            if _CONTROL_CHARS.search(value):
                errors.append(f"{label}: {field_name} 含控制字符")

    return LintReport(errors=errors, warnings=warnings)


def load_manifest(path: Path = MANIFEST_PATH) -> dict:
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


def write_manifest(manifest: dict, path: Path = MANIFEST_PATH) -> None:
    path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _ensure_jwt_secret_for_import() -> None:
    """app.py 顶层校验 JWT_SECRET 非空；本地抓取时补一个临时值。"""
    if not os.environ.get("JWT_SECRET"):
        os.environ["JWT_SECRET"] = _IMPORT_JWT_SECRET


async def fetch_runtime_tools() -> list[dict]:
    """从真实 MCP 内存会话抓取 ``tools/list``（会触发 ``app`` 模块导入）。"""
    _ensure_jwt_secret_for_import()

    import app as mcp_app
    from mcp.shared.memory import create_connected_server_and_client_session

    async with create_connected_server_and_client_session(mcp_app.mcp) as client:
        result = await client.list_tools()

    return [tool.model_dump(mode="json", exclude_none=True) for tool in result.tools]


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    check_only = "--check" in args

    payload = asyncio.run(fetch_runtime_tools())
    report = lint_tools(payload)

    for error in report.errors:
        print(f"ERROR {error}")
    for warning in report.warnings:
        print(f"WARN  {warning}")

    manifest = build_manifest(payload)

    if not check_only:
        write_manifest(manifest)
        print(
            f"已写入 {MANIFEST_PATH}：{manifest['tool_count']} 个工具，"
            f"{len(report.warnings)} 条告警"
        )

    if report.errors:
        return 1

    if check_only:
        try:
            current = load_manifest()
        except FileNotFoundError:
            print(f"ERROR manifest 不存在：{MANIFEST_PATH}")
            return 1
        if current != manifest:
            print("ERROR tool_manifest.json 与实时 tools/list 不一致")
            return 1
        print(f"OK {manifest['tool_count']} 个工具，{len(report.warnings)} 条告警")

    return 0


if __name__ == "__main__":
    sys.exit(main())
