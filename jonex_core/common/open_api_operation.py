"""开放 API 异步 operation 的公共语义（字符串与状态集）。

platform 侧 ORM 与 knowledge_base 侧 Core Table 各有一套表定义（KB 镜像不包含
platform 代码），但状态机取值、终态集合、legacy 回退语义必须一致，统一收在本模块。
"""
from __future__ import annotations

from typing import Optional

STATUS_PENDING = "pending"
STATUS_RUNNING = "running"
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"

STATUSES = frozenset(
    {
        STATUS_PENDING,
        STATUS_RUNNING,
        STATUS_SUCCEEDED,
        STATUS_FAILED,
        STATUS_CANCELLED,
    }
)

#: 终态不可逆：一旦进入，后续状态推进一律被拒绝。
TERMINAL_STATUSES = frozenset(
    {STATUS_SUCCEEDED, STATUS_FAILED, STATUS_CANCELLED}
)

#: 存量 operation 行的 action 回填值（也是文档提交动作名）。
LEGACY_ACTION = "open_api_submit_document"

#: 存量 operation 行 required_permission 为空时的读取回退权限码。
LEGACY_REQUIRED_PERMISSION = "document.write"

#: operation 统一保留期（对外契约）。
OPERATION_TTL_DAYS = 30


def is_terminal_status(status: Optional[str]) -> bool:
    """状态是否为终态（未知 / 空值一律 False，由调用方按非法状态处理）。"""
    return status in TERMINAL_STATUSES


__all__ = [
    "LEGACY_ACTION",
    "LEGACY_REQUIRED_PERMISSION",
    "OPERATION_TTL_DAYS",
    "STATUSES",
    "STATUS_CANCELLED",
    "STATUS_FAILED",
    "STATUS_PENDING",
    "STATUS_RUNNING",
    "STATUS_SUCCEEDED",
    "TERMINAL_STATUSES",
    "is_terminal_status",
]
