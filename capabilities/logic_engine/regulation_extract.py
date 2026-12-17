"""规制抽取：分段、prompt、响应解析（执行计划 §5.4）。

三段都是纯函数，不碰网络与数据库：

- `split_regulation_text` 按「条 / 章 / 标题 / 段落」切段并合并过短段
- `build_extraction_prompt` 生成 prompt（必须带 fact 类型与谓词白名单）
- `parse_extraction_response` 把模型输出解析成规则草稿，非法条目进 issues 而不是静默丢
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from .fact_catalog import FactCatalog
from .ruleset_ir import ACTIONS, MISSING_POLICIES, PREDICATES

PROMPT_VERSION = "reg-extract-v1"
MAX_FACTS_IN_PROMPT = 160

_CLAUSE_RE = re.compile(r"^(?:第[一二三四五六七八九十百零〇\d]+[条章节]|#{1,6}\s)")
_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


@dataclass(frozen=True)
class Chunk:
    index: int
    anchor: str
    text: str


def split_regulation_text(
    text: str, *, max_chars: int = 1800, min_chars: int = 200,
) -> list[Chunk]:
    """按条 / 章 / 标题切段；过短的段并入下一段，避免一段里只有一个标题。"""
    lines = [line.rstrip() for line in (text or "").splitlines()]
    blocks: list[tuple[str, list[str]]] = []
    anchor = ""
    buffer: list[str] = []

    def flush() -> None:
        nonlocal anchor, buffer
        body = "\n".join(buffer).strip()
        if body:
            blocks.append((anchor, list(buffer)))
        anchor, buffer = "", []

    for line in lines:
        if _CLAUSE_RE.match(line.strip()):
            flush()
            anchor = line.strip()[:60]
            buffer = [line]
            continue
        buffer.append(line)
    flush()

    chunks: list[Chunk] = []
    pending: list[tuple[str, list[str]]] = []
    for item in blocks:
        pending.append(item)
        joined = "\n".join("\n".join(lines) for _a, lines in pending).strip()
        if len(joined) >= min_chars:
            chunks.append(Chunk(index=len(chunks), anchor=pending[0][0], text=joined))
            pending = []
    if pending:
        joined = "\n".join("\n".join(lines) for _a, lines in pending).strip()
        if chunks and len(joined) < min_chars:
            last = chunks.pop()
            chunks.append(Chunk(index=last.index, anchor=last.anchor, text=last.text + "\n" + joined))
        elif joined:
            chunks.append(Chunk(index=len(chunks), anchor=pending[0][0], text=joined))

    expanded: list[Chunk] = []
    for chunk in chunks:
        if len(chunk.text) <= max_chars:
            expanded.append(Chunk(index=len(expanded), anchor=chunk.anchor, text=chunk.text))
            continue
        for start in range(0, len(chunk.text), max_chars):
            expanded.append(Chunk(
                index=len(expanded),
                anchor=f"{chunk.anchor}#{start // max_chars + 1}",
                text=chunk.text[start:start + max_chars],
            ))
    return expanded


def _fact_lines(catalog: FactCatalog) -> str:
    entries = sorted(catalog.entries, key=lambda item: item.path)[:MAX_FACTS_IN_PROMPT]
    rows: list[str] = []
    for entry in entries:
        title = f" {entry.title}" if entry.title else ""
        rows.append(f"- {entry.path} ({entry.value_type}){title}")
    return "\n".join(rows)


def build_extraction_prompt(catalog: FactCatalog, *, chunk_text: str, scope: str) -> list[dict]:
    """构造抽取 prompt。事实清单与谓词白名单是硬约束，缺一项模型就会编造路径。"""
    predicates = ", ".join(PREDICATES)
    actions = " | ".join(ACTIONS)
    missing = " | ".join(MISSING_POLICIES)
    system = (
        "你是规制规则抽取器。把规制条文转成可确定性执行的规则（纯数据 IR），不要写代码。\n"
        "只允许使用下列事实路径（不在清单里的路径一律不许引用）：\n" + _fact_lines(catalog) + "\n"
        f"只允许使用这些谓词：{predicates}\n"
        f"action 只能取 {actions}；missing_fact 只能取 {missing}\n"
        "事实路径语义参考：exists / missing 判存在；gt/gte/lt/lte/range 只能用于 number；"
        "boolean 只能用于 boolean；date_before/date_after 只能用于 date；"
        "all/any/not 必须写成 {\"predicate\": \"all\", \"checks\": [子检查...]}，"
        "不要把它们放进 args（args 只用于非逻辑谓词）。\n"
        "输出严格 JSON：{\"rules\": [...], \"unsupported\": [...]}。"
        "每条 rule 形如 {id, title, action, missing_fact, minimum_confidence, evidence[],"
        " rule_source{quote, locator}, check{predicate, args[], params}, when[],"
        " extraction_confidence}。extraction_confidence 是对**本条规则是否忠实表达条款**的"
        "自评（0~1），拿不准就给低分；它只用于人工审阅排序，不参与任何判定。"
        "args 里引用事实写 {\"fact\": \"路径\"}，写死常量写 {\"literal\": 值}。"
        # 真标准里反复出现「evidence 写了 check 没引用的事实」，发布门禁会拦成
        # evidence_unreferenced。宁可少写一条证据，也不要让规则因证据对不上而发不出去。
        "evidence 必须是 check **实际引用过**的事实路径（递归含 all/any/not 的 checks[]），"
        "写进去但 check 没引用的事实会被发布门禁拒绝；不确定就少写。无法用上述谓词表达的条款，"
        "放到 unsupported 并给出 reason，不要硬凑。"
        # 真标准原文里反复出现同一个错误：模型想让条款「转人工」时，把 action 值
        # 当成谓词写进 check（check.predicate = manual_review）。那不是谓词，必须显式否掉。
        "注意：pass / reject / manual_review / not_applicable 是 action 的取值，"
        "**不是谓词**，绝不能写进 check.predicate 或 checks[].predicate。"
        "要让某条规则在无法判定时转人工，用 missing_fact: manual_review，check 仍然写真实谓词；"
        "若整条条款压根给不出谓词，就放进 unsupported。"
        # 恒真规则由 validate_ruleset 的 rule_tautology 兜底；prompt 里说清楚能少产出几条「永远放行」的规则。
        "不要产出永远放行的规则：action=pass 且 missing_fact=pass 且检查是否定式，"
        "这种组合在任何输入下都只会给 pass，等于不生效；这类条款按 unsupported 记账，"
        "或者把 action 改成 reject、missing_fact 改成 manual_review，让它真能拦住东西。"
    )
    user = f"领域：{scope}\n规制条文：\n{chunk_text}"
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def _strip_fence(raw: str) -> str:
    return _FENCE_RE.sub("", raw or "").strip()


def _extract_json_object(text: str) -> str:
    """从模型输出里抠出第一个完整 JSON 对象（模型常在前后加解释性文字）。"""
    start = text.find("{")
    if start < 0:
        return text
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start:index + 1]
    return text[start:]


def _fact_paths(check: Any) -> set[str]:
    paths: set[str] = set()
    if not isinstance(check, dict):
        return paths
    for arg in check.get("args") or []:
        if isinstance(arg, dict) and arg.get("fact"):
            paths.add(str(arg["fact"]))
    for child in check.get("checks") or []:
        paths |= _fact_paths(child)
    return paths


def _valid_check(check: Any, allowed: set[str]) -> tuple[bool, str]:
    if not isinstance(check, dict):
        return False, "check 不是对象"
    predicate = check.get("predicate")
    if predicate in ACTIONS:
        # 模型把 action 取值当谓词写进了 check —— 语义上是「这条要靠人判」，
        # 归到 unsupported 比记一条 invalid 更准确（规则本身没坏，只是不该自动判）。
        return False, f"__action_as_predicate__:{predicate}"
    if predicate not in PREDICATES:
        return False, f"谓词不在白名单: {predicate}"
    for path in _fact_paths(check):
        if path not in allowed:
            return False, f"事实路径不在 catalog: {path}"
    for child in check.get("checks") or []:
        ok, reason = _valid_check(child, allowed)
        if not ok:
            return False, reason
    return True, ""


def parse_extraction_response(
    raw_text: str, catalog: FactCatalog,
) -> tuple[list[dict], list[dict]]:
    """解析模型输出。返回 (合法规则, 问题清单)；问题不抛异常，逐条带原因。"""
    issues: list[dict] = []
    text = _strip_fence(raw_text)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        candidate = _extract_json_object(text)
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError:
            return [], [{
                "code": "response_not_json",
                "message": f"模型输出不是合法 JSON: {exc}",
                "raw_preview": (raw_text or "")[:300],
            }]

    if not isinstance(payload, dict):
        return [], [{"code": "response_shape", "message": "模型输出顶层必须是对象"}]

    for item in payload.get("unsupported") or []:
        issues.append({
            "code": "unsupported_clause",
            "message": str((item or {}).get("reason") or "条款无法用 IR 表达"),
            "quote": str((item or {}).get("quote") or "")[:200],
        })

    allowed = set(catalog.allowed_paths())
    rules: list[dict] = []
    for index, rule in enumerate(payload.get("rules") or []):
        if not isinstance(rule, dict):
            issues.append({"code": "rule_shape", "index": index, "message": "规则不是对象"})
            continue
        ok, reason = _valid_check(rule.get("check"), allowed)
        if not ok:
            if reason.startswith("__action_as_predicate__:"):
                # 模型把 action 当谓词：条款本身是「要靠人判」，按 unsupported 记账更准确。
                predicate = reason.split(":", 1)[1]
                issues.append({
                    "code": "unsupported_clause",
                    "index": index,
                    "rule_id": rule.get("id"),
                    "message": f"模型把 action 取值 {predicate} 当谓词使用，该条款需人工判定",
                })
                continue
            issues.append({
                "code": "rule_invalid",
                "index": index,
                "rule_id": rule.get("id"),
                "message": reason,
            })
            continue
        action_value = rule.get("action")
        if action_value not in ACTIONS:
            issues.append({"code": "rule_invalid", "index": index, "rule_id": rule.get("id"),
                           "message": f"action 非法: {action_value}"})
            continue
        missing_fact = rule.get("missing_fact")
        if missing_fact not in MISSING_POLICIES:
            issues.append({"code": "rule_invalid", "index": index, "rule_id": rule.get("id"),
                           "message": f"missing_fact 非法或缺失: {missing_fact}"})
            continue
        # 抽取自评单独规范化：越界/非数值一律当"没给"，绝不让它进 ruleset payload
        confidence = rule.get("extraction_confidence")
        if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
            rule["extraction_confidence"] = max(0.0, min(1.0, float(confidence)))
        else:
            rule.pop("extraction_confidence", None)
        rules.append(rule)

    return rules, issues
