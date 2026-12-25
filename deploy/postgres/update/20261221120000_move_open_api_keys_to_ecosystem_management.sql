-- ============================================================================
-- 把开放 API Key 后端 7 张表从 platform schema 迁到 ecosystem_management schema
-- （2026-12-21）
--
-- 迁移范围（表名 / 列 / 约束 / 索引与 platform 现状完全一致，只改 schema）：
--   open_api_keys
--   open_api_key_service_grants
--   open_api_key_kb_grants
--   open_api_key_permissions
--   open_api_key_resource_permissions
--   open_api_operations
--   open_api_key_task_bindings
--
-- 数据搬迁：逐表按显式列名 INSERT ... SELECT，key_hash / key_prefix 原样搬迁；
-- 使用 ON CONFLICT DO NOTHING 保证重复执行幂等，并在删除旧表前断言新表行数
-- 不少于旧表。当前 7 张表之间没有跨 schema 外键；旧表上的索引随表删除。
--
-- ⚠️ 执行前请务必先备份这 7 张旧表（pg_dump 示例）：
--     pg_dump -h <host> -U jonex -d jonex \
--       -t platform.open_api_keys \
--       -t platform.open_api_key_service_grants \
--       -t platform.open_api_key_kb_grants \
--       -t platform.open_api_key_permissions \
--       -t platform.open_api_key_resource_permissions \
--       -t platform.open_api_operations \
--       -t platform.open_api_key_task_bindings \
--       -Fc -f open_api_keys_platform_backup.dump
--
-- ⚠️ 执行顺序：先停旧服务 / 维护窗口 → 执行本脚本 → 部署新版服务
--    （旧服务只读 platform.open_api_*，旧表删除后会立即报 relation does not exist；
--      新服务只读 ecosystem_management.open_api_*，脚本执行前新表为空）。
--
-- 旧表删除原因：全新库终态基线（migrations/013_ecosystem_management.sql）已不再
-- 包含 platform.open_api_* 表；若保留旧表会形成双表并存与数据漂移。删表前已复制
-- 全部数据并核对行数，失败时整份事务回滚。
--
-- 回滚指引：
--   1) 停止新服务，回退到引用 platform.open_api_* 的旧版本服务；
--   2) 用上面的 pg_dump 备份恢复 7 张 platform 表，例如
--        pg_restore -h <host> -U jonex -d jonex --schema=platform \
--          open_api_keys_platform_backup.dump
--      或手工把数据从 ecosystem_management.open_api_* 反向复制回 platform 同名表；
--   3) 确认旧表数据完整后，可删除 ecosystem_management 下的 7 张表，并从
--      public.schema_migrations 删除本脚本的登记行（仅在需要重新执行本脚本时）。
--
-- 幂等：建 schema/表/索引均带 IF NOT EXISTS；约束先 DROP IF EXISTS 再 ADD；
--       数据复制仅在旧表存在时执行，使用显式列名 + ON CONFLICT DO NOTHING；
--       旧表删除使用 DROP TABLE IF EXISTS。
-- 终态：已同步 deploy/postgres/migrations/001_schemas.sql（schema）、
--       013_ecosystem_management.sql（表/约束/索引）与 091_comments.sql（注释）。
-- ============================================================================

BEGIN;

-- ── 1. schema ─────────────────────────────────────────────────────────────

CREATE SCHEMA IF NOT EXISTS ecosystem_management;

-- ── 2. 表（终态结构，与 migrations/013_ecosystem_management.sql 一致） ─────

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

-- ── 3. 约束 ───────────────────────────────────────────────────────────────

ALTER TABLE ONLY ecosystem_management.open_api_key_kb_grants
    DROP CONSTRAINT IF EXISTS open_api_key_kb_grants_pkey;
ALTER TABLE ONLY ecosystem_management.open_api_key_kb_grants
    ADD CONSTRAINT open_api_key_kb_grants_pkey PRIMARY KEY (api_key_id, service_id, knowledge_base_id);

ALTER TABLE ONLY ecosystem_management.open_api_key_service_grants
    DROP CONSTRAINT IF EXISTS open_api_key_service_grants_pkey;
ALTER TABLE ONLY ecosystem_management.open_api_key_service_grants
    ADD CONSTRAINT open_api_key_service_grants_pkey PRIMARY KEY (api_key_id, service_id);

ALTER TABLE ONLY ecosystem_management.open_api_key_permissions
    DROP CONSTRAINT IF EXISTS open_api_key_permissions_pkey;
ALTER TABLE ONLY ecosystem_management.open_api_key_permissions
    ADD CONSTRAINT open_api_key_permissions_pkey PRIMARY KEY (api_key_id, permission_code);

ALTER TABLE ONLY ecosystem_management.open_api_key_resource_permissions
    DROP CONSTRAINT IF EXISTS open_api_key_resource_permissions_pkey;
ALTER TABLE ONLY ecosystem_management.open_api_key_resource_permissions
    ADD CONSTRAINT open_api_key_resource_permissions_pkey PRIMARY KEY (api_key_id, resource_key);

ALTER TABLE ONLY ecosystem_management.open_api_key_resource_permissions
    DROP CONSTRAINT IF EXISTS open_api_key_resource_permissions_permissions_array_check;
ALTER TABLE ONLY ecosystem_management.open_api_key_resource_permissions
    ADD CONSTRAINT open_api_key_resource_permissions_permissions_array_check CHECK (jsonb_typeof(permissions) = 'array');

ALTER TABLE ONLY ecosystem_management.open_api_key_resource_permissions
    DROP CONSTRAINT IF EXISTS open_api_key_resource_permissions_resource_key_nonempty_check;
ALTER TABLE ONLY ecosystem_management.open_api_key_resource_permissions
    ADD CONSTRAINT open_api_key_resource_permissions_resource_key_nonempty_check CHECK (resource_key <> '');

ALTER TABLE ONLY ecosystem_management.open_api_keys
    DROP CONSTRAINT IF EXISTS open_api_keys_key_hash_key;
ALTER TABLE ONLY ecosystem_management.open_api_keys
    ADD CONSTRAINT open_api_keys_key_hash_key UNIQUE (key_hash);

ALTER TABLE ONLY ecosystem_management.open_api_keys
    DROP CONSTRAINT IF EXISTS open_api_keys_permission_model_check;
ALTER TABLE ONLY ecosystem_management.open_api_keys
    ADD CONSTRAINT open_api_keys_permission_model_check CHECK (permission_model IN ('legacy', 'resource'));

ALTER TABLE ONLY ecosystem_management.open_api_keys
    DROP CONSTRAINT IF EXISTS open_api_keys_pkey;
ALTER TABLE ONLY ecosystem_management.open_api_keys
    ADD CONSTRAINT open_api_keys_pkey PRIMARY KEY (id);

ALTER TABLE ONLY ecosystem_management.open_api_operations
    DROP CONSTRAINT IF EXISTS open_api_operations_pkey;
ALTER TABLE ONLY ecosystem_management.open_api_operations
    ADD CONSTRAINT open_api_operations_pkey PRIMARY KEY (operation_id);

-- ── 4. 索引 ───────────────────────────────────────────────────────────────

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

-- ── 5. 注释（同步自 migrations/091_comments.sql 与历史增量） ───────────────

COMMENT ON COLUMN ecosystem_management.open_api_keys.space_id IS
    '所属领域空间（创建必填、不可改）；读取侧按此列做空间可见性收敛';
COMMENT ON COLUMN ecosystem_management.open_api_keys.permissions_initialized IS
    '接口权限是否已初始化；false 表示历史未初始化行（按运行时兼容集合解析）';
COMMENT ON COLUMN ecosystem_management.open_api_keys.create_request_hash IS
    '创建请求规范化指纹；用于 client_request_id 幂等重放判定（自动命名不影响）';
COMMENT ON COLUMN ecosystem_management.open_api_keys.permission_model IS
    '资源授权模型：legacy=旧三字段语义，resource=每资源权限快照';

COMMENT ON TABLE ecosystem_management.open_api_key_resource_permissions IS
    '开放 API Key 每资源权限表：每资源一行，permissions 为权限码字符串数组';
COMMENT ON COLUMN ecosystem_management.open_api_key_resource_permissions.api_key_id IS
    '关联的开放 API Key ID';
COMMENT ON COLUMN ecosystem_management.open_api_key_resource_permissions.resource_key IS
    '资源键：service:<service_id> / knowledge_base:<knowledge_base_id>；两层资源模型不再使用 service_kb 组合键';
COMMENT ON COLUMN ecosystem_management.open_api_key_resource_permissions.permissions IS
    '该资源生效的权限码字符串数组（JSONB array）；沿用默认模式存空数组';
COMMENT ON COLUMN ecosystem_management.open_api_key_resource_permissions.is_custom IS
    '资源授权模式：true=自定义完整快照，false=沿用全局默认权限实时推导';

COMMENT ON COLUMN ecosystem_management.open_api_operations.action IS
    '产生该 operation 的运行时动作名；存量行回填 open_api_submit_document';
COMMENT ON COLUMN ecosystem_management.open_api_operations.required_permission IS
    '创建时 Key 持有的接口权限码快照；为空时读取侧回退 document.write';
COMMENT ON COLUMN ecosystem_management.open_api_operations.target_type IS
    '目标资源类型：document / knowledge_base / ontology / data_source / service / task';
COMMENT ON COLUMN ecosystem_management.open_api_operations.target_id IS
    '目标资源 ID';
COMMENT ON COLUMN ecosystem_management.open_api_operations.space_id IS
    'Key 所属空间 / 目标空间（跨空间迁移后仍可判归属）';
COMMENT ON COLUMN ecosystem_management.open_api_operations.state_version IS
    '乐观状态版本：每次状态推进 +1，终态不可逆';

COMMENT ON TABLE ecosystem_management.open_api_key_task_bindings IS
    '开放 API Key 与开放任务模板的授权绑定（无跨 schema 外键，应用层校验租户与空间）';

-- ── 6. 数据复制（显式列名；旧表不存在时跳过，保证重复执行幂等） ────────────

DO $$
BEGIN
    IF to_regclass('platform.open_api_keys') IS NOT NULL THEN
        INSERT INTO ecosystem_management.open_api_keys (
            id, tenant_id, name, note, key_prefix, key_hash, space_id,
            client_request_id, create_request_hash, created_by, created_at,
            expires_at, disabled_at, revoked_at, revoked_by, last_used_at,
            last_used_ip, review_status, permissions_initialized,
            permission_model, is_deleted
        )
        SELECT
            id, tenant_id, name, note, key_prefix, key_hash, space_id,
            client_request_id, create_request_hash, created_by, created_at,
            expires_at, disabled_at, revoked_at, revoked_by, last_used_at,
            last_used_ip, review_status, permissions_initialized,
            permission_model, is_deleted
        FROM platform.open_api_keys
        ON CONFLICT DO NOTHING;
    END IF;

    IF to_regclass('platform.open_api_operations') IS NOT NULL THEN
        INSERT INTO ecosystem_management.open_api_operations (
            operation_id, tenant_id, service_id, key_id, idempotency_key,
            request_hash, status, progress, result_json, error_code,
            error_message, internal_task_id, document_id, created_at,
            updated_at, finished_at, expires_at, action, required_permission,
            target_type, target_id, space_id, state_version
        )
        SELECT
            operation_id, tenant_id, service_id, key_id, idempotency_key,
            request_hash, status, progress, result_json, error_code,
            error_message, internal_task_id, document_id, created_at,
            updated_at, finished_at, expires_at, action, required_permission,
            target_type, target_id, space_id, state_version
        FROM platform.open_api_operations
        ON CONFLICT DO NOTHING;
    END IF;

    IF to_regclass('platform.open_api_key_service_grants') IS NOT NULL THEN
        INSERT INTO ecosystem_management.open_api_key_service_grants (
            api_key_id, service_id, permission_level
        )
        SELECT api_key_id, service_id, permission_level
        FROM platform.open_api_key_service_grants
        ON CONFLICT DO NOTHING;
    END IF;

    IF to_regclass('platform.open_api_key_kb_grants') IS NOT NULL THEN
        INSERT INTO ecosystem_management.open_api_key_kb_grants (
            api_key_id, service_id, knowledge_base_id, can_write
        )
        SELECT api_key_id, service_id, knowledge_base_id, can_write
        FROM platform.open_api_key_kb_grants
        ON CONFLICT DO NOTHING;
    END IF;

    IF to_regclass('platform.open_api_key_permissions') IS NOT NULL THEN
        INSERT INTO ecosystem_management.open_api_key_permissions (
            api_key_id, permission_code
        )
        SELECT api_key_id, permission_code
        FROM platform.open_api_key_permissions
        ON CONFLICT DO NOTHING;
    END IF;

    IF to_regclass('platform.open_api_key_resource_permissions') IS NOT NULL THEN
        INSERT INTO ecosystem_management.open_api_key_resource_permissions (
            api_key_id, resource_key, permissions, is_custom
        )
        SELECT api_key_id, resource_key, permissions, is_custom
        FROM platform.open_api_key_resource_permissions
        ON CONFLICT DO NOTHING;
    END IF;

    IF to_regclass('platform.open_api_key_task_bindings') IS NOT NULL THEN
        INSERT INTO ecosystem_management.open_api_key_task_bindings (
            key_id, template_id, tenant_id, space_id, enabled,
            allowed_actions, input_constraints, created_by, updated_by,
            created_at, updated_at
        )
        SELECT
            key_id, template_id, tenant_id, space_id, enabled,
            allowed_actions, input_constraints, created_by, updated_by,
            created_at, updated_at
        FROM platform.open_api_key_task_bindings
        ON CONFLICT DO NOTHING;
    END IF;
END $$;

-- ── 7. 行数核对（新表行数不得少于旧表） ───────────────────────────────────

DO $$
DECLARE
    old_count bigint;
    new_count bigint;
BEGIN
    IF to_regclass('platform.open_api_keys') IS NOT NULL THEN
        SELECT count(*) INTO old_count FROM platform.open_api_keys;
        SELECT count(*) INTO new_count FROM ecosystem_management.open_api_keys;
        IF new_count < old_count THEN
            RAISE EXCEPTION 'open_api_keys 迁移行数不足：platform=% ecosystem_management=%', old_count, new_count;
        END IF;
    END IF;

    IF to_regclass('platform.open_api_operations') IS NOT NULL THEN
        SELECT count(*) INTO old_count FROM platform.open_api_operations;
        SELECT count(*) INTO new_count FROM ecosystem_management.open_api_operations;
        IF new_count < old_count THEN
            RAISE EXCEPTION 'open_api_operations 迁移行数不足：platform=% ecosystem_management=%', old_count, new_count;
        END IF;
    END IF;

    IF to_regclass('platform.open_api_key_service_grants') IS NOT NULL THEN
        SELECT count(*) INTO old_count FROM platform.open_api_key_service_grants;
        SELECT count(*) INTO new_count FROM ecosystem_management.open_api_key_service_grants;
        IF new_count < old_count THEN
            RAISE EXCEPTION 'open_api_key_service_grants 迁移行数不足：platform=% ecosystem_management=%', old_count, new_count;
        END IF;
    END IF;

    IF to_regclass('platform.open_api_key_kb_grants') IS NOT NULL THEN
        SELECT count(*) INTO old_count FROM platform.open_api_key_kb_grants;
        SELECT count(*) INTO new_count FROM ecosystem_management.open_api_key_kb_grants;
        IF new_count < old_count THEN
            RAISE EXCEPTION 'open_api_key_kb_grants 迁移行数不足：platform=% ecosystem_management=%', old_count, new_count;
        END IF;
    END IF;

    IF to_regclass('platform.open_api_key_permissions') IS NOT NULL THEN
        SELECT count(*) INTO old_count FROM platform.open_api_key_permissions;
        SELECT count(*) INTO new_count FROM ecosystem_management.open_api_key_permissions;
        IF new_count < old_count THEN
            RAISE EXCEPTION 'open_api_key_permissions 迁移行数不足：platform=% ecosystem_management=%', old_count, new_count;
        END IF;
    END IF;

    IF to_regclass('platform.open_api_key_resource_permissions') IS NOT NULL THEN
        SELECT count(*) INTO old_count FROM platform.open_api_key_resource_permissions;
        SELECT count(*) INTO new_count FROM ecosystem_management.open_api_key_resource_permissions;
        IF new_count < old_count THEN
            RAISE EXCEPTION 'open_api_key_resource_permissions 迁移行数不足：platform=% ecosystem_management=%', old_count, new_count;
        END IF;
    END IF;

    IF to_regclass('platform.open_api_key_task_bindings') IS NOT NULL THEN
        SELECT count(*) INTO old_count FROM platform.open_api_key_task_bindings;
        SELECT count(*) INTO new_count FROM ecosystem_management.open_api_key_task_bindings;
        IF new_count < old_count THEN
            RAISE EXCEPTION 'open_api_key_task_bindings 迁移行数不足：platform=% ecosystem_management=%', old_count, new_count;
        END IF;
    END IF;
END $$;

-- ── 8. 删除旧表（7 张表间无跨 schema 外键；索引/约束随表删除） ─────────────

DROP TABLE IF EXISTS platform.open_api_key_kb_grants;
DROP TABLE IF EXISTS platform.open_api_key_service_grants;
DROP TABLE IF EXISTS platform.open_api_key_permissions;
DROP TABLE IF EXISTS platform.open_api_key_resource_permissions;
DROP TABLE IF EXISTS platform.open_api_keys;
DROP TABLE IF EXISTS platform.open_api_operations;
DROP TABLE IF EXISTS platform.open_api_key_task_bindings;

COMMIT;
