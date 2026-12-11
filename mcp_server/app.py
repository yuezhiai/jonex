#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""
Jonex 平台 - MCP Server

知识库 MCP Tool 服务，提供：
- MCP Streamable HTTP 传输
- MCP Key 鉴权中间件
- knowledge_base 搜索/读取 tool handler
"""
import contextlib
import logging

import httpx
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

import tools
from auth import McpAuthMiddleware
from config import settings, assert_startup_config
from crypto import assert_secure_jwt_secret
from db import create_pool, close_pool
from health import check_openkb_health, check_jonex_wiki_health
from rate_limit import McpRateLimitMiddleware
from registry import mcp

logger = logging.getLogger("mcp")


async def health(request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


async def lifespan(app: Starlette):
    await create_pool()
    _client = httpx.AsyncClient(
        base_url=settings.GATEWAY_URL,
        timeout=120,
    )
    tools.set_http_client(_client)
    # 依赖健康检查只用于启动观测，**不翻转进程级开关**：
    # jonex-wiki / openkb 晚于 mcp-server 就绪是部署常态（前者要跑 alembic + 加载引擎），
    # 一次性探测失败就永久禁用工具，会导致「服务后来起来了，工具仍一直报暂未开放」且无法自愈。
    # 调用时上游真不可用会返回 -32000，由 handler 的 fallback 回退到 search_mix。
    health_ok = await check_openkb_health(settings.OPENKB_HEALTH_URL, client=_client)
    if not health_ok:
        logger.warning(
            "OpenKB 启动探测未通过（不影响工具可用性，调用时按实际结果降级）"
        )
    jonex_health_ok = await check_jonex_wiki_health(settings.JONEX_WIKI_HEALTH_URL, client=_client)
    if not jonex_health_ok:
        logger.warning(
            "jonex_wiki 启动探测未通过（不影响工具可用性，调用时按实际结果降级）"
        )
    try:
        async with mcp.session_manager.run():
            yield
    finally:
        try:
            _client_ref = await tools.get_http_client()
        except RuntimeError:
            _client_ref = None
        if _client_ref is not None:
            await _client_ref.aclose()
            tools.set_http_client(None)
        await close_pool()


app = Starlette(
    routes=[
        Route("/health", health, methods=["GET"]),
        Mount("/", app=mcp.streamable_http_app()),
    ],
    lifespan=lifespan,
)
# ═══════════════════════════════════════════════════════════════════════════════
# 中间件注册顺序说明（ASGI 中间件 = 洋葱模型）
# ──────────────────────────────────────────────────────────────────────────────
# Starlette 中间件按注册顺序逐层包裹——最后注册的在外层，最先执行。
#
#   请求 → [限流 McpRateLimitMiddleware] → [鉴权 McpAuthMiddleware] → MCP App
#         ← [限流 McpRateLimitMiddleware] ← [鉴权 McpAuthMiddleware] ← 响应
#
# 外层：限流中间件（后注册，最先执行）
#   - 对所有请求生效（含未认证请求），按 key_id 或 "unknown" 限流
#   - _get_key_id() 优先从 contextvar 读取；若 contextvar 为 None（鉴权未到达），
#     降级为 "unknown" key（同源限流，避免 key_id=None 导致所有请求合并计数）
#   - 置于鉴权外层：防止攻击者无限制暴力尝试无效 key
app = McpRateLimitMiddleware(
    app,
    storage_uri=settings.REDIS_URL.replace("redis://", "async+redis://"),
    limit_str="60/minute",
)
# 内层：鉴权中间件（先注册，后执行）
#   解析 MCP Authorization header → 验证签名 → 注入 McpAuthContext
app = McpAuthMiddleware(app)

# Startup guard: JWT_SECRET 必须非空。
# 2026-09-22 起「非仓库里的公开默认值」判定已停用（原因：成员环境未配置真实值，
# 容器无法启动），黑名单常量保留在 crypto.py 以便恢复。本服务是 MCP Key 的校验侧，
# 盐是公开值即等于 Key 可被离线爆破比对，请确保各环境 MCP_KEY_SECRET 独立配置。
# 判据与逃生阀统一在 crypto.assert_secure_jwt_secret（零 jonex_core 依赖）。
assert_secure_jwt_secret()

# 配置集中守卫（fail-closed）：空 INTERNAL_API_KEY / 空 MCP_KEY_SECRET 在任何环境
# 都拒绝启动；公开弱默认值只在生产档（ENV=prod）拒绝。本地开发可显式设置
# ALLOW_INSECURE_MCP_CONFIG=1 跳过。集中入口在 config.assert_startup_config。
assert_startup_config()
