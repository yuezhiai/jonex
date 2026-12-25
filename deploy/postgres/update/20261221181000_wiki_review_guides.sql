-- Personal prompts belong to the editor, never to the published Bundle.
CREATE TABLE IF NOT EXISTS knowledge_base.wiki_review_guides (
    tenant_id varchar(128) NOT NULL,
    knowledge_base_id varchar(128) NOT NULL,
    actor_id varchar(128) NOT NULL,
    guide_id char(32) NOT NULL,
    kind varchar(12) NOT NULL CHECK (kind IN ('review','question')),
    prompt varchar(1000) NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, knowledge_base_id, actor_id, guide_id)
);
