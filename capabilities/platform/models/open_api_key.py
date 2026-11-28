"""开放 API 与 API Key 的领域模型。

四张表（终态 DDL 见 ``deploy/postgres/migrations/002_platform.sql``，
增量见 ``deploy/postgres/update/20261124103000_open_api_keys.sql``）：

* ``OpenApiKey``                 — 聚合根：Key 凭据 + 生命周期
* ``OpenApiServiceGrant``        — 实体：服务 × 权限等级（call / view）
* ``OpenApiKbGrant``             — 实体：服务 × 知识库 × 可写
* ``OpenApiOperation``           — 独立聚合：对外异步任务凭据（弱引用内部 task）

旧 ``platform.api_keys`` 表已删除（见 ``deploy/postgres/update/20261126103000_drop_legacy_api_keys.sql``），
新功能一律走 ``open_api_*``。
"""

from datetime import datetime, timezone

from sqlalchemy import Column, Integer, SmallInteger, String, TIMESTAMP, Text
from sqlalchemy.dialects.postgresql import JSONB

from jonex_core.common.database import Base


class OpenApiKey(Base):
    """开放 API Key（聚合根）。

    状态是**派生**的，不落库：``revoked > expired > disabled > active``。
    """

    __tablename__ = "open_api_keys"
    __table_args__ = {"schema": "platform"}

    @staticmethod
    def _derive_status(key) -> str:
        """派生 4 态状态（逻辑字段，不落库）。

        优先级：revoked（revoked_at 非空，撤销不可逆终态最优先）
        > expired（expires_at 到期）> disabled（disabled_at 非空）> active。
        时间用 datetime.now(timezone.utc)——async ORM 禁 func.now()（MissingGreenlet 陷阱）。
        """
        if key.revoked_at:
            return "revoked"
        if key.expires_at and key.expires_at <= datetime.now(timezone.utc):
            return "expired"
        if key.disabled_at:
            return "disabled"
        return "active"

    id = Column(String(64), primary_key=True)
    tenant_id = Column(String(64), nullable=False)
    name = Column(String(255), nullable=False, default="")
    note = Column(String(512))
    key_prefix = Column(String(32), nullable=False, default="")
    key_hash = Column(String(64), nullable=False)
    # 领域空间隔离的锚点：Key 一旦创建就绑定空间，不可改（编辑请求里没有这个字段）。
    # NOT NULL 由 update/20261126160000 保证 —— 早期可空会让「读取侧按空间收敛」
    # 与「写入侧空间校验」同时失效，是一条 fail-open 提权路径。
    space_id = Column(String(64), nullable=False)
    client_request_id = Column(String(64), nullable=True)
    created_by = Column(String(128))
    created_at = Column(TIMESTAMP(timezone=True), nullable=False)
    expires_at = Column(TIMESTAMP(timezone=True))
    disabled_at = Column(TIMESTAMP(timezone=True))
    revoked_at = Column(TIMESTAMP(timezone=True))
    revoked_by = Column(String(128))
    last_used_at = Column(TIMESTAMP(timezone=True))
    last_used_ip = Column(String(64))
    review_status = Column(String(16), nullable=False, default="normal")
    is_deleted = Column(Integer, nullable=False, default=0)


class OpenApiServiceGrant(Base):
    """Key ↔ 领域服务授权（联合主键 ``(api_key_id, service_id)``）。

    ``permission_level``：``call``（可检索/可写入，按 KB 授权收敛）或
    ``view``（只可列知识库、查自己提交的任务，不能检索）。
    无外键约束——服务被软删后行仍保留，由应用层解析有效授权。
    """

    __tablename__ = "open_api_key_service_grants"
    __table_args__ = {"schema": "platform"}

    api_key_id = Column(String(64), primary_key=True)
    service_id = Column(String(64), primary_key=True)
    permission_level = Column(String(16), nullable=False, default="call")


class OpenApiKbGrant(Base):
    """Key ↔ 服务 ↔ 知识库授权（联合主键 ``(api_key_id, service_id, knowledge_base_id)``）。

    以服务维度带上 ``service_id``，取消服务授权时可按服务精确级联删除。
    ``can_write``：1 允许向该库写入文档，0 只读。
    """

    __tablename__ = "open_api_key_kb_grants"
    __table_args__ = {"schema": "platform"}

    api_key_id = Column(String(64), primary_key=True)
    service_id = Column(String(64), primary_key=True)
    knowledge_base_id = Column(String(64), primary_key=True)
    can_write = Column(SmallInteger, nullable=False, default=0)


class OpenApiOperation(Base):
    """对外异步任务凭据（独立聚合）。

    对外只暴露 ``operation_id``（不透明），内部 ``internal_task_id`` 仅作关联。
    状态机：``pending → running → succeeded | failed | cancelled``。
    """

    __tablename__ = "open_api_operations"
    __table_args__ = {"schema": "platform"}

    STATUS_PENDING = "pending"
    STATUS_RUNNING = "running"
    STATUS_SUCCEEDED = "succeeded"
    STATUS_FAILED = "failed"
    STATUS_CANCELLED = "cancelled"
    STATUSES = frozenset(
        {STATUS_PENDING, STATUS_RUNNING, STATUS_SUCCEEDED, STATUS_FAILED, STATUS_CANCELLED}
    )

    operation_id = Column(String(64), primary_key=True)
    tenant_id = Column(String(64), nullable=False)
    service_id = Column(String(64), nullable=False)
    key_id = Column(String(64), nullable=False)
    idempotency_key = Column(String(128), nullable=True)
    request_hash = Column(String(64), nullable=True)
    status = Column(String(16), nullable=False, default=STATUS_PENDING)
    progress = Column(Integer, nullable=False, default=0)
    result_json = Column(JSONB, nullable=True)
    error_code = Column(String(64), nullable=True)
    error_message = Column(Text, nullable=True)
    internal_task_id = Column(String(64), nullable=True)
    document_id = Column(String(64), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False)
    finished_at = Column(TIMESTAMP(timezone=True), nullable=True)
    expires_at = Column(TIMESTAMP(timezone=True), nullable=True)
