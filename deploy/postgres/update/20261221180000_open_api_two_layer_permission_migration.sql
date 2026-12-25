-- ============================================================================
-- 开放 API Key 存量权限两层迁移（2026-12-21）
--
-- 前置：20261221120000_move_open_api_keys_to_ecosystem_management.sql 已把
--   7 张 open_api_* 表迁入 ecosystem_management schema。
--
-- 迁移口径：
--   1. 老 Key 持有全局 knowledge.kb_manage → 自动补授 knowledge.kb_create；
--      持有全局 service.manage → 自动补授 service.create（幂等 DO NOTHING）。
--      新 Key 仍由管理面独立勾选这两个空间级权限。
--   2. 旧 resource 模型快照中的 service_kb:<sid>::<kid> 组合行按「允许自动扩大」
--      口径拆到两层：
--      - service_kb 行上的 knowledge.search_qa / knowledge.ask_data 合并到
--        service:<sid> 节点；继承态（is_custom=false 且 permissions 为空）按
--        Key 全局权限与旧 service_kb 适用范围实时计算生效权限；
--      - knowledge_base:<kid> 节点上的 knowledge.search_qa / knowledge.ask_data
--        先按同 Key 下引用该库的 service_kb 行迁移到对应 service:<sid>，
--        再从知识库节点移除；知识库节点其余权限原样保留；
--      - 每个 service_kb 行引用的服务都保证存在 service:<sid> 节点，保持原
--        服务成员关系与知识库自身操作权限不丢失；
--      - 合并已有 service 节点权限（自定义态取并集；继承态若全局权限已覆盖
--        迁移码则保持继承，否则按旧 service 默认权限 ∪ 迁移码固化为自定义）。
--   3. 删除全部 resource_key 以 service_kb: 开头的行；迁移后校验：
--      - 无残留 service_kb 行、无未知前缀资源键；
--      - 自定义节点 permissions 非空；继承节点 permissions 为空数组；
--      - 原 service_kb 引用的每个服务都已有 service 节点；
--      - 每个迁移出的检索问答 / 智能问数权限码都在对应服务节点生效；
--      - 原持有 knowledge.kb_manage / service.manage 的 Key 均已补授对应
--        创建权限。
--   4. legacy 模型 Key 继续由读取侧 expand_legacy_snapshot 展开为两层视图，
--      不改写其旧三字段授权表。
--
-- 幂等：全局权限补授用 ON CONFLICT DO NOTHING；resource 拆分仅消费仍存在的
--   service_kb 行，重复执行无 service_kb 行时为空操作；更新全部按主键定位。
-- 执行顺序：先停旧服务 / 备份，再在移动表迁移之后执行本脚本，最后启动新版
--   business-domain / knowledge-base / task-center / sidecar / gateway。
-- ============================================================================

BEGIN;

-- ── 1. 全局权限：老 Key 的 manage 自动补授对应空间级 create 权限 ───────────
INSERT INTO ecosystem_management.open_api_key_permissions (api_key_id, permission_code)
SELECT p.api_key_id, 'knowledge.kb_create'
FROM ecosystem_management.open_api_key_permissions p
WHERE p.permission_code = 'knowledge.kb_manage'
ON CONFLICT (api_key_id, permission_code) DO NOTHING;

INSERT INTO ecosystem_management.open_api_key_permissions (api_key_id, permission_code)
SELECT p.api_key_id, 'service.create'
FROM ecosystem_management.open_api_key_permissions p
WHERE p.permission_code = 'service.manage'
ON CONFLICT (api_key_id, permission_code) DO NOTHING;

-- ── 2. 采集迁移前状态（临时表随事务结束自动清理） ─────────────────────────
-- 每把 Key 的迁移前全局有效权限集合：已初始化取权限表；未初始化按旧运行时
-- 兼容集合（knowledge.resource_read / document.write / knowledge.search_qa）。
CREATE TEMP TABLE _migration_key_global ON COMMIT DROP AS
SELECT
    k.id AS api_key_id,
    CASE
        WHEN k.permissions_initialized THEN
            COALESCE(
                (
                    SELECT array_agg(DISTINCT p.permission_code ORDER BY p.permission_code)
                    FROM ecosystem_management.open_api_key_permissions p
                    WHERE p.api_key_id = k.id
                ),
                ARRAY[]::text[]
            )
        ELSE
            ARRAY[
                'knowledge.resource_read',
                'document.write',
                'knowledge.search_qa'
            ]::text[]
    END AS global_permissions
FROM ecosystem_management.open_api_keys k;

-- 旧 service_kb 组合行：拆出 service_id / knowledge_base_id。
CREATE TEMP TABLE _migration_old_service_kb ON COMMIT DROP AS
SELECT
    r.api_key_id,
    split_part(
        substr(r.resource_key, length('service_kb:') + 1), '::', 1
    ) AS service_id,
    split_part(
        substr(r.resource_key, length('service_kb:') + 1), '::', 2
    ) AS knowledge_base_id,
    r.is_custom,
    r.permissions,
    g.global_permissions
FROM ecosystem_management.open_api_key_resource_permissions r
JOIN _migration_key_global g ON g.api_key_id = r.api_key_id
WHERE r.resource_key LIKE 'service_kb:%';

-- 旧 knowledge_base 节点行。
CREATE TEMP TABLE _migration_old_kb_nodes ON COMMIT DROP AS
SELECT
    r.api_key_id,
    substr(r.resource_key, length('knowledge_base:') + 1) AS knowledge_base_id,
    r.is_custom,
    r.permissions,
    g.global_permissions
FROM ecosystem_management.open_api_key_resource_permissions r
JOIN _migration_key_global g ON g.api_key_id = r.api_key_id
WHERE r.resource_key LIKE 'knowledge_base:%';

-- 需要保留服务成员关系的 (key, service_id)。
CREATE TEMP TABLE _migration_service_members ON COMMIT DROP AS
SELECT DISTINCT api_key_id, service_id
FROM _migration_old_service_kb
WHERE service_id <> '';

-- 期望合并到服务节点的权限码：
--   a) service_kb 行上显式（自定义）或继承（按全局权限 ∩ 旧适用范围）的
--      search_qa / ask_data；
--   b) knowledge_base 节点上的 search_qa / ask_data，映射到引用该库的
--      service_kb 服务。
CREATE TEMP TABLE _migration_service_codes ON COMMIT DROP AS
SELECT DISTINCT api_key_id, service_id, permission_code
FROM (
    -- a1) service_kb 自定义态显式权限
    SELECT
        s.api_key_id,
        s.service_id,
        e.code AS permission_code
    FROM _migration_old_service_kb s
    CROSS JOIN LATERAL jsonb_array_elements_text(s.permissions) AS e(code)
    WHERE s.is_custom
      AND s.service_id <> ''
      AND e.code IN ('knowledge.search_qa', 'knowledge.ask_data')

    UNION

    -- a2) service_kb 继承态：旧 service_kb 适用范围仅这两项
    SELECT
        s.api_key_id,
        s.service_id,
        g.code AS permission_code
    FROM _migration_old_service_kb s
    CROSS JOIN LATERAL unnest(s.global_permissions) AS g(code)
    WHERE NOT s.is_custom
      AND s.service_id <> ''
      AND g.code IN ('knowledge.search_qa', 'knowledge.ask_data')

    UNION

    -- b1) 知识库节点自定义态显式 search_qa / ask_data
    SELECT
        s.api_key_id,
        s.service_id,
        e.code AS permission_code
    FROM _migration_old_service_kb s
    JOIN _migration_old_kb_nodes k
      ON k.api_key_id = s.api_key_id
     AND k.knowledge_base_id = s.knowledge_base_id
    CROSS JOIN LATERAL jsonb_array_elements_text(k.permissions) AS e(code)
    WHERE s.service_id <> ''
      AND k.is_custom
      AND e.code IN ('knowledge.search_qa', 'knowledge.ask_data')

    UNION

    -- b2) 知识库节点继承态：旧知识库适用范围包含 knowledge.ask_data
    SELECT
        s.api_key_id,
        s.service_id,
        g.code AS permission_code
    FROM _migration_old_service_kb s
    JOIN _migration_old_kb_nodes k
      ON k.api_key_id = s.api_key_id
     AND k.knowledge_base_id = s.knowledge_base_id
    CROSS JOIN LATERAL unnest(k.global_permissions) AS g(code)
    WHERE s.service_id <> ''
      AND NOT k.is_custom
      AND g.code = 'knowledge.ask_data'
) migrated;

-- 每个服务节点待合并的权限码集合。
CREATE TEMP TABLE _migration_target_service ON COMMIT DROP AS
SELECT
    api_key_id,
    service_id,
    array_agg(DISTINCT permission_code ORDER BY permission_code) AS migrated_permissions
FROM _migration_service_codes
GROUP BY api_key_id, service_id;

-- 兜底：兼容理论上存在但旧校验不会放行的空权限 service_kb 行，仍保留服务
-- 成员关系（赋予最小只读权限，保证节点权限非空且可读知识库列表）。
INSERT INTO _migration_target_service (api_key_id, service_id, migrated_permissions)
SELECT m.api_key_id, m.service_id, ARRAY['knowledge.resource_read']::text[]
FROM _migration_service_members m
WHERE NOT EXISTS (
    SELECT 1
    FROM _migration_target_service t
    WHERE t.api_key_id = m.api_key_id
      AND t.service_id = m.service_id
);

-- ── 3. 合并服务节点 ─────────────────────────────────────────────────────────
-- 计算已有/缺失服务节点的写入计划。
CREATE TEMP TABLE _migration_service_row_plan ON COMMIT DROP AS
SELECT
    t.api_key_id,
    'service:' || t.service_id AS resource_key,
    t.migrated_permissions,
    g.global_permissions,
    r.resource_key IS NOT NULL AS existed,
    r.is_custom AS old_is_custom,
    r.permissions AS old_permissions
FROM _migration_target_service t
JOIN _migration_key_global g ON g.api_key_id = t.api_key_id
LEFT JOIN ecosystem_management.open_api_key_resource_permissions r
  ON r.api_key_id = t.api_key_id
 AND r.resource_key = 'service:' || t.service_id;

-- 3.1 原快照没有 service 节点：补建自定义节点并写入迁移码。
INSERT INTO ecosystem_management.open_api_key_resource_permissions (
    api_key_id, resource_key, permissions, is_custom
)
SELECT
    p.api_key_id,
    p.resource_key,
    to_jsonb(p.migrated_permissions),
    true
FROM _migration_service_row_plan p
WHERE NOT p.existed
ON CONFLICT (api_key_id, resource_key) DO NOTHING;

-- 3.2 原服务节点为自定义态：与迁移码合并去重。
UPDATE ecosystem_management.open_api_key_resource_permissions r
SET permissions = merged.permissions
FROM (
    SELECT
        p.api_key_id,
        p.resource_key,
        COALESCE(
            (
                SELECT jsonb_agg(DISTINCT code ORDER BY code)
                FROM (
                    SELECT jsonb_array_elements_text(p.old_permissions) AS code
                    UNION
                    SELECT unnest(p.migrated_permissions) AS code
                ) all_codes
            ),
            '[]'::jsonb
        ) AS permissions
    FROM _migration_service_row_plan p
    WHERE p.existed AND p.old_is_custom
) merged
WHERE r.api_key_id = merged.api_key_id
  AND r.resource_key = merged.resource_key;

-- 3.3 原服务节点为继承态：新模型服务适用范围已包含 search_qa / ask_data；
--     若迁移码均在全局权限内，继承解析已自动生效，保持继承不动；否则按旧
--     服务默认权限 ∪ 迁移码固化为自定义，避免权限丢失。
UPDATE ecosystem_management.open_api_key_resource_permissions r
SET
    permissions = merged.permissions,
    is_custom = true
FROM (
    SELECT
        p.api_key_id,
        p.resource_key,
        COALESCE(
            (
                SELECT jsonb_agg(DISTINCT code ORDER BY code)
                FROM (
                    SELECT g.code
                    FROM unnest(p.global_permissions) AS g(code)
                    WHERE g.code = ANY(
                        ARRAY[
                            'knowledge.resource_read',
                            'service.read',
                            'service.manage',
                            'task.execute'
                        ]::text[]
                    )
                    UNION
                    SELECT unnest(p.migrated_permissions) AS code
                ) all_codes
            ),
            '[]'::jsonb
        ) AS permissions
    FROM _migration_service_row_plan p
    WHERE p.existed
      AND p.old_is_custom IS FALSE
      AND NOT (p.migrated_permissions <@ p.global_permissions)
) merged
WHERE r.api_key_id = merged.api_key_id
  AND r.resource_key = merged.resource_key;

-- ── 4. 清理知识库节点：移除已迁移到服务层的检索问答 / 智能问数 ─────────────
CREATE TEMP TABLE _migration_kb_row_plan ON COMMIT DROP AS
SELECT
    r.api_key_id,
    r.resource_key,
    r.is_custom,
    CASE
        WHEN r.is_custom THEN (
            SELECT jsonb_agg(remaining.code ORDER BY remaining.code)
            FROM (
                SELECT DISTINCT e.code
                FROM jsonb_array_elements_text(r.permissions) AS e(code)
                WHERE e.code NOT IN ('knowledge.search_qa', 'knowledge.ask_data')
            ) remaining
        )
        ELSE r.permissions
    END AS new_permissions
FROM ecosystem_management.open_api_key_resource_permissions r
WHERE r.resource_key LIKE 'knowledge_base:%';

-- 仍有其它知识库权限：写回剩余权限。
UPDATE ecosystem_management.open_api_key_resource_permissions r
SET permissions = p.new_permissions
FROM _migration_kb_row_plan p
WHERE p.is_custom
  AND p.new_permissions IS NOT NULL
  AND r.api_key_id = p.api_key_id
  AND r.resource_key = p.resource_key;

-- 自定义节点移除后为空：该节点已无有效知识库权限，删除整行，避免产出空权限节点。
DELETE FROM ecosystem_management.open_api_key_resource_permissions r
USING _migration_kb_row_plan p
WHERE p.is_custom
  AND p.new_permissions IS NULL
  AND r.api_key_id = p.api_key_id
  AND r.resource_key = p.resource_key;

-- ── 5. 删除组合层行 ─────────────────────────────────────────────────────────
DELETE FROM ecosystem_management.open_api_key_resource_permissions
WHERE resource_key LIKE 'service_kb:%';

-- ── 6. 数据完整性校验（失败抛错 → 整份事务回滚） ───────────────────────────
DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM ecosystem_management.open_api_key_resource_permissions
        WHERE resource_key LIKE 'service_kb:%'
    ) THEN
        RAISE EXCEPTION 'open_api two-layer migration: service_kb rows remain';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM ecosystem_management.open_api_key_resource_permissions
        WHERE resource_key NOT LIKE 'service:%'
          AND resource_key NOT LIKE 'knowledge_base:%'
    ) THEN
        RAISE EXCEPTION 'open_api two-layer migration: unknown resource_key remains';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM ecosystem_management.open_api_key_resource_permissions
        WHERE is_custom
          AND jsonb_array_length(permissions) = 0
    ) THEN
        RAISE EXCEPTION 'open_api two-layer migration: custom resource node has empty permissions';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM ecosystem_management.open_api_key_resource_permissions
        WHERE NOT is_custom
          AND permissions <> '[]'::jsonb
    ) THEN
        RAISE EXCEPTION 'open_api two-layer migration: inherited resource node has stored permissions';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM _migration_service_members m
        WHERE NOT EXISTS (
            SELECT 1
            FROM ecosystem_management.open_api_key_resource_permissions r
            WHERE r.api_key_id = m.api_key_id
              AND r.resource_key = 'service:' || m.service_id
        )
    ) THEN
        RAISE EXCEPTION 'open_api two-layer migration: service member node missing';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM _migration_service_codes c
        JOIN _migration_key_global g ON g.api_key_id = c.api_key_id
        LEFT JOIN ecosystem_management.open_api_key_resource_permissions r
          ON r.api_key_id = c.api_key_id
         AND r.resource_key = 'service:' || c.service_id
        WHERE r.resource_key IS NULL
           OR (
               r.is_custom
               AND NOT (r.permissions ? c.permission_code)
           )
           OR (
               NOT r.is_custom
               AND NOT (c.permission_code = ANY(g.global_permissions))
           )
    ) THEN
        RAISE EXCEPTION 'open_api two-layer migration: migrated service permission missing';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM ecosystem_management.open_api_key_permissions p
        WHERE p.permission_code = 'knowledge.kb_manage'
          AND NOT EXISTS (
              SELECT 1
              FROM ecosystem_management.open_api_key_permissions q
              WHERE q.api_key_id = p.api_key_id
                AND q.permission_code = 'knowledge.kb_create'
          )
    ) THEN
        RAISE EXCEPTION 'open_api two-layer migration: kb_create compatibility grant missing';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM ecosystem_management.open_api_key_permissions p
        WHERE p.permission_code = 'service.manage'
          AND NOT EXISTS (
              SELECT 1
              FROM ecosystem_management.open_api_key_permissions q
              WHERE q.api_key_id = p.api_key_id
                AND q.permission_code = 'service.create'
          )
    ) THEN
        RAISE EXCEPTION 'open_api two-layer migration: service.create compatibility grant missing';
    END IF;
END
$$;

COMMIT;
