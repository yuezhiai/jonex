CREATE TABLE IF NOT EXISTS knowledge_base.wiki_authored_drafts (
    tenant_id varchar(128) NOT NULL,
    knowledge_base_id varchar(128) NOT NULL,
    path varchar(512) NOT NULL,
    revision integer NOT NULL,
    base_revision varchar(64) NOT NULL,
    actor_id varchar(128) NOT NULL,
    recent_revisions jsonb,
    change jsonb,
    updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant_id, knowledge_base_id, path)
);

CREATE TABLE IF NOT EXISTS knowledge_base.wiki_authored_assets (
    tenant_id varchar(128) NOT NULL,
    knowledge_base_id varchar(128) NOT NULL,
    asset_id varchar(64) NOT NULL,
    filename varchar(255) NOT NULL,
    media_type varchar(32) NOT NULL,
    content bytea NOT NULL,
    actor_id varchar(128) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant_id, knowledge_base_id, asset_id)
);

CREATE TABLE IF NOT EXISTS knowledge_base.wiki_authored_publications (
    tenant_id varchar(128) NOT NULL,
    knowledge_base_id varchar(128) NOT NULL,
    request_id varchar(64) NOT NULL,
    actor_id varchar(128) NOT NULL,
    confirmation jsonb NOT NULL,
    payload jsonb NOT NULL,
    result jsonb,
    error text,
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant_id, knowledge_base_id, request_id)
);
