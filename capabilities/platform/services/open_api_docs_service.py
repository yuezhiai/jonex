"""开放 API 接入文档服务。

只读组装：版本、更新时间、locale、对外基址、认证/响应格式、5 条端点元数据
与 16 个对外错误码，全部取自 ``jonex_core.common`` 的单一事实源，不在本层
重复定义路径、错误码或说明文案。

对外基址唯一解析入口是 ``resolve_open_api_base_url``；locale 归一化复用
``localize_doc`` 的回落规则，保证文档内容与 ``locale`` 字段口径一致。
"""
from __future__ import annotations

import copy
from typing import Any, Dict, Optional

from capabilities.platform.dtos.open_api_docs_dto import OpenApiDocsResponse
from jonex_core.common.i18n import get_current_locale
from jonex_core.common.open_api_base_url import resolve_open_api_base_url
from jonex_core.common.open_api_contract import PREFIX, with_prefix
from jonex_core.common.open_api_doc_metadata import (
    DOC_AUTH,
    DOC_ENDPOINTS,
    DOC_RESPONSE_FORMAT,
    DOC_UPDATED_AT,
    DOC_VERSION,
    localize_doc,
)
from jonex_core.common.open_api_errors import ERROR_RESPONSE_SCHEMA, error_catalog

#: 用身份映射探测 localize_doc 归一化后的实际 locale（zh-CN / en-US）。
_LOCALE_PROBE: Dict[str, str] = {"zh-CN": "zh-CN", "en-US": "en-US"}


def resolve_doc_locale(locale: Optional[str] = None) -> str:
    """归一化文档 locale；非法/不支持时按元数据规则回落默认语言。"""
    candidate = locale if locale is not None else get_current_locale()
    return localize_doc(_LOCALE_PROBE, candidate)


class OpenApiDocsService:
    """组装开放 API 接入文档（无状态、无写副作用）。"""

    def get_document(
        self,
        *,
        locale: Optional[str] = None,
        request_base_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        """返回当前语言下的完整接入文档（JSON 可序列化）。

        ``request_base_url`` 为网关透传的当前请求公开基址（请求头
        ``X-Open-Api-Public-Base-Url``），仅作配置缺失时的最低优先级回落。
        """
        resolved_locale = resolve_doc_locale(locale)

        auth = localize_doc(DOC_AUTH, resolved_locale)

        response_format = localize_doc(DOC_RESPONSE_FORMAT, resolved_locale)
        response_format["error_response_schema"] = copy.deepcopy(
            ERROR_RESPONSE_SCHEMA
        )

        endpoints = []
        for endpoint in DOC_ENDPOINTS:
            localized = localize_doc(endpoint, resolved_locale)
            localized["full_path"] = with_prefix(endpoint["path"])
            endpoints.append(localized)

        payload = OpenApiDocsResponse(
            version=DOC_VERSION,
            updated_at=DOC_UPDATED_AT,
            locale=resolved_locale,
            base_url=resolve_open_api_base_url(request_base_url),
            prefix=PREFIX,
            auth=auth,
            response_format=response_format,
            endpoints=endpoints,
            error_codes=error_catalog(resolved_locale),
        )
        return payload.dict()


__all__ = ["OpenApiDocsService", "resolve_doc_locale"]
