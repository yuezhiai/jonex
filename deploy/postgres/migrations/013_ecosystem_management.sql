-- ============================================================================
-- 生态管理库：开放 API Key 与授权
-- ============================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS ecosystem_management.open_api_key_kb_grants (
    api_key_id character varying(64) NOT NULL,
    service_id character varying(64) NOT NULL,
    knowledge_base_id character varying(64) NOT NULL,
    can_write smallint DEFAULT 0 NOT NULL
);

CREATE TABLE IF NOT EXISTS ecosystem_management.open_api_key_service_grants (
    api_key_id character varying(64) NOT NULL,
    service_id character varying(64) NOT NULL,
    permission_level character varying(16) DEFAULT 'call'::character varying NOT NULL
);

CREATE TABLE IF NOT EXISTS ecosystem_management.open_api_key_permissions (
    api_key_id character varying(64) NOT NULL,
    permission_code character varying(128) NOT NULL
);

CREATE TABLE IF NOT EXISTS ecosystem_management.open_api_key_resource_permissions (
    api_key_id character varying(64) NOT NULL,
    resource_key character varying(200) NOT NULL,
    permissions jsonb DEFAULT '[]'::jsonb NOT NULL,
    is_custom boolean DEFAULT true NOT NULL
);

CREATE TABLE IF NOT EXISTS ecosystem_management.open_api_keys (
    id character varying(64) NOT NULL,
    tenant_id character varying(64) NOT NULL,
    name character varying(255) DEFAULT ''::character varying NOT NULL,
    note character varying(512),
    key_prefix character varying(32) DEFAULT ''::character varying NOT NULL,
    key_hash character varying(64) NOT NULL,
    space_id character varying(64) NOT NULL,
    client_request_id character varying(64),
    create_request_hash character varying(128),
    created_by character varying(128),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    expires_at timestamp with time zone,
    disabled_at timestamp with time zone,
    revoked_at timestamp with time zone,
    revoked_by character varying(128),
    last_used_at timestamp with time zone,
    last_used_ip character varying(64),
    review_status character varying(16) DEFAULT 'normal'::character varying NOT NULL,
    permissions_initialized boolean DEFAULT false NOT NULL,
    permission_model character varying(16) DEFAULT 'legacy'::character varying NOT NULL,
    is_deleted integer DEFAULT 0 NOT NULL
);

CREATE TABLE IF NOT EXISTS ecosystem_management.open_api_operations (
    operation_id character varying(64) NOT NULL,
    tenant_id character varying(64) NOT NULL,
    service_id character varying(64),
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
    expires_at timestamp with time zone,
    action character varying(64),
    required_permission character varying(128),
    target_type character varying(32),
    target_id character varying(64),
    space_id character varying(64),
    state_version integer DEFAULT 0 NOT NULL
);

-- 2026-12-16：开放 API Key ↔ 开放任务模板绑定。
CREATE TABLE IF NOT EXISTS ecosystem_management.open_api_key_task_bindings (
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

ALTER TABLE ONLY ecosystem_management.open_api_key_kb_grants
    ADD CONSTRAINT open_api_key_kb_grants_pkey PRIMARY KEY (api_key_id, service_id, knowledge_base_id);

ALTER TABLE ONLY ecosystem_management.open_api_key_service_grants
    ADD CONSTRAINT open_api_key_service_grants_pkey PRIMARY KEY (api_key_id, service_id);

ALTER TABLE ONLY ecosystem_management.open_api_key_permissions
    ADD CONSTRAINT open_api_key_permissions_pkey PRIMARY KEY (api_key_id, permission_code);

ALTER TABLE ONLY ecosystem_management.open_api_key_resource_permissions
    ADD CONSTRAINT open_api_key_resource_permissions_pkey PRIMARY KEY (api_key_id, resource_key);

ALTER TABLE ONLY ecosystem_management.open_api_key_resource_permissions
    ADD CONSTRAINT open_api_key_resource_permissions_permissions_array_check CHECK (jsonb_typeof(permissions) = 'array');

ALTER TABLE ONLY ecosystem_management.open_api_key_resource_permissions
    ADD CONSTRAINT open_api_key_resource_permissions_resource_key_nonempty_check CHECK (resource_key <> '');

ALTER TABLE ONLY ecosystem_management.open_api_keys
    ADD CONSTRAINT open_api_keys_key_hash_key UNIQUE (key_hash);

ALTER TABLE ONLY ecosystem_management.open_api_keys
    ADD CONSTRAINT open_api_keys_permission_model_check CHECK (permission_model IN ('legacy', 'resource'));

ALTER TABLE ONLY ecosystem_management.open_api_keys
    ADD CONSTRAINT open_api_keys_pkey PRIMARY KEY (id);

ALTER TABLE ONLY ecosystem_management.open_api_operations
    ADD CONSTRAINT open_api_operations_pkey PRIMARY KEY (operation_id);

CREATE INDEX IF NOT EXISTS idx_oak_kb_grants_kb ON ecosystem_management.open_api_key_kb_grants USING btree (knowledge_base_id);

CREATE INDEX IF NOT EXISTS idx_oak_svc_grants_service ON ecosystem_management.open_api_key_service_grants USING btree (service_id);

CREATE INDEX IF NOT EXISTS idx_oak_permissions_code ON ecosystem_management.open_api_key_permissions USING btree (permission_code);

CREATE INDEX IF NOT EXISTS idx_oak_resource_perms_permissions ON ecosystem_management.open_api_key_resource_permissions USING gin (permissions);

CREATE INDEX IF NOT EXISTS idx_open_api_keys_space ON ecosystem_management.open_api_keys USING btree (space_id);

CREATE INDEX IF NOT EXISTS idx_open_api_keys_tenant_active ON ecosystem_management.open_api_keys USING btree (tenant_id) WHERE (revoked_at IS NULL);

CREATE INDEX IF NOT EXISTS idx_open_api_ops_expires ON ecosystem_management.open_api_operations USING btree (expires_at);

CREATE INDEX IF NOT EXISTS idx_open_api_ops_tenant_status ON ecosystem_management.open_api_operations USING btree (tenant_id, status);

CREATE UNIQUE INDEX IF NOT EXISTS uq_open_api_keys_tenant_reqid ON ecosystem_management.open_api_keys USING btree (tenant_id, client_request_id) WHERE (client_request_id IS NOT NULL);

CREATE UNIQUE INDEX IF NOT EXISTS uq_open_api_ops_tenant_idem ON ecosystem_management.open_api_operations USING btree (tenant_id, idempotency_key) WHERE (idempotency_key IS NOT NULL);

CREATE INDEX IF NOT EXISTS idx_open_api_key_task_bindings_template
    ON ecosystem_management.open_api_key_task_bindings USING btree (tenant_id, template_id);

CREATE UNIQUE INDEX IF NOT EXISTS uq_open_api_tenant_super_keys_tenant_active
    ON ecosystem_management.open_api_tenant_super_keys USING btree (tenant_id)
    WHERE (revoked_at IS NULL AND is_deleted = 0);

CREATE UNIQUE INDEX IF NOT EXISTS uq_open_api_tenant_super_key_secrets_hash
    ON ecosystem_management.open_api_tenant_super_key_secrets USING btree (key_hash);

CREATE INDEX IF NOT EXISTS idx_open_api_tenant_super_keys_tenant
    ON ecosystem_management.open_api_tenant_super_keys USING btree (tenant_id);

CREATE INDEX IF NOT EXISTS idx_open_api_tenant_super_key_secrets_key
    ON ecosystem_management.open_api_tenant_super_key_secrets USING btree (key_id, status);

COMMIT;
