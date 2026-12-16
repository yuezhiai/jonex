-- ============================================================================
-- 开放 API 知识编译作业表（2026-12-16）
--
-- 变更：
--   knowledge_base.open_api_compile_jobs 新建
--
-- 语义：
--   - CompileJob 是知识编译的统一内部作业抽象，适配三类引擎
--     （lightrag_ontology / openkb / jonex_wiki）；
--   - 对开放 API 只通过 platform.open_api_operations 暴露状态（job_id 与
--     operation_id 同值），本表保存引擎、scope、目标等编译语义；
--   - 同一 (tenant, kb, scope, target, engine) 进行中的作业唯一（部分唯一索引），
--     防止并发写同一文档/知识库；
--   - 保留期 30 天，过期记录由保留清理任务回收。
--
-- 幂等：CREATE TABLE IF NOT EXISTS / CREATE INDEX IF NOT EXISTS。
-- 执行顺序：先执行本脚本，再启动新版 knowledge-base 服务。
-- 终态：已同步 deploy/postgres/migrations/003_knowledge_base.sql。
-- ============================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS knowledge_base.open_api_compile_jobs (
    job_id varchar(64) NOT NULL,
    tenant_id varchar(64) NOT NULL,
    space_id varchar(64),
    knowledge_base_id varchar(64) NOT NULL,
    scope varchar(16) NOT NULL,
    target_id varchar(64) NOT NULL,
    engine varchar(32) NOT NULL,
    status varchar(16) NOT NULL,
    progress integer DEFAULT 0 NOT NULL,
    idempotency_key varchar(128),
    internal_task_id varchar(64),
    document_id varchar(64),
    error_code varchar(64),
    conflict_reason varchar(128),
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    finished_at timestamptz,
    expires_at timestamptz,
    PRIMARY KEY (job_id)
);

CREATE INDEX IF NOT EXISTS idx_open_api_compile_jobs_kb_status
    ON knowledge_base.open_api_compile_jobs USING btree (tenant_id, knowledge_base_id, status);

CREATE INDEX IF NOT EXISTS idx_open_api_compile_jobs_expires
    ON knowledge_base.open_api_compile_jobs USING btree (expires_at);

CREATE UNIQUE INDEX IF NOT EXISTS uq_open_api_compile_jobs_active_target
    ON knowledge_base.open_api_compile_jobs
    (tenant_id, knowledge_base_id, scope, target_id, engine)
    WHERE (status IN ('pending', 'running'));

COMMENT ON TABLE knowledge_base.open_api_compile_jobs IS
    '开放 API 知识编译作业（CompileJob）：job_id 与 operation_id 同值，字段口径与开放 API operation 保持一致';

COMMIT;
