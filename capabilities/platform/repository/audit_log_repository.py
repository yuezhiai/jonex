from datetime import datetime, timedelta
from typing import Callable, List, Optional, Sequence

from sqlalchemy import select, func, desc, distinct, or_, and_, delete
from sqlalchemy.dialects.postgresql import insert as pg_insert

from jonex_core.common.tenant import require_tenant

from capabilities.platform.models.audit_action_groups import (
    EXACT_GROUP_RULES,
    GROUP_CODES,
    GROUP_OTHER,
    GROUP_PLATFORM_MANAGEMENT,
    HTTP_PATH_RULES,
    NAMED_GROUP_CODES,
    PREFIX_GROUP_RULES,
)
from capabilities.platform.models.audit_log import AuditLog, AuditLogCold
from capabilities.platform.repository.base import BaseRepository
from capabilities.platform.repository.like_escape import (
    LIKE_ESCAPE_CHAR,
    contains_pattern,
    escape_like,
)

#: HTTP 动作的 action 前缀（Sidecar 对 REST 写请求按方法落审计）。
_HTTP_ACTION_PREFIX = "http."


def _escape_like_prefix(prefix: str) -> str:
    return escape_like(prefix) + "%"


def _normalized_path_expr(model):
    """SQL 侧把 path 归一成相对路径，供静态前缀匹配。

    与 ``audit_action_groups.normalize_action_path`` 同口径：去查询串、
    去 HTTP/HTTPS 协议与域名、去 ``/api/v1/`` 前缀与首尾 ``/``。
    ``coalesce`` 把空 path 固定成空串，避免 ``NOT (...)`` 在 SQL 三值逻辑下
    把无 path 的 HTTP 记录漏成 NULL。
    """
    no_query = func.split_part(model.path, "?", 1)
    without_host = func.regexp_replace(
        no_query,
        r"^[A-Za-z][A-Za-z0-9+.-]*://[^/]+",
        "",
    )
    relative = func.ltrim(func.coalesce(without_host, ""), "/")
    no_version = func.regexp_replace(relative, r"^api/v1/", "", "i")
    return func.rtrim(no_version, "/")


def _path_prefix_condition(model, prefix: str) -> object:
    normalized = _normalized_path_expr(model)
    escaped = escape_like(prefix)
    return or_(
        normalized == prefix,
        normalized.like(escaped + "/%", escape=LIKE_ESCAPE_CHAR),
    )


def _named_action_group_condition(model, group_code: str) -> object:
    clauses = []
    for group, _subgroup, actions in EXACT_GROUP_RULES:
        if group == group_code:
            clauses.append(model.action.in_(tuple(sorted(actions))))
    for prefix, group, _subgroup in PREFIX_GROUP_RULES:
        if group == group_code:
            clauses.append(
                model.action.like(
                    _escape_like_prefix(prefix),
                    escape=LIKE_ESCAPE_CHAR,
                )
            )
    http_action = model.action.like(_escape_like_prefix(_HTTP_ACTION_PREFIX))
    for path_prefix, group, _subgroup in HTTP_PATH_RULES:
        if group == group_code:
            clauses.append(
                and_(http_action, _path_prefix_condition(model, path_prefix))
            )
    if group_code == GROUP_PLATFORM_MANAGEMENT:
        normalized = _normalized_path_expr(model)
        platform_path = or_(
            normalized == "platform",
            normalized.like(
                escape_like("platform") + "/%",
                escape=LIKE_ESCAPE_CHAR,
            ),
        )
        specific_paths = [
            _path_prefix_condition(model, path_prefix)
            for path_prefix, _group, _subgroup in HTTP_PATH_RULES
        ]
        clauses.append(
            and_(
                http_action,
                platform_path,
                ~or_(*specific_paths),
            )
        )
    return or_(*clauses)


def _action_group_condition(model, action_group: str) -> object:
    """把静态大类白名单转成 SQLAlchemy 条件；非法大类直接抛错。"""
    if action_group not in GROUP_CODES:
        raise ValueError(f"unsupported action_group: {action_group!r}")
    if action_group != GROUP_OTHER:
        return _named_action_group_condition(model, action_group)
    known_conditions = [
        _named_action_group_condition(model, group)
        for group in NAMED_GROUP_CODES
    ]
    return ~or_(*known_conditions)

#: 单批删除条数。每批一次 commit，避免长事务长时间持锁。
DELETE_BATCH_SIZE = 1000


class AuditLogRepository(BaseRepository[AuditLog]):
    model = AuditLog

    def __init__(
        self,
        session,
        now_fn: Optional[Callable[[], datetime]] = None,
    ):
        """``now_fn`` 注入口：单测替换时钟，与 ``identity_sync_scheduler`` 同构。"""
        super().__init__(session)
        self._now_fn = now_fn or datetime.now

    @staticmethod
    def _build_conditions(
        model,
        tenant_id: str,
        log_type: Optional[str] = None,
        action: Optional[str] = None,
        action_group: Optional[str] = None,
        outcome: Optional[str] = None,
        service_name: Optional[str] = None,
        user_id: Optional[int] = None,
        keyword: Optional[str] = None,
        resource: Optional[str] = None,
        resource_id: Optional[str] = None,
        key_id: Optional[str] = None,
        key_prefix: Optional[str] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
    ) -> list:
        require_tenant(tenant_id)
        conditions = [model.tenant_id == tenant_id]
        if log_type:
            conditions.append(model.log_type == log_type)
        if action:
            conditions.append(model.action == action)
        if action_group is not None:
            conditions.append(_action_group_condition(model, action_group))
        if outcome:
            conditions.append(model.outcome == outcome)
        if service_name:
            conditions.append(model.service_name == service_name)
        if user_id:
            conditions.append(model.user_id == user_id)
        if resource:
            conditions.append(model.resource == resource)
        if resource_id:
            conditions.append(model.resource_id == resource_id)
        if key_id:
            conditions.append(model.key_id == key_id)
        if key_prefix:
            conditions.append(model.key_prefix == key_prefix)
        if keyword:
            pattern = contains_pattern(keyword)
            conditions.append(
                or_(
                    model.username.ilike(pattern, escape=LIKE_ESCAPE_CHAR),
                    model.resource_id.ilike(pattern, escape=LIKE_ESCAPE_CHAR),
                )
            )
        if start_time:
            conditions.append(model.created_at >= start_time)
        if end_time:
            conditions.append(model.created_at <= end_time)
        return conditions

    async def list_by_tenant(
        self,
        tenant_id: str,
        log_type: Optional[str] = None,
        action: Optional[str] = None,
        action_group: Optional[str] = None,
        outcome: Optional[str] = None,
        service_name: Optional[str] = None,
        user_id: Optional[int] = None,
        keyword: Optional[str] = None,
        resource: Optional[str] = None,
        resource_id: Optional[str] = None,
        key_id: Optional[str] = None,
        key_prefix: Optional[str] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
        offset: int = 0,
        limit: int = 20,
    ) -> Sequence[AuditLog]:
        conditions = self._build_conditions(
            AuditLog,
            tenant_id,
            log_type=log_type,
            action=action,
            action_group=action_group,
            outcome=outcome,
            service_name=service_name,
            user_id=user_id,
            keyword=keyword,
            resource=resource,
            resource_id=resource_id,
            key_id=key_id,
            key_prefix=key_prefix,
            start_time=start_time,
            end_time=end_time,
        )

        result = await self.session.execute(
            select(AuditLog)
            .where(*conditions)
            .order_by(desc(AuditLog.created_at))
            .offset(offset)
            .limit(limit)
        )
        return result.scalars().all()

    async def count_by_tenant(
        self,
        tenant_id: str,
        log_type: Optional[str] = None,
        action: Optional[str] = None,
        action_group: Optional[str] = None,
        outcome: Optional[str] = None,
        service_name: Optional[str] = None,
        user_id: Optional[int] = None,
        keyword: Optional[str] = None,
        resource: Optional[str] = None,
        resource_id: Optional[str] = None,
        key_id: Optional[str] = None,
        key_prefix: Optional[str] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
    ) -> int:
        conditions = self._build_conditions(
            AuditLog,
            tenant_id,
            log_type=log_type,
            action=action,
            action_group=action_group,
            outcome=outcome,
            service_name=service_name,
            user_id=user_id,
            keyword=keyword,
            resource=resource,
            resource_id=resource_id,
            key_id=key_id,
            key_prefix=key_prefix,
            start_time=start_time,
            end_time=end_time,
        )

        result = await self.session.execute(
            select(func.count()).select_from(AuditLog).where(*conditions)
        )
        return result.scalar() or 0

    async def add_all(self, entries: List[AuditLog]):
        """批量写入"""
        self.session.add_all(entries)

    async def list_system_events(
        self,
        action: Optional[str] = None,
        service_name: Optional[str] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
        offset: int = 0,
        limit: int = 20,
    ) -> Sequence[AuditLog]:
        conditions = [AuditLog.tenant_id.is_(None)]
        if action:
            conditions.append(AuditLog.action == action)
        if service_name:
            conditions.append(AuditLog.service_name == service_name)
        if start_time:
            conditions.append(AuditLog.created_at >= start_time)
        if end_time:
            conditions.append(AuditLog.created_at <= end_time)
        result = await self.session.execute(
            select(AuditLog)
            .where(*conditions)
            .order_by(desc(AuditLog.created_at))
            .offset(offset)
            .limit(limit)
        )
        return result.scalars().all()

    async def count_system_events(
        self,
        action: Optional[str] = None,
        service_name: Optional[str] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
    ) -> int:
        conditions = [AuditLog.tenant_id.is_(None)]
        if action:
            conditions.append(AuditLog.action == action)
        if service_name:
            conditions.append(AuditLog.service_name == service_name)
        if start_time:
            conditions.append(AuditLog.created_at >= start_time)
        if end_time:
            conditions.append(AuditLog.created_at <= end_time)
        result = await self.session.execute(
            select(func.count()).select_from(AuditLog).where(*conditions)
        )
        return result.scalar() or 0

    async def get_by_id_with_detail(self, log_id: int) -> Optional[AuditLog]:
        """获取单条完整详情（含 response_body / error_stack）"""
        result = await self.session.execute(
            select(AuditLog).where(AuditLog.id == log_id)
        )
        return result.scalar_one_or_none()

    async def delete_expired(
        self, retention_days: int, batch_size: int = DELETE_BATCH_SIZE
    ) -> int:
        """删除超过保留天数的过期记录，返回删除条数。

        口径（第 3 期 · 任务 6/8）：

        - ``retention_days <= 0`` ⇒ **不清理**（0 = 不自动到期，不是「立即删除」）。
        - cutoff 用 ``datetime.now()``（本地 naive）：``audit_logs.created_at`` 由
          ``TimestampMixin`` 的 ``default=datetime.now`` 写入，同为 naive 本地时间；
          用 ``utcnow()`` 会比 cutoff 偏 8 小时。
        - 分批删除（默认每批 1000 条），每批单独 commit 释放锁；循环到删 0 行为止。
          单条 DELETE 在积压量大时会长时间持锁并放大 WAL。

        ⚠️ **本方法会提交调用方的事务**（每批一次 ``commit()``）。只允许在独占
        session 上调用（调度器 ``run_once`` 自己开 session）；不要塞进别人的
        业务事务里，否则会在中途把对方的未提交写入一并提交掉。
        """
        if retention_days <= 0:
            return 0

        cutoff = self._now_fn() - timedelta(days=retention_days)
        total = 0
        while True:
            # ORDER BY 固定锁顺序：多副本/并发清理时降低互相等待与死锁概率。
            ids = (
                select(AuditLog.id)
                .where(AuditLog.created_at < cutoff)
                .order_by(AuditLog.created_at, AuditLog.id)
                .limit(batch_size)
            )
            result = await self.session.execute(
                delete(AuditLog)
                .where(AuditLog.id.in_(ids))
                # 不需要把删除结果同步回 session 里的对象（省掉 RETURNING）。
                .execution_options(synchronize_session=False)
            )
            deleted = max(result.rowcount or 0, 0)
            # 每批 commit：释放行锁，别让一个长事务把整张表的清理拖成锁等待。
            await self.session.commit()
            total += deleted
            if deleted == 0:
                break
        return total

    async def archive_expired(
        self,
        retention_days: int,
        batch_size: int = DELETE_BATCH_SIZE,
    ) -> int:
        """把超过热保留期的审计日志迁移到冷表（每批 1000 条、逐批提交）。

        ``retention_days <= 0`` 不归档。迁移先插入冷表（主键冲突忽略，支持
        上次迁移中断后重试）再删除热表同批 ID；逐批 commit 释放锁。
        """
        if retention_days <= 0:
            return 0
        cutoff = self._now_fn() - timedelta(days=retention_days)
        columns = [
            column.name
            for column in AuditLog.__table__.columns
            if column.name != "archived_at"
        ]
        select_columns = [getattr(AuditLog, name) for name in columns] + [func.now()]
        total = 0
        while True:
            ids = (
                select(AuditLog.id)
                .where(AuditLog.created_at < cutoff)
                .order_by(AuditLog.created_at, AuditLog.id)
                .limit(batch_size)
            )
            batch_ids = list((await self.session.execute(ids)).scalars().all())
            if not batch_ids:
                break
            insert_stmt = pg_insert(AuditLogCold.__table__).from_select(
                columns + ["archived_at"],
                select(*select_columns).where(AuditLog.id.in_(batch_ids)),
            )
            await self.session.execute(
                insert_stmt.on_conflict_do_nothing(index_elements=["id"])
            )
            result = await self.session.execute(
                delete(AuditLog)
                .where(AuditLog.id.in_(batch_ids))
                .execution_options(synchronize_session=False)
            )
            await self.session.commit()
            total += max(result.rowcount or 0, 0)
        return total

    async def delete_cold_expired(
        self,
        cold_retention_days: int,
        batch_size: int = DELETE_BATCH_SIZE,
    ) -> int:
        """删除超过冷保留期的冷存储审计记录；``<= 0`` 不清理。"""
        if cold_retention_days <= 0:
            return 0
        cutoff = self._now_fn() - timedelta(days=cold_retention_days)
        total = 0
        while True:
            ids = (
                select(AuditLogCold.id)
                .where(AuditLogCold.created_at < cutoff)
                .order_by(AuditLogCold.created_at, AuditLogCold.id)
                .limit(batch_size)
            )
            result = await self.session.execute(
                delete(AuditLogCold)
                .where(AuditLogCold.id.in_(ids))
                .execution_options(synchronize_session=False)
            )
            deleted = max(result.rowcount or 0, 0)
            await self.session.commit()
            total += deleted
            if deleted == 0:
                break
        return total

    async def list_for_export(
        self,
        tenant_id: str,
        *,
        include_cold: bool = True,
        limit: int = 10000,
        log_type: Optional[str] = None,
        action: Optional[str] = None,
        action_group: Optional[str] = None,
        outcome: Optional[str] = None,
        service_name: Optional[str] = None,
        user_id: Optional[int] = None,
        keyword: Optional[str] = None,
        resource: Optional[str] = None,
        resource_id: Optional[str] = None,
        key_id: Optional[str] = None,
        key_prefix: Optional[str] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
    ) -> list:
        """导出租户审计日志（热表 + 冷表合并，按时间倒序，最多 ``limit`` 条）。"""
        kwargs = dict(
            log_type=log_type,
            action=action,
            action_group=action_group,
            outcome=outcome,
            service_name=service_name,
            user_id=user_id,
            keyword=keyword,
            resource=resource,
            resource_id=resource_id,
            key_id=key_id,
            key_prefix=key_prefix,
            start_time=start_time,
            end_time=end_time,
        )
        hot_conditions = self._build_conditions(AuditLog, tenant_id, **kwargs)
        queries = [
            select(AuditLog)
            .where(*hot_conditions)
            .order_by(desc(AuditLog.created_at), desc(AuditLog.id))
            .limit(limit)
        ]
        if include_cold:
            cold_conditions = self._build_conditions(AuditLogCold, tenant_id, **kwargs)
            queries.append(
                select(AuditLogCold)
                .where(*cold_conditions)
                .order_by(desc(AuditLogCold.created_at), desc(AuditLogCold.id))
                .limit(limit)
            )
        rows = []
        for query in queries:
            rows.extend((await self.session.execute(query)).scalars().all())
        rows.sort(key=lambda item: (item.created_at or datetime.min, item.id or 0), reverse=True)
        return rows[:limit]

    async def list_distinct_actions(self, tenant_id: str) -> list[str]:
        """查询当前租户所有已使用的操作类型（去重后按字母排序）。"""
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(distinct(AuditLog.action))
            .where(AuditLog.tenant_id == tenant_id)
            .order_by(AuditLog.action)
        )
        return list(result.scalars().all())

    async def list_distinct_resources(self, tenant_id: str) -> list[str]:
        """查询当前租户所有已使用的资源类型（去重后按字母排序）。"""
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(distinct(AuditLog.resource))
            .where(AuditLog.tenant_id == tenant_id)
            .where(AuditLog.resource.isnot(None))
            .order_by(AuditLog.resource)
        )
        return list(result.scalars().all())
