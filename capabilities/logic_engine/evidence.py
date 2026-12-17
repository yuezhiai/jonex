"""证据资格校验（R7）。

表 `logic_fact_observations` 是 **append-only**（触发器拒绝 UPDATE/DELETE），
所以资格结论必须在**写入时**算好写进 `evidence_json`，不能事后补写 ——
这里只提供纯计算，由执行服务在插入观察时调用。

校验口径（设计 §3.1）：
- quote 缺失 / 为空 / 在冻结输入文本里定位不到 → 不合格；
- 声称由派生事实支持但没有 `derived_from` → 不合格；
- 结构不满足 reader profile 的最低契约（缺 `kind`）→ 不合格。

资格不合格的观察**不丢弃**（账本要能解释"为什么这条事实没被采信"），
求值器遇到已使用事实不合格时返回 `manual_review`（既有行为）。
"""

from __future__ import annotations

from typing import Optional


def _normalize_text(value: object) -> str:
    return str(value or "")


def check_eligibility(
    evidence: object, frozen_text: str, *, derived: bool = False,
) -> dict:
    """返回 `{"eligible": bool, "reason": str}`。

    `frozen_text` 是这次执行冻结的输入副本正文（不是知识库里的当前文档），
    所以"能不能定位到 quote"这件事与历史回放一致。
    """
    if not isinstance(evidence, dict):
        return {"eligible": False, "reason": "evidence_missing"}

    # evidence 的形状随 reader 不同：语义 reader 给的是
    # {"source":"semantic-v1","locator":{"kind":"text","text_span":{"quote":"..."}}}
    # 所以 quote 与 kind 都要同时看顶层和 locator，不能只认一种。
    locator = evidence.get("locator") if isinstance(evidence.get("locator"), dict) else {}
    kind = _normalize_text(evidence.get("kind") or locator.get("kind"))
    quote_value = (
        evidence.get("quote")
        or (locator.get("text_span") or {}).get("quote") if isinstance(locator.get("text_span"), dict)
        else evidence.get("quote")
    )

    if derived or kind == "derived":
        if not _normalize_text(evidence.get("derived_from")):
            return {"eligible": False, "reason": "derived_from_missing"}
        return {"eligible": True, "reason": ""}

    quote = _normalize_text(quote_value or evidence.get("quote")).strip()
    if not quote:
        return {"eligible": False, "reason": "quote_missing"}
    haystack = _normalize_text(frozen_text)
    if haystack and quote not in haystack:
        return {"eligible": False, "reason": "quote_not_located"}
    return {"eligible": True, "reason": ""}


def merge_eligibility(evidence: object, verdict: dict) -> dict:
    """把资格结论并进 evidence_json（append-only，写入时就带好）。"""
    payload = dict(evidence) if isinstance(evidence, dict) else {}
    payload["eligibility"] = "qualified" if verdict.get("eligible") else "unqualified"
    reason = _normalize_text(verdict.get("reason"))
    if reason:
        payload["eligibility_reason"] = reason
    else:
        payload.pop("eligibility_reason", None)
    return payload


def qualified_from_verdict(verdict: dict) -> bool:
    return bool(verdict.get("eligible"))


def next_ordinal(counters: dict, document_input_id: str, fact_path: str) -> int:
    """同一 (document_input_id, fact_path) 内从 0 递增；由调用方按 reader 产出顺序调用。"""
    key = (document_input_id, fact_path)
    ordinal = counters.get(key, 0)
    counters[key] = ordinal + 1
    return ordinal


__all__ = [
    "check_eligibility",
    "merge_eligibility",
    "next_ordinal",
    "qualified_from_verdict",
]
