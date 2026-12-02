#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""请求级超时预算（deadline budget）。

## 要解决的问题

Gateway / Sidecar / 知识库 / atomic-rag 各自读一个固定超时，外层等待可能短于内层
最坏耗时，最先断的往往是最内一跳。纯调数值解决不了：换一个环境改一个 env 就重新
倒挂，文档也随漂移。

## 做法

入口只算一次总预算，写进请求头 ``X-Request-Budget-Ms``（**剩余毫秒**，不用绝对
时间戳——跨机时钟对不齐）。每一跳执行前取 ``budget_timeout(自己的上限)``，转发时用
``transmit_budget_header()`` 扣掉本跳已耗时。于是「外层 ≥ 内层」由构造保证，重试也
自然受剩余预算约束。

没有预算头时，所有函数退化为各层原来的固定超时 —— 可以安全灰度、随时回滚。

## 约定

- 预算约束的是「多久没结果」，不约束流式响应的总时长（流式看首字节）。
- 头只在内部链路（Gateway → Sidecar → 能力服务）可信：网关不转发客户端的同名头，
  每跳都用自己的值覆盖它。
- ``TIMEOUT_BUDGET_ENABLED=false`` 是总开关，关掉后各层中间件都不再建立预算上下文。
- 后台任务必须用 :func:`spawn_detached` 派生：它比请求活得久，不能继承请求预算。
"""

import os
import time
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any, Coroutine, Optional

BUDGET_HEADER = "X-Request-Budget-Ms"

# 异常值护栏：超过 24h 的预算视为脏数据，按上限截断。
_MAX_BUDGET_MS = 24 * 60 * 60 * 1000
# httpx 的 timeout=0 表示「不超时」，所以下限必须是正数。
_MIN_TIMEOUT_SECONDS = 0.001
# 最低可尝试预算：剩余不足它就连一次往返都等不到，发出去只会在下游留下
# 一条「约 1ms 超时」的假失败。各层重试循环统一用这个判据。
MIN_ATTEMPT_MS = 1000


@dataclass(frozen=True)
class _Budget:
    """`remaining_ms` 是请求进入本进程时的剩余量，`started_at` 用于扣掉本进程已耗时。"""

    remaining_ms: int
    started_at: float


_budget_ctx: ContextVar[Optional[_Budget]] = ContextVar(
    "jonex_timeout_budget", default=None
)


class BudgetContext:
    """基于 contextvars 的异步安全预算上下文，与 LocaleContext / TenantContext 同构。"""

    @classmethod
    def set(cls, remaining_ms: Optional[int]) -> Token:
        if remaining_ms is None:
            return _budget_ctx.set(None)
        return _budget_ctx.set(_Budget(max(0, int(remaining_ms)), time.perf_counter()))

    @classmethod
    def get(cls) -> Optional[_Budget]:
        return _budget_ctx.get()

    @classmethod
    def reset(cls, token: Token) -> None:
        _budget_ctx.reset(token)

    @classmethod
    def remaining_ms(cls) -> Optional[int]:
        """当前剩余预算（已扣掉进入本进程后的耗时）；无预算返回 None。"""
        budget = _budget_ctx.get()
        if budget is None:
            return None
        elapsed_ms = (time.perf_counter() - budget.started_at) * 1000
        return max(0, int(budget.remaining_ms - elapsed_ms))


def budget_enabled() -> bool:
    """预算下发的总开关。关掉后网关不发布，全链路退回各层固定超时。"""
    return os.getenv("TIMEOUT_BUDGET_ENABLED", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def parse_budget_ms(raw: object) -> Optional[int]:
    """解析请求头里的剩余毫秒。非法/缺失返回 None（= 走各层固定超时）。"""
    if raw is None:
        return None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return max(0, min(value, _MAX_BUDGET_MS))


def budget_timeout_from(
    remaining_ms: Optional[int], cap_seconds: Optional[float], reserve_ms: int = 0
) -> Optional[float]:
    """用显式剩余量算超时（流式场景在中间件 reset 前已急切捕获预算时用）。"""
    if remaining_ms is None:
        return cap_seconds

    available = max(0, remaining_ms - max(0, reserve_ms)) / 1000.0
    if cap_seconds is None:
        return max(_MIN_TIMEOUT_SECONDS, available)
    return max(_MIN_TIMEOUT_SECONDS, min(float(cap_seconds), available))


def budget_timeout(
    cap_seconds: Optional[float], reserve_ms: int = 0
) -> Optional[float]:
    """取本跳的实际超时。

    - 无预算：原样返回 ``cap_seconds``（保持旧行为）。
    - 有预算：``min(cap, 剩余 - 预留)``；剩余已耗尽时返回一个极小值，让调用尽快失败，
      而不是继续等满自己的上限。

    ``cap_seconds=None`` 表示本跳没有上限，此时直接用剩余预算。
    """
    return budget_timeout_from(BudgetContext.remaining_ms(), cap_seconds, reserve_ms)


def forward_budget_ms(reserve_ms: int = 0) -> Optional[int]:
    """转发给下游的剩余预算；无预算返回 None。"""
    remaining_ms = BudgetContext.remaining_ms()
    if remaining_ms is None:
        return None
    return max(0, remaining_ms - max(0, reserve_ms))


def transmit_budget_header(headers: dict, reserve_ms: int = 0) -> None:
    """把当前剩余预算写进下游转发的 headers（网关/代理用）。

    调用方必须已挂载 ``install_budget_middleware``，否则无预算可用。

    注意：这里下发的是**剩余预算**，不是本跳准备等待的时间。若本跳设了比剩余
    更小的上限（``cap``），应改用 :func:`prepare_attempt` —— 否则下游会按更大的
    剩余预算安排工作，外层却先断，倒挂又回来了。
    """
    remaining_ms = forward_budget_ms(reserve_ms)
    if remaining_ms is not None:
        headers[BUDGET_HEADER] = str(remaining_ms)


def prepare_attempt(
    cap_seconds: Optional[float] = None,
    headers: Optional[dict] = None,
    *,
    reserve_ms: int = MIN_ATTEMPT_MS,
) -> tuple[Optional[float], Optional[int]]:
    """重试循环里**每次尝试前**调用一次：算本跳超时，并把预算头写进 ``headers``。

    返回 ``(timeout_seconds, remaining_ms)``：

    * ``timeout_seconds``：应传给 httpx 的秒数，已取 ``min(cap, 剩余 - 预留)``；
      无预算时等于 ``cap``，两者都没有时为 ``None``（交给客户端默认值）。
    * ``remaining_ms``：本进程此刻的剩余预算；为 ``None`` 表示没有预算上下文。
      调用方应在 ``remaining_ms <= MIN_ATTEMPT_MS`` 时直接判超时，**不要发请求**。

    下发的头取本跳实际使用的超时（``min(cap, 剩余)``）而不是剩余预算：本跳只
    打算等这么久，下游就不该按更大的剩余量安排工作。这样「外层 ≥ 内层」在
    每一跳都成立，而不是只在入口成立一次。
    """
    remaining_ms = BudgetContext.remaining_ms() if budget_enabled() else None
    timeout_seconds = budget_timeout_from(remaining_ms, cap_seconds, reserve_ms)
    if headers is not None and remaining_ms is not None and timeout_seconds is not None:
        headers[BUDGET_HEADER] = str(max(1, int(timeout_seconds * 1000)))
    return timeout_seconds, remaining_ms


def http_timeout(seconds: Optional[float], connect_cap: float = 10.0) -> Any:
    """把秒数包成 ``httpx.Timeout``，并给 connect 封顶。

    直接传 float 会让 **所有阶段**（含建连）都用这个值：预算 600s 时，一次 DNS
    卡顿就会白等 10 分钟。建连/连接池拿满 ``connect_cap`` 秒即可判死。
    ``seconds`` 为 None 时返回 None（交给 httpx 用客户端默认值）。
    """
    if seconds is None:
        return None
    import httpx

    total = max(0.001, float(seconds))
    return httpx.Timeout(total, connect=min(float(connect_cap), total))


def spawn_detached(coro: Coroutine, *, name: Optional[str] = None) -> "asyncio.Task":
    """派生「脱离请求预算」的后台任务。

    背景任务（相似回填、演化执行、落点 run）比请求活得久：请求 200ms 就返回了，
    此时预算已耗尽，而 ``asyncio.create_task`` 会把当前 contextvars **复制**给子
    任务 —— 子任务里每一跳都会拿到约 1ms 超时而必然失败。

    这里复制当前上下文（trace_id / 租户 / locale 保留），只把预算变量置空，再交给
    ``create_task``。**所有请求内派生的长任务都必须走这个函数。**
    """
    import asyncio
    import contextvars

    ctx = contextvars.copy_context()
    ctx.run(_budget_ctx.set, None)
    return asyncio.create_task(coro, name=name, context=ctx)


def install_budget_middleware(
    app,
    *,
    seed_ms: Optional[int] = None,
    trust_header: bool = True,
) -> None:
    """给 FastAPI 应用挂载预算中间件。

    请求进入时建立预算上下文，结束时 reset。同时写入 ``request.state.budget_ms``
    便于路由排查。

    ``trust_header=True``（Sidecar / 能力服务）：认上游下发的 ``X-Request-Budget-Ms``。
    ``trust_header=False``（Gateway）：**忽略客户端同名头**，改用 ``seed_ms`` 播种
    外层上限；每条路由再用自己的超时 ``min()`` 一次，避免客户端伪造大预算。

    ``TIMEOUT_BUDGET_ENABLED=false`` 时不建立任何预算（总开关必须真正能关掉整条链）。

    ⚠️ 与 locale 中间件同一个已知边界：StreamingResponse 的生成器在中间件 reset
    之后才迭代，流式代码必须在返回生成器**之前**先读一次预算（参考 Sidecar 的
    ``_locale`` 急切捕获写法）。
    """

    @app.middleware("http")
    async def _budget_mw(request, call_next):
        if budget_enabled():
            remaining_ms = (
                parse_budget_ms(request.headers.get(BUDGET_HEADER))
                if trust_header
                else seed_ms
            )
        else:
            remaining_ms = None
        token = BudgetContext.set(remaining_ms)
        try:
            request.state.budget_ms = BudgetContext.remaining_ms()
            return await call_next(request)
        finally:
            BudgetContext.reset(token)
