"""FastAPI 应用装配。"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from jonex_anything.api.routers import chunks, delivery, spans
from jonex_anything.kernel.errors import AppError


async def _app_error_handler(_: Request, exc: AppError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message, "detail": exc.detail}},
    )


# Pydantic 请求体校验失败统一映射成 400（FastAPI 默认 422）——
# 让「字段缺失」与「字段越界」在调用方看来是同一种错误形状。
#
# exc.errors() 必须过一层 jsonable_encoder：DTO 校验器抛 ValueError 时 pydantic 会把
# **异常对象**塞进 error 的 ctx，JSONResponse 里的 json.dumps 序列化不了它 ——
# 那会让一个 400 变成 500（真正兜底的是 field_validator 抛 ValueError 的路径，
# 不要因为 json_invalid 不需要就删掉它）。
async def _request_validation_handler(
    _: Request, exc: RequestValidationError
) -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content={
            "error": {
                "code": "validation_error",
                "message": "请求体校验失败",
                "detail": {"errors": jsonable_encoder(exc.errors())},
            }
        },
    )


def install_error_handlers(app: FastAPI) -> None:
    """把引擎错误处理器装到 app 上（standalone 与 B1 子应用**共用这一处**）。

    ⚠ 必须在**首个请求之前**调用：starlette 0.36 的 `middleware_stack` 在第一次
    `__call__` 时构建并冻结异常处理器表，之后 `add_exception_handler` 静默无效
    （实测：import 期注册 → 401，lifespan 期注册 → 500）。B1 侧因此走
    「子应用 mount」而不是对主 app 事后注册（见适配器 `register_routes`）。
    """
    app.add_exception_handler(AppError, _app_error_handler)
    app.add_exception_handler(RequestValidationError, _request_validation_handler)


def create_app() -> FastAPI:
    app = FastAPI(title="JonexAnything", version="0.1.0")
    install_error_handlers(app)

    @app.get("/health")
    async def health() -> dict:
        return {"status": "healthy", "version": "0.1.0"}

    app.include_router(spans.router)
    app.include_router(chunks.router)
    # 交付面：无前缀 router 在此获得 /delivery 前缀（对外路径 = /delivery/docs…）
    app.include_router(delivery.router, prefix="/delivery")
    return app
