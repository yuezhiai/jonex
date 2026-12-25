-- ============================================================================
-- 租户级超管 API Key（V1.3，2026-12-23）
--
-- 变更：
--   ecosystem_management.open_api_tenant_super_keys          逻辑 Key（每租户唯一未撤销）
--   ecosystem_management.open_api_tenant_super_key_secrets  secret 版本（active/retiring/retired）
--
-- 幂等：CREATE TABLE/INDEX IF NOT EXISTS。
-- 执行顺序：先执行本脚本，再启动新版 business_domain / sidecar / gateway 服务。
-- 终态：已同步 deploy/postgres/migrations/013_ecosystem_management.sql 与 091_comments.sql。
-- ============================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS ecosystem_management.open_api_tenant_super_keys (
    id character varying(64) NOT NULL,
    tenant_id character varying(64) NOT NULL,
    name character varying(255) DEFAULT ''::character varying NOT NULL,
    note character varying(512),
    purpose character varying(255),
    owner character varying(128),
    created_by character varying(128) NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_by character varying(128),
    updated_at timestamp with time zone,
    expires_at timestamp with time zone,
    disabled_at timestamp with time zone,
    disabled_reason character varying(32),
    revoked_at timestamp with time zone,
    revoked_by character varying(128),
    last_used_at timestamp with time zone,
    last_used_ip character varying(64),
    is_deleted integer DEFAULT 0 NOT NULL,
    CONSTRAINT open_api_tenant_super_keys_pkey PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS ecosystem_management.open_api_tenant_super_key_secrets (
    key_id character varying(64) NOT NULL,
    version integer NOT NULL,
    key_hash character varying(64) NOT NULL,
    key_prefix character varying(32) NOT NULL,
    status character varying(16) DEFAULT 'active'::character varying NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    created_by character varying(128) NOT NULL,
    retiring_until timestamp with time zone,
    retired_at timestamp with time zone,
    CONSTRAINT open_api_tenant_super_key_secrets_pkey PRIMARY KEY (key_id, version)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_open_api_tenant_super_keys_tenant_active
    ON ecosystem_management.open_api_tenant_super_keys USING btree (tenant_id)
    WHERE (revoked_at IS NULL AND is_deleted = 0);

CREATE UNIQUE INDEX IF NOT EXISTS uq_open_api_tenant_super_key_secrets_hash
    ON ecosystem_management.open_api_tenant_super_key_secrets USING btree (key_hash);

CREATE INDEX IF NOT EXISTS idx_open_api_tenant_super_keys_tenant
    ON ecosystem_management.open_api_tenant_super_keys USING btree (tenant_id);

CREATE INDEX IF NOT EXISTS idx_open_api_tenant_super_key_secrets_key
    ON ecosystem_management.open_api_tenant_super_key_secrets USING btree (key_id, status);

COMMENT ON TABLE ecosystem_management.open_api_tenant_super_keys IS
    '租户级超管 API Key（每租户最多一张未撤销；只存元数据，不存明文与哈希）';
COMMENT ON TABLE ecosystem_management.open_api_tenant_super_key_secrets IS
    '租户超管 API Key 的 secret 版本（仅存 HMAC-SHA256 哈希与前 8 位前缀；最多 1 active + 1 retiring）';

COMMIT;
