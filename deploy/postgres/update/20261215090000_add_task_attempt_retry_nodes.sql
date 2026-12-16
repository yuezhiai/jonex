BEGIN;

-- 显式记录本次运行由哪些子任务重试触发，供响应丢失重发时做幂等判定。
ALTER TABLE task_center.task_attempts
    ADD COLUMN IF NOT EXISTS retry_nodes jsonb;

COMMIT;
