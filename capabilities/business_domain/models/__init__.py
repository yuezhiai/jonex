"""
业务领域 + 生态管理 — 领域模型（按实体拆分）。
"""
from capabilities.business_domain.models.enums import (
    AdapterStatus,
    AdapterType,
    ModelProviderStatus,
    ModelProviderType,
    SkillCatalogStatus,
    SkillCategory,
    SkillStatus,
    SkillType,
    TemplateStatus,
    TenantSkillStatus,
)
from capabilities.business_domain.models.engine import (
    DataAccessMethod,
    ModelProvider,
    ParserConfig,
)
from capabilities.business_domain.models.adapter import Adapter
from capabilities.business_domain.models.skill import SkillCatalog, TenantSkill
from capabilities.business_domain.models.template import (
    TemplateAttribute,
    TemplateConstraint,
    TemplateDomain,
    TemplateObject,
    TemplateRelation,
    TemplateScenario,
    TemplateScenarioVersion,
    TemplatePublishRequest,
)
from capabilities.business_domain.models.prompt_template import PromptTemplate
from capabilities.business_domain.models.open_api_key import (
    OpenApiKbGrant,
    OpenApiKey,
    OpenApiKeyPermission,
    OpenApiKeyTaskBinding,
    OpenApiOperation,
    OpenApiResourcePermission,
    OpenApiServiceGrant,
)
from capabilities.business_domain.models.open_api_tenant_super_key import (
    OpenApiTenantSuperKey,
    OpenApiTenantSuperKeySecret,
)

__all__ = [
    # 开放 API Key（ecosystem_management schema）
    "OpenApiKey",
    "OpenApiServiceGrant",
    "OpenApiKbGrant",
    "OpenApiKeyPermission",
    "OpenApiResourcePermission",
    "OpenApiOperation",
    "OpenApiKeyTaskBinding",
    "OpenApiTenantSuperKey",
    "OpenApiTenantSuperKeySecret",
    # Enums
    "AdapterStatus", "AdapterType",
    "ModelProviderStatus", "ModelProviderType",
    "SkillCatalogStatus", "SkillCategory", "SkillStatus", "SkillType", "TenantSkillStatus",
    "TemplateStatus",
    # Engine
    "DataAccessMethod", "ModelProvider", "ParserConfig",
    # Adapter
    "Adapter",
    # Skill
    "SkillCatalog", "TenantSkill",
    # Template
    "TemplateAttribute", "TemplateDomain", "TemplateObject",
    "TemplateRelation", "TemplateScenario", "TemplateScenarioVersion",
    "TemplatePublishRequest",
    # Prompt Template
    "PromptTemplate",
    "TemplateAttribute", "TemplateConstraint", "TemplateDomain",
    "TemplateObject", "TemplateRelation", "TemplateScenario",
]
