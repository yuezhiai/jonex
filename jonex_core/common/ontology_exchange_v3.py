#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""本体交换包 v3 的唯一解析/规范化/指纹入口（阶段一）。

契约源：``contracts/ontology_exchange/v3.schema.json``。
阶段一只接受 ``profile=release``；``archive`` 容器协议在后续阶段实现，
当前遇到 archive 一律进入 ``blocking_unsupported_sections`` 并拒绝。
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from typing import Any, Dict, List, Optional, Union

import yaml

try:
    from pydantic.v1 import BaseModel, Field, ValidationError, root_validator, validator
except ImportError:  # pragma: no cover
    from pydantic import BaseModel, Field, ValidationError, root_validator, validator  # type: ignore

EXCHANGE_FORMAT = "jonex-ontology-exchange"
EXCHANGE_VERSION = 3
EXCHANGE_PROFILES = ("release", "archive")

ATTR_TYPES = ("string", "text", "number", "integer", "boolean", "date", "datetime", "enum")
ENTRY_STATUSES = ("proposed", "active", "inactive", "deprecated")
AXIOM_STATUSES = ("proposed", "active", "rejected")
AXIOM_KINDS = (
    "subClassOf", "disjointWith", "equivalentClass", "subPropertyOf",
    "transitive", "symmetric", "functional", "inverseFunctional",
    "reflexive", "irreflexive", "asymmetric", "propertyChain", "datatypeFacet",
)
CONSTRAINT_TYPES = (
    "required_attribute", "unique_attribute", "value_range", "relation_cardinality",
)
SEVERITIES = ("error", "warning")
CARDINALITIES = ("one_to_one", "one_to_many", "many_to_one", "many_to_many", "custom")
TARGET_KINDS = ("entity", "attribute", "relation")
SHA256_RE = re.compile(r"^sha256:[a-f0-9]{64}$")

_TOP_KEYS = frozenset({
    "format", "version", "profile", "strict", "binding", "domain",
    "ontology", "validation", "annotations", "classification",
    "data_bindings", "resources", "extensions",
})


class _StrictModel(BaseModel):
    class Config:
        extra = "forbid"


class ExchangeRef(_StrictModel):
    id: str = Field(..., min_length=1)
    iri: Optional[str] = Field(default=None, min_length=1)
    name: Optional[str] = Field(default=None, min_length=1)


class ExchangeTargetRef(_StrictModel):
    kind: str
    id: str = Field(..., min_length=1)
    owner_id: Optional[str] = Field(default=None, min_length=1)

    @validator("kind")
    def _validate_kind(cls, v: str) -> str:
        if v not in TARGET_KINDS:
            raise ValueError(f"kind 必须是 {TARGET_KINDS} 之一")
        return v


class ExchangeAttribute(_StrictModel):
    id: str = Field(..., min_length=1)
    iri: Optional[str] = Field(default=None, min_length=1)
    name: str = Field(..., min_length=1)
    display_name: Optional[str] = None
    description: Optional[str] = None
    type: str
    required: bool = False
    is_primary_key: bool = False
    enum_values: List[str] = Field(default_factory=list)
    extensions: Dict[str, Any] = Field(default_factory=dict)

    @validator("type")
    def _validate_type(cls, v: str) -> str:
        if v not in ATTR_TYPES:
            raise ValueError(f"属性类型不合法: {v}")
        return v


class ExchangeEntity(_StrictModel):
    id: str = Field(..., min_length=1)
    iri: Optional[str] = Field(default=None, min_length=1)
    name: str = Field(..., min_length=1)
    display_name: Optional[str] = None
    description: Optional[str] = None
    aliases: List[str] = Field(default_factory=list)
    status: str = "active"
    module_id: Optional[str] = Field(default=None, min_length=1)
    extraction_skills: Optional[Dict[str, Any]] = None
    attributes: List[ExchangeAttribute] = Field(default_factory=list)
    extensions: Dict[str, Any] = Field(default_factory=dict)

    @validator("status")
    def _validate_status(cls, v: str) -> str:
        if v not in ENTRY_STATUSES:
            raise ValueError(f"状态不合法: {v}")
        return v


class ExchangeRelation(_StrictModel):
    id: str = Field(..., min_length=1)
    iri: Optional[str] = Field(default=None, min_length=1)
    name: str = Field(..., min_length=1)
    display_name: Optional[str] = None
    description: Optional[str] = None
    aliases: List[str] = Field(default_factory=list)
    source_ref: ExchangeRef
    target_ref: ExchangeRef
    source_type_refs: List[ExchangeRef] = Field(default_factory=list)
    target_type_refs: List[ExchangeRef] = Field(default_factory=list)
    inverse_of: Optional[str] = None
    cardinality: str = "custom"
    status: str = "active"
    module_id: Optional[str] = Field(default=None, min_length=1)
    extensions: Dict[str, Any] = Field(default_factory=dict)

    @validator("cardinality")
    def _validate_cardinality(cls, v: str) -> str:
        if v not in CARDINALITIES:
            raise ValueError(f"基数不合法: {v}")
        return v

    @validator("status")
    def _validate_status(cls, v: str) -> str:
        if v not in ENTRY_STATUSES:
            raise ValueError(f"状态不合法: {v}")
        return v


class ExchangeAxiom(_StrictModel):
    id: str = Field(..., min_length=1)
    kind: str
    subject_ref: ExchangeTargetRef
    object_ref: Optional[ExchangeTargetRef] = None
    chain_refs: Optional[List[ExchangeTargetRef]] = None
    facets: Optional[List[Dict[str, Any]]] = None
    status: str = "active"
    source: Optional[str] = None
    description: Optional[str] = None
    extensions: Dict[str, Any] = Field(default_factory=dict)

    @validator("kind")
    def _validate_kind(cls, v: str) -> str:
        if v not in AXIOM_KINDS:
            raise ValueError(f"公理 kind 不合法: {v}")
        return v

    @validator("status")
    def _validate_status(cls, v: str) -> str:
        if v not in AXIOM_STATUSES:
            raise ValueError(f"公理状态不合法: {v}")
        return v

    @validator("source")
    def _validate_source(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in ("manual", "imported", "extracted"):
            raise ValueError(f"公理来源不合法: {v}")
        return v


class ExchangeConstraint(_StrictModel):
    id: str = Field(..., min_length=1)
    type: str
    target: ExchangeTargetRef
    severity: str
    enabled: bool = True
    description: Optional[str] = None
    prompt_hint: Optional[str] = None
    min: Optional[Any] = None
    max: Optional[Any] = None
    extensions: Dict[str, Any] = Field(default_factory=dict)

    @validator("type")
    def _validate_type(cls, v: str) -> str:
        if v not in CONSTRAINT_TYPES:
            raise ValueError(f"约束类型不合法: {v}")
        return v

    @validator("severity")
    def _validate_severity(cls, v: str) -> str:
        if v not in SEVERITIES:
            raise ValueError(f"severity 不合法: {v}")
        return v

    @root_validator
    def _validate_shape(cls, values: Dict[str, Any]) -> Dict[str, Any]:
        ctype = values.get("type")
        target = values.get("target")
        if isinstance(target, ExchangeTargetRef):
            if ctype in ("required_attribute", "unique_attribute", "value_range"):
                if target.kind != "attribute":
                    raise ValueError(f"{ctype} 的 target.kind 必须是 attribute")
            elif ctype == "relation_cardinality":
                if target.kind != "relation":
                    raise ValueError("relation_cardinality 的 target.kind 必须是 relation")
        if ctype == "relation_cardinality":
            min_v = values.get("min")
            max_v = values.get("max")
            if not isinstance(min_v, int) or isinstance(min_v, bool) or min_v < 0:
                raise ValueError("relation_cardinality.min 必须是非负整数")
            if max_v != "unbounded" and (
                not isinstance(max_v, int) or isinstance(max_v, bool) or max_v < 0
            ):
                raise ValueError("relation_cardinality.max 必须是非负整数或 unbounded")
        if ctype == "value_range":
            for key in ("min", "max"):
                value = values.get(key)
                if value is None:
                    continue
                if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                    raise ValueError(f"value_range.{key} 必须是数字或字符串")
        return values


class ExchangePromptHint(_StrictModel):
    id: str = Field(..., min_length=1)
    target: ExchangeTargetRef
    type: str = Field(..., min_length=1)
    expression: str
    suggestion: Optional[str] = None
    enabled: bool = True
    extensions: Dict[str, Any] = Field(default_factory=dict)


class ExchangeBinding(_StrictModel):
    binding_id: str = Field(..., min_length=1)
    domain_id: str = Field(..., min_length=1)
    module_id: str = Field(..., min_length=1)
    knowledge_base_id: str = Field(..., min_length=1)
    base_revision: Optional[int] = Field(default=None, ge=0)


class ExchangeDisambiguation(_StrictModel):
    case_insensitive: Optional[bool] = None
    alias_merge: Optional[bool] = None


class ExchangeDomain(_StrictModel):
    id: str = Field(..., min_length=1)
    display_name: Optional[str] = None
    description: Optional[str] = None
    disambiguation: Optional[ExchangeDisambiguation] = None


class ExchangeOntology(_StrictModel):
    entity_types: List[ExchangeEntity] = Field(default_factory=list)
    relation_types: List[ExchangeRelation] = Field(default_factory=list)
    axioms: List[ExchangeAxiom] = Field(default_factory=list)


class ExchangeValidation(_StrictModel):
    constraints: List[ExchangeConstraint] = Field(default_factory=list)
    shacl_shapes: List[Dict[str, Any]] = Field(default_factory=list)


class ExchangeAnnotations(_StrictModel):
    prompt_hints: List[ExchangePromptHint] = Field(default_factory=list)


class ExchangeClassification(_StrictModel):
    skos: Optional[Dict[str, Any]] = None


class ExchangeDataBindings(_StrictModel):
    mappings: List[Dict[str, Any]] = Field(default_factory=list)


class ExchangeResource(_StrictModel):
    id: str = Field(..., min_length=1)
    kind: str = Field(..., min_length=1)
    media_type: str = Field(..., min_length=1)
    href: str = Field(..., min_length=1)
    sha256: str
    depends_on: List[str] = Field(default_factory=list)

    @validator("sha256")
    def _validate_sha256(cls, v: str) -> str:
        if not SHA256_RE.match(v):
            raise ValueError("sha256 必须匹配 sha256:<64 hex>")
        return v


class OntologyExchangeV3(_StrictModel):
    format: str
    version: int
    profile: str
    strict: bool = True
    binding: ExchangeBinding
    domain: ExchangeDomain
    ontology: ExchangeOntology
    validation: ExchangeValidation = Field(default_factory=ExchangeValidation)
    annotations: ExchangeAnnotations = Field(default_factory=ExchangeAnnotations)
    classification: Optional[ExchangeClassification] = None
    data_bindings: ExchangeDataBindings = Field(default_factory=ExchangeDataBindings)
    resources: List[ExchangeResource] = Field(default_factory=list)
    extensions: Dict[str, Any] = Field(default_factory=dict)

    @validator("format")
    def _validate_format(cls, v: str) -> str:
        if v != EXCHANGE_FORMAT:
            raise ValueError("format 必须是 jonex-ontology-exchange")
        return v

    @validator("version")
    def _validate_version(cls, v: int) -> int:
        if v != EXCHANGE_VERSION:
            raise ValueError("version 必须是 3")
        return v

    @validator("profile")
    def _validate_profile(cls, v: str) -> str:
        if v not in EXCHANGE_PROFILES:
            raise ValueError(f"profile 不合法: {v}")
        return v


@dataclasses.dataclass
class ExchangeReport:
    lossless: bool = False
    excluded_items: List[str] = dataclasses.field(default_factory=list)
    preserved_extensions: List[str] = dataclasses.field(default_factory=list)
    blocking_unsupported_sections: List[str] = dataclasses.field(default_factory=list)
    warnings: List[str] = dataclasses.field(default_factory=list)
    identity_mappings: List[Dict[str, Any]] = dataclasses.field(default_factory=list)


def parse_exchange_v3(
    source: Union[str, Dict[str, Any]],
    *,
    allow_archive: bool = False,
) -> tuple[Optional[OntologyExchangeV3], ExchangeReport]:
    """解析并校验 v3 文档；这是 Python 侧唯一的 v3 解析入口。"""
    report = ExchangeReport()
    if isinstance(source, str):
        try:
            raw = yaml.safe_load(source)
        except yaml.YAMLError as exc:
            report.warnings.append(f"YAML 解析失败: {exc}")
            return None, report
    else:
        raw = source
    if not isinstance(raw, dict):
        report.warnings.append("顶层必须是对象")
        return None, report

    unknown = sorted(str(k) for k in raw if str(k) not in _TOP_KEYS)
    if unknown:
        report.blocking_unsupported_sections.extend(unknown)
        return None, report
    if raw.get("format") != EXCHANGE_FORMAT or raw.get("version") != EXCHANGE_VERSION:
        report.warnings.append("不是 jonex-ontology-exchange v3 文档")
        return None, report
    if raw.get("profile") == "archive" and not allow_archive:
        report.blocking_unsupported_sections.append(
            "archive(需 zip 容器；请使用 ontology_archive.read_archive)"
        )
        return None, report

    try:
        pkg = OntologyExchangeV3.parse_obj(raw)
    except ValidationError as exc:
        report.warnings.append(str(exc)[:1000])
        return None, report
    if not pkg.strict and report.blocking_unsupported_sections:
        return None, report

    report.preserved_extensions = _collect_extension_paths(pkg)
    report.lossless = False
    return pkg, report


def canonical_exchange_json(pkg: OntologyExchangeV3) -> str:
    data = pkg.dict(exclude_none=True)
    _sort_identity_lists(data)
    return json.dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )


def exchange_fingerprint(pkg: OntologyExchangeV3) -> str:
    digest = hashlib.sha256(canonical_exchange_json(pkg).encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def dump_exchange_v3(pkg: OntologyExchangeV3) -> str:
    data = json.loads(canonical_exchange_json(pkg))
    return yaml.dump(
        data,
        allow_unicode=True,
        default_flow_style=False,
        sort_keys=False,
        indent=2,
    )


def _sort_identity_lists(data: Dict[str, Any]) -> None:
    ontology = data.get("ontology") or {}
    for key in ("entity_types", "relation_types", "axioms"):
        items = ontology.get(key)
        if isinstance(items, list):
            items.sort(key=lambda item: str(item.get("id") or item.get("name") or ""))
    for entity in ontology.get("entity_types") or []:
        attrs = entity.get("attributes")
        if isinstance(attrs, list):
            attrs.sort(key=lambda item: (str(item.get("name") or ""), str(item.get("id") or "")))
    validation = data.get("validation") or {}
    if isinstance(validation.get("constraints"), list):
        validation["constraints"].sort(key=lambda item: str(item.get("id") or ""))
    annotations = data.get("annotations") or {}
    if isinstance(annotations.get("prompt_hints"), list):
        annotations["prompt_hints"].sort(key=lambda item: str(item.get("id") or ""))
    if isinstance(data.get("resources"), list):
        data["resources"].sort(key=lambda item: str(item.get("id") or ""))


def _collect_extension_paths(pkg: OntologyExchangeV3) -> List[str]:
    paths: List[str] = []

    def record(path: str, value: Dict[str, Any]) -> None:
        if value:
            for key in sorted(value):
                paths.append(f"{path}.{key}")

    record("extensions", pkg.extensions)
    for i, entity in enumerate(pkg.ontology.entity_types):
        record(f"ontology.entity_types[{i}].extensions", entity.extensions)
        for j, attr in enumerate(entity.attributes):
            record(f"ontology.entity_types[{i}].attributes[{j}].extensions", attr.extensions)
    for i, rel in enumerate(pkg.ontology.relation_types):
        record(f"ontology.relation_types[{i}].extensions", rel.extensions)
    for i, ax in enumerate(pkg.ontology.axioms):
        record(f"ontology.axioms[{i}].extensions", ax.extensions)
    for i, c in enumerate(pkg.validation.constraints):
        record(f"validation.constraints[{i}].extensions", c.extensions)
    for i, h in enumerate(pkg.annotations.prompt_hints):
        record(f"annotations.prompt_hints[{i}].extensions", h.extensions)
    return paths
