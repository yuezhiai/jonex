# -*- coding: utf-8 -*-
"""阶段 0A：`_emit_table_chunks` 的 document_safe 门禁。

只验证「是否生成行级 chunk」与 file_source 的 tfid 旁路，不跑完整 pipeline。
"""
from __future__ import annotations

from jonex_core.capability.atomic.rag.table_reader import TableDocument
from raganything.pipeline.stages import PushChunksStage


RAW_TABLE = (
    "<table>"
    "<tr><td>机构</td><td>收入（万元）</td></tr>"
    "<tr><td>A</td><td>1</td></tr>"
    "</table>"
)


def _item(table_idx: int = 0) -> dict:
    return {
        "type": "table",
        "table_caption": ["S"],
        "table_idx": table_idx,
        "page_idx": 0,
    }


def _document(fidelity: str, reasons: list[str] | None = None) -> TableDocument:
    return TableDocument(
        source="xlsx", sheet_name="S", table_index=0,
        headers=["机构", "收入（万元）"], rows=[["A", "1"]],
        header_levels=1, fidelity=fidelity, reasons=reasons or [],
    )


def _emit(mode: str, documents: dict) -> tuple[list[dict], dict]:
    chunks: list[dict] = []
    stats: dict = {}
    PushChunksStage()._emit_table_chunks(
        chunks, stats, _item(), RAW_TABLE,
        "t1", "kb1", "doc1", "f.xlsx",
        table_mode=mode, table_documents=documents,
    )
    return chunks, stats


def test_document_safe_verified_emits_row_with_tfid():
    chunks, stats = _emit(
        "document_safe", {("S", 0): _document("verified")},
    )
    assert chunks
    assert all(chunk["type"] == "table_row" for chunk in chunks)
    assert "tfid=verified" in chunks[0]["file_source"]
    assert stats.get("table_fidelity", {}).get("verified") == 1


def test_document_safe_converted_degraded_becomes_normalized():
    chunks, stats = _emit(
        "document_safe",
        {("S", 0): _document("degraded", ["unit_missing"])},
    )
    assert chunks
    assert "tfid=normalized" in chunks[0]["file_source"]
    text = chunks[0].get("content") or chunks[0].get("text") or ""
    assert "结构存疑" not in text
    assert "table_suppressed" not in stats


def test_document_safe_missing_metadata_normalizes_from_grid():
    chunks, stats = _emit("document_safe", {})
    assert chunks
    assert "tfid=normalized" in chunks[0]["file_source"]


def test_document_safe_conversion_failure_keeps_rows_with_warning():
    chunks, stats = _emit(
        "document_safe",
        {("S", 0): _document("degraded", ["header_unrecoverable"])},
    )
    assert chunks
    assert "tfid=degraded" in chunks[0]["file_source"]
    text = chunks[0].get("content") or chunks[0].get("text") or ""
    assert "结构存疑" in text


def test_document_safe_unsafe_suppresses_rows():
    chunks, stats = _emit(
        "document_safe",
        {("S", 0): _document("unsafe", ["header_unrecoverable"])},
    )
    assert chunks == []
    assert stats["table_suppressed"] == 1


def test_structured_mode_unchanged():
    chunks, stats = _emit("structured", {})
    assert chunks
    assert "tfid=" not in chunks[0]["file_source"]
    assert "table_suppressed" not in stats


def test_empty_mode_unchanged():
    chunks, stats = _emit("", {})
    assert chunks
    assert "tfid=" not in chunks[0]["file_source"]
