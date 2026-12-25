"""开放 API 接口权限目录服务。

目录唯一事实源在 ``jonex_core.common.open_api_permissions``：本服务只按
locale 本地化展示名、按分类分组并按 ``RUNTIME_ACTION_PERMISSIONS`` 反向推导
每个权限项关联的运行时动作，不在此层增删任何权限码或分类。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional

from capabilities.business_domain.dtos.open_api_permission_catalog_dto import (
    OpenApiPermissionCatalogCategory,
    OpenApiPermissionCatalogItem,
    OpenApiPermissionCatalogResponse,
)
from capabilities.business_domain.services.open_api_docs_service import resolve_doc_locale
from jonex_core.common.open_api_contract import RUNTIME_ACTION_SPECS
from jonex_core.common.open_api_permissions import (
    CATEGORIES,
    CATEGORY_DISPLAY_NAMES,
    PERMISSIONS,
    PERMISSION_DISPLAY_NAMES,
    RESOURCE_SCOPE_ORDER,
    RUNTIME_ACTION_PERMISSIONS,
)

#: 资源范围 → 固定输出顺序下标；未登记值排到末尾兜底。
_SCOPE_ORDER_INDEX: Mapping[str, int] = {
    scope: index for index, scope in enumerate(RESOURCE_SCOPE_ORDER)
}


def _bilingual_copy(names: Mapping[str, str]) -> Dict[str, str]:
    """把只读双语文案转为普通 dict，保证响应 JSON 友好。"""
    return {"zh-CN": names.get("zh-CN", ""), "en-US": names.get("en-US", "")}


def _current_name(names: Dict[str, str], locale: str) -> str:
    return names.get(locale) or names.get("zh-CN", "")


class OpenApiPermissionCatalogService:
    """组装接口权限目录（无状态、无写副作用）。"""

    def build_catalog(self, *, locale: Optional[str] = None) -> Dict[str, Any]:
        """返回当前语言下的 6 类 26 项权限目录（JSON 可序列化）。"""
        resolved_locale = resolve_doc_locale(locale)

        actions_by_permission: Dict[str, List[str]] = {}
        for action, permission_code in RUNTIME_ACTION_PERMISSIONS.items():
            if permission_code is not None:
                actions_by_permission.setdefault(permission_code, []).append(action)
            spec = RUNTIME_ACTION_SPECS[action]
            for _operation, operation_code in spec.operation_permission_codes:
                bucket = actions_by_permission.setdefault(operation_code, [])
                if action not in bucket:
                    bucket.append(action)

        items_by_category: Dict[str, List[OpenApiPermissionCatalogItem]] = {}
        for permission in PERMISSIONS:
            names = _bilingual_copy(PERMISSION_DISPLAY_NAMES[permission.code])
            actions = list(actions_by_permission.get(permission.code, []))
            resource_scopes = sorted(
                permission.resource_scopes,
                key=lambda scope: _SCOPE_ORDER_INDEX.get(
                    scope, len(RESOURCE_SCOPE_ORDER)
                ),
            )
            items_by_category.setdefault(permission.category_code, []).append(
                OpenApiPermissionCatalogItem(
                    code=permission.code,
                    name=_current_name(names, resolved_locale),
                    names=names,
                    name_key=permission.name_key,
                    category_code=permission.category_code,
                    order=permission.order,
                    actions=list(actions),
                    selectable=True,
                    resource_scopes=resource_scopes,
                    risk_level=permission.risk_level,
                    confirmation_flags=list(permission.confirmation_flags),
                    implemented=permission.implemented,
                    runtime_actions=list(actions),
                    grantable=permission.implemented,
                )
            )

        categories: List[OpenApiPermissionCatalogCategory] = []
        for category in sorted(CATEGORIES, key=lambda item: item.order):
            names = _bilingual_copy(CATEGORY_DISPLAY_NAMES[category.code])
            items = items_by_category.get(category.code, [])
            categories.append(
                OpenApiPermissionCatalogCategory(
                    code=category.code,
                    name=_current_name(names, resolved_locale),
                    names=names,
                    order=category.order,
                    count=len(items),
                    items=items,
                )
            )

        payload = OpenApiPermissionCatalogResponse(
            total=len(PERMISSIONS),
            locale=resolved_locale,
            categories=categories,
        )
        return payload.dict()


__all__ = ["OpenApiPermissionCatalogService"]
