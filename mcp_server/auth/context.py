#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""MCP 鉴权上下文与鉴权异常。

ContextVar 是逐请求鉴权的唯一状态载体：中间件写入、工具守卫读取、请求
结束 reset。McpAuthError 与上下文放在同一模块，守卫与中间件都只依赖
这里，避免守卫反向依赖中间件。
"""

import re
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class McpAuthContext:
    """MCP Key 鉴权上下文——单次请求的有效鉴权信息。

    通过 contextvar 注入，请求结束后 finally 块中 reset() 清理。
    """

    key_id: str
    tenant_id: str
    allowed_kb_ids: list[str] = field(default_factory=list)
    # 统一 Key 知识写入授权（三态语义：None/[]/非空，此处已归一化为 [] 表示无写入）
    write_grants: list[dict] = field(default_factory=list)
    # service_id → permission_level（call|view），由中间件预载自 mcp_key_service_mappings
    service_permissions: dict[str, str] = field(default_factory=dict)
    space_id: str | None = None
    # 本次请求的真实客户端 IP（X-Real-IP → XFF 首段 → TCP 对端）：
    # read_source 票据按它绑 IP；旧测试构造的 ctx 可为 None。
    client_ip: str | None = None
    # 本次请求的对外地址（Proto + Host）：下载链接按它拼绝对前缀。
    public_base_url: str | None = None


_auth_ctx: ContextVar[Optional["McpAuthContext"]] = ContextVar(
    "jonex_mcp_auth", default=None
)

# Host 头白名单：域名 / IPv4 / 带方括号的 IPv6，可选端口。
# 下载链接把这个值拼进 URL，异常字符一律拒绝（返回 None 由调用方处理）。
_HOST_RE = re.compile(
    r"^(?:[A-Za-z0-9][A-Za-z0-9.\-]{0,252}|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?$"
)

# Re-open McpAuthContext to add class methods (decoupled from dataclass definition)
McpAuthContext.set = classmethod(  # type: ignore[attr-defined]
    lambda cls, ctx: _auth_ctx.set(ctx)
)
McpAuthContext.get = classmethod(  # type: ignore[attr-defined]
    lambda cls: _auth_ctx.get()
)
McpAuthContext.reset = classmethod(  # type: ignore[attr-defined]
    lambda cls, token: _auth_ctx.reset(token)
)
McpAuthContext.clear = classmethod(  # type: ignore[attr-defined]
    lambda cls: _auth_ctx.set(None)
)


# ============================================================================
# Block 2: McpAuthError 异常类
# ============================================================================


class McpAuthError(Exception):
    """MCP Key 鉴权异常。

    错误消息脱敏——不在 message 中暴露 SQL、stack trace、内部详情。
    Key 不存在和 Key 已撤销返回相同错误消息（防枚举攻击）。
    """

    def __init__(self, status_code: int, message: str):
        self.status_code = status_code
        self.message = message
        super().__init__(message)

    def to_dict(self) -> dict:
        return {"code": self.status_code, "message": self.message}
