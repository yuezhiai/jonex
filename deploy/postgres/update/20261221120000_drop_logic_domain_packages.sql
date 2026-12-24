-- 清理：旧「领域包」表 logic_engine.logic_domain_packages
-- 已被审查方案（logic_engine.logic_review_profiles，租户级）取代：改名/租户化迁移已把数据回填到新表，
-- 代码里也已删掉模型/仓储（没有任何读写），只剩一张历史遗留表 → 这里删掉（幂等）。
-- 注意：删表前如需留档，请先自行备份该表。
BEGIN;

DROP TABLE IF EXISTS logic_engine.logic_domain_packages;

COMMIT;
