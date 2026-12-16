-- 移除子任务「重试耗尽后跳过并继续」策略及其 skipped 状态（2026-12-14）。
--
-- 背景：`on_retry_exhausted` 只保留 terminate（重试耗尽一律终止流程）；历史上
-- 配了 skip 的子任务终态 `skipped` 不再产生，任务中心枚举与前端映射同步移除。
--
-- 幂等：约束用 DROP IF EXISTS + ADD；`on_retry_exhausted` 脏值按 terminate 收敛。
-- 存量 skipped 行先收敛为 failed，再重建约束，迁移可安全重跑。

BEGIN;

-- 存量 skipped 行先收敛为 failed（新语义：重试耗尽即终止），并写入统一标记，
-- 供下面重算父任务 / 任务运行状态使用。
UPDATE task_center.subtasks
   SET status = 'failed',
       error_message = COALESCE(error_message, 'retry exhausted (historical skipped)'),
       error_code = COALESCE(error_code, 'TASK_CENTER_SKIPPED_MIGRATED'),
       on_retry_exhausted = 'terminate'
 WHERE status = 'skipped';

UPDATE task_center.subtask_attempts
   SET status = 'failed',
       error_message = COALESCE(error_message, 'retry exhausted (historical skipped)'),
       error_code = COALESCE(error_code, 'TASK_CENTER_SKIPPED_MIGRATED')
 WHERE status = 'skipped';

UPDATE task_center.subtasks
   SET on_retry_exhausted = 'terminate'
 WHERE on_retry_exhausted IS DISTINCT FROM 'terminate';

-- 父运行 / 父任务若因历史 skipped 保持 completed，收敛成 failed，避免
-- 「任务 completed、步骤 failed」的自相矛盾快照。
UPDATE task_center.task_attempts ta
   SET status = 'failed',
       error_message = COALESCE(ta.error_message, '历史 skipped 子任务已收敛为 failed'),
       error_code = COALESCE(ta.error_code, 'TASK_CENTER_SKIPPED_MIGRATED'),
       finished_at = COALESCE(ta.finished_at, CURRENT_TIMESTAMP)
 WHERE ta.status = 'completed'
   AND EXISTS (
       SELECT 1 FROM task_center.subtasks s
        WHERE s.task_attempt_id = ta.id
          AND s.error_code = 'TASK_CENTER_SKIPPED_MIGRATED'
   );

UPDATE task_center.tasks t
   SET status = 'failed',
       error_message = COALESCE(t.error_message, '历史 skipped 子任务已收敛为 failed'),
       error_code = COALESCE(t.error_code, 'TASK_CENTER_SKIPPED_MIGRATED')
 WHERE t.status = 'completed'
   AND EXISTS (
       SELECT 1 FROM task_center.task_attempts ta
        WHERE ta.task_id = t.id
          AND ta.attempt = t.current_attempt
          AND ta.error_code = 'TASK_CENTER_SKIPPED_MIGRATED'
   );

-- 历史编排快照中残留的 on_retry_exhausted='skip' 统一归一化为 terminate，
-- 否则新校验（N18）会继续拒绝这些已保存版本。
UPDATE task_center.task_definition_versions v
   SET config = jsonb_set(
       v.config,
       '{steps}',
       (
           SELECT COALESCE(jsonb_agg(
               CASE WHEN step ? 'on_retry_exhausted'
                    THEN jsonb_set(step, '{on_retry_exhausted}', '"terminate"'::jsonb, true)
                    ELSE step END
               ORDER BY ord
           ), '[]'::jsonb)
             FROM jsonb_array_elements(v.config->'steps') WITH ORDINALITY AS t(step, ord)
       ),
       false
   )
 WHERE jsonb_typeof(v.config->'steps') = 'array'
   AND EXISTS (
       SELECT 1 FROM jsonb_array_elements(v.config->'steps') AS s
        WHERE s->>'on_retry_exhausted' = 'skip'
   );

UPDATE task_center.tasks t
   SET definition_config = jsonb_set(
       t.definition_config,
       '{steps}',
       (
           SELECT COALESCE(jsonb_agg(
               CASE WHEN step ? 'on_retry_exhausted'
                    THEN jsonb_set(step, '{on_retry_exhausted}', '"terminate"'::jsonb, true)
                    ELSE step END
               ORDER BY ord
           ), '[]'::jsonb)
             FROM jsonb_array_elements(t.definition_config->'steps') WITH ORDINALITY AS t(step, ord)
       ),
       false
   )
 WHERE jsonb_typeof(t.definition_config->'steps') = 'array'
   AND EXISTS (
       SELECT 1 FROM jsonb_array_elements(t.definition_config->'steps') AS s
        WHERE s->>'on_retry_exhausted' = 'skip'
   );

ALTER TABLE task_center.subtasks
    DROP CONSTRAINT IF EXISTS ck_tc_sub_status;
ALTER TABLE task_center.subtasks
    ADD CONSTRAINT ck_tc_sub_status CHECK (status IN (
        'pending', 'running', 'success', 'failed', 'timeout', 'stopped'
    ));

ALTER TABLE task_center.subtask_attempts
    DROP CONSTRAINT IF EXISTS ck_tc_sa_status;
ALTER TABLE task_center.subtask_attempts
    ADD CONSTRAINT ck_tc_sa_status CHECK (status IN (
        'pending', 'running', 'success', 'failed', 'timeout', 'stopped'
    ));

COMMIT;
