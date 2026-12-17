"""健康检查（免鉴权）：`/health` 与 `/ready`。"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from ... import __version__
from ..deps import get_registry, get_repository, get_store

router = APIRouter()


@router.get("/health")
async def health(registry=Depends(get_registry)):
    # 暴露已注册引擎：hermit jar 缺失时不能被误当成「默认引擎可用」。
    return {
        "status": "ok",
        "service": "reasoner-api",
        "version": __version__,
        "engines": sorted(registry.names()),
    }


@router.get("/ready")
async def ready(repository=Depends(get_repository), store=Depends(get_store)):
    database_ok = await repository.ping()
    storage_ok = await store.ping()
    ok = database_ok and storage_ok
    return JSONResponse(
        status_code=200 if ok else 503,
        content={
            "ready": ok,
            "database": database_ok,
            "storage": storage_ok,
            "version": __version__,
        },
    )


__all__ = ["router"]
