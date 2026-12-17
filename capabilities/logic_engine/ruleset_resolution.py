"""唯一的可执行规则集解析入口（Phase 2）。

见 `docs/ontology/jonex-logic-rule-management-release-design.md` D3/D4：
审查捕获、审查执行、断言运行、规则预览都必须引用同一份解析结果，
不允许各自用"最近发布的那一份规制"或临时合并结果。

解析口径：
  · KB 下全部已发布规制按 rule_id 分组
  · 单一来源 → 采用；多来源语义相同 → 去重
  · 多来源语义不同：标题相同 = 同一规则的两版 → 冲突（需裁决）；
    标题不同 = 跨规制 ID 重名 → 各自加来源后缀保留（不是冲突，不能丢规则）
  · 冲突已人工裁决 → 采用被裁决的来源；未裁决 → 阻断（不静默挑一个）
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from typing import Any, Optional

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import ResourceConflictError, ResourceNotFoundError

from .models.rule_selection import LogicRuleSelection
from .ruleset_ir import RuleSet, load_ruleset


def check_fingerprint(check) -> dict:
    """检查子树的规范化表示：只含影响求值的字段，用于执行语义比较。"""
    return {
        "predicate": check.predicate,
        "args": [
            {"kind": arg.kind, "fact": arg.fact, "literal": arg.literal, "ref": arg.ref}
            for arg in check.args
        ],
        "params": dict(check.params or {}),
        "checks": [check_fingerprint(child) for child in check.checks],
    }


def candidates_hash(entries: list) -> str:
    """候选集合的指纹：来源集合或任一候选内容变化，这个值就变 → 旧裁决失效。

    ⚠️ 身份只认 `regulation_id`，**不能拿 release 行 id 顶上**：release 每发布一次就换一个
    新行 id，用它当身份等于「把内容一字未改的规制再发一遍，也会把人工裁决全部作废」。
    内容到底变没变，由下文的 `fingerprint` 判定 —— 那才是执行语义。
    """
    payload = sorted(
        f"{entry['regulation_id']}:{entry['fingerprint']}" for entry in entries
    )
    return hashlib.sha256("|".join(payload).encode("utf-8")).hexdigest()


def fingerprint_hash(fingerprint: str) -> str:
    return hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()


def execution_fingerprint(rule) -> str:
    """规则的执行指纹（D5 execution_hash 的等价物）：只含影响求值结果的字段。"""
    payload = {
        "predicate": rule.check.predicate,
        "check": check_fingerprint(rule.check),
        "when": [check_fingerprint(item) for item in rule.when],
        "action": rule.action,
        "missing_fact": rule.missing_fact,
        "minimum_confidence": rule.minimum_confidence,
        "enabled": rule.enabled,
        "evidence": sorted(rule.evidence),
    }
    return json.dumps(payload, sort_keys=True, ensure_ascii=False)


def _fact_paths(check) -> set[str]:
    """递归收集 check 引用的事实路径（与校验器同一口径：args 里 kind=fact 的项）。"""
    paths: set[str] = set()
    for arg in check.args:
        if arg.kind == "fact" and arg.fact:
            paths.add(arg.fact)
    for child in check.checks:
        paths |= _fact_paths(child)
    return paths


def _cluster_by_shared_facts(entries: list[dict]) -> list[list[dict]]:
    """按"引用事实是否相交"把同 ID 的候选分成连通块（并查集）。

    返回顺序确定：块内按 regulation_id 排序，块间按首个 regulation_id 排序 ——
    谁保留原 ID 必须与来源顺序无关，否则同一批来源会算出不同的 ruleset_hash。
    """
    ordered = sorted(entries, key=lambda item: item["regulation_id"])
    facts = [_fact_paths(entry["rule"].check) for entry in ordered]
    parent = list(range(len(ordered)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    for left in range(len(ordered)):
        for right in range(left + 1, len(ordered)):
            if facts[left] & facts[right]:
                parent[find(right)] = find(left)

    blocks: dict[int, list[dict]] = {}
    for index, entry in enumerate(ordered):
        blocks.setdefault(find(index), []).append(entry)
    return [blocks[key] for key in sorted(blocks)]


def merge_source_payloads(
    sources_pool: list[dict],
    chosen: dict,
    *,
    knowledge_base_id: str,
    scope: str,
    allow_conflicts: bool = True,
) -> dict:
    """纯合并：来源池 → 唯一可执行规则集。数据库读取与它无关，便于双算比对。"""
    grouped: dict[str, list[dict]] = {}
    for source in sources_pool:
        try:
            ruleset = load_ruleset(source["payload"])
        except Exception:
            continue
        for rule in ruleset.rules:
            grouped.setdefault(rule.id, []).append({
                "regulation_id": source["regulation_id"],
                "release_id": source["source_id"],
                "regulation_name": source["name"],
                "rule": rule,
                "fingerprint": execution_fingerprint(rule),
            })

    # 规则 ID 只在**单份规制内**唯一，跨规制重名是常态而非冲突：
    # GB28050 抽出的 R1 与 GB7718 的 R1 是两条毫不相干的规则，按 ID 归并会把它们
    # 判成"同一规则的两个版本"，人只能在两个无关规则里二选一，另一条被静默丢弃。
    # 判据：同名 + 多指纹 + **标题不同** → 视为不同规则，各自加来源后缀保留下来；
    #       同名 + 多指纹 + 标题相同 → 才是同一规则的两版，仍需人工裁决。
    renamed: list[dict] = []
    for rule_id, entries in list(grouped.items()):
        if len({entry["fingerprint"] for entry in entries}) < 2:
            continue
        # 按"引用了同一批事实"把候选分成连通块：同一件事的不同写法互为竞争（真冲突），
        # 引用完全不相干事实的，只是恰好重名（不同规则）。
        blocks = _cluster_by_shared_facts(entries)
        if len(blocks) < 2:
            continue
        grouped.pop(rule_id)
        for index, block in enumerate(blocks):
            if index == 0:
                # 首个块保留原 ID，继续走"去重 or 冲突"的老路径
                grouped[rule_id] = block
                continue
            for entry in block:
                new_id = f"{rule_id}@{entry['regulation_id'][:8]}"
                entry["rule"] = replace(entry["rule"], id=new_id)
                grouped.setdefault(new_id, []).append(entry)
                renamed.append({
                    "original_rule_id": rule_id,
                    "new_rule_id": new_id,
                    "regulation_id": entry["regulation_id"],
                })

    merged_rules: list = []
    conflicts: list[dict] = []
    unresolved: list[str] = []
    sources: list[dict] = []
    for rule_id, entries in sorted(grouped.items()):
        fingerprints = {entry["fingerprint"] for entry in entries}
        if len(fingerprints) == 1:
            # 唯一来源，或语义完全一致 → 去重采用（保留全部来源信息）
            merged_rules.append(entries[0]["rule"])
            sources.append({
                "rule_id": rule_id,
                "regulation_id": entries[0]["regulation_id"],
                "source_ids": [entry["regulation_id"] for entry in entries],
                "deduplicated": len(entries) > 1,
            })
            continue

        # 裁决有效性：候选集 hash 与所选候选指纹都必须对得上，否则视为失效（Phase 4 / D4）
        selection = chosen.get(rule_id)
        current_candidates_hash = candidates_hash(entries)
        stale_reason = ""
        winner = None
        if selection is not None:
            if (selection.candidate_set_hash or "") != current_candidates_hash:
                stale_reason = "候选集合已变化，原裁决失效"
            else:
                selected_fingerprint = selection.selected_fingerprint or ""
                winner = next(
                    (
                        entry
                        for entry in entries
                        if entry["regulation_id"] == (selection.regulation_id or "")
                        and fingerprint_hash(entry["fingerprint"]) == selected_fingerprint
                    ),
                    None,
                )
                if winner is None:
                    stale_reason = "所选候选内容已变化，原裁决失效"
        conflicts.append({
            "rule_id": rule_id,
            "title": entries[0]["rule"].title,
            "candidates": [
                {
                    "regulation_id": entry["regulation_id"],
                    "regulation_name": entry["regulation_name"],
                    "action": entry["rule"].action,
                    "predicate": entry["rule"].check.predicate,
                    "fingerprint": entry["fingerprint"][:16],
                    "fingerprint_full": entry["fingerprint"],
                }
                for entry in entries
            ],
            "selected_regulation_id": (selection.regulation_id if selection else "") or "",
            "candidates_hash": current_candidates_hash,
            "resolved": winner is not None,
            "stale_reason": stale_reason,
        })
        if winner is None:
            unresolved.append(rule_id)
            continue
        merged_rules.append(winner["rule"])
        sources.append({
            "rule_id": rule_id,
            "regulation_id": winner["regulation_id"],
            "source_ids": [entry["regulation_id"] for entry in entries],
            "deduplicated": False,
            "resolved_by": "human_selection",
        })

    if unresolved and not allow_conflicts:
        raise ResourceConflictError(
            message=f"存在未裁决的规则冲突（{len(unresolved)} 条），请先在规则管理中选定来源规制",
            details={"knowledge_base_id": knowledge_base_id, "unresolved": unresolved[:50]},
        )

    merged = RuleSet(
        id=f"kb:{knowledge_base_id}",
        version=1,
        status="published",
        rules=tuple(merged_rules),
    )
    payload = merged.to_dict() if hasattr(merged, "to_dict") else None
    if payload is None:
        from .ruleset_ir import ruleset_to_dict

        payload = ruleset_to_dict(merged)
    return {
        "ruleset": merged,
        "payload": payload,
        "ruleset_hash": merged.hash(),
        "ruleset_id": f"kb:{knowledge_base_id}",
        "scope": scope,
        "regulation_count": len({source["regulation_id"] for source in sources_pool}),
        "rule_count": len(merged_rules),
        "conflicts": conflicts,
        "unresolved": unresolved,
        "sources": sources,
        # 重名改名记录：告诉审核"这条规则原来的 ID 是什么、为什么改了"
        "renamed": renamed,
    }
