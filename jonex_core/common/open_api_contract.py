"""开放 API（``/open/v1``）对外路径契约 —— 唯一事实来源。

网关的路由注册与服务详情的「API 接入」描述都从这里取路径，不要再各自写一份
字符串：两处各写一份时，改了路由没人改描述，业务方照着页面调就是 404，而且
没有任何东西会报错。

守卫在 ``tests/unit/test_open_api_contract.py``：拿本模块的路径去比对网关实际
注册的路由，哪边漏改都会红。
"""
from __future__ import annotations

#: 开放运行时统一前缀（网关 include_router 的 prefix 与对外描述共用）。
PREFIX = "/open/v1"

#: 检索（POST）。
SEARCH_PATH = "/services/{service_id}/search"

#: 提交文档（POST）：``multipart/form-data`` 直接上传，或 JSON 确认预签名直传。
SUBMIT_DOCUMENT_PATH = "/services/{service_id}/documents"

#: 申请预签名上传地址（POST，JSON）。调用方拿到 URL 后直传对象存储，
#: 再回到 ``SUBMIT_DOCUMENT_PATH`` 用 ``staging_key`` 确认。
REQUEST_UPLOAD_PATH = "/services/{service_id}/documents/upload-url"

#: 查询任务（GET）。
GET_OPERATION_PATH = "/operations/{operation_id}"

#: 列知识库（GET）。
LIST_KNOWLEDGE_BASES_PATH = "/services/{service_id}/knowledge-bases"

#: 全部运行时路径；守卫测试按它逐条比对，新增端点记得加进来。
ALL_PATHS: tuple[str, ...] = (
    SEARCH_PATH,
    SUBMIT_DOCUMENT_PATH,
    REQUEST_UPLOAD_PATH,
    GET_OPERATION_PATH,
    LIST_KNOWLEDGE_BASES_PATH,
)

#: 认证方式：``Authorization: Bearer yxa_...``（与 MCP 的 ``mcp_`` 前缀区分）。
AUTH_SCHEME = "bearer"
AUTH_HEADER_TEMPLATE = "Authorization: Bearer yxa_..."


def with_prefix(path: str) -> str:
    """把运行时路径拼成完整对外路径。"""
    return f"{PREFIX}{path}"


__all__ = [
    "ALL_PATHS",
    "AUTH_HEADER_TEMPLATE",
    "AUTH_SCHEME",
    "GET_OPERATION_PATH",
    "LIST_KNOWLEDGE_BASES_PATH",
    "PREFIX",
    "REQUEST_UPLOAD_PATH",
    "SEARCH_PATH",
    "SUBMIT_DOCUMENT_PATH",
    "with_prefix",
]
