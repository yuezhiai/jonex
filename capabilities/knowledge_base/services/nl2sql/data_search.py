# -*- coding: utf-8 -*-
"""纯数据检索（`/search/data`）的进程内编排：KB → database 源 → ② NL→SQL → data_blocks。

这是 onto-router `_handle_data_search` 的 Jonex 内实现，供没有 router 的部署
（如 57）使用。**只做纯数据档**；`/search/ontology-data` 仍是 router 端点。

契约与前端 `knowledgeSearch.ts` / `DataBlock` 对齐：
- 成功：`{answer, source:"data", data_blocks:[...], ...}`
- 每个源一块；全部失败时 answer 固定「数据查询未返回结果」
- 有源答上时剪掉 `no_candidate` 块（用户 2026-11-02 反馈的噪音口径，与 router 一致）
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

from jonex_core.common.database import get_db_session

from ...repository.data_source_repository import KnowledgeDataSourceRepository
from ...repository.knowledge_info_repository import KnowledgeInfoRepository
from ...repository.ontology_abstract_schema_repository import (
    OntologyAbstractSchemaRepository,
)
from ...repository.virtual_semantic_publication_repository import (
    VirtualSemanticPublicationRepository,
)
from ..metrics.time_hint import TimeHint, parse_time_hint
from .abstract_anchor import (
    anchor_attribute_boosts as _abstract_attribute_boosts,
    anchor_boosts as _abstract_anchor_boosts,
    anchor_positions as _abstract_anchor_positions,
    anchor_raw_boosts as _abstract_anchor_raw_boosts,
    verified_join_edges as _verified_join_edges,
)
_CROSS_ANCHOR_WORDS = re.compile(r"全流程|穿透|关联|结合|综合|整体情况")
#: 工序停留/在制类问题：主表用过站表（而不是同样带 in/out 时间的测试表）。
_PROCESS_STAY_WORDS = re.compile(r"工序|停留|在制|卡单|过站|进出站")
#: 测试/良率类问题：跨表时主表仍用上机测试表（不是 AOI/QC）。
#: 不把“批次/颗数”单独作为测试信号——AOI/QC 的检验批次/颗数也会命中。
_TEST_MAIN_WORDS = re.compile(r"上机测试|测试|良率|首测|重测")
#: “当前待执行工序”用工作单表的 current_process，不是过站记录。
_CURRENT_PROCESS_WORDS = re.compile(r"当前.*工序|待执行工序|当前工序")

logger = logging.getLogger(__name__)

_MAX_WORKERS = 8
_MAX_TEXT_ROWS = 50


def _render_success(cols: list[str], rows: list[list[Any]], sql: str,
                    *, engine_label: str | None = "NL→SQL（②）",
                    window: TimeHint | None = None,
                    column_meta: list[dict] | None = None) -> str:
    """成功块的正文（与 router `render_ask_answer` 同口径）。

    `column_meta` 有值时用 `display_name`（含单位）作表头；否则保持原列名。
    """
    labels = [
        str((column_meta[index] or {}).get("display_name") or col)
        if column_meta and index < len(column_meta) else col
        for index, col in enumerate(cols)
    ]
    if len(rows) == 1 and len(cols) == 1:
        body = f"**{labels[0]}** = {rows[0][0]}"
    else:
        head = " | ".join(labels)
        lines = [head, "-" * len(head)]
        lines += [" | ".join(str(v) for v in row) for row in rows[:_MAX_TEXT_ROWS]]
        body = "```\n" + "\n".join(lines) + "\n```"
    if sql:
        body += f"\n\nsql：\n```\n{sql}\n```"
    if engine_label:
        body += f"\n\n引擎：{engine_label}"
    if window is not None:
        body += f"（时间窗：{window.time_from} ~ {window.time_to}）"
    return body


def _candidates(data: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for cand in data.get("candidates") or []:
        if isinstance(cand, dict) and str(cand.get("entity_name") or "").strip():
            out.append(cand)
        if len(out) >= 12:
            break
    return out


def _block_from_ask(
    source_name: str, data: dict[str, Any], ds_id: str
) -> dict[str, Any]:
    """一个源的 `ask_data_source` 响应 → `DataBlock`。"""
    if data.get("ok"):
        cols = [str(c) for c in (data.get("columns") or [])]
        rows = [list(r) for r in (data.get("rows") or [])]
        sql = str(data.get("sql") or "")
        column_meta = data.get("column_meta") or None
        table = {"columns": cols, "rows": rows}
        if column_meta:
            # 前端可消费字段级单位；`columns` 保持字符串数组向后兼容。
            table["column_meta"] = column_meta
        return {
            "data_source_id": str(data.get("data_source_id") or ds_id),
            "source_name": source_name,
            "engine": "nl2sql",
            "kind": "answer",
            "text": _render_success(cols, rows, sql, column_meta=column_meta),
            "table": table,
            "sql": sql or None,
            "row_count": data.get("row_count"),
            "truncated": data.get("truncated"),
            "reason": None,
            # W4.6 结果契约：前端优先按 text/chart/table 渲染
            "blocks": data.get("blocks") or None,
            # 阶段二 B：受管入湖批次/新鲜度；文件与虚拟源为空。
            "source_mode": data.get("source_mode") or "",
            "managed_publication_id": data.get("managed_publication_id") or "",
            "managed_batch_id": data.get("managed_batch_id") or "",
            "source_schema": data.get("source_schema") or "",
            "source_table": data.get("source_table") or "",
            "source_observed_at": data.get("source_observed_at") or "",
            "freshness": data.get("freshness") or None,
        }

    reason_code = str(data.get("reason_code") or "")
    reason = str(data.get("reason") or reason_code or "未知原因")
    body = f"答不了：{reason}"
    cands = _candidates(data)
    if cands:
        body += "\n\n候选：\n" + "\n".join(f"- {c.get('entity_name')}" for c in cands)
    if reason_code == "rejected_unsafe_sql" and data.get("rejected_sql"):
        body += f"\n\n被拒 SQL：\n```\n{data['rejected_sql']}\n```"
    return {
        "data_source_id": str(data.get("data_source_id") or ds_id),
        "source_name": source_name,
        "engine": "nl2sql",
        "kind": "error",
        "text": body,
        "table": None,
        "sql": None,
        "reason": f"{reason_code}: {reason}" if reason_code else reason,
        "reason_code": reason_code or None,
        "candidates": cands or None,
    }


def _block_from_caliber(
    source_name: str, data: dict[str, Any], ds_id: str
) -> dict[str, Any] | None:
    """AOI 双口径：把 `ask_data_source` 附带的「原始汇总（未清洗）」变成独立块。

    前端 `DataBlocksView` 逐块渲染，这样主答案（剔除异常行，推荐口径）与
    原始口径对照会显示成两张表；`answer` 正文里也带同一段，非块调用方同样可见。
    """
    compare = data.get("caliber_compare") or {}
    if not isinstance(compare, dict):
        return None
    cols = [str(c) for c in (compare.get("columns") or [])]
    rows = [list(r) for r in (compare.get("rows") or [])]
    if not cols or not rows:
        return None
    label = str(compare.get("label") or "原始汇总（未清洗）")
    sql = str(compare.get("sql") or "")
    return {
        "data_source_id": str(data.get("data_source_id") or ds_id),
        "source_name": f"{source_name} · {label}",
        "engine": "nl2sql",
        "kind": "answer",
        "text": f"**{label}**\n\n" + _render_success(
            cols, rows, sql, engine_label=None),
        "table": {"columns": cols, "rows": rows},
        "sql": sql or None,
        "row_count": compare.get("row_count"),
        "truncated": None,
        "reason": None,
    }


def _block_from_metric(
    source_name: str, data: dict[str, Any], ds_id: str,
    window: TimeHint | None,
) -> dict[str, Any]:
    """`ask_metric` 的成功响应 → `DataBlock`（engine=`metric`）。"""
    cols = [str(c) for c in (data.get("columns") or [])]
    rows = [list(r) for r in (data.get("rows") or [])]
    sql = str(data.get("sql") or "")
    metric = data.get("metric") or {}
    if not rows:
        text = f"指标「{metric.get('display_name') or metric.get('name')}」在该时间窗内没有数据"
    else:
        text = _render_success(cols, rows, sql, engine_label="指标（确定性口径）",
                               window=window)
    return {
        "data_source_id": str(data.get("data_source_id") or ds_id),
        "source_name": source_name,
        "engine": "metric",
        "kind": "answer",
        "text": text,
        "table": {"columns": cols, "rows": rows},
        "sql": sql or None,
        "row_count": data.get("row_count"),
        "truncated": data.get("truncated"),
        "reason": None,
        "blocks": data.get("blocks") or None,
        "metric_name": metric.get("name") or "",
    }


async def _try_metric(
    nl2sql: Any, tenant_id: str, kb_id: str, question: str, ds_id: str,
    source_name: str, window: TimeHint | None, *,
    user_id: str = "", username: str = "", ip: str = "",
) -> dict[str, Any] | None:
    """先试指标：命中的是**已登记的可执行指标**就直接答，不走 NL→SQL。

    只接受 `exact` / `alias` 档：`partial` 说明只是沾边（问句里包含指标名的词而已），
    让它抢 ② 的活会答非所问 —— 那正是「7月份的AOI良率」被 NL→SQL 当成没候选的同类问题。
    """
    try:
        data = await nl2sql.ask_metric(
            tenant_id, kb_id, question,
            data_source_id=ds_id,
            time_from=window.time_from if window else None,
            time_to=window.time_to if window else None,
            user_id=user_id, username=username, ip=ip,
        )
    except Exception as exc:  # noqa: BLE001 —— 指标不可用就回落到 ②
        logger.warning("指标优先路径失败 ds=%s: %s", ds_id, exc)
        return None
    if not isinstance(data, dict) or not data.get("ok"):
        return None
    kind = str((data.get("metric") or {}).get("match_kind") or "")
    if kind not in ("exact", "alias"):
        return None
    return _block_from_metric(source_name, data, ds_id, window)


def _prune(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """有源答上时，省略「该源与问题无关」的 `no_candidate` 块（与 router 同口径）。"""
    if not any(b.get("kind") == "answer" for b in blocks):
        return blocks
    return [
        b
        for b in blocks
        if not (
            str(b.get("reason_code") or "") == "no_candidate"
            or str(b.get("reason") or "").startswith("no_candidate:")
        )
    ]


def _answer(blocks: list[dict[str, Any]]) -> str:
    texts = [
        str(b.get("text") or "").strip()
        for b in blocks
        if b.get("kind") == "answer" and str(b.get("text") or "").strip()
    ]
    if not texts:
        return "数据查询未返回结果"
    return "数据查询结果如下。\n\n**数据引用**\n\n" + "\n\n".join(texts)


def _cjk_grams(text: str) -> set[str]:
    """中文二元组 + 英文/数字词；只用于语义表的确定性候选匹配。"""
    folded = str(text or "").casefold()
    grams: set[str] = set()
    for token in re.findall(r"[a-z0-9_]+", folded):
        if len(token) >= 2:
            grams.add(token)
    cjk = re.findall(r"[一-鿿]+", folded)
    for chunk in cjk:
        for index in range(len(chunk) - 1):
            grams.add(chunk[index:index + 2])
    return grams


def _entity_text(entity: dict) -> str:
    parts = [
        str(entity.get("name") or ""),
        str(entity.get("description") or ""),
    ]
    for attribute in entity.get("attributes") or []:
        if isinstance(attribute, dict):
            parts.append(str(attribute.get("description") or ""))
            parts.append(str(attribute.get("name") or ""))
    return " ".join(part for part in parts if part)


#: 点名机构（“分公司35”“营业部001”）：描述里精确出现该 token 的表优先。
_ORG_TOKEN_RE = re.compile(r"(分公司|营业部|支行|门店|网点)\s*[0-9０-９]+")
#: 文件名 token（“b2”“b2.xlsx”）：问题点名源文件时选对应表。
_FILE_TOKEN_RE = re.compile(r"b[0-9](?:\.xlsx)?", re.IGNORECASE)
#: 年份 token（20xx）：出现多个年份时优先有多列年份的表（b3 的年份列）。
_YEAR_TOKEN_RE = re.compile(r"(20\d{2})")
#: 跨表关联词：问题未点名文件名时，只有出现这些词才考虑“实体归属 + 指标”跨表。
_CROSS_TABLE_LINK_WORDS = re.compile(r"归属|对应|结合|关联|两者|各自")
#: 跨表第二表的指标信号（列描述需含其一）。
_CROSS_METRIC_WORDS = ("AUM", "收入", "利润", "交易额", "份额",
                       "得分", "客户", "资产", "两融", "佣金")
#: 机构泛称词（按具体度排序，第二表的表描述需含问题里出现的词）。
_CROSS_ORG_WORDS = ("营业部", "分公司", "公司", "省份")
#: 机构粒度词：问题出现时只在描述含该词的表里选。
_ORG_SCOPE_WORDS = ("营业部", "支行", "门店", "网点", "省份")
#: 分组/组别词：问题按“重点组/一般组”等分组统计时，选列描述含“组别/分组”的表。
_GROUP_SCOPE_WORDS = re.compile(r"组别|分组|重点组|一般组|哪组|各组")
#: “全公司/公司整体”是**汇总口径**，不代表只要公司级快照表：
#: 按分公司行求和/求占比的利润表（b4）同样能回答（题 78）。
_WHOLE_COMPANY_WORDS = ("全公司", "公司整体", "公司级")


def _org_scope_candidates(question: str, entities: list) -> list:
    """按机构粒度词 / 点名机构缩小选表范围；无规则命中返回空列表。

    多表语义源里常有列集几乎相同的公司快照、分公司日度、营业部明细表，
    列注释重合度打平时无法区分。问题里的粒度词是确定性信号：
    “营业部/省份”只可能是营业部表；“分公司35”只可能是它的完整历史表；
    泛指“分公司”排除公司级快照；“公司”（不含“分公司”）选公司级快照。
    返回空列表 = 不干预，交回列注释打分。
    """
    text = str(question or "")
    scoped = [
        entity for entity in entities
        if isinstance(entity, dict) and str(entity.get("description") or "").strip()
    ]
    if not scoped:
        return []
    # 文件名 token（“b2”“b2.xlsx”）：问题点名源文件 → 描述含该文件名的表优先。
    file_tokens = {
        match.group(0).casefold()
        for match in _FILE_TOKEN_RE.finditer(text)
    }
    if file_tokens:
        matched = [
            entity for entity in scoped
            if any(token in str(entity.get("description") or "").casefold()
                   for token in file_tokens)
        ]
        if matched:
            return matched
    # 多年份（“2020到2026”“2021至2026”）：优先列描述含这些年份的表（b3 的年份列），
    # 避免被“分公司35”点名规则拉到单分支历史表（b6）后无年份列可算。
    years = set(_YEAR_TOKEN_RE.findall(text))
    if len(years) >= 2:
        matched = [
            entity for entity in scoped
            if all(year in _entity_text(entity) for year in years)
        ]
        if matched:
            return matched
    tokens = {match.group(0).replace(" ", "") for match in _ORG_TOKEN_RE.finditer(text)}
    if tokens:
        # 必须**全部**点名机构都出现在描述里才收缩：只含其中一家的单分支
        # 历史表（如“分公司35 的日度序列”）回答不了两家分公司的对比。
        matched = [
            entity for entity in scoped
            if all(token in str(entity.get("description") or "").replace(" ", "")
                   for token in tokens)
        ]
        if matched:
            return matched
    # 分组/组别（“各重点组的平均收入”）：选列描述含组别/分组的表。
    if _GROUP_SCOPE_WORDS.search(text):
        matched = [
            entity for entity in scoped
            if ("组别" in _entity_text(entity) or "分组" in _entity_text(entity))
        ]
        if matched:
            return matched
    # “全公司/公司整体”是汇总口径：不收缩到公司级快照表（按分公司行汇总的
    # 利润表也可以），交回列注释打分（b4 有“固定人力/人力成本”列）。
    if any(word in text for word in _WHOLE_COMPANY_WORDS):
        return []
    for word in _ORG_SCOPE_WORDS:
        if word in text:
            matched = [
                entity for entity in scoped
                if word in str(entity.get("description") or "")
            ]
            if matched:
                return matched
            break
    if "分公司" in text:
        return [
            entity for entity in scoped
            if "分公司" in str(entity.get("description") or "")
        ]
    if "公司" in text:
        return [
            entity for entity in scoped
            if "公司" in str(entity.get("description") or "")
            and "分公司" not in str(entity.get("description") or "")
        ]
    return []


def _cross_table_entity_names(question: str, entities: list) -> list[str]:
    """问题含 >=2 个文件名 token → 按 token 顺序返回描述含该文件名的实体名。

    单文件 token / 无 token 返回空（不是跨表需求）。供 `ask_targets` 把
    “结合 b1 和 b4”这类问题展开成「锚点表 + 额外表」，走多表 join。
    """
    text = str(question or "")
    tokens = list(dict.fromkeys(
        match.group(0).casefold()
        for match in _FILE_TOKEN_RE.finditer(text)
    ))
    if len(tokens) >= 2:
        names: list[str] = []
        for token in tokens:
            for entity in entities:
                if not isinstance(entity, dict):
                    continue
                if token in str(entity.get("description") or "").casefold():
                    name = str(entity.get("name") or "")
                    if name:
                        names.append(name)
                    break
        return names
    # 无文件名：问题出现跨表关联词时，按“机构泛称词 + 指标列”推断两张表
    # （“营业部归属最多的分公司，其最新AUM” → b8 营业部表 + b7 日度 AUM 表）。
    if not _CROSS_TABLE_LINK_WORDS.search(text):
        return []
    question_grams = _cjk_grams(text)
    if not question_grams:
        return []
    lowered = text.casefold()
    metric_words = [word for word in _CROSS_METRIC_WORDS if word.casefold() in lowered]
    if not metric_words:
        return []

    def _column_text(entity: dict) -> str:
        return " ".join(
            str(attr.get("description") or "")
            for attr in (entity.get("attributes") or [])
            if isinstance(attr, dict)
        )

    def _column_score(entity: dict) -> int:
        return len(question_grams & _cjk_grams(_column_text(entity)))

    # 主表：列描述与问题重合度最高（b8 的“营业部名称/综合得分/所属分支”）。
    ranked = sorted(
        (
            (_column_score(entity), str(entity.get("name") or ""), entity)
            for entity in entities
            if isinstance(entity, dict) and str(entity.get("name") or "")
        ),
        key=lambda item: (-item[0], item[1]),
    )
    if not ranked or ranked[0][0] < 3:
        return []
    anchor_name, anchor_entity = ranked[0][1], ranked[0][2]
    anchor_column_text = _column_text(anchor_entity)

    # 第二表：表描述含问题里的机构泛称词（具体→泛化），列描述含问题指标词；
    # 问题没点名具体编号时排除单分支历史表（“分公司35”这类）。
    branch_token_in_question = bool(re.search(r"分公司\d+|营业部\d+", text))
    for org_word in _CROSS_ORG_WORDS:
        if org_word not in text:
            continue
        for score, name, entity in ranked[1:]:
            if name == anchor_name or score <= 0:
                continue
            description = str(entity.get("description") or "")
            if org_word not in description:
                continue
            if (not branch_token_in_question
                    and re.search(r"分公司\d+|营业部\d+", description)):
                continue
            column_text = _column_text(entity)
            if not any(word.casefold() in column_text.casefold()
                       for word in metric_words):
                continue
            if score < 3 and _column_text(entity) == anchor_column_text:
                continue
            return [anchor_name, name]
    return []


def _best_semantic_entity_with_scope(
    question: str, entities: list,
    *, anchor_boosts: dict[str, int] | None = None,
    anchor_positions: dict[str, int] | None = None,
    anchor_raw: dict[str, int] | None = None,
) -> tuple[str, list[str]]:
    """多表语义源：先按机构粒度收缩，再按问题与列注释选表；返回 (pin, 实体池)。

    池 = 规则收缩后的候选实体名（无规则命中时为空列表 = 不限制）。有唯一最优
    就 pin；打平/分数不足返回空 pin + **池**，由 `ask_data_source` 只在池内选，
    禁止回退到全库（否则“分公司”问题会落到营业部表）。

    `anchor_boosts`（P0 语义锚点，默认 None）：业务实体命中 → 当前数据源编译
    实体的有限加分（≤3）。**只在原本打平/低于阈值时**参与，不翻转已有唯一最高分，
    因此不会改变存量 KB 已选对的表。
    """
    question_grams = _cjk_grams(question)
    if not question_grams:
        return "", []
    scoped = _org_scope_candidates(question, entities)
    pool = scoped or entities
    pool_names = [
        str(entity.get("name") or "")
        for entity in pool
        if isinstance(entity, dict) and str(entity.get("name") or "")
    ]
    if len(pool) == 1 and scoped:
        return pool_names[0] if pool_names else "", pool_names
    scored: list[tuple[int, str]] = []
    for entity in pool:
        if not isinstance(entity, dict):
            continue
        name = str(entity.get("name") or "")
        if not name:
            continue
        score = len(question_grams & _cjk_grams(_entity_text(entity)))
        scored.append((score, name))
    if not scored:
        return "", (pool_names if scoped else [])
    scored.sort(reverse=True)
    best_score, best_name = scored[0]
    second = scored[1][0] if len(scored) > 1 else 0
    if best_score < 3 or best_score <= second:
        # 打平/不足：锚点只在这一档做有限排序增强（不覆盖已有的唯一最高分）。
        if anchor_boosts:
            boosted = sorted(
                ((score + int(anchor_boosts.get(name, 0)), name)
                 for score, name in scored),
                reverse=True,
            )
            boosted_best, boosted_name = boosted[0]
            boosted_second = boosted[1][0] if len(boosted) > 1 else 0
            if (boosted_best >= 3 and boosted_best > boosted_second
                    and boosted_best > best_score):
                return boosted_name, pool_names
            # 封顶后同分：先看未封顶的交集分数（“检验数量”题 AOI 4 分 >
            # QC 3 分），仍同分再按问题中首次出现位置。
            if anchor_raw:
                tied = [name for score, name in boosted
                        if score == boosted_best]
                tied.sort(key=lambda name: anchor_raw.get(name, 0),
                          reverse=True)
                if tied and anchor_raw.get(tied[0], 0) >= 3:
                    second_raw = (anchor_raw.get(tied[1], 0)
                                  if len(tied) > 1 else 0)
                    if anchor_raw.get(tied[0], 0) > second_raw:
                        return tied[0], pool_names
            # 多个实体同分：按问题中首次出现位置选（如“QC与AOI…”
            # 应选 QC）。位置来自抽象 Schema 的别名/显示名。
            if anchor_positions:
                tied = sorted(
                    (name for score, name in boosted
                     if score == boosted_best),
                    key=lambda name: anchor_positions.get(name, 10 ** 9))
                if tied and anchor_positions.get(tied[0], 10 ** 9) < 10 ** 9:
                    return tied[0], pool_names
        return "", (pool_names if scoped else [])
    return best_name, pool_names


async def _anchor_cross_table(
    tenant_id: str, kb_id: str, ds_id: str,
    question: str, entities: list, *, pin: str = "",
) -> tuple[str, list[str], str] | None:
    """问题跨多表：按抽象关系落点返回 (主表, 额外表, join 提示)。

    触发：显式跨表词（全流程/穿透/综合…）**或**问题同时命中 ≥2 个业务实体。
    显式表类型（暂停/当前工序/过站/测试）优先决定主表；其余情况**保留自动
    pin 的主表**（只补 extras），避免跨表触发把已经选对的表改错。
    只使用**已验证的等值 join 边**生成 join 提示；没有边的表只注入列清单，
    让模型自己决定是否 join（不猜等值关系）。
    """
    if not question:
        return None
    trigger = bool(_CROSS_ANCHOR_WORDS.search(question))
    # 只在显式跨表词时正常触发；“命中 ≥2 实体”交给拒答/空结果后的兜底重试。
    # 否则国投这类“分公司+指标”多实体问题会被注入多表，模型反而拒答。
    if not trigger:
        return None
    try:
        async with get_db_session() as session:
            row = await OntologyAbstractSchemaRepository(session).get_by_kb(
                tenant_id, kb_id)
        if row is None or str(getattr(row, "status", "") or "") != "active":
            return None
        schema = getattr(row, "schema", None)
        if not isinstance(schema, dict) or not schema.get("entities"):
            return None
        compiled_entities = {
            str(entity.get("name") or ""): entity
            for entity in entities
            if isinstance(entity, dict) and entity.get("name")
        }
        bundles = {ds_id: {"entities": compiled_entities}}
        boosts = _abstract_anchor_boosts(
            schema, bundles, question=question, data_source_id=ds_id)
        hit = [name for name, score in boosts.items() if score > 0]
        if not boosts or (not trigger and len(hit) < 2):
            return None
        attr_boosts = _abstract_attribute_boosts(
            schema, bundles, question=question, data_source_id=ds_id)
        positions = _abstract_anchor_positions(
            schema, bundles, question=question, data_source_id=ds_id)
        raw_boosts = _abstract_anchor_raw_boosts(
            schema, bundles, question=question, data_source_id=ds_id)
        edges = _verified_join_edges(schema, bundles)
        degree: dict[str, int] = {}
        for edge in edges:
            degree[edge["from_table"]] = degree.get(edge["from_table"], 0) + 1
            degree[edge["to_table"]] = degree.get(edge["to_table"], 0) + 1
        # 抽象实体 ↔ 编译实体 + 关系图（不要求 backing：注入表不强制 join）。
        abstract_to_compiled: dict[str, str] = {}
        compiled_to_abstract: dict[str, str] = {}
        for entity in schema.get("entities") or []:
            if not isinstance(entity, dict) or not entity.get("name"):
                continue
            name = str(entity["name"])
            for source in entity.get("sources") or []:
                if not isinstance(source, dict):
                    continue
                if source.get("included") is False:
                    continue
                if str(source.get("data_source_id") or "") != ds_id:
                    continue
                compiled = str(source.get("entity_name") or "")
                if compiled and compiled in compiled_entities:
                    abstract_to_compiled.setdefault(name, compiled)
                    compiled_to_abstract.setdefault(compiled, name)
        adjacency: dict[str, set[str]] = {}
        for relation in schema.get("relations") or []:
            if not isinstance(relation, dict):
                continue
            source = str(relation.get("source") or "")
            target = str(relation.get("target") or "")
            if source in abstract_to_compiled and target in abstract_to_compiled:
                adjacency.setdefault(source, set()).add(target)
                adjacency.setdefault(target, set()).add(source)
        candidates = [name for name in boosts if boosts.get(name, 0) > 0]
        if not candidates:
            return None
        # 主表：问题指标词命中属性描述的实体优先（如“AOI 检验批次/缺陷数”→AOI），
        # 否则选有已验证边的实体（否则相邻表无法 join）。
        # 工序停留/在制类问题例外：主表必须是过站表（测试表也有 in/out 时间，
        # 但口径是工序进出站记录）；暂停类问题同理用过站/暂停表。
        process_main = ""
        pause_main = ""
        test_main = ""
        current_main = ""
        for compiled, entity in compiled_entities.items():
            attr_text = " ".join(
                f"{attr.get('name') or ''} {attr.get('description') or ''}"
                for attr in entity.get("attributes") or []
                if isinstance(attr, dict))
            if ("process_name" in attr_text or "工序名称" in attr_text):
                if "in_time" in attr_text and "out_time" in attr_text:
                    process_main = compiled
            if "pause_time" in attr_text and "resume_time" in attr_text:
                pause_main = compiled
            if "current_process" in attr_text:
                current_main = compiled
            if ("test_type" in attr_text
                    and ("bin1" in attr_text or "machine_name" in attr_text)):
                test_main = compiled
        if pause_main and "暂停" in question and pause_main in candidates:
            main = pause_main
        elif (current_main and _CURRENT_PROCESS_WORDS.search(question)
                and current_main in candidates):
            main = current_main
        elif (process_main and _PROCESS_STAY_WORDS.search(question)
                and process_main in candidates):
            main = process_main
        elif (test_main and _TEST_MAIN_WORDS.search(question)
                and test_main in candidates):
            main = test_main
        elif pin and pin in candidates:
            # 已有自动 pin：保留它做主表，跨表只补 extras。跨表触发不应把
            # 已经选对的表改错（国投的“营业支出率/完成度”题曾因此拒答）。
            main = pin
        else:
            raw_main = max(candidates,
                           key=lambda name: raw_boosts.get(name, 0))
            raw_top = raw_boosts.get(raw_main, 0)
            raw_tied = [name for name in candidates
                        if raw_boosts.get(name, 0) == raw_top]
            if raw_top >= 3 and len(raw_tied) == 1:
                main = raw_main
            else:
                attr_main = max(
                    candidates,
                    key=lambda name: (attr_boosts.get(name, 0),
                                      boosts.get(name, 0), name))
                if len(candidates) > 1 and attr_boosts.get(attr_main, 0) > 0:
                    main = attr_main
                else:
                    linked_candidates = [name for name in candidates
                                         if name in degree]
                    if linked_candidates:
                        main = max(linked_candidates, key=lambda name: (
                            degree.get(name, 0), boosts.get(name, 0), name))
                    else:
                        main = max(candidates, key=lambda name: (
                            boosts.get(name, 0), name))
        # extras：主表的 1 跳关系邻居优先（join 中间表，如 AOI→工单），再放问题
        # 命中的其他实体，最后补 2 跳邻居（如工单→客户）。“AOI 的东莞A”题若先放
        # 命中表会把工单挤出前 3，模型就没有可 join 的中间表。
        extras: list[str] = []
        main_abstract = compiled_to_abstract.get(main, "")
        first_hop = sorted(
            adjacency.get(main_abstract, ()) if main_abstract else (),
            key=lambda item: positions.get(
                abstract_to_compiled.get(item, ""), 10 ** 9))
        for node in first_hop:
            compiled = abstract_to_compiled.get(node)
            if compiled and compiled != main and compiled not in extras:
                extras.append(compiled)
        for name, _score in sorted(
                boosts.items(), key=lambda item: item[1], reverse=True):
            if name != main and name not in extras:
                extras.append(name)
        visited = {main_abstract} if main_abstract else set()
        visited.update(first_hop)
        frontier = set(first_hop)
        next_frontier: set[str] = set()
        for node in frontier:
            for neighbour in adjacency.get(node, ()):
                if neighbour not in visited:
                    visited.add(neighbour)
                    next_frontier.add(neighbour)
        for node in sorted(
                next_frontier,
                key=lambda item: positions.get(
                    abstract_to_compiled.get(item, ""), 10 ** 9)):
            compiled = abstract_to_compiled.get(node)
            if compiled and compiled != main and compiled not in extras:
                extras.append(compiled)
        extras = extras[:5]
        if not extras:
            return None
        selected = {main, *extras}
        hints = [
            f"{edge['from_table']}.{edge['from_column']} = "
            f"{edge['to_table']}.{edge['to_column']}"
            for edge in edges
            if edge["from_table"] in selected and edge["to_table"] in selected
        ]
        hint = ""
        if hints:
            hint = ("问题跨多表：请在同一 SQL 中按以下已确认的等值关系 join："
                    + "；".join(hints[:4]))
        logger.info(
            "抽象跨表锚点: kb=%s ds=%s main=%s extras=%s hint=%s",
            kb_id, ds_id, main, extras, hint)
        return main, extras, hint
    except Exception as exc:  # noqa: BLE001 —— 跨表锚点是增益项
        logger.info(
            "抽象跨表锚点计算失败（跳过）: kb=%s ds=%s err=%s", kb_id, ds_id, exc)
        return None


async def _fallback_cross_table(
    tenant_id: str, kb_id: str, ds_id: str, question: str,
    pin: str, entities: list,
) -> tuple[str, list[str], str] | None:
    """单表拒答后的跨表兜底：注入关系邻居/问题命中表 + 已验证 join 提示。

    与 `_anchor_cross_table` 的区别：不要求触发词，只在模型已经明确拒答
    （“这张表没有…/表不在 schema”）后调用，正常单表题不会被扩展。
    """
    if not question:
        return None
    try:
        async with get_db_session() as session:
            row = await OntologyAbstractSchemaRepository(session).get_by_kb(
                tenant_id, kb_id)
        if row is None or str(getattr(row, "status", "") or "") != "active":
            return None
        schema = getattr(row, "schema", None)
        if not isinstance(schema, dict) or not schema.get("entities"):
            return None
        compiled_names = {
            str(entity.get("name") or "")
            for entity in entities
            if isinstance(entity, dict) and entity.get("name")
        }
        compiled_entities = {
            str(entity.get("name") or ""): entity
            for entity in entities
            if isinstance(entity, dict) and entity.get("name")
        }
        abstract_to_compiled: dict[str, str] = {}
        compiled_to_abstract: dict[str, str] = {}
        for entity in schema.get("entities") or []:
            if not isinstance(entity, dict) or not entity.get("name"):
                continue
            name = str(entity["name"])
            for source in entity.get("sources") or []:
                if not isinstance(source, dict):
                    continue
                if source.get("included") is False:
                    continue
                if str(source.get("data_source_id") or "") != ds_id:
                    continue
                compiled = str(source.get("entity_name") or "")
                if compiled and compiled in compiled_names:
                    abstract_to_compiled.setdefault(name, compiled)
                    compiled_to_abstract.setdefault(compiled, name)
        if not abstract_to_compiled:
            return None
        adjacency: dict[str, set[str]] = {}
        for relation in schema.get("relations") or []:
            if not isinstance(relation, dict):
                continue
            source = str(relation.get("source") or "")
            target = str(relation.get("target") or "")
            if source in abstract_to_compiled and target in abstract_to_compiled:
                adjacency.setdefault(source, set()).add(target)
                adjacency.setdefault(target, set()).add(source)
        bundles = {ds_id: {"entities": compiled_entities}}
        boosts = _abstract_anchor_boosts(
            schema, bundles, question=question, data_source_id=ds_id)
        main_abstract = compiled_to_abstract.get(pin, "")
        if not main_abstract and boosts:
            best = max(boosts, key=lambda name: boosts[name])
            main_abstract = compiled_to_abstract.get(best, "")
            if main_abstract:
                pin = best
        # 候选：问题命中的其他实体（优先）→ 主表 1 跳邻居 → 2 跳邻居
        candidates: list[str] = []
        for compiled, _score in sorted(
                boosts.items(), key=lambda item: item[1], reverse=True):
            if compiled == pin or compiled not in compiled_to_abstract:
                continue
            if compiled not in candidates:
                candidates.append(compiled)
        visited = {main_abstract} if main_abstract else set()
        frontier = {main_abstract} if main_abstract else set()
        for _depth in range(2):
            next_frontier: set[str] = set()
            for node in frontier:
                for neighbour in adjacency.get(node, ()):
                    if neighbour not in visited:
                        visited.add(neighbour)
                        next_frontier.add(neighbour)
            for node in next_frontier:
                compiled = abstract_to_compiled.get(node)
                if compiled and compiled != pin and compiled not in candidates:
                    candidates.append(compiled)
            frontier = next_frontier
        extras = candidates[:3]
        if not extras:
            return None
        edges = _verified_join_edges(schema, bundles)
        selected = {pin, *extras}
        hints = [
            f"{edge['from_table']}.{edge['from_column']} = "
            f"{edge['to_table']}.{edge['to_column']}"
            for edge in edges
            if edge["from_table"] in selected and edge["to_table"] in selected
        ]
        hint = ""
        if hints:
            hint = ("问题跨多表：请在同一 SQL 中按以下已确认的等值关系 join："
                    + "；".join(hints[:4]))
        return pin or "", extras, hint
    except Exception as exc:  # noqa: BLE001 —— 跨表兜底是增益项
        logger.info("跨表拒答兜底失败（跳过）: kb=%s ds=%s err=%s",
                    kb_id, ds_id, exc)
        return None


async def _anchor_boosts_for_ds(
    tenant_id: str, kb_id: str, ds_id: str,
    question: str, entities: list,
) -> tuple[dict[str, int], dict[str, int], dict[str, int]]:
    """active 抽象 Schema → (有限加分, 实体位置, 未封顶分数)。

    位置与未封顶分数只用于打平 tie-break；失败都返回空。
    """
    if not question:
        return {}, {}, {}
    try:
        async with get_db_session() as session:
            row = await OntologyAbstractSchemaRepository(session).get_by_kb(
                tenant_id, kb_id)
        if row is None or str(getattr(row, "status", "") or "") != "active":
            return {}, {}, {}
        schema = getattr(row, "schema", None)
        if not isinstance(schema, dict) or not schema.get("entities"):
            return {}, {}, {}
        bundles = {
            ds_id: {"entities": {
                str(entity.get("name") or ""): entity
                for entity in entities
                if isinstance(entity, dict) and entity.get("name")
            }},
        }
        boosts = _abstract_anchor_boosts(
            schema, bundles, question=question, data_source_id=ds_id)
        positions = _abstract_anchor_positions(
            schema, bundles, question=question, data_source_id=ds_id)
        raw = _abstract_anchor_raw_boosts(
            schema, bundles, question=question, data_source_id=ds_id)
        logger.info(
            "抽象锚点: kb=%s ds=%s boosts=%s positions=%s raw=%s",
            kb_id, ds_id, boosts, positions, raw)
        return boosts, positions, raw
    except Exception as exc:  # noqa: BLE001 —— 锚点是增益项，失败即跳过
        logger.info(
            "抽象锚点计算失败（跳过）: kb=%s ds=%s err=%s", kb_id, ds_id, exc)
        return {}, {}, {}


def _best_semantic_entity(question: str, entities: list) -> str:
    """兼容包装：只要 pin（测试与调用方沿用）。"""
    return _best_semantic_entity_with_scope(question, entities)[0]


async def _auto_pin_single_entity(
    tenant_id: str, kb_id: str, ds_id: str,
    *, question: str = "", semantic_store: bool = False,
) -> tuple[str, list[str]]:
    """无显式 pin 时选实体，返回 `(pin, 实体池)`。

    - 单表源：直接 pin 唯一实体（所有数据源）；
    - 多表 semantic 源：规则收缩 + 列注释重合度挑表；池内有歧义时只返回池，
      `ask_data_source` 在池内选，不回退全库。
    """
    try:
        from . import schema_read

        row = await schema_read.load_compiled_row(tenant_id, kb_id, ds_id)
    except Exception:  # noqa: BLE001 — 自动 pin 是增能项，失败退回无 pin
        return "", []
    entities = (row or {}).get("entity_types") or []
    if len(entities) == 1 and isinstance(entities[0], dict):
        name = str(entities[0].get("name") or "")
        return name, ([name] if name else [])
    if semantic_store and len(entities) > 1:
        boosts, positions, raw = await _anchor_boosts_for_ds(
            tenant_id, kb_id, ds_id, question, entities)
        pin, scope = _best_semantic_entity_with_scope(
            question, entities, anchor_boosts=boosts,
            anchor_positions=positions, anchor_raw=raw)
        logger.info(
            "自动 pin: kb=%s ds=%s pin=%s scope=%s boosts=%s positions=%s raw=%s",
            kb_id, ds_id, pin, scope, boosts, positions, raw)
        return pin, scope
    return "", []


async def _targets(
    tenant_id: str,
    kb_ids: list[str],
    pins: dict[str, str],
    *,
    question: str = "",
) -> list[tuple[str, str, str, str, list[str]]]:
    """展开 (kb_id, data_source_id, source_name, pinned_entity, entity_scope)。"""
    out: list[tuple[str, str, str, str, list[str]]] = []
    for kb_id in kb_ids:
        async with get_db_session() as session:
            kb = await KnowledgeInfoRepository(session).get_required(kb_id, tenant_id)
            if not bool(getattr(kb, "structured_enabled", False)):
                # 与 router 同口径：结构化关闭按「零源」处理，不是故障。
                continue
            sources = await KnowledgeDataSourceRepository(session).list_by_kb(
                tenant_id, kb_id
            )
        db_sources = [
            s for s in sources if str(getattr(s, "access_type", "")) == "database"
        ]
        if not db_sources:
            continue
        # 虚拟语义源没有 active 发布时**不进入候选池**：未发布的表既不能召回，
        # 也不该让用户看到「这个源没数据」以外的旧编译 Schema 结果。
        async with get_db_session() as session:
            pub_repo = VirtualSemanticPublicationRepository(session)
            filtered_sources = []
            for source in db_sources:
                mode = str(
                    (getattr(source, "config_json", None) or {})
                    .get("semantic_mode") or "")
                if mode == "virtual":
                    active = await pub_repo.get_active(
                        tenant_id, kb_id, str(source.id))
                    if active is None:
                        continue
                # managed 源不再进入实时查询候选；受管表由内部
                # semantic_store 源承载，查询口径固定为平台快照。
                if mode == "managed":
                    continue
                filtered_sources.append(source)
        db_sources = filtered_sources
        if not db_sources:
            continue
        ids = {str(s.id): s for s in db_sources}
        pinned = [(ds, ent) for ds, ent in pins.items() if ds in ids]
        if pinned:
            out.extend(
                (kb_id, ds, str(ids[ds].name or ds), ent, [])
                for ds, ent in pinned
            )
        else:
            for source in db_sources:
                ds_id = str(source.id)
                config = getattr(source, "config_json", None) or {}
                entity, scope = await _auto_pin_single_entity(
                    tenant_id, kb_id, ds_id,
                    question=question,
                    semantic_store=bool(
                        config.get("semantic_store")
                        or config.get("semantic_mode") == "virtual"
                    ),
                )
                out.append((
                    kb_id, ds_id, str(source.name or ds_id), entity, scope,
                ))
    return out


async def ask_targets(
    nl2sql: Any,
    tenant_id: str,
    question: str,
    targets: list[tuple[str, str, str, str, list[str]]],
    *,
    user_id: str = "",
    username: str = "",
    ip: str = "",
    trace_id: str | None = None,
    time_hint: TimeHint | None = None,
) -> list[dict[str, Any]]:
    """对目标 `(kb, ds, name, pin, scope)` 并发调用：**先指标、后 ②**，返回 `DataBlock` 列表。

    `trace_id` 原样下传 `ask_data_source`：本次检索的模型/embedding 调用都归到它。
    `scope` 是规则层收缩后的实体池（空 = 不限制），池外候选不允许被选中。
    """
    sem = asyncio.Semaphore(_MAX_WORKERS)

    async def one(target: tuple[str, str, str, str, list[str]]) -> list[dict[str, Any]]:
        kb_id, ds_id, name, pin, scope = target
        async with sem:
            # 跨表需求（问题点名 >=2 个源文件，如“结合 b1 和 b4”“b6 和 b7”）：
            # 锚点取问题里第一个文件名对应的表，其余表作为额外表注入 SQL 生成
            # （payload 的 schema_preview + guard 白名单），模型据此写同源 join。
            extra_entities: list[str] = []
            cross_table_join_hint = ""
            compiled_entities: list = []
            try:
                from . import schema_read

                row = await schema_read.load_compiled_row(
                    tenant_id, kb_id, ds_id)
                compiled_entities = (row or {}).get("entity_types") or []
                names = _cross_table_entity_names(
                    question, compiled_entities)
                if len(names) >= 2:
                    pin = names[0]
                    extra_entities = names[1:]
                    scope = []
                else:
                    anchor_cross = await _anchor_cross_table(
                        tenant_id, kb_id, ds_id, question, compiled_entities,
                        pin=pin)
                    if anchor_cross is not None:
                        pin, extra_entities, cross_table_join_hint = anchor_cross
                        scope = []
            except Exception:  # noqa: BLE001 —— 识别失败退回单表
                extra_entities = []
            metric_block = None
            if not extra_entities:
                metric_block = await _try_metric(
                    nl2sql, tenant_id, kb_id, question, ds_id, name, time_hint,
                    user_id=user_id, username=username, ip=ip,
                )
            if metric_block is not None:
                return [metric_block]
            try:
                data = await nl2sql.ask_data_source(
                    tenant_id,
                    kb_id,
                    question,
                    data_source_id=ds_id,
                    entity_name=pin,
                    entity_scope=scope or None,
                    extra_entities=extra_entities or None,
                    cross_table_join_hint=cross_table_join_hint,
                    user_id=user_id,
                    username=username,
                    ip=ip,
                    trace_id=trace_id,
                )
            except Exception as exc:  # noqa: BLE001 —— 一个源失败只影响它自己
                logger.warning("数据检索单源失败: ds=%s err=%s", ds_id, exc)
                data = {
                    "ok": False,
                    "reason_code": "call_failed",
                    "reason": f"NL→SQL 调用出错：{type(exc).__name__}: {exc}",
                }
            # 单表拒答（“这张表没有…/表不在 schema”）或 0 行结果 → 按抽象关系
            # 注入邻居表重试一次。正常有结果的单表题不受影响。
            empty_result = (
                isinstance(data, dict) and data.get("ok")
                and int(data.get("row_count") or 0) == 0)
            if (compiled_entities and not extra_entities
                    and isinstance(data, dict)
                    and ((not data.get("ok") and data.get("not_answerable"))
                         or empty_result)):
                fallback = await _fallback_cross_table(
                    tenant_id, kb_id, ds_id, question, pin, compiled_entities)
                if fallback is not None:
                    fb_pin, fb_extras, fb_hint = fallback
                    logger.info(
                        "单表拒答/空结果，跨表兜底重试: ds=%s pin=%s extras=%s",
                        ds_id, fb_pin, fb_extras)
                    try:
                        retry_data = await nl2sql.ask_data_source(
                            tenant_id,
                            kb_id,
                            question,
                            data_source_id=ds_id,
                            entity_name=fb_pin,
                            extra_entities=fb_extras or None,
                            cross_table_join_hint=fb_hint,
                            user_id=user_id,
                            username=username,
                            ip=ip,
                            trace_id=trace_id,
                        )
                        if isinstance(retry_data, dict) and retry_data.get("ok"):
                            # 空结果兜底：重试仍 0 行则不覆盖原结果（避免多跑一轮变噪音）。
                            if (not empty_result
                                    or int(retry_data.get("row_count") or 0) > 0):
                                data = retry_data
                                pin = fb_pin
                                extra_entities = fb_extras
                                cross_table_join_hint = fb_hint
                    except Exception as exc:  # noqa: BLE001 —— 兜底失败保留原拒答
                        logger.info("跨表兜底重试失败（保留原拒答）: %s", exc)
        block = _block_from_ask(name, data, ds_id)
        blocks = [block]
        if block.get("kind") == "answer":
            caliber_block = _block_from_caliber(name, data, ds_id)
            if caliber_block is not None:
                blocks.append(caliber_block)
        return blocks

    grouped = await asyncio.gather(*(one(t) for t in targets))
    return [block for blocks in grouped for block in blocks]


async def run_data_search(
    nl2sql: Any,
    tenant_id: str,
    kb_ids: list[str],
    question: str,
    *,
    pins: dict[str, str] | None = None,
    user_id: str = "",
    username: str = "",
    ip: str = "",
    trace_id: str | None = None,
) -> dict[str, Any]:
    """纯数据检索。`nl2sql` 是 `NL2SQLService`（复用其 `ask_data_source`）。"""
    started = time.monotonic()
    targets = await _targets(
        tenant_id, kb_ids, pins or {}, question=question,
    )
    if not targets:
        return {
            "answer": "所选知识库没有可查询的结构化数据源",
            "source": "data",
            "data_blocks": [],
            "references": [],
            "history_id": None,
            "reasoning": None,
            "rag_used": False,
            "data_supplement": False,
            "timings": {"total_ms": int((time.monotonic() - started) * 1000)},
        }

    time_hint = parse_time_hint(question)
    blocks = await ask_targets(
        nl2sql, tenant_id, question, targets,
        user_id=user_id, username=username, ip=ip, trace_id=trace_id,
        time_hint=time_hint,
    )
    blocks = _prune(blocks)
    return {
        "answer": _answer(blocks),
        "source": "data",
        "data_blocks": blocks,
        "references": [],
        "history_id": None,
        "reasoning": None,
        "rag_used": False,
        "data_supplement": False,
        "timings": {"total_ms": int((time.monotonic() - started) * 1000)},
    }


__all__ = ["ask_targets", "run_data_search"]
