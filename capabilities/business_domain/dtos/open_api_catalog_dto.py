"""开放 API 专用服务目录 DTO。

与 MCP 服务目录分开建模：
- MCP 目录复用 ``McpServiceResponse``，字段面面向 MCP 管理端；
- 开放 API 目录只给「创建 / 编辑 Key」页右侧资源授权区，字段最小化，
  并额外返回 ``spaces``（可授权空间）与 ``kbs`` 成对结构，避免前端按下标
  配名称；
- 接入信息 ``access`` 是开放 API 自有 DTO，不依赖 MCP DTO。
"""
from typing import Any, Optional

try:
    from pydantic.v1 import BaseModel, Field
except ImportError:  # pragma: no cover - pydantic v2 兼容
    from pydantic import BaseModel, Field


class OpenApiCatalogSpace(BaseModel):
    """调用者可授权的领域空间（仅 id 与 name）。"""

    id: str
    name: str


class OpenApiCatalogKb(BaseModel):
    """知识库 ID 与名称的成对结构（权威配对）。"""

    id: str
    name: str


class OpenApiEndpointInfo(BaseModel):
    """开放 API 单个端点的接入信息。

    逐条对应 ``jonex_core.common.open_api_doc_metadata.DOC_ENDPOINTS``：
    ``path`` 已用真实 ``service_id`` 实例化并带 ``/open/v1`` 前缀；任务查询端点
    不含 service_id，保留 ``{operation_id}`` 占位（``operation_id_placeholder``
    为真，``notes`` 中说明取值来源）。文案已按请求语言本地化。
    """

    key: str
    title: Optional[str] = None
    method: str
    path: str
    summary: str = ""
    description: str = ""
    permission_code: Optional[str] = None
    resource_authorization: Optional[dict] = None
    notes: list[str] = Field(default_factory=list)
    operation_id_placeholder: bool = False


class OpenApiAccessInfo(BaseModel):
    """开放 API 自有接入信息（字段结构与既有契约一致）。

    ``endpoint`` / ``method`` / ``auth`` 为检索端点摘要；``endpoints`` 返回
    全部契约登记的运行时端点模板（不按权限裁剪）；``base_url`` 为对外公开 origin
    （未配置且无法推导时为 None，前端回落相对路径）。
    """

    endpoint: str
    method: str = "POST"
    auth: str = "bearer"
    auth_header: Optional[str] = None
    sample_payload: Optional[dict[str, Any]] = None
    endpoints: list[OpenApiEndpointInfo] = Field(default_factory=list)
    base_url: Optional[str] = None


class OpenApiCatalogItem(BaseModel):
    """开放 API 目录中的单个领域服务。"""

    id: str
    name: str
    space_id: str
    space_name: str = ""
    #: 服务本体启用状态（1=启用，0=停用）。
    enabled: int = 1
    #: 服务本体状态（knowledge_base.services.status，active / inactive）。
    service_status: str = "active"
    #: 可授权判据：service_status == 'active' && enabled != 0。
    selectable: bool = False
    #: 关联知识库成对结构（唯一权威来源）。
    kbs: list[OpenApiCatalogKb] = Field(default_factory=list)
    #: 开放 API 自有接入描述。
    access: Optional[OpenApiAccessInfo] = None


class OpenApiCatalogResponse(BaseModel):
    """开放 API 目录响应（按空间自包含）。"""

    space_id: str
    #: 对外公开 origin（未配置且无法推导时为 None，前端回落相对路径）。
    base_url: Optional[str] = None
    #: 调用者可授权的领域空间列表（无空间时为 []）。
    spaces: list[OpenApiCatalogSpace] = Field(default_factory=list)
    items: list[OpenApiCatalogItem]
    total: int
