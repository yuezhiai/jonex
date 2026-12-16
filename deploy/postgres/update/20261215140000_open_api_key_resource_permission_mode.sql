-- ============================================================================
-- 开放 API 每资源权限增加继承 / 自定义模式列（2026-12-15）
--
-- 变更：
--   platform.open_api_key_resource_permissions 新增 is_custom boolean NOT NULL DEFAULT true
--
-- 语义：
--   - is_custom=true：自定义模式，permissions 保存完整生效权限快照；
--   - is_custom=false：沿用默认模式，permissions 存空数组，读取时按当前
--     Key 全局权限与该资源适用范围的交集实时推导；
--   - 存量行按自定义处理（且保留其已有 permissions），不做数据回填。
--
-- 幂等：ADD COLUMN IF NOT EXISTS；COMMENT 可重复执行。
-- 执行顺序：先执行本脚本，再启动新版 platform 服务（缺列时读 Key 会 500）。
-- 终态：已同步 deploy/postgres/migrations/002_platform.sql 与 091_comments.sql。
-- ============================================================================

BEGIN;

ALTER TABLE platform.open_api_key_resource_permissions
    ADD COLUMN IF NOT EXISTS is_custom boolean
        DEFAULT true NOT NULL;

COMMENT ON COLUMN platform.open_api_key_resource_permissions.permissions IS
    '该资源生效的权限码字符串数组（JSONB array）；沿用默认模式存空数组';
COMMENT ON COLUMN platform.open_api_key_resource_permissions.is_custom IS
    '资源授权模式：true=自定义完整快照，false=沿用全局默认权限实时推导';

COMMIT;
