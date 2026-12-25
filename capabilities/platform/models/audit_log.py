from datetime import datetime

from sqlalchemy import Column, BigInteger, String, SmallInteger, Text, DateTime
from sqlalchemy.dialects.postgresql import JSONB

from jonex_core.common.database import Base
from jonex_core.common.entity import TenantMixin, TimestampMixin


class AuditLog(TenantMixin, TimestampMixin, Base):
    __tablename__ = "audit_logs"
    __table_args__ = {"schema": "platform"}

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    user_id = Column(BigInteger)
    username = Column(String(128))
    ip = Column(String(64))
    action = Column(String(64), nullable=False)
    resource = Column(String(128))
    resource_id = Column(String(255))
    status_code = Column(SmallInteger)
    duration_ms = Column(BigInteger)
    request_params = Column(JSONB)
    response_body = Column(JSONB)
    error_stack = Column(Text)
    trace_id = Column(String(128))

    # ---- Migration 008 新增字段 ----
    log_type = Column(String(32))
    service_name = Column(String(64))
    outcome = Column(String(16))
    log_level = Column(String(16))
    error_message = Column(Text)
    method = Column(String(8))
    path = Column(String(512))
    # 开放 API 链路 Key 标识（仅开放调用写入，普通审计为空）。
    key_id = Column(String(64), index=True)
    key_prefix = Column(String(32), index=True)

    # 覆盖 TenantMixin.tenant_id：可空以支持系统事件（方案 A）
    # 注意：覆盖时必须重新声明 index=True，否则会丢失 mixin 原有的索引
    tenant_id = Column(String(64), nullable=True, index=True)


class AuditLogCold(Base):
    """审计日志冷存储（超过热保留期后从 ``audit_logs`` 迁移而来）。

    字段与热表保持一致，额外记录 ``archived_at``；冷保留期由
    ``AUDIT_COLD_RETENTION_DAYS`` 控制，到期后物理删除。
    """

    __tablename__ = "audit_logs_cold"
    __table_args__ = {"schema": "platform"}

    id = Column(BigInteger, primary_key=True)
    tenant_id = Column(String(64), nullable=True, index=True)
    user_id = Column(BigInteger)
    username = Column(String(128))
    ip = Column(String(64))
    action = Column(String(64), nullable=False)
    resource = Column(String(128))
    resource_id = Column(String(255))
    status_code = Column(SmallInteger)
    duration_ms = Column(BigInteger)
    request_params = Column(JSONB)
    response_body = Column(JSONB)
    error_stack = Column(Text)
    trace_id = Column(String(128))
    log_type = Column(String(32))
    service_name = Column(String(64))
    outcome = Column(String(16))
    log_level = Column(String(16))
    error_message = Column(Text)
    method = Column(String(8))
    path = Column(String(512))
    key_id = Column(String(64), index=True)
    key_prefix = Column(String(32), index=True)
    created_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, nullable=True)
    archived_at = Column(DateTime, nullable=False, default=datetime.now)
