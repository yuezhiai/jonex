-- 审查领域名称：scope 是领域标识（路由键/唯一键），name 是展示用名称
-- 存量行 name 为空 → 回落到 scope（界面同样按 name || scope 展示）
BEGIN;

ALTER TABLE logic_engine.logic_review_profiles
  ADD COLUMN IF NOT EXISTS name varchar(128) NOT NULL DEFAULT '';

UPDATE logic_engine.logic_review_profiles
   SET name = scope
 WHERE name IS NULL OR name = '';

-- 同域只保留一个启用版本：每个 (tenant, scope) 里只留版本号最大的那条 enabled，其余停用
-- （与代码侧「启用是独占的」对齐；否则 latest_for_scope 只认最大启用版，旧版开着是误导）
WITH keep AS (
    SELECT id FROM (
        SELECT id, row_number() OVER (
                   PARTITION BY tenant_id, scope ORDER BY profile_version DESC
               ) AS rn
          FROM logic_engine.logic_review_profiles
         WHERE enabled
    ) ranked WHERE ranked.rn = 1
)
UPDATE logic_engine.logic_review_profiles p
   SET enabled = false
 WHERE p.enabled
   AND p.id NOT IN (SELECT id FROM keep);

COMMIT;
