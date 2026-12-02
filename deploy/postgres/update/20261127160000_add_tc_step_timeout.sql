-- ============================================================================
-- 任务中心接管行增加「本步编排超时秒数」（2026-11-27）
--
-- 背景：编排里每一步都有 `timeout_seconds`（`steps[].timeout_seconds`），建任务时已固化到
-- `task_center.subtasks.timeout_seconds`，但从没下发给运行方 —— 知识库看门狗只能用一个
-- 全局硬超时（`TC_STEP_HARD_TIMEOUT_SEC`，默认 21600 秒）。本次改动：
--   · 派活报文 `ExecutionDispatch.timeout_seconds` 带上编排值；
--   · 运行方把它落到接管行本列，作为**自己判超时**的阈值（并据此先判死、照常上报）。
--
-- NULL = 老行 / 老任务中心没带：看门狗回落原来的本地硬超时，行为不变。
-- 幂等：ADD COLUMN IF NOT EXISTS，可重复执行。
-- ============================================================================
BEGIN;

ALTER TABLE knowledge_base.task_center_documents
    ADD COLUMN IF NOT EXISTS step_timeout_seconds integer;

COMMIT;
