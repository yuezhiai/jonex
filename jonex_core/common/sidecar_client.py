"""Backpressure for internal Sidecar calls rejected before dispatch.

Only HTTP 429 is retried: transport failures and other HTTP errors can occur
after a write, so blindly replaying those requests is unsafe.

请求级超时预算（``jonex_core/common/timeout_budget.py``）在这里逐次生效：
每次尝试前重算剩余预算，重试间隔与退避 sleep 都会被扣掉；剩余不足一次往返
时直接按超时失败，而不是发出一个注定 1ms 失败的下游请求。
"""
import asyncio
import time

from jonex_core.common.exceptions import CapabilityTimeoutError, RateLimitExceededError
from jonex_core.common.timeout_budget import MIN_ATTEMPT_MS, http_timeout, prepare_attempt

_cooldowns: dict[tuple[int, str], float] = {}


async def post_sidecar(
    client,
    body: dict,
    tenant_id: str,
    headers: dict | None = None,
    timeout_cap: float | None = None,
):
    """POST Sidecar ``/invoke``。

    ``timeout_cap``：本次调用的单跳上限（秒）。实际超时取
    ``min(timeout_cap, 剩余预算 - 预留)``；不传且无预算时沿用 client 自己的默认值。
    """
    key = (id(asyncio.get_running_loop()), tenant_id)
    send_headers = {**(headers or {}), "X-Tenant-ID": tenant_id}
    request_body = {"json": body, "headers": send_headers}
    for attempt in range(4):
        delay = _cooldowns.get(key, 0) - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)

        # 每次尝试前重算：前几轮的退避与在途时间都已消耗预算。
        attempt_timeout, remaining_ms = prepare_attempt(timeout_cap, send_headers)
        if remaining_ms is not None and remaining_ms <= MIN_ATTEMPT_MS:
            raise CapabilityTimeoutError(
                message="请求预算已耗尽，停止重试",
                details={"budget_remaining_ms": remaining_ms},
            )
        request_kwargs = dict(request_body)
        if attempt_timeout is not None:
            request_kwargs["timeout"] = http_timeout(attempt_timeout)

        response = await client.post("/invoke", **request_kwargs)
        if response.status_code != 429:
            response.raise_for_status()
            return response
        try:
            delay = min(60.0, max(1.0, float(response.headers.get("Retry-After", "1"))))
        except (ValueError, TypeError):
            delay = 1.0
        if attempt == 3:
            raise RateLimitExceededError(
                message="内部调用仍被限流，请稍后重试",
                details={"retry_after_seconds": delay})
        _cooldowns[key] = max(_cooldowns.get(key, 0), time.monotonic() + delay)
