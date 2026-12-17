"""推理规则 DSL v1 解析器（纯函数，手写递归下降）。

文法见 `contracts/reasoning_rules/grammar.md`：
    rule := "IF" atom ("AND" atom)* "THEN" atom
    atom := "?"var REL "?"var | "?"var "是" CLASS
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from .schema_context import SchemaContext

MAX_RULE_TEXT_CHARS = 8192
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_一-鿿]+$")
_KEYWORDS = {"IF", "AND", "THEN", "是"}


@dataclass
class Token:
    kind: str          # VAR / NAME / KW / SYMBOL / EOF
    value: str
    line: int
    column: int


def _issue(code: str, line: int, column: int, params: Optional[dict] = None) -> dict:
    out = {
        "code": code,
        "severity": "Violation",
        "target": {"kind": "rule", "id": "", "field": f"line:{line}:col:{column}"},
    }
    if params:
        out["params"] = params
    return out


def tokenize(text: str) -> tuple[list[Token], list[dict]]:
    tokens: list[Token] = []
    issues: list[dict] = []
    i, line, column = 0, 1, 1
    while i < len(text):
        ch = text[i]
        if ch in " \t\r":
            i += 1
            column += 1
            continue
        if ch == "\n":
            i += 1
            line += 1
            column = 1
            continue
        if ch == "?":
            start_col = column
            i += 1
            column += 1
            match = _IDENT_RE.match(text, i)
            if not match:
                issues.append(_issue("checks.rule.syntax", line, start_col,
                                     {"expected": "variable name after ?"}))
                i += 1
                column += 1
                continue
            value = match.group(0)
            tokens.append(Token("VAR", value, line, start_col))
            i = match.end()
            column += len(value)
            continue
        if ch == '"':
            start_line, start_col = line, column
            i += 1
            column += 1
            chars: list[str] = []
            while i < len(text):
                c = text[i]
                if c == "\\" and i + 1 < len(text):
                    chars.append(text[i + 1])
                    i += 2
                    column += 2
                    continue
                if c == '"':
                    i += 1
                    column += 1
                    break
                if c == "\n":
                    issues.append(_issue("checks.rule.syntax", start_line, start_col,
                                         {"reason": "unterminated_quote"}))
                    break
                chars.append(c)
                i += 1
                column += 1
            else:
                issues.append(_issue("checks.rule.syntax", start_line, start_col,
                                     {"reason": "unterminated_quote"}))
            tokens.append(Token("NAME", "".join(chars), start_line, start_col))
            continue
        # 关键字 / 普通名称 token：遇到空白、? 或引号结束
        start_col = column
        start = i
        while i < len(text) and text[i] not in " \t\r\n?\"\n":
            i += 1
            column += 1
        value = text[start:i]
        if value in _KEYWORDS:
            tokens.append(Token("KW", value, line, start_col))
        elif value:
            tokens.append(Token("NAME", value, line, start_col))
        else:
            tokens.append(Token("SYMBOL", value, line, start_col))
            i += 1
            column += 1
    tokens.append(Token("EOF", "", line, column))
    return tokens, issues


class _Parser:
    def __init__(self, tokens: list[Token], context: SchemaContext, rule_key: str = ""):
        self.tokens = tokens
        self.pos = 0
        self.context = context
        self.rule_key = rule_key
        self.issues: list[dict] = []

    def peek(self) -> Token:
        return self.tokens[self.pos]

    def take(self) -> Token:
        token = self.tokens[self.pos]
        self.pos += 1
        return token

    def error(self, token: Token, expected: str) -> None:
        issue = _issue("checks.rule.syntax", token.line, token.column, {"expected": expected})
        issue["target"]["id"] = self.rule_key
        self.issues.append(issue)

    def expect_kw(self, value: str) -> bool:
        token = self.peek()
        if token.kind == "KW" and token.value == value:
            self.take()
            return True
        self.error(token, value)
        return False

    def expect_name(self) -> Optional[str]:
        token = self.peek()
        if token.kind == "NAME":
            self.take()
            return token.value
        self.error(token, "name")
        return None

    def expect_var(self) -> Optional[str]:
        token = self.peek()
        if token.kind == "VAR":
            self.take()
            return token.value
        self.error(token, "?variable")
        return None

    def _relation_name(self, raw: str) -> str:
        key = self.context._key(raw)
        canonical = self.context.resolve_relation(raw)
        if canonical:
            return (self.context.relations.get(canonical) or {}).get("name") or raw
        inverse_owner = self.context.inverse_names.get(key)
        if inverse_owner:
            return (self.context.relations.get(inverse_owner) or {}).get("name") or raw
        return raw

    def _inverse_owner_key(self, raw: str) -> Optional[str]:
        return self.context.inverse_names.get(self.context._key(raw))

    def _type_name(self, raw: str) -> str:
        key = self.context.resolve_entity(raw)
        if key:
            return (self.context.entities.get(key) or {}).get("name") or raw
        return raw

    def parse_atom(self) -> Optional[dict]:
        var = self.expect_var()
        if var is None:
            return None
        token = self.peek()
        if token.kind == "KW" and token.value == "是":
            self.take()
            cls = self.expect_name()
            if cls is None:
                return None
            return {"kind": "type", "s": var, "cls": self._type_name(cls)}
        rel = self.expect_name()
        if rel is None:
            return None
        obj = self.expect_var()
        if obj is None:
            return None
        inverse_owner = self._inverse_owner_key(rel)
        if inverse_owner:
            canonical = (self.context.relations.get(inverse_owner) or {}).get("name") or rel
            return {"kind": "rel", "s": obj, "p": canonical, "o": var}
        return {"kind": "rel", "s": var, "p": self._relation_name(rel), "o": obj}

    def parse(self) -> Optional[dict]:
        if not self.expect_kw("IF"):
            return None
        premises = [self.parse_atom()]
        if premises[0] is None:
            return None
        while self.peek().kind == "KW" and self.peek().value == "AND":
            self.take()
            atom = self.parse_atom()
            if atom is None:
                return None
            premises.append(atom)
        if not self.expect_kw("THEN"):
            return None
        conclusion = self.parse_atom()
        if conclusion is None:
            return None
        if self.peek().kind != "EOF":
            self.error(self.peek(), "end of rule")
            return None
        return {"premises": premises, "conclusion": conclusion}


def parse_rule_text(
    text: str, context: SchemaContext, rule_key: str = "",
) -> tuple[Optional[dict], list[dict]]:
    text = str(text or "")
    if len(text) > MAX_RULE_TEXT_CHARS:
        issue = _issue("checks.rule.limits", 1, 1, {"max_chars": MAX_RULE_TEXT_CHARS})
        issue["target"]["id"] = rule_key
        return None, [issue]
    tokens, issues = tokenize(text)
    for issue in issues:
        issue["target"]["id"] = rule_key
    if issues:
        return None, issues
    parser = _Parser(tokens, context, rule_key=rule_key)
    ast = parser.parse()
    return ast, parser.issues


# ── 结构化配置 <-> AST / DSL（纯函数）───────────────────────────────

def _struct_issue(
    code: str, rule_key: str, *, field: str = "", params: Optional[dict] = None,
) -> dict:
    target = {"kind": "rule", "id": rule_key or ""}
    if field:
        target["field"] = field
    out = {"code": code, "severity": "Violation", "target": target}
    if params:
        out["params"] = params
    return out


def _norm_struct_var(raw) -> Optional[str]:
    """接受 `A` / `?A` / `?a`，统一去掉 `?` 后校验合法标识符。"""
    value = str(raw or "").strip()
    if value.startswith("?"):
        value = value[1:]
    if not value or not _IDENT_RE.fullmatch(value):
        return None
    return value


def _struct_relation(context: SchemaContext, raw: str) -> tuple[str, bool, str]:
    """返回 (canonical 关系名, 是否逆关系, 逆关系归属的 canonical 关系名)。"""
    inverse_owner_key = context.inverse_names.get(context._key(raw))
    if inverse_owner_key:
        owner = (context.relations.get(inverse_owner_key) or {}).get("name") or raw
        return owner, True, owner
    key = context.resolve_relation(raw)
    canonical = ((context.relations.get(key) or {}).get("name") or raw) if key else raw
    return canonical, False, canonical


def _structured_atom_to_ast(
    raw, context: SchemaContext, rule_key: str, field: str,
) -> tuple[Optional[dict], list[dict]]:
    issues: list[dict] = []
    if not isinstance(raw, dict):
        issues.append(_struct_issue(
            "checks.rule.syntax", rule_key, field=field, params={"reason": "not_an_object"},
        ))
        return None, issues
    kind = str(raw.get("kind") or "").strip().lower()
    if kind in {"relation", "rel"}:
        subject = _norm_struct_var(raw.get("subject", raw.get("s")))
        obj = _norm_struct_var(raw.get("object", raw.get("o")))
        relation = str(raw.get("relation") or raw.get("p") or "").strip()
        if subject is None or obj is None or not relation:
            issues.append(_struct_issue(
                "checks.rule.syntax", rule_key, field=field,
                params={
                    "reason": "invalid_structured_atom",
                    "atom": {"kind": "relation"},
                },
            ))
            return None, issues
        canonical, is_inverse, _ = _struct_relation(context, relation)
        if is_inverse:
            # 逆关系按既有口径交换两端后归一。
            return {"kind": "rel", "s": obj, "p": canonical, "o": subject}, issues
        return {"kind": "rel", "s": subject, "p": canonical, "o": obj}, issues
    if kind in {"type", "is_a", "isa"}:
        subject = _norm_struct_var(raw.get("subject", raw.get("s")))
        cls_raw = str(raw.get("type") or raw.get("cls") or "").strip()
        if subject is None or not cls_raw:
            issues.append(_struct_issue(
                "checks.rule.syntax", rule_key, field=field,
                params={"reason": "invalid_structured_atom", "atom": {"kind": "type"}},
            ))
            return None, issues
        key = context.resolve_entity(cls_raw)
        cls = ((context.entities.get(key) or {}).get("name") or cls_raw) if key else cls_raw
        return {"kind": "type", "s": subject, "cls": cls}, issues
    issues.append(_struct_issue(
        "checks.rule.syntax", rule_key, field=field,
        params={"reason": "unknown_structured_kind", "kind": kind},
    ))
    return None, issues


def structured_rule_to_ast(
    structured, context: SchemaContext, rule_key: str = "",
) -> tuple[Optional[dict], list[dict]]:
    """结构化配置 → canonical AST（变量不带 `?`，关系/类型做别名与逆关系归一）。"""
    if not isinstance(structured, dict):
        return None, [_struct_issue(
            "checks.rule.syntax", rule_key, field="structured_rule",
            params={"reason": "not_an_object"},
        )]
    issues: list[dict] = []
    premises_raw = structured.get("premises")
    conclusion_raw = structured.get("conclusion")
    if not isinstance(premises_raw, list) or not premises_raw:
        issues.append(_struct_issue(
            "checks.rule.syntax", rule_key, field="structured_rule.premises",
            params={"reason": "missing_or_empty"},
        ))
        premises_raw = []
    premises: list[dict] = []
    for index, atom in enumerate(premises_raw):
        normalized, atom_issues = _structured_atom_to_ast(
            atom, context, rule_key, f"structured_rule.premises[{index}]",
        )
        issues.extend(atom_issues)
        if normalized:
            premises.append(normalized)
    conclusion: Optional[dict] = None
    if not isinstance(conclusion_raw, dict) or not conclusion_raw:
        issues.append(_struct_issue(
            "checks.rule.syntax", rule_key, field="structured_rule.conclusion",
            params={"reason": "missing_or_empty"},
        ))
    else:
        conclusion, atom_issues = _structured_atom_to_ast(
            conclusion_raw, context, rule_key, "structured_rule.conclusion",
        )
        issues.extend(atom_issues)
    if not premises or conclusion is None:
        return None, issues
    return {"premises": premises, "conclusion": conclusion}, issues


def _atom_to_structured(atom: dict) -> Optional[dict]:
    if not isinstance(atom, dict):
        return None
    if atom.get("kind") == "rel":
        return {
            "kind": "relation",
            "subject": f"?{atom.get('s') or ''}",
            "relation": atom.get("p") or "",
            "object": f"?{atom.get('o') or ''}",
        }
    if atom.get("kind") == "type":
        return {
            "kind": "type",
            "subject": f"?{atom.get('s') or ''}",
            "type": atom.get("cls") or "",
        }
    return None


def ast_to_structured(ast: Optional[dict]) -> dict:
    """AST → 结构化配置（变量统一带 `?` 前缀）。"""
    ast = ast if isinstance(ast, dict) else {}
    premises = [
        item for item in (_atom_to_structured(a) for a in (ast.get("premises") or []))
        if item
    ]
    conclusion = _atom_to_structured(ast.get("conclusion") or {}) or {}
    return {"premises": premises, "conclusion": conclusion}


def _quote_name(name: str) -> str:
    text = str(name or "")
    if text and _SAFE_NAME_RE.fullmatch(text) and text not in _KEYWORDS:
        return text
    escaped = (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", " ")
        .replace("\n", " ")
    )
    return f'"{escaped}"'


def _render_var(var) -> str:
    return f"?{str(var or '').strip().lstrip('?')}"


def _render_atom(atom: dict, context: Optional[SchemaContext]) -> str:
    if not isinstance(atom, dict):
        return ""
    if atom.get("kind") == "rel":
        source = atom.get("s")
        target = atom.get("o")
        relation = str(atom.get("p") or "")
        if context is not None:
            inverse_owner_key = context.inverse_names.get(context._key(relation))
            if inverse_owner_key:
                source, target = target, source
                relation = (
                    context.relations.get(inverse_owner_key) or {}
                ).get("name") or relation
            else:
                key = context.resolve_relation(relation)
                if key:
                    relation = (context.relations.get(key) or {}).get("name") or relation
        return f"{_render_var(source)} {_quote_name(relation)} {_render_var(target)}"
    if atom.get("kind") == "type":
        source = atom.get("s")
        cls = str(atom.get("cls") or "")
        if context is not None:
            key = context.resolve_entity(cls)
            if key:
                cls = (context.entities.get(key) or {}).get("name") or cls
        return f"{_render_var(source)} 是 {_quote_name(cls)}"
    return ""


def render_rule_text(ast: dict, context: Optional[SchemaContext] = None) -> str:
    """AST → 合法 DSL v1 文本（处理引号/转义/关键字/逆关系归一）。"""
    ast = ast if isinstance(ast, dict) else {}
    premises = [
        _render_atom(atom, context) for atom in (ast.get("premises") or [])
    ]
    conclusion = _render_atom(ast.get("conclusion") or {}, context)
    return f"IF {' AND '.join(premises)} THEN {conclusion}"


__all__ = [
    "MAX_RULE_TEXT_CHARS",
    "ast_to_structured",
    "parse_rule_text",
    "render_rule_text",
    "structured_rule_to_ast",
    "tokenize",
]
