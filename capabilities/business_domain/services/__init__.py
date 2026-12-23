"""
业务领域 — Service 层。
"""
from jonex_core.common.tenant import require_tenant


def _check_tenant(tenant_id: str | None) -> str:
    return require_tenant(tenant_id)


from capabilities.business_domain.services.engine_service import EngineService
from capabilities.business_domain.services.adapter_service import AdapterService
from capabilities.business_domain.services.skill_service import SkillService
from capabilities.business_domain.services.template_service import TemplateService
from capabilities.business_domain.services.template_publish_service import TemplatePublishService
from capabilities.business_domain.services.prompt_template_service import PromptTemplateService
from capabilities.business_domain.services.open_api_docs_service import (
    OpenApiDocsService,
    resolve_doc_locale,
)
from capabilities.business_domain.services.open_api_permission_catalog import (
    OpenApiPermissionCatalogService,
)
from capabilities.business_domain.services.open_api_key_service import OpenApiKeyService
from capabilities.business_domain.services.open_api_introspection import introspect_api_key
from capabilities.business_domain.services.open_api_catalog_access import (
    build_open_api_access_info,
)
from capabilities.business_domain.services.open_api_catalog import OpenApiCatalogService
from capabilities.business_domain.services.open_api_scope import load_operator_scope
from capabilities.business_domain.services.open_api_cache_invalidation import (
    invalidate_open_api_key_cache,
)
from capabilities.business_domain.services.open_api_operation_retention_scheduler import (
    OpenApiOperationRetentionScheduler,
    get_scheduler,
    start_scheduler,
    stop_scheduler,
)

__all__ = [
    "EngineService",
    "AdapterService",
    "SkillService",
    "TemplateService",
    "TemplatePublishService",
    "PromptTemplateService",
    # 开放 API Key
    "OpenApiKeyService",
    "introspect_api_key",
    "OpenApiCatalogService",
    "build_open_api_access_info",
    "OpenApiDocsService",
    "resolve_doc_locale",
    "OpenApiPermissionCatalogService",
    "load_operator_scope",
    "invalidate_open_api_key_cache",
    "OpenApiOperationRetentionScheduler",
    "get_scheduler",
    "start_scheduler",
    "stop_scheduler",
]
