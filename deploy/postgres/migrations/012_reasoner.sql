-- ============================================================================
-- 推理任务库：异步作业与产物索引
-- ============================================================================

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

ALTER TABLE ONLY reasoner.artifacts
    ADD CONSTRAINT artifacts_pkey PRIMARY KEY (object_key);

ALTER TABLE ONLY reasoner.jobs
    ADD CONSTRAINT jobs_pkey PRIMARY KEY (id);

CREATE INDEX IF NOT EXISTS ix_reasoner_artifact_kind_written ON reasoner.artifacts USING btree (kind, last_written_at DESC);

CREATE INDEX IF NOT EXISTS ix_reasoner_artifact_tbox_hash ON reasoner.artifacts USING btree (tbox_hash) WHERE (tbox_hash IS NOT NULL);

CREATE INDEX IF NOT EXISTS ix_reasoner_job_created ON reasoner.jobs USING btree (created_at DESC);

CREATE INDEX IF NOT EXISTS ix_reasoner_job_queue ON reasoner.jobs USING btree (status, priority, created_at) WHERE ((status)::text = 'queued'::text);

CREATE UNIQUE INDEX IF NOT EXISTS uq_reasoner_job_compile_cache ON reasoner.jobs USING btree (cache_key) WHERE (((kind)::text = 'compile'::text) AND ((status)::text = ANY ((ARRAY['queued'::character varying, 'running'::character varying, 'succeeded'::character varying])::text[])));
