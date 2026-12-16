-- ============================================================================
-- 开放 API 异步 operation 统一模型扩展（2026-12-16）
--
-- 变更：
--   platform.open_api_operations
--     + action              varchar(64)  NULL  （产生该 operation 的运行时动作）
--     + required_permission varchar(128) NULL  （创建时的权限码快照；读取为空回退 document.write）
--     + target_type         varchar(32)  NULL  （document / knowledge_base / ontology / ...）
--     + target_id           varchar(64)  NULL  （目标资源 ID）
--     + space_id            varchar(64)  NULL  （Key 所属空间 / 目标空间）
--     + state_version       integer NOT NULL DEFAULT 0（乐观状态推进）
--     - service_id          DROP NOT NULL（非服务维度动作可为空）
--
-- 存量数据：
--   action IS NULL 的历史行统一回填 open_api_submit_document；
--   required_permission 保持 NULL，由读取侧按 document.write 回退；
--   state_version 由默认值置 0。
--
-- 幂等：ADD COLUMN IF NOT EXISTS；DROP NOT NULL 可重复执行；UPDATE 仅补空值。
-- 执行顺序：先执行本脚本，再启动新版 platform / knowledge_base 服务
--           （缺列时读写 operation 会报错）。
-- 终态：已同步 deploy/postgres/migrations/002_platform.sql。
-- ============================================================================

BEGIN;

ALTER TABLE platform.open_api_operations
    ALTER COLUMN service_id DROP NOT NULL;

ALTER TABLE platform.open_api_operations
    ADD COLUMN IF NOT EXISTS action character varying(64),
    ADD COLUMN IF NOT EXISTS required_permission character varying(128),
    ADD COLUMN IF NOT EXISTS target_type character varying(32),
    ADD COLUMN IF NOT EXISTS target_id character varying(64),
    ADD COLUMN IF NOT EXISTS space_id character varying(64),
    ADD COLUMN IF NOT EXISTS state_version integer DEFAULT 0 NOT NULL;

UPDATE platform.open_api_operations
   SET action = 'open_api_submit_document'
 WHERE action IS NULL;

COMMENT ON COLUMN platform.open_api_operations.action IS
    '产生该 operation 的运行时动作名；存量行回填 open_api_submit_document';
COMMENT ON COLUMN platform.open_api_operations.required_permission IS
    '创建时 Key 持有的接口权限码快照；为空时读取侧回退 document.write';
COMMENT ON COLUMN platform.open_api_operations.target_type IS
    '目标资源类型：document / knowledge_base / ontology / data_source / service / task';
COMMENT ON COLUMN platform.open_api_operations.target_id IS
    '目标资源 ID';
COMMENT ON COLUMN platform.open_api_operations.space_id IS
    'Key 所属空间 / 目标空间（跨空间迁移后仍可判归属）';
COMMENT ON COLUMN platform.open_api_operations.state_version IS
    '乐观状态版本：每次状态推进 +1，终态不可逆';

COMMIT;
