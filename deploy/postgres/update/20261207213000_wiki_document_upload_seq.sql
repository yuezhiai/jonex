BEGIN;

CREATE SEQUENCE IF NOT EXISTS knowledge_base.wiki_upload_seq AS bigint START WITH 4000000000000000;

ALTER TABLE knowledge_base.knowledge_document_versions
    ADD COLUMN IF NOT EXISTS upload_seq bigint;

COMMIT;
