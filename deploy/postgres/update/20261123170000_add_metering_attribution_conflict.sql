-- 计量归因冲突标记列（2026-11-23）
--
-- 背景：Token 监控的「未归因调用」排查中，发现 LightRAG 的部分回写路径（custom-kg 等）
-- 无法从 payload 锚点确定唯一租户。按成本归属口径，计量仍归请求级鉴权租户，但需要
-- 一个显式标记让"这行存在归因冲突"可被查询与归因审计。
--
-- 语义：
--   true  = 调用方声明本行归因存在冲突（payload 锚点与请求级租户不一致 / mixed / 非法）
--   false = 无冲突声明（含旧行，默认值）
--
-- 幂等；存量库执行本文件，全新库由 migrations/006_metering.sql 建列。

ALTER TABLE metering.llm_usage_log
    ADD COLUMN IF NOT EXISTS attribution_conflict boolean DEFAULT false;

COMMENT ON COLUMN metering.llm_usage_log.attribution_conflict IS
    '归因冲突标记：调用方声明 payload 锚点与请求级租户不一致/混合/非法；为 true 时该行仍按请求级租户记账，仅作审计信号';
