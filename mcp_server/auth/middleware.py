#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""MCP Key 鉴权 ASGI 中间件（纯 ASGI，不使用 BaseHTTPMiddleware）。

与 Streamable HTTP 传输不兼容 Starlette 的 BaseHTTPMiddleware，因此这里
直接实现 ASGI 协议。中间件只负责认证与上下文注入，权限守卫在 handlers
侧由 ``guards`` 提供。
"""

import asyncio
import logging

from crypto import candidate_hashes
from starlette.types import ASGIApp, Receive, Scope, Send

from .context import _HOST_RE, McpAuthContext, McpAuthError
from .key import _update_last_used_fire, find_by_key_hashes, find_service_permissions

logger = logging.getLogger("mcp.auth")


# 禁止的默认租户（与 jonex_core/common/tenant.py 保持一致）
_DEFAULT_TENANT_IDS = frozenset({"", "default", "default_tenant", "system"})


class McpAuthMiddleware:
    """MCP Key 鉴权中间件 — 纯 ASGI（不使用 BaseHTTPMiddleware）。

    10 步校验流程：
    1. 放行非 HTTP scope（lifespan）
    2. 放行 /health 白名单
    3. 提取 Bearer token（兼容 X-MCP-Key header）
    4. 格式校验（yxm_ 前缀 + 长度检查）
    5. 计算候选哈希（当前盐优先，MCP_KEY_SECRET_LEGACY 兜底）
    6. 按候选哈希逐个单查 mcp_keys（统一 Key），任一命中即可
    7. 状态过滤（Key 的 revoked/disabled/expired/deleted + 租户的 is_deleted/status，
       SQL WHERE/JOIN 隐式完成）
    8. tenant 格式校验（空值/默认租户；租户 active 已在 Step 6 的 JOIN 中过滤）
    9. 预载 service_permissions + 组装 ctx
    10. contextvar 注入 + fire-and-forget last_used 更新
    11. try/finally 清理 contextvar
    12. 异常处理：catch McpAuthError → 401 JSON 响应
    """

    HEALTH_PATH = "/health"
    BEARER_PREFIX = "Bearer "
    KEY_PREFIX = "yxm_"
    MIN_KEY_LENGTH = 40
    MAX_KEY_LENGTH = 80

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Step 1: 放行非 HTTP scope（lifespan 等）
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Step 2: 放行 /health 白名单
        if scope["path"] == self.HEALTH_PATH:
            await self.app(scope, receive, send)
            return

        try:
            # Steps 3-10: 鉴权主流程
            raw_key = self._extract_bearer_token(scope)  # Step 3
            self._validate_key_format(raw_key)  # Step 4

            # Step 5-7: 候选哈希（当前盐优先，LEGACY 兜底）一次查询 mcp_keys。
            # 鉴权是「按 key_hash 查表」而非「取出哈希再比对」，双盐兜底必须落在
            # 查询侧——WHERE key_hash = ANY($1::text[]) 一次覆盖全部候选，
            # array_position 保证当前盐优先；只调 verify_mcp_key() 兜不住存量 Key
            # （它没有生产调用点）。
            record = await find_by_key_hashes(candidate_hashes(raw_key))  # Steps 5-6
            if record is None:
                raise McpAuthError(401, "认证失败")  # Step 7

            self._validate_tenant(record["tenant_id"])  # Step 8

            # Step 9: 预载服务级权限 + 组装 ctx
            service_permissions = await find_service_permissions(record["id"])
            client_ip = self._extract_client_ip(scope)
            ctx = McpAuthContext(
                key_id=record["id"],
                tenant_id=record["tenant_id"],
                allowed_kb_ids=record["allowed_kb_ids"] or [],
                write_grants=record.get("write_grants") or [],
                service_permissions=service_permissions,
                space_id=record.get("space_id"),
                client_ip=client_ip,
                public_base_url=self._extract_public_base_url(scope),
            )

            # Step 10: fire-and-forget last_used 更新（统一 Key 均落在 mcp_keys）
            ip = client_ip
            asyncio.create_task(_update_last_used_fire(ctx.key_id, ip))

            # Step 11: contextvar 注入 → try/finally 清理（set/reset 严格配对）
            token = McpAuthContext.set(ctx)
            try:
                await self.app(scope, receive, send)
            finally:
                McpAuthContext.reset(token)

        except McpAuthError as e:
            # Step 12: 异常处理 → 401 JSON 响应
            await self._send_error_response(send, e)
        except Exception as e:
            # McpToolError 正常不会冒到中间件：工具入口装饰器 ``_inject_mcp_tool``
            # 已在 tool 调用内把它翻译成 ``CallToolResult(isError=True)``，码值放在
            # ``structuredContent = {code, message, data}``，**不产生 JSON-RPC error
            # 对象**（MCP 规范里 tool 执行错误走 isError，JSON-RPC error 留给协议层）。
            # 这里保留 re-raise 只是防御性透传（未来若有路径绕过装饰器），不要据此
            # 认为 FastMCP 会把码值还原——它只会包成 ``ToolError`` 文本。
            from tools import McpToolError

            if isinstance(e, McpToolError):
                raise
            # 非鉴权异常（DB 连接失败、pool 未初始化等）→ 503
            # 确保 contextvar 已清理（防御性编程，set/reset 在 try/finally 中已配对）
            try:
                McpAuthContext.clear()
            except Exception:
                pass  # best-effort 清理，不掩盖原始异常
            import json

            logger.exception("Auth middleware unexpected error")
            body = json.dumps({"code": 503, "message": "服务暂时不可用"}).encode(
                "utf-8"
            )
            await send(
                {
                    "type": "http.response.start",
                    "status": 503,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _extract_bearer_token(self, scope: Scope) -> str:
        """从 scope['headers'] 提取 Bearer token。

        优先读 Authorization: Bearer ...，兼容 X-MCP-Key header。
        """
        headers = dict(scope.get("headers", []))

        # 优先 Authorization header
        auth_bytes = headers.get(b"authorization") or headers.get(b"Authorization")
        if auth_bytes:
            auth_str = auth_bytes.decode("utf-8", errors="replace")
            if auth_str.startswith(self.BEARER_PREFIX):
                return auth_str[len(self.BEARER_PREFIX) :]

        # 备选 x-mcp-key header
        mcp_key_bytes = headers.get(b"x-mcp-key") or headers.get(b"X-MCP-Key")
        if mcp_key_bytes:
            return mcp_key_bytes.decode("utf-8", errors="replace")

        raise McpAuthError(401, "认证失败")

    def _validate_key_format(self, raw_key: str) -> None:
        """格式校验：yxm_ 前缀 + 长度范围检查。"""
        if not raw_key.startswith(self.KEY_PREFIX):
            raise McpAuthError(401, "认证失败")
        if len(raw_key) < self.MIN_KEY_LENGTH or len(raw_key) > self.MAX_KEY_LENGTH:
            raise McpAuthError(401, "认证失败")

    def _validate_tenant(self, tenant_id: str) -> None:
        """租户格式校验：非空且非默认租户（纵深防御）。

        真正的租户 active 判定（is_deleted=0 AND status=1）已在
        ``find_by_key_hashes`` 的 JOIN 中完成；此处只兜住 Key 记录本身
        携带空值/默认租户的异常数据。
        """
        if not tenant_id or not tenant_id.strip():
            raise McpAuthError(401, "认证失败")
        if tenant_id.strip() in _DEFAULT_TENANT_IDS:
            raise McpAuthError(401, "认证失败")

    @staticmethod
    def _header_value(scope: Scope, name: str) -> str:
        """按小写名取第一个匹配的请求头值（缺失返回空串）。"""
        target = name.lower().encode()
        for raw_name, raw_value in scope.get("headers") or []:
            if raw_name.lower() == target:
                return raw_value.decode("latin-1", errors="replace").strip()
        return ""

    def _extract_client_ip(self, scope: Scope) -> str:
        """真实客户端 IP：X-Real-IP → XFF 首段 → TCP 对端。

        nginx 已透传 X-Real-IP / X-Forwarded-For；直连（本机调试）时回退
        scope['client']。TCP 对端在反向代理后面是代理 IP，不能当客户端 IP 用。
        """
        real = self._header_value(scope, "x-real-ip")
        if real:
            return real
        forwarded = self._header_value(scope, "x-forwarded-for")
        if forwarded:
            first = forwarded.split(",")[0].strip()
            if first:
                return first
        client = scope.get("client")
        if client and isinstance(client, tuple) and len(client) >= 1:
            return str(client[0])
        return "unknown"

    def _extract_public_base_url(self, scope: Scope) -> str | None:
        """本次请求的对外地址（``proto://host``），用于拼下载链接绝对前缀。

        优先 X-Forwarded-Proto/Host（反代场景），回退 ASGI scheme + Host。
        Host 做最小白名单校验，异常值返回 None（由调用方报错或退回配置项）。
        """
        host = self._header_value(scope, "x-forwarded-host") or self._header_value(
            scope, "host"
        )
        if not host or not _HOST_RE.fullmatch(host):
            return None
        proto = (
            (
                self._header_value(scope, "x-forwarded-proto")
                or str(scope.get("scheme") or "http")
            )
            .split(",")[0]
            .strip()
            .lower()
        )
        if proto not in ("http", "https"):
            proto = "http"
        return f"{proto}://{host}"

    @staticmethod
    async def _send_error_response(send: Send, error: McpAuthError) -> None:
        """发送 401 JSON 响应。

        所有鉴权失败返回同一消息（防枚举）。
        不返回 WWW-Authenticate header（API Key 非标准 HTTP auth scheme）。
        """
        import json

        body = json.dumps(error.to_dict()).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": body,
            }
        )
