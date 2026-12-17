"""审查 job 状态机与租约规则（执行计划 §3.2、§9 R7）。

```text
queued ─claim─▶ capturing_inputs ─▶ materializing_evidence ─▶ planning ─▶ running ─▶ succeeded
  ▲                    │                     │                   │            │
  │                    └─────────────────────┴───────────────────┴────────────┤
  │                      阶段抛错 → 回 queued（stage 停在失败点），可原段续跑   │
  └────────────────── attempts 用尽 → failed ◀───────────────────────────────┘
```

三条不变量：

1. 同一 batch 最多一个 active job（DB 侧另有 partial unique index 兜底）；
2. 任何结果写入都必须持有当前 `lease_id` 且状态是四个中间态之一（fencing）；
3. 心跳过期的 job 可被回收重排，但受 `attempts < max_attempts` 限制。

阶段是**状态**而不是只读进度：每一段进入时同时写 `status` 与 `stage`，重试按
`stage` 续跑（已到 planning 就不再调 capture），所以「物化失败 → 重试」不会重新
冻结快照、重新分类或重新选规则版本。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from jonex_core.common.exceptions import ResourceConflictError

STATUS_QUEUED = "queued"
STATUS_CAPTURING_INPUTS = "capturing_inputs"
STATUS_MATERIALIZING_EVIDENCE = "materializing_evidence"
STATUS_PLANNING = "planning"
STATUS_RUNNING = "running"
STATUS_ENRICHING_ONTOLOGY = "enriching_ontology"
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"

#: 执行阶段，按固定顺序推进；重试从「最后进入过的那一段」起跑
STAGE_ORDER: tuple[str, ...] = (
    STATUS_CAPTURING_INPUTS,
    STATUS_MATERIALIZING_EVIDENCE,
    STATUS_PLANNING,
    STATUS_RUNNING,
    STATUS_ENRICHING_ONTOLOGY,
)

ACTIVE_STATUSES = frozenset({STATUS_QUEUED, *STAGE_ORDER})
TERMINAL_STATUSES = frozenset({STATUS_SUCCEEDED, STATUS_FAILED})

#: worker 可以写结果的中间状态
FENCED_STATUSES = frozenset(STAGE_ORDER)

TRANSITIONS: dict[str, frozenset[str]] = {
    # 重试可以直接从失败的那一段起跑，所以 queued 能进任意阶段
    STATUS_QUEUED: frozenset(STAGE_ORDER),
    STATUS_CAPTURING_INPUTS: frozenset({STATUS_MATERIALIZING_EVIDENCE, STATUS_QUEUED, STATUS_FAILED}),
    STATUS_MATERIALIZING_EVIDENCE: frozenset({STATUS_PLANNING, STATUS_QUEUED, STATUS_FAILED}),
    STATUS_PLANNING: frozenset({STATUS_RUNNING, STATUS_QUEUED, STATUS_FAILED}),
    STATUS_RUNNING: frozenset({STATUS_ENRICHING_ONTOLOGY, STATUS_FAILED, STATUS_QUEUED}),
    STATUS_ENRICHING_ONTOLOGY: frozenset({STATUS_SUCCEEDED, STATUS_FAILED, STATUS_QUEUED}),
    STATUS_SUCCEEDED: frozenset({STATUS_QUEUED}),
    STATUS_FAILED: frozenset({STATUS_QUEUED}),
}

DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_LEASE_TTL_SECONDS = 120


def is_active(status: str) -> bool:
    return status in ACTIVE_STATUSES


def can_transition(current: str, target: str) -> bool:
    return target in TRANSITIONS.get(current, frozenset())


def assert_transition(current: str, target: str, *, job_id: str = "") -> None:
    if can_transition(current, target):
        return
    raise ResourceConflictError(
        message=f"job 状态不允许从 {current} 变为 {target}",
        details={"job_id": job_id, "current": current, "target": target},
    )


def stage_rank(status: str) -> int:
    """阶段在流水线上的位置；非阶段状态返回 -1。"""
    try:
        return STAGE_ORDER.index(status)
    except ValueError:
        return -1


def resume_stage(last_stage: str) -> str:
    """重试的起跑段：最后进入过哪一段就从哪一段重来（没记录就从捕获开始）。

    `stage` 记的是「最后进入过的那一段」，所以停在 planning 的 job 重试时不会再
    调 capture —— 快照、输入副本、分类与计划行都已经冻结，重来一遍就是两套口径。
    """
    stage = str(last_stage or "").strip()
    return stage if stage in STAGE_ORDER else STATUS_CAPTURING_INPUTS


def is_lease_stale(
    heartbeat_at: Optional[datetime], now: datetime, ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
) -> bool:
    if heartbeat_at is None:
        return True
    return heartbeat_at + timedelta(seconds=ttl_seconds) < now


def should_retry(attempts: int, max_attempts: int = DEFAULT_MAX_ATTEMPTS) -> bool:
    return attempts < max_attempts


def next_status_after_finish(requested_generation: int, processed_generation: int) -> str:
    """还有没跑完的 generation 就回 queued，否则成功收尾。"""
    return STATUS_QUEUED if requested_generation > processed_generation else STATUS_SUCCEEDED


def assert_fence(
    *, job_status: str, job_lease: Optional[str], presented_lease: str, job_id: str = "",
) -> None:
    """写结果前校验：状态可写 + lease 匹配。失去 lease 的 worker 不得发布任何结论。"""
    if job_status not in FENCED_STATUSES:
        raise ResourceConflictError(
            message=f"job 当前状态 {job_status} 不接受结果写入",
            details={"job_id": job_id, "status": job_status},
        )
    if not presented_lease or presented_lease != job_lease:
        raise ResourceConflictError(
            message="lease 不匹配，可能已被回收",
            details={"job_id": job_id, "presented": presented_lease, "current": job_lease},
        )
