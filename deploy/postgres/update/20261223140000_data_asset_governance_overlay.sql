-- 开放 API 数据资产治理覆盖层（手工管理信息与发布/归档/删除状态）。
-- 幂等：可重复执行；不修改底层派生数据。
CREATE TABLE IF NOT EXISTS knowledge_base.data_asset_overrides (
    id bigserial PRIMARY KEY,
    tenant_id varchar(64) NOT NULL,
    space_id varchar(64) NOT NULL,
    asset_id varchar(128) NOT NULL,
    kind varchar(32) NOT NULL,
    display_name varchar(255),
    description text,
    status varchar(32),
    is_deleted bigint NOT NULL DEFAULT 0,
    created_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
    updated_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_data_asset_override UNIQUE (tenant_id, space_id, asset_id)
);
CREATE INDEX IF NOT EXISTS idx_data_asset_overrides_tenant_space
    ON knowledge_base.data_asset_overrides (tenant_id, space_id);
