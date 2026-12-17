-- 规则审查：确保「审查方案」菜单存在（存量库补丁）
--
-- 背景：20261203175000_logic_engine_init.sql 里的菜单用固定 id=32 + ON CONFLICT (id) DO NOTHING；
-- 57 的 platform.menus.id=32 已被一条已软删的 templateScenarios 菜单占用 → 插入被静默跳过，
-- 迁移之后平台管理里没有「审查方案」入口。本单元按 name 查、按需补/修，幂等。

BEGIN;

-- ── 平台菜单：规则领域（领域包）入口 ──
-- ⚠️ 不能写死 id=32：存量库里 id 32 可能已被占（如 57 上一条已软删的 templateScenarios 菜单），
--    ON CONFLICT (id) DO NOTHING 会静默跳过 → 菜单不出现。
--    改为按 name 查：已有则确保未删/路径/权限码正确；没有则取 max(id)/序列之后的空闲 id 插入。
DO $$
DECLARE
    v_id bigint;
    v_parent bigint;
BEGIN
    SELECT id INTO v_id FROM platform.menus
     WHERE name = 'navigation.logicDomainPackages'
     ORDER BY is_deleted, id LIMIT 1;
    IF v_id IS NOT NULL THEN
        UPDATE platform.menus
           SET is_deleted = 0, visible = 1, status = 1,
               path = '/apps/platform-management/logic-domain-packages',
               permission_code = 'knowledge:read'
         WHERE id = v_id
           AND (is_deleted <> 0
                OR path IS DISTINCT FROM '/apps/platform-management/logic-domain-packages'
                OR permission_code IS DISTINCT FROM 'knowledge:read');
        RETURN;
    END IF;

    SELECT id INTO v_parent FROM platform.menus
     WHERE name = 'navigation.dataAccessGroup' AND is_deleted = 0
     ORDER BY id LIMIT 1;
    IF v_parent IS NULL THEN
        v_parent := 21;
    END IF;

    SELECT GREATEST(coalesce(max(id), 0),
                    coalesce((SELECT last_value FROM platform.menus_id_seq), 0)) + 1
      INTO v_id FROM platform.menus;

    INSERT INTO platform.menus (id, parent_id, name, path, icon, app_id, sort_order, permission_code)
    VALUES (v_id, v_parent, 'navigation.logicDomainPackages',
            '/apps/platform-management/logic-domain-packages', 'ApartmentOutlined', NULL, 4, 'knowledge:read');
END $$;

COMMIT;
