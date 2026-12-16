-- ============================================================================
-- 开放 API Key 任务模板绑定（2026-12-16）
--
-- 变更：
--   platform.open_api_key_task_bindings 新建（Key ↔ 模板，同租户同空间）
--
-- 幂等：CREATE TABLE IF NOT EXISTS / CREATE INDEX IF NOT EXISTS。
-- 执行顺序：先执行本脚本，再启动新版 platform / task_center 服务。
-- 终态：已同步 deploy/postgres/migrations/002_platform.sql。
-- ============================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS platform.open_api_key_task_bindings (
    key_id character varying(64) NOT NULL,
    template_id character varying(64) NOT NULL,
    tenant_id character varying(64) NOT NULL,
    space_id character varying(64) NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    allowed_actions jsonb DEFAULT '["read","execute","stop","retry"]'::jsonb NOT NULL,
    input_constraints jsonb,
    created_by character varying(128),
    updated_by character varying(128),
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT open_api_key_task_bindings_pkey PRIMARY KEY (key_id, template_id)
);

CREATE INDEX IF NOT EXISTS idx_open_api_key_task_bindings_template
    ON platform.open_api_key_task_bindings USING btree (tenant_id, template_id);

COMMENT ON TABLE platform.open_api_key_task_bindings IS
    '开放 API Key 与开放任务模板的授权绑定（无跨 schema 外键，应用层校验租户与空间）';

COMMIT;
