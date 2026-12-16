"""文档归档来源与保留策略豁免的公共语义。"""
from __future__ import annotations

#: 内部用户 / 系统调度归档（可继续按保留策略自动销毁）。
ARCHIVE_ORIGIN_INTERNAL = "internal"

#: 开放 API 归档：永不自动 destroy，需显式恢复或管理员手动处理。
ARCHIVE_ORIGIN_OPEN_API = "open_api"


def retention_exempt_for_origin(archive_origin: str | None) -> bool:
    """按归档来源计算保留豁免：只有显式开放 API 归档才豁免（fail-closed）。"""
    return archive_origin == ARCHIVE_ORIGIN_OPEN_API


__all__ = [
    "ARCHIVE_ORIGIN_INTERNAL",
    "ARCHIVE_ORIGIN_OPEN_API",
    "retention_exempt_for_origin",
]
