-- 本体公理 / 推理规则两态 status 约束兜底（幂等）
--
-- 背景：历史增量 20261215120000 先写入 inactive 再删除旧 CHECK，旧约束只允许
-- proposed/active/rejected，存量脏状态会让迁移在第一步失败。本文件不修改历史脚本，
-- 仅做可重复执行的兜底：先移除旧约束，再规范存量状态，最后重建两态 CHECK。

BEGIN;

-- ── 公理：移除旧 CHECK → 归一状态 → 重建两态 CHECK ──
ALTER TABLE knowledge_base.ontology_axioms
  DROP CONSTRAINT IF EXISTS ck_ontology_axioms_status;

UPDATE knowledge_base.ontology_axioms
   SET status = 'inactive'
 WHERE status NOT IN ('active', 'inactive');

DO $$ BEGIN
  ALTER TABLE knowledge_base.ontology_axioms
    ADD CONSTRAINT ck_ontology_axioms_status
    CHECK (status IN ('active', 'inactive'));
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

-- ── 推理规则：同样先移除旧 CHECK，兼容 enabled 列尚存的中间态 ──
ALTER TABLE knowledge_base.ontology_reasoning_rules
  DROP CONSTRAINT IF EXISTS ck_ontology_reasoning_rules_status;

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
  ELSE
    UPDATE knowledge_base.ontology_reasoning_rules
       SET status = 'inactive'
     WHERE status NOT IN ('active', 'inactive');
  END IF;
END $$;

DO $$ BEGIN
  ALTER TABLE knowledge_base.ontology_reasoning_rules
    ADD CONSTRAINT ck_ontology_reasoning_rules_status
    CHECK (status IN ('active', 'inactive'));
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

COMMIT;
