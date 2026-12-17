"""reasoner 路由组合（Composite Router）。

每个资源一个模块，对外只暴露两个聚合路由：

- `health_router`：`/health`、`/ready`，免鉴权；
- `v1_router`：`/v1/**`，统一 `X-API-Key` 鉴权。

`api/routes.py` 保留为门面（facade），`app.py` 与测试照旧从那里导入。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from ..deps import require_api_key
from . import abox, compile_job, explain, health, jobs, tbox

health_router = APIRouter()
health_router.include_router(health.router)

v1_router = APIRouter(prefix="/v1", dependencies=[Depends(require_api_key)])
for module in (tbox, compile_job, explain, abox, jobs):
    v1_router.include_router(module.router)


__all__ = ["health_router", "v1_router"]
