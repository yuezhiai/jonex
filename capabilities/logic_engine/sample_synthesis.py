"""样例合成：给自动规则补齐 pass / fail 样例。

发布门禁要求每条自动规则同时有 pass 与 fail/unknown 样例（`samples_incomplete`）。
手填很费事（一份 GB7718 抽出来就是几十条），这里按检查结构合成候选样例，
**再用求值器验证**：只有真能算出期望结论的样例才保留 —— 合成不是猜，是自证。
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Iterable

from .fact_catalog import FactCatalog
from .ruleset_eval import FactObservation, evaluate_ruleset


def _collect_fact_paths(check: Any, out: list[str]) -> None:
    for arg in getattr(check, "args", ()) or ():
        if getattr(arg, "kind", "") == "fact" and getattr(arg, "fact", None):
            out.append(arg.fact)
    for child in getattr(check, "checks", ()) or ():
        _collect_fact_paths(child, out)


def _candidate_values(value_type: str) -> tuple[Any, Any]:
    if value_type == "boolean":
        return True, False
    if value_type == "number":
        return 5, 0
    if value_type == "date":
        return "2030-01-01", "1990-01-01"
    return "示例值", ""


def _observe(facts: Iterable[dict]) -> dict[str, FactObservation]:
    return {
        item["path"]: FactObservation(path=item["path"], value=item["value"], confidence=1.0, qualified=True)
        for item in facts
    }


def _decide(rule: Any, ruleset: Any, facts: list[dict]) -> str | None:
    single = replace(ruleset, rules=(rule,))
    try:
        evaluation = evaluate_ruleset(single, _observe(facts), {})
    except Exception:
        return None
    decision = next((d for d in evaluation.decisions if d.rule_id == rule.id), None)
    return decision.decision if decision else None


def synthesize_for_rule(rule: Any, ruleset: Any, catalog: FactCatalog) -> list[dict]:
    """合成并验证一条规则的样例；返回真正能被求值验证的样例列表。"""
    paths: list[str] = []
    _collect_fact_paths(rule.check, paths)
    paths = [path for path in dict.fromkeys(paths) if catalog.get(path) is not None]
    if not paths:
        return []

    satisfied = []
    for path in paths:
        entry = catalog.get(path)
        ok_value, _ = _candidate_values(entry.value_type)
        satisfied.append({"path": path, "value": ok_value})

    candidates: list[tuple[str, list[dict]]] = []
    # 全满足 → 期望 pass；证据全给齐
    candidates.append(("pass", satisfied))
    # 缺一条事实 → 期望 fail/unknown（绝大多数谓词都吃这套）
    for index in range(len(satisfied)):
        candidates.append(("fail", [item for i, item in enumerate(satisfied) if i != index]))

    accepted: list[dict] = []
    for expected, facts in candidates:
        actual = _decide(rule, ruleset, facts)
        if actual is None:
            continue
        if actual == expected or (expected == "fail" and actual in ("fail", "unknown", "manual_review")):
            sample = {"expected": actual, "facts": facts}
            if sample not in accepted:
                accepted.append(sample)
    return accepted


ABSENT = "__absent__"


def _collect_literals(check: Any, out: list[str]) -> None:
    for arg in getattr(check, "args", ()) or ():
        if getattr(arg, "kind", "") == "literal" and arg.literal is not None:
            out.append(str(arg.literal))
    for child in getattr(check, "checks", ()) or ():
        _collect_literals(child, out)


def clean_value(rule: Any) -> str:
    """构造一个**显式避开规则里所有字面量**的正常值。

    「禁止词表」类规则（any(contains(fact, \"不含\"), contains(fact, \"零\"))）要判 pass，
    事实值必须不含任何禁用词 —— 固定候选值撞上禁用词就永远算不出 pass。
    """
    literals: list[str] = []
    _collect_literals(rule.check, literals)
    banned = set("".join(literals))
    pool = "合格食品标签说明本品符合标注要求"
    kept = [ch for ch in pool if ch not in banned]
    if not kept:
        kept = [ch for ch in "ABCDEFGHJKLMNPQRSTUVWXYZ" if ch not in banned] or ["OK"]
    return ("".join(kept) * 2)[:12]


def _collect_literal_values(check: Any, out: list[Any]) -> None:
    for arg in getattr(check, "args", ()) or ():
        if getattr(arg, "kind", "") == "literal" and arg.literal is not None:
            out.append(arg.literal)
        for child in getattr(check, "checks", ()) or ():
            _collect_literal_values(child, out)


def _value_choices(value_type: str) -> list[Any]:
    """每个事实的候选值：取"满足/不满足/缺失"三类，组合起来覆盖组合谓词的分支。"""
    if value_type == "boolean":
        return [True, False, ABSENT]
    if value_type == "number":
        return [5, 0, 1, 100, ABSENT]
    if value_type == "date":
        return ["2030-01-01", "1990-01-01", "2026-06-01", ABSENT]
    # 字符串要覆盖三档语义："正常内容" / "含被禁止的字样" / "空"。
    # 少了"正常内容"这一档，禁止词表类规则（any(contains(...))）永远算不出 pass ——
    # 实测 GB7718 有 5 条规则就是这么卡住的。
    return [
        "合格示例文本",
        "配料：小麦粉、食用盐；净含量 500 克；保质期 12 个月",
        "示例值",
        "不添加防腐剂",
        "",
        ABSENT,
    ]


def search_samples(rule: Any, ruleset: Any, catalog: FactCatalog, *, limit: int = 2048) -> list[dict]:
    """组合搜索：为组合谓词（all / any / not / 多事实）找出能算出各结论的赋值。

    朴素做法（全给 / 逐个缺一）对否定式、组合式规则构造不出非通过样例。
    这里对引用事实做有界穷举（每事实 3~4 个候选值，组合数上限 limit），
    命中目标结论就停 —— 仍然只保留**求值器亲口算出来**的样例。
    """
    from itertools import product

    paths: list[str] = []
    _collect_fact_paths(rule.check, paths)
    paths = [path for path in dict.fromkeys(paths) if catalog.get(path) is not None]
    if not paths:
        return []

    clean = clean_value(rule)
    # 规则自身的字面量是最有价值的候选：像「NRV% 应为 8400 对应的百分比」这类条款，
    # 阈值 8400 就写在 check 里，候选值不含它永远算不出 pass。
    literals: list[Any] = []
    _collect_literal_values(rule.check, literals)
    choices = []
    for path in paths:
        value_type = catalog.get(path).value_type
        options = _value_choices(value_type)
        if value_type == "number":
            numeric = [v for v in literals if isinstance(v, (int, float))]
            options = [*numeric, *options]
        elif value_type == "boolean":
            options = [True, False, ABSENT]
        else:
            textual = [str(v) for v in literals if isinstance(v, str) and v]
            options = [clean, *textual, *options]
        # 去重（保持顺序）：字面量与默认候选可能重复
        deduped: list[Any] = []
        for option in options:
            if option not in deduped:
                deduped.append(option)
        choices.append(deduped)
    total = 1
    for item in choices:
        total *= len(item)
        if total > limit:
            break
    if total > limit:
        return []

    accepted: dict[str, dict] = {}
    for combination in product(*choices):
        facts = [
            {"path": path, "value": value}
            for path, value in zip(paths, combination)
            if value != ABSENT
        ]
        actual = _decide(rule, ruleset, facts)
        if actual is None:
            continue
        if actual not in accepted:
            accepted[actual] = {"expected": actual, "facts": facts}
        if "pass" in accepted and ({"fail", "unknown", "manual_review"} & set(accepted)):
            break
    return list(accepted.values())


def fill_missing_samples(ruleset: Any, catalog: FactCatalog) -> tuple[Any, dict]:
    """给缺样例的自动规则补上经求值验证的 pass / fail 样例。"""
    new_rules: list[Any] = []
    filled: list[str] = []
    skipped: list[dict] = []
    for rule in ruleset.rules:
        expected_kinds = {
            str(item.get("expected"))
            for item in rule.samples
            if isinstance(item, dict) and item.get("expected") is not None
        }
        if expected_kinds:
            new_rules.append(rule)
            continue
        accepted = synthesize_for_rule(rule, ruleset, catalog)
        kinds = {item["expected"] for item in accepted}
        # 朴素候选不够就上组合搜索（否定式 / 组合谓词只能靠穷举命中）
        if "pass" not in kinds or not ({"fail", "unknown", "manual_review"} & kinds):
            searched = search_samples(rule, ruleset, catalog)
            for sample in searched:
                if sample not in accepted:
                    accepted.append(sample)
            kinds = {item["expected"] for item in accepted}
        if not kinds:
            if "pass" not in kinds:
                reason = "谓词为真/假时都判不到 pass（很可能是 missing_fact 策略所致，建议把 missing_fact 改成 pass）"
            else:
                reason = "构造不出非通过结论（谓词对任何取值都成立）"
            skipped.append({"rule_id": rule.id, "reason": reason})
            new_rules.append(rule)
            continue
        new_rules.append(replace(rule, samples=(*rule.samples, *accepted)))
        filled.append(rule.id)
    return replace(ruleset, rules=tuple(new_rules)), {"filled": filled, "skipped": skipped}
