-- ============================================================================
-- 开放 API Key：所属领域空间改为必填（2026-11-26）
--
-- 背景：`space_id` 原先可空，而服务层的写入校验是 `if key.space_id:` ——
-- 只要行为 NULL，整段「服务/KB 必须落在 Key 所属空间内」的校验就被静默跳过，
-- 读取侧也无法按空间收敛。这是一条 fail-open 的提权路径，必须从数据层堵死。
--
-- 语义：Key 一旦创建就绑定一个领域空间，创建后不可改（编辑请求里没有该字段）。
-- 空间归属表达的是「这张凭据属于哪个领域空间」，不是「它现在被授权到哪」；
-- 授权由 open_api_key_service_grants / open_api_key_kb_grants 单独表达。
--
-- 防御性设计：存量若存在 space_id 为空的行，本脚本**直接报错中止**，不做猜测性
-- 回填。回填到哪个空间只有数据所有者知道；带病上线会让隔离在存量数据上失效，
-- 比迁移失败更难发现。
--
-- 幂等（重复执行无副作用）；全新库由 migrations/002_platform.sql 建为 NOT NULL。
-- 执行顺序：先跑本脚本，再启动新版 platform 服务（旧版代码读 NOT NULL 列不受影响，
-- 但新版代码假设该列有值）。
-- ============================================================================

BEGIN;

DO $$
DECLARE
    bad_count integer;
    sample_ids text;
BEGIN
    SELECT COUNT(*) INTO bad_count
    FROM platform.open_api_keys
    WHERE space_id IS NULL OR btrim(space_id) = '';

    IF bad_count > 0 THEN
        SELECT string_agg(id, ', ') INTO sample_ids
        FROM (
            SELECT id
            FROM platform.open_api_keys
            WHERE space_id IS NULL OR btrim(space_id) = ''
            ORDER BY created_at
            LIMIT 5
        ) t;

        RAISE EXCEPTION
            '存在 % 个未绑定领域空间的开放 API Key（示例: %），需先人工确认其应归属的空间后再执行本迁移',
            bad_count, sample_ids;
    END IF;
END $$;

ALTER TABLE platform.open_api_keys
    ALTER COLUMN space_id SET NOT NULL;

COMMENT ON COLUMN platform.open_api_keys.space_id IS
    '所属领域空间（创建必填、不可改）；读取侧按此列做空间可见性收敛';

COMMIT;
