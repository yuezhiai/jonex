-- 2026-11-30：运行历史要能看出「这条运行怎么出现的」。
-- 存量行一律按首次运行（initial）回填；幂等，可重跑。
ALTER TABLE task_center.task_attempts
    ADD COLUMN IF NOT EXISTS start_reason character varying(32) NOT NULL DEFAULT 'initial';
