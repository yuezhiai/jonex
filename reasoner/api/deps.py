"""FastAPI 依赖：配置、仓储、存储、引擎、API Key。"""
from __future__ import annotations

import secrets

from fastapi import Header, Request

from jonex_core.common.exceptions import (
    InvalidApiKeyError,
    MissingApiKeyError,
    ServiceUnavailableError,
)

from ..config import ReasonerSettings
from ..db.repository import JobRepository
from ..engines.registry import EngineRegistry
from ..storage import ArtifactStore


async def get_settings(request: Request) -> ReasonerSettings:
    return request.app.state.settings


async def get_repository(request: Request) -> JobRepository:
    return request.app.state.repository


async def get_store(request: Request) -> ArtifactStore:
    return request.app.state.store


async def get_registry(request: Request) -> EngineRegistry:
    return request.app.state.registry


async def get_artifact_repository(request: Request):
    return request.app.state.artifact_repository


async def require_api_key(
    request: Request,
    x_api_key: str = Header(default=None),
) -> None:
    """内网 API Key。

    未配置 key 时 **fail closed**：`/v1/*` 全部 503，健康检查仍可用。
    这样「忘了配 key」不会静默变成公网可写。
    """
    settings: ReasonerSettings = request.app.state.settings
    if not settings.api_key:
        raise ServiceUnavailableError(
            message="reasoner API key 未配置（REASONER_API_KEY），拒绝服务"
        )
    if not x_api_key:
        raise MissingApiKeyError()
    if not secrets.compare_digest(x_api_key, settings.api_key):
        raise InvalidApiKeyError()
