#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""工具侧鉴权守卫。

从 ContextVar 取上下文后判定 view/call/write 权限与 KB 级范围；只在 handler
内调用，HTTP 层失败由中间件统一返回 401。
"""

from .context import McpAuthContext, McpAuthError


def require_mcp_auth(permission: str = "view") -> McpAuthContext:
    """从 contextvar 取鉴权上下文，为空或权限不足则抛出 McpAuthError。

    供 tool handler 调用。

    统一 Key 体系下的判定语义：
      - "write"：看 write_grants 是否非空（写授权唯一真源）；
      - "view"/"call"：看 service_permissions 是否有任一服务授权（每服务 call/view
        粒度由 _check_service_scope 按 service_id 判定）。

    Args:
        permission: 所需权限（默认 "view"）。合法值 view/call/write。

    Returns:
        McpAuthContext: 当前请求的鉴权上下文

    Raises:
        McpAuthError(401, "需要认证"): contextvar 为空，未提供有效认证
        McpAuthError(401, "权限不足"): 当前 Key 不具备所需权限
    """
    ctx = McpAuthContext.get()
    if ctx is None:
        raise McpAuthError(401, "需要认证")
    if permission == "write":
        # 写授权只看 write_grants 非空——统一后无独立写 Key 类型
        if not ctx.write_grants:
            raise McpAuthError(401, "权限不足")
        return ctx
    # view/call：有任一服务级授权即放行（无 service_id 工具如 list_domain_services）
    # 纯写 Key（write_grants 非空但 service_permissions 空）在此被拒
    if not ctx.service_permissions:
        raise McpAuthError(401, "权限不足")
    return ctx


def require_kb_scope(auth: McpAuthContext, knowledge_base_id: str) -> None:
    """校验 knowledge_base_id 在授权范围内。

    allowed_kb_ids 非空时校验 knowledge_base_id 在列表中。
    allowed_kb_ids 为空列表 = 该租户下全部知识库——不阻断。

    Args:
        auth: 当前请求的鉴权上下文
        knowledge_base_id: 用户请求访问的知识库 ID

    Raises:
        McpAuthError(401): 不在授权范围内
    """
    if auth.allowed_kb_ids and knowledge_base_id not in auth.allowed_kb_ids:
        raise McpAuthError(401, "不在授权范围内")


def require_write_scope(
    auth: McpAuthContext,
    knowledge_base_id: str,
    directory_id: str | None = None,
) -> None:
    """校验写入范围（write_grants 级）——仅供写授权 Key 使用。

    写入范围由 write_grants 表达：
      - mode=="all"：该 kb 全目录放行；
      - mode=="specified"：directory_id 命中 directories 放行；
      - kb 不在 write_grants 中：拒绝。

    Args:
        auth: 当前请求的鉴权上下文（调用方 require_mcp_auth("write") 已保证 write_grants 非空）
        knowledge_base_id: 目标知识库 ID
        directory_id: 目标目录 ID（specified 模式必须提供）

    Raises:
        McpAuthError(401): 不在写入授权范围内
    """
    # Key 级 KB 白名单（allowed_kb_ids）是总上界：白名单非空时，即使
    # write_grants 里有该库，未列进白名单也一律拒绝。空列表 = 不限制，
    # 与读路径 ``_apply_kb_whitelist`` 的口径一致。
    if auth.allowed_kb_ids and knowledge_base_id not in auth.allowed_kb_ids:
        raise McpAuthError(401, "不在写入授权范围内")
    for g in auth.write_grants:
        if g.get("kb") == knowledge_base_id:
            if g.get("mode") == "all":
                return
            if directory_id is not None and directory_id in (
                g.get("directories") or []
            ):
                return
    raise McpAuthError(401, "不在写入授权范围内")
