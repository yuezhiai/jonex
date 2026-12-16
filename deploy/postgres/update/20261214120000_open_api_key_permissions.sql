-- ============================================================================
-- 开放 API Key 接口权限：权限表 + 初始化标记 + 存量兼容回填（2026-12-14）
--
-- 变更：
--   1. 新建 platform.open_api_key_permissions(api_key_id, permission_code)
--   2. platform.open_api_keys 新增 permissions_initialized boolean NOT NULL DEFAULT false
--   3. 存量 Key 回填「运行时兼容集合」并置 permissions_initialized = true
--
-- 语义：
--   - 权限清单以 jonex_core/common/open_api_permissions.py 的 6 类 22 项为准；
--   - 兼容集合 = 被运行时动作直接引用的 3 个权限码：
--     knowledge.resource_read / document.write / knowledge.search_qa；
--   - 空集合表示「显式无权限」（fail-closed），不回填为空；
--   - 回填只针对 permissions_initialized = false 的历史行：已初始化 Key
--     （包括用户显式清空权限、initialized = true 且 0 行的 Key）不受影响，
--     重复执行不会把清空状态重新填回兼容集合。
--
-- 幂等：建表 / 加列 / 索引均 IF NOT EXISTS；约束先 DROP IF EXISTS 再 ADD；
--       回填 INSERT 使用 ON CONFLICT DO NOTHING，UPDATE 带 WHERE 保护。
-- 执行顺序：先执行本脚本，再启动新版 platform 服务（缺列/缺表时读 Key 会 500）。
-- 终态：已同步 deploy/postgres/migrations/002_platform.sql（新库无存量无需回填）。
-- ============================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS platform.open_api_key_permissions (
    api_key_id character varying(64) NOT NULL,
    permission_code character varying(128) NOT NULL
);

ALTER TABLE platform.open_api_key_permissions
    DROP CONSTRAINT IF EXISTS open_api_key_permissions_pkey;
ALTER TABLE platform.open_api_key_permissions
    ADD CONSTRAINT open_api_key_permissions_pkey PRIMARY KEY (api_key_id, permission_code);

CREATE INDEX IF NOT EXISTS idx_oak_permissions_code
    ON platform.open_api_key_permissions USING btree (permission_code);

ALTER TABLE platform.open_api_keys
    ADD COLUMN IF NOT EXISTS permissions_initialized boolean DEFAULT false NOT NULL;

COMMENT ON COLUMN platform.open_api_keys.permissions_initialized IS
    '接口权限是否已初始化；false 表示历史未初始化行（按运行时兼容集合解析）';

-- 先回填历史 Key 的运行时兼容权限，再翻转初始化标记。
INSERT INTO platform.open_api_key_permissions (api_key_id, permission_code)
SELECT k.id, p.permission_code
FROM platform.open_api_keys k
CROSS JOIN (
    VALUES
        ('knowledge.resource_read'),
        ('document.write'),
        ('knowledge.search_qa')
) AS p(permission_code)
WHERE k.permissions_initialized = false
ON CONFLICT (api_key_id, permission_code) DO NOTHING;

UPDATE platform.open_api_keys
SET permissions_initialized = true
WHERE permissions_initialized = false;

COMMIT;
