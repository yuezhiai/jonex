-- 任务中心运行时「同一 key 并发 = 1」（2026-12-14）。
--
-- 背景：jonex_wiki 的 `compile` 是整库编译，同一知识库同时只能跑一个；平台原来
-- 把同库多个 compile 子任务一起派成 running，排在后面的在引擎还没开始时就吃
-- 单步超时。现在由任务级 `concurrency_scopes` 声明范围，派活时把 `key_inputs`
-- 从步骤入参解析成 `concurrency_key`，用部分唯一索引兜底。
--
-- 幂等：可重复执行。

BEGIN;

ALTER TABLE task_center.tasks
    ADD COLUMN IF NOT EXISTS concurrency_scopes jsonb;

ALTER TABLE task_center.subtasks
    ADD COLUMN IF NOT EXISTS concurrency_key character varying(512);

ALTER TABLE task_center.subtasks
    ADD COLUMN IF NOT EXISTS concurrency_key_values jsonb;

CREATE UNIQUE INDEX IF NOT EXISTS uq_tc_subtask_concurrency_running
    ON task_center.subtasks USING btree (tenant_id, step_code, concurrency_key)
    WHERE ((status)::text = 'running'::text
           AND concurrency_key IS NOT NULL
           AND is_deleted = 0);

COMMIT;
