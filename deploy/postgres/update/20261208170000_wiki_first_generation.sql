ALTER TABLE knowledge_base.knowledge_info
    ADD COLUMN IF NOT EXISTS wiki_generation_requested boolean NOT NULL DEFAULT TRUE;
