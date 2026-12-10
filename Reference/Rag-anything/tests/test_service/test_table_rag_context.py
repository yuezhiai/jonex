# -*- coding: utf-8 -*-
"""阶段 0C：宽表自然语言 KV / 小表上下文 / 章节单位前缀。"""
from __future__ import annotations

from raganything.pipeline.stages import (
    _small_table_context,
    _table_section_context,
)
from raganything.utils import fmt_row, kv_cell_separator


class TestNaturalLanguageRow:
    def test_chinese_row_uses_natural_sentence(self):
        row = fmt_row(
            ["DMC-1000", "24000", "40"],
            ["型号", "最高转速", "温升阈值"],
            3,
            use_markdown=False,
            natural_language=True,
        )
        assert "型号为DMC-1000" in row
        assert "最高转速为24000" in row
        assert " | " not in row
        assert row.endswith("。")

    def test_english_headers_use_key_value(self):
        row = fmt_row(
            ["LinuxX64", "release", "1234.5"],
            ["platform", "mode", "time_ms"],
            3,
            use_markdown=False,
            natural_language=True,
        )
        assert row == "platform: LinuxX64 / mode: release / time_ms: 1234.5"

    def test_separator_by_header_language(self):
        assert kv_cell_separator(["型号", "转速"]) == "，"
        assert kv_cell_separator(["platform", "mode"]) == " / "


class TestTableContext:
    def test_small_table_gets_neighbor_sentences(self):
        content_list = [
            {"type": "text", "text": "本节说明各机构经营情况。这里是上一段。"},
            {"type": "table", "table_idx": 0},
            {"type": "text", "text": "数据截至 2026-11-24。后续还有说明。"},
        ]
        context = _small_table_context(content_list, 1)
        assert "上文" in context
        assert "数据截至" in context

    def test_long_table_gets_section_and_unit_prefix(self):
        content_list = [
            {"type": "text", "text": "2.1 电机参数"},
            {"type": "table", "table_idx": 0},
        ]
        context = _table_section_context(
            content_list, 1, ["型号", "收入（万元）"],
        )
        assert "章节" in context
        assert "2.1 电机参数" in context
        assert "单位" in context
        assert "万元" in context
