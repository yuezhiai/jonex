# -*- coding: utf-8 -*-
"""[jonex] 阶段 0B：表格问表的硬路由与受限查询计划生成。

两层职责：

1. ``classify_table_question`` **纯规则**判定问题类型（不调模型）：
   - ``metadata``：问字段/表头/单位/来源/覆盖范围/行数 —— 走 RAG 摘要；
   - ``numeric``：问值/筛选/聚合/排序/趋势 —— 走确定性执行器；
   - ``unknown``：两类都不命中 —— 保守走 RAG，不冒险执行。
   规则先于模型，是为了「数值问题不能被模型一句『答不了』打发」——
   分类错了也只是走 RAG，不会造成错误数值。

2. ``generate_table_plan``：仅对 ``numeric`` 调一次 LLM，产出**封闭结构**
   的查询计划；模型不写 SQL、不做计算。计划的结构与列校验在
   ``table_query.query_table`` 里统一执行。
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

from .ontology_extractor import _load_json, _openai_chat
from .table_query import INVALID_PLAN, TABLE_NOT_ANSWERABLE
from .table_reader import FIDELITY_VERIFIED, TableDocument

logger = logging.getLogger(__name__)

#: 元数据意图词：**优先于**数值词（「有多少行」是行数问题，不是数值问表）
_METADATA_HINTS = (
    "哪些字段", "什么字段", "字段", "列名", "表头", "有哪些列",
    "哪些表", "什么表", "来源", "覆盖范围", "范围", "行数", "多少行",
    "几行", "工作表", "sheet", "文件", "说明", "定义", "含义", "单位",
)
#: 数值意图词
_NUMERIC_HINTS = (
    "多少", "几", "最高", "最低", "最大", "最小", "排名", "top", "前",
    "合计", "总计", "汇总", "平均", "均值", "增长", "下降", "趋势",
    "占比", "比例", "总额", "总和", "求和", "大于", "小于", "超过",
    "低于", "筛选", "列出", "排序", "对比",
)

INTENT_METADATA = "metadata"
INTENT_NUMERIC = "numeric"
INTENT_UNKNOWN = "unknown"

MAX_SAMPLE_ROWS = 3
MAX_COLUMNS_IN_PROMPT = 40

_PLAN_SYSTEM = (
    "你是表格问表的查询计划生成器。只输出一个 JSON 对象，不要输出 SQL、"
    "不要解释、不要计算。字段名必须使用给定的表头原文。"
)

_PLAN_SCHEMA = """{
  "answerable": true,
  "action": "lookup|filter|top_n|aggregate|trend",
  "filters": [{"column": "表头原文", "operator": "=|!=|>|>=|<|<=|contains", "value": "文本"}],
  "aggregate": "count|sum|avg|min|max",
  "metric": "表头原文",
  "group_by": "表头原文",
  "order_by": {"column": "表头原文", "direction": "asc|desc"},
  "limit": 5,
  "date_column": "表头原文",
  "date_grain": "day|month|quarter|year"
}"""


def classify_table_question(question: str) -> str:
    """纯规则：``metadata`` / ``numeric`` / ``unknown``（元数据优先）。"""
    text = str(question or "").strip().casefold()
    if not text:
        return INTENT_UNKNOWN
    if any(hint.casefold() in text for hint in _METADATA_HINTS):
        return INTENT_METADATA
    if any(hint.casefold() in text for hint in _NUMERIC_HINTS):
        return INTENT_NUMERIC
    return INTENT_UNKNOWN


def _prompt(question: str, document: TableDocument) -> str:
    headers = document.headers[:MAX_COLUMNS_IN_PROMPT]
    samples = document.rows[:MAX_SAMPLE_ROWS]
    lines = [
        f"文件：{document.sheet_name}（sheet={document.sheet_name}）",
        f"表头：{json.dumps(headers, ensure_ascii=False)}",
        f"单位：{json.dumps(list(document.units or []), ensure_ascii=False)}",
        "样例行：",
    ]
    lines.extend(json.dumps(row, ensure_ascii=False) for row in samples)
    lines.extend([
        "",
        "如果问题不是对这张表的数值查询（例如只问字段、单位、来源范围），"
        '输出 {"answerable": false}。',
        f"否则按以下结构输出：{_PLAN_SCHEMA}",
        "",
        f"问题：{question}",
    ])
    return "\n".join(lines)


async def generate_table_plan(
    question: str,
    document: TableDocument,
    *,
    scope: Optional[dict] = None,
    model: str = "",
) -> dict:
    """生成受限查询计划；失败返回稳定原因码，不回退自由计算。

    ``scope`` 与本体抽取同口径（tenant_id / knowledge_base_id / document_id /
    trace_id / user_id / model），用于 llm-gateway 计量。
    """
    if document.fidelity != FIDELITY_VERIFIED:
        return {
            "ok": False,
            "answerable": False,
            "reason_code": TABLE_NOT_ANSWERABLE,
            "reason": "该表格未通过可信度检查",
        }
    intent = classify_table_question(question)
    if intent == INTENT_METADATA:
        return {
            "ok": False,
            "answerable": False,
            "reason_code": "metadata_question",
            "reason": "该问题属于表格元数据问题，应走 RAG 摘要",
        }
    if intent == INTENT_UNKNOWN:
        return {
            "ok": False,
            "answerable": False,
            "reason_code": "ambiguous_question",
            "reason": "无法确定是否为数值问表，保守走 RAG",
        }

    try:
        content, _meta = await _openai_chat(
            [
                {"role": "system", "content": _PLAN_SYSTEM},
                {"role": "user", "content": _prompt(question, document)},
            ],
            temperature=0.0,
            max_tokens=512,
            scope=scope,
            json_mode=True,
            return_meta=True,
            model=model or None,
            # 独立计量场景；部署需在 LLMGW_DISABLE_THINKING_SCENES 登记
            # `table_plan`（否则思考 token 可能吃光 max_tokens 返回空正文）。
            scene="table_plan",
        )
    except Exception as exc:  # noqa: BLE001 — 计划生成失败不得回退自由计算
        logger.warning("table plan generation failed: %s", exc)
        return {
            "ok": False,
            "answerable": False,
            "reason_code": TABLE_NOT_ANSWERABLE,
            "reason": f"查询计划生成失败: {type(exc).__name__}",
        }

    data = _load_json(content)
    if not isinstance(data, dict):
        return {
            "ok": False,
            "answerable": False,
            "reason_code": INVALID_PLAN,
            "reason": "模型未返回合法 JSON",
            "raw": str(content)[:500],
        }
    if data.get("answerable") is False:
        return {
            "ok": False,
            "answerable": False,
            "reason_code": "not_answerable",
            "reason": "模型判定该问题不适合对这张表做数值查询",
        }
    return {
        "ok": True,
        "answerable": True,
        "plan": data,
    }


__all__ = [
    "INTENT_METADATA",
    "INTENT_NUMERIC",
    "INTENT_UNKNOWN",
    "classify_table_question",
    "generate_table_plan",
]
