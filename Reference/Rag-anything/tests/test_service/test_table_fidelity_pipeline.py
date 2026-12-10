# -*- coding: utf-8 -*-
"""阶段 0A：pipeline 表格可信度接入的单元测试。

只钉两个确定性入口：``_resolve_table_fidelity``（按 (sheet, table_idx)
对齐）与 ``_merge_csv_native_table``（csv 原生表格转换）。完整的
PushChunksStage 行为由集成/回归用例覆盖。
"""
from __future__ import annotations

from jonex_core.capability.atomic.rag.table_reader import TableDocument
from raganything.pipeline.stages import (
    TABLE_INGESTION_MODE_DOCUMENT_SAFE,
    _merge_csv_native_table,
    _resolve_table_fidelity,
)


class TestResolveFidelity:
    def test_outside_document_safe_is_noop(self):
        assert _resolve_table_fidelity({}, 0, "", {}) == ("", [])
        assert _resolve_table_fidelity({}, 0, "structured", {}) == ("", [])

    def test_missing_metadata_degrades(self):
        fidelity, reasons = _resolve_table_fidelity(
            {"table_caption": ["S"]}, 0, TABLE_INGESTION_MODE_DOCUMENT_SAFE, {},
        )
        assert fidelity == "degraded"
        assert "table_meta_missing" in reasons

    def test_verified_document(self):
        document = TableDocument(
            source="xlsx", sheet_name="S", table_index=0,
            headers=["a"], rows=[["1"]], header_levels=1,
            fidelity="verified",
        )
        fidelity, reasons = _resolve_table_fidelity(
            {"table_caption": ["S"]}, 0,
            TABLE_INGESTION_MODE_DOCUMENT_SAFE,
            {("S", 0): document},
        )
        assert fidelity == "verified"
        assert reasons == []

    def test_table_idx_uses_override(self):
        document = TableDocument(
            source="xlsx", sheet_name="S", table_index=1,
            headers=["a"], rows=[["1"]], header_levels=1,
            fidelity="degraded", reasons=["unit_missing"],
        )
        fidelity, reasons = _resolve_table_fidelity(
            {"table_caption": ["S"], "table_idx": 0}, 1,
            TABLE_INGESTION_MODE_DOCUMENT_SAFE,
            {("S", 1): document},
        )
        assert fidelity == "degraded"
        assert reasons == ["unit_missing"]


class TestCsvNativeTable:
    def test_multi_column_csv_becomes_table(self, tmp_path):
        path = tmp_path / "demo.csv"
        path.write_text("机构,收入（万元）\nA,1\nB,2\n", encoding="utf-8")
        content, changed = _merge_csv_native_table(
            [{"type": "text", "text": "原文本"}], path,
        )
        assert changed is True
        assert len(content) == 1
        item = content[0]
        assert item["type"] == "table"
        assert item["table_caption"] == ["demo"]
        assert "收入（万元）" in item["table_body"]
        assert "A" in item["table_body"]

    def test_single_column_csv_keeps_text(self, tmp_path):
        path = tmp_path / "notes.csv"
        path.write_text("说明\n这是一段普通文本\n", encoding="utf-8")
        original = [{"type": "text", "text": "这是一段普通文本"}]
        content, changed = _merge_csv_native_table(original, path)
        assert changed is False
        assert content == original

    def test_non_csv_is_untouched(self, tmp_path):
        path = tmp_path / "demo.xlsx"
        content = [{"type": "text", "text": "x"}]
        assert _merge_csv_native_table(content, path) == (content, False)

    def test_missing_file_falls_back(self, tmp_path):
        content = [{"type": "text", "text": "x"}]
        assert _merge_csv_native_table(content, tmp_path / "none.csv") == (content, False)
