-- 任务中心步骤超时统一为 3600 秒，并让任务中心成为唯一来源（2026-12-14）。
--
-- 背景：解析/编译原先有三级超时 —— 编排 25200、运行方看门狗 21600、
-- Wiki 编译巡逻 1800。运行方与巡逻已改为只读派活下发的
-- `step_timeout_seconds`（= 编排 `steps[].timeout_seconds`），本地不再有回落常数。
-- 本脚本负责存量侧的三件事：
--   1. 接管行 `step_timeout_seconds` 回填并改必填（默认值只服务派活前的占位行）；
--   2. 步骤清单的预填默认值改成 3600（只影响新建编排，不覆盖已发布编排）；
--   3. 公开编排新增 v4（parse / compile 均为 3600），推进 current_version_no。
--
-- 幂等：可重复执行。存量空值行统一回填 3600，在途任务会按新值判超时；
-- 迁移后若仍有漏网的空值（或旧链路没有接管行），运行方回落
-- `task_center.task_catalog_steps.timeout_seconds` —— 来源仍是任务中心。

BEGIN;

-- ── 1. 接管行：回填 → 默认值 → 必填 → 正数约束 ──────────────────────
UPDATE knowledge_base.task_center_documents
   SET step_timeout_seconds = 3600
 WHERE step_timeout_seconds IS NULL;

ALTER TABLE knowledge_base.task_center_documents
    ALTER COLUMN step_timeout_seconds SET DEFAULT 3600;

ALTER TABLE knowledge_base.task_center_documents
    ALTER COLUMN step_timeout_seconds SET NOT NULL;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conname = 'ck_tcd_step_timeout_positive'
    ) THEN
        ALTER TABLE knowledge_base.task_center_documents
            ADD CONSTRAINT ck_tcd_step_timeout_positive
            CHECK (step_timeout_seconds > 0);
    END IF;
END $$;

-- ── 2. 步骤清单：parse / compile 的预填默认值 ───────────────────────
UPDATE task_center.task_catalog_steps
   SET timeout_seconds = 3600,
       updated_at = CURRENT_TIMESTAMP
 WHERE step_code IN ('parse', 'compile');

-- ── 3. 公开编排 v4：parse / compile 超时 3600 ───────────────────────
INSERT INTO task_center.task_definition_versions
  (id, scope, tenant_id, definition_id, space_id, version_no, status, config, published_at) VALUES
  ('version-kb-document-parse-compile-v4', 'system', NULL, 'definition-kb-document-parse-compile', NULL, 4, 'published',
   '{"start":{"node_id":"start","inputs":{"document":{"type":"file","required":true},"knowledge_id":{"type":"string","required":true}}},"steps":[{"node_id":"parse_1","step_code":"parse","depends_on":[],"next_steps":["compile_1"],"sort":1,"timeout_seconds":3600,"max_retries":0,"on_retry_exhausted":"terminate","bind_inputs":{"document":"@task.inputs.document","knowledge_id":"@task.inputs.knowledge_id"}},{"node_id":"compile_1","step_code":"compile","depends_on":["parse_1"],"next_steps":[],"sort":2,"timeout_seconds":3600,"max_retries":0,"on_retry_exhausted":"terminate","bind_inputs":{"chunks":"@parse_1.outputs.chunks","knowledge_id":"@task.inputs.knowledge_id","document_id":"@parse_1.outputs.document_id"}}],"end":{"node_id":"end","outputs":{}}}',
   CURRENT_TIMESTAMP)
ON CONFLICT DO NOTHING;

UPDATE task_center.task_definitions
   SET current_version_no = 4,
       updated_at = CURRENT_TIMESTAMP
 WHERE id = 'definition-kb-document-parse-compile'
   AND EXISTS (
       SELECT 1 FROM task_center.task_definition_versions
        WHERE id = 'version-kb-document-parse-compile-v4'
   );

COMMIT;
