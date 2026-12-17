"""本体抽取结果观察态校验（只记录、不拦截）。

当前阶段不做知识准入：
- 抽取完成后按 compiled schema 的实体/属性/约束做确定性检查；
- 只产出 violations 摘要（写入文档 extra_metadata["ontology_validation"] 与日志），
  不丢弃实体/属性、不阻断写图、不影响检索问答、不让任务失败；
- 默认开启观察开关 ONTOLOGY_VALIDATION_OBSERVE_ENABLED（true），可按需关闭；
- 未来启用准入时复用同一份 violations 结构，再按类型打开隔离/复核/阻断。
"""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

OBSERVE_SWITCH_ENV = "ONTOLOGY_VALIDATION_OBSERVE_ENABLED"
MAX_VIOLATIONS = 50
_MAX_VALUE_TEXT = 120


def observe_enabled() -> bool:
    return os.getenv(OBSERVE_SWITCH_ENV, "true").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _text(value: Any, limit: int = _MAX_VALUE_TEXT) -> str:
    raw = value if isinstance(value, str) else repr(value)
    return raw[:limit]


def _missing(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, dict, tuple, set)):
        return len(value) == 0
    return False


def _is_number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return True
    if isinstance(value, str):
        try:
            float(value.strip())
            return True
        except ValueError:
            return False
    return False


def _as_number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _iter_attr_values(value: Any) -> list[Any]:
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return [value]


def _normalize_constraint_type(raw: Any) -> str:
    value = str(raw or "").strip().lower()
    aliases = {
        "必填": "required",
        "required_attribute": "required",
        "唯一": "unique",
        "唯一性": "unique",
        "unique_attribute": "unique",
        "值域要求": "value_range",
        "取值范围": "value_range",
        "互斥": "mutually_exclusive",
        "mutex": "mutually_exclusive",
        "自定义": "custom",
        "business_rule": "custom",
        "基数限制": "cardinality",
        "relation_cardinality": "cardinality",
        "对象关系合法性": "relation_validity",
        "枚举": "enum",
        "基础业务约束": "custom",
    }
    return aliases.get(value, value)


def _parse_enum_values(expression: str) -> list[str]:
    """从常见表达式写法里提取枚举集合（解析不了返回空）。"""
    text = str(expression or "").strip()
    if not text:
        return []
    patterns = [
        r"enum\s*\(([^)]+)\)",
        r"(?:value\s+)?(?:in|∈)\s*[\{\(\[（]([^}\)\]）]+)[\}\)\]）]",
        r"(?:允许值|可选值|取值)\s*[:：]\s*([^\s]+)",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if not match:
            continue
        parts = re.split(r"[,，|/、\s]+", match.group(1))
        values = [p.strip().strip("'\"") for p in parts if p.strip().strip("'\"")]
        if values:
            return values
    return []


def _parse_value_range(expression: str) -> Optional[tuple[Optional[float], bool, Optional[float], bool]]:
    """解析简单值域表达式 -> (low, low_strict, high, high_strict)；解析不了返回 None。"""
    text = str(expression or "").strip()
    if not text:
        return None
    num = r"-?\d+(?:\.\d+)?"
    # 0 <= value <= 100 / 0 < value <= 100
    m = re.fullmatch(
        rf"\s*({num})\s*(<=|<)\s*value\s*(<=|<)\s*({num})\s*", text,
        flags=re.IGNORECASE,
    )
    if m:
        return float(m.group(1)), m.group(2) == "<", float(m.group(4)), m.group(3) == "<"
    m = re.fullmatch(
        rf"\s*value\s+between\s+({num})\s+and\s+({num})\s*", text,
        flags=re.IGNORECASE,
    )
    if m:
        return float(m.group(1)), False, float(m.group(2)), False
    # value >= 0 && value <= 100（AND / && / 且）
    clauses = re.split(r"\s*(?:&&|and|且|，|,)\s*", text, flags=re.IGNORECASE)
    low = high = None
    low_strict = high_strict = False
    parsed_any = False
    for clause in clauses:
        clause = clause.strip()
        m = re.fullmatch(rf"value\s*(>=|>)\s*({num})", clause, flags=re.IGNORECASE)
        if m:
            low, low_strict, parsed_any = float(m.group(2)), m.group(1) == ">", True
            continue
        m = re.fullmatch(rf"value\s*(<=|<)\s*({num})", clause, flags=re.IGNORECASE)
        if m:
            high, high_strict, parsed_any = float(m.group(2)), m.group(1) == "<", True
            continue
        m = re.fullmatch(rf"({num})\s*(>=|>)\s*value", clause, flags=re.IGNORECASE)
        if m:
            low, low_strict, parsed_any = float(m.group(1)), m.group(2) == ">", True
            continue
        m = re.fullmatch(rf"({num})\s*(<=|<)\s*value", clause, flags=re.IGNORECASE)
        if m:
            high, high_strict, parsed_any = float(m.group(1)), m.group(2) == "<", True
            continue
        m = re.fullmatch(rf"value\s+between\s+({num})\s+and\s+({num})", clause, flags=re.IGNORECASE)
        if m:
            low, high, parsed_any = float(m.group(1)), float(m.group(2)), True
            continue
    if parsed_any:
        return low, low_strict, high, high_strict
    return None


def _range_ok(value: Any, parsed) -> Optional[bool]:
    n = _as_number(value)
    if n is None:
        return None
    low, low_strict, high, high_strict = parsed
    if low is not None:
        if low_strict and not (n > low):
            return False
        if not low_strict and not (n >= low):
            return False
    if high is not None:
        if high_strict and not (n < high):
            return False
        if not high_strict and not (n <= high):
            return False
    return True


def _constraint_targets(item: dict) -> list[str]:
    targets = item.get("target_codes") or []
    if not targets and item.get("target_code"):
        targets = [item["target_code"]]
    result: list[str] = []
    for target in targets or []:
        text = str(target or "").strip()
        if text and text not in result:
            result.append(text)
    return result


def _constraint_active(item: dict) -> bool:
    if not isinstance(item, dict):
        return False
    if item.get("enabled") is False:
        return False
    if str(item.get("status") or "").strip().lower() == "inactive":
        return False
    return True


class _Collector:
    def __init__(self) -> None:
        self.total = 0
        self.by_code: dict[str, int] = {}
        self.samples: list[dict] = []
        self.truncated = False
        self.checked_attributes = 0
        self.skipped_constraints = 0

    def add(
        self, code: str, target_type: str, target: str, message: str,
        *, field: str = "", actual: Any = None, expected: Any = None,
    ) -> None:
        self.total += 1
        self.by_code[code] = self.by_code.get(code, 0) + 1
        if len(self.samples) >= MAX_VIOLATIONS:
            self.truncated = True
            return
        item: dict[str, Any] = {
            "code": code,
            "severity": "warning",
            "target_type": target_type,
            "target": _text(target),
            "message": _text(message, 200),
        }
        if field:
            item["field"] = field
        if actual is not None:
            item["actual"] = _text(actual)
        if expected is not None:
            item["expected"] = expected if isinstance(expected, (list, dict)) else _text(expected)
        self.samples.append(item)


def validate_ontology_instances(
    ont_data: Optional[dict], schema: Optional[dict],
) -> dict:
    """纯函数：观察态校验抽取结果 -> 可序列化 summary（不修改 ont_data）。"""
    data = ont_data if isinstance(ont_data, dict) else {}
    schema = schema if isinstance(schema, dict) else {}
    entities = [e for e in (data.get("entities") or []) if isinstance(e, dict)]
    relations = [r for r in (data.get("relations") or []) if isinstance(r, dict)]
    collector = _Collector()

    entity_types: dict[str, dict] = {}
    for et in schema.get("entity_types") or []:
        if not isinstance(et, dict):
            continue
        name = str(et.get("name") or "").strip()
        if name:
            entity_types[name.lower()] = et

    # 1) 属性校验：required / type / enum_values
    for ent in entities:
        etype = str(ent.get("entity_type") or "").strip()
        et_decl = entity_types.get(etype.lower())
        if et_decl is None:
            continue
        attrs = ent.get("attributes") if isinstance(ent.get("attributes"), dict) else {}
        name = str(ent.get("canonical_name") or "")
        for decl in et_decl.get("attributes") or []:
            if not isinstance(decl, dict):
                continue
            attr_code = str(decl.get("name") or "").strip()
            if not attr_code:
                continue
            collector.checked_attributes += 1
            value = attrs.get(attr_code)
            if _missing(value):
                if decl.get("required") is True:
                    collector.add(
                        "required_attribute_missing", "attribute",
                        f"{etype}.{name}.{attr_code}",
                        f"必填属性缺失: {etype}.{attr_code}",
                        field=attr_code,
                    )
                continue
            data_type = str(decl.get("type") or "string").strip().lower()
            if data_type == "number" and not _is_number(value):
                collector.add(
                    "attribute_type_mismatch", "attribute",
                    f"{etype}.{name}.{attr_code}",
                    f"属性应为数值类型: {etype}.{attr_code}",
                    field=attr_code, actual=value, expected=data_type,
                )
            elif data_type == "boolean" and not isinstance(value, bool):
                collector.add(
                    "attribute_type_mismatch", "attribute",
                    f"{etype}.{name}.{attr_code}",
                    f"属性应为布尔类型: {etype}.{attr_code}",
                    field=attr_code, actual=value, expected=data_type,
                )
            enum_values = [
                str(v).strip() for v in (decl.get("enum_values") or decl.get("values") or [])
                if str(v).strip()
            ]
            if enum_values:
                allowed = {v.lower() for v in enum_values}
                for raw_value in _iter_attr_values(value):
                    if str(raw_value).strip().lower() not in allowed:
                        collector.add(
                            "enum_value_violation", "attribute",
                            f"{etype}.{name}.{attr_code}",
                            f"枚举值不在允许范围内: {etype}.{attr_code}",
                            field=attr_code, actual=raw_value, expected=enum_values,
                        )

    # 2) 约束校验（只支持可确定性求值的子集；其余记 skipped）
    def _entities_of_type(type_code: str) -> list[dict]:
        target = type_code.lower()
        return [
            e for e in entities
            if str(e.get("entity_type") or "").strip().lower() == target
        ]

    for constraint in schema.get("constraints") or []:
        if not _constraint_active(constraint):
            continue
        ctype = _normalize_constraint_type(constraint.get("constraint_type"))
        target_type = str(constraint.get("target_type") or "").strip().lower()
        if target_type in ("object", "entity"):
            target_type = "entity"
        targets = _constraint_targets(constraint)
        expression = str(constraint.get("expression") or "").strip()
        if not targets:
            collector.skipped_constraints += 1
            continue

        if ctype == "required" and target_type == "attribute":
            parsed_ok = True
            for target in targets:
                owner, sep, attr_code = target.partition(".")
                if not sep:
                    parsed_ok = False
                    continue
                for ent in _entities_of_type(owner):
                    attrs = ent.get("attributes") if isinstance(ent.get("attributes"), dict) else {}
                    if _missing(attrs.get(attr_code)):
                        collector.add(
                            "constraint_required_violation", "attribute",
                            f"{owner}.{ent.get('canonical_name')}.{attr_code}",
                            f"约束要求属性必填: {target}",
                            field=attr_code,
                        )
            if not parsed_ok:
                collector.skipped_constraints += 1
            continue

        if ctype in ("enum",) and target_type == "attribute":
            allowed = _parse_enum_values(expression)
            if not allowed:
                collector.skipped_constraints += 1
                continue
            allowed_set = {v.lower() for v in allowed}
            for target in targets:
                owner, sep, attr_code = target.partition(".")
                if not sep:
                    collector.skipped_constraints += 1
                    continue
                for ent in _entities_of_type(owner):
                    attrs = ent.get("attributes") if isinstance(ent.get("attributes"), dict) else {}
                    value = attrs.get(attr_code)
                    if _missing(value):
                        continue
                    for raw_value in _iter_attr_values(value):
                        if str(raw_value).strip().lower() not in allowed_set:
                            collector.add(
                                "constraint_enum_violation", "attribute",
                                f"{owner}.{ent.get('canonical_name')}.{attr_code}",
                                f"约束枚举值不合法: {target}",
                                field=attr_code, actual=raw_value, expected=allowed,
                            )
            continue

        if ctype == "value_range" and target_type == "attribute":
            parsed = _parse_value_range(expression)
            if parsed is None:
                collector.skipped_constraints += 1
                continue
            for target in targets:
                owner, sep, attr_code = target.partition(".")
                if not sep:
                    collector.skipped_constraints += 1
                    continue
                for ent in _entities_of_type(owner):
                    attrs = ent.get("attributes") if isinstance(ent.get("attributes"), dict) else {}
                    value = attrs.get(attr_code)
                    if _missing(value):
                        continue
                    for raw_value in _iter_attr_values(value):
                        ok = _range_ok(raw_value, parsed)
                        if ok is False:
                            collector.add(
                                "constraint_value_range_violation", "attribute",
                                f"{owner}.{ent.get('canonical_name')}.{attr_code}",
                                f"属性值超出约束范围: {target}",
                                field=attr_code, actual=raw_value, expected=expression,
                            )
            continue

        if ctype == "unique" and target_type == "attribute":
            for target in targets:
                owner, sep, attr_code = target.partition(".")
                if not sep:
                    collector.skipped_constraints += 1
                    continue
                seen: dict[str, str] = {}
                for ent in _entities_of_type(owner):
                    attrs = ent.get("attributes") if isinstance(ent.get("attributes"), dict) else {}
                    value = attrs.get(attr_code)
                    if _missing(value):
                        continue
                    for raw_value in _iter_attr_values(value):
                        key = str(raw_value).strip().lower()
                        if not key:
                            continue
                        entity_name = str(ent.get("canonical_name") or "")
                        if key in seen and seen[key] != entity_name:
                            collector.add(
                                "constraint_unique_violation", "attribute",
                                f"{owner}.{attr_code}",
                                f"约束唯一值重复: {target}",
                                field=attr_code, actual=raw_value,
                                expected=f"unique({target})",
                            )
                        else:
                            seen[key] = entity_name
            continue

        if ctype == "mutually_exclusive" and target_type == "entity":
            target_set = {t.lower() for t in targets}
            if len(target_set) < 2:
                collector.skipped_constraints += 1
                continue
            by_name: dict[str, set[str]] = {}
            for ent in entities:
                etype = str(ent.get("entity_type") or "").strip()
                if etype.lower() not in target_set:
                    continue
                name = str(ent.get("canonical_name") or "").strip().lower()
                if name:
                    by_name.setdefault(name, set()).add(etype)
            for name, types in by_name.items():
                if len(types) > 1:
                    collector.add(
                        "constraint_mutually_exclusive_violation", "entity",
                        name,
                        f"同一实体命中互斥类型: {sorted(types)}",
                        actual=sorted(types), expected=targets,
                    )
            continue

        # cardinality / relation_validity / custom / 其他不可求值：只记 skipped
        collector.skipped_constraints += 1

    return {
        "mode": "observe",
        "blocking": False,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "schema_version": schema.get("schema_version"),
        "summary": {
            "entities": len(entities),
            "relations": len(relations),
            "violations": collector.total,
            "by_code": collector.by_code,
            "checked_attributes": collector.checked_attributes,
            "skipped_constraints": collector.skipped_constraints,
            "truncated": collector.truncated,
        },
        "violations": collector.samples,
    }


class OntologyValidationService:
    """观察态校验服务：只读 schema、只产出摘要，绝不抛错/拦截。"""

    def __init__(
        self,
        schema_loader: Optional[Callable[[str, str], Any]] = None,
    ):
        self._schema_loader = schema_loader

    async def _load_schema(self, tenant_id: str, kb_id: str) -> Optional[dict]:
        if self._schema_loader is not None:
            result = self._schema_loader(tenant_id, kb_id)
            if hasattr(result, "__await__"):
                result = await result
            return result if isinstance(result, dict) else None
        from .ontology_compiler import OntologyCompiler

        schema = await OntologyCompiler().get_compiled_schema(
            tenant_id, kb_id, auto_compile=False,
        )
        return schema if isinstance(schema, dict) else None

    async def observe(
        self, tenant_id: str, kb_id: str, ont_data: Optional[dict],
    ) -> Optional[dict]:
        if not observe_enabled():
            return None
        try:
            if not isinstance(ont_data, dict) or not (ont_data.get("entities") or []):
                return None
            schema = await self._load_schema(tenant_id, kb_id)
            if not schema:
                logger.warning(
                    "[ontology-validation] 无可用 compiled schema，跳过观察校验 kb=%s",
                    kb_id,
                )
                return None
            summary = validate_ontology_instances(ont_data, schema)
            stats = summary["summary"]
            logger.info(
                "[ontology-validation] observe kb=%s entities=%d relations=%d "
                "violations=%d by_code=%s skipped_constraints=%d",
                kb_id, stats["entities"], stats["relations"],
                stats["violations"], stats["by_code"], stats["skipped_constraints"],
            )
            return summary
        except Exception as exc:  # noqa: BLE001 — 观察模式绝不影响编译主链
            logger.warning(
                "[ontology-validation] 观察校验异常，已跳过 kb=%s err=%s", kb_id, exc,
            )
            return None


__all__ = [
    "OBSERVE_SWITCH_ENV",
    "OntologyValidationService",
    "validate_ontology_instances",
    "observe_enabled",
]
