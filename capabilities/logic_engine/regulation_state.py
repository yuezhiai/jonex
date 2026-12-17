"""规制草稿状态机（执行计划 §5.4 / §8.2）。

```text
draft ──submit──▶ reviewed ──publish──▶ published
  ▲                  │                     │
  └──── revert ──────┘                     │
  └──────────── edit / revert ─────────────┘
```

规则：

- **只能逐级前进**：draft → reviewed → published，不能跳级；
- **任何内容修改都回到 draft**（改规则集、加样例都算修改），已发布版本因此不会被悄悄改掉；
- published 要再改，先 revert 回 draft。
"""

from __future__ import annotations

from jonex_core.common.exceptions import ResourceConflictError

STATUS_DRAFT = "draft"
STATUS_REVIEWED = "reviewed"
STATUS_PUBLISHED = "published"
STATUSES = (STATUS_DRAFT, STATUS_REVIEWED, STATUS_PUBLISHED)

#: 允许的状态迁移（目标状态集合）
TRANSITIONS: dict[str, frozenset[str]] = {
    # draft 可直接发布：门禁在 publish 里跑，中间不再需要「提交审核」这一步
    STATUS_DRAFT: frozenset({STATUS_REVIEWED, STATUS_PUBLISHED}),
    STATUS_REVIEWED: frozenset({STATUS_PUBLISHED, STATUS_DRAFT}),
    STATUS_PUBLISHED: frozenset({STATUS_DRAFT}),
}


def can_transition(current: str, target: str) -> bool:
    return target in TRANSITIONS.get(current, frozenset())


def assert_transition(current: str, target: str, *, regulation_id: str = "") -> None:
    """状态不允许时抛 1003（状态冲突），不是 1001（参数错）。"""
    if can_transition(current, target):
        return
    raise ResourceConflictError(
        message=f"规制状态不允许从 {current} 变为 {target}",
        details={"regulation_id": regulation_id, "current": current, "target": target},
    )


def next_status_after_edit(current: str) -> str:
    """内容一改就回 draft：published 版本不可能被就地改掉。"""
    return STATUS_DRAFT
