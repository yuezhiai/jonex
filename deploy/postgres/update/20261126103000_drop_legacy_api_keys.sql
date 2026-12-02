-- ============================================================================
-- 删除旧平台 API Key 表 platform.api_keys（2026-11-26）
--
-- 这是早期平台级 API Key 表：代码里零模型、零读写，仅剩一条演示种子
-- （`jonex_test_key`）与 091 的废弃注释。领域服务「API 接入」用的是
-- knowledge_base.service_api_keys，与本表无关，**不在本脚本范围内**。
--
-- ⚠ 不可逆：执行后数据不可恢复。执行前确认无人手工持有表内旧 Key。
-- 幂等；存量库执行本文件，全新库由 migrations/ 不再建该表。
-- ============================================================================

BEGIN;

DROP TABLE IF EXISTS platform.api_keys CASCADE;
DROP SEQUENCE IF EXISTS platform.api_keys_id_seq;

COMMIT;
