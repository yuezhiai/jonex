"""reasoner 服务配置（环境变量前缀 `REASONER_`）。

DB 连接复用平台 `DB_*`（同一 Postgres 的 `reasoner` schema）；
制品存储用 `REASONER_S3_*`（compose 指向 MinIO；测试用内存）。
"""
from __future__ import annotations

from typing import Optional

try:
    from pydantic.v1 import BaseSettings
except ImportError:  # pragma: no cover
    from pydantic import BaseSettings

from .contracts import (
    COMPILE_TIMEOUT_SECONDS,
    MAX_ARTIFACT_BYTES,
    VALIDATE_SYNC_MAX_BYTES,
    VALIDATE_SYNC_TIMEOUT_SECONDS,
)
from .guards import GUARD_VERSION
from .db.repository import (
    InMemoryArtifactRepository,
    InMemoryJobRepository,
    PostgresArtifactRepository,
    PostgresJobRepository,
)
from .engines.registry import build_registry
from .storage import build_store


class ReasonerSettings(BaseSettings):
    service_name: str = "reasoner-api"
    service_port: int = 8020

    #: 内网鉴权。未配置时 /v1/* 一律 503（fail closed），/health 仍可用。
    api_key: str = ""

    #: postgres | memory（memory 仅本地冒烟/测试）
    job_repo: str = "postgres"
    storage_backend: str = "memory"

    s3_bucket: str = ""
    s3_endpoint_url: str = ""
    s3_access_key: str = ""
    s3_secret_key: str = ""
    s3_region: str = "us-east-1"
    s3_addressing_style: str = "path"
    s3_prefix: str = ""

    default_engine: str = "fake"
    guard_version: str = GUARD_VERSION

    #: HermiT runner（Java）。jar 存在时注册 `hermit` 引擎；
    #: 生产把 `default_engine` 设为 hermit 即可切换。
    hermit_jar: str = ""
    hermit_java_bin: str = "java"
    hermit_heap: str = ""
    hermit_timeout_seconds: float = 1800.0

    #: Openllet 独立服务（AGPL，HTTP 调用）。URL 非空时注册 `openllet` 引擎；
    #: 白名单 SWRL builtin 的 TBox 路由到它。
    openllet_url: str = ""
    openllet_api_key: str = ""
    openllet_timeout_seconds: float = 1800.0

    max_artifact_bytes: int = MAX_ARTIFACT_BYTES
    validate_sync_max_bytes: int = VALIDATE_SYNC_MAX_BYTES
    validate_sync_timeout_seconds: int = VALIDATE_SYNC_TIMEOUT_SECONDS
    compile_timeout_seconds: int = COMPILE_TIMEOUT_SECONDS

    worker_poll_interval_seconds: float = 1.0
    worker_heartbeat_file: str = "/tmp/reasoner-worker.heartbeat"
    worker_once: bool = False

    #: 作业级心跳：worker 在处理长任务时周期性刷新 heartbeat_at；
    #: 超过 stale 秒未刷新的 running 作业视为 worker 已丢失。
    job_heartbeat_seconds: float = 30.0
    job_stale_seconds: float = 300.0

    #: 产物保留期（设计 §6.14）：job/cache 制品 30 天、校验报告 90 天；
    #: 仍被 knowledge_base.tbox_versions 引用的 tbox_hash 永不清理。
    gc_enabled: bool = True
    gc_interval_seconds: float = 3600.0
    artifact_retention_days: float = 30.0
    #: ABox realization 缓存（Mode A）保留期：可重算，不参与 tbox_hash 保护。
    abox_retention_days: float = 30.0
    report_retention_days: float = 90.0
    staged_retention_hours: float = 24.0

    log_level: str = "INFO"

    class Config:
        env_prefix = "REASONER_"
        case_sensitive = False


def create_repository(settings: ReasonerSettings):
    if settings.job_repo == "memory":
        return InMemoryJobRepository()
    if settings.job_repo == "postgres":
        return PostgresJobRepository(stale_seconds=settings.job_stale_seconds)
    raise ValueError(f"未知 job_repo: {settings.job_repo}")


def create_artifact_repository(settings: ReasonerSettings):
    """制品索引：与作业仓储同一套后端选择（memory 仅测试/本地冒烟）。"""
    if settings.job_repo == "memory":
        return InMemoryArtifactRepository()
    if settings.job_repo == "postgres":
        return PostgresArtifactRepository()
    raise ValueError(f"未知 job_repo: {settings.job_repo}")


def create_store(settings: ReasonerSettings):
    return build_store(
        backend=settings.storage_backend,
        bucket=settings.s3_bucket or None,
        endpoint_url=settings.s3_endpoint_url or None,
        access_key=settings.s3_access_key or None,
        secret_key=settings.s3_secret_key or None,
        region=settings.s3_region,
        addressing_style=settings.s3_addressing_style,
        prefix=settings.s3_prefix,
    )


def create_registry(settings: Optional[ReasonerSettings] = None):
    return build_registry(settings)


def get_settings() -> ReasonerSettings:
    return ReasonerSettings()


__all__ = [
    "ReasonerSettings",
    "create_artifact_repository",
    "create_registry",
    "create_repository",
    "create_store",
    "get_settings",
]
