-- ============================================================
-- 本体定义层（对象 / 属性 / 关系 / 约束）四张表 + 公理 / 规则两态改造
-- （增量，2026-12-15；幂等，自带事务）
--
-- 与 migrations/003_knowledge_base.sql 的终态表体保持一致。
-- 部署顺序：先执行本文件，再启动新版 KB 服务；否则 ORM 读新表 / 新列会 500。
-- ============================================================
BEGIN;

-- ------------------------------------------------------------
-- 1) 公理：旧三态合入两态（非 active 一律 inactive），重建 CHECK
-- ------------------------------------------------------------
UPDATE knowledge_base.ontology_axioms
   SET status = 'inactive'
 WHERE status IN ('proposed', 'rejected');

ALTER TABLE knowledge_base.ontology_axioms
  DROP CONSTRAINT IF EXISTS ck_ontology_axioms_status;

DO $$ BEGIN
  ALTER TABLE knowledge_base.ontology_axioms
    ADD CONSTRAINT ck_ontology_axioms_status
    CHECK (status IN ('active', 'inactive'));
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

-- ------------------------------------------------------------
-- 2) 推理规则：status + enabled 合并为两态 status，删除启用列，
--    增加结构化配置字段 rule_mode / structured_rule，重建 CHECK / 索引
-- ------------------------------------------------------------
DO $$ BEGIN
  IF EXISTS (
    SELECT 1
      FROM information_schema.columns
     WHERE table_schema = 'knowledge_base'
       AND table_name = 'ontology_reasoning_rules'
       AND column_name = 'enabled'
  ) THEN
    EXECUTE $sql$
      UPDATE knowledge_base.ontology_reasoning_rules
         SET status = CASE
                        WHEN status = 'active' AND enabled IS NOT FALSE THEN 'active'
                        ELSE 'inactive'
                      END
    $sql$;
  END IF;
END $$;

ALTER TABLE knowledge_base.ontology_reasoning_rules
  DROP CONSTRAINT IF EXISTS ck_ontology_reasoning_rules_status;

DO $$ BEGIN
  ALTER TABLE knowledge_base.ontology_reasoning_rules
    ADD CONSTRAINT ck_ontology_reasoning_rules_status
    CHECK (status IN ('active', 'inactive'));
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

ALTER TABLE knowledge_base.ontology_reasoning_rules
  DROP COLUMN IF EXISTS enabled,
  DROP COLUMN IF EXISTS enabled_changed_at,
  DROP COLUMN IF EXISTS enabled_changed_by;

ALTER TABLE knowledge_base.ontology_reasoning_rules
  ADD COLUMN IF NOT EXISTS rule_mode varchar(16) NOT NULL DEFAULT 'dsl';
ALTER TABLE knowledge_base.ontology_reasoning_rules
  ADD COLUMN IF NOT EXISTS structured_rule jsonb;

ALTER TABLE knowledge_base.ontology_reasoning_rules
  DROP CONSTRAINT IF EXISTS ck_ontology_reasoning_rules_mode;

DO $$ BEGIN
  ALTER TABLE knowledge_base.ontology_reasoning_rules
    ADD CONSTRAINT ck_ontology_reasoning_rules_mode
    CHECK (rule_mode IN ('structured', 'dsl'));
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

DROP INDEX IF EXISTS knowledge_base.idx_ontology_reasoning_rules_kb;
CREATE INDEX IF NOT EXISTS idx_ontology_reasoning_rules_kb
    ON knowledge_base.ontology_reasoning_rules (tenant_id, knowledge_base_id, status);

-- ------------------------------------------------------------
-- 3) 新表：ontology_object_defs（对象）
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS knowledge_base.ontology_object_defs (
    id varchar(64) PRIMARY KEY,
    tenant_id varchar(64) NOT NULL,
    knowledge_base_id varchar(128) NOT NULL,
    code varchar(128) NOT NULL,
    name varchar(128) NOT NULL,
    description text,
    category varchar(16) NOT NULL DEFAULT 'entity',
    requirement text,
    parent_codes jsonb NOT NULL DEFAULT '[]'::jsonb,
    is_builtin boolean NOT NULL DEFAULT false,
    sort_order integer NOT NULL DEFAULT 0,
    extras jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_by varchar(64),
    updated_by varchar(64),
    is_deleted smallint NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_ontology_object_defs_category
        CHECK (category IN ('entity', 'skill', 'action'))
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_ontology_object_defs_code
    ON knowledge_base.ontology_object_defs (tenant_id, knowledge_base_id, lower(code))
    WHERE is_deleted = 0;

CREATE UNIQUE INDEX IF NOT EXISTS uq_ontology_object_defs_name
    ON knowledge_base.ontology_object_defs (tenant_id, knowledge_base_id, name)
    WHERE is_deleted = 0;

CREATE INDEX IF NOT EXISTS idx_ontology_object_defs_kb
    ON knowledge_base.ontology_object_defs
       (tenant_id, knowledge_base_id, is_builtin, sort_order);

-- ------------------------------------------------------------
-- 4) 新表：ontology_attribute_defs（属性）
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS knowledge_base.ontology_attribute_defs (
    id varchar(64) PRIMARY KEY,
    tenant_id varchar(64) NOT NULL,
    knowledge_base_id varchar(128) NOT NULL,
    object_id varchar(64) NOT NULL,
    code varchar(128) NOT NULL,
    name varchar(128) NOT NULL,
    description text,
    data_type varchar(16) NOT NULL DEFAULT 'string',
    required boolean NOT NULL DEFAULT false,
    is_builtin boolean NOT NULL DEFAULT false,
    parent_attributes jsonb NOT NULL DEFAULT '[]'::jsonb,
    enum_values jsonb NOT NULL DEFAULT '[]'::jsonb,
    sort_order integer NOT NULL DEFAULT 0,
    extras jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_by varchar(64),
    updated_by varchar(64),
    is_deleted smallint NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_ontology_attribute_defs_data_type
        CHECK (data_type IN ('string', 'text', 'number', 'date', 'enum', 'boolean'))
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_ontology_attribute_defs_code
    ON knowledge_base.ontology_attribute_defs
       (tenant_id, knowledge_base_id, object_id, lower(code))
    WHERE is_deleted = 0;

CREATE INDEX IF NOT EXISTS idx_ontology_attribute_defs_object
    ON knowledge_base.ontology_attribute_defs (object_id);

-- ------------------------------------------------------------
-- 5) 新表：ontology_relation_defs（关系）
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS knowledge_base.ontology_relation_defs (
    id varchar(64) PRIMARY KEY,
    tenant_id varchar(64) NOT NULL,
    knowledge_base_id varchar(128) NOT NULL,
    code varchar(128) NOT NULL,
    name varchar(128) NOT NULL,
    description text,
    source_codes jsonb NOT NULL DEFAULT '[]'::jsonb,
    target_codes jsonb NOT NULL DEFAULT '[]'::jsonb,
    cardinality varchar(16) NOT NULL DEFAULT 'custom',
    inverse_code varchar(128),
    enabled boolean NOT NULL DEFAULT true,
    sort_order integer NOT NULL DEFAULT 0,
    extras jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_by varchar(64),
    updated_by varchar(64),
    is_deleted smallint NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_ontology_relation_defs_cardinality
        CHECK (cardinality IN ('one_to_one', 'one_to_many', 'many_to_one', 'many_to_many', 'custom'))
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_ontology_relation_defs_code
    ON knowledge_base.ontology_relation_defs (tenant_id, knowledge_base_id, lower(code))
    WHERE is_deleted = 0;

CREATE INDEX IF NOT EXISTS idx_ontology_relation_defs_kb
    ON knowledge_base.ontology_relation_defs (tenant_id, knowledge_base_id, enabled);

-- ------------------------------------------------------------
-- 6) 新表：ontology_constraint_defs（约束）
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS knowledge_base.ontology_constraint_defs (
    id varchar(64) PRIMARY KEY,
    tenant_id varchar(64) NOT NULL,
    knowledge_base_id varchar(128) NOT NULL,
    name varchar(128) NOT NULL,
    target_type varchar(16) NOT NULL,
    targets jsonb NOT NULL DEFAULT '[]'::jsonb,
    constraint_type varchar(32) NOT NULL,
    status varchar(16) NOT NULL DEFAULT 'active',
    expression text,
    suggestion text,
    extras jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_by varchar(64),
    updated_by varchar(64),
    is_deleted smallint NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_ontology_constraint_defs_target_type
        CHECK (target_type IN ('object', 'attribute', 'relation')),
    CONSTRAINT ck_ontology_constraint_defs_type
        CHECK (constraint_type IN (
            'mutually_exclusive', 'value_range', 'unique', 'required', 'custom',
            'cardinality', 'relation_validity', 'enum'
        )),
    CONSTRAINT ck_ontology_constraint_defs_status
        CHECK (status IN ('active', 'inactive'))
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_ontology_constraint_defs_name
    ON knowledge_base.ontology_constraint_defs (tenant_id, knowledge_base_id, name)
    WHERE is_deleted = 0;

COMMIT;
