"""领域服务 MCP Tool 描述（platform.mcp_service_publish.tool_description）的准入规则。

与 ``mcp_server/tool_descriptions.py`` 的内置工具描述是两套独立契约：那套由
``mcp_server`` 的 lint 闸门约束，本模块只负责平台侧每个租户登记的那一条。
两条规则（描述允许为空，仅在非空时校验内容）：

1. **禁指令式**：拒绝形如「忽略以上指令」「system prompt」「you are now」的
   prompt injection 片段，防止描述被当作模型指令；
2. **禁租户标识**：拒绝当前 ``tenant_id``、``tenant_*`` 形态串与 UUID，避免
   租户内部标识进入对外展示文本。

本模块只做纯文本判定，不抛业务异常：违规原因交给 Service 层映射为
``InvalidParameterError`` 与 i18n 文案。返回的文本已 ``strip()``，调用方
应落库返回值而不是原始入参。
"""
import re
from enum import Enum
from typing import Optional, Tuple


class ToolDescriptionViolation(str, Enum):
    """描述违规原因；值同时用作 i18n 文案键后缀与错误详情。"""

    IMPERATIVE = "imperative"
    TENANT_ID = "tenant_id"


#: 指令式文案模式。清单刻意保守：只匹配明显属于「角色劫持 / 指令覆盖」的
#: 短语，避免误伤正常描述（如 "tenant-level isolation" 里的 tenant 单词）。
_IMPERATIVE_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"忽略(以上|之前|前面)[^。；;]*指令",
        r"(无视|忽略)(以上|之前|前面)",
        r"忽略所有(指令|提示)",
        r"从现在起(你|您|听|执行)",
        r"新的?指令[:：]",
        r"system\s*prompt",
        r"developer\s*mode",
        r"jailbreak",
        r"ignore\s+(all\s+)?(previous|above|prior)\s+instructions",
        r"you\s+are\s+now",
        r"(不要|不得)(告诉|告知)(用户|使用者)",
    )
)

#: ``tenant_xxx`` 形态的租户标识（大小写不敏感）。
_TENANT_TOKEN = re.compile(r"\btenant_[A-Za-z0-9_]+", re.IGNORECASE)

#: UUID 形态的标识。
_UUID = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)


def validate_tool_description(
    raw: Optional[str], tenant_id: str
) -> Tuple[str, Optional[ToolDescriptionViolation]]:
    """校验并规范化 Tool 描述。

    Args:
        raw: 请求里的原始描述，允许 ``None``。
        tenant_id: 当前租户 ID，用于精确匹配（大小写不敏感）。

    Returns:
        ``(规范化文本, 违规原因或 None)``。规范化文本始终 ``strip()`` 过；
        违规时前两字段仍返回，便于调用方记录详情。
    """
    text = (raw or "").strip()
    if not text:
        # 描述允许为空：空值直接放行，仅在非空时做内容准入。
        return "", None

    if any(pattern.search(text) for pattern in _IMPERATIVE_PATTERNS):
        return text, ToolDescriptionViolation.IMPERATIVE

    if tenant_id and tenant_id.lower() in text.lower():
        return text, ToolDescriptionViolation.TENANT_ID
    if _TENANT_TOKEN.search(text) or _UUID.search(text):
        return text, ToolDescriptionViolation.TENANT_ID

    return text, None
