-- Immutable scope indexes. The engine alone stores evidence excerpts and switches the public head.
CREATE TABLE IF NOT EXISTS knowledge_base.wiki_conflicts (
    tenant_id varchar(128) NOT NULL,
    knowledge_base_id varchar(128) NOT NULL,
    bundle_sha char(64) NOT NULL,
    issue_id varchar(160) NOT NULL,
    evidence_digest char(64) NOT NULL,
    state varchar(20) NOT NULL,
    kind varchar(20) NOT NULL,
    PRIMARY KEY (tenant_id, knowledge_base_id, bundle_sha, issue_id)
);
CREATE TABLE IF NOT EXISTS knowledge_base.wiki_conflict_evidence (
    tenant_id varchar(128) NOT NULL,
    knowledge_base_id varchar(128) NOT NULL,
    bundle_sha char(64) NOT NULL,
    issue_id varchar(160) NOT NULL,
    ordinal integer NOT NULL,
    document_id text NOT NULL,
    location text NOT NULL,
    PRIMARY KEY (tenant_id, knowledge_base_id, bundle_sha, issue_id, ordinal),
    FOREIGN KEY (tenant_id, knowledge_base_id, bundle_sha, issue_id)
      REFERENCES knowledge_base.wiki_conflicts(tenant_id, knowledge_base_id, bundle_sha, issue_id)
      ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS knowledge_base.wiki_fact_decisions (
    tenant_id varchar(128) NOT NULL,
    knowledge_base_id varchar(128) NOT NULL,
    request_id varchar(64) NOT NULL,
    actor_id varchar(128) NOT NULL,
    issue_id varchar(160) NOT NULL,
    evidence_digest char(64) NOT NULL,
    action varchar(24) NOT NULL,
    previous_bundle_sha char(64) NOT NULL,
    bundle_sha char(64) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant_id, knowledge_base_id, request_id),
    FOREIGN KEY (tenant_id, knowledge_base_id, request_id)
      REFERENCES knowledge_base.wiki_authored_publications(tenant_id, knowledge_base_id, request_id)
);
