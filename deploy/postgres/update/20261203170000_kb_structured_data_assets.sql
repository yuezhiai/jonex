-- 结构化数据资产执行计划：阶段 0A / 一 / 二 A / 二 B 的增量 DDL 与任务定义合并。
--
-- 合并范围：20261130151925 至 20261204193000 之间尚未提交的增量脚本。
-- 所有 DDL/种子数据保持幂等，按原时间顺序执行。

BEGIN;

-- >>> 20261130151925_structured_data_assets.sql
-- 阶段一：结构化数据资产的最小运行/转换/发布扩展。
--
-- 只建 Knowledge Base 侧的运行与发布记录；资产标识复用 data_governance 的
-- asset_type/asset_id，不建资产主表，也不在发布事务里写治理表。


CREATE TABLE IF NOT EXISTS knowledge_base.kb_data_ingestion_runs (
    id character varying(64) NOT NULL,
    tenant_id character varying(64) NOT NULL,
    space_id character varying(64),
    knowledge_base_id character varying(128) NOT NULL,
    document_id character varying(64) NOT NULL,
    asset_type character varying(32) DEFAULT 'file_table'::character varying NOT NULL,
    asset_id character varying(256) NOT NULL,
    source_hash character varying(64) NOT NULL,
    table_sig character varying(64) DEFAULT ''::character varying NOT NULL,
    table_index integer DEFAULT 0 NOT NULL,
    status character varying(32) DEFAULT 'draft'::character varying NOT NULL,
    stage character varying(32),
    error_message text,
    profile_json jsonb DEFAULT '{}'::jsonb NOT NULL,
    manifest_json jsonb DEFAULT '{}'::jsonb NOT NULL,
    build_spec_hash character varying(64),
    created_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    is_deleted smallint DEFAULT 0 NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (tenant_id, knowledge_base_id, asset_id, source_hash, table_sig, table_index)
);

CREATE INDEX IF NOT EXISTS idx_kb_data_runs_kb
    ON knowledge_base.kb_data_ingestion_runs USING btree (tenant_id, knowledge_base_id);
CREATE INDEX IF NOT EXISTS idx_kb_data_runs_doc
    ON knowledge_base.kb_data_ingestion_runs USING btree (tenant_id, knowledge_base_id, document_id);
CREATE INDEX IF NOT EXISTS idx_kb_data_runs_asset
    ON knowledge_base.kb_data_ingestion_runs USING btree (tenant_id, knowledge_base_id, asset_id);

CREATE TABLE IF NOT EXISTS knowledge_base.kb_data_transformation_versions (
    id character varying(64) NOT NULL,
    tenant_id character varying(64) NOT NULL,
    knowledge_base_id character varying(128) NOT NULL,
    asset_id character varying(256) NOT NULL,
    version integer NOT NULL,
    spec_json jsonb NOT NULL,
    build_spec_hash character varying(64) NOT NULL,
    status character varying(32) DEFAULT 'draft'::character varying NOT NULL,
    created_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    is_deleted smallint DEFAULT 0 NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (tenant_id, knowledge_base_id, asset_id, version)
);

CREATE INDEX IF NOT EXISTS idx_kb_data_versions_asset
    ON knowledge_base.kb_data_transformation_versions USING btree
    (tenant_id, knowledge_base_id, asset_id, version DESC);

CREATE TABLE IF NOT EXISTS knowledge_base.kb_semantic_publications (
    id character varying(64) NOT NULL,
    tenant_id character varying(64) NOT NULL,
    space_id character varying(64),
    knowledge_base_id character varying(128) NOT NULL,
    asset_type character varying(32) DEFAULT 'file_table'::character varying NOT NULL,
    asset_id character varying(256) NOT NULL,
    ingestion_run_id character varying(64),
    transformation_version_id character varying(64),
    semantic_schema character varying(128) NOT NULL,
    table_name character varying(128) NOT NULL,
    active_version integer DEFAULT 1 NOT NULL,
    source_hash character varying(64) NOT NULL,
    build_spec_hash character varying(64) NOT NULL,
    row_count bigint DEFAULT 0 NOT NULL,
    column_count integer DEFAULT 0 NOT NULL,
    status character varying(32) DEFAULT 'active'::character varying NOT NULL,
    published_at timestamp without time zone,
    created_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    is_deleted smallint DEFAULT 0 NOT NULL,
    PRIMARY KEY (id)
);

CREATE INDEX IF NOT EXISTS idx_kb_semantic_pub_kb
    ON knowledge_base.kb_semantic_publications USING btree (tenant_id, knowledge_base_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_kb_semantic_pub_active
    ON knowledge_base.kb_semantic_publications USING btree
    (tenant_id, knowledge_base_id, asset_id)
    WHERE (is_deleted = 0);


-- >>> 20261130160000_add_csv_text_parser.sql
-- 阶段 0A：CSV/TSV 纳入文本解析器。
--
-- 背景：`atomic-rag` 的纯文本分支（`Parser.TEXT_FORMATS`）此前不含 .csv/.tsv，
-- CSV 上传会被路由到 MinerU 批处理接口并返回 "unsupported file type"；而
-- `_resolve_parser_preset` 又按解析器声明的 `file_types` 选 preset，所以即使
-- 修了 parser，KB 侧仍会以「没有支持 .csv 的解析器」拒绝上传。
--
-- 归属 text_parse：CSV 先按文本读入（atomic-rag `parse_text`），随后由
-- ParseStage 的 `_merge_csv_native_table` 用 TableReader 转成表格 item。
-- 不改 document_parse（MinerU 不支持 CSV）。
--
-- 幂等：只在 file_types 尚未包含该后缀时追加。

UPDATE business_domain.parser_configs
SET file_types = file_types || '["CSV"]'::jsonb
WHERE id = 'text_parse'
  AND NOT (file_types @> '["CSV"]'::jsonb);

UPDATE business_domain.parser_configs
SET file_types = file_types || '["TSV"]'::jsonb
WHERE id = 'text_parse'
  AND NOT (file_types @> '["TSV"]'::jsonb);

-- >>> 20261130173000_add_verified_query_expected_summary.sql
-- 阶段一：verified query 登记发布回归的期望结果摘要（方案 §9.5）。
-- 空对象 = 发布时只校验可执行，不比较结果值。
--
-- 存量库可能从未回放 003（verified query 功能上线后新建的表），这里先幂等
-- 建表再补列；表/索引/约束定义与 `migrations/003_knowledge_base.sql` 对齐。
CREATE TABLE IF NOT EXISTS knowledge_base.nl2sql_verified_queries (
    id character varying(64) NOT NULL PRIMARY KEY,
    tenant_id character varying(64) NOT NULL,
    knowledge_base_id character varying(128) NOT NULL,
    data_source_id character varying(64) DEFAULT ''::character varying NOT NULL,
    name character varying(128) NOT NULL,
    description character varying(500) DEFAULT ''::character varying NOT NULL,
    questions jsonb DEFAULT '[]'::jsonb NOT NULL,
    sql_template text DEFAULT ''::text NOT NULL,
    params jsonb DEFAULT '[]'::jsonb NOT NULL,
    expected_summary jsonb DEFAULT '{}'::jsonb NOT NULL,
    status character varying(16) DEFAULT 'draft'::character varying NOT NULL,
    version integer DEFAULT 1 NOT NULL,
    created_by character varying(64),
    updated_by character varying(64),
    activated_by character varying(64),
    activated_at timestamp with time zone,
    is_deleted smallint DEFAULT 0 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_n2s_vq_params CHECK ((jsonb_typeof(params) = 'array'::text)),
    CONSTRAINT ck_n2s_vq_questions CHECK (((jsonb_typeof(questions) = 'array'::text) AND (jsonb_array_length(questions) >= 1))),
    CONSTRAINT ck_n2s_vq_status CHECK (((status)::text = ANY ((ARRAY['draft'::character varying, 'active'::character varying, 'retired'::character varying])::text[])))
);

ALTER TABLE knowledge_base.nl2sql_verified_queries
    ADD COLUMN IF NOT EXISTS expected_summary jsonb DEFAULT '{}'::jsonb NOT NULL;

CREATE INDEX IF NOT EXISTS idx_n2s_vq_lookup
    ON knowledge_base.nl2sql_verified_queries
    USING btree (tenant_id, knowledge_base_id, data_source_id, status);

CREATE UNIQUE INDEX IF NOT EXISTS uq_n2s_vq_name
    ON knowledge_base.nl2sql_verified_queries
    USING btree (tenant_id, knowledge_base_id, data_source_id, name)
    WHERE (is_deleted = 0);

-- >>> 20261201120000_add_kb_auto_publish_verified_tables.sql
-- 阶段 1.5：解析完成后自动发布 verified 简单单表（默认开，KB 级可关）。
-- 复杂/降级表不自动转换，仍走转换预览确认。
ALTER TABLE knowledge_base.knowledge_info
    ADD COLUMN IF NOT EXISTS auto_publish_verified_tables boolean DEFAULT true NOT NULL;

-- >>> 20261203120000_kb_semantic_publish_task.sql
-- 阶段一：semantic 发布的 Task Center 任务、租约/fencing 字段与 staged 编译 Schema。
--
-- 1. kb_data_ingestion_runs 增加任务/租约/fencing 列；
-- 2. ontology_compiled_schemas 增加 staged 编译 Schema 列；
-- 3. task_catalog_steps 增加 publish 步骤；
-- 4. 新增系统任务定义 kb-semantic-publish（单步骤 publish_1）。

ALTER TABLE task_center.tasks
    DROP CONSTRAINT IF EXISTS ck_tc_task_source;
ALTER TABLE task_center.tasks
    ADD CONSTRAINT ck_tc_task_source CHECK (
        (task_source)::text = ANY ((ARRAY[
            'knowledge_base.file.manual_upload'::character varying,
            'knowledge_base.file.api_pull'::character varying,
            'knowledge_base.file.api_push'::character varying,
            'knowledge_base.file.storage_upload'::character varying,
            'knowledge_base.semantic.publish'::character varying,
            'task_center.task.manual_run'::character varying
        ])::text[])
    );

ALTER TABLE knowledge_base.kb_data_ingestion_runs
    ADD COLUMN IF NOT EXISTS task_center_task_id character varying(64),
    ADD COLUMN IF NOT EXISTS execution_id character varying(64),
    ADD COLUMN IF NOT EXISTS lease_owner character varying(128),
    ADD COLUMN IF NOT EXISTS lease_expires_at timestamp without time zone,
    ADD COLUMN IF NOT EXISTS fencing_token bigint DEFAULT 0 NOT NULL,
    ADD COLUMN IF NOT EXISTS cancel_requested boolean DEFAULT false NOT NULL;

CREATE INDEX IF NOT EXISTS idx_kb_data_runs_task
    ON knowledge_base.kb_data_ingestion_runs USING btree (task_center_task_id)
    WHERE task_center_task_id IS NOT NULL;

ALTER TABLE knowledge_base.ontology_compiled_schemas
    ADD COLUMN IF NOT EXISTS staged_spec_hash character varying(64),
    ADD COLUMN IF NOT EXISTS staged_entity_types jsonb,
    ADD COLUMN IF NOT EXISTS staged_relation_types jsonb,
    ADD COLUMN IF NOT EXISTS staged_at timestamp with time zone;

INSERT INTO task_center.task_catalog_steps
  (id, step_code, name, runner_code, max_concurrency, timeout_seconds,
   input_schema, output_schema)
VALUES
  ('step-publish', 'publish', '语义表发布', 'knowledge_base', 15, 25200,
   '{"document_id":{"type":"string","required":true},"knowledge_base_id":{"type":"string","required":true},"table_index":{"type":"number","required":false},"transform":{"type":"object","required":false,"abstract":true},"expected_spec_hash":{"type":"string","required":false}}',
   '{"published":{"type":"number","required":true},"skipped":{"type":"number","required":true}}')
ON CONFLICT (step_code) DO NOTHING;

UPDATE task_center.task_catalog_steps
   SET max_concurrency = 15
 WHERE step_code = 'publish';

INSERT INTO task_center.task_definitions
  (id, scope, tenant_id, space_id, name, description, status, current_version_no)
VALUES
  ('definition-kb-semantic-publish', 'system', NULL, NULL,
   '知识库语义表发布', '将结构化文件表格发布为 semantic 数据资产', 'published', 1)
ON CONFLICT (id) DO NOTHING;

INSERT INTO task_center.task_definition_versions
  (id, scope, tenant_id, definition_id, space_id, version_no, status, config, published_at)
VALUES
  ('version-kb-semantic-publish-v1', 'system', NULL,
   'definition-kb-semantic-publish', NULL, 1, 'published',
   '{"start":{"node_id":"start","inputs":{"document_id":{"type":"string","required":true},"knowledge_base_id":{"type":"string","required":true},"table_index":{"type":"number","required":false},"transform":{"type":"object","required":false,"abstract":true},"expected_spec_hash":{"type":"string","required":false}}},"steps":[{"node_id":"publish_1","step_code":"publish","depends_on":[],"next_steps":[],"sort":1,"timeout_seconds":25200,"max_retries":2,"on_retry_exhausted":"terminate","bind_inputs":{"document_id":"@task.inputs.document_id","knowledge_base_id":"@task.inputs.knowledge_base_id","table_index":"@task.inputs.table_index","transform":"@task.inputs.transform","expected_spec_hash":"@task.inputs.expected_spec_hash"}}],"end":{"node_id":"end","outputs":{}}}',
   CURRENT_TIMESTAMP)
ON CONFLICT (id) DO NOTHING;

-- >>> 20261203130000_kb_semantic_publish_steps.sql
-- 数据资产发布四步流水线：table_parse → table_profile → table_curate → table_publish。
-- 旧版 definition v1 的单 publish 步骤保留，存量任务可查。

INSERT INTO task_center.task_catalog_steps
  (id, step_code, name, runner_code, max_concurrency, timeout_seconds,
   input_schema, output_schema)
VALUES
  ('step-table-parse', 'table_parse', '表格解析', 'knowledge_base', 15, 25200,
   '{"document_id":{"type":"string","required":true},"knowledge_base_id":{"type":"string","required":true},"table_index":{"type":"number","required":false},"transform":{"type":"object","required":false,"abstract":true},"expected_spec_hash":{"type":"string","required":false}}',
   '{"document_count":{"type":"number","required":true},"cache_hit":{"type":"boolean","required":true},"source_hash":{"type":"string","required":true}}'),
  ('step-table-profile', 'table_profile', '表格画像', 'knowledge_base', 15, 25200,
   '{"document_id":{"type":"string","required":true},"knowledge_base_id":{"type":"string","required":true},"table_index":{"type":"number","required":false},"transform":{"type":"object","required":false,"abstract":true},"expected_spec_hash":{"type":"string","required":false}}',
   '{"table_count":{"type":"number","required":true},"pending_count":{"type":"number","required":true},"convertible_count":{"type":"number","required":true}}'),
  ('step-table-curate', 'table_curate', '表格转换', 'knowledge_base', 15, 25200,
   '{"document_id":{"type":"string","required":true},"knowledge_base_id":{"type":"string","required":true},"table_index":{"type":"number","required":false},"transform":{"type":"object","required":false,"abstract":true},"expected_spec_hash":{"type":"string","required":false}}',
   '{"table_count":{"type":"number","required":true},"blocked_count":{"type":"number","required":true},"spec_hash":{"type":"string","required":true}}'),
  ('step-table-publish', 'table_publish', '语义表发布', 'knowledge_base', 15, 25200,
   '{"document_id":{"type":"string","required":true},"knowledge_base_id":{"type":"string","required":true},"table_index":{"type":"number","required":false},"transform":{"type":"object","required":false,"abstract":true},"expected_spec_hash":{"type":"string","required":false}}',
   '{"published":{"type":"number","required":true},"skipped":{"type":"number","required":true}}')
ON CONFLICT (step_code) DO NOTHING;

INSERT INTO task_center.task_definition_versions
  (id, scope, tenant_id, definition_id, space_id, version_no, status, config, published_at)
VALUES
  ('version-kb-semantic-publish-v2', 'system', NULL,
   'definition-kb-semantic-publish', NULL, 2, 'published',
   '{"start":{"node_id":"start","inputs":{"document_id":{"type":"string","required":true},"knowledge_base_id":{"type":"string","required":true},"table_index":{"type":"number","required":false},"transform":{"type":"object","required":false,"abstract":true},"expected_spec_hash":{"type":"string","required":false}}},"steps":[{"node_id":"table_parse_1","step_code":"table_parse","depends_on":[],"next_steps":["table_profile_1"],"sort":1,"timeout_seconds":25200,"max_retries":2,"on_retry_exhausted":"terminate","bind_inputs":{"document_id":"@task.inputs.document_id","knowledge_base_id":"@task.inputs.knowledge_base_id","table_index":"@task.inputs.table_index","transform":"@task.inputs.transform","expected_spec_hash":"@task.inputs.expected_spec_hash"}},{"node_id":"table_profile_1","step_code":"table_profile","depends_on":["table_parse_1"],"next_steps":["table_curate_1"],"sort":2,"timeout_seconds":25200,"max_retries":0,"on_retry_exhausted":"terminate","bind_inputs":{"document_id":"@task.inputs.document_id","knowledge_base_id":"@task.inputs.knowledge_base_id","table_index":"@task.inputs.table_index","transform":"@task.inputs.transform","expected_spec_hash":"@task.inputs.expected_spec_hash"}},{"node_id":"table_curate_1","step_code":"table_curate","depends_on":["table_profile_1"],"next_steps":["table_publish_1"],"sort":3,"timeout_seconds":25200,"max_retries":0,"on_retry_exhausted":"terminate","bind_inputs":{"document_id":"@task.inputs.document_id","knowledge_base_id":"@task.inputs.knowledge_base_id","table_index":"@task.inputs.table_index","transform":"@task.inputs.transform","expected_spec_hash":"@task.inputs.expected_spec_hash"}},{"node_id":"table_publish_1","step_code":"table_publish","depends_on":["table_curate_1"],"next_steps":[],"sort":4,"timeout_seconds":25200,"max_retries":2,"on_retry_exhausted":"terminate","bind_inputs":{"document_id":"@task.inputs.document_id","knowledge_base_id":"@task.inputs.knowledge_base_id","table_index":"@task.inputs.table_index","transform":"@task.inputs.transform","expected_spec_hash":"@task.inputs.expected_spec_hash"}}],"end":{"node_id":"end","outputs":{}}}',
   CURRENT_TIMESTAMP)
ON CONFLICT (id) DO NOTHING;

UPDATE task_center.task_definitions
   SET current_version_no = 2
 WHERE id = 'definition-kb-semantic-publish'
   AND current_version_no < 2;

-- >>> 20261203140000_kb_semantic_virtual_and_managed.sql
-- 阶段二 A / B：外部 PostgreSQL 语义能力。
--
-- A：虚拟语义发布契约（不复制数据，只登记 schema/表/列/Join/只读角色/限额）。
-- B：受管入湖批次、发布来源字段、Task Center 刷新任务。
--
-- 本文件合并了同批次新增的虚拟语义、受管入湖批次与任务定义，所有 DDL 幂等。


-- ---------------------------------------------------------------------------
-- 阶段二 A：虚拟语义发布
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS knowledge_base.kb_virtual_semantic_publications (
    id character varying(64) NOT NULL,
    tenant_id character varying(64) NOT NULL,
    space_id character varying(64),
    knowledge_base_id character varying(128) NOT NULL,
    data_source_id character varying(64) NOT NULL,
    engine character varying(32) DEFAULT 'postgres'::character varying NOT NULL,
    schema_name character varying(128) NOT NULL,
    table_allowlist jsonb DEFAULT '[]'::jsonb NOT NULL,
    column_contract jsonb DEFAULT '{}'::jsonb NOT NULL,
    join_allowlist jsonb DEFAULT '[]'::jsonb NOT NULL,
    reader_role character varying(128) NOT NULL,
    limits jsonb DEFAULT '{}'::jsonb NOT NULL,
    status character varying(32) DEFAULT 'active'::character varying NOT NULL,
    version integer DEFAULT 1 NOT NULL,
    source_catalog_hash character varying(64),
    published_by character varying(128),
    published_at timestamp with time zone,
    last_tested_at timestamp with time zone,
    reason_code character varying(64),
    reason text,
    created_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    is_deleted smallint DEFAULT 0 NOT NULL,
    PRIMARY KEY (id)
);

CREATE INDEX IF NOT EXISTS idx_kb_virtual_pub_kb
    ON knowledge_base.kb_virtual_semantic_publications USING btree
    (tenant_id, knowledge_base_id);
CREATE INDEX IF NOT EXISTS idx_kb_virtual_pub_ds
    ON knowledge_base.kb_virtual_semantic_publications USING btree
    (tenant_id, knowledge_base_id, data_source_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_kb_virtual_pub_active
    ON knowledge_base.kb_virtual_semantic_publications USING btree
    (tenant_id, knowledge_base_id, data_source_id)
    WHERE (status = 'active'::character varying AND is_deleted = 0);

-- ---------------------------------------------------------------------------
-- 阶段二 B：受管入湖来源字段与批次
-- ---------------------------------------------------------------------------

ALTER TABLE knowledge_base.kb_semantic_publications
    ADD COLUMN IF NOT EXISTS data_source_id character varying(64),
    ADD COLUMN IF NOT EXISTS source_kind character varying(32)
        DEFAULT 'file_table'::character varying NOT NULL,
    ADD COLUMN IF NOT EXISTS source_batch_id character varying(64),
    ADD COLUMN IF NOT EXISTS source_schema character varying(128),
    ADD COLUMN IF NOT EXISTS source_table character varying(128),
    ADD COLUMN IF NOT EXISTS source_observed_at timestamp with time zone;

CREATE INDEX IF NOT EXISTS idx_kb_semantic_pub_ds
    ON knowledge_base.kb_semantic_publications USING btree
    (tenant_id, knowledge_base_id, data_source_id)
    WHERE data_source_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS knowledge_base.kb_managed_ingestion_batches (
    id character varying(64) NOT NULL,
    tenant_id character varying(64) NOT NULL,
    space_id character varying(64),
    knowledge_base_id character varying(128) NOT NULL,
    data_source_id character varying(64) NOT NULL,
    asset_id character varying(256) NOT NULL,
    source_schema character varying(128) NOT NULL,
    source_table character varying(128) NOT NULL,
    status character varying(32) DEFAULT 'pending_dispatch'::character varying NOT NULL,
    stage character varying(32),
    mode character varying(16) DEFAULT 'full'::character varying NOT NULL,
    source_catalog_hash character varying(64),
    extract_sql_hash character varying(64),
    source_snapshot_hash character varying(64),
    build_spec_hash character varying(64),
    row_count bigint DEFAULT 0 NOT NULL,
    column_count integer DEFAULT 0 NOT NULL,
    source_observed_at timestamp with time zone,
    task_center_task_id character varying(64),
    execution_id character varying(64),
    lease_owner character varying(128),
    lease_expires_at timestamp without time zone,
    fencing_token bigint DEFAULT 0 NOT NULL,
    cancel_requested boolean DEFAULT false NOT NULL,
    spec_json jsonb DEFAULT '{}'::jsonb NOT NULL,
    raw_manifest_json jsonb DEFAULT '{}'::jsonb NOT NULL,
    error_message text,
    started_at timestamp without time zone,
    finished_at timestamp without time zone,
    created_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    is_deleted smallint DEFAULT 0 NOT NULL,
    PRIMARY KEY (id)
);

CREATE INDEX IF NOT EXISTS idx_kb_managed_batch_kb
    ON knowledge_base.kb_managed_ingestion_batches USING btree
    (tenant_id, knowledge_base_id);
CREATE INDEX IF NOT EXISTS idx_kb_managed_batch_ds
    ON knowledge_base.kb_managed_ingestion_batches USING btree
    (tenant_id, knowledge_base_id, data_source_id);
CREATE INDEX IF NOT EXISTS idx_kb_managed_batch_asset
    ON knowledge_base.kb_managed_ingestion_batches USING btree
    (tenant_id, knowledge_base_id, asset_id);
CREATE INDEX IF NOT EXISTS idx_kb_managed_batch_snapshot
    ON knowledge_base.kb_managed_ingestion_batches USING btree
    (tenant_id, knowledge_base_id, data_source_id, asset_id, source_snapshot_hash)
    WHERE source_snapshot_hash IS NOT NULL;

-- ---------------------------------------------------------------------------
-- 阶段二 B：Task Center 步骤与任务定义
-- ---------------------------------------------------------------------------

ALTER TABLE task_center.tasks
    DROP CONSTRAINT IF EXISTS ck_tc_task_source;
ALTER TABLE task_center.tasks
    ADD CONSTRAINT ck_tc_task_source CHECK (
        (task_source)::text = ANY ((ARRAY[
            'knowledge_base.file.manual_upload'::character varying,
            'knowledge_base.file.api_pull'::character varying,
            'knowledge_base.file.api_push'::character varying,
            'knowledge_base.file.storage_upload'::character varying,
            'knowledge_base.semantic.publish'::character varying,
            'knowledge_base.semantic.managed'::character varying,
            'task_center.task.manual_run'::character varying
        ])::text[])
    );

INSERT INTO task_center.task_catalog_steps
  (id, step_code, name, runner_code, max_concurrency, timeout_seconds,
   input_schema, output_schema)
VALUES
  ('step-managed-publish', 'managed_publish', '受管入湖发布', 'knowledge_base', 15, 25200,
   '{"batch_id":{"type":"string","required":true},"knowledge_base_id":{"type":"string","required":true},"data_source_id":{"type":"string","required":true}}',
   '{"batch_id":{"type":"string","required":true},"asset_id":{"type":"string","required":true},"row_count":{"type":"number","required":true}}')
ON CONFLICT (step_code) DO NOTHING;

INSERT INTO task_center.task_definitions
  (id, scope, tenant_id, space_id, name, description, status, current_version_no)
VALUES
  ('definition-kb-managed-refresh', 'system', NULL, NULL,
   '知识库受管入湖刷新', '对外部 PostgreSQL 源表做全量抽取并发布为 semantic 数据资产',
   'published', 1)
ON CONFLICT (id) DO NOTHING;

INSERT INTO task_center.task_definition_versions
  (id, scope, tenant_id, definition_id, space_id, version_no, status, config, published_at)
VALUES
  ('version-kb-managed-refresh-v1', 'system', NULL,
   'definition-kb-managed-refresh', NULL, 1, 'published',
   '{"start":{"node_id":"start","inputs":{"batch_id":{"type":"string","required":true},"knowledge_base_id":{"type":"string","required":true},"data_source_id":{"type":"string","required":true}}},"steps":[{"node_id":"managed_publish_1","step_code":"managed_publish","depends_on":[],"next_steps":[],"sort":1,"timeout_seconds":25200,"max_retries":0,"on_retry_exhausted":"terminate","bind_inputs":{"batch_id":"@task.inputs.batch_id","knowledge_base_id":"@task.inputs.knowledge_base_id","data_source_id":"@task.inputs.data_source_id"}}],"end":{"node_id":"end","outputs":{}}}',
   CURRENT_TIMESTAMP)
ON CONFLICT (id) DO NOTHING;


-- ---------------------------------------------------------------------------
-- 20261204170000_add_virtual_publication_contract_meta.sql
-- 虚拟语义发布减负：黑名单 + 契约快照
--
-- contract_meta 形状：
--   {
--     "exclusions": {"tables": ["schema.table"], "columns": {"schema.table": ["col"]}},
--     "catalog": {"tables": {"schema.table": {"columns": {"col": "type"}}}}
--   }
--
-- exclusions 让人只维护例外（整 schema 默认纳入），catalog 是上一版实际发布
-- 契约的快照，用于下一次发布只审 diff。查询侧不读该字段。
-- ---------------------------------------------------------------------------

ALTER TABLE knowledge_base.kb_virtual_semantic_publications
    ADD COLUMN IF NOT EXISTS contract_meta jsonb DEFAULT '{}'::jsonb NOT NULL;

-- ---------------------------------------------------------------------------
-- 20261204190000_add_kb_abstract_auto_incremental.sql
-- 抽象 Schema 自动增量：数据源 Schema 变更后自动跑增量构造并直接 active。
-- 只增不删（mode=append / incremental_only）。
-- ---------------------------------------------------------------------------

ALTER TABLE knowledge_base.knowledge_info
    ADD COLUMN IF NOT EXISTS abstract_auto_incremental boolean DEFAULT false NOT NULL;

-- ---------------------------------------------------------------------------
-- 20261204193000_default_abstract_auto_incremental_true.sql
-- 源变化自动增量开关默认开启（新知识库）。
-- 存量 KB 的已存值保持不变。
-- ---------------------------------------------------------------------------

ALTER TABLE knowledge_base.knowledge_info
    ALTER COLUMN abstract_auto_incremental SET DEFAULT true;

COMMIT;
