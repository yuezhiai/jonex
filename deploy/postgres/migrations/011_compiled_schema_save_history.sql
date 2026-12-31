CREATE TABLE IF NOT EXISTS knowledge_base.compiled_schema_save_history (
    id VARCHAR(64) PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL,
    knowledge_base_id VARCHAR(128) NOT NULL,
    data_source_id VARCHAR(64),
    schema_version INTEGER NOT NULL,
    snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
    saved_by VARCHAR(128),
    source VARCHAR(32) NOT NULL DEFAULT 'manual',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_cssh_tenant_kb
    ON knowledge_base.compiled_schema_save_history (tenant_id, knowledge_base_id, created_at DESC);
