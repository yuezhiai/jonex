-- ============================================================================
-- 开放 API 与 API Key — 新增 4 张凭据与授权表（2026-11-24）
--
-- 覆盖：新增 4 张表 + 主键/唯一约束 + 索引
--   platform.open_api_keys                  API Key 凭据与生命周期
--   platform.open_api_key_service_grants    服务授权（service × 权限等级）
--   platform.open_api_key_kb_grants         知识库授权（service × kb × 可写）
--   platform.open_api_operations            对外异步任务凭据（弱引用内部 task）
--
-- 与 migrations/002_platform.sql 的新库基线双写；两条路径必须保持一致，
-- 否则 tests/unit/test_deploy_migration_mirror.py 与 verify_schema_parity.sh 报差异。
--
-- 旧 platform.api_keys 表已删除（见 20261126103000_drop_legacy_api_keys.sql）；
-- 新功能一律使用 open_api_* 新表。
--
-- ⚠️ 执行顺序：执行本脚本 → 部署新代码 → 起服务（缺表时新代码读表会 500）。
--
-- 幂等：建表/索引全部 IF NOT EXISTS；约束先 DROP IF EXISTS 再 ADD；单文件单事务。
-- ============================================================================

BEGIN;

-- ── 1. 表 ────────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS platform.open_api_key_kb_grants (
    api_key_id character varying(64) NOT NULL,
    service_id character varying(64) NOT NULL,
    knowledge_base_id character varying(64) NOT NULL,
    can_write smallint DEFAULT 0 NOT NULL
);

CREATE TABLE IF NOT EXISTS platform.open_api_key_service_grants (
    api_key_id character varying(64) NOT NULL,
    service_id character varying(64) NOT NULL,
    permission_level character varying(16) DEFAULT 'call'::character varying NOT NULL
);

CREATE TABLE IF NOT EXISTS platform.open_api_keys (
    id character varying(64) NOT NULL,
    tenant_id character varying(64) NOT NULL,
    name character varying(255) DEFAULT ''::character varying NOT NULL,
    note character varying(512),
    key_prefix character varying(32) DEFAULT ''::character varying NOT NULL,
    key_hash character varying(64) NOT NULL,
    space_id character varying(64),
    client_request_id character varying(64),
    created_by character varying(128),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    expires_at timestamp with time zone,
    disabled_at timestamp with time zone,
    revoked_at timestamp with time zone,
    revoked_by character varying(128),
    last_used_at timestamp with time zone,
    last_used_ip character varying(64),
    review_status character varying(16) DEFAULT 'normal'::character varying NOT NULL,
    is_deleted integer DEFAULT 0 NOT NULL
);

CREATE TABLE IF NOT EXISTS platform.open_api_operations (
    operation_id character varying(64) NOT NULL,
    tenant_id character varying(64) NOT NULL,
    service_id character varying(64) NOT NULL,
    key_id character varying(64) NOT NULL,
    idempotency_key character varying(128),
    request_hash character varying(64),
    status character varying(16) DEFAULT 'pending'::character varying NOT NULL,
    progress integer DEFAULT 0 NOT NULL,
    result_json jsonb,
    error_code character varying(64),
    error_message text,
    internal_task_id character varying(64),
    document_id character varying(64),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    finished_at timestamp with time zone,
    expires_at timestamp with time zone
);

-- ── 2. 约束 ──────────────────────────────────────────────────────────────

ALTER TABLE ONLY platform.open_api_key_kb_grants
    DROP CONSTRAINT IF EXISTS open_api_key_kb_grants_pkey;
ALTER TABLE ONLY platform.open_api_key_kb_grants
    ADD CONSTRAINT open_api_key_kb_grants_pkey PRIMARY KEY (api_key_id, service_id, knowledge_base_id);

ALTER TABLE ONLY platform.open_api_key_service_grants
    DROP CONSTRAINT IF EXISTS open_api_key_service_grants_pkey;
ALTER TABLE ONLY platform.open_api_key_service_grants
    ADD CONSTRAINT open_api_key_service_grants_pkey PRIMARY KEY (api_key_id, service_id);

ALTER TABLE ONLY platform.open_api_keys
    DROP CONSTRAINT IF EXISTS open_api_keys_key_hash_key;
ALTER TABLE ONLY platform.open_api_keys
    ADD CONSTRAINT open_api_keys_key_hash_key UNIQUE (key_hash);

ALTER TABLE ONLY platform.open_api_keys
    DROP CONSTRAINT IF EXISTS open_api_keys_pkey;
ALTER TABLE ONLY platform.open_api_keys
    ADD CONSTRAINT open_api_keys_pkey PRIMARY KEY (id);

ALTER TABLE ONLY platform.open_api_operations
    DROP CONSTRAINT IF EXISTS open_api_operations_pkey;
ALTER TABLE ONLY platform.open_api_operations
    ADD CONSTRAINT open_api_operations_pkey PRIMARY KEY (operation_id);

-- ── 3. 索引 ──────────────────────────────────────────────────────────────

CREATE INDEX IF NOT EXISTS idx_oak_kb_grants_kb ON platform.open_api_key_kb_grants USING btree (knowledge_base_id);

CREATE INDEX IF NOT EXISTS idx_oak_svc_grants_service ON platform.open_api_key_service_grants USING btree (service_id);

CREATE INDEX IF NOT EXISTS idx_open_api_keys_space ON platform.open_api_keys USING btree (space_id);

CREATE INDEX IF NOT EXISTS idx_open_api_keys_tenant_active ON platform.open_api_keys USING btree (tenant_id) WHERE (revoked_at IS NULL);

CREATE INDEX IF NOT EXISTS idx_open_api_ops_expires ON platform.open_api_operations USING btree (expires_at);

CREATE INDEX IF NOT EXISTS idx_open_api_ops_tenant_status ON platform.open_api_operations USING btree (tenant_id, status);

CREATE UNIQUE INDEX IF NOT EXISTS uq_open_api_keys_tenant_reqid ON platform.open_api_keys USING btree (tenant_id, client_request_id) WHERE (client_request_id IS NOT NULL);

CREATE UNIQUE INDEX IF NOT EXISTS uq_open_api_ops_tenant_idem ON platform.open_api_operations USING btree (tenant_id, idempotency_key) WHERE (idempotency_key IS NOT NULL);

COMMIT;
