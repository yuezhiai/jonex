"""Tenant-scoped, short-lived Wiki search sessions shared across workers."""
import re

from .exceptions import ResourceConflictError

SESSION_TTL = 1200
FOLLOWUP_UNAVAILABLE = "query_followup_unavailable"
FOLLOWUP_PUBLICATION_CHANGED = "query_followup_publication_changed"
FOLLOWUP_MESSAGES = {
    FOLLOWUP_UNAVAILABLE: "上一轮检索不可继续，请发起新检索。",
    FOLLOWUP_PUBLICATION_CHANGED: "知识库发布版本已更新，请发起新检索。",
}


class WikiFollowupError(ResourceConflictError):
    """Safe rejection for an explicit request to continue a Wiki search."""

    def __init__(self, reason: str = FOLLOWUP_UNAVAILABLE):
        self.reason = reason
        super().__init__(message=FOLLOWUP_MESSAGES[reason], details={"error_code": reason})


def session_key(tenant_id: str, session_id: str) -> str:
    if not re.fullmatch(r"[a-f0-9]{32}", session_id or ""):
        raise ValueError("Invalid Wiki search session")
    return f"wiki-search:{tenant_id}:{session_id}"
