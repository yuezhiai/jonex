"""文档 reader：把文本变成 `FactObservation`（执行计划 §6.1）。

首版只做**确定性标签读取**（`标签: 值` / `标题：值`），因为：

- 它能给出可验证的 text_span 证据（quote + 偏移），不需要模型；
- 它让「事实 → 规则 → 结论」这条链在没有 VLM 的环境里也能端到端跑通。

reader 不决定 document/version/evidence 归属：这些 identity 由服务层注入（§6.1）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from .fact_catalog import FactCatalog
from .ruleset_eval import FactObservation

READER_PROFILE_HASH = "labeled-text-v1"

_LINE_RE = re.compile(r"^\s*(?P<label>[^:：]{1,40})[:：]\s*(?P<value>.+?)\s*$")


@dataclass(frozen=True)
class ReaderResult:
    observations: tuple[FactObservation, ...]
    evidence: tuple[dict, ...]
    skipped: tuple[dict, ...] = ()


def _normalize_label(label: str) -> str:
    return re.sub(r"\s+", "", label or "")


def _coerce(value: str, value_type: str):
    text = value.strip()
    if value_type == "number":
        try:
            return float(text)
        except ValueError:
            return None
    if value_type == "boolean":
        lowered = text.lower()
        if lowered in ("是", "true", "yes", "有", "1"):
            return True
        if lowered in ("否", "false", "no", "无", "0"):
            return False
        return None
    return text


def _label_index(catalog: FactCatalog) -> dict[str, tuple[str, str]]:
    """Map labels only when they identify one ontology fact unambiguously."""
    by_label: dict[str, tuple[str, str]] = {}
    ambiguous: set[str] = set()

    def add(label: str, target: tuple[str, str]) -> None:
        key = _normalize_label(label)
        if not key or key in ambiguous:
            return
        existing = by_label.get(key)
        if existing is None or existing == target:
            by_label[key] = target
            return
        by_label.pop(key, None)
        ambiguous.add(key)

    for entry in catalog.entries:
        target = (entry.path, entry.value_type)
        if entry.title:
            add(entry.title, target)
        # Attribute names such as `name` are often shared by multiple ontology
        # entities. Ambiguous leaves are deliberately not matched.
        add(entry.path.rsplit(".", 1)[-1], target)
    return by_label


def read_labeled_text(
    text: str, catalog: FactCatalog, *, document_input_id: str = "", content_sha256: str = "",
) -> ReaderResult:
    """按目录里的 title / 路径末段匹配标签行，产出带 span 证据的观测。"""
    by_label = _label_index(catalog)

    observations: list[FactObservation] = []
    evidence: list[dict] = []
    skipped: list[dict] = []
    cursor = 0
    for line in (text or "").splitlines(keepends=True):
        start = cursor
        cursor += len(line)
        match = _LINE_RE.match(line.rstrip("\n"))
        if not match:
            continue
        label = _normalize_label(match.group("label"))
        mapped = by_label.get(label)
        if mapped is None:
            continue
        path, value_type = mapped
        raw_value = match.group("value").strip()
        value = _coerce(raw_value, value_type)
        if value is None:
            skipped.append({
                "path": path,
                "raw_value": raw_value,
                "reason": f"值 {raw_value!r} 不能转成 {value_type}",
            })
            continue
        observations.append(FactObservation(path=path, value=value, confidence=1.0, qualified=True))
        evidence.append({
            "document_input_id": document_input_id,
            "content_sha256": content_sha256,
            "source": READER_PROFILE_HASH,
            "confidence": 1.0,
            "locator": {
                "kind": "text",
                "text_span": {
                    "start": start,
                    "end": start + len(line.rstrip("\n")),
                    "quote": line.rstrip("\n")[:200],
                },
            },
            "fact_path": path,
        })

    return ReaderResult(
        observations=tuple(observations), evidence=tuple(evidence), skipped=tuple(skipped),
    )
