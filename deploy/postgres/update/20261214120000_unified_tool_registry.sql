-- 统一工具注册表 · 一次性初始化（本分支新增，尚未在任何共享环境部署过）
-- 设计 docs/ontology/unified-tool-registry-design.md；计划 docs/ontology/unified-tool-registry-execution-plan.md
--
-- 原阶段 A/B/B'/C/D/E 的 6 个增量单元已收敛为本文件；全新库由 migrations/ 终态 DDL 建好，不跑本单元。
-- 幂等：ADD COLUMN IF NOT EXISTS / CREATE ... IF NOT EXISTS / 约束 DROP IF EXISTS + ADD。

BEGIN;

-- ── 1. skill_catalog：统一身份列 + 测试态 ──
ALTER TABLE business_domain.skill_catalog
  ADD COLUMN IF NOT EXISTS scope text NOT NULL DEFAULT 'platform',
  ADD COLUMN IF NOT EXISTS owner_id text NOT NULL DEFAULT '',
  ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'skill',
  ADD COLUMN IF NOT EXISTS builtin boolean NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS config_shape_hash text NOT NULL DEFAULT '',
  ADD COLUMN IF NOT EXISTS last_test_at timestamptz,
  ADD COLUMN IF NOT EXISTS last_test_status text NOT NULL DEFAULT '',
  ADD COLUMN IF NOT EXISTS last_test_error_code text NOT NULL DEFAULT '',
  ADD COLUMN IF NOT EXISTS last_test_duration_ms integer,
  ADD COLUMN IF NOT EXISTS last_test_config_shape_hash text NOT NULL DEFAULT '';

-- ── 2. kb_tools：kind + 非密钥配置 + 测试态 ──
ALTER TABLE knowledge_base.kb_tools
  ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'http',
  ADD COLUMN IF NOT EXISTS capability_json jsonb NOT NULL DEFAULT '{}'::jsonb,
  ADD COLUMN IF NOT EXISTS config_shape_hash text NOT NULL DEFAULT '',
  ADD COLUMN IF NOT EXISTS last_test_at timestamptz,
  ADD COLUMN IF NOT EXISTS last_test_status text NOT NULL DEFAULT '',
  ADD COLUMN IF NOT EXISTS last_test_error_code text NOT NULL DEFAULT '',
  ADD COLUMN IF NOT EXISTS last_test_duration_ms integer,
  ADD COLUMN IF NOT EXISTS last_test_config_shape_hash text NOT NULL DEFAULT '';

-- ── 3. ontology_tool_bindings：新身份列（tool_provider / tool_id / reference_id）──
ALTER TABLE knowledge_base.ontology_tool_bindings
  ADD COLUMN IF NOT EXISTS tool_provider text,
  ADD COLUMN IF NOT EXISTS tool_id text,
  ADD COLUMN IF NOT EXISTS reference_id text;

-- ── 4. kb_tool_refs：KB 引用平台/租户工具 ──
CREATE TABLE IF NOT EXISTS knowledge_base.kb_tool_refs (
    id text PRIMARY KEY,
    tenant_id text NOT NULL,
    knowledge_base_id text NOT NULL,
    tool_provider text NOT NULL DEFAULT 'business_domain',
    tool_id text NOT NULL,
    params_override jsonb NOT NULL DEFAULT '{}'::jsonb,
    enabled boolean NOT NULL DEFAULT true,
    created_by text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    is_deleted smallint NOT NULL DEFAULT 0,
    CONSTRAINT kb_tool_refs_provider_ck CHECK (tool_provider = 'business_domain')
);

CREATE UNIQUE INDEX IF NOT EXISTS kb_tool_refs_uq
  ON knowledge_base.kb_tool_refs (tenant_id, knowledge_base_id, tool_provider, tool_id)
  WHERE is_deleted = 0;

CREATE INDEX IF NOT EXISTS kb_tool_refs_by_kb
  ON knowledge_base.kb_tool_refs (tenant_id, knowledge_base_id) WHERE is_deleted = 0;

-- ── 5. 放开 skill_catalog 的全局 tool_name 唯一，改 (scope, owner_id, tool_name) 部分唯一 ──
ALTER TABLE business_domain.skill_catalog DROP CONSTRAINT IF EXISTS skill_catalog_tool_name_key;

CREATE UNIQUE INDEX IF NOT EXISTS skill_catalog_scope_owner_tool_uq
  ON business_domain.skill_catalog (scope, owner_id, tool_name) WHERE is_deleted = 0;

-- ── 6. 约束：scope/owner/kind 白名单（kind 含 code）──
ALTER TABLE business_domain.skill_catalog DROP CONSTRAINT IF EXISTS skill_catalog_owner_ck;
ALTER TABLE business_domain.skill_catalog
  ADD CONSTRAINT skill_catalog_owner_ck CHECK (
    (scope = 'platform' AND owner_id = '')
    OR (scope = 'tenant' AND owner_id <> '')
  );

ALTER TABLE business_domain.skill_catalog DROP CONSTRAINT IF EXISTS skill_catalog_kind_ck;
ALTER TABLE business_domain.skill_catalog
  ADD CONSTRAINT skill_catalog_kind_ck CHECK (
    kind IN ('skill', 'http', 'echo', 'vision', 'ocr', 'model', 'code')
  );

ALTER TABLE knowledge_base.kb_tools DROP CONSTRAINT IF EXISTS kb_tools_kind_ck;
ALTER TABLE knowledge_base.kb_tools
  ADD CONSTRAINT kb_tools_kind_ck CHECK (
    kind IN ('http', 'echo', 'model', 'vision', 'ocr', 'code')
  );

-- ── 6.5. 历史绑定回填：tool_source/tool_name → 统一身份 provider/tool_id/reference_id ──
-- 旧库（如 57）的 ontology_tool_bindings 只有 tool_source/tool_name，直接删列 + 加严格 CHECK
-- 会因存量行三列皆空而 violated by some row。先把身份回填：
--   tool_source='kb'       → provider='knowledge_base', tool_id=kb_tools.id, reference_id=NULL
--   tool_source='platform' → provider='business_domain', tool_id=skill_catalog.id,
--                            reference_id=kb_tool_refs.id（缺引用时按 (tenant,kb,tool) 幂等补建）
-- 解析不到的旧行：停用并软删（enabled=false, is_deleted=1），身份占位为 knowledge_base + '' 以满足 CHECK。

-- 兼容：终态库（migrations/003 建出的表）的 ontology_tool_bindings 已经没有 tool_source/tool_name
-- （统一身份列直接建在表体里），这段历史回填只在旧库需要 —— 按列是否存在决定跑不跑，
-- 否则旧增量在终态库上会报 column b.tool_source does not exist。
DO $do$
BEGIN
  IF EXISTS (
    SELECT 1 FROM information_schema.columns
     WHERE table_schema = 'knowledge_base'
       AND table_name = 'ontology_tool_bindings'
       AND column_name = 'tool_source'
  ) THEN
    EXECUTE $sql$
  UPDATE knowledge_base.ontology_tool_bindings b
     SET tool_provider = 'knowledge_base',
         tool_id = (
           SELECT t.id FROM knowledge_base.kb_tools t
            WHERE t.tenant_id = b.tenant_id
              AND t.knowledge_base_id = b.knowledge_base_id
              AND t.tool_name = b.tool_name
              AND t.is_deleted = 0
            ORDER BY t.updated_at DESC NULLS LAST, t.id
            LIMIT 1
         )
   WHERE b.tool_provider IS NULL
     AND b.tool_source = 'kb'
     AND b.tool_name IS NOT NULL;

  UPDATE knowledge_base.ontology_tool_bindings b
     SET tool_provider = 'business_domain',
         tool_id = (
           SELECT c.id FROM business_domain.skill_catalog c
            WHERE c.tool_name = b.tool_name
              AND c.is_deleted = 0
            ORDER BY (c.scope = 'platform') DESC, c.updated_at DESC NULLS LAST, c.id
            LIMIT 1
         )
   WHERE b.tool_provider IS NULL
     AND b.tool_source = 'platform'
     AND b.tool_name IS NOT NULL;
    $sql$;
  END IF;
END $do$;

INSERT INTO knowledge_base.kb_tool_refs
    (id, tenant_id, knowledge_base_id, tool_provider, tool_id, params_override, enabled, created_by)
SELECT md5(x.tenant_id || '|' || x.knowledge_base_id || '|business_domain|' || x.tool_id),
       x.tenant_id, x.knowledge_base_id, 'business_domain', x.tool_id, '{}'::jsonb, true, 'backfill'
  FROM (
    SELECT DISTINCT tenant_id, knowledge_base_id, tool_id
      FROM knowledge_base.ontology_tool_bindings
     WHERE tool_provider = 'business_domain' AND tool_id IS NOT NULL
  ) x
ON CONFLICT DO NOTHING;

UPDATE knowledge_base.ontology_tool_bindings b
   SET reference_id = r.id
  FROM knowledge_base.kb_tool_refs r
 WHERE b.tool_provider = 'business_domain'
   AND b.tool_id IS NOT NULL
   AND b.reference_id IS NULL
   AND r.tenant_id = b.tenant_id
   AND r.knowledge_base_id = b.knowledge_base_id
   AND r.tool_provider = 'business_domain'
   AND r.tool_id = b.tool_id
   AND r.is_deleted = 0;

UPDATE knowledge_base.ontology_tool_bindings
   SET tool_provider = 'knowledge_base',
       tool_id = '',
       reference_id = NULL,
       enabled = false,
       is_deleted = 1,
       updated_by = 'backfill-unresolved'
 WHERE tool_id IS NULL;

-- ── 7. ontology_tool_bindings：删旧列 + 严格 target CHECK ──
ALTER TABLE knowledge_base.ontology_tool_bindings DROP COLUMN IF EXISTS tool_source;
ALTER TABLE knowledge_base.ontology_tool_bindings DROP COLUMN IF EXISTS tool_name;

ALTER TABLE knowledge_base.ontology_tool_bindings DROP CONSTRAINT IF EXISTS ontology_tool_bindings_target_ck;
ALTER TABLE knowledge_base.ontology_tool_bindings
  ADD CONSTRAINT ontology_tool_bindings_target_ck CHECK ((
    (tool_provider = 'knowledge_base' AND tool_id IS NOT NULL AND reference_id IS NULL)
    OR (tool_provider = 'business_domain' AND tool_id IS NOT NULL AND reference_id IS NOT NULL)
  ) IS TRUE);


-- ── 8. logic_engine.kb_tools 存量回填（规则引擎镜像；只回填 jonex_logic 库）──
-- 必须放在本文件「2. kb_tools 加列」之后：旧库的 knowledge_base.kb_tools 之前没有
-- kind / capability_json / config_shape_hash / last_test_* 这些列。
-- （原在 20261203175000_logic_engine_init.sql 末尾，旧库执行时会 column t.kind does not exist）
INSERT INTO logic_engine.kb_tools (
    id, tenant_id, knowledge_base_id, tool_name, name, description, input_schema, output_schema,
    runtime, secret_encrypted, enabled, created_by, updated_by, created_at, updated_at, is_deleted,
    read_only, kind, capability_json, config_shape_hash, last_test_at, last_test_status,
    last_test_error_code, last_test_duration_ms, last_test_config_shape_hash
)
SELECT
    t.id, t.tenant_id, t.knowledge_base_id, t.tool_name, t.name, t.description, t.input_schema, t.output_schema,
    t.runtime, t.secret_encrypted, t.enabled, t.created_by, t.updated_by, t.created_at, t.updated_at, t.is_deleted,
    t.read_only, t.kind, t.capability_json, t.config_shape_hash, t.last_test_at, t.last_test_status,
    t.last_test_error_code, t.last_test_duration_ms, t.last_test_config_shape_hash
FROM knowledge_base.kb_tools t
JOIN knowledge_base.knowledge_info k ON k.id = t.knowledge_base_id AND k.kb_type = 'jonex_logic'
ON CONFLICT (id) DO NOTHING;

COMMIT;
