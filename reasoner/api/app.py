"""FastAPI 应用工厂。

依赖通过 `create_app(...)` 注入，测试不需要 Postgres / MinIO；
生产由 lifespan 按配置构造（Postgres 仓储 + MinIO 存储 + 引擎注册表）。
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI

from jonex_core.common.exception_handler import register_exception_handlers
from jonex_core.common.i18n import install_locale_middleware

from .. import __version__
from ..config import (
    ReasonerSettings,
    create_artifact_repository,
    create_registry,
    create_repository,
    create_store,
)
from .routes import health_router, v1_router

logger = logging.getLogger(__name__)


def create_app(
    *,
    settings: Optional[ReasonerSettings] = None,
    repository=None,
    store=None,
    registry=None,
    artifact_repository=None,
) -> FastAPI:
    settings = settings or ReasonerSettings()
    # 测试走 ASGITransport 不触发 lifespan，这里先建好默认索引仓储，
    # memory 后端零 IO；postgres 后端构造期不连库。
    if artifact_repository is None:
        artifact_repository = create_artifact_repository(settings)

    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # 注入的依赖在 create_app 里已就位；lifespan 只补未注入的部分。
        if app.state.repository is None:
            app.state.repository = create_repository(settings)
        if app.state.store is None:
            app.state.store = create_store(settings)
        if app.state.registry is None:
            app.state.registry = create_registry(settings)
        if app.state.artifact_repository is None:
            app.state.artifact_repository = create_artifact_repository(settings)
        if not settings.api_key:
            # 不阻断启动（health 仍可探活），但 /v1/* 会 fail closed。
            logger.error(
                "REASONER_API_KEY 未配置：/v1/* 将返回 503，拒绝服务"
            )
        logger.info(
            "reasoner-api 启动: repo=%s storage=%s engines=%s",
            settings.job_repo,
            settings.storage_backend,
            app.state.registry.names(),
        )
        yield

    app = FastAPI(
        title="jonex-reasoner",
        version=__version__,
        lifespan=lifespan,
    )
    # 立即挂上（不依赖 lifespan）：测试用 ASGITransport 不会触发 lifespan。
    app.state.settings = settings
    app.state.repository = repository
    app.state.store = store
    app.state.registry = registry
    app.state.artifact_repository = artifact_repository
    install_locale_middleware(app)
    register_exception_handlers(app)
    app.include_router(health_router)
    app.include_router(v1_router)
    return app


app = create_app()


__all__ = ["create_app"]
