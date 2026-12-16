"""开放 API 操作者的空间 / 知识库范围解析。

从 ``OpenApiKeyService._load_operator_scope`` 抽出，供两处复用：
- Key 授权保存前的越界校验（``_assert_grant_authority``）；
- 开放 API 专用服务目录的空间收窄。

判定口径与 knowledge_base 的空间 / KB 权限保持同源语义，但**直接查表**
（跨 schema 只读）而不是 import knowledge_base 的服务层 —— 平台镜像不带
KB 的完整依赖链，为一次判定拖入 ``reasoner`` 等模块会让容器起不来。

返回 ``(可管理空间, 可见空间, 可访问知识库)``；元素为 ``None`` 表示不受限。
三个 ``None`` 只在租户管理员时同时出现；其余情况都是实际集合（可能为空）。
"""
from __future__ import annotations

from typing import Optional

from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

ScopeSets = tuple[
    Optional[set[str]], Optional[set[str]], Optional[set[str]]
]


async def load_operator_scope(
    session: AsyncSession, tenant_id: str, user_id: int
) -> ScopeSets:
    """返回操作者的 ``(可管理空间, 可见空间, 可访问知识库)``。

    - 可管理空间：``space_permissions.role = 'space_manager'``（授权写入用）；
    - 可见空间：``space_manager`` 或 ``member``，且空间未删除、状态为 active；
    - 可访问知识库：可见空间内未删除 KB ∪ 单独授权的 KB。
    """
    from jonex_core.common.tenant_admin import is_tenant_admin

    if await is_tenant_admin(tenant_id, str(user_id)):
        return None, None, None

    uid = str(user_id)
    writable_result = await session.execute(
        sa_text(
            "SELECT DISTINCT space_id FROM knowledge_base.space_permissions "
            "WHERE tenant_id = :tid AND user_id = :uid "
            "AND role = 'space_manager' AND is_deleted = 0"
        ),
        {"tid": tenant_id, "uid": uid},
    )
    writable = {row[0] for row in writable_result.fetchall()}

    visible_result = await session.execute(
        sa_text(
            "SELECT DISTINCT sp.space_id FROM knowledge_base.space_permissions sp "
            "JOIN knowledge_base.spaces s "
            "  ON s.id = sp.space_id AND s.tenant_id = sp.tenant_id "
            "WHERE sp.tenant_id = :tid AND sp.user_id = :uid "
            "AND sp.role IN ('space_manager', 'member') AND sp.is_deleted = 0 "
            "AND s.is_deleted = 0 AND s.status = 'active'"
        ),
        {"tid": tenant_id, "uid": uid},
    )
    visible = {row[0] for row in visible_result.fetchall()}

    accessible: set[str] = set()
    if visible:
        kb_result = await session.execute(
            sa_text(
                "SELECT id FROM knowledge_base.knowledge_info "
                "WHERE tenant_id = :tid AND space_id = ANY(:sids) "
                "AND is_deleted = 0"
            ),
            {"tid": tenant_id, "sids": sorted(visible)},
        )
        accessible = {row[0] for row in kb_result.fetchall()}
    granted_result = await session.execute(
        sa_text(
            "SELECT kb_id FROM knowledge_base.kb_permissions "
            "WHERE tenant_id = :tid AND user_id = :uid AND is_deleted = 0"
        ),
        {"tid": tenant_id, "uid": uid},
    )
    accessible.update(row[0] for row in granted_result.fetchall())
    return writable, visible, accessible
