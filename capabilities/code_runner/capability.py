"""Code Runner 代码沙箱能力（business.code_runner.v1）。

工具 kind=code 的执行方：只跑用户写的纯数据变换脚本（无网络、无凭据）。
"""
from __future__ import annotations

from jonex_core.capability import BaseCapability
from jonex_core.capability.models import (
    CapabilityMetadata,
    CapabilityRequest,
    CapabilityResponse,
    CapabilityType,
)
from jonex_core.common.exceptions import InvalidParameterError

from . import sandbox


class CodeRunnerCapability(BaseCapability):
    """工具 kind=code 的沙箱执行能力：run_code(language, source, arguments, timeout_ms)。"""

    def _build_metadata(self) -> CapabilityMetadata:
        return CapabilityMetadata(
            capability_id="code_runner",
            capability_name="Code Runner 代码沙箱",
            capability_type=CapabilityType.BUSINESS,
            version="v1",
            description="执行工具 kind=code 的用户脚本（数据变换；沙箱容器隔离，无网络、无凭据）",
            tags=["code", "sandbox"],
        )

    async def validate_input(self, request: CapabilityRequest) -> bool:
        payload = request.payload
        if not isinstance(payload, dict):
            return False
        action = payload.get("action")
        return isinstance(action, str) and bool(action.strip())

    async def execute(self, request: CapabilityRequest) -> CapabilityResponse:
        payload = request.payload or {}
        action = payload.get("action")
        data = payload.get("data") or {}
        if not isinstance(data, dict):
            data = {}
        if action == "ping":
            return CapabilityResponse.ok(request.request_id, {"pong": True})
        if action == "run_code":
            source = data.get("source")
            if not isinstance(source, str):
                raise InvalidParameterError(message="source 必须是字符串", details={"reason": "invalid_code"})
            result = await sandbox.run_script(
                str(data.get("language") or "python"),
                source,
                data.get("arguments") if isinstance(data.get("arguments"), dict) else {},
                data.get("timeout_ms"),
            )
            return CapabilityResponse.ok(request.request_id, result)
        return CapabilityResponse.error(request.request_id, 400, f"不支持的操作: {action}")
