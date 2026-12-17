"""逻辑审查 API 路由（薄 REST 适配层）。

对外前缀 `/api/v1/logic-engine`，能力 ID `business.logic_engine.v1`。
只做「HTTP → Sidecar /invoke」的转发：不拼业务数据、不补租户、不判断权限。
租户来自 Authorization 解析结果，请求体从不接收 `tenant_id`。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request

from api_gateway.deps import require_auth_header
from api_gateway.routes.knowledge_base import _invoke_sidecar_capability
from jonex_core.common import success_response
from jonex_core.common.exceptions import InvalidParameterError

router = APIRouter()

LOGIC_CAPABILITY_ID = "business.logic_engine.v1"

#: 需要长时间预算的 action（抽取会调 LLM；执行会读对象存储）
_LONG_RUNNING = {
    "extract_logic_regulation_draft": 240.0,
    "execute_logic_review_job": 240.0,
    "capture_logic_review_snapshot": 120.0,
}


@router.post("/{action}")
async def invoke_logic_action(
    action: str,
    request: Request,
    _authorization: str = Depends(require_auth_header),
):
    """把 `{action, data}` 转发给 logic_engine 能力。

    请求体就是 `data`；action 走路径，避免 body 里再套一层。
    """
    try:
        body: Any = await request.json()
    except Exception:
        body = {}
    if body is None:
        body = {}
    if not isinstance(body, dict):
        raise InvalidParameterError(message="请求体必须是对象")

    result = await _invoke_sidecar_capability(
        request,
        action,
        body,
        capability_id=LOGIC_CAPABILITY_ID,
        timeout=_LONG_RUNNING.get(action),
    )
    return success_response(data=result)


__all__ = ["router"]
