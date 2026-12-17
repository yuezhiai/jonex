"""OCR / VLM 产出的 reader（执行计划 §6.1 的第二档 reader profile）。

边界：reader **不调模型**。多模态解析（MinerU / VLM / OCR）由解析链完成，产出文本；
reader 只负责把这段文本里的标签读成事实。这样「解析」与「判定」解耦，换模型不影响口径。

相比 `labeled-text-v1`，这一档额外支持两种常见形态：

- 带块前缀的行：`[图片1] 食品名称：可乐` / `> 净含量：500`
- markdown 表格行：`| 食品名称 | 可乐 |`（表头行 `| 键 | 值 |` 自动跳过）
"""

from __future__ import annotations

import re
from typing import Optional

from .fact_catalog import FactCatalog
from .reader import READER_PROFILE_HASH as TEXT_PROFILE, ReaderResult, _coerce, _label_index, _normalize_label
from .ruleset_eval import FactObservation

VLM_READER_PROFILE = "ocr-blocks-v1"

_BLOCK_PREFIX = re.compile(r"^\s*(?:\[[^\]]{0,20}\]|>+|[-*])\s*")
_LINE = re.compile(r"^(?P<label>[^:|：]{1,40})[:：]\s*(?P<value>.+?)\s*$")
_TABLE = re.compile(r"^\s*\|(?P<label>[^|]{1,40})\|(?P<value>[^|]{1,80})\|\s*$")


def read_ocr_blocks(
    text: str, catalog: FactCatalog, *, document_input_id: str = "", content_sha256: str = "",
) -> ReaderResult:
    """从解析文本里读标签；带块前缀与表格两种形态都能认。"""
    by_label = _label_index(catalog)
    observations: list[FactObservation] = []
    evidence: list[dict] = []
    skipped: list[dict] = []
    cursor = 0
    for raw_line in (text or "").splitlines(keepends=True):
        start = cursor
        cursor += len(raw_line)
        line = raw_line.rstrip("\n")
        stripped = _BLOCK_PREFIX.sub("", line).strip()
        if not stripped:
            continue

        match = _TABLE.match(stripped) or _LINE.match(stripped)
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
            "source": VLM_READER_PROFILE,
            "confidence": 1.0,
            "locator": {
                "kind": "text",
                "text_span": {"start": start, "end": start + len(line), "quote": line[:200]},
            },
            "fact_path": path,
        })
    return ReaderResult(
        observations=tuple(observations), evidence=tuple(evidence), skipped=tuple(skipped),
    )


def read_document(
    text: str, catalog: FactCatalog, *, profile: Optional[str] = None,
    document_input_id: str = "", content_sha256: str = "",
) -> tuple[ReaderResult, str]:
    """按 profile 选 reader；返回 (结果, 实际使用的 profile 名)。"""
    chosen = (profile or TEXT_PROFILE).strip() or TEXT_PROFILE
    if chosen == VLM_READER_PROFILE:
        return read_ocr_blocks(
            text, catalog, document_input_id=document_input_id, content_sha256=content_sha256,
        ), VLM_READER_PROFILE
    from .reader import read_labeled_text

    return read_labeled_text(
        text, catalog, document_input_id=document_input_id, content_sha256=content_sha256,
    ), TEXT_PROFILE
