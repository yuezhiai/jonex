#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""工具公共层：错误类型/码值、参数校验、KB 选择、失败归一与检索 payload。

只放与具体 handler 无关的纯逻辑。依赖鉴权 / 网关名字（``require_mcp_auth``、
``call_gateway`` 等）的解析与扇出仍留在 tools.py，保持测试打桩接缝不变。
"""

import logging

from mcp.types import CallToolResult, TextContent

from auth import McpAuthContext
from config import settings

logger = logging.getLogger("mcp.tools")


# ── JSON-RPC 错误码常量（per JSON-RPC 2.0 spec + MCP extension） ──
_ERROR_INVALID_PARAMS = -32602  # 参数校验失败（JSON-RPC standard）
_ERROR_INTERNAL = -32000  # 内部服务错误
_ERROR_RATE_LIMITED = -32001  # 限流（自定义 MCP extension）
_ERROR_AUTH = -32002  # 认证/授权失败（401/403 → 禁止管线 fallback）
_ERROR_CONFLICT = (
    -32003
)  # 资源冲突/内容重复（409 + 业务码 1003；同样禁止管线 fallback）
_ERROR_SERVICE_UNAVAILABLE = (
    -32004
)  # 服务不可用：已停用/空间停用/未发布（自定义 MCP extension；不在 -32602/-32000 的检索 fallback 判据内）

# 单次跨库聚合的 KB 数量上限：超过则要求调用方显式收窄范围。
_ONTOLOGY_MAX_FANOUT_KBS = settings.ONTOLOGY_MAX_FANOUT_KBS


class McpToolError(Exception):
    """MCP Tool 执行异常——参数校验、上游服务、限流等非鉴权错误。

    与 McpAuthError 语义严格分离：
      - McpAuthError: 仅鉴权/授权失败（auth 包内部，被中间件捕获返回 401）
      - McpToolError: tool 执行层面的所有非鉴权错误（参数校验、Gateway 故障、限流等）

    code 使用 JSON-RPC error code（MCP 协议标准）。
    data 用于传递结构化错误上下文（如 retry_after 秒数）。
    """

    def __init__(self, code: int, message: str, data: dict | None = None):
        self.code = code
        self.message = message
        self.data = data
        super().__init__(message)


def _mcp_error_result(
    code: int, message: str, data: dict | None = None
) -> CallToolResult:
    """把工具侧错误翻译成带机器可读码值的 ``CallToolResult``。

    为什么不是 JSON-RPC error 对象：MCP 规范里 tool 执行错误本就该走
    ``isError=true``，JSON-RPC error 留给协议层错误。MCP Python SDK 只有一个
    逃生口 —— ``UrlElicitationRequiredError``（-32042）会被 lowlevel server
    re-raise 成 JSON-RPC error，但劫持它语义错误（客户端会误触发 URL
    elicitation 流程），所以不走。

    SDK 的 ``Tool.run`` 会把未捕获异常包成 ``ToolError("Error executing tool
    xxx: ...")`` —— 文本没了码值、还多一层前缀；lowlevel server 随后只把它
    转成 ``CallToolResult(isError=True)``，没有 code 位置。把 tool 返回的
    ``CallToolResult`` 原样透传（``func_metadata.convert_result`` 与 lowlevel
    server 两条路径都认）是唯一不改 SDK 又能带上码值的出口。

    ``structuredContent`` 承载 ``{code, message, data}``，``content`` 保留人类
    可读文本以兼容只读文本的老客户端。``data`` 缺省补 ``{}``，避免客户端读
    不到键；限流场景的 ``retry_after`` 就在 ``data`` 里。

    接收通用参数而不是异常对象，是因为两类异常要共用同一出口：
      - ``McpToolError``：码值自带（-32602 / -32000 / -32001 / -32002 / -32003），
        ``data`` 原样透传（如 ``retry_after``）；
      - ``McpAuthError``：只有 HTTP ``status_code``（401/403），统一映射为契约
        约定的 ``-32002``（「认证 / 授权失败」），原始状态码放
        ``data.status_code`` 供客户端区分「不在授权范围」(401) 与「权限级别
        不够」(403)；不把 HTTP 码当 MCP 码用，避免两套语义混在一起。
    """
    return CallToolResult(
        content=[TextContent(type="text", text=message)],
        structuredContent={"code": code, "message": message, "data": data or {}},
        isError=True,
    )


def _ontology_required_str(value, field: str, max_len: int) -> str:
    """校验必填字符串参数：非空、去首尾空格、长度上限。"""
    if not isinstance(value, str):
        raise McpToolError(code=_ERROR_INVALID_PARAMS, message=f"{field} 必须为字符串")
    value = value.strip()
    if not value:
        raise McpToolError(
            code=_ERROR_INVALID_PARAMS, message=f"{field} 为必填参数，不能为空"
        )
    if len(value) > max_len:
        raise McpToolError(
            code=_ERROR_INVALID_PARAMS,
            message=f"{field} 长度不能超过 {max_len} 字符",
        )
    return value


def _ontology_optional_str(value, field: str, max_len: int) -> str:
    """校验可选字符串参数：允许空串，去首尾空格，长度上限。"""
    if not isinstance(value, str):
        raise McpToolError(code=_ERROR_INVALID_PARAMS, message=f"{field} 必须为字符串")
    value = value.strip()
    if len(value) > max_len:
        raise McpToolError(
            code=_ERROR_INVALID_PARAMS,
            message=f"{field} 长度不能超过 {max_len} 字符",
        )
    return value


def _ontology_int_param(value, field: str, minimum: int, maximum: int) -> int:
    """校验整数参数上下界（MCP 不经 REST 的 le 约束，必须自校验）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise McpToolError(code=_ERROR_INVALID_PARAMS, message=f"{field} 必须为整数")
    if not minimum <= value <= maximum:
        raise McpToolError(
            code=_ERROR_INVALID_PARAMS,
            message=f"{field} 必须在 {minimum}-{maximum} 之间",
        )
    return value


def _normalize_ontology_kb_ids(value) -> list[str]:
    """校验并归一 ``knowledge_base_ids``：list、元素非空字符串、去重保序、≤配置上限。

    ``None`` 表示未提供（返回空列表）；显式 ``[]`` 视为参数错误，避免被
    「都不传 = 查全服务」静默放大成一次全量扇出。
    """
    if value is None:
        return []
    if not isinstance(value, list):
        raise McpToolError(
            code=_ERROR_INVALID_PARAMS, message="knowledge_base_ids 必须为字符串数组"
        )
    ids: list[str] = []
    seen: set[str] = set()
    for raw in value:
        if not isinstance(raw, str):
            raise McpToolError(
                code=_ERROR_INVALID_PARAMS,
                message="knowledge_base_ids 的元素必须为字符串",
            )
        kb_id = raw.strip()
        if not kb_id:
            raise McpToolError(
                code=_ERROR_INVALID_PARAMS,
                message="knowledge_base_ids 不能包含空字符串",
            )
        if len(kb_id) > 128:
            raise McpToolError(
                code=_ERROR_INVALID_PARAMS,
                message="knowledge_base_ids 的单个 ID 长度不能超过 128 字符",
            )
        if kb_id in seen:
            continue
        seen.add(kb_id)
        ids.append(kb_id)
    if not ids:
        raise McpToolError(
            code=_ERROR_INVALID_PARAMS, message="knowledge_base_ids 不能为空列表"
        )
    if len(ids) > _ONTOLOGY_MAX_FANOUT_KBS:
        raise McpToolError(
            code=_ERROR_INVALID_PARAMS,
            message=f"knowledge_base_ids 最多 {_ONTOLOGY_MAX_FANOUT_KBS} 个",
        )
    return ids


def _validate_ontology_kb_selection(
    knowledge_base_id: str,
    knowledge_base_ids,
) -> tuple[str, list[str]]:
    """纯参数校验（先于鉴权）：单值/列表互斥 + 列表归一。

    Returns:
        (single, explicit)：single 为空串表示未提供单值；explicit 为归一后的
        显式列表（未提供时为空列表）。
    """
    explicit = _normalize_ontology_kb_ids(knowledge_base_ids)
    single = (knowledge_base_id or "").strip()
    if single and knowledge_base_ids is not None:
        raise McpToolError(
            code=_ERROR_INVALID_PARAMS,
            message="knowledge_base_id 与 knowledge_base_ids 不能同时提供",
        )
    return single, explicit


def _validate_wiki_kb_selection(
    knowledge_base_id: str,
    knowledge_base_ids,
) -> tuple[str, list[str]]:
    """纯参数校验（先于鉴权）：单值/列表互斥 + 列表归一。

    归一复用本体侧 ``_normalize_ontology_kb_ids``（同一扇出上限变量，
    契约 §4.2 明确复用 ``ONTOLOGY_MAX_FANOUT_KBS``）。
    """
    explicit = _normalize_ontology_kb_ids(knowledge_base_ids)
    single = (knowledge_base_id or "").strip()
    if single and knowledge_base_ids is not None:
        raise McpToolError(
            code=_ERROR_INVALID_PARAMS,
            message="knowledge_base_id 与 knowledge_base_ids 不能同时提供",
        )
    return single, explicit


async def _apply_kb_whitelist(
    auth: McpAuthContext, service_kb_ids: list[str]
) -> list[str]:
    """把 Key 级 KB 白名单（``allowed_kb_ids``）作为**上界**应用到服务库范围。

    语义（统一 Key 重构暂停后重新启用）：

    - 白名单为空 = 不限制，原样返回（存量 Key 行为不变）；
    - 白名单非空 = 返回 ``服务关联库 ∩ 白名单``，顺序沿用服务侧；
    - 交集为空 = 该 Key 对这个服务没有可用库，显式抛 -32002。

    最后一条是必须的：若返回空列表，调用方会按「空 = 全部允许」的旧约定退化，
    等于白名单失效——安全能力不能靠调用方各自判断，必须在这里硬失败。
    """
    if not auth.allowed_kb_ids:
        return list(service_kb_ids)
    allowed = set(auth.allowed_kb_ids)
    effective = [kb_id for kb_id in service_kb_ids if kb_id in allowed]
    if not effective:
        raise McpToolError(
            code=_ERROR_AUTH,
            message="该 Key 未授权此服务的任何知识库",
        )
    return effective


def _raise_if_all_ontology_groups_failed(outcomes: list[dict]) -> None:
    """全部 KB 失败时归一为 -32002 / -32001 / -32000；部分失败不抛。"""
    errors = [o["error"] for o in outcomes if "error" in o]
    if not errors or len(errors) != len(outcomes):
        return
    logger.error("本体浏览全部知识库不可访问: errors=%s", errors)
    if any(err["code"] == _ERROR_AUTH for err in errors):
        raise McpToolError(code=_ERROR_AUTH, message="知识库不可访问")
    if all(err["code"] == _ERROR_RATE_LIMITED for err in errors):
        retry_after = max(
            (o.get("retry_after") or 60 for o in outcomes if "error" in o),
            default=60,
        )
        raise McpToolError(
            code=_ERROR_RATE_LIMITED,
            message=f"Rate limit exceeded. Retry after {retry_after} seconds.",
            data={"retry_after": retry_after},
        )
    # 注意：密级 404 映射来的 -32602 也落到这里 → -32000，绝不归一为参数错误。
    raise McpToolError(code=_ERROR_INTERNAL, message="知识库服务暂不可用")


def _raise_if_all_wiki_groups_failed(outcomes: list[dict]) -> None:
    """全部 KB 失败时归一为 -32002 / -32001 / -32000；部分失败不抛。

    契约 §4.10：任一失败组为鉴权/授权 → -32002；全部为限流 → -32001；
    其余 → -32000；**绝不归一为 -32602**（密级 404 映射来的 -32602 也落到
    -32000）。
    """
    errors = [o["error"] for o in outcomes if "error" in o]
    if not errors or len(errors) != len(outcomes):
        return
    logger.error("Jonex Wiki 浏览全部知识库不可访问: errors=%s", errors)
    if any(err["code"] == _ERROR_AUTH for err in errors):
        raise McpToolError(code=_ERROR_AUTH, message="知识库不可访问")
    if all(err["code"] == _ERROR_RATE_LIMITED for err in errors):
        retry_after = max(
            (o.get("retry_after") or 60 for o in outcomes if "error" in o),
            default=60,
        )
        raise McpToolError(
            code=_ERROR_RATE_LIMITED,
            message=f"Rate limit exceeded. Retry after {retry_after} seconds.",
            data={"retry_after": retry_after},
        )
    raise McpToolError(code=_ERROR_INTERNAL, message="知识库服务暂不可用")


def _degrade_wiki_internal_outcomes(outcomes: list[dict]) -> list[dict]:
    """把上游 -32000（非超时）失败组转成降级组。

    目录/页面工具的数据源是 ``get_wiki_outline``：契约 §4.5 要求上游内部
    错误表现为 ``wiki_degraded=true`` + 空增量，而不是工具错误。超时仍按
    「该组 errors」处理（§4.12）。
    """
    normalized: list[dict] = []
    for outcome in outcomes:
        error = outcome.get("error")
        if (
            isinstance(error, dict)
            and error.get("code") == _ERROR_INTERNAL
            and not outcome.get("timed_out")
        ):
            normalized.append(
                {
                    "knowledge_base_id": outcome["knowledge_base_id"],
                    "degraded": True,
                }
            )
            continue
        normalized.append(outcome)
    return normalized


def _require_service_id(service_id: str) -> str:
    """问数工具的 service_id 必填校验（其余工具同款：去空格后判空）。"""
    sid = (service_id or "").strip()
    if not sid:
        raise McpToolError(
            code=_ERROR_INVALID_PARAMS, message="service_id 为必填参数，不能为空"
        )
    return sid


def _require_str_list(value, name: str) -> list[str]:
    """校验「字符串数组」入参（缺失/None 返回空列表），非法即 -32602。"""
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise McpToolError(
            code=_ERROR_INVALID_PARAMS, message=f"{name} 必须是字符串数组"
        )
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise McpToolError(
                code=_ERROR_INVALID_PARAMS,
                message=f"{name} 的每一项都必须是非空字符串",
            )
        text = item.strip()
        if text not in out:
            out.append(text)
    return out


def _optional_str(value, name: str) -> str:
    """可选的字符串入参：None → ''，非字符串 → -32602。"""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise McpToolError(code=_ERROR_INVALID_PARAMS, message=f"{name} 必须是字符串")
    return value.strip()


def _optional_non_negative_int(value, name: str) -> int:
    """可选的非负整数入参：None → 0，bool/负数/非整数 → -32602。"""
    if value is None:
        return 0
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise McpToolError(code=_ERROR_INVALID_PARAMS, message=f"{name} 必须是非负整数")
    return value


def build_search_payload(
    service_id: str,
    query: str,
    mode: str,
    top_k: int,
    *,
    kb_ids: list[str] | None = None,
    with_reasoning: bool = False,
    strict_mode: bool | None = None,
) -> dict:
    """检索类工具统一 payload（MCP 检索固定不写搜索历史）。"""
    payload = {
        "service_id": service_id,
        "query": query,
        "mode": mode,
        "top_k": top_k,
    }
    if strict_mode is not None:
        payload["strict_mode"] = strict_mode
    payload["with_reasoning"] = with_reasoning
    payload["save_history"] = False
    if kb_ids:
        payload["knowledge_base_ids"] = kb_ids
    return payload


def build_wiki_search_payload(
    service_id: str,
    query: str,
    *,
    kb_ids: list[str] | None = None,
    with_reasoning: bool = False,
    thinking_mode: str,
) -> dict:
    """Jonex Wiki 检索 payload：固定 hybrid/top_k=5，不写 mode/top_k。"""
    payload = {
        "service_id": service_id,
        "query": query,
        "with_reasoning": with_reasoning,
        "thinking_mode": thinking_mode,
        "save_history": False,
    }
    if kb_ids:
        payload["knowledge_base_ids"] = kb_ids
    return payload
