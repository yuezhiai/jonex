"""开放 API 检索出口投影。

开放检索（``POST /open/v1/services/{id}/search``）的 ``items[]`` 是第三方可见的
**切片视图**：只保留定位字段与正文，不暴露对象存储直链。

收口口径（与 MCP 出口一致）：

* ``items[].raw_url`` 一律省略（直接不写键，不置 null）；
* ``location`` 用**白名单**投影——不在白名单里的键一律丢弃（fail-closed），
  因此 ``asset_url`` / ``presigned_url`` / ``download_url`` / ``url`` 以及
  对象键推导中间量 ``asset_ext`` 都不会透出；
* 图片只保留平台带 token 短链 ``asset_view_url``，且只接受平台相对路径
  （``/api/v1/...``），对象存储直链即使写进该字段也丢弃；有公开基址时转绝对地址。

本模块是纯函数：不修改传入的 ``references``，内部 Web 检索与 MCP 链路不受影响。
"""
from __future__ import annotations

from typing import Any, Iterator, Optional

# location 白名单：business 定位字段 + 正文 + 分数。
# 新增检索字段默认**不对外**，确需透出时在此显式登记。
_LOCATION_ALLOWED_KEYS = (
    "type",
    "text",
    "score",
    "score_kind",
    "chunk_index",
    # page
    "page_no",
    "page_end",
    # table_row
    "row_start",
    "row_end",
    "table_idx",
    "cell_start",
    "cell_end",
    # image
    "image_idx",
    # timestamp
    "time_start",
    "time_end",
    # char range
    "char_start",
    "char_end",
)

_ASSET_VIEW_URL = "asset_view_url"
_DEFAULT_LOCATION = {"type": "document"}


def should_expose_raw_url() -> bool:
    """开放 API 出口是否允许 ``raw_url``（原文直链）。

    固定返回 ``False``（fail-closed）：第三方可见的 ``items[]`` 不得包含对象
    存储预签名直链。独立成函数是为了让「是否暴露」只有一个判定点 —— 将来若
    出现受信调用方白名单，也应从这里收口，而不是散落到各字段投影里。
    """
    return False


def _location_key(loc: dict[str, Any]) -> tuple:
    """位置去重键；只取白名单内的定位字段，与投影口径保持一致。"""
    return (
        loc.get("type"),
        loc.get("page_no"),
        loc.get("page_end"),
        loc.get("chunk_index"),
        loc.get("row_start"),
        loc.get("row_end"),
        loc.get("image_idx"),
        loc.get("time_start"),
        loc.get("char_start"),
    )


def _iter_reference_locations(
    references: list[dict[str, Any]],
) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    """按位置展开引用，产出 ``(ref, loc)``；同一文档的重复位置只保留首个。

    引用没有 ``locations`` 时回落到文档级占位位置，保证每个引用至少一条 item。
    """
    seen: set[tuple] = set()
    for ref in references or []:
        if not isinstance(ref, dict):
            continue
        locations = ref.get("locations") or []
        if not locations:
            locations = [dict(_DEFAULT_LOCATION)]
        for loc in locations:
            if not isinstance(loc, dict):
                continue
            key = (ref.get("doc_id"), _location_key(loc))
            if key in seen:
                continue
            seen.add(key)
            yield ref, loc


def _absolute_asset_view_url(
    candidate: Any, public_base_url: Optional[str]
) -> Optional[str]:
    """平台短链绝对化。

    只接受平台相对路径（``/`` 开头、非 ``//`` 协议相对）；其它形态（对象存储
    直链、带 scheme 的外部地址）一律丢弃。``public_base_url`` 由调用方通过
    ``resolve_open_api_base_url()`` 解析并归一化后传入；为 ``None``（未配置 /
    空串 / 非法）时保留相对路径——安全上不构成原文直链泄露，调用方可用自己的
    网关基址拼接。
    """
    if not isinstance(candidate, str):
        return None
    if not candidate.startswith("/") or candidate.startswith("//"):
        return None
    base = (public_base_url or "").strip().rstrip("/")
    if not base:
        return candidate
    return base + candidate


def _project_location(
    loc: dict[str, Any], public_base_url: Optional[str]
) -> dict[str, Any]:
    """location 白名单投影；只额外放行绝对化后的平台短链。"""
    projected = {
        key: loc[key] for key in _LOCATION_ALLOWED_KEYS if key in loc
    }
    asset_view = _absolute_asset_view_url(loc.get(_ASSET_VIEW_URL), public_base_url)
    if asset_view:
        projected[_ASSET_VIEW_URL] = asset_view
    return projected


def _project_item(
    ref: dict[str, Any],
    loc: dict[str, Any],
    public_base_url: Optional[str] = None,
) -> dict[str, Any]:
    """单条命中位置 → 对外 item。

    ``raw_url`` 是否写入由 :func:`should_expose_raw_url` 单独判定；当前恒定
    不暴露，键直接省略（不置 ``null``）。
    """
    score = loc.get("score")
    item = {
        "doc_id": ref.get("doc_id"),
        "kb_id": ref.get("kb_id"),
        "file_name": ref.get("file_name"),
        "media_type": ref.get("media_type"),
        "content": loc.get("text") or "",
        "score": score if score is not None else ref.get("score"),
        "location": _project_location(loc, public_base_url),
    }
    if should_expose_raw_url() and ref.get("raw_url"):
        item["raw_url"] = ref["raw_url"]
    return item


def _sort_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """分数降序；无分数条目排在最后（与原开放检索行为一致）。"""
    return sorted(items, key=lambda it: (it["score"] is None, -(it["score"] or 0.0)))


def project_open_api_items(
    references: list[dict[str, Any]],
    *,
    public_base_url: Optional[str] = None,
) -> list[dict[str, Any]]:
    """开放检索引用 → ``items[]``（按命中位置展开、白名单投影、排序）。"""
    items = [
        _project_item(ref, loc, public_base_url)
        for ref, loc in _iter_reference_locations(references)
    ]
    return _sort_items(items)


__all__ = ["project_open_api_items"]
