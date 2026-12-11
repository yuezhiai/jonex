#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""MCP 鉴权包。

按职责拆分：

- ``context``：鉴权上下文与异常
- ``key``：Key 查询与 last_used 写入
- ``middleware``：ASGI 鉴权中间件
- ``guards``：工具侧权限守卫
- ``gate``：服务可用性门禁与调用时间记录

外部调用点保持 ``from auth import ...`` / ``from mcp_server.auth import ...``
不变；这里统一再导出全部对外名字，避免调用方感知内部拆分。
"""

from .context import McpAuthContext, McpAuthError
from .gate import (
    SERVICE_BLOCK_DISABLED,
    SERVICE_BLOCK_SPACE_DISABLED,
    SERVICE_BLOCK_STOPPED,
    SERVICE_BLOCK_UNPUBLISHED,
    SYSTEM_SERVICE_ID,
    SYSTEM_SERVICE_TOOL,
    WRITE_BLOCK_KB_NOT_FOUND,
    WRITE_BLOCK_SERVICE_DISABLED,
    WRITE_BLOCK_SPACE_DISABLED,
    block_reasons_for_services,
    service_block_reason,
    touch_service_call,
    touch_service_call_async,
    write_target_block_reason,
)
from .guards import require_kb_scope, require_mcp_auth, require_write_scope
from .key import (
    _update_last_used_fire,
    find_by_key_hashes,
    find_service_permissions,
    update_last_used,
)
from .middleware import McpAuthMiddleware

__all__ = [
    "McpAuthContext",
    "McpAuthError",
    "McpAuthMiddleware",
    "find_by_key_hashes",
    "find_service_permissions",
    "service_block_reason",
    "block_reasons_for_services",
    "write_target_block_reason",
    "SERVICE_BLOCK_STOPPED",
    "SERVICE_BLOCK_UNPUBLISHED",
    "SERVICE_BLOCK_DISABLED",
    "SERVICE_BLOCK_SPACE_DISABLED",
    "WRITE_BLOCK_KB_NOT_FOUND",
    "WRITE_BLOCK_SPACE_DISABLED",
    "WRITE_BLOCK_SERVICE_DISABLED",
    "update_last_used",
    "touch_service_call",
    "touch_service_call_async",
    "SYSTEM_SERVICE_ID",
    "SYSTEM_SERVICE_TOOL",
    "require_mcp_auth",
    "require_kb_scope",
    "require_write_scope",
]
