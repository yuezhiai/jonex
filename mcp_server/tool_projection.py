#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""MCP 输出投影与脱敏。

安全默认：第三方 MCP 客户端不拿对象存储直链——``raw_url`` 一律剥离，
图片只保留平台短链并补绝对前缀；本体内部 ``confidence`` 指标不对外暴露。
"""

from config import settings

from tool_common import McpToolError, _ERROR_INTERNAL

# ── 检索原文收口（2026-12-02） ─────────────────────────────────────
# 第三方 MCP 客户端默认不应拿到对象存储预签名地址：
#   - raw_url 一律剥离（按需用 read_source 换平台票据）；
#   - 图片只保留平台短链（KB 检索富化签发的 asset_view_url），并补绝对前缀；
#   - 平台相对路径（Wiki 的 /api/v1/...）同样绝对化。
# 开关 MCP_SEARCH_EXPOSE_RAW_URL=true 可整体回滚旧行为。
_URL_FIELD_KEYS = ("raw_url", "asset_url", "url", "download_url", "presigned_url")


def _mcp_download_base(auth) -> str | None:
    """下载地址前缀：配置覆盖 > 本次请求 Host 推导；都拿不到返回 None。"""
    configured = (getattr(settings, "DOWNLOAD_BASE_URL", "") or "").strip()
    if configured:
        return configured.rstrip("/")
    base = getattr(auth, "public_base_url", None)
    return base.rstrip("/") if base else None


def _absolute_url(auth, path: str) -> str:
    """把平台相对路径拼成绝对地址；拿不到下载前缀时报错（不猜）。"""
    if path.startswith(("http://", "https://")):
        return path
    base = _mcp_download_base(auth)
    if not base:
        raise McpToolError(
            code=_ERROR_INTERNAL,
            message=(
                "无法确定平台下载地址：请配置 MCP_DOWNLOAD_BASE_URL，"
                "或确保反向代理透传 Host / X-Forwarded-Proto"
            ),
        )
    return base + (path if path.startswith("/") else "/" + path)


def _drop_url_fields(node) -> None:
    """递归剥掉引用对象里的 URL 字段（Wiki claim 等只保留文本与定位）。"""
    if isinstance(node, dict):
        for key in _URL_FIELD_KEYS:
            node.pop(key, None)
        for value in node.values():
            if isinstance(value, (dict, list)):
                _drop_url_fields(value)
    elif isinstance(node, list):
        for item in node:
            _drop_url_fields(item)


def _project_location_urls(loc: dict, auth) -> None:
    """图片 location 的链接改成平台绝对地址；无平台路径则移除。"""
    view = loc.pop("asset_view_url", None)
    legacy = loc.pop("asset_url", None)
    candidate = view or legacy
    if not candidate:
        return
    # 只认平台相对路径（/api/v1/...）；对象存储直链（COS/S3）一律丢弃。
    if not str(candidate).startswith("/"):
        return
    try:
        loc["asset_url"] = _absolute_url(auth, candidate)
    except McpToolError:
        # 搜索不因拿不到下载前缀而失败：宁可不给图片地址。
        loc.pop("asset_url", None)


# 需要收口置信度的 action：本体列式浏览三工具。检索类 action 不在其中。
_CONFIDENCE_STRIP_ACTIONS = frozenset(
    {
        "list_ontology_entity_types",
        "list_ontology_instances",
        "expand_ontology_neighbors",
    }
)


def _strip_confidence(node):
    """递归移除 ``confidence`` 键，返回新对象（不修改入参）。

    ``confidence`` 是本体抽取的内部指标，默认不向第三方 MCP 调用方暴露。
    只在 MCP 出口做收口，Web / REST 响应不受影响。

    ``attributes`` 是用户/抽取自定义的任意 JSON，可能恰好含业务字段
    ``confidence``（如预测置信度）；整块原样保留，不递归剥离。
    """
    if isinstance(node, dict):
        return {
            key: value if key == "attributes" else _strip_confidence(value)
            for key, value in node.items()
            if key != "confidence"
        }
    if isinstance(node, list):
        return [_strip_confidence(item) for item in node]
    return node


def _strip_reference_urls(node, auth) -> None:
    """检索响应引用收口：剥 raw_url，图片链接换平台短链并绝对化。"""
    if isinstance(node, dict):
        refs = node.get("references")
        if isinstance(refs, list):
            for ref in refs:
                if not isinstance(ref, dict):
                    continue
                ref.pop("raw_url", None)
                locations = ref.get("locations")
                if isinstance(locations, list):
                    for loc in locations:
                        if isinstance(loc, dict):
                            _project_location_urls(loc, auth)
        for value in node.values():
            if isinstance(value, (dict, list)):
                _strip_reference_urls(value, auth)
    elif isinstance(node, list):
        for item in node:
            _strip_reference_urls(item, auth)
