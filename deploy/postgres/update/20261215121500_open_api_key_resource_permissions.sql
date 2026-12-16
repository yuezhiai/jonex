-- ============================================================================
-- 开放 API Key 每资源权限表 + 授权模型版本列（2026-12-15）
--
-- 变更：
--   1. platform.open_api_keys 新增 permission_model varchar(16) NOT NULL DEFAULT 'legacy'
--   2. 新建 platform.open_api_key_resource_permissions(api_key_id, resource_key, permissions)
--
-- 语义：
--   - 每资源一行，联合主键 (api_key_id, resource_key)；
--   - resource_key 应用层规范格式：
--     service:<service_id> / knowledge_base:<knowledge_base_id> /
--     service_kb:<service_id>::<knowledge_base_id>；
--   - permissions 为权限码字符串数组（JSONB），数据库只校验必须是数组；
--     权限码合法性、每资源权限 ⊆ 全局权限等由应用层校验；
--   - permission_model 默认 legacy（旧三字段语义），显式保存每资源权限时升级 resource；
--   - 本次只建结构，不新增存量回填；旧表服务/知识库授权继续保留作兼容投影。
--
-- 幂等：ADD COLUMN / CREATE TABLE / CREATE INDEX 均带 IF NOT EXISTS；
--       约束先 DROP CONSTRAINT IF EXISTS 再 ADD；COMMENT 可重复执行。
-- 执行顺序：先执行本脚本，再启动新版 platform 服务（缺表/缺列时读 Key 会 500）。
-- 终态：已同步 deploy/postgres/migrations/002_platform.sql 与 091_comments.sql。
-- ============================================================================

BEGIN;

ALTER TABLE platform.open_api_keys
    ADD COLUMN IF NOT EXISTS permission_model character varying(16)
        DEFAULT 'legacy'::character varying NOT NULL;

ALTER TABLE platform.open_api_keys
    DROP CONSTRAINT IF EXISTS open_api_keys_permission_model_check;
ALTER TABLE platform.open_api_keys
    ADD CONSTRAINT open_api_keys_permission_model_check
    CHECK (permission_model IN ('legacy', 'resource'));

CREATE TABLE IF NOT EXISTS platform.open_api_key_resource_permissions (
    api_key_id character varying(64) NOT NULL,
    resource_key character varying(200) NOT NULL,
    permissions jsonb DEFAULT '[]'::jsonb NOT NULL
);

ALTER TABLE platform.open_api_key_resource_permissions
    DROP CONSTRAINT IF EXISTS open_api_key_resource_permissions_pkey;
ALTER TABLE platform.open_api_key_resource_permissions
    ADD CONSTRAINT open_api_key_resource_permissions_pkey
    PRIMARY KEY (api_key_id, resource_key);

ALTER TABLE platform.open_api_key_resource_permissions
    DROP CONSTRAINT IF EXISTS open_api_key_resource_permissions_permissions_array_check;
ALTER TABLE platform.open_api_key_resource_permissions
    ADD CONSTRAINT open_api_key_resource_permissions_permissions_array_check
    CHECK (jsonb_typeof(permissions) = 'array');

ALTER TABLE platform.open_api_key_resource_permissions
    DROP CONSTRAINT IF EXISTS open_api_key_resource_permissions_resource_key_nonempty_check;
ALTER TABLE platform.open_api_key_resource_permissions
    ADD CONSTRAINT open_api_key_resource_permissions_resource_key_nonempty_check
    CHECK (resource_key <> '');

CREATE INDEX IF NOT EXISTS idx_oak_resource_perms_permissions
    ON platform.open_api_key_resource_permissions USING gin (permissions);

COMMENT ON TABLE platform.open_api_key_resource_permissions IS
    '开放 API Key 每资源权限表：每资源一行，permissions 为权限码字符串数组';
COMMENT ON COLUMN platform.open_api_key_resource_permissions.api_key_id IS
    '关联的开放 API Key ID';
COMMENT ON COLUMN platform.open_api_key_resource_permissions.resource_key IS
    '资源键：service:<service_id> / knowledge_base:<knowledge_base_id> / service_kb:<service_id>::<knowledge_base_id>';
COMMENT ON COLUMN platform.open_api_key_resource_permissions.permissions IS
    '该资源上生效的权限码字符串数组（JSONB array）';
COMMENT ON COLUMN platform.open_api_keys.permission_model IS
    '资源授权模型：legacy=旧三字段语义，resource=每资源权限快照';

COMMIT;
