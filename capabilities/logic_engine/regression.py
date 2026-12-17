"""抽取回归评分：拿基准集量抽取质量（执行计划 §5.4 第 8 步）。

规则 id 由模型生成，不能直接比对；比对用**签名**：一条规则的判定语义由
「谓词 + 引用的事实集合」决定，签名相同的规则视为同一件事。
"""

from __future__ import annotations

from .ruleset_ir import Check, Rule, RuleSet


def _check_signature(check: Check) -> str:
    facts = sorted(
        arg.fact for arg in check.args if arg.kind == "fact" and arg.fact
    )
    children = sorted(_check_signature(item) for item in check.checks)
    joined = ",".join(facts)
    base = f"{check.predicate}({joined})"
    if children:
        base += "{" + ";".join(children) + "}"
    return base


def rule_signature(rule: Rule) -> str:
    return _check_signature(rule.check)


def score_extraction(expected: RuleSet, extracted: RuleSet) -> dict:
    """字段级对齐：召回看基准有多少被覆盖，精度看抽出来的有多少落在基准里。"""
    expected_sigs = [rule_signature(rule) for rule in expected.rules]
    extracted_sigs = [rule_signature(rule) for rule in extracted.rules]

    remaining = list(extracted_sigs)
    matched = 0
    missing_ids: list[str] = []
    for rule, signature in zip(expected.rules, expected_sigs):
        if signature in remaining:
            remaining.remove(signature)
            matched += 1
        else:
            missing_ids.append(rule.id)

    matched_extracted = len(extracted_sigs) - len(remaining)
    extra_ids = [
        rule.id
        for rule, signature in zip(extracted.rules, extracted_sigs)
        if signature in remaining
    ]

    recall = matched / len(expected_sigs) if expected_sigs else 0.0
    precision = matched_extracted / len(extracted_sigs) if extracted_sigs else 0.0
    return {
        "expected_rules": len(expected_sigs),
        "extracted_rules": len(extracted_sigs),
        "matched": matched,
        "recall": round(recall, 4),
        "precision": round(precision, 4),
        "missing_rule_ids": missing_ids,
        "extra_rule_ids": extra_ids,
    }
