"""作业状态与记录。

状态机：

```text
queued --claim--> running --success--> succeeded
   ^                  |
   +---retryable------+--non-retryable--> failed
queued / running --cancel--> cancelled
```

`cancelled` 是终态：迟到的成功/失败回写只允许**不改动**它。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Optional

JOB_KIND_VALIDATE = "validate"
JOB_KIND_COMPILE = "compile"
JOB_KINDS = frozenset({JOB_KIND_VALIDATE, JOB_KIND_COMPILE})

JOB_QUEUED = "queued"
JOB_RUNNING = "running"
JOB_SUCCEEDED = "succeeded"
JOB_FAILED = "failed"
JOB_CANCELLED = "cancelled"
JOB_STATUSES = frozenset({
    JOB_QUEUED, JOB_RUNNING, JOB_SUCCEEDED, JOB_FAILED, JOB_CANCELLED,
})

TERMINAL_STATUSES = frozenset({JOB_SUCCEEDED, JOB_FAILED, JOB_CANCELLED})

#: 命中幂等的状态：还在跑或已经成功，重复提交没必要再跑一遍。
DEDUPE_STATUSES = frozenset({JOB_QUEUED, JOB_RUNNING, JOB_SUCCEEDED})


def utcnow() -> datetime:
    """与平台 TimestampMixin 一致：naive UTC。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


@dataclass
class JobRecord:
    id: str
    kind: str
    status: str = JOB_QUEUED
    priority: int = 100
    cache_key: Optional[str] = None
    tbox_hash: Optional[str] = None
    artifact_sha256: Optional[str] = None
    artifact_object_key: Optional[str] = None
    engine: str = "fake"
    engine_version: Optional[str] = None
    guard_version: Optional[str] = None
    contract_version: str = "1.0"
    profile: Optional[str] = None
    request: Dict[str, Any] = field(default_factory=dict)
    result: Optional[Dict[str, Any]] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    attempts: int = 0
    max_attempts: int = 2
    created_at: datetime = field(default_factory=utcnow)
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    heartbeat_at: Optional[datetime] = None

    def elapsed_ms(self) -> Optional[int]:
        if self.started_at is None or self.finished_at is None:
            return None
        return int((self.finished_at - self.started_at).total_seconds() * 1000)

    def to_dict(self) -> Dict[str, Any]:
        def iso(value):
            return value.isoformat() if value else None

        return {
            "id": self.id,
            "kind": self.kind,
            "status": self.status,
            "priority": self.priority,
            "cache_key": self.cache_key,
            "tbox_hash": self.tbox_hash,
            "artifact_sha256": self.artifact_sha256,
            "artifact_object_key": self.artifact_object_key,
            "engine": self.engine,
            "engine_version": self.engine_version,
            "guard_version": self.guard_version,
            "contract_version": self.contract_version,
            "profile": self.profile,
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "created_at": iso(self.created_at),
            "started_at": iso(self.started_at),
            "finished_at": iso(self.finished_at),
            "elapsed_ms": self.elapsed_ms(),
            "result": self.result,
            "error_code": self.error_code,
            "error_message": self.error_message,
        }


__all__ = [
    "DEDUPE_STATUSES",
    "JOB_CANCELLED",
    "JOB_FAILED",
    "JOB_KINDS",
    "JOB_KIND_COMPILE",
    "JOB_KIND_VALIDATE",
    "JOB_QUEUED",
    "JOB_RUNNING",
    "JOB_STATUSES",
    "JOB_SUCCEEDED",
    "JobRecord",
    "TERMINAL_STATUSES",
    "utcnow",
]
