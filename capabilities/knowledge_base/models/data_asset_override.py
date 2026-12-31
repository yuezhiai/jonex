#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""开放 API 数据资产治理覆盖层。

数据资产主体由数据源、图投影、虚拟语义发布、结构化表格发布与血缘等来源
实时派生；本表只记录经开放 API 手工设置的管理信息与生命周期状态（发布/
归档/删除），读取目录时叠加覆盖，不改动底层派生数据。
"""
from sqlalchemy import BigInteger, Column, String, Text, UniqueConstraint

from jonex_core.common.database import Base
from jonex_core.common.entity import TenantMixin, TimestampMixin


class DataAssetOverride(TenantMixin, TimestampMixin, Base):
    __tablename__ = "data_asset_overrides"
    __table_args__ = (
        UniqueConstraint("tenant_id", "space_id", "asset_id", name="uq_data_asset_override"),
        {"schema": "knowledge_base"},
    )

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    space_id = Column(String(64), nullable=False, index=True)
    asset_id = Column(String(128), nullable=False, index=True)
    kind = Column(String(32), nullable=False)
    display_name = Column(String(255), nullable=True)
    description = Column(Text, nullable=True)
    status = Column(String(32), nullable=True)
    is_deleted = Column(BigInteger, nullable=False, default=0)
