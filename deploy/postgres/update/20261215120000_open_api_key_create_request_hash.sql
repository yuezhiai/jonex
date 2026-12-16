-- ============================================================================
-- 开放 API Key 创建请求指纹（2026-12-15）
--
-- 变更：
--   platform.open_api_keys 新增 create_request_hash varchar(128)
--
-- 语义：
--   - 创建幂等按「请求侧规范化指纹」比较，不再依赖落库后的 Key 名称；
--   - 修复空白名称自动命名后，同 client_request_id 重放被误判为载荷不一致（409）；
--   - 兼容旧行：create_request_hash 为 NULL 时服务端回退旧指纹比较逻辑。
--
-- 幂等：ADD COLUMN IF NOT EXISTS；可重复执行。
-- 执行顺序：先执行本脚本，再启动新版 platform 服务（缺列时写 Key 会 500）。
-- 终态：已同步 deploy/postgres/migrations/002_platform.sql。
-- ============================================================================

BEGIN;

ALTER TABLE platform.open_api_keys
    ADD COLUMN IF NOT EXISTS create_request_hash character varying(128);

COMMENT ON COLUMN platform.open_api_keys.create_request_hash IS
    '创建请求规范化指纹；用于 client_request_id 幂等重放判定（自动命名不影响）';

COMMIT;
