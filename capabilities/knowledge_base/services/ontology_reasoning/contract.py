"""推理契约常量（与 contracts/reasoning_rules/ 保持一致）。"""
from __future__ import annotations

CONTRACT_VERSION = 1
RULE_GRAMMAR_VERSION = 1

#: 与 `contracts/reasoning_rules/axioms.schema.json` 的 kind 枚举逐字一致。
AXIOM_KINDS = (
    "subClassOf",
    "disjointWith",
    "equivalentClass",
    "subPropertyOf",
    "transitive",
    "symmetric",
    "functional",
    "inverseFunctional",
    "reflexive",
    "irreflexive",
    "asymmetric",
    "propertyChain",
    "datatypeFacet",
)

#: 公理启停只有两态；旧三态枚举在入参与 YAML 边界兼容映射。
AXIOM_STATUS_ACTIVE = "active"
AXIOM_STATUS_INACTIVE = "inactive"
AXIOM_STATUSES = (AXIOM_STATUS_ACTIVE, AXIOM_STATUS_INACTIVE)
#: 旧 Studio 审核态：统一按关闭处理。
LEGACY_INACTIVE_AXIOM_STATUSES = ("proposed", "rejected")

AXIOM_SOURCES = ("manual", "imported", "extracted")
AXIOM_ORIGINS = ("studio", "platform", "imported")


def normalize_axiom_status(value, *, default: str = "active") -> str:
    """把任意状态入参归一为 active/inactive。

    空白取 `default`；旧 proposed/rejected 视作 inactive；其余值原样小写返回，
    由调用方决定是否报非法枚举错误。
    """
    raw = str(value or "").strip().lower()
    if not raw:
        return default
    if raw in LEGACY_INACTIVE_AXIOM_STATUSES:
        return AXIOM_STATUS_INACTIVE
    return raw


def is_valid_axiom_status(value) -> bool:
    return normalize_axiom_status(value) in AXIOM_STATUSES


def contract_payload() -> dict:
    """`GET /ontology/reasoning/contract` 的响应体。"""
    return {
        "contract_version": CONTRACT_VERSION,
        "axiom_kinds": list(AXIOM_KINDS),
        "rule_grammar_version": RULE_GRAMMAR_VERSION,
        "axiom_statuses": list(AXIOM_STATUSES),
    }


__all__ = [
    "AXIOM_KINDS",
    "AXIOM_ORIGINS",
    "AXIOM_SOURCES",
    "AXIOM_STATUSES",
    "AXIOM_STATUS_ACTIVE",
    "AXIOM_STATUS_INACTIVE",
    "CONTRACT_VERSION",
    "LEGACY_INACTIVE_AXIOM_STATUSES",
    "RULE_GRAMMAR_VERSION",
    "contract_payload",
    "is_valid_axiom_status",
    "normalize_axiom_status",
]
