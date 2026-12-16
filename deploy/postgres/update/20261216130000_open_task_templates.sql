-- ============================================================================
-- 开放任务模板与任务来源扩展（2026-12-16）
--
-- 变更：
--   task_center.open_task_templates 新建（冻结定义版本/资源清单/输入 schema/脱敏规则）
--   task_center.tasks + open_api_key_id（开放任务所有者 Key，普通任务为 NULL）
--   task_center.tasks.ck_tc_task_source 增加 open_api.task.execute
--
-- 幂等：CREATE TABLE IF NOT EXISTS；ADD COLUMN IF NOT EXISTS；
--       DROP CONSTRAINT IF EXISTS 后重建。
-- 执行顺序：先执行本脚本，再启动新版 task_center 服务。
-- 终态：已同步 deploy/postgres/migrations/005_task_center.sql。
-- ============================================================================

BEGIN;

ALTER TABLE task_center.tasks
    ADD COLUMN IF NOT EXISTS open_api_key_id character varying(64);

ALTER TABLE task_center.tasks
    DROP CONSTRAINT IF EXISTS ck_tc_task_source;

ALTER TABLE task_center.tasks
    ADD CONSTRAINT ck_tc_task_source CHECK (
        (task_source)::text = ANY (
            (ARRAY[
                'knowledge_base.file.manual_upload'::character varying,
                'knowledge_base.file.api_pull'::character varying,
                'knowledge_base.file.api_push'::character varying,
                'knowledge_base.file.storage_upload'::character varying,
                'knowledge_base.semantic.publish'::character varying,
                'knowledge_base.semantic.managed'::character varying,
                'task_center.task.manual_run'::character varying,
                'open_api.task.execute'::character varying
            ])::text[]
        )
    );

CREATE TABLE IF NOT EXISTS task_center.open_task_templates (
    template_id character varying(64) NOT NULL,
    tenant_id character varying(64) NOT NULL,
    space_id character varying(64) NOT NULL,
    name character varying(255) NOT NULL,
    description character varying(1024),
    definition_id character varying(64) NOT NULL,
    definition_version_no integer NOT NULL,
    definition_config jsonb NOT NULL,
    resource_manifest jsonb NOT NULL,
    input_schema jsonb,
    output_redaction_rules jsonb,
    enabled boolean DEFAULT true NOT NULL,
    version integer DEFAULT 1 NOT NULL,
    created_by character varying(128),
    updated_by character varying(128),
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    is_deleted smallint DEFAULT 0 NOT NULL,
    CONSTRAINT open_task_templates_pkey PRIMARY KEY (template_id)
);

CREATE INDEX IF NOT EXISTS idx_open_task_templates_scope
    ON task_center.open_task_templates USING btree (tenant_id, space_id, is_deleted);

COMMENT ON TABLE task_center.open_task_templates IS
    '开放任务模板：冻结任务定义版本、资源清单 manifest、输入 schema 与输出脱敏规则';
COMMENT ON COLUMN task_center.tasks.open_api_key_id IS
    '发起该任务的开放 API Key ID；仅任务中心/控制台任务为 NULL';

COMMIT;
