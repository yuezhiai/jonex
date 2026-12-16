-- ============================================================================
-- 知识文档归档来源与保留策略豁免列（2026-12-16）
--
-- 变更：
--   knowledge_base.knowledge_documents
--     + archive_origin   varchar(32) NULL
--     + retention_exempt boolean NOT NULL DEFAULT false
--
-- 语义：
--   - 开放 API 归档：archive_origin='open_api'、retention_exempt=true，
--     保留策略销毁扫描排除 retention_exempt=true 的文档（永不自动 destroy）；
--   - 内部用户 / 系统调度归档：archive_origin='internal'、retention_exempt=false；
--   - 恢复成功清空 archive_origin 并置 retention_exempt=false；
--   - 存量行 retention_exempt 默认 false，不影响既有保留策略行为。
--
-- 幂等：ADD COLUMN IF NOT EXISTS；COMMENT 可重复执行。
-- 执行顺序：先执行本脚本，再启动新版 knowledge-base 服务。
-- 终态：已同步 deploy/postgres/migrations/003_knowledge_base.sql。
-- ============================================================================

BEGIN;

ALTER TABLE knowledge_base.knowledge_documents
    ADD COLUMN IF NOT EXISTS archive_origin character varying(32),
    ADD COLUMN IF NOT EXISTS retention_exempt boolean DEFAULT false NOT NULL;

COMMENT ON COLUMN knowledge_base.knowledge_documents.archive_origin IS
    '归档来源：internal（内部/调度）/ open_api（开放 API）；未归档或历史行为 NULL';
COMMENT ON COLUMN knowledge_base.knowledge_documents.retention_exempt IS
    '保留策略豁免：true 时永不进入自动 destroy 候选（开放 API 归档置 true，恢复成功清 false）';

COMMIT;
