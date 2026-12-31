-- 移除对象定义表的父类字段（存量库兜底；新库由 migrations/003 终态直接不建该列）。
-- 历史增量 20261215120000 仍保留不动；对象类层级统一由启用的 subClassOf 公理表达。
BEGIN;

ALTER TABLE knowledge_base.ontology_object_defs
  DROP COLUMN IF EXISTS parent_codes;

COMMIT;
