"""规则模型规范化 + 语法/引用/类型校验（T6，纯函数）。"""
from __future__ import annotations

import hashlib
import json
import uuid
from typing import Iterable, Optional

from .axiom_checks import AxiomIndex, build_index
from .rule_parse import (
    ast_to_structured,
    parse_rule_text,
    render_rule_text,
    structured_rule_to_ast,
)
from .schema_context import SchemaContext

#: 规则启停只有两态，不依赖 contract 模块（公理侧状态枚举独立维护）。
RULE_STATUS_ACTIVE = "active"
RULE_STATUS_INACTIVE = "inactive"
RULE_STATUSES = (RULE_STATUS_ACTIVE, RULE_STATUS_INACTIVE)
RULE_MODES = ("structured", "dsl")
RULE_ORIGINS = ("studio", "platform", "imported")
RULE_MODE_CONFLICT_CODE = "checks.rule.mode_ambiguous"


def rule_issue(
    code: str, severity: str, rule_key: str = "", *, field: str = "",
    params: Optional[dict] = None,
) -> dict:
    target = {"kind": "rule", "id": rule_key or ""}
    if field:
        target["field"] = field
    out = {"code": code, "severity": severity, "target": target}
    if params:
        out["params"] = params
    return out


def _canonical_json(payload) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _norm_var(value) -> str:
    return str(value or "").strip().lstrip("?")


def _resolve_relation(context: SchemaContext, name: str) -> str:
    key = context.resolve_relation(name)
    return (context.relations.get(key) or {}).get("name") or name if key else name


def _resolve_entity(context: SchemaContext, name: str) -> str:
    key = context.resolve_entity(name)
    return (context.entities.get(key) or {}).get("name") or name if key else name


def _normalize_atom(atom, context: SchemaContext, key: str) -> tuple[Optional[dict], list[dict]]:
    issues: list[dict] = []
    if not isinstance(atom, dict):
        issues.append(rule_issue("checks.rule.syntax", "Violation", key, field="atom"))
        return None, issues
    kind = str(atom.get("kind") or "").strip()
    s = _norm_var(atom.get("s"))
    if kind == "rel":
        p = str(atom.get("p") or "").strip()
        o = _norm_var(atom.get("o"))
        if not s or not p or not o:
            issues.append(rule_issue("checks.rule.syntax", "Violation", key, field="atom"))
            return None, issues
        inverse_owner = context.inverse_names.get(context._key(p))
        if inverse_owner:
            owner_name = (context.relations.get(inverse_owner) or {}).get("name") or p
            # 虚拟逆名按既有口径交换主客体后归一，与 DSL 文本解析路径一致。
            return {"kind": "rel", "s": o, "p": owner_name, "o": s}, issues
        return {"kind": "rel", "s": s, "p": _resolve_relation(context, p), "o": o}, issues
    if kind == "type":
        cls = str(atom.get("cls") or "").strip()
        if not s or not cls:
            issues.append(rule_issue("checks.rule.syntax", "Violation", key, field="atom"))
            return None, issues
        return {"kind": "type", "s": s, "cls": _resolve_entity(context, cls)}, issues
    issues.append(rule_issue("checks.rule.syntax", "Violation", key, field="atom",
                             params={"actualKind": kind}))
    return None, issues


def ast_variables(ast: dict) -> set[str]:
    variables: set[str] = set()
    for atom in (ast.get("premises") or []):
        if atom.get("s"):
            variables.add(atom["s"])
        if atom.get("o"):
            variables.add(atom["o"])
    conclusion = ast.get("conclusion") or {}
    if conclusion.get("s"):
        variables.add(conclusion["s"])
    if conclusion.get("o"):
        variables.add(conclusion["o"])
    return variables


def canonical_ast(ast: dict, *, rename_vars: bool = False) -> dict:
    premises = list(ast.get("premises") or [])
    conclusion = ast.get("conclusion") or {}
    if rename_vars:
        mapping: dict[str, str] = {}
        def remap(atom: dict) -> dict:
            out = dict(atom)
            for field in ("s", "o"):
                if out.get(field):
                    var = out[field]
                    if var not in mapping:
                        mapping[var] = f"v{len(mapping) + 1}"
                    out[field] = mapping[var]
            return out
        premises = [remap(a) for a in premises]
        conclusion = remap(conclusion)
    return {"premises": premises, "conclusion": conclusion}


def rule_content_hash(rule: dict) -> str:
    """只覆盖规则内容（name / premises / conclusion / description），不含 status。"""
    payload = {
        "name": rule.get("name"),
        "premises": rule.get("premises") or [],
        "conclusion": rule.get("conclusion") or {},
        "description": rule.get("description"),
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def normalize_rule_status(raw, default: str = RULE_STATUS_ACTIVE) -> Optional[str]:
    """把任意兼容入参（旧三态 / enabled）归一为 active / inactive。

    显式 `status` 优先；旧 `proposed / rejected` 视作 inactive。
    返回值 None 表示 status 非法，由调用方决定报错。
    """
    status_raw = raw.get("status") if isinstance(raw, dict) else None
    if status_raw is not None and str(status_raw).strip() != "":
        value = str(status_raw).strip().lower()
        if value in RULE_STATUSES:
            return value
        if value in {"proposed", "rejected"}:
            return RULE_STATUS_INACTIVE
        return None
    if isinstance(raw, dict) and "enabled" in raw:
        enabled = raw.get("enabled")
        if isinstance(enabled, bool):
            return RULE_STATUS_ACTIVE if enabled else RULE_STATUS_INACTIVE
        return None
    return default


def _first_dsl_text(raw: dict) -> Optional[str]:
    for field in ("dsl", "text"):
        value = raw.get(field)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _resolve_rule_mode(raw: dict, key: str, issues: list[dict]) -> str:
    """显式 rule_mode 优先；省略时按 payload 形状推断。

    两者同时出现且未指定模式属于 payload 错误，返回冲突 issue 供服务层映射 1001。
    """
    mode_raw = raw.get("rule_mode")
    mode = str(mode_raw or "").strip().lower()
    structured = raw.get("structured_rule")
    has_structured = isinstance(structured, dict) and bool(structured)
    dsl_text = _first_dsl_text(raw)
    if mode:
        if mode not in RULE_MODES:
            issues.append(rule_issue(
                "checks.rule.syntax", "Violation", key,
                field="rule_mode", params={"rule_mode": mode},
            ))
            return "dsl"
        return mode
    if has_structured and dsl_text is not None:
        issues.append(rule_issue(
            RULE_MODE_CONFLICT_CODE, "Violation", key,
            field="rule_mode", params={"reason": "structured_and_dsl_both_present"},
        ))
        return "structured"
    if has_structured:
        return "structured"
    return "dsl"


def _infer_legacy_type_premises(
    premises: list[dict],
    conclusion: dict,
    context: SchemaContext,
    existing_active: Iterable[dict],
) -> list[dict]:
    """旧版结构化规则把对象编码当变量；为无类型前提的此类变量补显式类型。

    仅在读存量规则时启用（由服务层打 `_infer_legacy_types` 标记）。为避免
    改变结论语义或制造新冲突：跳过结论变量与和结论类型同名的推断、超过
    前提上限时放弃、会引入新的类型矛盾时放弃。
    """
    typed = {
        str(atom.get("s") or "")
        for atom in premises
        if atom.get("kind") == "type" and atom.get("s")
    }
    variables: list[str] = []
    for atom in premises:
        for field in ("s", "o"):
            value = atom.get(field)
            if isinstance(value, str) and value and value not in variables:
                variables.append(value)

    conclusion_is_type = conclusion.get("kind") == "type"
    conclusion_var = str(conclusion.get("s") or "") if conclusion_is_type else ""
    conclusion_cls = str(conclusion.get("cls") or "").lower() if conclusion_is_type else ""

    # 只认与对象编码精确同名的旧变量（不看别名/大小写归一），避免普通变量误判。
    exact_entities = {
        str(entity.get("name") or ""): entity
        for entity in context.entities.values()
        if isinstance(entity, dict) and str(entity.get("name") or "")
    }
    additions: list[dict] = []
    for var in variables:
        if var in typed or var not in exact_entities:
            continue
        entity = exact_entities[var]
        if str(entity.get("status") or "").strip().lower() == "deprecated":
            continue
        cls = str(entity.get("name") or var)
        if conclusion_is_type and (
            var == conclusion_var or cls.lower() == conclusion_cls
        ):
            continue
        additions.append({"kind": "type", "s": var, "cls": cls})
        typed.add(var)
    if not additions or len(premises) + len(additions) > 4:
        return premises

    def violation_signatures(items: list[dict]) -> set[str]:
        probe = {
            "rule_key": "__legacy_inference_probe__",
            "status": RULE_STATUS_ACTIVE,
            "premises": items,
            "conclusion": conclusion,
        }
        from .rule_conflicts import check_rule_conflicts

        own = _check_type_mismatch(probe, context, existing_active)
        conflicts = check_rule_conflicts(
            [probe], context, active_axioms=existing_active,
        )
        return {
            json.dumps(issue, ensure_ascii=False, sort_keys=True, default=str)
            for issue in [*own, *conflicts]
            if issue.get("severity") == "Violation"
        }

    base_violations = violation_signatures(premises)
    candidate = [*premises, *additions]
    if violation_signatures(candidate) - base_violations:
        return premises
    return candidate


def normalize_rule(
    raw, context: SchemaContext, *, existing_active: Iterable[dict] = (),
) -> tuple[dict, list[dict]]:
    issues: list[dict] = []
    if not isinstance(raw, dict):
        key = f"r_{uuid.uuid4().hex}"
        return {"rule_key": key, "name": "", "text": "", "dsl": "", "premises": [],
                "conclusion": {}, "rule_mode": "dsl",
                "structured_rule": {"premises": [], "conclusion": {}},
                "status": RULE_STATUS_ACTIVE, "origin": "imported"}, [
            rule_issue("checks.rule.syntax", "Violation", key, params={"reason": "not_an_object"}),
        ]
    key = str(raw.get("rule_key") or raw.get("id") or "").strip() or f"r_{uuid.uuid4().hex}"
    name = str(raw.get("name") or "").strip()
    if "enabled" in raw and not isinstance(raw.get("enabled"), bool):
        issues.append(rule_issue("checks.rule.syntax", "Violation", key,
                                 field="enabled", params={"enabled": raw.get("enabled")}))
    status = normalize_rule_status(raw)
    if status is None:
        issues.append(rule_issue("checks.rule.syntax", "Violation", key,
                                 field="status", params={"status": raw.get("status")}))
        status = RULE_STATUS_INACTIVE
    origin = str(raw.get("origin") or "imported").strip().lower()
    if origin not in RULE_ORIGINS:
        issues.append(rule_issue("checks.rule.syntax", "Violation", key,
                                 params={"origin": origin}))

    mode = _resolve_rule_mode(raw, key, issues)
    text = ""
    premises: list[dict] = []
    conclusion: dict = {}
    ast: dict = {"premises": [], "conclusion": {}}

    if mode == "structured":
        # structured 模式忽略旧 text / premises / conclusion，只认 structured_rule。
        structured_raw = raw.get("structured_rule")
        if not isinstance(structured_raw, dict) or not structured_raw:
            issues.append(rule_issue(
                "checks.rule.syntax", "Violation", key,
                field="structured_rule", params={"reason": "missing"},
            ))
        else:
            struct_ast, struct_issues = structured_rule_to_ast(
                structured_raw, context, rule_key=key,
            )
            issues.extend(struct_issues)
            if struct_ast:
                # structured → text → parse → AST，保证文本与 AST 永远等价。
                rendered = render_rule_text(struct_ast, context)
                parsed_ast, parse_issues = parse_rule_text(rendered, context, rule_key=key)
                issues.extend(parse_issues)
                ast = parsed_ast or struct_ast
                text = rendered
            else:
                ast = struct_ast or {"premises": [], "conclusion": {}}
        premises = ast.get("premises") or []
        conclusion = ast.get("conclusion") or {}
        if raw.get("_infer_legacy_types"):
            inferred = _infer_legacy_type_premises(
                premises, conclusion, context, existing_active,
            )
            if inferred != premises:
                premises = inferred
                ast = {"premises": premises, "conclusion": conclusion}
                text = render_rule_text(ast, context)
    else:
        text = _first_dsl_text(raw) or ""
        parsed_ast: Optional[dict] = None
        if text.strip():
            parsed_ast, parse_issues = parse_rule_text(text, context, rule_key=key)
            issues.extend(parse_issues)
        premise_raw = raw.get("premises")
        conclusion_raw = raw.get("conclusion")
        has_ast_input = (
            isinstance(premise_raw, list)
            and isinstance(conclusion_raw, dict)
            and (bool(premise_raw) or bool(conclusion_raw))
        )
        if has_ast_input:
            for atom in premise_raw:
                normalized, atom_issues = _normalize_atom(atom, context, key)
                issues.extend(atom_issues)
                if normalized:
                    premises.append(normalized)
            conclusion, atom_issues = _normalize_atom(conclusion_raw, context, key)
            issues.extend(atom_issues)
            if conclusion is None:
                conclusion = {}
            if not premises and not conclusion and parsed_ast:
                premises = parsed_ast["premises"]
                conclusion = parsed_ast["conclusion"]
        elif parsed_ast:
            premises = parsed_ast["premises"]
            conclusion = parsed_ast["conclusion"]
        else:
            premises, conclusion = [], {}
            issues.append(rule_issue("checks.rule.syntax", "Violation", key,
                                     field="premises", params={"reason": "missing"}))
        ast = {"premises": premises, "conclusion": conclusion}
        if parsed_ast and premises and conclusion:
            if canonical_ast(parsed_ast) != canonical_ast(ast):
                issues.append(rule_issue(
                    "checks.rule.text_ast_drift", "Warning", key,
                    params={"reason": "text_and_ast_differ"},
                ))

    structured_rule = ast_to_structured(ast)
    rule = {
        "rule_key": key,
        "name": name or key,
        "text": text,
        "dsl": text,
        "premises": premises,
        "conclusion": conclusion,
        "rule_mode": mode,
        "structured_rule": structured_rule,
        "status": status,
        "origin": origin,
        "module": str(raw.get("module") or "").strip() or None,
        "description": str(raw.get("description") or "").strip() or None,
    }
    base_revision = raw.get("base_revision")
    if isinstance(base_revision, int) and base_revision >= 0:
        rule["base_revision"] = base_revision
    rule["content_hash"] = rule_content_hash(rule)

    # 单条校验：无前提/无结论的规则不能作为有效规则写入。
    if not premises:
        issues.append(rule_issue(
            "checks.rule.syntax", "Violation", key,
            field="premises", params={"reason": "missing"},
        ))
    if not conclusion:
        issues.append(rule_issue(
            "checks.rule.syntax", "Violation", key,
            field="conclusion", params={"reason": "missing"},
        ))
    issues.extend(_check_one(rule, context, existing_active))
    return rule, _dedupe(issues)


def validation_result_from_issues(issues: Iterable[dict]) -> str:
    """由 issues 派生校验结果：Violation→error，Warning→warning，其余→pass。"""
    severities = {str(item.get("severity") or "") for item in issues or []}
    if "Violation" in severities:
        return "error"
    if "Warning" in severities:
        return "warning"
    return "pass"


def prepare_import_rule(raw):
    """YAML 导入边界：旧枚举并入两态 status，丢弃 enabled / 结构化字段。

    与 `normalize_rule_status` 保持同一口径：显式 status 优先；缺 status 时
    按 enabled 布尔值映射；两者都缺省视为启用（YAML 缺键 = 启用）。
    """
    if not isinstance(raw, dict):
        return raw
    out = dict(raw)
    status_raw = str(out.get("status") or "").strip().lower()
    enabled = out.get("enabled")
    if isinstance(enabled, bool):
        if enabled is False:
            out["status"] = RULE_STATUS_INACTIVE
        elif status_raw in {"proposed", "rejected", "inactive"}:
            out["status"] = RULE_STATUS_INACTIVE
        elif status_raw:
            out["status"] = status_raw
        else:
            out["status"] = RULE_STATUS_ACTIVE
        out.pop("enabled", None)
    elif "enabled" in out:
        # 保留非布尔值交给 normalize_rule 报 checks.rule.syntax Violation；
        # 不能静默吞掉后按缺省启用。
        if status_raw in {"proposed", "rejected", "inactive"}:
            out["status"] = RULE_STATUS_INACTIVE
        elif status_raw:
            out["status"] = status_raw
        else:
            out.pop("status", None)
    elif status_raw in {"proposed", "rejected", "inactive"}:
        out["status"] = RULE_STATUS_INACTIVE
    elif status_raw:
        out["status"] = status_raw
    else:
        out.pop("status", None)
    out.pop("structured_rule", None)
    out.pop("rule_mode", None)
    return out


def _dedupe(issues: list[dict]) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for item in issues:
        signature = _canonical_json(item)
        if signature not in seen:
            seen.add(signature)
            out.append(item)
    return out


def _check_one(
    rule: dict, context: SchemaContext, existing_active: Iterable[dict],
) -> list[dict]:
    issues: list[dict] = []
    key = rule.get("rule_key")
    premises = rule.get("premises") or []
    conclusion = rule.get("conclusion") or {}

    if len(premises) > 4:
        issues.append(rule_issue("checks.rule.limits", "Violation", key,
                                 params={"premises": len(premises), "max": 4}))
    variables = ast_variables({**rule, "premises": premises})
    if len(variables) > 4:
        issues.append(rule_issue("checks.rule.limits", "Violation", key,
                                 params={"variables": len(variables), "max": 4}))
    if not premises or not conclusion:
        return issues

    conclusion_vars = {v for v in (conclusion.get("s"), conclusion.get("o")) if v}
    premise_vars = ast_variables({"premises": premises, "conclusion": {}})
    unsafe = conclusion_vars - premise_vars
    if unsafe:
        issues.append(rule_issue("checks.rule.unsafe_variable", "Violation", key,
                                 params={"variables": sorted(unsafe)}))

    for atom in [*premises, conclusion]:
        if atom.get("kind") == "rel":
            name = atom.get("p") or ""
            resolved = context.resolve_relation(name)
            if not resolved or resolved in context.deprecated_relations:
                issues.append(rule_issue("checks.rule.ref_unknown", "Violation", key,
                                         params={"relation": name}))
        elif atom.get("kind") == "type":
            name = atom.get("cls") or ""
            resolved = context.resolve_entity(name)
            if not resolved or resolved in context.deprecated_entities:
                issues.append(rule_issue("checks.rule.ref_unknown", "Violation", key,
                                         params={"class": name}))

    issues.extend(_check_type_mismatch(rule, context, existing_active))
    return issues


def _relation_endpoints(context: SchemaContext, relation_name: str, side: str) -> set[str]:
    key = context.resolve_relation(relation_name)
    relation = context.relations.get(key or "") or {}
    values = [str(v).strip() for v in (relation.get(f"{side}_types") or []) if str(v).strip()]
    if values:
        return set(values)
    single = str(relation.get(side) or "").strip()
    return {single} if single else set()


def _check_type_mismatch(
    rule: dict, context: SchemaContext, existing_active: Iterable[dict],
) -> list[dict]:
    """变量在不同原子里的类型约束是否互斥（端点 + subClassOf 闭包）。"""
    issues: list[dict] = []
    key = rule.get("rule_key")
    index: AxiomIndex = build_index(context, existing_active)
    constraints: dict[str, list[set[str]]] = {}
    for atom in rule.get("premises") or []:
        if atom.get("kind") == "type":
            constraints.setdefault(atom.get("s"), []).append({atom.get("cls")})
        elif atom.get("kind") == "rel":
            source = _relation_endpoints(context, atom.get("p"), "source")
            target = _relation_endpoints(context, atom.get("p"), "target")
            if source:
                constraints.setdefault(atom.get("s"), []).append(source)
            if target:
                constraints.setdefault(atom.get("o"), []).append(target)

    for var, groups in constraints.items():
        found = False
        for i in range(len(groups)):
            for j in range(i + 1, len(groups)):
                compatible = any(
                    index.is_subclass_or_equal(a, b) or index.is_subclass_or_equal(b, a)
                    for a in groups[i] for b in groups[j]
                )
                if not compatible and all(
                    index.classes_disjoint(a, b) for a in groups[i] for b in groups[j]
                ):
                    found = True
                    break
            if found:
                break
        if found:
            issues.append(rule_issue("checks.rule.type_mismatch", "Violation", key,
                                     params={"variable": var}))
    return issues


def check_rules(
    raw_rules: Iterable[dict], context: SchemaContext,
    existing_active: Iterable[dict] = (),
) -> tuple[list[dict], list[dict]]:
    normalized: list[dict] = []
    issues: list[dict] = []
    # 规则类型校验只引用 active 公理；调用方误传全量时在此兜底过滤。
    existing_active = [
        axiom for axiom in (existing_active or [])
        if str(axiom.get("status") or RULE_STATUS_ACTIVE) == RULE_STATUS_ACTIVE
    ]
    for raw in raw_rules:
        rule, rule_issues = normalize_rule(raw, context, existing_active=existing_active)
        normalized.append(rule)
        issues.extend(rule_issues)
    return normalized, _dedupe(issues)


def has_violation(issues: Iterable[dict]) -> bool:
    return any(item.get("severity") == "Violation" for item in issues)


__all__ = [
    "RULE_MODES",
    "RULE_MODE_CONFLICT_CODE",
    "RULE_ORIGINS",
    "RULE_STATUSES",
    "ast_variables",
    "canonical_ast",
    "check_rules",
    "has_violation",
    "normalize_rule",
    "normalize_rule_status",
    "prepare_import_rule",
    "rule_content_hash",
    "rule_issue",
    "validation_result_from_issues",
]
