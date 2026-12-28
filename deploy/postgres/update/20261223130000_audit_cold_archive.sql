-- 审计日志冷存储表（热保留期到期后归档，冷保留期到期后删除）。
-- 幂等：可重复执行；不涉及存量数据迁移，调度器首轮按归档窗口自动迁移。
CREATE TABLE IF NOT EXISTS platform.audit_logs_cold (
    id bigint NOT NULL,
    tenant_id character varying(64),
    user_id bigint,
    username character varying(128),
    ip character varying(64),
    action character varying(64) NOT NULL,
    resource character varying(128),
    resource_id character varying(255),
    status_code smallint,
    duration_ms bigint,
    request_params jsonb,
    response_body jsonb,
    error_stack text,
    trace_id character varying(128),
    log_type character varying(32),
    service_name character varying(64),
    outcome character varying(16),
    log_level character varying(16),
    error_message text,
    method character varying(8),
    path character varying(512),
    key_id character varying(64),
    key_prefix character varying(32),
    created_at timestamp without time zone,
    updated_at timestamp without time zone,
    archived_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT audit_logs_cold_pkey PRIMARY KEY (id)
);
CREATE INDEX IF NOT EXISTS idx_audit_logs_cold_tenant_created
    ON platform.audit_logs_cold (tenant_id, created_at);
CREATE INDEX IF NOT EXISTS idx_audit_logs_cold_created
    ON platform.audit_logs_cold (created_at);
CREATE INDEX IF NOT EXISTS idx_audit_logs_cold_key_id
    ON platform.audit_logs_cold (key_id);
CREATE INDEX IF NOT EXISTS idx_audit_logs_cold_key_prefix
    ON platform.audit_logs_cold (key_prefix);
