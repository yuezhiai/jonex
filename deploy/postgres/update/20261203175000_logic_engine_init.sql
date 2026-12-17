-- 规则引擎（logic_engine / reasoner）一次性初始化（仅本地开发使用）
--
-- 规则引擎尚未发布到任何共享环境：迭代过程中的 update 增量已删除，合并为本单元。
-- 内容 = 终态 migrations/011_logic_engine.sql + 012_reasoner.sql 的全部对象
--        + knowledge_info.kb_type 放行 jonex_logic + 平台菜单/权限种子。
-- 幂等：CREATE ... IF NOT EXISTS / CREATE OR REPLACE FUNCTION / 约束用 DO 块判存在 /
--       触发器 DROP IF EXISTS + CREATE / 种子 ON CONFLICT DO NOTHING。
-- 全新库仍由 migrations/011_logic_engine.sql + 012_reasoner.sql 建好，不跑本单元。

BEGIN;

CREATE SCHEMA IF NOT EXISTS logic_engine;
CREATE SCHEMA IF NOT EXISTS reasoner;

-- ── 表 ──

CREATE TABLE IF NOT EXISTS logic_engine.knowledge_documents (
    id text NOT NULL,
    tenant_id text NOT NULL,
    knowledge_base_id text NOT NULL,
    folder_id text DEFAULT ''::text NOT NULL,
    file_name text DEFAULT ''::text NOT NULL,
    file_size bigint DEFAULT 0 NOT NULL,
    mime_type text DEFAULT ''::text NOT NULL,
    storage_backend text DEFAULT 'local'::text NOT NULL,
    storage_key text DEFAULT ''::text NOT NULL,
    content_hash text DEFAULT ''::text NOT NULL,
    status text DEFAULT 'uploaded'::text NOT NULL,
    parse_task_id text DEFAULT ''::text NOT NULL,
    parse_error text DEFAULT ''::text NOT NULL,
    parsed_text text DEFAULT ''::text NOT NULL,
    parsed_at timestamp with time zone,
    extra_metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    is_deleted smallint DEFAULT 0 NOT NULL
);

CREATE TABLE IF NOT EXISTS logic_engine.knowledge_info (
    id text NOT NULL,
    tenant_id text NOT NULL,
    space_id text DEFAULT ''::text NOT NULL,
    name text DEFAULT ''::text NOT NULL,
    description text DEFAULT ''::text NOT NULL,
    kb_type text DEFAULT 'jonex_logic'::text NOT NULL,
    status text DEFAULT ''::text NOT NULL,
    owner_id text DEFAULT ''::text NOT NULL,
    document_count integer DEFAULT 0 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    is_deleted smallint DEFAULT 0 NOT NULL
);

CREATE TABLE IF NOT EXISTS logic_engine.kb_tools (
    id character varying(64) NOT NULL,
    tenant_id character varying(64) NOT NULL,
    knowledge_base_id character varying(128) NOT NULL,
    tool_name character varying(128) NOT NULL,
    name character varying(255) NOT NULL,
    description text,
    input_schema jsonb DEFAULT '{}'::jsonb NOT NULL,
    output_schema jsonb DEFAULT '{}'::jsonb NOT NULL,
    runtime jsonb,
    secret_encrypted text,
    enabled boolean DEFAULT true NOT NULL,
    created_by character varying(64),
    updated_by character varying(64),
    created_at timestamp without time zone DEFAULT now() NOT NULL,
    updated_at timestamp without time zone DEFAULT now() NOT NULL,
    is_deleted smallint DEFAULT 0 NOT NULL,
    read_only boolean DEFAULT false NOT NULL,
    kind text DEFAULT 'http'::text NOT NULL,
    capability_json jsonb DEFAULT '{}'::jsonb NOT NULL,
    config_shape_hash text DEFAULT ''::text NOT NULL,
    last_test_at timestamp with time zone,
    last_test_status text DEFAULT ''::text NOT NULL,
    last_test_error_code text DEFAULT ''::text NOT NULL,
    last_test_duration_ms integer,
    last_test_config_shape_hash text DEFAULT ''::text NOT NULL,
    CONSTRAINT logic_kb_tools_kind_ck CHECK ((kind = ANY (ARRAY['http'::text, 'echo'::text, 'model'::text, 'vision'::text, 'ocr'::text, 'code'::text])))
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_applicability_revision_events (
    id character varying(64) NOT NULL,
    tenant_id character varying(64) NOT NULL,
    knowledge_base_id character varying(128) NOT NULL,
    scope character varying(128) DEFAULT ''::character varying NOT NULL,
    event_type character varying(32) DEFAULT ''::character varying NOT NULL,
    revision_id character varying(64) DEFAULT ''::character varying NOT NULL,
    superseded_revision_id character varying(64),
    rollback_of_id character varying(64),
    resolved_ruleset_release_id character varying(64) DEFAULT ''::character varying NOT NULL,
    applicability_revision_hash character varying(64) DEFAULT ''::character varying NOT NULL,
    operator character varying(128) DEFAULT ''::character varying NOT NULL,
    detail jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_applicability_revisions (
    id character varying(64) NOT NULL,
    tenant_id character varying(64) NOT NULL,
    knowledge_base_id character varying(128) NOT NULL,
    scope character varying(128) DEFAULT ''::character varying NOT NULL,
    resolved_ruleset_release_id character varying(64) DEFAULT ''::character varying NOT NULL,
    resolved_ruleset_hash character varying(64) DEFAULT ''::character varying NOT NULL,
    source_governance_manifest jsonb DEFAULT '[]'::jsonb NOT NULL,
    applicability_snapshot jsonb DEFAULT '{}'::jsonb NOT NULL,
    applicability_revision_hash character varying(64) DEFAULT ''::character varying NOT NULL,
    status character varying(16) DEFAULT 'active'::character varying NOT NULL,
    superseded_by character varying(64),
    rollback_of_id character varying(64),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_batches (
    id text NOT NULL,
    tenant_id text NOT NULL,
    knowledge_base_id text NOT NULL,
    folder_id text DEFAULT ''::text NOT NULL,
    name text DEFAULT ''::text NOT NULL,
    status text DEFAULT 'idle'::text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    scope text
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_document_categories (
    id character varying(64) NOT NULL,
    tenant_id character varying(64) NOT NULL,
    knowledge_base_id character varying(128) NOT NULL,
    scope character varying(128) DEFAULT ''::character varying NOT NULL,
    code character varying(64) NOT NULL,
    name character varying(128) DEFAULT ''::character varying NOT NULL,
    description character varying(512) DEFAULT ''::character varying NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_document_classifications (
    id character varying(64) NOT NULL,
    tenant_id character varying(64) NOT NULL,
    knowledge_base_id character varying(128) NOT NULL,
    scope character varying(128) DEFAULT ''::character varying NOT NULL,
    document_id character varying(128) NOT NULL,
    document_version_no integer DEFAULT 0 NOT NULL,
    category_codes jsonb DEFAULT '[]'::jsonb NOT NULL,
    status character varying(16) DEFAULT 'missing'::character varying NOT NULL,
    source character varying(16) DEFAULT 'manual'::character varying NOT NULL,
    suggestions_json jsonb DEFAULT '[]'::jsonb NOT NULL,
    classifier_version character varying(64),
    inherited_from_version_no integer,
    confirmed_by character varying(128),
    confirmed_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    content_sha256 character varying(64) DEFAULT ''::character varying NOT NULL,
    invalidated_at timestamp with time zone
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_document_rule_plans (
    id character varying(64) NOT NULL,
    snapshot_id character varying(64) NOT NULL,
    tenant_id character varying(64) NOT NULL,
    knowledge_base_id character varying(128) NOT NULL,
    scope character varying(128) DEFAULT ''::character varying NOT NULL,
    document_id character varying(128) NOT NULL,
    document_version_no integer DEFAULT 0 NOT NULL,
    resolved_ruleset_release_id character varying(64) DEFAULT ''::character varying NOT NULL,
    resolved_ruleset_hash character varying(64) DEFAULT ''::character varying NOT NULL,
    applicability_revision_id character varying(64) DEFAULT ''::character varying NOT NULL,
    applicability_revision_hash character varying(64) DEFAULT ''::character varying NOT NULL,
    applicability_snapshot jsonb DEFAULT '{}'::jsonb NOT NULL,
    classification_snapshot jsonb DEFAULT '{}'::jsonb NOT NULL,
    entries_json jsonb DEFAULT '[]'::jsonb NOT NULL,
    plan_hash character varying(64) DEFAULT ''::character varying NOT NULL,
    plan_status character varying(32) DEFAULT 'ready'::character varying NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_domain_packages (
    id text NOT NULL,
    scope text NOT NULL,
    package_version integer DEFAULT 1 NOT NULL,
    content_hash text DEFAULT ''::text NOT NULL,
    constants_json jsonb DEFAULT '{}'::jsonb NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_domains (
    id text NOT NULL,
    tenant_id text NOT NULL,
    knowledge_base_id text NOT NULL,
    scope text NOT NULL,
    package_id text,
    overrides_json jsonb DEFAULT '{}'::jsonb NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    profile_id text
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_fact_decisions (
    id text NOT NULL,
    tenant_id text NOT NULL,
    knowledge_base_id text DEFAULT ''::text NOT NULL,
    run_id text NOT NULL,
    target_type text DEFAULT 'rule'::text NOT NULL,
    target_key text DEFAULT ''::text NOT NULL,
    decision text DEFAULT ''::text NOT NULL,
    reason text DEFAULT ''::text NOT NULL,
    decided_by text DEFAULT ''::text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_fact_observations (
    id text NOT NULL,
    snapshot_id text NOT NULL,
    run_id text NOT NULL,
    document_input_id text NOT NULL,
    fact_path text NOT NULL,
    raw_value text,
    normalized_value text,
    value_type text DEFAULT 'string'::text NOT NULL,
    reader_profile_hash text DEFAULT ''::text NOT NULL,
    confidence double precision DEFAULT 0 NOT NULL,
    eligibility text DEFAULT 'qualified'::text NOT NULL,
    eligibility_reason text,
    evidence_json jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    observation_ordinal integer DEFAULT 0 NOT NULL
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_ontology_enrichment_configs (
    id text NOT NULL,
    tenant_id text NOT NULL,
    knowledge_base_id text NOT NULL,
    scope text NOT NULL,
    mode text DEFAULT 'off'::text NOT NULL,
    min_confidence double precision DEFAULT 0.8 NOT NULL,
    enabled_conflict_codes jsonb DEFAULT '[]'::jsonb NOT NULL,
    mappings_json jsonb DEFAULT '{}'::jsonb NOT NULL,
    updated_by text DEFAULT ''::text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT logic_ontology_enrichment_configs_confidence_ck CHECK (((min_confidence >= (0)::double precision) AND (min_confidence <= (1)::double precision))),
    CONSTRAINT logic_ontology_enrichment_configs_mode_ck CHECK ((mode = ANY (ARRAY['off'::text, 'shadow'::text, 'assist'::text])))
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_ontology_enrichments (
    id text NOT NULL,
    snapshot_id text NOT NULL,
    document_input_id text NOT NULL,
    tenant_id text NOT NULL,
    knowledge_base_id text NOT NULL,
    scope text NOT NULL,
    mode text NOT NULL,
    status text NOT NULL,
    ontology_context_hash text NOT NULL,
    tbox_version text DEFAULT ''::text NOT NULL,
    tbox_hash text DEFAULT ''::text NOT NULL,
    tbox_manifest jsonb DEFAULT '{}'::jsonb NOT NULL,
    reasoner_engine text DEFAULT ''::text NOT NULL,
    reasoner_version text DEFAULT ''::text NOT NULL,
    abox_payload_json jsonb DEFAULT '{}'::jsonb NOT NULL,
    abox_hash text NOT NULL,
    result_json jsonb DEFAULT '{}'::jsonb NOT NULL,
    result_hash text DEFAULT ''::text NOT NULL,
    conflicts_json jsonb DEFAULT '[]'::jsonb NOT NULL,
    enrichment_version text DEFAULT 'logic-owl-enrichment-v1'::text NOT NULL,
    started_at timestamp with time zone,
    finished_at timestamp with time zone,
    error_code text DEFAULT ''::text NOT NULL,
    error_message text DEFAULT ''::text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT logic_ontology_enrichments_mode_ck CHECK ((mode = ANY (ARRAY['off'::text, 'shadow'::text, 'assist'::text]))),
    CONSTRAINT logic_ontology_enrichments_status_ck CHECK ((status = ANY (ARRAY['succeeded'::text, 'unavailable'::text, 'failed'::text, 'skipped'::text])))
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_regulation_overrides (
    id text NOT NULL,
    tenant_id text NOT NULL,
    knowledge_base_id text NOT NULL,
    regulation_id text NOT NULL,
    rule_id text NOT NULL,
    action text NOT NULL,
    patch_json jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_by text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    status character varying(32) DEFAULT 'approved'::character varying NOT NULL,
    submitted_by character varying(128) DEFAULT ''::character varying NOT NULL,
    approved_by character varying(128) DEFAULT ''::character varying NOT NULL,
    approved_at timestamp with time zone,
    reason text DEFAULT ''::text NOT NULL,
    CONSTRAINT logic_regulation_overrides_action_ck CHECK ((action = ANY (ARRAY['disable'::text, 'patch'::text, 'append'::text])))
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_regulation_releases (
    id character varying(64) NOT NULL,
    tenant_id character varying(64) NOT NULL,
    knowledge_base_id character varying(128) NOT NULL,
    scope character varying(128) DEFAULT ''::character varying NOT NULL,
    regulation_id character varying(64) NOT NULL,
    release_version integer DEFAULT 1 NOT NULL,
    ruleset_payload jsonb NOT NULL,
    ruleset_hash character varying(64) DEFAULT ''::character varying NOT NULL,
    source_manifest jsonb DEFAULT '[]'::jsonb NOT NULL,
    released_by character varying(128) DEFAULT ''::character varying NOT NULL,
    released_at timestamp with time zone DEFAULT now() NOT NULL,
    superseded_by character varying(64),
    rule_metadata_json jsonb DEFAULT '{}'::jsonb NOT NULL,
    applicability_json jsonb DEFAULT '{"mode": "general", "document_category_codes": []}'::jsonb NOT NULL,
    rule_metadata_hash text DEFAULT ''::text NOT NULL,
    regulation_applicability_hash text DEFAULT ''::text NOT NULL
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_regulations (
    id text NOT NULL,
    tenant_id text,
    knowledge_base_id text,
    name text NOT NULL,
    scope text DEFAULT ''::text NOT NULL,
    status text DEFAULT 'draft'::text NOT NULL,
    published boolean DEFAULT false NOT NULL,
    ruleset jsonb DEFAULT '{}'::jsonb NOT NULL,
    ruleset_hash text DEFAULT ''::text NOT NULL,
    rule_source_manifest jsonb DEFAULT '[]'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    file_name text DEFAULT ''::text NOT NULL,
    file_size bigint DEFAULT 0 NOT NULL,
    mime_type text DEFAULT ''::text NOT NULL,
    content_hash text DEFAULT ''::text NOT NULL,
    storage_backend text DEFAULT ''::text NOT NULL,
    storage_key text DEFAULT ''::text NOT NULL,
    has_content boolean DEFAULT false NOT NULL,
    parsed_text text,
    extractor_version text DEFAULT ''::text NOT NULL,
    quality_score integer,
    quality_issues jsonb DEFAULT '[]'::jsonb NOT NULL,
    extract_status text DEFAULT ''::text NOT NULL,
    extract_error text DEFAULT ''::text NOT NULL,
    extract_started_at timestamp with time zone,
    extract_finished_at timestamp with time zone,
    rule_metadata_json jsonb DEFAULT '{}'::jsonb NOT NULL,
    applicability_json jsonb DEFAULT '{"mode": "general", "document_category_codes": []}'::jsonb NOT NULL,
    rule_metadata_hash text DEFAULT ''::text NOT NULL,
    regulation_applicability_hash text DEFAULT ''::text NOT NULL,
    folder text DEFAULT ''::text NOT NULL
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_resolved_ruleset_releases (
    id character varying(64) NOT NULL,
    tenant_id character varying(64) NOT NULL,
    knowledge_base_id character varying(128) NOT NULL,
    scope character varying(128) DEFAULT ''::character varying NOT NULL,
    status character varying(16) DEFAULT 'published'::character varying NOT NULL,
    ruleset_payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    ruleset_hash character varying(64) DEFAULT ''::character varying NOT NULL,
    source_manifest jsonb DEFAULT '[]'::jsonb NOT NULL,
    source_manifest_hash character varying(64) DEFAULT ''::character varying NOT NULL,
    resolution_manifest jsonb DEFAULT '{}'::jsonb NOT NULL,
    resolution_hash character varying(64) DEFAULT ''::character varying NOT NULL,
    governance_manifest jsonb DEFAULT '{}'::jsonb NOT NULL,
    rule_metadata_hash character varying(64) DEFAULT ''::character varying NOT NULL,
    rollback_of_id character varying(64),
    created_by character varying(128) DEFAULT ''::character varying NOT NULL,
    published_by character varying(128) DEFAULT ''::character varying NOT NULL,
    published_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_review_assertions (
    id text NOT NULL,
    tenant_id text NOT NULL,
    knowledge_base_id text NOT NULL,
    scope text DEFAULT ''::text NOT NULL,
    name text DEFAULT ''::text NOT NULL,
    sample_text text DEFAULT ''::text NOT NULL,
    expected_json jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    last_run_json jsonb DEFAULT '{}'::jsonb NOT NULL,
    last_run_at timestamp with time zone
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_review_capture_intents (
    id text NOT NULL,
    job_id text NOT NULL,
    lease_id text,
    snapshot_id text,
    document_id text NOT NULL,
    destination_backend text DEFAULT ''::text NOT NULL,
    destination_key text DEFAULT ''::text NOT NULL,
    expected_sha256 text DEFAULT ''::text NOT NULL,
    state text DEFAULT 'pending'::text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_review_holds (
    id text NOT NULL,
    snapshot_id text NOT NULL,
    document_input_id text,
    reason text DEFAULT ''::text NOT NULL,
    created_by text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    released_at timestamp with time zone,
    release_reason text
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_review_inputs (
    id text NOT NULL,
    snapshot_id text NOT NULL,
    tenant_id text NOT NULL,
    knowledge_base_id text NOT NULL,
    document_id text NOT NULL,
    document_version_id text,
    version_no integer,
    file_name text DEFAULT ''::text NOT NULL,
    mime_type text DEFAULT ''::text NOT NULL,
    size_bytes bigint DEFAULT 0 NOT NULL,
    source_backend text DEFAULT ''::text NOT NULL,
    source_key text DEFAULT ''::text NOT NULL,
    content_sha256 text DEFAULT ''::text NOT NULL,
    input_backend text DEFAULT ''::text NOT NULL,
    input_key text DEFAULT ''::text NOT NULL,
    input_object_version text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_review_jobs (
    id text NOT NULL,
    tenant_id text NOT NULL,
    knowledge_base_id text NOT NULL,
    batch_id text NOT NULL,
    scope text,
    status text DEFAULT 'queued'::text NOT NULL,
    stage character varying(32) DEFAULT ''::character varying NOT NULL,
    lease_id text,
    heartbeat_at timestamp with time zone,
    attempts integer DEFAULT 0 NOT NULL,
    max_attempts integer DEFAULT 3 NOT NULL,
    requested_generation integer DEFAULT 1 NOT NULL,
    processed_generation integer DEFAULT 0 NOT NULL,
    snapshot_id text,
    run_id text,
    error_code text,
    error_message text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    started_at timestamp with time zone,
    finished_at timestamp with time zone,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT logic_review_jobs_status_ck CHECK ((status = ANY (ARRAY['queued'::text, 'capturing_inputs'::text, 'materializing_evidence'::text, 'planning'::text, 'running'::text, 'enriching_ontology'::text, 'succeeded'::text, 'failed'::text])))
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_review_profile_regulations (
    id text NOT NULL,
    profile_id text NOT NULL,
    name text NOT NULL,
    folder text DEFAULT ''::text NOT NULL,
    yaml_text text NOT NULL,
    seq integer DEFAULT 0 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_review_profiles (
    id text NOT NULL,
    tenant_id text DEFAULT ''::text NOT NULL,
    template_domain_id text,
    template_scenario_id text,
    scope text NOT NULL,
    profile_version integer DEFAULT 1 NOT NULL,
    content_hash text DEFAULT ''::text NOT NULL,
    constants_json jsonb DEFAULT '{}'::jsonb NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_review_retention_events (
    id text NOT NULL,
    input_object_key text DEFAULT ''::text NOT NULL,
    event_type text DEFAULT ''::text NOT NULL,
    reason text,
    operator text,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_review_runs (
    id text NOT NULL,
    tenant_id text NOT NULL,
    knowledge_base_id text NOT NULL,
    batch_id text NOT NULL,
    job_id text NOT NULL,
    snapshot_id text NOT NULL,
    status text DEFAULT 'succeeded'::text NOT NULL,
    overall text DEFAULT ''::text NOT NULL,
    summary_json jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    kind text DEFAULT 'review'::text NOT NULL,
    replay_of text,
    replay_match boolean
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_review_snapshots (
    id text NOT NULL,
    tenant_id text NOT NULL,
    knowledge_base_id text NOT NULL,
    batch_id text NOT NULL,
    job_id text NOT NULL,
    manifest_json jsonb DEFAULT '{}'::jsonb NOT NULL,
    manifest_sha256 text DEFAULT ''::text NOT NULL,
    semantic_fingerprint text DEFAULT ''::text NOT NULL,
    schema_fingerprint text DEFAULT ''::text NOT NULL,
    axiom_fingerprint text DEFAULT ''::text NOT NULL,
    rule_fingerprint text DEFAULT ''::text NOT NULL,
    synonym_fingerprint text DEFAULT ''::text NOT NULL,
    tool_binding_fingerprint text DEFAULT ''::text NOT NULL,
    source_mapping_fingerprint text DEFAULT ''::text NOT NULL,
    fact_catalog_hash text DEFAULT ''::text NOT NULL,
    package_id text,
    package_version integer,
    package_content_hash text,
    ruleset_id text,
    ruleset_hash text,
    review_profile_fingerprint text DEFAULT ''::text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    scope text
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_rule_evaluations (
    id text NOT NULL,
    run_id text NOT NULL,
    snapshot_id text NOT NULL,
    document_input_id text NOT NULL,
    rule_id text NOT NULL,
    rule_content_hash text DEFAULT ''::text NOT NULL,
    ruleset_hash text DEFAULT ''::text NOT NULL,
    evaluator_version text DEFAULT 'ruleset-ir-v1'::text NOT NULL,
    status text DEFAULT ''::text NOT NULL,
    action text DEFAULT ''::text NOT NULL,
    reason text,
    observation_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_rule_selections (
    id text NOT NULL,
    tenant_id text NOT NULL,
    knowledge_base_id text NOT NULL,
    rule_id text NOT NULL,
    regulation_id text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    candidate_set_hash character varying(64) DEFAULT ''::character varying NOT NULL,
    selected_fingerprint character varying(64) DEFAULT ''::character varying NOT NULL,
    decided_by character varying(128) DEFAULT ''::character varying NOT NULL,
    decided_at timestamp with time zone,
    scope character varying(128) DEFAULT ''::character varying NOT NULL
);

CREATE TABLE IF NOT EXISTS logic_engine.logic_rule_source_bindings (
    id text NOT NULL,
    tenant_id text NOT NULL,
    knowledge_base_id text NOT NULL,
    scope text NOT NULL,
    regulation_id text NOT NULL,
    regulation_release_id text NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    activated_by text DEFAULT ''::text NOT NULL,
    activated_at timestamp with time zone DEFAULT now() NOT NULL,
    deactivated_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE IF NOT EXISTS reasoner.artifacts (
    object_key character varying(1024) NOT NULL,
    kind character varying(32) NOT NULL,
    tbox_hash character varying(128),
    artifact_sha256 character(64),
    size_bytes bigint,
    job_id character varying(64),
    meta jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp without time zone DEFAULT now() NOT NULL,
    last_written_at timestamp without time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_reasoner_artifact_kind CHECK (((kind)::text = ANY ((ARRAY['tbox'::character varying, 'abox'::character varying, 'report'::character varying, 'staged'::character varying])::text[]))),
    CONSTRAINT ck_reasoner_artifact_size CHECK (((size_bytes IS NULL) OR (size_bytes >= 0)))
);

CREATE TABLE IF NOT EXISTS reasoner.jobs (
    id character varying(64) NOT NULL,
    kind character varying(16) NOT NULL,
    status character varying(16) DEFAULT 'queued'::character varying NOT NULL,
    priority integer DEFAULT 100 NOT NULL,
    cache_key character varying(512),
    tbox_hash character varying(128),
    artifact_sha256 character(64),
    artifact_object_key character varying(1024),
    engine character varying(32) DEFAULT 'fake'::character varying NOT NULL,
    engine_version character varying(64),
    guard_version character varying(32),
    contract_version character varying(32) DEFAULT '1.0'::character varying NOT NULL,
    profile character varying(16),
    request jsonb DEFAULT '{}'::jsonb NOT NULL,
    result jsonb,
    error_code character varying(64),
    error_message text,
    attempts integer DEFAULT 0 NOT NULL,
    max_attempts integer DEFAULT 2 NOT NULL,
    created_at timestamp without time zone DEFAULT now() NOT NULL,
    started_at timestamp without time zone,
    finished_at timestamp without time zone,
    heartbeat_at timestamp without time zone,
    CONSTRAINT ck_reasoner_job_attempts CHECK ((attempts >= 0)),
    CONSTRAINT ck_reasoner_job_kind CHECK (((kind)::text = ANY ((ARRAY['validate'::character varying, 'compile'::character varying])::text[]))),
    CONSTRAINT ck_reasoner_job_max_attempts CHECK ((max_attempts >= 1)),
    CONSTRAINT ck_reasoner_job_status CHECK (((status)::text = ANY ((ARRAY['queued'::character varying, 'running'::character varying, 'succeeded'::character varying, 'failed'::character varying, 'cancelled'::character varying])::text[])))
);

-- ── 索引 ──

CREATE INDEX IF NOT EXISTS idx_logic_assertions_kb ON logic_engine.logic_review_assertions USING btree (tenant_id, knowledge_base_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_logic_batches_tenant_kb ON logic_engine.logic_batches USING btree (tenant_id, knowledge_base_id);

CREATE INDEX IF NOT EXISTS idx_logic_decisions_run ON logic_engine.logic_fact_decisions USING btree (tenant_id, run_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_logic_domains_tenant_kb ON logic_engine.logic_domains USING btree (tenant_id, knowledge_base_id);

CREATE INDEX IF NOT EXISTS idx_logic_eval_run ON logic_engine.logic_rule_evaluations USING btree (run_id, document_input_id);

CREATE INDEX IF NOT EXISTS idx_logic_inputs_snapshot ON logic_engine.logic_review_inputs USING btree (snapshot_id);

CREATE INDEX IF NOT EXISTS idx_logic_intents_job ON logic_engine.logic_review_capture_intents USING btree (job_id);

CREATE INDEX IF NOT EXISTS idx_logic_obs_snapshot ON logic_engine.logic_fact_observations USING btree (snapshot_id, document_input_id);

CREATE INDEX IF NOT EXISTS idx_logic_profile_regulations_profile ON logic_engine.logic_review_profile_regulations USING btree (profile_id, seq);

CREATE INDEX IF NOT EXISTS idx_logic_regulations_hash ON logic_engine.logic_regulations USING btree (tenant_id, knowledge_base_id, content_hash);

CREATE INDEX IF NOT EXISTS idx_logic_regulations_tenant_kb ON logic_engine.logic_regulations USING btree (tenant_id, knowledge_base_id, scope);

CREATE INDEX IF NOT EXISTS idx_logic_review_jobs_status ON logic_engine.logic_review_jobs USING btree (status, created_at);

CREATE INDEX IF NOT EXISTS idx_logic_review_profiles_template ON logic_engine.logic_review_profiles USING btree (template_domain_id);

CREATE INDEX IF NOT EXISTS idx_logic_review_profiles_tenant_scope ON logic_engine.logic_review_profiles USING btree (tenant_id, scope);

CREATE INDEX IF NOT EXISTS idx_logic_runs_batch ON logic_engine.logic_review_runs USING btree (tenant_id, batch_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_logic_runs_replay_of ON logic_engine.logic_review_runs USING btree (tenant_id, replay_of);

CREATE INDEX IF NOT EXISTS idx_logic_snapshots_job ON logic_engine.logic_review_snapshots USING btree (tenant_id, job_id);

CREATE INDEX IF NOT EXISTS logic_applicability_revision_events_lookup_idx ON logic_engine.logic_applicability_revision_events USING btree (tenant_id, knowledge_base_id, scope, created_at DESC);

CREATE UNIQUE INDEX IF NOT EXISTS logic_applicability_revisions_active_uk ON logic_engine.logic_applicability_revisions USING btree (tenant_id, knowledge_base_id, scope) WHERE ((status)::text = 'active'::text);

CREATE INDEX IF NOT EXISTS logic_applicability_revisions_lookup_idx ON logic_engine.logic_applicability_revisions USING btree (resolved_ruleset_release_id, applicability_revision_hash);

CREATE INDEX IF NOT EXISTS logic_batches_kb_scope_idx ON logic_engine.logic_batches USING btree (tenant_id, knowledge_base_id, scope);

CREATE UNIQUE INDEX IF NOT EXISTS logic_document_categories_uk ON logic_engine.logic_document_categories USING btree (tenant_id, knowledge_base_id, scope, code);

CREATE INDEX IF NOT EXISTS logic_document_classifications_content_idx ON logic_engine.logic_document_classifications USING btree (tenant_id, knowledge_base_id, scope, document_id, content_sha256);

CREATE INDEX IF NOT EXISTS logic_document_classifications_doc_idx ON logic_engine.logic_document_classifications USING btree (tenant_id, knowledge_base_id, document_id, document_version_no);

CREATE UNIQUE INDEX IF NOT EXISTS logic_document_classifications_uk ON logic_engine.logic_document_classifications USING btree (tenant_id, knowledge_base_id, scope, document_id, document_version_no);

CREATE INDEX IF NOT EXISTS logic_document_rule_plans_snapshot_idx ON logic_engine.logic_document_rule_plans USING btree (snapshot_id, plan_status);

CREATE UNIQUE INDEX IF NOT EXISTS logic_document_rule_plans_uk ON logic_engine.logic_document_rule_plans USING btree (snapshot_id, document_id);

CREATE INDEX IF NOT EXISTS logic_fact_observations_ordinal_lookup_idx ON logic_engine.logic_fact_observations USING btree (snapshot_id, document_input_id, fact_path, observation_ordinal);

CREATE UNIQUE INDEX IF NOT EXISTS logic_fact_observations_ordinal_uk ON logic_engine.logic_fact_observations USING btree (snapshot_id, document_input_id, fact_path, observation_ordinal);

CREATE INDEX IF NOT EXISTS logic_knowledge_documents_kb_idx ON logic_engine.knowledge_documents USING btree (tenant_id, knowledge_base_id, folder_id);

CREATE INDEX IF NOT EXISTS logic_knowledge_documents_status_idx ON logic_engine.knowledge_documents USING btree (status);

CREATE INDEX IF NOT EXISTS logic_knowledge_info_tenant_space_idx ON logic_engine.knowledge_info USING btree (tenant_id, space_id);

CREATE INDEX IF NOT EXISTS idx_kb_tools_tenant_kb ON logic_engine.kb_tools USING btree (tenant_id, knowledge_base_id, is_deleted);

CREATE UNIQUE INDEX IF NOT EXISTS uq_kb_tools_name_active ON logic_engine.kb_tools USING btree (tenant_id, knowledge_base_id, tool_name) WHERE (is_deleted = 0);

CREATE UNIQUE INDEX IF NOT EXISTS logic_ontology_enrichment_configs_scope_uq ON logic_engine.logic_ontology_enrichment_configs USING btree (tenant_id, knowledge_base_id, scope);

CREATE INDEX IF NOT EXISTS logic_ontology_enrichments_document_idx ON logic_engine.logic_ontology_enrichments USING btree (tenant_id, knowledge_base_id, scope, document_input_id);

CREATE UNIQUE INDEX IF NOT EXISTS logic_ontology_enrichments_snapshot_uq ON logic_engine.logic_ontology_enrichments USING btree (snapshot_id, document_input_id, ontology_context_hash, abox_hash, mode, enrichment_version);

CREATE INDEX IF NOT EXISTS logic_regulation_releases_kb_idx ON logic_engine.logic_regulation_releases USING btree (tenant_id, knowledge_base_id);

CREATE INDEX IF NOT EXISTS logic_regulation_releases_reg_idx ON logic_engine.logic_regulation_releases USING btree (regulation_id);

CREATE INDEX IF NOT EXISTS logic_regulations_applicability_idx ON logic_engine.logic_regulations USING btree (tenant_id, knowledge_base_id, scope);

CREATE INDEX IF NOT EXISTS logic_resolved_releases_identity_idx ON logic_engine.logic_resolved_ruleset_releases USING btree (tenant_id, knowledge_base_id, scope, ruleset_hash, source_manifest_hash, resolution_hash);

CREATE UNIQUE INDEX IF NOT EXISTS logic_resolved_releases_published_uk ON logic_engine.logic_resolved_ruleset_releases USING btree (tenant_id, knowledge_base_id, scope) WHERE ((status)::text = 'published'::text);

CREATE INDEX IF NOT EXISTS logic_resolved_releases_scope_idx ON logic_engine.logic_resolved_ruleset_releases USING btree (tenant_id, knowledge_base_id, scope, created_at DESC);

CREATE UNIQUE INDEX IF NOT EXISTS logic_review_jobs_active_uq ON logic_engine.logic_review_jobs USING btree (tenant_id, batch_id) WHERE (status = ANY (ARRAY['queued'::text, 'capturing_inputs'::text, 'materializing_evidence'::text, 'planning'::text, 'running'::text, 'enriching_ontology'::text]));

CREATE INDEX IF NOT EXISTS logic_review_jobs_scope_idx ON logic_engine.logic_review_jobs USING btree (tenant_id, scope);

CREATE INDEX IF NOT EXISTS logic_review_snapshots_scope_idx ON logic_engine.logic_review_snapshots USING btree (tenant_id, scope);

CREATE UNIQUE INDEX IF NOT EXISTS logic_rule_selections_kb_scope_rule_uq ON logic_engine.logic_rule_selections USING btree (tenant_id, knowledge_base_id, scope, rule_id);

CREATE INDEX IF NOT EXISTS logic_rule_source_bindings_active_idx ON logic_engine.logic_rule_source_bindings USING btree (tenant_id, knowledge_base_id, scope, enabled);

CREATE UNIQUE INDEX IF NOT EXISTS logic_rule_source_bindings_uq ON logic_engine.logic_rule_source_bindings USING btree (tenant_id, knowledge_base_id, scope, regulation_id);

CREATE INDEX IF NOT EXISTS ix_reasoner_artifact_kind_written ON reasoner.artifacts USING btree (kind, last_written_at DESC);

CREATE INDEX IF NOT EXISTS ix_reasoner_artifact_tbox_hash ON reasoner.artifacts USING btree (tbox_hash) WHERE (tbox_hash IS NOT NULL);

CREATE INDEX IF NOT EXISTS ix_reasoner_job_created ON reasoner.jobs USING btree (created_at DESC);

CREATE INDEX IF NOT EXISTS ix_reasoner_job_queue ON reasoner.jobs USING btree (status, priority, created_at) WHERE ((status)::text = 'queued'::text);

CREATE UNIQUE INDEX IF NOT EXISTS uq_reasoner_job_compile_cache ON reasoner.jobs USING btree (cache_key) WHERE (((kind)::text = 'compile'::text) AND ((status)::text = ANY ((ARRAY['queued'::character varying, 'running'::character varying, 'succeeded'::character varying])::text[])));

-- ── 约束（DO 块幂等）──

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'knowledge_documents_pkey' AND conrelid = 'logic_engine.knowledge_documents'::regclass) THEN
        ALTER TABLE ONLY logic_engine.knowledge_documents
    ADD CONSTRAINT knowledge_documents_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'knowledge_info_pkey' AND conrelid = 'logic_engine.knowledge_info'::regclass) THEN
        ALTER TABLE ONLY logic_engine.knowledge_info
    ADD CONSTRAINT knowledge_info_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'kb_tools_pkey' AND conrelid = 'logic_engine.kb_tools'::regclass) THEN
        ALTER TABLE ONLY logic_engine.kb_tools
    ADD CONSTRAINT kb_tools_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_applicability_revision_events_pkey' AND conrelid = 'logic_engine.logic_applicability_revision_events'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_applicability_revision_events
    ADD CONSTRAINT logic_applicability_revision_events_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_applicability_revisions_pkey' AND conrelid = 'logic_engine.logic_applicability_revisions'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_applicability_revisions
    ADD CONSTRAINT logic_applicability_revisions_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_batches_pkey' AND conrelid = 'logic_engine.logic_batches'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_batches
    ADD CONSTRAINT logic_batches_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_document_categories_pkey' AND conrelid = 'logic_engine.logic_document_categories'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_document_categories
    ADD CONSTRAINT logic_document_categories_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_document_classifications_pkey' AND conrelid = 'logic_engine.logic_document_classifications'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_document_classifications
    ADD CONSTRAINT logic_document_classifications_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_document_rule_plans_pkey' AND conrelid = 'logic_engine.logic_document_rule_plans'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_document_rule_plans
    ADD CONSTRAINT logic_document_rule_plans_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_domain_packages_pkey' AND conrelid = 'logic_engine.logic_domain_packages'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_domain_packages
    ADD CONSTRAINT logic_domain_packages_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_domain_packages_scope_version_uq' AND conrelid = 'logic_engine.logic_domain_packages'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_domain_packages
    ADD CONSTRAINT logic_domain_packages_scope_version_uq UNIQUE (scope, package_version);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_domains_pkey' AND conrelid = 'logic_engine.logic_domains'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_domains
    ADD CONSTRAINT logic_domains_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_domains_scope_uq' AND conrelid = 'logic_engine.logic_domains'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_domains
    ADD CONSTRAINT logic_domains_scope_uq UNIQUE (tenant_id, knowledge_base_id, scope);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_fact_decisions_pkey' AND conrelid = 'logic_engine.logic_fact_decisions'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_fact_decisions
    ADD CONSTRAINT logic_fact_decisions_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_fact_observations_pkey' AND conrelid = 'logic_engine.logic_fact_observations'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_fact_observations
    ADD CONSTRAINT logic_fact_observations_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_ontology_enrichment_configs_pkey' AND conrelid = 'logic_engine.logic_ontology_enrichment_configs'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_ontology_enrichment_configs
    ADD CONSTRAINT logic_ontology_enrichment_configs_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_ontology_enrichments_pkey' AND conrelid = 'logic_engine.logic_ontology_enrichments'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_ontology_enrichments
    ADD CONSTRAINT logic_ontology_enrichments_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_regulation_overrides_pkey' AND conrelid = 'logic_engine.logic_regulation_overrides'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_regulation_overrides
    ADD CONSTRAINT logic_regulation_overrides_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_regulation_overrides_uq' AND conrelid = 'logic_engine.logic_regulation_overrides'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_regulation_overrides
    ADD CONSTRAINT logic_regulation_overrides_uq UNIQUE (regulation_id, rule_id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_regulation_releases_pkey' AND conrelid = 'logic_engine.logic_regulation_releases'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_regulation_releases
    ADD CONSTRAINT logic_regulation_releases_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_regulations_pkey' AND conrelid = 'logic_engine.logic_regulations'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_regulations
    ADD CONSTRAINT logic_regulations_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_resolved_ruleset_releases_pkey' AND conrelid = 'logic_engine.logic_resolved_ruleset_releases'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_resolved_ruleset_releases
    ADD CONSTRAINT logic_resolved_ruleset_releases_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_review_assertions_pkey' AND conrelid = 'logic_engine.logic_review_assertions'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_review_assertions
    ADD CONSTRAINT logic_review_assertions_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_review_capture_intents_pkey' AND conrelid = 'logic_engine.logic_review_capture_intents'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_review_capture_intents
    ADD CONSTRAINT logic_review_capture_intents_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_review_holds_pkey' AND conrelid = 'logic_engine.logic_review_holds'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_review_holds
    ADD CONSTRAINT logic_review_holds_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_review_inputs_pkey' AND conrelid = 'logic_engine.logic_review_inputs'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_review_inputs
    ADD CONSTRAINT logic_review_inputs_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_review_jobs_pkey' AND conrelid = 'logic_engine.logic_review_jobs'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_review_jobs
    ADD CONSTRAINT logic_review_jobs_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_review_profile_regulations_pkey' AND conrelid = 'logic_engine.logic_review_profile_regulations'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_review_profile_regulations
    ADD CONSTRAINT logic_review_profile_regulations_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_review_profiles_pkey' AND conrelid = 'logic_engine.logic_review_profiles'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_review_profiles
    ADD CONSTRAINT logic_review_profiles_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_review_profiles_tenant_scope_version_uq' AND conrelid = 'logic_engine.logic_review_profiles'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_review_profiles
    ADD CONSTRAINT logic_review_profiles_tenant_scope_version_uq UNIQUE (tenant_id, scope, profile_version);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_review_retention_events_pkey' AND conrelid = 'logic_engine.logic_review_retention_events'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_review_retention_events
    ADD CONSTRAINT logic_review_retention_events_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_review_runs_pkey' AND conrelid = 'logic_engine.logic_review_runs'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_review_runs
    ADD CONSTRAINT logic_review_runs_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_review_snapshots_pkey' AND conrelid = 'logic_engine.logic_review_snapshots'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_review_snapshots
    ADD CONSTRAINT logic_review_snapshots_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_rule_evaluations_pkey' AND conrelid = 'logic_engine.logic_rule_evaluations'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_rule_evaluations
    ADD CONSTRAINT logic_rule_evaluations_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_rule_selections_pkey' AND conrelid = 'logic_engine.logic_rule_selections'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_rule_selections
    ADD CONSTRAINT logic_rule_selections_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_rule_source_bindings_pkey' AND conrelid = 'logic_engine.logic_rule_source_bindings'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_rule_source_bindings
    ADD CONSTRAINT logic_rule_source_bindings_pkey PRIMARY KEY (id);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'logic_rule_source_bindings_regulation_release_id_fkey' AND conrelid = 'logic_engine.logic_rule_source_bindings'::regclass) THEN
        ALTER TABLE ONLY logic_engine.logic_rule_source_bindings
    ADD CONSTRAINT logic_rule_source_bindings_regulation_release_id_fkey FOREIGN KEY (regulation_release_id) REFERENCES logic_engine.logic_regulation_releases(id) ON DELETE RESTRICT;
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'artifacts_pkey' AND conrelid = 'reasoner.artifacts'::regclass) THEN
        ALTER TABLE ONLY reasoner.artifacts
    ADD CONSTRAINT artifacts_pkey PRIMARY KEY (object_key);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'jobs_pkey' AND conrelid = 'reasoner.jobs'::regclass) THEN
        ALTER TABLE ONLY reasoner.jobs
    ADD CONSTRAINT jobs_pkey PRIMARY KEY (id);
    END IF;
END $$;

-- ── 函数 ──

CREATE OR REPLACE FUNCTION logic_engine.mirror_logic_knowledge_info() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF OLD.kb_type = 'jonex_logic' THEN
            DELETE FROM logic_engine.knowledge_info WHERE id = OLD.id;
            DELETE FROM logic_engine.kb_tools WHERE knowledge_base_id = OLD.id;
        END IF;
        RETURN OLD;
    END IF;
    IF NEW.kb_type = 'jonex_logic' THEN
        INSERT INTO logic_engine.knowledge_info (
            id, tenant_id, space_id, name, description, kb_type, status, owner_id,
            document_count, created_at, updated_at, is_deleted
        ) VALUES (
            NEW.id, NEW.tenant_id, NEW.space_id, NEW.name, coalesce(NEW.description, ''), NEW.kb_type,
            coalesce(NEW.status, ''), coalesce(NEW.owner_id, ''),
            coalesce(NEW.document_count, 0),
            coalesce(NEW.created_at, now()), now(), coalesce(NEW.is_deleted, 0)
        )
        ON CONFLICT (id) DO UPDATE SET
            tenant_id = EXCLUDED.tenant_id,
            space_id = EXCLUDED.space_id,
            name = EXCLUDED.name,
            description = EXCLUDED.description,
            status = EXCLUDED.status,
            kb_type = EXCLUDED.kb_type,
            owner_id = EXCLUDED.owner_id,
            document_count = EXCLUDED.document_count,
            updated_at = now(),
            is_deleted = EXCLUDED.is_deleted;
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION logic_engine.mirror_logic_kb_tools() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
    is_logic boolean;
BEGIN
    IF TG_OP = 'DELETE' THEN
        DELETE FROM logic_engine.kb_tools WHERE id = OLD.id;
        RETURN OLD;
    END IF;

    SELECT EXISTS (
        SELECT 1 FROM logic_engine.knowledge_info ki
         WHERE ki.id = NEW.knowledge_base_id AND ki.kb_type = 'jonex_logic'
    ) INTO is_logic;

    IF NOT is_logic THEN
        DELETE FROM logic_engine.kb_tools WHERE id = NEW.id;
        RETURN NEW;
    END IF;

    INSERT INTO logic_engine.kb_tools (
        id, tenant_id, knowledge_base_id, tool_name, name, description, input_schema, output_schema,
        runtime, secret_encrypted, enabled, created_by, updated_by, created_at, updated_at, is_deleted,
        read_only, kind, capability_json, config_shape_hash, last_test_at, last_test_status,
        last_test_error_code, last_test_duration_ms, last_test_config_shape_hash
    ) VALUES (
        NEW.id, NEW.tenant_id, NEW.knowledge_base_id, NEW.tool_name, NEW.name, NEW.description,
        coalesce(NEW.input_schema, '{}'::jsonb), coalesce(NEW.output_schema, '{}'::jsonb),
        NEW.runtime, NEW.secret_encrypted, coalesce(NEW.enabled, true), NEW.created_by, NEW.updated_by,
        coalesce(NEW.created_at, now()), coalesce(NEW.updated_at, now()), coalesce(NEW.is_deleted, 0),
        coalesce(NEW.read_only, false), coalesce(NEW.kind, 'http'), coalesce(NEW.capability_json, '{}'::jsonb),
        coalesce(NEW.config_shape_hash, ''), NEW.last_test_at, coalesce(NEW.last_test_status, ''),
        coalesce(NEW.last_test_error_code, ''), NEW.last_test_duration_ms, coalesce(NEW.last_test_config_shape_hash, '')
    )
    ON CONFLICT (id) DO UPDATE SET
        tenant_id = EXCLUDED.tenant_id,
        knowledge_base_id = EXCLUDED.knowledge_base_id,
        tool_name = EXCLUDED.tool_name,
        name = EXCLUDED.name,
        description = EXCLUDED.description,
        input_schema = EXCLUDED.input_schema,
        output_schema = EXCLUDED.output_schema,
        runtime = EXCLUDED.runtime,
        secret_encrypted = EXCLUDED.secret_encrypted,
        enabled = EXCLUDED.enabled,
        created_by = EXCLUDED.created_by,
        updated_by = EXCLUDED.updated_by,
        created_at = EXCLUDED.created_at,
        updated_at = EXCLUDED.updated_at,
        is_deleted = EXCLUDED.is_deleted,
        read_only = EXCLUDED.read_only,
        kind = EXCLUDED.kind,
        capability_json = EXCLUDED.capability_json,
        config_shape_hash = EXCLUDED.config_shape_hash,
        last_test_at = EXCLUDED.last_test_at,
        last_test_status = EXCLUDED.last_test_status,
        last_test_error_code = EXCLUDED.last_test_error_code,
        last_test_duration_ms = EXCLUDED.last_test_duration_ms,
        last_test_config_shape_hash = EXCLUDED.last_test_config_shape_hash;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION logic_engine.reject_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
END;
$$;

CREATE OR REPLACE FUNCTION logic_engine.reject_release_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF (OLD.ruleset_payload IS DISTINCT FROM NEW.ruleset_payload)
           OR (OLD.ruleset_hash IS DISTINCT FROM NEW.ruleset_hash)
           OR (OLD.release_version IS DISTINCT FROM NEW.release_version) THEN
            RAISE EXCEPTION 'logic_regulation_releases is immutable (only superseded_by may change)';
        END IF;
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'logic_regulation_releases is append-only';
END;
$$;

-- ── 触发器 ──

DROP TRIGGER IF EXISTS logic_fact_decisions_append_only ON logic_engine.logic_fact_decisions;

CREATE TRIGGER logic_fact_decisions_append_only BEFORE DELETE OR UPDATE ON logic_engine.logic_fact_decisions FOR EACH ROW EXECUTE FUNCTION logic_engine.reject_mutation();

DROP TRIGGER IF EXISTS logic_fact_observations_append_only ON logic_engine.logic_fact_observations;

CREATE TRIGGER logic_fact_observations_append_only BEFORE DELETE OR UPDATE ON logic_engine.logic_fact_observations FOR EACH ROW EXECUTE FUNCTION logic_engine.reject_mutation();

DROP TRIGGER IF EXISTS logic_regulation_releases_immutable ON logic_engine.logic_regulation_releases;

CREATE TRIGGER logic_regulation_releases_immutable BEFORE DELETE OR UPDATE ON logic_engine.logic_regulation_releases FOR EACH ROW EXECUTE FUNCTION logic_engine.reject_release_mutation();

DROP TRIGGER IF EXISTS logic_review_inputs_append_only ON logic_engine.logic_review_inputs;

CREATE TRIGGER logic_review_inputs_append_only BEFORE DELETE OR UPDATE ON logic_engine.logic_review_inputs FOR EACH ROW EXECUTE FUNCTION logic_engine.reject_mutation();

DROP TRIGGER IF EXISTS logic_review_snapshots_append_only ON logic_engine.logic_review_snapshots;

CREATE TRIGGER logic_review_snapshots_append_only BEFORE DELETE OR UPDATE ON logic_engine.logic_review_snapshots FOR EACH ROW EXECUTE FUNCTION logic_engine.reject_mutation();

DROP TRIGGER IF EXISTS logic_rule_evaluations_append_only ON logic_engine.logic_rule_evaluations;

CREATE TRIGGER logic_rule_evaluations_append_only BEFORE DELETE OR UPDATE ON logic_engine.logic_rule_evaluations FOR EACH ROW EXECUTE FUNCTION logic_engine.reject_mutation();

DROP TRIGGER IF EXISTS trg_mirror_logic_knowledge_info ON knowledge_base.knowledge_info;

CREATE TRIGGER trg_mirror_logic_knowledge_info AFTER INSERT OR DELETE OR UPDATE ON knowledge_base.knowledge_info FOR EACH ROW EXECUTE FUNCTION logic_engine.mirror_logic_knowledge_info();

DROP TRIGGER IF EXISTS trg_mirror_logic_kb_tools ON knowledge_base.kb_tools;

CREATE TRIGGER trg_mirror_logic_kb_tools AFTER INSERT OR DELETE OR UPDATE ON knowledge_base.kb_tools FOR EACH ROW EXECUTE FUNCTION logic_engine.mirror_logic_kb_tools();

-- kb_tools 存量回填已挪到 20261214120000_unified_tool_registry.sql：
-- 这里先跑，此时存量 knowledge_base.kb_tools 还没有 kind / capability_json / last_test_* 列
-- （那些列由工具注册表增量添加；旧库上直接 SELECT 会报 column t.kind does not exist）。

-- ── knowledge_info.kb_type 放行 jonex_logic ──

ALTER TABLE knowledge_base.knowledge_info
    DROP CONSTRAINT IF EXISTS ck_knowledge_info_kb_type;

ALTER TABLE knowledge_base.knowledge_info
    ADD CONSTRAINT ck_knowledge_info_kb_type
    CHECK (kb_type IN ('lightrag', 'openkb', 'jonex_wiki', 'jonex_logic'));

-- ── 平台菜单：规则领域（领域包）入口 ──
-- ⚠️ 不能写死 id=32：存量库里 id 32 可能已被占（如 57 上一条已软删的 templateScenarios 菜单），
--    ON CONFLICT (id) DO NOTHING 会静默跳过 → 菜单不出现。
--    改为按 name 查：已有则确保未删/路径/权限码正确；没有则取 max(id)/序列之后的空闲 id 插入。
DO $$
DECLARE
    v_id bigint;
    v_parent bigint;
BEGIN
    SELECT id INTO v_id FROM platform.menus
     WHERE name = 'navigation.logicDomainPackages'
     ORDER BY is_deleted, id LIMIT 1;
    IF v_id IS NOT NULL THEN
        UPDATE platform.menus
           SET is_deleted = 0, visible = 1, status = 1,
               path = '/apps/platform-management/logic-domain-packages',
               permission_code = 'knowledge:read'
         WHERE id = v_id
           AND (is_deleted <> 0
                OR path IS DISTINCT FROM '/apps/platform-management/logic-domain-packages'
                OR permission_code IS DISTINCT FROM 'knowledge:read');
        RETURN;
    END IF;

    SELECT id INTO v_parent FROM platform.menus
     WHERE name = 'navigation.dataAccessGroup' AND is_deleted = 0
     ORDER BY id LIMIT 1;
    IF v_parent IS NULL THEN
        v_parent := 21;
    END IF;

    SELECT GREATEST(coalesce(max(id), 0),
                    coalesce((SELECT last_value FROM platform.menus_id_seq), 0)) + 1
      INTO v_id FROM platform.menus;

    INSERT INTO platform.menus (id, parent_id, name, path, icon, app_id, sort_order, permission_code)
    VALUES (v_id, v_parent, 'navigation.logicDomainPackages',
            '/apps/platform-management/logic-domain-packages', 'ApartmentOutlined', NULL, 4, 'knowledge:read');
END $$;

-- ── 权限码 logic:classification:confirm + 角色授予 ──

INSERT INTO platform.permissions (code, name, resource, action, description, scope) VALUES
    ('logic:classification:confirm', '确认规则文档分类', 'logic_classification', 'confirm',
     '确认或覆盖规则审查中文档的分类建议（治理判定，与普通空间写权限分开授予）', 'tenant')
ON CONFLICT (code) DO NOTHING;

INSERT INTO platform.role_permissions (tenant_id, role_id, permission_id)
SELECT r.tenant_id, r.id, p.id
FROM platform.roles r
JOIN platform.permissions p ON p.code = 'logic:classification:confirm'
WHERE r.name = '租户管理员' AND r.is_deleted = 0
ON CONFLICT DO NOTHING;

INSERT INTO platform.role_permissions (tenant_id, role_id, permission_id)
SELECT r.tenant_id, r.id, p.id
FROM platform.roles r
JOIN platform.permissions p ON p.code = 'logic:classification:confirm'
WHERE r.tenant_id = 'tenant_jonex_demo' AND r.name = '平台管理员' AND r.is_deleted = 0
ON CONFLICT DO NOTHING;

COMMIT;
