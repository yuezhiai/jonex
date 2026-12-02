"""
Jonex 平台 - API 路由模块
"""

from .internal import router as internal_router
from .knowledge_base import router as knowledge_base_router
from .knowledge_base import ingest_router as knowledge_base_ingest_router
from .knowledge_base import lineage_ingest_router as knowledge_base_lineage_ingest_router
from .tcadp import router as tcadp_router
from .task_center import router as task_center_router
from .auth import router as auth_router
from .platform import router as platform_router
from .business_domain import ecosystem_router
from .open_api import router as open_api_router

__all__ = [
    "open_api_router",
    "internal_router",
    "knowledge_base_router",
    "knowledge_base_ingest_router",
    "knowledge_base_lineage_ingest_router",
    "tcadp_router",
    "task_center_router",
    "auth_router",
    "platform_router",
    "ecosystem_router",
]
