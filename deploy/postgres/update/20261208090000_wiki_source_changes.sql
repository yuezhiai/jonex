CREATE TABLE IF NOT EXISTS knowledge_base.wiki_source_changes (
    tenant_id varchar(128) NOT NULL,
    knowledge_base_id varchar(128) NOT NULL,
    change_id varchar(64) NOT NULL,
    parent_bundle varchar(64) NOT NULL,
    status varchar(16) NOT NULL,
    added_sources jsonb NOT NULL,
    removed_sources jsonb NOT NULL,
    delivery jsonb,
    actor_id varchar(128) NOT NULL,
    compile_task_id varchar(128),
    published_bundle varchar(64),
    error text,
    created_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, knowledge_base_id, change_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_wiki_source_changes_open
    ON knowledge_base.wiki_source_changes (tenant_id, knowledge_base_id)
    WHERE status IN ('preparing', 'submitting', 'compiling');
