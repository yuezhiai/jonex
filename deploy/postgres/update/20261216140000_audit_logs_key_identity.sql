-- ============================================================================
-- 审计日志开放 API Key 标识（2026-12-16）
--
-- 变更：
--   platform.audit_logs 新增可空顶层列 key_id varchar(64)、key_prefix varchar(32) 及索引
--
-- 幂等：ADD COLUMN IF NOT EXISTS / CREATE INDEX IF NOT EXISTS。
-- 执行顺序：先执行本脚本，再启动新版 platform / sidecar 服务。
-- 终态：已同步 deploy/postgres/migrations/002_platform.sql。
-- ============================================================================

BEGIN;

ALTER TABLE platform.audit_logs
    ADD COLUMN IF NOT EXISTS key_id character varying(64),
    ADD COLUMN IF NOT EXISTS key_prefix character varying(32);

CREATE INDEX IF NOT EXISTS idx_audit_key_id
    ON platform.audit_logs USING btree (key_id);

CREATE INDEX IF NOT EXISTS idx_audit_key_prefix
    ON platform.audit_logs USING btree (key_prefix);

COMMENT ON COLUMN platform.audit_logs.key_id IS
    '开放 API Key ID（仅开放 API 链路写入；普通用户/内部审计为空）';
COMMENT ON COLUMN platform.audit_logs.key_prefix IS
    '开放 API Key 明文前缀（用于审计展示，不含完整凭据）';

COMMIT;
