-- ============================================================================
-- 开放 API Key 管理菜单（2026-11-27）
--
-- 挂到「集成扩展」分组（id=22）下、MCP生态（id=19）之后：
--   sort_order 与 MCP生态同为 2，菜单按 (sort_order, id) 排序，id=36 排在 id=19 后。
--
-- ⚠️ id 32 已被一条**已软删**的 templateScenarios 菜单占用；用 32 时
--    ON CONFLICT (id) DO NOTHING 会静默跳过，菜单不会出现。这里改用 36。
--
-- 权限码 openapi:key:view 由 20261124160000_openapi_permissions.sql 建立；
-- 菜单按权限码过滤，没有该码的角色看不到入口。
--
-- 幂等：ON CONFLICT (id) DO NOTHING。
-- ============================================================================

BEGIN;

INSERT INTO platform.menus (id, parent_id, name, path, icon, app_id, sort_order, permission_code)
VALUES (
    36,
    22,
    'navigation.openApiKeys',
    '/apps/ecosystem-management/open-api-keys',
    'ApiOutlined',
    NULL,
    2,
    'openapi:key:view'
)
ON CONFLICT (id) DO NOTHING;

COMMIT;
