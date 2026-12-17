"""作业仓储：内存实现（测试/本地冒烟）与 Postgres 实现（生产）。

两者方法签名一致；API 与 worker 只依赖 `JobRepository`。
"""
from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

from jonex_core.common.exceptions import (
    ResourceConflictError,
    ResourceNotFoundError,
)

from ..jobs import (
    DEDUPE_STATUSES,
    JOB_CANCELLED,
    JOB_FAILED,
    JOB_KIND_COMPILE,
    JOB_QUEUED,
    JOB_RUNNING,
    JOB_SUCCEEDED,
    JobRecord,
    utcnow,
)


def _naive_utc(value: datetime) -> datetime:
    """DB 列是 TIMESTAMP WITHOUT TIME ZONE：比较前统一转 naive UTC。"""
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


class JobRepository(ABC):
    @abstractmethod
    async def create(
        self,
        *,
        kind: str,
        request: Dict[str, Any],
        cache_key: Optional[str] = None,
        tbox_hash: Optional[str] = None,
        artifact_sha256: Optional[str] = None,
        artifact_object_key: Optional[str] = None,
        engine: str = "fake",
        engine_version: Optional[str] = None,
        guard_version: Optional[str] = None,
        contract_version: str = "1.0",
        profile: Optional[str] = None,
        priority: int = 100,
        max_attempts: int = 2,
    ) -> Tuple[JobRecord, bool]:
        """返回 (作业, 是否命中幂等)。"""

    @abstractmethod
    async def get(self, job_id: str) -> Optional[JobRecord]:
        ...

    @abstractmethod
    async def list_jobs(
        self,
        *,
        status: Optional[str] = None,
        kind: Optional[str] = None,
        limit: int = 50,
    ) -> List[JobRecord]:
        ...

    @abstractmethod
    async def claim_next(self) -> Optional[JobRecord]:
        ...

    @abstractmethod
    async def mark_succeeded(
        self, job_id: str, result: Dict[str, Any]
    ) -> JobRecord:
        ...

    @abstractmethod
    async def mark_failed(
        self,
        job_id: str,
        error_code: str,
        error_message: str,
        *,
        retryable: bool = False,
    ) -> JobRecord:
        ...

    @abstractmethod
    async def mark_cancelled(self, job_id: str) -> JobRecord:
        ...

    async def ping(self) -> bool:
        return True


# ── 内存实现 ────────────────────────────────────────────────────


class InMemoryJobRepository(JobRepository):
    """测试 / 本地无 Postgres 冒烟用。进程重启即清空。"""

    def __init__(self):
        self._jobs: Dict[str, JobRecord] = {}

    async def create(self, *, kind, request, cache_key=None, **kwargs):
        if kind == JOB_KIND_COMPILE and cache_key:
            for job in self._jobs.values():
                if (
                    job.kind == kind
                    and job.cache_key == cache_key
                    and job.status in DEDUPE_STATUSES
                ):
                    return job, True

        job = JobRecord(
            id=uuid.uuid4().hex,
            kind=kind,
            request=dict(request),
            cache_key=cache_key,
            tbox_hash=kwargs.get("tbox_hash"),
            artifact_sha256=kwargs.get("artifact_sha256"),
            artifact_object_key=kwargs.get("artifact_object_key"),
            engine=kwargs.get("engine", "fake"),
            engine_version=kwargs.get("engine_version"),
            guard_version=kwargs.get("guard_version"),
            contract_version=kwargs.get("contract_version", "1.0"),
            profile=kwargs.get("profile"),
            priority=kwargs.get("priority", 100),
            max_attempts=kwargs.get("max_attempts", 2),
        )
        self._jobs[job.id] = job
        return job, False

    async def get(self, job_id):
        return self._jobs.get(job_id)

    async def list_jobs(self, *, status=None, kind=None, limit=50):
        rows = [
            job for job in self._jobs.values()
            if (status is None or job.status == status)
            and (kind is None or job.kind == kind)
        ]
        rows.sort(key=lambda job: (job.created_at, job.id), reverse=True)
        return rows[:limit]

    async def touch_heartbeat(self, job_id: str) -> None:
        job = self._jobs.get(job_id)
        if job is not None and job.status == JOB_RUNNING:
            job.heartbeat_at = utcnow()

    async def protected_tbox_hashes(self):
        """内存实现不连 KB 库：返回 None 表示「不要清理 tbox 制品」。"""
        return None

    async def purge_finished_before(self, cutoff) -> int:
        doomed = [
            job_id
            for job_id, job in self._jobs.items()
            if job.status in (JOB_SUCCEEDED, JOB_FAILED, JOB_CANCELLED)
            and job.finished_at is not None
            and job.finished_at < cutoff
        ]
        for job_id in doomed:
            self._jobs.pop(job_id, None)
        return len(doomed)

    async def claim_next(self):
        candidates = [
            job for job in self._jobs.values() if job.status == JOB_QUEUED
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda job: (job.priority, job.created_at, job.id))
        job = candidates[0]
        job.status = JOB_RUNNING
        job.attempts += 1
        job.started_at = job.started_at or utcnow()
        job.heartbeat_at = utcnow()
        return job

    async def mark_succeeded(self, job_id, result):
        job = self._require(job_id)
        # 取消是终态：迟到的成功不能覆盖。
        if job.status == JOB_CANCELLED:
            return job
        if job.status != JOB_RUNNING:
            raise _illegal(job, JOB_SUCCEEDED)
        job.status = JOB_SUCCEEDED
        job.result = result
        job.finished_at = utcnow()
        job.error_code = None
        job.error_message = None
        return job

    async def mark_failed(self, job_id, error_code, error_message, *, retryable=False):
        job = self._require(job_id)
        if job.status == JOB_CANCELLED:
            return job
        if job.status not in (JOB_RUNNING, JOB_QUEUED):
            raise _illegal(job, JOB_FAILED)
        job.error_code = error_code
        job.error_message = error_message
        if retryable and job.attempts < job.max_attempts:
            job.status = JOB_QUEUED
            job.finished_at = None
            return job
        job.status = JOB_FAILED
        job.finished_at = utcnow()
        return job

    async def mark_cancelled(self, job_id):
        job = self._require(job_id)
        if job.status not in (JOB_QUEUED, JOB_RUNNING):
            raise _illegal(job, JOB_CANCELLED)
        job.status = JOB_CANCELLED
        job.finished_at = utcnow()
        return job

    def _require(self, job_id: str) -> JobRecord:
        job = self._jobs.get(job_id)
        if job is None:
            raise ResourceNotFoundError(
                message=f"作业不存在: {job_id}", details={"job_id": job_id}
            )
        return job


def _illegal(job: JobRecord, target: str) -> ResourceConflictError:
    return ResourceConflictError(
        message=f"作业状态非法: {job.status} -> {target}",
        details={"job_id": job.id, "current": job.status, "target": target},
    )


# ── Postgres 实现 ───────────────────────────────────────────────

_JOB_FIELDS = (
    "id", "kind", "status", "priority", "cache_key", "tbox_hash",
    "artifact_sha256", "artifact_object_key", "engine", "engine_version",
    "guard_version", "contract_version", "profile", "request", "result",
    "error_code", "error_message", "attempts", "max_attempts",
    "created_at", "started_at", "finished_at", "heartbeat_at",
)


def _to_record(row) -> JobRecord:
    return JobRecord(**{name: getattr(row, name) for name in _JOB_FIELDS})


class PostgresJobRepository(JobRepository):
    """每个方法一个短事务；认领用 `FOR UPDATE SKIP LOCKED`。"""

    def __init__(self, session_factory=None, *, stale_seconds: float = 300.0):
        if session_factory is None:
            # 延迟导入：测试只跑内存实现时不需要数据库配置。
            from jonex_core.common.database import AsyncSessionLocal

            session_factory = AsyncSessionLocal
        self._session_factory = session_factory
        # worker 崩溃/被杀后，心跳停更超过该阈值的 running 作业会被回收。
        self._stale_seconds = float(stale_seconds)

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[Any]:
        session = self._session_factory()
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()

    async def create(self, *, kind, request, cache_key=None, **kwargs):
        from sqlalchemy import select
        from sqlalchemy.exc import IntegrityError

        from .models import Job

        async with self._session() as session:
            if kind == JOB_KIND_COMPILE and cache_key:
                existing = await self._find_dedupe(session, cache_key)
                if existing is not None:
                    return _to_record(existing), True

            row = Job(
                id=uuid.uuid4().hex,
                kind=kind,
                status=JOB_QUEUED,
                priority=kwargs.get("priority", 100),
                cache_key=cache_key,
                tbox_hash=kwargs.get("tbox_hash"),
                artifact_sha256=kwargs.get("artifact_sha256"),
                artifact_object_key=kwargs.get("artifact_object_key"),
                engine=kwargs.get("engine", "fake"),
                engine_version=kwargs.get("engine_version"),
                guard_version=kwargs.get("guard_version"),
                contract_version=kwargs.get("contract_version", "1.0"),
                profile=kwargs.get("profile"),
                max_attempts=kwargs.get("max_attempts", 2),
                request=dict(request),
                created_at=utcnow(),
            )
            session.add(row)
            try:
                await session.flush()
            except IntegrityError:
                # 并发插入同 cache_key：唯一索引兜底后改为复用已存在作业。
                await session.rollback()
                existing = await self._find_dedupe(session, cache_key)
                if existing is not None:
                    return _to_record(existing), True
                raise
            return _to_record(row), False

    @staticmethod
    async def _find_dedupe(session, cache_key: str):
        from sqlalchemy import select

        from .models import Job

        stmt = (
            select(Job)
            .where(
                Job.kind == JOB_KIND_COMPILE,
                Job.cache_key == cache_key,
                Job.status.in_(DEDUPE_STATUSES),
            )
            .order_by(Job.created_at.desc())
            .limit(1)
        )
        result = await session.execute(stmt)
        return result.scalar_one_or_none()

    async def get(self, job_id):
        from sqlalchemy import select

        from .models import Job

        async with self._session() as session:
            result = await session.execute(select(Job).where(Job.id == job_id))
            row = result.scalar_one_or_none()
            return _to_record(row) if row else None

    async def list_jobs(self, *, status=None, kind=None, limit=50):
        from sqlalchemy import select

        from .models import Job

        stmt = select(Job)
        if status:
            stmt = stmt.where(Job.status == status)
        if kind:
            stmt = stmt.where(Job.kind == kind)
        stmt = stmt.order_by(Job.created_at.desc()).limit(limit)

        async with self._session() as session:
            result = await session.execute(stmt)
            return [_to_record(row) for row in result.scalars()]

    async def touch_heartbeat(self, job_id: str) -> None:
        from sqlalchemy import update

        from .models import Job

        async with self._session() as session:
            await session.execute(
                update(Job)
                .where(Job.id == job_id, Job.status == JOB_RUNNING)
                .values(heartbeat_at=utcnow())
            )

    async def protected_tbox_hashes(self):
        """当前仍被 KB 版本表引用的 tbox_hash。

        查不到 knowledge_base schema（独立部署）时返回 None：调用方跳过
        tbox 制品清理，宁可不清理也不能删掉 active/可回滚版本的制品。
        """
        from sqlalchemy import text

        try:
            async with self._session() as session:
                rows = (
                    await session.execute(
                        text(
                            "SELECT DISTINCT tbox_hash "
                            "FROM knowledge_base.tbox_versions "
                            "WHERE tbox_hash IS NOT NULL"
                        )
                    )
                ).scalars().all()
        except Exception:  # noqa: BLE001 - 无 KB schema / 权限不足
            return None
        return {str(item) for item in rows}

    async def purge_finished_before(self, cutoff) -> int:
        from sqlalchemy import delete

        from .models import Job

        async with self._session() as session:
            result = await session.execute(
                delete(Job).where(
                    Job.status.in_(
                        (JOB_SUCCEEDED, JOB_FAILED, JOB_CANCELLED)
                    ),
                    Job.finished_at.is_not(None),
                    Job.finished_at < _naive_utc(cutoff),
                )
            )
            return int(result.rowcount or 0)

    async def _reclaim_stale(self, session) -> int:
        """心跳过期的 running 作业：可重试的放回队列，超次数的失败。"""
        from datetime import timedelta

        from sqlalchemy import select

        from .models import Job

        now = utcnow()
        cutoff = now - timedelta(seconds=self._stale_seconds)
        rows = (
            await session.execute(
                select(Job)
                .where(
                    Job.status == JOB_RUNNING,
                    Job.heartbeat_at.is_not(None),
                    Job.heartbeat_at < cutoff,
                )
                .with_for_update(skip_locked=True)
            )
        ).scalars().all()
        for row in rows:
            if (row.attempts or 0) >= (row.max_attempts or 1):
                row.status = JOB_FAILED
                row.error_code = "worker_lost"
                row.error_message = "worker 心跳超时，作业被回收"
                row.finished_at = now
            else:
                row.status = JOB_QUEUED
                row.finished_at = None
        return len(rows)

    async def claim_next(self):
        from sqlalchemy import select

        from .models import Job

        async with self._session() as session:
            await self._reclaim_stale(session)
            stmt = (
                select(Job)
                .where(Job.status == JOB_QUEUED)
                .order_by(Job.priority.asc(), Job.created_at.asc())
                .with_for_update(skip_locked=True)
                .limit(1)
            )
            result = await session.execute(stmt)
            row = result.scalar_one_or_none()
            if row is None:
                return None
            now = utcnow()
            row.status = JOB_RUNNING
            row.attempts = (row.attempts or 0) + 1
            row.started_at = row.started_at or now
            row.heartbeat_at = now
            await session.flush()
            return _to_record(row)

    async def mark_succeeded(self, job_id, result):
        return await self._update(
            job_id,
            lambda row: self._apply_success(row, result),
            expected=(JOB_RUNNING, JOB_CANCELLED),
        )

    @staticmethod
    def _apply_success(row, result):
        if row.status == JOB_CANCELLED:
            return
        row.status = JOB_SUCCEEDED
        row.result = result
        row.finished_at = utcnow()
        row.error_code = None
        row.error_message = None

    async def mark_failed(self, job_id, error_code, error_message, *, retryable=False):
        def _apply(row):
            if row.status == JOB_CANCELLED:
                return
            row.error_code = error_code
            row.error_message = error_message
            if retryable and (row.attempts or 0) < (row.max_attempts or 2):
                row.status = JOB_QUEUED
                row.finished_at = None
                return
            row.status = JOB_FAILED
            row.finished_at = utcnow()

        return await self._update(
            job_id, _apply, expected=(JOB_RUNNING, JOB_QUEUED, JOB_CANCELLED)
        )

    async def mark_cancelled(self, job_id):
        def _apply(row):
            row.status = JOB_CANCELLED
            row.finished_at = utcnow()

        return await self._update(
            job_id, _apply, expected=(JOB_QUEUED, JOB_RUNNING)
        )

    async def _update(self, job_id, apply_fn, *, expected):
        from sqlalchemy import select

        from .models import Job

        async with self._session() as session:
            stmt = select(Job).where(Job.id == job_id).with_for_update()
            result = await session.execute(stmt)
            row = result.scalar_one_or_none()
            if row is None:
                raise ResourceNotFoundError(
                    message=f"作业不存在: {job_id}", details={"job_id": job_id}
                )
            if row.status not in expected:
                raise _illegal(_to_record(row), "update")
            apply_fn(row)
            await session.flush()
            return _to_record(row)

    async def ping(self) -> bool:
        from sqlalchemy import text

        try:
            async with self._session() as session:
                await session.execute(text("SELECT 1"))
            return True
        except Exception:
            return False


# ── 制品索引 ────────────────────────────────────────────────────


@dataclass
class ArtifactRecord:
    """`reasoner.artifacts` 的一行；对象本体在 MinIO。"""

    object_key: str
    kind: str
    tbox_hash: Optional[str] = None
    artifact_sha256: Optional[str] = None
    size_bytes: Optional[int] = None
    job_id: Optional[str] = None
    meta: Dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=utcnow)
    last_written_at: datetime = field(default_factory=utcnow)


class ArtifactRepository(ABC):
    """制品索引仓储。

    写入失败**不能**影响作业结果：调用方以 best-effort 方式记录，
    索引缺失只会让运维查询少一行，不影响对象本身。
    """

    @abstractmethod
    async def record(
        self,
        *,
        object_key: str,
        kind: str,
        tbox_hash: Optional[str] = None,
        artifact_sha256: Optional[str] = None,
        size_bytes: Optional[int] = None,
        job_id: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
    ) -> ArtifactRecord:
        """插入或更新（同一 object_key 覆盖 sha/size/时间）。"""

    @abstractmethod
    async def list_all(
        self,
        *,
        kind: Optional[str] = None,
        prefix: Optional[str] = None,
        tbox_hash: Optional[str] = None,
        limit: int = 200,
    ) -> List[ArtifactRecord]:
        ...

    @abstractmethod
    async def delete(self, object_keys) -> int:
        """批量删除索引行；返回实际删除数（不存在的键静默跳过）。"""

    @abstractmethod
    async def counts(self) -> Dict[str, int]:
        """按 kind 统计行数（运维/健康检查用）。"""


class InMemoryArtifactRepository(ArtifactRepository):
    def __init__(self):
        self._rows: Dict[str, ArtifactRecord] = {}

    async def record(self, *, object_key, kind, **kwargs):
        now = utcnow()
        existing = self._rows.get(object_key)
        row = ArtifactRecord(
            object_key=object_key,
            kind=kind,
            tbox_hash=kwargs.get("tbox_hash"),
            artifact_sha256=kwargs.get("artifact_sha256"),
            size_bytes=kwargs.get("size_bytes"),
            job_id=kwargs.get("job_id"),
            meta=dict(kwargs.get("meta") or {}),
            created_at=existing.created_at if existing else now,
            last_written_at=now,
        )
        self._rows[object_key] = row
        return row

    async def list_all(self, *, kind=None, prefix=None, tbox_hash=None, limit=200):
        rows = [
            row
            for row in self._rows.values()
            if (kind is None or row.kind == kind)
            and (prefix is None or row.object_key.startswith(prefix))
            and (tbox_hash is None or row.tbox_hash == tbox_hash)
        ]
        rows.sort(key=lambda row: row.last_written_at, reverse=True)
        return rows[:limit]

    async def delete(self, object_keys) -> int:
        removed = 0
        for key in object_keys:
            if self._rows.pop(key, None) is not None:
                removed += 1
        return removed

    async def counts(self):
        result: Dict[str, int] = {}
        for row in self._rows.values():
            result[row.kind] = result.get(row.kind, 0) + 1
        return result


_ARTIFACT_FIELDS = (
    "object_key", "kind", "tbox_hash", "artifact_sha256", "size_bytes",
    "job_id", "meta", "created_at", "last_written_at",
)


def _to_artifact(row) -> ArtifactRecord:
    return ArtifactRecord(**{name: getattr(row, name) for name in _ARTIFACT_FIELDS})


class PostgresArtifactRepository(ArtifactRepository):
    """每个方法一个短事务；`record` 用 `ON CONFLICT` 做幂等 upsert。"""

    def __init__(self, session_factory=None):
        if session_factory is None:
            from jonex_core.common.database import AsyncSessionLocal

            session_factory = AsyncSessionLocal
        self._session_factory = session_factory

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[Any]:
        session = self._session_factory()
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()

    async def record(self, *, object_key, kind, **kwargs):
        from sqlalchemy.dialects.postgresql import insert

        from .models import Artifact

        now = utcnow()
        stmt = insert(Artifact).values(
            object_key=object_key,
            kind=kind,
            tbox_hash=kwargs.get("tbox_hash"),
            artifact_sha256=kwargs.get("artifact_sha256"),
            size_bytes=kwargs.get("size_bytes"),
            job_id=kwargs.get("job_id"),
            meta=dict(kwargs.get("meta") or {}),
            created_at=now,
            last_written_at=now,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[Artifact.object_key],
            set_={
                "kind": stmt.excluded.kind,
                "tbox_hash": stmt.excluded.tbox_hash,
                "artifact_sha256": stmt.excluded.artifact_sha256,
                "size_bytes": stmt.excluded.size_bytes,
                "job_id": stmt.excluded.job_id,
                "meta": stmt.excluded.meta,
                "last_written_at": now,
            },
        ).returning(Artifact)
        async with self._session() as session:
            result = await session.execute(stmt)
            return _to_artifact(result.scalar_one())

    async def list_all(self, *, kind=None, prefix=None, tbox_hash=None, limit=200):
        from sqlalchemy import select

        from .models import Artifact

        stmt = select(Artifact)
        if kind:
            stmt = stmt.where(Artifact.kind == kind)
        if prefix:
            stmt = stmt.where(Artifact.object_key.like(f"{prefix}%"))
        if tbox_hash:
            stmt = stmt.where(Artifact.tbox_hash == tbox_hash)
        stmt = stmt.order_by(Artifact.last_written_at.desc()).limit(limit)

        async with self._session() as session:
            result = await session.execute(stmt)
            return [_to_artifact(row) for row in result.scalars()]

    async def delete(self, object_keys) -> int:
        from sqlalchemy import delete

        from .models import Artifact

        keys = list(object_keys)
        if not keys:
            return 0
        async with self._session() as session:
            result = await session.execute(
                delete(Artifact).where(Artifact.object_key.in_(keys))
            )
            return int(result.rowcount or 0)

    async def counts(self):
        from sqlalchemy import func, select

        from .models import Artifact

        async with self._session() as session:
            result = await session.execute(
                select(Artifact.kind, func.count()).group_by(Artifact.kind)
            )
            return {str(kind): int(total) for kind, total in result.all()}


__all__ = [
    "ArtifactRecord",
    "ArtifactRepository",
    "InMemoryArtifactRepository",
    "InMemoryJobRepository",
    "JobRepository",
    "PostgresArtifactRepository",
    "PostgresJobRepository",
]
