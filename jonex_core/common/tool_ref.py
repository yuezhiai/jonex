"""统一工具注册表的共享数据契约（设计 v2.14 §3 / §5.3）。

只放纯数据结构与哈希工具 —— 不放数据库访问，也不依赖任何 capability：
business_domain 与 knowledge_base 都从这里取同一份定义，避免两侧字段漂移。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

PROVIDER_BUSINESS_DOMAIN = "business_domain"
PROVIDER_KNOWLEDGE_BASE = "knowledge_base"
PROVIDERS = (PROVIDER_BUSINESS_DOMAIN, PROVIDER_KNOWLEDGE_BASE)

SCOPE_PLATFORM = "platform"
SCOPE_TENANT = "tenant"
SCOPE_KB = "kb"
SCOPES = (SCOPE_PLATFORM, SCOPE_TENANT, SCOPE_KB)

KIND_SKILL = "skill"
KIND_HTTP = "http"
KIND_ECHO = "echo"
KIND_VISION = "vision"
KIND_OCR = "ocr"
KIND_MODEL = "model"
KIND_CODE = "code"
KINDS = (KIND_SKILL, KIND_HTTP, KIND_ECHO, KIND_VISION, KIND_OCR, KIND_MODEL, KIND_CODE)

RESOLVED_TOOL_VERSION = 1


def canonical_shape_hash(kind: str, capability: dict, input_schema: dict) -> str:
    """非密钥配置投影的 sha256（凭据永不进入哈希）。

    调用前必须把凭据键剔除；本函数只做稳定序列化 + 摘要。
    """
    payload = {
        "kind": kind or KIND_HTTP,
        "capability": {
            k: v for k, v in (capability or {}).items()
            if k not in ("runtime_secret", "secret")
        },
        "input_schema": input_schema or {},
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class UnifiedToolRef:
    """不可变身份（设计 §3）。不含任何运行状态。"""

    provider: str
    tool_id: str
    scope: str
    owner_id: str
    kind: str
    config_shape_hash: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ResolvedTool:
    """解析结果的唯一形状（设计 §5.3）。两个 resolver 都必须返回它。"""

    provider: str
    tool_id: str
    scope: str
    owner_id: str
    kind: str
    tool_name: str
    name: str = ""
    description: str = ""
    runtime_config: dict = field(default_factory=dict)
    capability: dict = field(default_factory=dict)
    input_schema: dict = field(default_factory=dict)
    output_schema: dict = field(default_factory=dict)
    read_only: bool = False
    enabled: bool = True
    config_shape_hash: str = ""
    last_test_at: Optional[str] = None
    last_test_status: str = ""
    last_test_error_code: str = ""
    last_test_duration_ms: Optional[int] = None
    last_test_config_shape_hash: str = ""
    version: int = RESOLVED_TOOL_VERSION

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ResolvedToolBinding:
    """执行计划里工具部分：解析出的工具 + 本次绑定的引用与参数覆盖。"""

    tool: ResolvedTool
    reference_id: Optional[str] = None
    params_override: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "tool": self.tool.to_dict(),
            "reference_id": self.reference_id,
            "params_override": self.params_override or {},
        }


__all__ = [
    "PROVIDER_BUSINESS_DOMAIN", "PROVIDER_KNOWLEDGE_BASE", "PROVIDERS",
    "SCOPE_PLATFORM", "SCOPE_TENANT", "SCOPE_KB", "SCOPES",
    "KIND_SKILL", "KIND_HTTP", "KIND_ECHO", "KIND_VISION", "KIND_OCR", "KIND_MODEL", "KINDS",
    "RESOLVED_TOOL_VERSION", "canonical_shape_hash", "KIND_CODE",
    "UnifiedToolRef", "ResolvedTool", "ResolvedToolBinding",
]
