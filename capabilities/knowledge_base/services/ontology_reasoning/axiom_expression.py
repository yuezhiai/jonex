"""公理表达式的 OWL Manchester 风格单行文本渲染（纯函数）。

表达式不落库：列表 / 详情 / 校验时按 `kind + subject/object/chain/facets`
现算，避免与目标字段不一致。输出用于展示与复制，不承诺可被外部 OWL 工具直接解析。
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Optional

# 13 类公理里「关系特征」到 Manchester 关键字的映射。
_CHARACTERISTIC_NAMES = {
    "transitive": "Transitive",
    "symmetric": "Symmetric",
    "functional": "Functional",
    "inverseFunctional": "InverseFunctional",
    "reflexive": "Reflexive",
    "irreflexive": "Irreflexive",
    "asymmetric": "Asymmetric",
}

# 属性 data_type → XSD 类型。契约六类之外兼容少量常见别名。
_XSD_TYPES = {
    "string": "xsd:string",
    "text": "xsd:string",
    "enum": "xsd:string",
    "number": "xsd:decimal",
    "decimal": "xsd:decimal",
    "float": "xsd:decimal",
    "double": "xsd:decimal",
    "integer": "xsd:integer",
    "int": "xsd:integer",
    "date": "xsd:date",
    "datetime": "xsd:dateTime",
    "boolean": "xsd:boolean",
    "bool": "xsd:boolean",
}

_SAFE_NAME_RE = re.compile(r"^[\w-]+$", re.UNICODE)

# Manchester 关键字以及组合运算符 `o`：与保留字撞名时必须加单引号。
_MANCHESTER_KEYWORDS = frozenset({
    "class", "objectproperty", "dataproperty", "subclassof", "equivalentto",
    "disjointwith", "subpropertyof", "characteristics", "range", "transitive",
    "symmetric", "functional", "inversefunctional", "reflexive", "irreflexive",
    "asymmetric", "o", "and", "or", "not", "some", "only", "value", "min",
    "max", "exactly", "that", "self",
})

_NUMERIC_FACETS = frozenset({
    "minInclusive", "maxInclusive", "totalDigits", "fractionDigits",
})
_STRING_FACETS = frozenset({"pattern", "minLength", "maxLength"})


def _get(axiom: Any, key: str, default=None):
    """兼容 dict / ORM 行 / dataclass 形状读取字段。"""
    if isinstance(axiom, Mapping):
        if key == "object" and "object" not in axiom and "object_ref" in axiom:
            return axiom.get("object_ref", default)
        return axiom.get(key, default)
    if key == "object":
        # ORM 列名是 object，属性名避开内建命名为 object_ref。
        if hasattr(axiom, "object_ref"):
            return getattr(axiom, "object_ref")
        return getattr(axiom, "object", default)
    return getattr(axiom, key, default)


def _to_dict(axiom: Any) -> Any:
    if isinstance(axiom, Mapping):
        return axiom
    # 优先走实体自带的 to_dict，避免直接碰 SQLAlchemy 属性名差异。
    to_dict = getattr(axiom, "to_dict", None)
    if callable(to_dict):
        try:
            data = to_dict()
            if isinstance(data, Mapping):
                return data
        except Exception:  # noqa: BLE001 — 渲染降级为直接读属性
            pass
    return axiom


def _escape_single_quoted(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def quote_manchester_name(value: Any) -> str:
    """按需给实体 / 关系编码加单引号并转义 `\\` 与 `'`。"""
    raw = str(value if value is not None else "").strip()
    if not raw:
        return ""
    needs_quote = (
        not _SAFE_NAME_RE.fullmatch(raw)
        or raw.lower() in _MANCHESTER_KEYWORDS
    )
    if not needs_quote:
        return raw
    return f"'{_escape_single_quoted(raw)}'"


def _attribute_label(owner: Any, ref: Any) -> str:
    """属性统一写成单引号包裹的 `'Owner.attr'`，体现 owner 归属。"""
    owner_text = str(owner if owner is not None else "").strip()
    ref_text = str(ref if ref is not None else "").strip()
    label = f"{owner_text}.{ref_text}" if owner_text else ref_text
    return f"'{_escape_single_quoted(label)}'"


def _ref_name(ref: Any) -> str:
    if isinstance(ref, Mapping):
        return str(ref.get("ref") or "").strip()
    return ""


def _ref_kind(ref: Any) -> str:
    if isinstance(ref, Mapping):
        return str(ref.get("kind") or "").strip().lower()
    return ""


def _subject_name(subject: Any) -> str:
    kind = _ref_kind(subject)
    if kind == "attribute":
        owner = subject.get("owner") if isinstance(subject, Mapping) else None
        ref = subject.get("ref") if isinstance(subject, Mapping) else None
        return _attribute_label(owner, ref)
    return quote_manchester_name(_ref_name(subject))


def _object_name(object_ref: Any) -> str:
    kind = _ref_kind(object_ref)
    if kind == "attribute":
        owner = object_ref.get("owner") if isinstance(object_ref, Mapping) else None
        ref = object_ref.get("ref") if isinstance(object_ref, Mapping) else None
        return _attribute_label(owner, ref)
    return quote_manchester_name(_ref_name(object_ref))


def _extract_type(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, Mapping):
        for key in ("type", "data_type", "datatype"):
            raw = value.get(key)
            if raw:
                return str(raw).strip().lower()
        return None
    if isinstance(value, str):
        return value.strip().lower() or None
    return None


def _lookup_attribute_type(
    attribute_types: Optional[Mapping], owner: Any, ref: Any,
) -> Optional[str]:
    """按多种 key 形状查属性类型：支持 `(owner, ref)`、`'Owner.ref'`、嵌套 map。"""
    if not attribute_types:
        return None
    owner_text = str(owner if owner is not None else "").strip()
    ref_text = str(ref if ref is not None else "").strip()
    dotted = f"{owner_text}.{ref_text}"
    target_dotted = dotted.lower()
    target_ref = ref_text.lower()

    candidates: list[Any] = [
        (owner_text, ref_text),
        (owner_text.lower(), ref_text.lower()),
        dotted,
        target_dotted,
    ]
    for candidate in candidates:
        if candidate in attribute_types:
            found = _extract_type(attribute_types[candidate])
            if found:
                return found

    if not isinstance(attribute_types, Mapping):
        return None
    for key, value in attribute_types.items():
        if isinstance(key, tuple) and len(key) == 2:
            left, right = str(key[0]).strip().lower(), str(key[1]).strip().lower()
            if left == owner_text.lower() and right == target_ref:
                found = _extract_type(value)
                if found:
                    return found
        elif isinstance(key, str):
            lowered = key.strip().lower()
            if lowered in {target_dotted, target_ref}:
                found = _extract_type(value)
                if found:
                    return found
            # 嵌套 map：{"Pump": {"rated_power": "number"}}
            sub = value
            if isinstance(sub, Mapping) and lowered == owner_text.lower():
                nested = _lookup_by_single_attr(sub, ref_text)
                if nested:
                    return nested
    return None


def _lookup_by_single_attr(mapping: Mapping, ref_text: str) -> Optional[str]:
    if ref_text in mapping:
        return _extract_type(mapping[ref_text])
    target = ref_text.lower()
    for key, value in mapping.items():
        if isinstance(key, str) and key.strip().lower() == target:
            return _extract_type(value)
    return None


def _infer_attribute_type(facets: Any) -> str:
    """缺少 attribute_types 时按 facet 形状给出合理推断。"""
    kinds = {
        str(item.get("kind") or "").strip()
        for item in (facets or []) if isinstance(item, Mapping)
    }
    if kinds & _NUMERIC_FACETS:
        return "number"
    if kinds & _STRING_FACETS:
        return "string"
    return "string"


def _xsd_type(data_type: Optional[str]) -> str:
    text = str(data_type or "").strip().lower()
    if not text:
        return "xsd:string"
    if text.startswith("xsd:"):
        return text
    return _XSD_TYPES.get(text, "xsd:string")


def _render_facets(facets: Any) -> str:
    parts: list[str] = []
    for item in facets or []:
        if not isinstance(item, Mapping):
            continue
        kind = str(item.get("kind") or "").strip()
        if not kind:
            continue
        value = item.get("value")
        if value is None:
            continue
        if isinstance(value, bool):
            value_text = "true" if value else "false"
        else:
            value_text = str(value)
        parts.append(f"{kind} {value_text}")
    return ", ".join(parts)


def _render_datatype_facet(
    kind: str, subject: Any, facets: Any, attribute_types: Optional[Mapping],
) -> str:
    label = _subject_name(subject)
    owner = subject.get("owner") if isinstance(subject, Mapping) else None
    ref = subject.get("ref") if isinstance(subject, Mapping) else None
    attr_type = _lookup_attribute_type(attribute_types, owner, ref)
    if not attr_type:
        # 旧调用方可能只传属性名作为 key。
        attr_type = _lookup_attribute_type(attribute_types, "", ref)
    if not attr_type:
        attr_type = _infer_attribute_type(facets)
    xsd = _xsd_type(attr_type)
    facet_text = _render_facets(facets)
    range_text = f"{xsd}[{facet_text}]" if facet_text else xsd
    return f"DataProperty: {label} Range: {range_text}"


def render_axiom_expression(
    axiom: Any, attribute_types: Optional[Mapping] = None,
) -> str:
    """渲染 13 类公理的 OWL Manchester 风格单行表达式。

    `attribute_types` 可选，用于把 `datatypeFacet` 的 Range 映射到正确 XSD 类型；
    支持 `{(owner, attr): type}`、`{"Owner.attr": type}` 或
    `{"Owner": {"attr": type}}`，缺省按 facet 形状推断。
    """
    source = _to_dict(axiom)
    kind = str(_get(source, "kind", "") or "").strip()
    subject = _get(source, "subject", {}) or {}
    object_ref = _get(source, "object", None)
    chain = _get(source, "chain", []) or []
    facets = _get(source, "facets", []) or []

    subj = _subject_name(subject)
    obj = _object_name(object_ref) if object_ref is not None else ""

    if kind == "subClassOf":
        return f"Class: {subj} SubClassOf: {obj}"
    if kind == "equivalentClass":
        return f"Class: {subj} EquivalentTo: {obj}"
    if kind == "disjointWith":
        return f"Class: {subj} DisjointWith: {obj}"

    if kind == "subPropertyOf":
        subject_kind = _ref_kind(subject)
        object_kind = _ref_kind(object_ref)
        if subject_kind == "attribute" or object_kind == "attribute":
            return f"DataProperty: {subj} SubPropertyOf: {obj}"
        return f"ObjectProperty: {subj} SubPropertyOf: {obj}"

    if kind in _CHARACTERISTIC_NAMES:
        return (
            f"ObjectProperty: {subj} Characteristics: "
            f"{_CHARACTERISTIC_NAMES[kind]}"
        )

    if kind == "propertyChain":
        chain_parts = [
            quote_manchester_name(_ref_name(item))
            for item in chain if isinstance(item, Mapping)
        ]
        composed = " o ".join(part for part in chain_parts if part != "")
        return f"ObjectProperty: {subj} SubPropertyOf: {composed}"

    if kind == "datatypeFacet":
        return _render_datatype_facet(kind, subject, facets, attribute_types)

    # 未知 kind 的兜底：保留已有信息，避免服务层因脏数据报错。
    if obj:
        return f"Class: {subj} {kind or 'Axiom'}: {obj}"
    return f"{kind or 'Axiom'}: {subj}"


__all__ = [
    "render_axiom_expression",
    "quote_manchester_name",
]
