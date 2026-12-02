-- ============================================================================
-- 监控调用记录：开放 API Key 标识列（2026-11-24）
--
-- 外部集成方用 `yxa_` 开头的 Key 调用平台能力。此前 `monitor.call_log` 只记
-- 租户与能力，无法回答「这条调用是哪个 Key 发的」，按 Key 排障与计量都做不了。
--
-- 语义：
--   key_id = 开放 API Key 的稳定标识（`platform.open_api_keys.id`）；
--            仅开放 API 链路有值，其余链路（用户 JWT / 内部调用 / MCP）恒 NULL。
--
-- 列可空是**滚动发布安全**的前提：先上列的库能被旧版 Sidecar 写入（NULL），
-- 新版本上线后才开始带值，历史行保持 NULL 不参与按 Key 统计。
-- 幂等；存量库执行本文件，全新库由 migrations/007_monitor.sql 建列。
-- ============================================================================

BEGIN;

ALTER TABLE monitor.call_log
    ADD COLUMN IF NOT EXISTS key_id character varying(64);

COMMENT ON COLUMN monitor.call_log.key_id IS
    '开放 API Key 标识（仅开放 API 链路有值）；按 Key 排障与计量';

COMMIT;
