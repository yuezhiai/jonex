#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""② NL→SQL 分源查询：一问一源一条 SQL。

范围边界（spec §二 决策 3）：多源分派、汇总与「不合成统一数字」的呈现全归 ③；
这里只保证「给我一个源，我把它答准答安全」。

**失败不是异常**：答不了（没候选 / 多候选 / 没只读凭据 / 被 guard 拒 / 执行失败）
一律回 `{ok: False, not_answerable: True, reason_code, reason, …}` —— ③ 需要区分
「没有数据答案」与「这次调用坏了」，异常会把两者搅在一起。只有调用方用错
（租户非法、KB 不存在、问题为空）才抛 `JonexException`。

**每个失败出口都会落一条 `outcome="FAILED"` 审计**（收口在 `_fail`）。

`reason_code` 是 ③ 的决策输入（澄清 / 跳过这个源 / 重试）：

| 码 | 什么情况 |
| --- | --- |
| `no_candidate` | 词面没命中任何**已确认**的实体（含「指定的那一对不在候选里」）|
| `ambiguous` | 命中多个 —— `candidates` 一并回给调用方去澄清 |
| `entity_gone` | 源里已经没有这个实体（schema 重生成过）|
| `no_readonly_creds` | 该源没登记只读凭据（**绝不回退写凭据**）|
| `source_gone` / `not_a_database_source` | 源被删 / 被改成非 database（③ 的多源扇出里，一个源的 404 不该掀翻整个提问）|
| `llm_failed` | 生成 SQL 那次调用坏了（超时 / 坏答案）—— 模型抖动，不是「没数据」|
| `not_answerable` | 模型判定「用这些列答不了」|
| `rejected_unsafe_sql` | 被 guard 拒：`rejected_sql` 回带给用户看，**绝不执行**（审计与 warning 见 `_fail`，安全拦截必须留痕）|
| `rejected_sensitive` | 被治理策略拒（密级/标签/行过滤）：`rejected_sql` 回带，**绝不执行** |
| `exec_failed` | 执行失败（超时 / 权限 / 方言）：`sql` 回带便于排查 |

拒绝类两码（`rejected_unsafe_sql` / `rejected_sensitive`）另带 **`rejection_kind`**
细分（观测口径，D1）：`forbidden_pair`（禁止同查）/ `guard`（其它安全闸）/
`deny`（治理密级或策略拒绝）/ `mask_position`（需掩码的列进了谓词/聚合）/
`parse_error` 等改写面故障。它同时进响应体、观测 scene 与诊断归因，**不改 `reason_code`**。
"""

from __future__ import annotations

import asyncio
import datetime
import decimal
import functools
import hashlib
import logging
import re
import time
from typing import Awaitable, Callable

from sqlalchemy import select

from jonex_core.common.audit import schedule_emit
from jonex_core.common.audit_enums import ResourceType
from jonex_core.common.config import config
from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import (
    InvalidParameterError,
    ResourceNotFoundError,
)
from jonex_core.common.i18n import translate
from jonex_core.common.ontology_llm import generate_sql
from jonex_core.common.tenant import require_tenant

from ...models.evolution import EvolutionRun
from ...repository.data_source_repository import KnowledgeDataSourceRepository
from ...repository.knowledge_info_repository import KnowledgeInfoRepository
from ...repository.ontology_abstract_schema_repository import (
    OntologyAbstractSchemaRepository,
)
from ..concept_expansion import expand_candidates
from ..concept_filter import filter_candidates
from ..metrics import shadow as metric_shadow
from ..metrics.time_hint import (
    coverage_violation,
    missing_time_dimension_violation,
    parse_time_hint,
    resolve_question_time,
)
from .date_predicate import (
    date_predicate_violation,
    latest_date_violation,
    negative_duration_violation,
    now_based_duration_violation,
    patch_time_casts,
    time_cast_violation,
)
from .metric_semantics import (
    aoi_defect_rate_violation,
    deleted_filter_violation,
    difference_violation,
    extremes_pair_violation,
    file_token_literal_violation,
    group_count_violation,
    group_marker_filter_violation,
    machine_ranking_threshold_violation,
    metric_semantics_violation,
    patch_extremes_pair,
    rank_filter_violation,
    retest_recovery_violation,
    strip_inspection_positive_filter,
    top_n_limit_violation,
    yield_scope_violation,
)
from ..metrics.compiler import MetricCompileError
from ..metrics.executor import MetricExecutionRejected, execute_metric
from ..metrics.validation import preflight
from ..schema_source import normalize_engine
from ..data_source_service import DataSourceService
from ..document_service import _audit_user_id
from ..evidence_probe import evidence_key
from ..evolution.tokens import EVOLUTION_USERNAME
from . import multiturn
from . import observe
from . import schema_read
from . import semantics
from . import schema_retrieval
from . import value_aliases
from . import verified
from .auto_hints import MAX_RELATED_ENTITIES, build_auto_hints
from .ambiguity import find_ambiguities
from .anchor_fallback import choose_anchor
from .candidates import select_candidate, should_generate_candidate
from .constraints import filter_constraints
from .cte_joins import selected_join_edges
from .dimension_joins import build_dimension_joins
from .evidence import pick_examples, pick_samples
from .exec_errors import classify_exec_error, is_fixable_exec_error
from .fewshot import (load_corpus_examples, load_examples, select_examples)
from .format_predict import predict_format
from .grain_hint import wants_entity_grain
from .hints import merge_hints, normalize_hints
from .left_join_hint import wants_negative_case
from .lineage_search import LineageSearchMixin
from .metric_ask import MetricAskMixin
from .result_contract import attach_blocks
from .result_units import attribute_map, build_column_meta
from .unit_grounding import scale_candidates
from .unit_tester import (
    build_repair_note, evaluate_assertions, failed_assertions, generate_assertions,
)
from .hints_rewrite import rewrite_evidence_hints
from .planner import plan_sql
from .probe_summary import summarize_columns
from .schema_preview import build_schema_preview
from .schema_select import select_schema, should_select_schema
from .sample_rows import SAMPLE_CELL_CHARS, build_sample_sql, normalize_rows
from .projection import ProjectionViolation, check_projection
from .precompile import build_schema_map, check_precompile, format_precompile_note
from .scope import (
    Nl2SqlScope,
    build_scope,
    exec_allowed_tables as _exec_allowed_tables,
    filter_secret_columns as _filter_secret_columns,
    filter_secret_joins as _filter_secret_joins,
    governance_decide as _governance_decide,
    governance_level as _governance_level,
    governance_tags as _governance_tags,
    governance_tables as _governance_tables,
    load_forbidden_pairs as _load_forbidden_pairs,
    load_governance as _load_governance,
)
from .table_ref import ref_matches
from .value_mapping import map_question_values
from .value_grounding import (build_lookup_sql, extract_literals, pick_case_match,
                              pick_value_match, replace_literals)
from .forbidden import filter_joins, prompt_note
from .guard import guard_sql, normalize_dialect_sql, patch_table_suffix
from .joins import JoinPlan, all_join_edges, eligible_joins
from .lineage_source import load_forbidden_pairs_from_db, load_lineage_edges_from_db
from .runner import QueryConcurrencyExceeded, run_readonly
from ..virtual_semantic_publication_service import (
    VirtualSemanticPublicationService,
)
from .result_vote import vote_index

logger = logging.getLogger(__name__)

#: 影子任务强引用（防 GC）；完成即摘除。
_shadow_tasks: set[asyncio.Task] = set()


def _on_shadow_done(task: asyncio.Task) -> None:
    _shadow_tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("[metric-shadow] 后台任务异常（已吞）: %s", exc)


#: 虚拟发布源执行失败 → 明确的原因码（不回落快照 / 历史答案）。
_VIRTUAL_REASON_BY_CATEGORY = {
    "timeout": "virtual_source_timeout",
    "connection": "virtual_source_unavailable",
    "permission": "virtual_source_readonly_violation",
}


def _virtual_exec_reason(exc: BaseException) -> str:
    if isinstance(exc, QueryConcurrencyExceeded):
        return "virtual_concurrency_limit"
    return _VIRTUAL_REASON_BY_CATEGORY.get(
        classify_exec_error(exc).category, "exec_failed")


async def _managed_result_meta(
    tenant_id: str, knowledge_base_id: str, source_object_id: str,
) -> dict:
    """受管入湖结果附带的 active 批次时间 / 来源 / 新鲜度。

    只对 `source_kind=db_table` 的发布返回；文件表格发布不改变既有响应。
    """
    table_ref = str(source_object_id or "").strip()
    if not table_ref:
        return {}
    parts = table_ref.split(".")
    if len(parts) == 2:
        schema, table_name = parts
    else:
        from ..structured_data_asset_service import semantic_schema_name

        schema = semantic_schema_name(tenant_id, knowledge_base_id)
        table_name = table_ref
    try:
        from ...repository.structured_data_asset_repository import (
            KbSemanticPublicationRepository,
        )
        from ..managed_semantic_ingestion_service import _freshness

        async with get_db_session() as session:
            publication = await KbSemanticPublicationRepository(
                session).get_active_by_table(
                    tenant_id, knowledge_base_id, schema, table_name)
        if publication is None or publication.source_kind != "db_table":
            return {}
        return {
            "source_mode": "managed",
            "managed_publication_id": publication.id,
            "managed_batch_id": publication.source_batch_id or "",
            "source_schema": publication.source_schema or "",
            "source_table": publication.source_table or "",
            "source_observed_at": (
                publication.source_observed_at.isoformat()
                if publication.source_observed_at else ""),
            "freshness": _freshness(publication.source_observed_at),
        }
    except Exception as exc:  # noqa: BLE001 —— 元数据是增益项，不阻断答案
        logger.debug("受管入湖结果元数据读取失败: %s", exc)
        return {}

#: B（锚错兜底）：执行失败且属「可修复」白名单时的重试预算（次数，不含首发）。
#: 常量而非开关：纯失败路径上的增益、无行为争议；回滚 = revert。
_RETRY_MAX = 1


# ---------------------------------------------------------------------------
# N1-2 检索式 schema 选择的接线段（纯 helper，无 I/O，便于单测）
# ---------------------------------------------------------------------------

def merge_schema_candidates(base: list[dict], extra: list[dict]) -> list[dict]:
    """把检索候选并进词面候选：按 `(data_source_id, entity_name)` 去重。

    **base 优先**：同键的检索候选不覆盖词面候选（词面命中带 `_score`，是既有
    打分的来源）；只追加 base 里没有的键。返回新列表 + 浅拷贝，不改入参。
    """
    merged: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for candidate in list(base or []) + list(extra or []):
        if not isinstance(candidate, dict):
            continue
        key = (str(candidate.get("data_source_id") or ""),
               str(candidate.get("entity_name") or ""))
        if key in seen:
            continue
        seen.add(key)
        merged.append(dict(candidate))
    return merged


def pick_anchor_candidate(candidates: list[dict],
                          baseline_keys: set[tuple[str, str]],
                          score_map: dict[tuple[str, str], float]
                          ) -> tuple[dict | None, str]:
    """N1-2 v1：检索是**召回增强**，不是锚点排序器。

    基线（词面展开）候选保持锚点优先：只要候选键（`(ds, entity)`）在
    `baseline_keys` 里，就取该候选（按原候选序，即词面排序）。基线一个候选都没有
    时才退回「检索分最高」的候选（`score_map` 降序）。

    返回 `(候选, anchor_choice)`；`anchor_choice` 落在 scene 里：
    `schema_retrieval_baseline_first` / `schema_retrieval_top1` / `""`（无候选）。
    """
    for candidate in candidates or []:
        if not isinstance(candidate, dict):
            continue
        key = (str(candidate.get("data_source_id") or ""),
               str(candidate.get("entity_name") or ""))
        if key in baseline_keys:
            return candidate, "schema_retrieval_baseline_first"
    ranked = sort_candidates_by_score(candidates, score_map)
    if ranked:
        return ranked[0], "schema_retrieval_top1"
    return None, ""


def build_filter_input_candidates(candidates: list[dict]) -> list[dict]:
    """给 `filter_candidates` 的**只读副本**：剥掉检索候选的 `_score`。

    检索分是 0–1000 的 `float`，词面展开分是 1–10 的 `int` —— 混量纲进筛选提示，
    模型会把检索候选当强证据压过基线候选，逼回「检索 top1」锚点（本波要消除的
    退化）。只剥 `match_kind == "schema_retrieval"` 的 `_score`，基线分数原样保留；
    `_matches`/`_attr_hits` 等其余键与顺序不变。返回新列表 + 浅拷贝，不改入参
    （`pre_filter` / `score_map` 仍依赖原分数）。
    """
    prepared: list[dict] = []
    for candidate in candidates or []:
        if not isinstance(candidate, dict):
            prepared.append(candidate)
            continue
        copy = dict(candidate)
        if copy.get("match_kind") == "schema_retrieval":
            copy.pop("_score", None)
        prepared.append(copy)
    return prepared


def sort_candidates_by_score(candidates: list[dict],
                             scores: dict[tuple[str, str], float]) -> list[dict]:
    """按 `scores[(ds, entity)]` 降序排；同分按 `entity_name` 升序（确定性）。

    `filter_candidates` 会剥掉 `_score`，所以分数表必须在筛选**前**从候选上抓，
    筛选后再按 `(ds, entity)` 键回查。缺分的候选按 0 处理。
    """
    return sorted(
        [dict(c) for c in (candidates or []) if isinstance(c, dict)],
        key=lambda candidate: (
            -float(scores.get((candidate.get("data_source_id"),
                               candidate.get("entity_name")), 0.0) or 0.0),
            str(candidate.get("entity_name") or "")))


async def match_verified_query(tenant_id: str, kb_id: str, ds_id: str,
                               question: str, *, engine: str, floor: float
                               ) -> tuple[dict | None, dict | None, str | None,
                                          float, str]:
    """N1-1：匹配 active 模板 → 抽参 → 渲染 → stale 校验。

    返回 `(row, values, sql, score, reason)`；未命中返回 `(None, None, None, 0, "")`。
    `reason` 只在**命中但不可用**时非空（`params` / `render` / `parse` /
    `stale_table` / `unknown_column` / `ambiguous_column`），供观测落 `verified_stale`。
    compiled schema 行缺失时**只做方言解析**（fail-open：运行时由 guard 与数据库兜底）。
    """
    from ...repository.nl2sql_verified_query_repository import (
        Nl2SqlVerifiedQueryRepository,
    )

    async with get_db_session() as session:
        rows = await Nl2SqlVerifiedQueryRepository(session).list_active(
            tenant_id, kb_id, ds_id)
    if not rows:
        return None, None, None, 0.0, ""
    ranked = verified.rank_query(
        question, [r.to_dict() for r in rows], floor=floor)
    if ranked is None:
        return None, None, None, 0.0, ""
    row, score = ranked

    values = verified.extract_params(question, row.get("params") or [])
    if values is None:
        return None, None, None, score, "params"
    try:
        sql = verified.render_template(
            row.get("sql_template") or "", row.get("params") or [], values)
    except ValueError:
        return None, None, None, score, "render"

    compiled = await schema_read.load_compiled_row(tenant_id, kb_id, ds_id)
    if compiled:
        schema_map = build_schema_map(compiled.get("entity_types") or [])
        tables = verified.template_tables(sql, engine)
        if tables is None:
            return None, None, None, score, "parse"
        known = {str(key).casefold() for key in schema_map}
        missing = [
            t for t in tables
            if str(t).split(".")[-1].strip().strip('"[]`').casefold() not in known
        ]
        if missing:
            return None, None, None, score, "stale_table"
        violation = check_precompile(sql, engine=engine, schema_map=schema_map)
        if violation is not None:
            return None, None, None, score, violation.code
    return row, values, sql, score, ""


def inject_retrieved_columns(preview: list[dict],
                             columns_by_table: dict[str, list[str]], *,
                             max_extra: int = 10, max_chars: int = 3000) -> int:
    """把检索命中的**物理列**前缀注入预览同名表；返回实际新增列数。

    - 每表最多 `max_extra` 列；全局预算 `max_chars` 是**总预算**：先扣掉预览
      已用的 `len(table)+Σlen(column)`，只剩差额可注入（不是每张表重给 3000）；
    - 已在预览里的列（按 casefold 判重）不重复加；
    - 就地改 `preview[i]["columns"]`（预览是本次请求的临时结构，无共享）。
    """
    if not preview or not columns_by_table:
        return 0
    per_table = max(0, int(max_extra))
    if per_table <= 0:
        return 0

    def _preview_name(column) -> str:
        raw = column.get("name") if isinstance(column, dict) else column
        return str(raw or "").strip()

    used = 0
    for entry in preview:
        if not isinstance(entry, dict):
            continue
        used += len(str(entry.get("table") or ""))
        columns = entry.get("columns")
        if isinstance(columns, list):
            used += sum(len(_preview_name(column)) for column in columns)
    remaining = max(0, int(max_chars) - used)
    if remaining <= 0:
        return 0
    added_total = 0
    for entry in preview:
        if not isinstance(entry, dict) or remaining <= 0:
            break
        table = str(entry.get("table") or "")
        columns = entry.get("columns")
        retrieved = columns_by_table.get(table) if table else None
        if not retrieved or not isinstance(columns, list):
            continue
        # 列可能是裸字符串（`schema_preview` 默认）或 `{"name": ...}`（
        # `NL2SQL_PREVIEW_DETAILS` 开）—— 注入必须**保持原形状**，否则 payload 混型。
        detailed = any(isinstance(column, dict) for column in columns)
        seen = {
            str((column.get("name") if isinstance(column, dict) else column)
                or "").strip().casefold()
            for column in columns
        }
        seen.discard("")
        prepend: list[str] = []
        for raw in retrieved:
            if len(prepend) >= per_table:
                break
            name = str(raw or "").strip()
            if not name or name.casefold() in seen:
                continue
            cost = len(name) + 1
            if cost > remaining:
                continue
            seen.add(name.casefold())
            prepend.append(name)
            remaining -= cost
        if prepend:
            entry["columns"] = ([{"name": name} for name in prepend] if detailed
                                else prepend) + columns
            added_total += len(prepend)
    return added_total


async def _load_lineage_edges(tenant_id: str, kb_id: str, ds_id: str) -> list:
    """运行时血缘边：开一个短会话读表（`Nl2SqlService` 无状态，没有常驻 session）。

    与同文件的 `_load_concepts` / `_entity_columns` 同姿势。**整个 `async with` 都兜住**：
    `load_lineage_edges_from_db` 的 fail-open 只覆盖 `select/execute/scalars` 那一段；
    行映射的列表推导、`get_db_session` 的进入/退出（commit/close）都在它之外 ——
    这里一并退空图，让「读表抛任何异常都 fail-open」字面为真（血缘是增能项，
    坏了不该让提问坏掉）。
    ⚠️ 编程错误（`AssertionError` / `NameError` / `AttributeError` / `TypeError` /
    `KeyError`）**照抛**：退空图会把 bug 静默伪装成「没有血缘」，反而更难发现。
    """
    try:
        async with get_db_session() as session:
            return await load_lineage_edges_from_db(session, tenant_id, kb_id, ds_id)
    except (AssertionError, NameError, AttributeError, TypeError, KeyError):
        # 编程错误照抛（与 `load_lineage_edges_from_db` 内部的重抛集合同口径）：
        # 宽泛 fail-open 只该兜「库/会话坏了」，不该兜「代码写错了」。
        raise
    except Exception as exc:  # noqa: BLE001 —— 增能项：会话进入/退出与行映射的残余失败也退空图
        logger.warning("血缘边读表会话失败，本次退空图：%s", exc)
        return []


#: 相对时间词（问句含任一词时才把「今天」注入 NL→SQL payload）。
#: 模型此前把「上周」锚到**数据最大日期所在周的前一周**（真机 → 0 行）；
#: 给了 today 它才能按真实日历落到 10-12~18。
_RELATIVE_TIME_WORDS = (
    "上周", "本周", "这周", "下周", "上月", "本月", "下月", "上个月",
    "上季度", "本季度", "去年", "今年", "明年", "昨天", "今天", "明天",
    "最近", "近7天", "近30天", "过去", "前两天",
)


def _today_for_relative_question(question: str) -> str | None:
    """问句含相对时间词 → 返回 ISO 今天（`YYYY-MM-DD`）；否则 None（payload 不追加键）。"""
    q = str(question or "")
    if any(word in q for word in _RELATIVE_TIME_WORDS):
        return datetime.date.today().isoformat()
    return None


def _filter_join_plan(plan: JoinPlan, forbidden_pairs: list) -> JoinPlan:
    """禁止对命中时重建 JoinPlan：剔边，并把不再被任何边引用的 related_tables 一并去掉。"""
    if not forbidden_pairs:
        return plan
    kept = filter_joins(plan.joins, forbidden_pairs)
    if len(kept) == len(plan.joins):
        return plan
    tables = {str(j.get("to_table") or "") for j in kept}
    related = [r for r in (plan.related_tables or [])
               if str(r.get("table") or "") in tables]
    return JoinPlan(joins=kept, related_tables=related, truncated=plan.truncated)


def _coerce_metric_hints(value) -> list[str]:
    """`extra_metric_hints` 的**容器**归一：`str` → `[str]`，list/tuple 原样。

    条数/长度预算**不在这里**管 —— 交给 `merge_hints` 的「超预算丢弃、不抛」
    语义（验真不能因提示变长而 1001）。其它容器类型是调用方用错，抛。
    """
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return list(value)
    raise InvalidParameterError("extra_metric_hints 必须是字符串或字符串数组")


def _hints_meta(texts: list[str]) -> dict:
    """hints 的观测摘要：计数 / 总字符 / 内容哈希前 12 位（**不记原文**）。"""
    if not texts:
        return {}
    blob = "\n".join(texts)
    return {"count": len(texts), "chars": sum(len(t) for t in texts),
            "hash": hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]}


def _sql_hash(sql: str) -> str:
    """执行工具的审计指纹：只记 hash，**不落完整 SQL**（探索语句不是用户答案）。"""
    return hashlib.sha256(str(sql or "").encode("utf-8")).hexdigest()[:12]


def _build_exec_tool(*, source, cfg: dict, engine: str, allowed_tables: set[str],
                     scope: Nl2SqlScope,
                     stats: dict, max_rows: int | None = None,
                     schema_map: dict[str, set[str]] | None = None
                     ) -> Callable[[str], Awaitable[dict]]:
    """构造 `execute_sql` 的异步执行闭包（A3）：normalize → guard → 治理 → 只读执行。

    **探索与最终答案是同一套安全口径**：同一个 guard 白名单/禁止同查、同一个治理
    decide、同一组只读凭据。探索失败**只回错误文本**（工具契约），不抛、不写审计；
    `stats` 只累计 calls/rows/errors，供观测落键。
    """
    max_rows = max(1, int(max_rows if max_rows is not None
                            else config.NL2SQL_EXEC_TOOL_MAX_ROWS))
    timeout = float(config.NL2SQL_EXEC_TOOL_TIMEOUT)

    async def executor(sql: str) -> dict:
        stats["calls"] += 1
        try:
            norm = normalize_dialect_sql(str(sql or "").strip(), engine)
            guarded = scope.guard(norm, engine=engine, max_rows=max_rows,
                                  allowed_tables=allowed_tables)
            if not guarded.ok:
                stats["errors"] += 1
                logger.info("NL→SQL 探索执行被安全闸拒绝: engine=%s reason=%s sql_hash=%s",
                            engine, guarded.reason, _sql_hash(norm))
                return {"error": f"rejected: {guarded.reason}"}
            # A1b：探索与最终答案同一套 schema 校验；未知列只回错误文本，不执行。
            if config.NL2SQL_PRECOMPILE_CHECK and schema_map:
                violation = check_precompile(
                    guarded.sql, engine=engine, schema_map=schema_map)
                if violation is not None:
                    stats["errors"] += 1
                    return {"error": "schema: " + violation.detail +
                                     ". Use only the listed tables and columns."}
            exec_sql = guarded.sql
            if scope.gov_active:
                gov_result = scope.rewrite(exec_sql, engine=engine)
                if not gov_result.ok:
                    stats["errors"] += 1
                    logger.info("NL→SQL 探索执行被治理拒绝: engine=%s reason=%s sql_hash=%s",
                                engine, gov_result.reason, _sql_hash(norm))
                    return {"error": f"rejected: {gov_result.reason}"}
                exec_sql = gov_result.sql
            try:
                result = await asyncio.wait_for(
                    run_readonly(source, cfg, exec_sql), timeout=timeout)
            except asyncio.TimeoutError:
                stats["errors"] += 1
                return {"error": f"execution timed out after {timeout:g}s"}
            rows = list(result.get("rows") or [])[:max_rows]
            raw_count = result.get("row_count")
            row_count = int(raw_count if raw_count is not None else len(rows))
            stats["rows"] += len(rows)
            # guard 已把 LIMIT 钉在 max_rows，回满就是「可能还有更多」——这是**提示**，
            # 不是精确判定（正好 max_rows 行也会标 truncated，模型据此自行收窄）。
            return {"columns": list(result.get("columns") or []), "rows": rows,
                    "row_count": row_count, "truncated": row_count >= max_rows}
        except Exception as exc:  # noqa: BLE001 —— 探索失败不能掀翻整次提问
            stats["errors"] += 1
            return {"error": f"{type(exc).__name__}: {str(exc)[:160]}"}

    return executor


def _prompt_columns(
    columns: list[dict], *, include_desc: bool = False,
) -> list[dict]:
    """喂模型的列清单：只留 `name`（物理列名）/ `type` / `samples`。

    `logical_name` 是内部对账用的（证据、概念落点、治理标签都按本体属性名登记），
    不进 payload —— 模型看到两个名字会犹豫该用哪个。`NL2SQL_COLUMN_DESC=1` 时
    额外带 `description`（截 120 字符）；`include_desc` 供 semantic 发布数据源
    按源强制打开（列注释就是该表的语义契约，不带就等于 c0..cN 裸列名）。
    """
    out = []
    for column in columns or []:
        item = {k: v for k, v in column.items() if k in ("name", "type", "samples")}
        if config.NL2SQL_COLUMN_DESC or include_desc:
            desc = str(column.get("description") or "").strip()[:120]
            if desc:
                item["description"] = desc
        if config.NL2SQL_COLUMN_SEMANTICS:
            for key in ("role", "unit", "grain"):
                value = str(column.get(key) or "").strip()
                if value:
                    item[key] = value[:64]
            values = [str(v)[:64] for v in (column.get("values") or [])][:20]
            if values:
                item["values"] = values
        out.append(item)
    return out


_ORG_KEY_WORDS = ("机构名称", "分支名称", "所属分支", "分公司名称", "分支机构")


def _pick_org_column(entity: dict) -> tuple[str, str] | None:
    """实体的机构维度列（physical_name, description）；没有返回 None。"""
    for attr in entity.get("attributes") or []:
        if not isinstance(attr, dict):
            continue
        desc = str(attr.get("description") or "")
        if any(word in desc for word in _ORG_KEY_WORDS):
            physical = str(attr.get("physical_name") or attr.get("name") or "")
            if physical:
                return physical, desc
    return None


def _org_join_hint(anchor_entity: dict, extra_entity: dict) -> str:
    """跨表 join 键提示：两表都有机构维度列时，指出等值 join 的列。

    真机（题 99）：b8 的“分支名称”与 b7 的“机构名称”是同一分公司维度；
    不提示时模型会照表名/直觉猜 join 列或干脆不 join。
    """
    anchor_column = _pick_org_column(anchor_entity)
    extra_column = _pick_org_column(extra_entity)
    if not anchor_column or not extra_column:
        return ""
    anchor_physical, anchor_desc = anchor_column
    extra_physical, extra_desc = extra_column
    return (
        f"主表的 {anchor_desc}（{anchor_physical}）与附加表的 {extra_desc}"
        f"（{extra_physical}）表示同一分公司（机构维度），"
        f"请按 {anchor_physical} = {extra_physical} 等值 join；"
        f"时间按各自日期列等值匹配"
    )


def _entity_description_from_row(row: dict, entity_name: str) -> str:
    """编译行里该实体的表级描述（发布时写入的业务约定）；没有则空串。"""
    for entity in (row or {}).get("entity_types") or []:
        if not isinstance(entity, dict):
            continue
        if str(entity.get("name") or "") == str(entity_name or ""):
            return str(entity.get("description") or "").strip()
    return ""


def _candidates_in_entity_scope(candidates: list, entity_scope: list[str] | None) -> list:
    """按规则层缩小后的实体池过滤候选；空/None = 不限制（保持原行为）。

    `data_search._org_scope_candidates` 已经按机构粒度缩小了选表池，但若最终
    没 pin（池内打不出唯一最优），`ask_data_source` 原先会回退到**全库候选**，
    于是“分公司”问题可能落到营业部表（41/43 的真机错答）。这里把池带进来，
    池外候选一律排除；若过滤后没有候选，按 `no_candidate` 拒答，不再回退。
    """
    allowed = {
        str(name).strip() for name in (entity_scope or [])
        if str(name or "").strip()
    }
    if not allowed:
        return candidates
    return [
        candidate for candidate in candidates
        if isinstance(candidate, dict)
        and str(candidate.get("entity_name") or "") in allowed
    ]


def _entity_coverage_from_row(row: dict, entity_name: str) -> dict | None:
    """编译行里该实体的日期覆盖（`{from, to}`）；没有该键/形状不完整返回 None。

    `coverage` 由发布 spec 的 `table.coverage` 写入（`_apply_semantic_coverage`），
    经 `_normalize_entity_types` 透传；旧行没有该键 ⇒ 覆盖校验直接跳过（不误伤）。
    """
    for entity in (row or {}).get("entity_types") or []:
        if not isinstance(entity, dict):
            continue
        if str(entity.get("name") or "") != str(entity_name or ""):
            continue
        coverage = entity.get("coverage")
        if not isinstance(coverage, dict):
            return None
        cover_from = str(coverage.get("from") or "").strip()
        cover_to = str(coverage.get("to") or "").strip()
        if not (cover_from and cover_to):
            return None
        return {
            "from": cover_from, "to": cover_to,
            **({"columns": list(coverage["columns"])}
               if isinstance(coverage.get("columns"), list) else {}),
        }
    return None


_DATE_IN_QUESTION = re.compile(
    r"\b\d{4}[/-]\d{1,2}[/-]\d{1,2}\b"
    r"|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*"
    r"\s+\d{1,2},?\s+\d{4}\b",
    re.IGNORECASE,
)


def _want_date_cast(question: str) -> bool:
    """问句里有明确日历日期时才提示「时间戳列先转 date」。"""
    return bool(config.NL2SQL_DATE_CAST_HINT
                and _DATE_IN_QUESTION.search(str(question or "")))


_SUPERLATIVE = re.compile(
    r"\b(highest|lowest|oldest|youngest|largest|smallest|earliest|latest|"
    r"maximum|minimum|most|least|best|worst|fastest|slowest|heaviest|"
    r"lightest|peak|majority|top)\b", re.IGNORECASE)
_COMPARATIVE_OR = re.compile(
    r"\b(older|younger|higher|lower|larger|smaller|earlier|later)\b",
    re.IGNORECASE)
_SUPERLATIVE_EXCLUDE = re.compile(
    r"\b(top\s+\d+|each|respectively|rank)\b", re.IGNORECASE)


def _want_single_row(question: str) -> bool:
    """最高级问句（哪一个最高/最老/最多）要求最终结果单行。"""
    if not config.NL2SQL_SUPERLATIVE_LIMIT:
        return False
    text = str(question or "")
    superlative = bool(_SUPERLATIVE.search(text))
    comparative = (" or " in text.casefold()
                   and bool(_COMPARATIVE_OR.search(text)))
    if not (superlative or comparative):
        return False
    return not _SUPERLATIVE_EXCLUDE.search(text)


_ORDER_INTENT = re.compile(
    r"\b(top\s+\d+|bottom\s+\d+|latest|earliest)\b", re.IGNORECASE)


def _want_null_order(question: str) -> bool:
    """有排序意图（最高级/二选一/top N/latest）时提示显式 NULL 排序。"""
    if not config.NL2SQL_NULLS_ORDER:
        return False
    text = str(question or "")
    return bool(_SUPERLATIVE.search(text) or _COMPARATIVE_OR.search(text)
                or _ORDER_INTENT.search(text))


def _want_single_column(question: str) -> bool:
    """单属性/实体列表问句才提示「只投影一列」；多字段诉求不提示。"""
    if not config.NL2SQL_SINGLE_COLUMN_HINT:
        return False
    text = str(question or "").strip().casefold()
    if not text.startswith(("which ", "what ", "list ", "name ", "who ")):
        return False
    for marker in (" and ", " also ", " as well", " along with ",
                   " indicate ", " give me ", " give their ", " provide "):
        if marker in text:
            return False
    return True


def _want_cte_hint(joins, engine: str) -> bool:
    """多 join（≥2）+ 非 sqlserver 才给 CTE 提示；sqlserver 的 `WITH` 会被 guard 拒。"""
    if not config.NL2SQL_CTE_HINT:
        return False
    if len(list(joins or [])) < 2:
        return False
    return str(engine or "").strip().lower() not in ("sqlserver", "mssql")


async def _record_governance_audit(tenant_id: str, kb_id: str, ds_id: str,
                                   user_id: str | None, decisions: tuple,
                                   sql: str) -> None:
    if not decisions:
        return
    try:
        import hashlib
        from ..governance.audit_service import GovernanceAuditService
        async with get_db_session() as session:
            await GovernanceAuditService(session).record_many(
                tenant_id, kb_id, list(decisions), user_id=user_id,
                data_source_id=ds_id,
                sql_hash=hashlib.sha256(sql.encode("utf-8")).hexdigest())
    except Exception as exc:  # noqa: BLE001 —— 审计 best-effort，不阻断查询
        logger.warning("治理判定审计写入失败（best-effort）：%s", exc)


def _audit_extra(llm_extra: dict | None, retried: bool, first_error: str | None) -> dict | None:
    """审计扩展键的唯一出处（成功/失败两条路共用）。

    多轮档的 `llm_extra`（rounds/tool_calls）原样带；`retried=True` 时追加
    `retried`/`first_error`。**空 dict 归 None** —— 未重试的单次档与今天逐字节相同。
    """
    extra = dict(llm_extra) if llm_extra else {}
    if retried:
        extra["retried"] = True
        extra["first_error"] = first_error
    return extra or None


def _abstract_tool_overrides(row: dict | None) -> tuple[dict[str, str], set[str]]:
    """抽象行 → `(tool_overrides, disabled_tools)`（演化台 `tool_schema`，D3）。

    抽取规则**只有一处实现**（`multiturn.extract_tool_overrides`，与
    `dislike_service.tool_options` 共用）—— 两处各写一遍必然漂移。
    行不存在 → `({}, set())`，调用方转成 None（请求不变）。
    """
    if not row:
        return {}, set()
    return multiturn.extract_tool_overrides(
        row.get("schema"), str(row.get("status") or ""))


async def _abstract_default_deleted_columns(
    tenant_id: str, kb_id: str, ds_id: str, entity_names: set[str],
) -> set[str]:
    """active 抽象 Schema 里声明了默认删除口径的列（物理列名）。

    只认 attribute description 写了「默认只统计 deleted=0」的落点，并限定当前
    数据源与当前编译实体——不能按列名全局收集（工单表 c15 = client_name 与过站表
    c15 = deleted 同名列会互相误伤）。任何失败返回空集（fail-open）。
    """
    names = {str(name) for name in (entity_names or ()) if str(name or "")}
    if not names:
        return set()
    try:
        async with get_db_session() as session:
            row = await OntologyAbstractSchemaRepository(session).get_by_kb(
                tenant_id, kb_id)
        if row is None or str(getattr(row, "status", "") or "") != "active":
            return set()
        schema = getattr(row, "schema", None)
        if not isinstance(schema, dict):
            return set()
        out: set[str] = set()
        for entity in schema.get("entities") or []:
            if not isinstance(entity, dict):
                continue
            for attr in entity.get("attributes") or []:
                if not isinstance(attr, dict):
                    continue
                desc = str(attr.get("description") or "")
                if "默认只统计" not in desc and "默认过滤" not in desc:
                    continue
                for attr_src in attr.get("sources") or []:
                    if not isinstance(attr_src, dict):
                        continue
                    if str(attr_src.get("data_source_id") or "") != ds_id:
                        continue
                    if str(attr_src.get("entity_name") or "") not in names:
                        continue
                    column = str(attr_src.get("attribute_name") or "")
                    if column:
                        out.add(column)
        return out
    except Exception as exc:  # noqa: BLE001 —— 默认口径是增益项
        logger.info("抽象 Schema 默认删除列读取失败（跳过）: kb=%s err=%s",
                    kb_id, exc)
        return set()


def _build_retry_note(sql: str, err: str, *, with_tools: bool) -> str:
    """重试时附在首条 user 消息尾部的反馈文本（两档文案见 spec §4.1，逐字给死）。"""
    if with_tools:
        tail = ("Call `list_related` or `resolve_entity` to confirm the exact column and join "
                "names, then rewrite the SQL. Do not guess names.")
    else:
        tail = ("The exact column and join names are in the information you were given — "
                "check them again and rewrite the SQL. Do not guess names.")
    lowered = str(err or "").casefold()
    hints: list[str] = []
    if "must appear in the group by clause" in lowered or "groupingerror" in lowered:
        hints.append(
            "Every non-aggregated SELECT column (and every ORDER BY expression) must "
            "appear in GROUP BY. Prefer computing COUNT(*) in a subquery grouped by the "
            "entity column, then JOIN that subquery to the other table — do not GROUP BY "
            "again in the outer query.")
    if "does not exist" in lowered or "undefinedcolumn" in lowered:
        hints.append(
            "A column or alias does not exist: use only physical column names from "
            "schema_preview, and make sure every alias used in ORDER BY is defined in "
            "SELECT. In an outer query over a subquery, reference only the subquery's "
            "output aliases — never the original table columns or aggregate expressions.")
    if ("invalid input syntax for type numeric" in lowered
            or "operator does not exist: text -" in lowered):
        hints.append(
            "A column may already be numeric in the database even when the schema "
            "says text. Do not clean numeric columns with NULLIF(col, '') or string "
            "functions; operate on the column directly (SUM(col), col - other).")
    note = (f"Your previous SQL failed at execution: {err}\n"
            f"Previous SQL: {sql}\n{tail}")
    if hints:
        note += "\n" + "\n".join(hints)
    return note


def _build_projection_note(violation: ProjectionViolation) -> str:
    """投影违规的重写反馈（附在 user prompt 尾部；最多触发一次）。"""
    return (
        f"Your previous SQL has a projection problem: {violation.detail}. "
        "Rewrite the SQL so the SELECT list contains exactly the output columns the "
        "question asks for; keep helper columns (ids, names used only for ordering, "
        "join keys, intermediate counts) in WHERE/JOIN/ORDER BY, not in SELECT."
    )


_GROUP_COUNT_WORD = re.compile(r"归属最多|数量最多|家数最多")
_MULTI_ENTITY_WORD = re.compile(r"分别|哪些|哪几家|几家")
_TOP_N_RANGE = re.compile(r"前\s*(\d{1,4})\s*(?:家|名|个|位|只)")
_LATEST_WORD = re.compile(r"最新")
_EXTREME_HIGH = re.compile(r"最高|最大")
_EXTREME_LOW = re.compile(r"最低|最小")


def _static_guard_notes(
    question: str, date_column_tables: dict[str, str],
) -> list[str]:
    """与问题相关的完整口径清单（随首次违规反馈一起给模型）。

    校验按 SQL 现状逐条报；模型重写一次时可能修好 A 又踩坏 B（真机：题 99
    重写加上了最新日期、却把 LIMIT 3 改回 LIMIT 1）。首轮就把问题要求的全部
    口径一次说清，减少第二轮才暴露的问题。
    """
    text = str(question or "")
    notes: list[str] = []
    if _GROUP_COUNT_WORD.search(text):
        notes.append(
            "按归属列 GROUP BY 并用 COUNT(*) 计数，ORDER BY COUNT(*) DESC 返回 "
            "TopN（LIMIT 10 更稳，可覆盖边界并列），不要 LIMIT 1 只取一家。")
    if _MULTI_ENTITY_WORD.search(text):
        notes.append("问题要多个对象的数值：结果返回多行（TopN），不要 LIMIT 1。")
    for match in _TOP_N_RANGE.finditer(text):
        number = match.group(1)
        notes.append(
            f"问题限定了“前{number}家/名”：SQL 要带数量条件"
            f"（排名/得分列 <= {number}，或 ORDER BY 排名 LIMIT {number}）。")
    if _LATEST_WORD.search(text) and date_column_tables:
        examples = "；".join(
            f"{column} = (SELECT MAX({column}) FROM {table})"
            for column, table in list(date_column_tables.items())[:2])
        notes.append(f"“最新”数值要先取最新一天：{examples}。")
    if _EXTREME_HIGH.search(text) and _EXTREME_LOW.search(text):
        notes.append(
            "问题同时要“最高”和“最低”：返回两行，写成 SELECT ... ORDER BY 指标 "
            "DESC LIMIT 1 UNION ALL SELECT ... ORDER BY 指标 ASC LIMIT 1"
            "（每个 SELECT 前不要加括号），或用 MIN/MAX 两列。")
    return notes



def _anchor_tables(source_object_id: str, ent: str) -> set[str]:
    """锚点的白名单项：**有物理表名就只用物理表名**。

    实体名与表名同形时（`Orders` ↔ `public.orders`），把裸实体名也放进白名单会让
    `archive.orders` 被后缀命中 —— 等于把跨 schema 收紧抵消掉。物理表名缺失时才回退实体名。
    """
    table = str(source_object_id or "").strip()
    if table:
        return {table}
    name = str(ent or "").strip()
    return {name} if name else set()


def _build_empty_retry_note(sql: str, columns: list[dict]) -> str:
    """空结果修复的反馈（附在 user prompt 尾部；最多触发一次）。"""
    samples: list[str] = []
    for column in columns or []:
        values = column.get("samples") or []
        if values:
            samples.append(f"{column.get('name')}: {', '.join(str(v) for v in values[:5])}")
    hint = ("Column samples: " + "；".join(samples[:8])) if samples else ""
    simplify = ("Try simplifying some filter conditions first (drop the least "
                "certain predicate), then add filters back one at a time. "
                if config.NL2SQL_EMPTY_SIMPLIFY else "")
    return (
        f"The previous SQL executed successfully but returned 0 rows. Previous SQL: {sql}. "
        "Verify the WHERE/HAVING filters against real values (case, leading/trailing spaces, "
        "date bounds, code mappings) and the join keys, then rewrite the SQL. "
        + simplify
        + "If 0 rows is genuinely correct, return the same SQL unchanged. " + hint
    )


def _is_numeric_score(score) -> bool:
    """可排序/可回传的分数：`int`/`float`，**排除 `bool`**（bool 是 int 子类，会冒充 0/1）。

    N1-2 检索分是 `float`（0–1000，三位小数），只认 `int` 会把它当「无分」，近失
    排序与回传同时退化。
    """
    return isinstance(score, (int, float)) and not isinstance(score, bool)


def _near_miss_rows(pre: list[dict], post: list[dict], filter_status: str) -> list[dict]:
    """候选近失池（≤5 条，`{entity_name, data_source_id, score}`）—— 设计 §5.3b。

    - **真筛过且筛后有命中**（`filter_status == "filtered"` 且 post 非空）→ 取筛后
      **前 5**（保序）；score 从 pre 池按 `(data_source_id, entity_name)` 回填
      （`filter_candidates` 各返回路径都过 `strip_private_keys`，post 已无 `_score`），
      回填不到 → None。
    - **其余情形**（未筛/筛失败 `skipped`·`passthrough`、筛后为空、点名档）→ 取 pre 池
      按 `_score` 降序（缺省视 -1）前 5。
    """
    def _row(c: dict, score) -> dict:
        return {"entity_name": str(c.get("entity_name") or ""),
                "data_source_id": str(c.get("data_source_id") or ""),
                "score": score if _is_numeric_score(score) else None}

    if filter_status == "filtered" and post:
        scores = {(str(c.get("data_source_id") or ""), str(c.get("entity_name") or "")):
                  c.get("_score") for c in pre}
        return [
            _row(c, scores.get((str(c.get("data_source_id") or ""),
                                str(c.get("entity_name") or ""))))
            for c in post[:observe.MAX_NEAR_MISS]
        ]
    ranked = sorted(
        pre,
        key=lambda c: (c.get("_score") if _is_numeric_score(c.get("_score")) else -1),
        reverse=True,
    )
    return [_row(c, c.get("_score")) for c in ranked[:observe.MAX_NEAR_MISS]]


_CALIBER_RE = re.compile(
    r"仅|必须|默认|口径|=0|≠0|>0|归一|首测|剔除|互斥|不可相加|剥离")


def _collect_concept_fields(entities: list, ds_id: str, source_entity: str,
                            column_index: dict[str, str] | None = None,
                            ) -> tuple[list[dict], int]:
    """按 (数据源, 源实体名) 反查**全部**已确认抽象实体的字段落点 → 概念组（spec §5.1/§5.2）。

    - 不依赖 `picked["concept"]`（点名档没有该键）——直接扫全部实体，口径同时覆盖两档；
    - **多个抽象实体共享同一 (ds, 实体) 落点时全部命中、全部注入**（注入是加权提示，
      多注入无害）；
    - `column_index`（键 = **casefold 后的 slug 或物理名**，值 = **物理名**）给出时，
      落点列先解析成物理名再输出（D11：抽象 schema 的落点存的是逻辑 slug，而列清单
      给的是物理名；不解析会把不存在的列写进 SQL），解析不到 → 跳过（`attribute_gone`
      防护：抽象 schema 里的落点可能指向已不存在的真实列，不把死列喂给模型）；
      缺省 `None` = 不校验、原样回显落点名（存量口径）。同组内按**输出名**去重
      （先到者胜）——「slug + 物理名」双形态落点只产一条；
    - **按需**：只对「本源+本实体的落点列集合 ≠ {属性名}」的属性产生——**纯**同名 1:1
      落点不产（列清单里长得一样，注入没有增量；一个都不产时下游 payload 逐字节不变）；
      2026-10-25（P1-5）豁免扩展为「**且**无 role、无任何语义槽」——带槽即增量；
    - `enabled is False` 的落点**先剔除**（人工停用的映射不参与注入；缺键/其它值 = 启用，
      与抽象 schema 的归一化同口径「只有显式 false 是停用」）；
    - `role` 自由文本、非空才带；`filter` / `aggregation` / `grain` 语义槽（映射库约定的
      物理实现）同样 strip 后非空才带；`display_name` 非空才带；
    - 坏输入（非 dict 实体/属性、`attributes`/`sources` 非列表）一律跳过、**不抛**
      （宽容收敛；与 `concept_expansion` 同族）。

    返回 `(concept_fields, 列总数)`；后者供 scene 计数（观测，设计 §5.3）。
    """
    groups: list[dict] = []
    n_columns = 0
    for ent in entities or []:
        if not isinstance(ent, dict):
            continue
        attrs = ent.get("attributes")
        for attr in (attrs if isinstance(attrs, list) else []):
            if not isinstance(attr, dict):
                continue
            attr_name = str(attr.get("name") or "").strip()
            if not attr_name:
                continue
            sources = attr.get("sources")
            columns: list[dict] = []
            emitted: set[str] = set()
            for s in (sources if isinstance(sources, list) else []):
                if not isinstance(s, dict):
                    continue
                if s.get("enabled") is False:
                    continue  # 人工停用的落点：不注入（只有显式 false 是停用）
                if str(s.get("data_source_id") or "") != ds_id:
                    continue
                if str(s.get("entity_name") or "") != source_entity:
                    continue
                col = str(s.get("attribute_name") or "").strip()
                if not col:
                    continue
                if column_index is not None:
                    physical = column_index.get(col.casefold())
                    if not physical:
                        continue  # 落点列已不存在：不把死列喂给模型
                else:
                    physical = col
                if physical in emitted:
                    continue  # slug + 物理名双形态落点：按输出名去重（先到者胜）
                emitted.add(physical)
                item: dict = {"name": physical}
                role = str(s.get("role") or "").strip()
                if role:
                    item["role"] = role
                # 语义槽（P1-5）：映射库约定的物理实现，strip 后非空才带键。
                for key in ("filter", "aggregation", "grain"):
                    value = str(s.get(key) or "").strip()
                    if value:
                        item[key] = value
                columns.append(item)
            if not columns:
                continue
            description = str(attr.get("description") or "").strip()
            # 只注入**口径型**描述（过滤/归一/首测等业务约定）；普通注释不注入，
            # 避免给存量 KB 的概念字段增加噪声（2026-12-10：国投 99 因描述注入选错列）。
            has_caliber = bool(description and _CALIBER_RE.search(description))
            if ({c["name"] for c in columns} == {attr_name}
                    and not has_caliber
                    and not any(k in c for c in columns
                                for k in ("role", "filter", "aggregation", "grain"))):
                continue  # **纯**同名 1:1（无 role、无槽、无口径）：注入无增量
            group: dict = {"name": attr_name}
            display = str(attr.get("display_name") or "").strip()
            if display:
                group["display_name"] = display
            if has_caliber:
                # 属性口径（如“=0 订单 / ≠0 工单”“仅 inspection_qty>0 有效”）
                # 随概念字段进 payload，让模型按业务约定生成 SQL。
                group["description"] = description[:240]
            group["columns"] = columns
            groups.append(group)
            n_columns += len(columns)
    return groups, n_columns


def _target_tables(candidates: list[dict], entity_types: list[dict],
                   data_source_id: str) -> list[str]:
    """候选实体名 → 物理表名（`source_object_id`）。取不到的**跳过**（保守，不炸）。

    ⚠️ 必须转换：`search_paths` 的节点全是**物理表名**（`source_object_id`，如 `dbo.jobs`），
    而候选给的是**实体名**（如 `Jobs`）—— 实体名填进去等于白填（目标加成**永不命中**，
    且**静默无感**，不报错）。见 spec §4.1。

    ⚠️⚠️ **只转换锚点源（`data_source_id`）的候选**：`entity_types` 是锚点源编译 schema 的
    实体，而 `candidates` 横跨本 KB 的**所有源** —— 不过滤的话，**别源的同名候选**会被映射
    到**锚点源**的物理表，**造出一个假目标**。路径图只存在于锚点源的编译 schema 里，别源的
    表**根本不可能出现在图中** ⇒ 别源候选产出的目标天然是噪声，同名时更会**悄悄错排路径**。

    与 `multiturn._list_related` 里那份 `by_table`（`source_object_id → name`）同源但**方向相反**。
    """
    by_name = {str(e.get("name") or ""): str(e.get("source_object_id") or "").strip()
               for e in (entity_types or []) if isinstance(e, dict)}
    out: list[str] = []
    for c in candidates or []:
        if str(c.get("data_source_id") or "") != data_source_id:
            continue
        table = by_name.get(str(c.get("entity_name") or ""))
        if table:
            out.append(table)
    return out


class Nl2SqlService(MetricAskMixin, LineageSearchMixin):
    """无状态；每次调用自己开 session。"""

    def __init__(self) -> None:
        self._ds = DataSourceService()

    async def ask_data_source(
        self, tenant_id: str, kb_id: str, question: str, *,
        data_source_id: str = "", entity_name: str = "",
        user_id: str = "", username: str = "", ip: str = "",
        record_evidence: bool = True, observe_only: bool = False,
        evolution_run_id: str = "", hints: list[str] | str | None = None,
        offset: int = 0,
        entity_scope: list[str] | None = None,
        extra_entities: list[str] | None = None,
        cross_table_join_hint: str = "",
        extra_value_aliases: list[dict] | None = None,
        extra_metric_hints: list[str] | str | None = None,
        extra_metric_names: list[str] | None = None,
        trace_id: str | None = None,
    ) -> dict:
        """进程内问答（router 与演化评测共用同一条链路）。

        `record_evidence=False` 时**成功/失败都不写审计与运行时观测**：演化
        评测会反复问同一批题，把这些当真实用户提问记进审计与观测会污染
        诊断数据（失败归因、采纳率、no_samples 等统计）。默认 True，其它
        调用方行为逐字节不变。

        `observe_only=True`：只记录「零候选」概念缺口（写一条 `no_candidate`
        观测），有候选直接回 `skipped`；**不选源、不调模型、不执行 SQL**。
        router 在数据路径发现零候选时用它补齐演化台的失败样本（否则这类问题
        永远进不了失败列表，别名 run 无样本可提）。

        `evolution_run_id` 非空 **且指向本租户当前 `status ∈ {running, adopting}` 的 run**
        （running=运行中、adopting=采纳中）、**且 `username == EVOLUTION_USERNAME`** =
        这次提问来自**演化基准臂**
        （合成流量）：观测 scene 打上 `evolution_bench` 标记，诊断/点踩读取器整类
        排除（不冲淡真实失败归因），且**不写任何审计**（成功 / 失败 / 治理三条出口；
        `data_source.ask` 与治理判定审计都跳过）—— 合成流量反复跑同一批题，留痕只会
        是噪声。**只认 run id 不够**：普通用户拿到一个合法 run id 不能借此隐身，
        审计照写。指向不存在 / 别的租户 / 非 running|adopting 的 run 一律退成空串（校验本身
        故障也退空，fail-open —— 用户提问不能因为标记校验而失败）；空串或非演化身份
        = 普通用户提问，行为逐字节不变（观测标记仍按 run id 走，P0 取舍不变）。

        `extra_value_aliases`（请求级值同义词，P1 验真用）：形如
        `[{"term": ..., "canonical": ...}]`，与 KB 级 `ontology_synonyms` 合并后
        **同 term 以它为准**（只作用于本次请求、不写库）。合并结果同时用于
        **候选召回前的问句改写**与 SQL 生成 payload 注入 —— 验真候选在召回阶段
        就能生效（否则零候选题仍会在改写前失败）。开关
        `NL2SQL_VALUE_ALIASES_ENABLED` 关闭时整个字段被忽略 —— 与不传逐字节相同。

        `extra_metric_hints`（请求级指标 hints，演化台 metric 验真用）：字符串或
        字符串列表（传 `str` 时整体作为一条），与调用方 `hints` 合并去重后只作用于
        **本次请求**、不写库。与 `hints` 不同，它**不受 `NL2SQL_HINTS` 开关门控**
        —— 验真必须能在生产开关关闭时看到候选指标的效果（`NL2SQL_HINTS` 只决定
        库/调用方的普通 hints 是否进 payload）。边界与自动 hints 同一套预算：
        单条超 500 字符**截断**；合计超 10 条 / 2000 字符时**丢弃超出的部分**
        （extra 先入列，所以被丢的是其后的自动 hints / 值映射等——宁可少一条也不抛）。
        `None` / 空列表 ⇒ 行为与引入前逐字节相同。

        `extra_metric_names`（与 `extra_metric_hints` 并列）：这些名字的指标定义
        **由本次请求覆盖**，自动 hints 不再注入库里的同名旧定义 —— 否则验证一个
        「已存在指标的 update 候选」时，payload 会同时出现旧/新两条「指标 X」的
        自相矛盾指令。名字按 `str(...).strip()` **精确**匹配（不模糊、不比对
        aliases —— 同名才覆盖，与 `apply_metric_entries` 的 upsert 口径一致）。
        `None` / 空 ⇒ 行为逐字节不变。

        `trace_id`：本次检索链路的 trace。非空时原样透传给本链路所有模型 /
        embedding 调用（`generate_sql`、`generate_sql_multiturn`、evidence 改写、
        值映射、探查摘要、格式预测、schema 检索 embedding），使它们能归到同一次
        检索 trace；`None` ⇒ 各 helper 自造 trace，行为与引入前逐字节相同。
        """
        tenant_id = require_tenant(tenant_id)
        # 版本化读取（P1）：每次提问从**空账本**开始 —— 之后 `_load_concepts` /
        # `_entity_columns` 读到的漂移由 `observe.build_scene` 收口进观测 scene。
        # 紧跟 `require_tenant`（租户非法就已经抛了，不必先起账本）、在任何读之前。
        schema_read.start_drift_collection()
        # 语义槽计数（P1-5）：概念字段组装**之前**恒 0（那些早退路径根本没收映射）；
        # 组装后重算。每个 `build_scene` 都带它，`>0` 才落键（按档出现纪律）。
        mapping_slots = 0
        q = (question or "").strip()
        if not q:
            raise InvalidParameterError(message=translate(
                "err.nl2sql.empty_question", fallback="问题不能为空"))
        if len(q) > config.NL2SQL_MAX_QUESTION_LENGTH:
            raise InvalidParameterError(message=translate(
                "err.nl2sql.question_too_long",
                params={"max": config.NL2SQL_MAX_QUESTION_LENGTH},
                fallback=f"问题过长（上限 {config.NL2SQL_MAX_QUESTION_LENGTH} 字）",
            ))
        # 基准标记只对**本租户、运行中/采纳中（running|adopting）**的 run 生效：
        # 否则任何调用方都能把提问伪装成基准流量、从失败诊断里消失。
        # 入口归一**一次**，下游每个
        # `observe.build_scene(evolution_run=…)` 用的都是校验后的值 —— 包括
        # `structured_disabled` 那条早退软失败。空串是普通提问，**不查库**。
        evolution_run_id = (
            await self._valid_evolution_run(tenant_id, evolution_run_id)
            if evolution_run_id else "")
        # 合成流量（演化基准臂）：**校验通过的 run id + 演化身份**双条件才算合成 ——
        # 不写 `data_source.ask` 审计（成功/失败/治理三条出口），观测照写（诊断靠它）。
        # ⚠️ 只认 run id 不够：知道一个合法 run id 的普通用户（`username` 不是
        # `evolution`）若能借此抑制自己的审计，就是一条可用的「隐身」口子；基线臂
        # 的网关 token 与 `upstream.asker_for` 都以 `EVOLUTION_USERNAME` 留痕。
        # 归一之前为空 / 校验不通过（不存在、别租户、非 running/adopting）一律退空串；
        # 任一条件不满足 ⇒ 普通提问，审计照写（观测标记不变）。绑定 `fail` 让 11 个
        # 失败出口不必各自传参（纯机械替换）。
        synthetic = bool(evolution_run_id) and username == EVOLUTION_USERNAME
        # 端到端耗时起点（观测 `total_ms`）：`elapsed_ms` 只覆盖 SQL 执行那一段，
        # 这里从进入问答链路起算。绑定进 `fail`，11 个失败出口才能同样带总耗时。
        started_total = time.monotonic()
        fail = functools.partial(
            self._fail, synthetic=synthetic, t0=started_total,
            evolution_run_id=evolution_run_id, observe_only=observe_only,
        )
        # W1.6 分页：offset 只影响执行 SQL（guard 追加 OFFSET），不改变默认行为。
        if isinstance(offset, bool) or not isinstance(offset, int) or not (
                0 <= offset <= 1_000_000):
            raise InvalidParameterError(
                message="offset 必须是 0..1000000 的整数")
        # N1-1：verified 命中但 stale/不可用时的原因码（未触发时为空串 ⇒ 键不出现）。
        verified_stale_code = ""
        # hints（A2）：开关关时**完全忽略**（请求形状不变）；开时 fail-closed 归一化。
        hint_texts = normalize_hints(hints) if config.NL2SQL_HINTS else []
        # 请求级指标 hints（演化台 metric 验真）：**不受 `NL2SQL_HINTS` 门控** ——
        # 验真必须在生产开关关闭时也能看到候选指标的效果。走 `merge_hints`：
        # 与既有 hints 去重、超预算宁可少一条也不抛（验真不能因提示变长而 1001）。
        # 容器先归一（`str` 整体作一条，不得被逐字符拆开）。
        # `None` / 空 ⇒ 一次都不碰 `hint_texts`，payload 与引入前逐字节相同。
        extra_metric_texts = _coerce_metric_hints(extra_metric_hints)
        if extra_metric_texts:
            hint_texts = merge_hints(hint_texts, extra_metric_texts)
        hints_meta = _hints_meta(hint_texts)
        # KB 存在性**必须在这里硬校验**：解析不到 KB 时下游只会回 `no_candidate`
        # （文案说「没命中任何已对齐的数据实体」），而真因可能是**这个库压根不存在** ——
        # 把调用方写错的 id 说成「数据里没有」，是最难查的那类误导。本模块 docstring
        # 第一段把「KB 不存在」归在「调用方用错要抛」那一档，这里兑现。
        kb = await self._ensure_kb(tenant_id, kb_id)
        # 观测补齐（observe_only）只对结构化库有意义：非结构化库连概念都没有，
        # 记成「零候选」只会把配置门没开说成数据缺口。静默回 skipped、不落任何行。
        if observe_only and not bool(getattr(kb, "structured_enabled", False)):
            return {"ok": False, "not_answerable": True,
                    "reason_code": "skipped", "reason": "该知识库未启用结构化数据支持"}
        # 结构化关闭 = **软失败**（区别于上面的硬 404：库存在、只是这扇门没开）。
        # 在候选/模型/凭据**一切之前**拦下：`structured_disabled` 不是「数据里答不上」，
        # 是「这个 KB 没开结构化支持」—— 继续往下走只会把门没开说成数据没有。
        if not bool(getattr(kb, "structured_enabled", False)):
            # 基准流量（`evolution_run_id` 非空）同样打标记：这条软失败若落成未标记
            # 观测，就会以 `structured_disabled` 混进失败归因。非基准提问保持原样
            # （`scene=None` ⇒ `{}`，与改动前逐字节相同）。
            bench_scene = (
                observe.build_scene(multiturn=config.NL2SQL_MULTITURN, hints_meta=hints_meta,
                                    evolution_run=evolution_run_id, verified_stale=verified_stale_code,
                                    mapping_slots=mapping_slots)
                if evolution_run_id else None)
            return fail(
                tenant_id, user_id, username, ip, q, data_source_id or "",
                "structured_disabled", "该知识库未启用结构化数据支持",
                scene=bench_scene, kb_id=kb_id, record_evidence=record_evidence,
            )

        # 虚拟语义发布：数据源一旦声明为 virtual，没有 active 发布就明确不可用，
        # 不能继续用旧编译 Schema 去召回候选或放宽 allowlist。
        virtual_mode, virtual_publication = "", None
        if data_source_id:
            try:
                virtual_mode, virtual_publication = await self._ds.virtual_query_state(
                    tenant_id, data_source_id)
            except ResourceNotFoundError:
                # 源被删的情况留给后面的 query_config 统一归成 source_gone。
                virtual_mode, virtual_publication = "", None
            if virtual_mode == "virtual" and virtual_publication is None:
                return fail(
                    tenant_id, user_id, username, ip, q, data_source_id,
                    "virtual_source_not_published",
                    "该数据源尚未发布虚拟语义契约，或 active 发布已归档",
                    kb_id=kb_id, entity_name="",
                    record_evidence=record_evidence,
                )
            if virtual_mode == "managed":
                return fail(
                    tenant_id, user_id, username, ip, q, data_source_id,
                    "managed_source_snapshot_only",
                    "该数据源已启用受管入湖，外部库实时查询已关闭；请查询平台语义快照",
                    kb_id=kb_id, entity_name="",
                    record_evidence=record_evidence,
                )

        # 值同义词改写（2026-11-05）：候选召回 / 生成看**改写后**的问句，审计与观测
        # 仍留原问句。此前 P1 只把别名注入 SQL 生成 payload，召回更早看到的是原词面
        # （「华东环保」选不中 `GroupMaster`），于是 no_candidate 卡在注入之前。
        # 合并口径与注入路径**同一份**（库组 ⊕ 请求级 extra，同 term 以 extra 为准）——
        # 否则验真调用传入的未采纳候选在召回阶段无效，no_candidate 验真仍然失败。
        # 开关关 / 零命中 ⇒ `q_retrieval` 与 `q` 相同，行为与引入前逐字节一致。
        q_retrieval, alias_rewrites = (
            value_aliases.rewrite_question(
                q,
                value_aliases._merge_extra(
                    await value_aliases.load_groups(tenant_id, kb_id),
                    extra_value_aliases),
                limit=config.NL2SQL_VALUE_ALIASES_MAX_GROUPS)
            if config.NL2SQL_VALUE_ALIASES_ENABLED else (q, []))
        entities, ds_names = await self._load_concepts(tenant_id, kb_id)
        candidates = expand_candidates(q_retrieval, entities, knowledge_base_id=kb_id)
        if observe_only:
            # 只做概念展开：有候选 = 不是概念缺口，跳过；零候选 = 落一条 no_candidate。
            # 不经过相关性筛/选源/模型/执行，成本只有一次抽象 schema 读取。
            if candidates:
                return {"ok": False, "not_answerable": True,
                        "reason_code": "skipped",
                        "reason": "已命中候选，未记录概念缺口"}
            return fail(
                tenant_id, user_id, username, ip, q, "", "no_candidate",
                "没有命中任何已对齐的数据实体",
                scene=observe.build_scene(
                    evolution_run=evolution_run_id, verified_stale=verified_stale_code,
                    multiturn=config.NL2SQL_MULTITURN, hints_meta=hints_meta,
                    value_alias_rewrite=alias_rewrites or None,
                    filter_status="skipped",
                    mapping_slots=mapping_slots),
                kb_id=kb_id, record_evidence=record_evidence,
            )
        # N1-2 检索式 schema 选择：在**观测补齐早退之后**、相关性筛选之前接线。
        # 没有指定源时整段跳过（表块按源切，无源 = 无从检索，也不该多打一次嵌入）。
        # `score_map` 必须在 `filter_candidates` 剥掉 `_score` **之前**抓；筛选后按
        # `(data_source_id, entity_name)` 回查（见 `sort_candidates_by_score`）。
        schema_retrieval_stats: dict = {}
        schema_retrieval_scene: dict | None = None
        retrieval_columns: dict[str, list[str]] = {}
        score_map: dict[tuple[str, str], float] = {}
        baseline_keys: set[tuple[str, str]] = set()
        if config.NL2SQL_SCHEMA_RETRIEVAL and data_source_id:
            (schema_retrieval_stats, retrieval_columns,
             extra_candidates) = await self._schema_retrieval(
                tenant_id, kb_id, data_source_id, q_retrieval, entities,
                trace_id=trace_id)
            # 合并前抓基线键：检索只补缺，基线候选的锚点优先权不能因合并而丢失。
            baseline_keys = {
                (str(c.get("data_source_id") or ""),
                 str(c.get("entity_name") or ""))
                for c in candidates if isinstance(c, dict)}
            baseline_count = len(candidates)
            if extra_candidates:
                candidates = merge_schema_candidates(candidates, extra_candidates)
            # 真正并进候选池的条数（去重后）：`len(extra_candidates)` 会把与基线
            # 同键的检索候选也算进去，scene 与真实召回增量对不上。
            merged_count = len(candidates) - baseline_count
            score_map = {
                (c.get("data_source_id"), c.get("entity_name")):
                    float(c.get("_score") or 0)
                for c in candidates}
            if schema_retrieval_stats:
                schema_retrieval_scene = {
                    "candidates": merged_count,
                    "unmapped_count": int(
                        schema_retrieval_stats.get("unmapped_count") or 0),
                    "unmapped_top": list(
                        schema_retrieval_stats.get("unmapped_top") or []),
                    "embed_degraded": bool(
                        schema_retrieval_stats.get("embed_degraded")),
                    "anchor_choice": "",
                }
        # 规则层缩小的实体池（2026-12-09）：池外候选（含检索补进的）一律不参与；
        # 池内没有可用候选就按 no_candidate 拒答，不再回退到全库（41/43 真机错答
        # 的直接原因是“分公司”问题在池内打平后回退到营业部表）。
        if entity_scope:
            candidates = _candidates_in_entity_scope(candidates, entity_scope)
        # 近失池（运行时观测，设计 §5.3b）：筛前留一份 —— `filter_candidates` 的各返回
        # 路径恒过 `strip_private_keys`（`_score` 被剥），score 回填只能从这份拿。
        pre_filter = list(candidates)
        # 观测记录器（设计 §5.3a）：在 attempt 循环**之外**创建、跨尝试保留
        # （B 重试第二次的轨迹接着记）；单次档为 None（scene 无 tool_calls 键）。
        # 帽 = 循环 LLM 往返上界（rounds+1，含预算用尽补轮）× 每回合帽 —— **松界**：
        # 单循环的真实记录上界是 max(1, rounds)×每回合帽（补轮直接 break、不经 _consume），
        # 截断只在「B 重试 + 重工具」时才可能触发（保末 N，方向安全）。
        recorder = (observe.ToolRecorder(
            max_calls=(config.NL2SQL_MULTITURN_MAX_ROUNDS + 1)
                      * config.NL2SQL_MULTITURN_MAX_TOOL_CALLS_PER_ROUND)
            if config.NL2SQL_MULTITURN else None)
        filter_status = ""
        if not entity_name:
            # [v2] 相关性筛选（spec 决策 9：点名时整段跳过——点名的意义就是绕过推断，
            # 且 `_pick` 的点名分支不看候选集）。失败/关开关 → 原样（filter 内部兜）。
            # 请求已指定 data_source_id 时，先按源收窄再送筛：多源 KB 里同一问题
            # 可能命中别的源的实体，筛选模型会把目标源的候选一起筛掉（切库场景的
            # 真机问题）。收窄后为空仍走原路径，由 `_pick` 给 no_candidate。
            filter_candidates_in = build_filter_input_candidates(
                self._scope_candidates(candidates, data_source_id))
            candidates, filter_status = await filter_candidates(
                q_retrieval, filter_candidates_in, tenant_id=tenant_id, kb_id=kb_id)
        # N1-2 v1：检索是召回增强，不是锚点排序器。基线（词面）候选仍拿锚点，
        # 检索只补基线没有的实体；只有基线**完全没有**候选时才允许检索 top1 当锚点。
        # 点名 = 调用方已经选好了锚点，检索只富化候选、**不覆盖**；
        # 关档 / 没跑检索 / 候选唯一 → 原 `_pick` 一字不动。
        anchor_choice = ""
        if schema_retrieval_stats and not entity_name and len(candidates) > 1:
            picked, anchor_choice = pick_anchor_candidate(
                candidates, baseline_keys, score_map)
            failure = None
            if picked is None:
                picked, failure = self._pick(
                    candidates, data_source_id, entity_name)
        else:
            picked, failure = self._pick(candidates, data_source_id, entity_name)
        # 单候选（基线为空 / 检索只补进一个）时 `_pick` 直接取它 —— 这个锚点
        # 实际来自检索，也必须记成 `schema_retrieval_top1`，否则 scene 看不出
        # 「没有基线候选、答案是检索给的」。
        if (picked is not None and not anchor_choice and schema_retrieval_stats
                and not entity_name):
            picked_key = (str(picked.get("data_source_id") or ""),
                          str(picked.get("entity_name") or ""))
            if picked_key not in baseline_keys:
                anchor_choice = "schema_retrieval_top1"
        if schema_retrieval_scene is not None and anchor_choice:
            schema_retrieval_scene["anchor_choice"] = anchor_choice
        # 无候选兜底（dev 线 W?）：候选为空且允许回退时，按源选一个锚点再试。
        if (picked is None and config.NL2SQL_NO_CANDIDATE_FALLBACK
                and not entity_name and data_source_id
                and not entity_scope
                and failure is not None
                and failure.get("reason_code") == "no_candidate"):
            picked = await self._fallback_anchor(
                tenant_id, kb_id, data_source_id, q)
            if picked is not None:
                filter_status = "anchor_fallback"
        if picked is None:
            # `failure` 是 `_no_answer(...)` 的返回值（含 ok/not_answerable/reason_code/reason
            # + 可能的 candidates）—— 剥掉壳上那四个键，其余原样透传给 `_fail`。
            code = failure["reason_code"]
            reason = failure["reason"]
            extra = {k: v for k, v in failure.items()
                     if k not in ("ok", "not_answerable", "reason_code", "reason")}
            return fail(tenant_id, user_id, username, ip, q,
                        data_source_id or "", code, reason,
                        scene=observe.build_scene(
                            evolution_run=evolution_run_id, verified_stale=verified_stale_code,
                            multiturn=config.NL2SQL_MULTITURN, hints_meta=hints_meta,
                            value_alias_rewrite=alias_rewrites or None,
                            filter_status=filter_status,
                            near_miss=_near_miss_rows(pre_filter, candidates, filter_status),
                            recorder=recorder,
                            mapping_slots=mapping_slots,
                            schema_retrieval=schema_retrieval_scene),
                        kb_id=kb_id, record_evidence=record_evidence,
                        **extra)

        ds_id, ent = picked["data_source_id"], picked["entity_name"]
        resolved = await self._entity_columns(tenant_id, kb_id, ds_id, ent)
        if resolved is None:
            return fail(
                tenant_id, user_id, username, ip, q, ds_id, "entity_gone",
                f"数据源里已经没有实体 {ent}（schema 可能重生成过）",
                scene=observe.build_scene(multiturn=config.NL2SQL_MULTITURN, hints_meta=hints_meta,
                                          evolution_run=evolution_run_id, verified_stale=verified_stale_code,
                                          value_alias_rewrite=alias_rewrites or None,
                                          anchor=ent, recorder=recorder,
                                          mapping_slots=mapping_slots,
                                          schema_retrieval=schema_retrieval_scene),
                kb_id=kb_id, entity_name=ent,
                record_evidence=record_evidence)
        # 生成前的确定性覆盖校验（2026-12-09）：问题解析出的期间起点不在该表日期
        # 覆盖内 → 直接拒答，不调模型。模型只会「尽力而为」拿部分数据充数
        # （问 5 月却给 11 月、问今年以来却给 16 天日度）。
        compiled_row = await self._compiled_row(tenant_id, kb_id, ds_id)
        coverage = _entity_coverage_from_row(compiled_row, ent)
        table_note = _entity_description_from_row(compiled_row, ent)
        question_time_hint = resolve_question_time(q, coverage)
        if coverage is not None:
            violation = coverage_violation(question_time_hint, coverage)
        else:
            # 表完全没有日期维度（无 coverage）：问题要按某月统计 → 拒答。
            # 列名/描述已用期间承载（如“2026年截止10月综合得分”）时不拒答。
            violation = missing_time_dimension_violation(
                question_time_hint, q, resolved[1])
        if violation:
            return fail(
                tenant_id, user_id, username, ip, q, ds_id,
                "time_out_of_coverage", violation,
                scene=observe.build_scene(
                    multiturn=config.NL2SQL_MULTITURN,
                    hints_meta=hints_meta,
                    evolution_run=evolution_run_id,
                    verified_stale=verified_stale_code,
                    value_alias_rewrite=alias_rewrites or None,
                    anchor=ent, recorder=recorder,
                    mapping_slots=mapping_slots,
                    schema_retrieval=schema_retrieval_scene),
                kb_id=kb_id, entity_name=ent,
                record_evidence=record_evidence)
        question_time_payload = (
            {
                "from": question_time_hint.time_from,
                "to": question_time_hint.time_to,
                "label": question_time_hint.label,
            }
            if question_time_hint is not None else None
        )
        source_object_id, columns, join_plan, samples_by_column, raw_constraints = resolved
        # N1-3：一次提问构建一个 run 级 Scope —— 禁止对 / 治理快照 / 密级 / 表
        # 白名单都从这里出；后续 guard / 治理改写 / 生成前过滤不再各自传参。
        scope = await build_scope(tenant_id, kb_id, ds_id, user_id)
        # 默认删除口径（抽象 Schema 声明）：只读一次，供生成后的 deleted 校验用。
        # 只取当前锚点主表：跨表 SQL 里各表同名删除列会互相误判（过站 c15 与
        # 工单 c15=client_name），extras 表的删除过滤交给模型按列描述自行处理。
        soft_deleted_columns = await _abstract_default_deleted_columns(
            tenant_id, kb_id, ds_id,
            {str(ent)} if ent else set())
        forbidden_pairs = list(scope.forbidden_pairs)
        join_plan = _filter_join_plan(join_plan, forbidden_pairs)
        gov = scope.gov
        gov_active = scope.gov_active
        if gov_active:
            # 生成前预防：无权限看的 secret 列不进注入面（生成后仍有安全闸兜底）。
            columns = scope.filter_columns(columns, source_object_id or ent)
            join_plan = scope.filter_joins(join_plan, source_object_id or ent)
        # 证据按需注入：只给「像枚举」的列；没有证据时一个键都不加（payload 与今天逐字节相同）
        columns = [{**c, **({"samples": samples_by_column[c.get("logical_name") or c["name"]]}
                            if (c.get("logical_name") or c["name"]) in samples_by_column else {})}
                   for c in columns]
        # 口径约束同样按需：只挑**锚点实体自己**的（entity/attribute 两级）、带 expression 的，
        # ≤8 条（2026-10-12 起）；一条都没有时 `generate_sql` 那边一个键都不加（payload 逐字节不变）。
        constraints = filter_constraints(raw_constraints, ent)
        # 生产侧 hints（A2 第二半）：只在 hints 通道 + 自动组装**双开**时做。
        # 材料全部来自本次已读的 schema（编译行 + active 抽象行）；没有材料 =
        # 不追加任何 hint，请求与只开通道时逐字节相同。
        if config.NL2SQL_HINTS and config.NL2SQL_AUTO_HINTS:
            auto = await self._auto_hints(
                tenant_id=tenant_id, kb_id=kb_id, ds_id=ds_id, question=q_retrieval, ent=ent,
                join_plan=join_plan, constraints=constraints, abstract_entities=entities,
                exclude_metric_names=extra_metric_names)
            if auto:
                hint_texts = merge_hints(hint_texts, auto)
                hints_meta = _hints_meta(hint_texts)
        # evidence 改写（P1-2）：有 hints 才触发；失败 fail-open 到原始 hints。
        if config.NL2SQL_HINTS and config.NL2SQL_EVIDENCE_REWRITE and hint_texts:
            rewritten = await rewrite_evidence_hints(
                q_retrieval, hint_texts, tenant_id=tenant_id, kb_id=kb_id,
                user_id=user_id or "", trace_id=trace_id)
            if rewritten:
                hint_texts = merge_hints(hint_texts, rewritten)
                hints_meta = {**_hints_meta(hint_texts), "rewritten": True}
        # S2/S4 共用同一份「列 → 已存样例」：只吃编译证据，不额外查库。
        sample_values = {
            str(c.get("name") or ""): list(c.get("samples") or [])
            for c in columns
            if c.get("name") and c.get("samples")
        } if (config.NL2SQL_HINTS and (
              config.NL2SQL_VALUE_MAPPING or config.NL2SQL_PROBE_SUMMARY
              or config.NL2SQL_AMBIGUITY_PRECHECK)) else {}
        # S7 确定性歧义预检（2026-10-30）：纯规则，不调模型；有证据才追加 hint。
        if config.NL2SQL_HINTS and config.NL2SQL_AMBIGUITY_PRECHECK:
            ambiguity_hints = find_ambiguities(q_retrieval, columns, sample_values)
            if ambiguity_hints:
                hint_texts = merge_hints(hint_texts, ambiguity_hints)
                hints_meta = _hints_meta(hint_texts)
        # S2 语义值映射（2026-10-30）：映射结果必须经列字典校验
        # （`parse_mapping` 只保留真实值）；失败 fail-open。
        if config.NL2SQL_HINTS and config.NL2SQL_VALUE_MAPPING:
            values_by_column = dict(list(sample_values.items())[:5])
            if values_by_column:
                try:
                    mapped = await map_question_values(
                        q_retrieval, values_by_column, hints=hint_texts or None,
                        tenant_id=tenant_id, kb_id=kb_id, user_id=user_id or "",
                        trace_id=trace_id)
                except Exception as exc:  # noqa: BLE001 —— 值映射是增能，失败跳过
                    logger.warning("值映射失败（跳过）: %s", exc)
                    mapped = {}
                mapped_hints = [
                    f"column {column}: the question's value matches these exact "
                    f"stored values: {', '.join(values)}; use them verbatim if "
                    f"filtering on {column}."
                    for column, values in mapped.items() if values
                ]
                if mapped_hints:
                    hint_texts = merge_hints(hint_texts, mapped_hints)
                    hints_meta = _hints_meta(hint_texts)
        # S4 探查→摘要（2026-10-30）：把列样例摘要成枚举/单位/同义词，进 hints。
        if config.NL2SQL_HINTS and config.NL2SQL_PROBE_SUMMARY and sample_values:
            summaries_by_column = dict(list(sample_values.items())[:5])
            try:
                summaries = await summarize_columns(
                    q_retrieval, summaries_by_column, tenant_id=tenant_id, kb_id=kb_id,
                    user_id=user_id or "", trace_id=trace_id)
            except Exception as exc:  # noqa: BLE001 —— 摘要是增能，失败跳过
                logger.warning("探查摘要失败（跳过）: %s", exc)
                summaries = {}
            summary_hints = [
                f"column {column}: {summary}"
                for column, summary in summaries.items() if summary
            ]
            if summary_hints:
                hint_texts = merge_hints(hint_texts, summary_hints)
                hints_meta = _hints_meta(hint_texts)
        # 语义注入档（§五）在 resolved 之后组装：落点列先解析成**物理列名**
        # （D11：抽象 schema 的落点存逻辑 slug，列清单给物理名；不解析会把不存在的
        # 列写进 SQL），再与**真实列**对账、剔除 attribute_gone 的过期条目（不把死列
        # 喂给模型）。开关关 / 没有落点差异时一个组都不产——下游 payload 与 prompt
        # 段逐字节不变。
        concept_fields: list[dict] = []
        n_concept_cols = 0
        if config.NL2SQL_CONCEPT_FIELDS:
            column_index: dict[str, str] = {}
            for c in columns:
                # 键与值都 **strip**：列名带首尾空白时，落点名（查前已 strip）与索引键
                # 永不相等 ⇒ 该落点会被静默当成 `attribute_gone` 丢掉（Task 1 复审遗留）。
                physical = str(c.get("name") or "").strip()
                logical = str(c.get("logical_name") or "").strip() or physical
                if physical:
                    column_index.setdefault(physical.casefold(), physical)
                if logical:
                    column_index.setdefault(logical.casefold(), physical)
            concept_fields, n_concept_cols = _collect_concept_fields(
                entities, ds_id, ent, column_index=column_index)
            # 语义槽计数（P1-5，设计 §5.3）：scene 归因用（`mapping_slots` >0 才落键）。
            mapping_slots = sum(
                1 for g in concept_fields for c in g["columns"]
                for k in ("filter", "aggregation", "grain") if c.get(k))

        # P2-2 小 schema 预览：只在该源表数 ≤ 上限、且无治理策略时生成；
        # 预览表会并入安全闸白名单（否则模型写对了也会被拒）。
        # P2-3 大 schema 分块选择（2026-10-31）：开关开且表数/预算超限时，用选择器
        # （题面 + 锚点/1 跳 + join 连通闭包）替代一次性全量；输出同 `schema_preview` 形状。
        schema_preview: list[dict] = []
        preview_tables: set[str] = set()
        cte_view_used = False
        # CTE 选表与多轮路径共用同一份血缘（只读一次）；关档/未触发时保持 None。
        preloaded_lineage: list | None = None
        cte_entity_types: list[dict] = []
        cte_relation_types: list[dict] = []
        if (config.NL2SQL_SCHEMA_PREVIEW or config.NL2SQL_CTE_VIEW) and not gov_active:
            preview_row = await schema_read.load_compiled_row(tenant_id, kb_id, ds_id)
            if preview_row:
                entity_types = preview_row.get("entity_types") or []
                cte_entity_types = entity_types
                cte_relation_types = preview_row.get("relation_types") or []
                if (config.NL2SQL_CTE_VIEW
                        and should_select_schema(
                            entity_types,
                            budget_tokens=config.NL2SQL_SCHEMA_CONTEXT_BUDGET)):
                    if config.NL2SQL_CTE_LINEAGE:
                        preloaded_lineage = await _load_lineage_edges(
                            tenant_id, kb_id, ds_id)
                    schema_preview, preview_tables = select_schema(
                        entity_types,
                        preview_row.get("relation_types") or [],
                        question=q_retrieval, anchor=ent,
                        related_tables=join_plan.related_tables,
                        budget_tokens=config.NL2SQL_SCHEMA_CONTEXT_BUDGET,
                        max_tables=config.NL2SQL_SCHEMA_MAX_TABLES,
                        lineage_edges=preloaded_lineage,
                        entity_seeds=config.NL2SQL_CTE_ENTITY_SEEDS)
                    cte_view_used = True
                elif config.NL2SQL_SCHEMA_PREVIEW:
                    preview_kwargs = {"anchor": ent,
                                      "related_tables": join_plan.related_tables}
                    if config.NL2SQL_PREVIEW_EXAMPLES:
                        # P2-4a：只读同一行里**已存证据**，不查源库。
                        preview_kwargs.update(
                            include_examples=True,
                            tables_evidence=(preview_row.get("evidence") or {}).get("tables") or {},
                            example_limit=config.NL2SQL_PREVIEW_EXAMPLE_LIMIT,
                            example_budget=config.NL2SQL_PREVIEW_EXAMPLE_BUDGET)
                    if config.NL2SQL_PREVIEW_DETAILS:
                        preview_kwargs.update(include_details=True)
                    schema_preview, preview_tables = build_schema_preview(
                        entity_types, **preview_kwargs)
        # 跨表（P1，2026-12-09）：问题点名多个源文件（“结合 b1 和 b4”“b6 和 b7”）时，
        # 把额外表的列清单并入预览并扩 guard 白名单，模型据此写同源 join。
        extra_date_columns: dict[str, str] = {}
        if extra_entities:
            extra_preview: list[dict] = []
            extra_tables: set[str] = set()
            anchor_entity = next(
                (entity for entity in (compiled_row.get("entity_types") or [])
                 if isinstance(entity, dict)
                 and str(entity.get("name") or "") == ent),
                None,
            )
            for extra_name in extra_entities:
                extra_entity = next(
                    (entity for entity in (compiled_row.get("entity_types") or [])
                     if isinstance(entity, dict)
                     and str(entity.get("name") or "") == extra_name),
                    None,
                )
                if extra_entity is None:
                    continue
                extra_table = str(
                    extra_entity.get("source_object_id") or extra_name)
                extra_columns = []
                for attr in extra_entity.get("attributes") or []:
                    if not isinstance(attr, dict):
                        continue
                    physical = str(
                        attr.get("physical_name") or attr.get("name") or "")
                    if not physical:
                        continue
                    item = {"name": physical,
                            "type": str(attr.get("type") or "string")}
                    desc = str(attr.get("description") or "").strip()[:120]
                    if desc:
                        item["description"] = desc
                        if "日期" in desc:
                            extra_date_columns[physical] = extra_table
                    extra_columns.append(item)
                if not extra_columns:
                    continue
                extra_preview.append({
                    "table": extra_table,
                    "entity": extra_name,
                    "columns": extra_columns,
                })
                extra_tables.add(extra_table)
                if anchor_entity is not None and not cross_table_join_hint:
                    cross_table_join_hint = _org_join_hint(
                        anchor_entity, extra_entity)
            if extra_preview:
                schema_preview = list(schema_preview) + extra_preview
                preview_tables = set(preview_tables) | extra_tables
        # N1-2：把检索命中的**物理列**前缀注入预览同名表（只加列、不加表 ——
        # `preview_tables`/安全闸白名单因此不受影响）。开关关 / 无检索列 → 不调用，
        # 预览与今天逐字节相同。
        retrieval_columns_added = 0
        if (config.NL2SQL_SCHEMA_RETRIEVAL and retrieval_columns
                and schema_preview):
            retrieval_columns_added = inject_retrieved_columns(
                schema_preview, retrieval_columns,
                max_extra=config.NL2SQL_SCHEMA_RETRIEVAL_MAX_EXTRA_COLUMNS)
        # 同库 few-shot（2026-10-29）：按当前表集合从语料里挑 ≤K 条；读不到就跳过。
        # 生产入口（2026-10-30）：路径为空且开 FROM_CORPUS 时，从演化台同库语料读。
        few_shots: list[dict] = []
        if config.NL2SQL_FEWSHOT and (
                config.NL2SQL_FEWSHOT_PATH or config.NL2SQL_FEWSHOT_FROM_CORPUS):
            tables = {str(source_object_id or ent)}
            tables |= {str(t.get("table") or "")
                       for t in (join_plan.related_tables or [])}
            tables |= set(preview_tables)
            try:
                if config.NL2SQL_FEWSHOT_PATH:
                    rows = load_examples(config.NL2SQL_FEWSHOT_PATH)
                else:
                    rows = await load_corpus_examples(
                        tenant_id, kb_id, ds_id,
                        ttl=config.NL2SQL_FEWSHOT_CACHE_TTL)
                few_shots = select_examples(
                    rows, tables, k=config.NL2SQL_FEWSHOT_K, question=q_retrieval)
            except Exception as exc:  # noqa: BLE001 —— 语料是增能，读不到不影响提问
                logger.warning("few-shot 语料读取失败（跳过）: %s", exc)
        preview_stats = {
            "tables": len(schema_preview),
            "example_cols": sum(len(e.get("column_examples") or {})
                                for e in schema_preview),
            "example_chars": sum(len(v) + 2
                                 for e in schema_preview
                                 for vals in (e.get("column_examples") or {}).values()
                                 for v in vals),
        }
        # 大 schema join 提示（2026-10-31）：只在 CTE 选择器生效时加，避免影响小 schema。
        cte_join_hint = bool(config.NL2SQL_CTE_JOIN_HINT and cte_view_used)
        # 行粒度 / 否定条件（2026-11-01）：窄触发，关档提示词逐字节不变。
        grain_hint = bool(config.NL2SQL_GRAIN_HINT and wants_entity_grain(q))
        left_join_hint = bool(
            config.NL2SQL_LEFT_JOIN_HINT and wants_negative_case(q))
        # 结构化 join 边：只对 CTE 选中的表；关档不计算、payload 不变。
        cte_joins: list[dict] = []
        if cte_view_used and config.NL2SQL_CTE_JOIN_EDGES:
            cte_joins = selected_join_edges(
                cte_entity_types, cte_relation_types, preview_tables, anchor=ent)
        # 维度标签 join（2026-11-01）：只在 CTE 生效且开关开时计算；问句不要标签时为空。
        dimension_joins: list[dict] = []
        if cte_view_used and config.NL2SQL_DIMENSION_JOINS:
            dimension_joins = build_dimension_joins(
                cte_entity_types, cte_relation_types, preview_tables, q,
                anchor=ent, max_joins=config.NL2SQL_DIMENSION_JOIN_MAX)
        if cte_view_used:
            preview_stats["cte_view"] = True
            # 诊断用：把选择器实际选中的**表**（只表名、不含列）写进观测，
            # 用于区分「CTE 漏选」与「模型没写 join」。截 64 个，杜绝大 schema 撑大 scene。
            preview_stats["cte_tables"] = sorted(str(t) for t in preview_tables)[:64]
        # N1-2：检索列注入计数（开关关 ⇒ 键不出现，preview_stats 与今天逐字节相同）。
        if config.NL2SQL_SCHEMA_RETRIEVAL:
            preview_stats["retrieval_columns_added"] = retrieval_columns_added

        try:
            target = await self._ds.query_config(tenant_id, ds_id)
        except (ResourceNotFoundError, InvalidParameterError) as exc:
            # 源被删（编译出来的 schema 行**不会跟着删**，所以上面取列那步还找得到）、
            # 或编译后被改成非 database 源 / 引擎本层不支持 —— 都是「这个源用不了」，
            # 与下面 LLM 那条同一口径：③ 会并发扇出到多个源，一个源的 404 不该掀翻整个提问。
            logger.warning("NL→SQL 取连接失败: ds=%s err=%s", ds_id, exc)
            code = ("source_gone" if isinstance(exc, ResourceNotFoundError)
                    else "not_a_database_source")
            return fail(tenant_id, user_id, username, ip, q, ds_id, code,
                        f"{type(exc).__name__}: {str(exc)[:200]}",
                        scene=observe.build_scene(multiturn=config.NL2SQL_MULTITURN, hints_meta=hints_meta,
                                                  evolution_run=evolution_run_id, verified_stale=verified_stale_code,
                                                  value_alias_rewrite=alias_rewrites or None,
                                                  anchor=ent, recorder=recorder,
                                                  concept_fields=len(concept_fields),
                                                  concept_columns=n_concept_cols,
                                                  mapping_slots=mapping_slots,
                                                  schema_retrieval=schema_retrieval_scene),
                        kb_id=kb_id, entity_name=ent,
                        record_evidence=record_evidence)
        if target is None:
            return fail(
                tenant_id, user_id, username, ip, q, ds_id, "no_readonly_creds",
                "该数据源未登记只读凭据，不能执行查询（请在连接池里补只读账号）",
                scene=observe.build_scene(multiturn=config.NL2SQL_MULTITURN, hints_meta=hints_meta,
                                          evolution_run=evolution_run_id, verified_stale=verified_stale_code,
                                          value_alias_rewrite=alias_rewrites or None,
                                          anchor=ent, recorder=recorder,
                                          concept_fields=len(concept_fields),
                                          concept_columns=n_concept_cols,
                                          mapping_slots=mapping_slots,
                                          schema_retrieval=schema_retrieval_scene),
                kb_id=kb_id, entity_name=ent,
                record_evidence=record_evidence)
        if not data_source_id:
            try:
                virtual_mode, virtual_publication = await self._ds.virtual_query_state(
                    tenant_id, ds_id)
            except ResourceNotFoundError:
                virtual_mode, virtual_publication = "", None
            if virtual_mode == "virtual" and virtual_publication is None:
                return fail(
                    tenant_id, user_id, username, ip, q, ds_id,
                    "virtual_source_not_published",
                    "该数据源尚未发布虚拟语义契约，或 active 发布已归档",
                    kb_id=kb_id, entity_name=ent,
                    record_evidence=record_evidence,
                )
            if virtual_mode == "managed":
                return fail(
                    tenant_id, user_id, username, ip, q, ds_id,
                    "managed_source_snapshot_only",
                    "该数据源已启用受管入湖，外部库实时查询已关闭；请查询平台语义快照",
                    kb_id=kb_id, entity_name=ent,
                    record_evidence=record_evidence,
                )
        source, cfg = target
        engine = str(cfg.get("engine") or "")
        virtual_allowed_tables = (
            set(virtual_publication.get("table_allowlist") or [])
            if virtual_publication else None
        )
        effective_max_rows = config.NL2SQL_MAX_ROWS
        if virtual_publication:
            effective_max_rows = min(
                config.NL2SQL_MAX_ROWS,
                int((virtual_publication.get("limits") or {}).get("max_rows")
                    or config.NL2SQL_MAX_ROWS),
            )
        # semantic 发布源的列注释就是语义契约（源表头 + 单位），必须进提示；
        # 其它源仍按 NL2SQL_COLUMN_DESC 开关的既有口径。
        semantic_store = bool(cfg.get("semantic_store"))
        # ── N1-1 已验证查询快路径 ───────────────────────────────────────────
        # 命中 KB 级带参模板 ⇒ 渲染后走**同一条** guard → 治理 → 执行链，不调 LLM。
        # 开关关 / 演化基准流量 / 未命中 / stale 都直接落到下面的正常链路；
        # 关档时连仓储都不读（响应/观测与引入前逐字节相同）。
        if config.NL2SQL_VERIFIED_QUERY and not evolution_run_id:
            (_vq_row, _vq_values, _vq_sql, _vq_score, _vq_reason,
             ) = await match_verified_query(
                tenant_id, kb_id, ds_id, q, engine=engine,
                floor=float(config.NL2SQL_VERIFIED_MATCH_FLOOR))
            verified_stale_code = _vq_reason if _vq_row is None else ""
            _vq_scene = observe.build_scene(
                multiturn=config.NL2SQL_MULTITURN, anchor=ent,
                evolution_run=evolution_run_id, verified_stale=verified_stale_code,
                value_alias_rewrite=alias_rewrites or None,
                recorder=recorder,
                concept_fields=len(concept_fields),
                concept_columns=n_concept_cols,
                mapping_slots=mapping_slots,
                schema_retrieval=schema_retrieval_scene,
                verified=({"id": _vq_row["id"], "name": _vq_row["name"],
                           "score": _vq_score,
                           "params": sorted(_vq_values or {})}
                          if _vq_row is not None else None))
            if _vq_row is not None:
                _vq_tables = verified.template_tables(_vq_sql, engine) or set()
                _vq_allowed = (
                    virtual_allowed_tables
                    if virtual_allowed_tables is not None else _vq_tables
                )
                _vq_guarded = scope.guard(
                    _vq_sql, engine=engine,
                    max_rows=effective_max_rows, allowed_tables=_vq_allowed)
                if not _vq_guarded.ok:
                    return fail(
                        tenant_id, user_id, username, ip, q, ds_id,
                        "rejected_unsafe_sql", _vq_guarded.reason,
                        rejected_sql=_vq_guarded.sql,
                        rejection_kind=_vq_guarded.kind or "guard",
                        audit_extra={"verified_query_id": _vq_row["id"]},
                        scene=_vq_scene, kb_id=kb_id, entity_name=ent,
                        record_evidence=record_evidence)
                if virtual_publication:
                    _vq_contract_ok, _vq_contract_reason = (
                        VirtualSemanticPublicationService.validate_query_contract(
                            _vq_guarded.sql, engine=engine,
                            publication=virtual_publication))
                    if not _vq_contract_ok:
                        return fail(
                            tenant_id, user_id, username, ip, q, ds_id,
                            "virtual_join_not_allowed", _vq_contract_reason,
                            rejected_sql=_vq_guarded.sql,
                            audit_extra={"verified_query_id": _vq_row["id"]},
                            scene=_vq_scene, kb_id=kb_id, entity_name=ent,
                            record_evidence=record_evidence)
                _vq_exec_sql = _vq_guarded.sql
                if gov_active:
                    from ..governance.sql_rewrite import apply_governance
                    _vq_gov = scope.rewrite(_vq_guarded.sql, engine=engine)
                    if not _vq_gov.ok:
                        return fail(
                            tenant_id, user_id, username, ip, q, ds_id,
                            "rejected_sensitive", _vq_gov.reason,
                            rejected_sql=_vq_guarded.sql,
                            rejection_kind=_vq_gov.kind or "deny",
                            audit_extra={"verified_query_id": _vq_row["id"]},
                            scene=_vq_scene, kb_id=kb_id, entity_name=ent,
                            record_evidence=record_evidence)
                    _vq_exec_sql = _vq_gov.sql
                    if not synthetic:
                        await _record_governance_audit(
                            tenant_id, kb_id, ds_id, user_id, _vq_gov.decisions,
                            _vq_guarded.sql)
                _vq_started = time.monotonic()
                try:
                    _vq_result = await run_readonly(source, cfg, _vq_exec_sql)
                except Exception as exc:  # noqa: BLE001 —— 与正常链路同口径归类
                    _vq_info = classify_exec_error(exc)
                    logger.warning(
                        "NL→SQL verified 执行失败: ds=%s engine=%s category=%s err=%s",
                        ds_id, engine, _vq_info.category, exc)
                    return fail(
                        tenant_id, user_id, username, ip, q, ds_id,
                        (_virtual_exec_reason(exc) if virtual_publication
                         else "exec_failed"),
                        (str(exc) if isinstance(exc, QueryConcurrencyExceeded)
                         else _vq_info.safe_message),
                        sql=_vq_exec_sql,
                        audit_extra={
                            "verified_query_id": _vq_row["id"],
                            "exec_error_category": _vq_info.category,
                            "exec_error_detail": _vq_info.detail,
                        },
                        scene={**_vq_scene,
                               "exec_error": {"category": _vq_info.category,
                                              "detail": _vq_info.detail}},
                        kb_id=kb_id, entity_name=ent,
                        record_evidence=record_evidence)
                _vq_elapsed_ms = int((time.monotonic() - _vq_started) * 1000)
                if record_evidence:
                    if not synthetic:
                        self._audit(tenant_id, user_id, username, ip, ds_id, q,
                                    _vq_exec_sql, _vq_result["row_count"],
                                    _vq_elapsed_ms,
                                    extra={"verified_query_id": _vq_row["id"]})
                    self._observe(
                        tenant_id=tenant_id, kb_id=kb_id, data_source_id=ds_id,
                        question=q, outcome="success", entity_name=ent,
                        sql=_vq_exec_sql, row_count=_vq_result["row_count"],
                        elapsed_ms=_vq_elapsed_ms,
                        total_ms=int((time.monotonic() - started_total) * 1000),
                        scene=_vq_scene)
                logger.info(
                    "NL→SQL verified 命中: ds=%s vq=%s rows=%d elapsed_ms=%d",
                    ds_id, _vq_row["id"], _vq_result["row_count"], _vq_elapsed_ms)
                managed_meta = await _managed_result_meta(
                    tenant_id, kb_id, source_object_id)
                return {
                    "ok": True,
                    "not_answerable": False,
                    "data_source_id": ds_id,
                    "source_name": ds_names.get(ds_id, ""),
                    "entity_name": ent,
                    "sql": _vq_exec_sql,
                    "columns": _vq_result["columns"],
                    "rows": [[_jsonable(v) for v in row]
                             for row in _vq_result["rows"]],
                    "row_count": _vq_result["row_count"],
                    "truncated": _vq_guarded.limit_applied,
                    "source": "verified",
                    "verified_query_id": _vq_row["id"],
                    "verified_query_name": _vq_row["name"],
                    **managed_meta,
                }
        # A1b：执行前 schema 级校验用的表→列索引。优先用编译行（缓存命中零会话）；
        # 行缺失时用本次已加载的锚点/1 跳/预览拼一份（缺表会让校验 fail-open）。
        precompile_schema: dict[str, set[str]] = {}
        if config.NL2SQL_PRECOMPILE_CHECK:
            _pc_row = await schema_read.load_compiled_row(tenant_id, kb_id, ds_id)
            if _pc_row:
                precompile_schema = build_schema_map(_pc_row.get("entity_types") or [])
        # 行缺失（并发重生成/行被删）时留空 map ⇒ check_precompile fail-open；
        # 不再用锚点/预览拼兜底（预览列的 shape 在关闭 DETAILS 时是字符串，
        # 拼接分支既是死代码、又会在竞态下抛 AttributeError —— 复审 Minor #7）。
        # P2-4b 采样行：只对预览表、只 SELECT 指定列；失败 fail-open。
        if config.NL2SQL_SAMPLE_ROWS and schema_preview and not gov_active:
            preview_stats.update(await self._attach_sample_rows(
                source, cfg, engine, schema_preview))
        today_text = _today_for_relative_question(q_retrieval)
        # 排名列提示（2026-10-29）：只在问题真说 rank 时加规则 4l，避免给普通排序题加列。
        q_fold = str(q_retrieval or "").casefold()
        rank_hint = bool(config.NL2SQL_RANK_HINT and "rank" in q_fold)
        # 「平均每 Y 有多少 X」（2026-10-29）：先按 Y 分组 COUNT，再对计数求 AVG。
        per_group_avg = bool(
            config.NL2SQL_PER_GROUP_AVG_HINT
            and ("average number of" in q_fold or "on average how many" in q_fold))
        # 输出列精确性（2026-10-29）：点名字段只投影那些列；未点名字段只投影标识列。
        exact_fields = bool(config.NL2SQL_PROJECTION_EXACT_FIELDS)
        # 预览列明细（2026-10-30）：列带 type/description，提示词同步换 4j 明细版。
        preview_details = bool(config.NL2SQL_PREVIEW_DETAILS)
        # 多 join 题的 CTE 提示（2026-10-30）：sqlserver 不给（WITH 被 guard 拒）。
        cte_hint = _want_cte_hint(join_plan.joins, engine)
        # 除法分母 NULLIF（2026-10-30）：避免 PG division by zero。
        nullif_hint = bool(config.NL2SQL_NULLIF_HINT)
        # 单属性问句只投影一列（2026-10-30）：窄触发，多字段问句不提示。
        single_column = _want_single_column(q_retrieval)
        # 日期 cast（2026-10-30）：只在问句含明确日历日期时提示。
        date_cast = _want_date_cast(q_retrieval)
        # 最高级单行（2026-10-30）：只在「哪一个最高/最老」类问句时提示。
        superlative_limit = _want_single_row(q_retrieval)
        # 显式 NULL 排序（2026-10-30）：有排序意图时提示 NULLS LAST/FIRST。
        null_order = _want_null_order(q_retrieval)
        # S1 格式预测（2026-10-30）：生成前一次调用，只预测应返回的列；失败退空。
        answer_format: list[str] = []
        if config.NL2SQL_FORMAT_PREDICT:
            try:
                answer_format = await predict_format(
                    q_retrieval, engine=engine, table_name=source_object_id or ent,
                    columns=_prompt_columns(columns, include_desc=semantic_store), joins=join_plan.joins,
                    hints=hint_texts or None, tenant_id=tenant_id,
                    kb_id=kb_id, user_id=user_id or "", trace_id=trace_id)
            except Exception as exc:  # noqa: BLE001 —— 预测是增能，失败不影响生成
                logger.warning("格式预测失败（跳过）: %s", exc)
        format_stats = {"cols": len(answer_format)}
        # hint 忠实度（2026-10-29）：只在真有 hints 时加规则 4o。
        hint_exactness = bool(config.NL2SQL_HINT_EXACTNESS and hint_texts)
        # 百分比分母（2026-10-29）：只在问「percentage of / proportion of」时加规则 4p。
        percentage_base = bool(
            config.NL2SQL_PERCENTAGE_BASE_HINT
            and ("percentage of" in q_fold or "proportion of" in q_fold))
        # P2-1 planner：生成前一次分析（不写 SQL）；失败退空，payload 与无 plan 时相同。
        plan_text = ""
        plan_stats = {"chars": 0}
        if config.NL2SQL_PLANNER and (
                not config.NL2SQL_PLANNER_SELECTIVE or join_plan.joins):
            plan_text = await plan_sql(
                q_retrieval, table_name=source_object_id or ent, columns=_prompt_columns(columns, include_desc=semantic_store),
                joins=join_plan.joins, related_tables=join_plan.related_tables,
                constraints=constraints, hints=hint_texts or None, today=today_text,
                tenant_id=tenant_id, kb_id=kb_id, user_id=user_id or "",
                trace_id=trace_id)
            plan_stats = {"chars": len(plan_text)}
        # 值同义词（P1，2026-11-04）：**只在真要生成 SQL 时**按问句词面命中 KB 级
        # `ontology_synonyms`，只挑相关的组（`extra_value_aliases` 同 term 覆盖库值、
        # 不写库）。开关关 / 零命中 ⇒ `[]` ⇒ 下游传 `None`，payload 与引入前逐字节
        # 相同；读库失败在 `value_aliases` 内部 fail-open 成空（增能项，不拖垮提问）。
        # ⚠️ 这里刻意用**原问句** `q`（不是 `q_retrieval`）：别名注入的意义就是把
        # 「问题里的 variant → canonical」告诉模型；改写后再匹配只会得到自己映射
        # 自己的空转条目（`term == canonical` 已被 `rewrite_question` 跳过）。
        aliases = (await value_aliases.resolve_for_question(
            tenant_id, kb_id, q, extra=extra_value_aliases)
            if config.NL2SQL_VALUE_ALIASES_ENABLED else [])

        # ⚠️ 必须包 wait_for：LLM 那次调用**自身没有上界**（Task 6 的实现者发现
        # `NL2SQL_LLM_TIMEOUT` 定义完没人消费）。不包的话，上游卡住 = 这个请求永远挂着，
        # 而 spec §六 要的是有界。多轮档同理，用**另一份**更宽的总预算
        # （`NL2SQL_MULTITURN_TIMEOUT`：整个循环最多 3 次往返都包在这一个 wait_for 里）。
        #
        # B（锚错兜底）：整段包进 attempt 循环（最多 1 + `_RETRY_MAX` 次）。重试的唯一
        # 触发 = **执行期**白名单错误（`is_fixable_exec_error`）且还在首发；其余一切
        # （生成坏 / not_answerable / guard 拒 / 白名单外执行错）都维持「一次即终局」。
        llm_extra: dict | None = None
        retry_note: str | None = None
        retried, first_error = False, None
        # 投影契约（A1）：每题最多修复一次；第二次仍违规就按现状返回。
        projection_retried, projection_code = False, ""
        # A1b：执行前 schema 校验，每题最多重写一次；独立预算。
        precompile_retried, precompile_code = False, ""
        precompile_fallback: dict | None = None
        precompile_fallback_meta: dict | None = None
        precompile_fallback_payload = ""
        # 投影重写失败时的兜底：第一次生成的 SQL 虽然违反投影契约，但通常是**可执行**的
        # ——重写那一轮回 not_answerable / 生成崩了时，不能把已有答案丢掉（A1 审查 #4）。
        # 空结果修复（P0-2）：独立预算，最多一次；不占 B/投影的额度。
        empty_retried, empty_retries = False, 0
        unit_retried, unit_retries = False, 0
        # 空结果重写失败时回退到**原始空结果**（合法空答案不能被改坏）。
        empty_fallback: dict | None = None
        projection_fallback: dict | None = None
        projection_fallback_meta: dict | None = None
        projection_fallback_payload = ""
        projection_fallback_code = ""
        # B 重试预算**独立计数**（A1 审查 #4）：投影重写不应吃掉执行失败的那次重试。
        b_retries = 0
        # LLM 生成失败重试（2026-10-30）：与 B/投影/空结果预算独立，最多一次。
        llm_retries = 0
        # 生成后口径重写（日期谓词 + 复合口径，2026-12-09）：与 B/投影/空结果预算
        # 独立，合计最多一次。
        predicate_retried = False
        # payload 版本指纹（Task 4）：每次成功生成后从结果里取出（只送观测 scene）。
        # 循环外初始化：llm_failed 那一档拿不到当次指纹（生成没成），键不落。
        payload_version = ""
        # N1-5：语义条目 digest（只在开关开时算；关档不传 ⇒ payload 逐字节不变）。
        # 同一问句、同一结构下语义（role/unit/grain/values/description）变了 ⇒ 指纹变。
        semantic_digest = (semantics.columns_digest(_prompt_columns(columns, include_desc=semantic_store))
                           if config.NL2SQL_COLUMN_SEMANTICS else "")
        # A3 执行工具的每问统计（跨尝试共享，只进观测 scene；开关关时恒 0）。
        exec_stats = {"calls": 0, "rows": 0, "errors": 0}
        value_stats = {"calls": 0, "hits": 0}
        candidate_stats = {"count": 1, "choice": 1}
        max_attempts = (_RETRY_MAX + 1
                        + (1 if config.NL2SQL_PROJECTION_CONTRACT else 0)
                        + (1 if config.NL2SQL_PRECOMPILE_CHECK else 0)
                        + (1 if config.NL2SQL_EMPTY_REPAIR else 0)
                        + (1 if config.NL2SQL_LLM_RETRY else 0)
                        + (1 if config.NL2SQL_UNIT_TESTER else 0)
                        + (1 if (config.NL2SQL_DATE_GUARD
                                or config.NL2SQL_METRIC_SEMANTICS_GUARD) else 0))
        for attempt in range(max_attempts):
            value_stats = {"calls": 0, "hits": 0}
            if recorder is not None:
                # 每次生成前标一次尝试号（1-based）：B 重试的第二次记 attempt=2（设计 §4.2）。
                # 循环内 `continue` 会回到这里，attempt 已递增。
                recorder.set_attempt(attempt + 1)
            try:
                if config.NL2SQL_MULTITURN:
                    # 多轮档（P2-2）：开局给列清单（含样本）+ 锚点实体的口径约束 + 1 跳 join 图
                    # （E1，2026-10-07）——「模型不知道自己缺」型缺口（口径 / join 同族）按需取
                    # 兜不住，全部铺到眼前；2 跳及以上由路径注入给出（`NL2SQL_JOIN_PATHS` 默认开、
                    # min_hops=2，仅当真多跳路径存在时注入），工具兜底。ctx 的读料是**该源那一行
                    # 的原始四列** —— `_entity_columns` 的返回值是已经挑好的那一份（挑给了单次档
                    # 的 payload），而工具与 E1 注入要的是原料（`eligible_joins` / `filter_constraints`
                    # / `evidence_key` 这些判据住在工具里）。读的是同一行。
                    row = await self._compiled_row(tenant_id, kb_id, ds_id)
                    # 演化台 `tool_schema`（D3）：按 KB 的 tools 覆盖块调工具清单。
                    # 读口与 `_load_concepts` **同一个**（`schema_read.load_abstract_row`，
                    # 缓存命中零会话）；非 active / 无 tools → 两者都 None，请求不变。
                    tool_overrides, disabled_tools = _abstract_tool_overrides(
                        await schema_read.load_abstract_row(tenant_id, kb_id))
                    # A3 执行工具：白名单/治理/凭据与最终答案同源；开关关时**不构造**
                    # （`ctx.execute_sql=None` ⇒ 多轮档不注册工具，请求逐字节不变）。
                    lineage_edges = (
                        preloaded_lineage
                        if (preloaded_lineage is not None
                            and config.NL2SQL_JOIN_PATHS)
                        else (await _load_lineage_edges(tenant_id, kb_id, ds_id)
                              if config.NL2SQL_JOIN_PATHS else []))
                    exec_tool = None
                    if config.NL2SQL_EXEC_TOOL:
                        known_tables = {str(e.get("source_object_id") or "").strip()
                                        for e in (row["entity_types"] or [])
                                        if isinstance(e, dict)}
                        known_tables.discard("")
                        exec_tool = _build_exec_tool(
                            source=source, cfg=cfg, engine=engine,
                            allowed_tables=(
                                set(virtual_allowed_tables)
                                if virtual_allowed_tables is not None
                                else _exec_allowed_tables(
                                    # 物理名优先的回退只在 `exec_allowed_tables` 里实现一次。
                                    anchor_entity=ent, anchor_table=source_object_id,
                                    related_tables=join_plan.related_tables,
                                    known_tables=known_tables,
                                    lineage_edges=lineage_edges,
                                    join_edges=all_join_edges(
                                        row["relation_types"], row["entity_types"],
                                        forbidden_pairs=forbidden_pairs),
                                    max_hops=config.NL2SQL_JOIN_PATHS_MAX_HOPS)),
                            scope=scope, stats=exec_stats,
                            schema_map=precompile_schema)
                    generated = await asyncio.wait_for(
                        multiturn.generate_sql_multiturn(
                            q_retrieval,
                            ctx=multiturn.MultiturnContext(
                                anchor=ent, entity_types=row["entity_types"],
                                relation_types=row["relation_types"], evidence=row["evidence"],
                                constraints=row["constraints"], recorder=recorder,
                                # 目标提示：问题词面命中过的候选实体（`_pick` 之后本会被丢掉）。
                                # ⚠️ **只当提示、不作约束** —— 见 spec §4.1：
                                # 候选集可能很大，当约束会过度收窄。
                                # ⚠️⚠️ **必须转成物理表名**（2026-10-16 Task 4 实核）：
                                # 边池与 `search_paths` 的节点全是**物理表名**（`source_object_id`），
                                # 而候选给的是**实体名** —— 直接填实体名会让目标加成**永不命中**
                                # 且**静默无感**（不报错、只是白填）。
                                path_targets=_target_tables(candidates, row["entity_types"], ds_id),
                                # 血缘边：运行时来源 = 表（迁移 010，管理面写入）。
                                # ⚠️ 开关关时**一次库都不查**（保持「关档零开销」）。
                                lineage_edges=lineage_edges,
                                # 禁止同查：注入剔边 + 路径丢弃 + payload 提示都由 multiturn 内部消费。
                                forbidden_pairs=forbidden_pairs,
                                execute_sql=exec_tool),
                            # `columns` 传**同一份**（samples 已由 evidence 那步按需合并进去）：
                            # 列清单与口径 / join 图同为该源那一行的直传语义（见上方注释）。
                            engine=engine, table_name=source_object_id or ent, columns=_prompt_columns(columns, include_desc=semantic_store),
                            max_rounds=config.NL2SQL_MULTITURN_MAX_ROUNDS,
                            max_tool_calls_per_round=config.NL2SQL_MULTITURN_MAX_TOOL_CALLS_PER_ROUND,
                            tenant_id=tenant_id, kb_id=kb_id, user_id=user_id,
                            trace_id=trace_id,
                            retry_note=retry_note,
                            concept_fields=concept_fields or None,
                            projection_contract=config.NL2SQL_PROJECTION_CONTRACT,
                            hints=hint_texts or None,
                            # 值同义词（P1）：多轮首发同样按需注入（零命中/开关关 ⇒ None）。
                            value_aliases=aliases or None,
                            semantics_digest=semantic_digest,
                            plan_text=plan_text or None,
                            schema_preview=schema_preview or None,
                            preview_details=preview_details,
                            rank_hint=rank_hint,
                            per_group_avg=per_group_avg,
                            exact_fields=exact_fields,
                            hint_exactness=hint_exactness,
                            percentage_base=percentage_base,
                            cte_hint=cte_hint,
                            nullif_hint=nullif_hint,
                            single_column=single_column,
                            date_cast=date_cast,
                            superlative_limit=superlative_limit,
                            null_order=null_order,
                            cte_join_hint=cte_join_hint,
                            grain_hint=grain_hint,
                            left_join_hint=left_join_hint,
                            dimension_joins=dimension_joins or None,
                            cte_joins=cte_joins or None,
                            answer_format=answer_format or None,
                            few_shots=few_shots or None,
                            today=today_text,
                            table_coverage=coverage,
                            question_time=question_time_payload,
                            table_note=table_note,
                            cross_table=extra_entities or None,
                            cross_table_join_hint=cross_table_join_hint,
                            tool_overrides=tool_overrides or None,
                            disabled_tools=disabled_tools or None),
                        timeout=float(config.NL2SQL_MULTITURN_TIMEOUT),
                    )
                    # 多轮才有的两键进审计（`meta` 由 `generate_sql_multiturn` 回带）；
                    # 单次档 `llm_extra` 恒为 None ⇒ 审计 payload 一字不动。
                    meta = generated.get("meta") or {}
                    llm_extra = {"rounds": meta.get("rounds"), "tool_calls": meta.get("tool_calls")}
                else:
                    generated = await asyncio.wait_for(
                        generate_sql(
                            q_retrieval, engine=engine,
                            # ⚠️ 喂给模型的「表」是**物理表标识**，不是实体编码：① 的
                            # `Company` 是概念层的名字，真源上没有这张表。`source_object_id`
                            # 是限定名（`public.t_asset`）—— 只给表名修不掉
                            # 「表不在默认 schema」那一半。**null 回退实体名**：为兼容存量
                            # 编译 schema 行，回退后行为与修复前完全一致、不更坏。
                            # 实测 2026-09-30：四个源的编译 schema 已全部带满 `source_object_id`，
                            # 所以回退这一档现在只是保险 —— 它真被触发时值得看一眼是不是重生成漏了。
                            table_name=source_object_id or ent, columns=_prompt_columns(columns, include_desc=semantic_store),
                            # join 图（P0-2）：同源 1 跳、已校验可用；空时 payload 与单表版一致。
                            joins=join_plan.joins,
                            related_tables=join_plan.related_tables,
                            joins_truncated=join_plan.truncated,
                            constraints=constraints,
                            concept_fields=concept_fields or None,
                            # 值同义词（P1）：零命中 / 开关关 ⇒ None（payload 键不出现）。
                            value_aliases=aliases or None,
                            semantics_digest=semantic_digest,
                            projection_contract=config.NL2SQL_PROJECTION_CONTRACT,
                            hints=hint_texts or None, plan=plan_text or None,
                            schema_preview=schema_preview or None,
                            preview_details=preview_details,
                            rank_hint=rank_hint,
                            per_group_avg=per_group_avg,
                            exact_fields=exact_fields,
                            hint_exactness=hint_exactness,
                            percentage_base=percentage_base,
                            cte_hint=cte_hint,
                            nullif_hint=nullif_hint,
                            single_column=single_column,
                            date_cast=date_cast,
                            superlative_limit=superlative_limit,
                            null_order=null_order,
                            cte_join_hint=cte_join_hint,
                            grain_hint=grain_hint,
                            left_join_hint=left_join_hint,
                            dimension_joins=dimension_joins or None,
                            cte_joins=cte_joins or None,
                            answer_format=answer_format or None,
                            few_shots=few_shots or None,
                            forbidden_note=prompt_note(
                                forbidden_pairs,
                                {source_object_id}
                                | {str(t.get("table") or "")
                                   for t in (join_plan.related_tables or [])}),
                            tenant_id=tenant_id, kb_id=kb_id, user_id=user_id,
                            trace_id=trace_id,
                            retry_note=retry_note, today=today_text,
                            table_coverage=coverage,
                            question_time=question_time_payload,
                            table_note=table_note,
                            cross_table=extra_entities or None,
                        ),
                        timeout=float(config.NL2SQL_LLM_TIMEOUT),
                    )
            except Exception as exc:  # noqa: BLE001 —— **故意宽**，见下
                if empty_fallback is not None:
                    logger.warning("NL→SQL 空结果重写生成失败，回退原始空结果: kb=%s ds=%s err=%s",
                                   kb_id, ds_id, exc)
                    generated = empty_fallback["generated"]
                    exec_sql = empty_fallback["sql"]
                    result = empty_fallback["result"]
                    elapsed_ms = empty_fallback["elapsed_ms"]
                    payload_version = empty_fallback["payload_version"]
                    llm_extra = empty_fallback["llm_extra"]
                    empty_fallback = None
                    break
                # 模型这条路坏了就算这个源这次答不了，**不逃逸**：本层是 ③ 扇出里的
                # **一个子查询**，一个源的模型抖动不该把整个提问炸成泛化 500（spec §五 也要求
                # 本层不逃非 `JonexException`）；也不抛 `UpstreamServiceError`（那等于替 ③
                # 决定「整次提问失败」）。与「答不了」同形 → ③ 分得出「这个源没答上来」
                # 并且能继续问别的源。
                #
                # ⚠️ **故意宽**（不按异常类型挑）：坏答案那几档确实是 `RuntimeError`（空正文 /
                # 非 JSON / 被 `max_tokens` 截断），但 `generate_sql` 里还有 openai SDK 的
                # **传输层**错误 —— `APIConnectionError` / `APITimeoutError` 都不是
                # `RuntimeError`，llm-gateway 抖一下就会走到那条路上。这里要的是「这个源这次
                # 答不了」而不是让传输层错误逃成 500。**不静默**：有 warning、有原文。
                # （`asyncio.CancelledError` 是 `BaseException`，不受这里影响，照旧上抛。）
                logger.warning("NL→SQL 生成失败: kb=%s ds=%s err=%s", kb_id, ds_id, exc)
                if precompile_fallback is not None:
                    # schema 校验重写那轮崩了：回退到首发 SQL，继续走 guard/执行。
                    # A1b 是质量门，不能把「有答案」降级成 llm_failed。
                    logger.warning(
                        "NL→SQL schema 校验重写失败，回退首发 SQL: kb=%s ds=%s",
                        kb_id, ds_id)
                    generated = precompile_fallback
                    payload_version = precompile_fallback_payload
                    precompile_fallback = None
                    llm_extra = precompile_fallback_meta
                elif projection_fallback is not None:
                    # 投影重写那轮崩了：回退到第一次生成（它已过 guard/治理的**前置**面，
                    # 只是投影形状不理想）。不把「有答案」降级成 llm_failed。
                    logger.warning("NL→SQL 投影重写失败，回退首发 SQL: kb=%s ds=%s", kb_id, ds_id)
                    generated = projection_fallback
                    payload_version = projection_fallback_payload
                    projection_code = projection_fallback_code
                    projection_fallback = None
                    llm_extra = projection_fallback_meta
                else:
                    # LLM 生成失败重试（2026-10-30）：传输层抖动/偶发解析失败同参再试一次。
                    # 只重试一次；投影回退那一档已有可用 SQL，不在此重试。
                    if config.NL2SQL_LLM_RETRY and llm_retries < 1:
                        llm_retries += 1
                        logger.warning(
                            "NL→SQL 生成失败，同参重试一次: kb=%s ds=%s err=%s",
                            kb_id, ds_id, exc)
                        continue
                    # llm_failed 一律不带 meta：第二次生成没成、取不到**当次** meta；第一次的
                    # meta 属于已被执行失败作废的那次生成，挂到这里会误导归因（spec §3.2 审计表）。
                    return fail(tenant_id, user_id, username, ip, q, ds_id, "llm_failed",
                            f"{type(exc).__name__}: {str(exc)[:200]}",
                            audit_extra=_audit_extra(None, retried, first_error),
                            # 异常档**无 rounds**（设计 §4.2：取不到当次 meta）——
                            # 但 recorder 里的轨迹照带（观测相对审计的增值点）。
                            scene=observe.build_scene(
                                evolution_run=evolution_run_id, verified_stale=verified_stale_code,
                                value_alias_rewrite=alias_rewrites or None,
                                multiturn=config.NL2SQL_MULTITURN, hints_meta=hints_meta, anchor=ent,
                                recorder=recorder, retried=retried,
                                first_error=first_error or "",
                                concept_fields=len(concept_fields),
                                concept_columns=n_concept_cols,
                                mapping_slots=mapping_slots,
                                precompile_violation=precompile_code,
                                precompile_retried=precompile_retried,
                                exec_stats=exec_stats, empty_retried=empty_retried, value_stats=value_stats,
                                plan_stats=plan_stats, preview_stats=preview_stats,
                                format_stats=format_stats,
                                candidate_stats=candidate_stats,
                                schema_retrieval=schema_retrieval_scene),
                            kb_id=kb_id, entity_name=ent,
                            record_evidence=record_evidence)
            if hints_meta:
                llm_extra = {**(llm_extra or {}),
                             "hints_count": hints_meta["count"],
                             "hints_chars": hints_meta["chars"]}
            # payload 版本指纹（Task 4）：生成结果里的指纹**只进观测** —— pop 掉，
            # 确保它不会随 `generated` 的任何后续使用漏进 HTTP 响应（响应形状在下面
            # 显式构造，这里再摘一道；空 = 桩/旧路径没回带，scene 不落键）。
            payload_version = str(generated.pop("payload_version", "") or "")
            # S3 候选 + 成对选择（2026-10-30）：难例多生成一条单次档候选，再选择。
            # 只在首发、无重试反馈时触发；任何失败都保留 baseline（不新增失败出口）。
            candidate_stats = {"count": 1, "choice": 1}
            baseline_ok = (bool(generated.get("sql"))
                           and not generated.get("not_answerable"))
            if (config.NL2SQL_RESULT_VOTE and attempt == 0
                    and retry_note is None and empty_fallback is None
                    and projection_fallback is None
                    and (not baseline_ok or should_generate_candidate(
                        q, join_plan.joins, enabled=2,
                        narrow=config.NL2SQL_CANDIDATE_NARROW))):

                async def _vote_gen(note: str):
                    return await asyncio.wait_for(
                        generate_sql(
                            q, engine=engine, table_name=source_object_id or ent,
                            columns=_prompt_columns(columns, include_desc=semantic_store),
                            joins=join_plan.joins,
                            related_tables=join_plan.related_tables,
                            joins_truncated=join_plan.truncated,
                            constraints=constraints,
                            concept_fields=concept_fields or None,
                            projection_contract=config.NL2SQL_PROJECTION_CONTRACT,
                            hints=hint_texts or None, plan=plan_text or None,
                            schema_preview=schema_preview or None,
                            preview_details=preview_details,
                            rank_hint=rank_hint, per_group_avg=per_group_avg,
                            exact_fields=exact_fields, hint_exactness=hint_exactness,
                            percentage_base=percentage_base, cte_hint=cte_hint,
                            nullif_hint=nullif_hint, single_column=single_column,
                            date_cast=date_cast, superlative_limit=superlative_limit,
                            null_order=null_order,
                            cte_join_hint=cte_join_hint,
                            grain_hint=grain_hint,
                            left_join_hint=left_join_hint,
                            dimension_joins=dimension_joins or None,
                            cte_joins=cte_joins or None,
                            answer_format=answer_format or None,
                            few_shots=few_shots or None,
                            forbidden_note=prompt_note(
                                forbidden_pairs,
                                {source_object_id}
                                | {str(t.get("table") or "")
                                   for t in (join_plan.related_tables or [])}),
                            tenant_id=tenant_id, kb_id=kb_id, user_id=user_id,
                            trace_id=trace_id,
                            retry_note=note, today=today_text,
                            table_coverage=coverage,
                            question_time=question_time_payload,
                            table_note=table_note,
                            cross_table=extra_entities or None,
                            cross_table_join_hint=cross_table_join_hint),
                        timeout=float(config.NL2SQL_LLM_TIMEOUT),
                    )

                alts = []
                for _i in range(1, max(2, int(config.NL2SQL_VOTE_CANDIDATES))):
                    try:
                        alt = await _vote_gen(
                            "Write an independent alternative SQL for the same "
                            "question. Use a different structure from the previous "
                            "answers (for example a CTE, a subquery, or a different "
                            "join order).")
                    except Exception as exc:  # noqa: BLE001 —— 候选是增能
                        logger.warning("投票候选生成失败（跳过）: %s", exc)
                        break
                    if alt and alt.get("sql") and not alt.get("not_answerable"):
                        alts.append(alt)
                if alts:
                    cands = [generated] + alts
                    known = {str(e.get("source_object_id") or "").strip()
                             for e in ((row["entity_types"]
                                        if config.NL2SQL_MULTITURN else []) or [])
                             if isinstance(e, dict)}
                    known.discard("")
                    path_t = {str(t).strip()
                              for t in ((generated.get("meta") or {}).get("path_tables") or ())}
                    path_t.discard("")
                    vote_allowed = (_anchor_tables(source_object_id, ent)
                                    | {str(t.get("table") or "")
                                       for t in (join_plan.related_tables or [])}
                                    | (path_t & known)
                                    | preview_tables)
                    vote_stats = {"calls": 0, "rows": 0, "errors": 0}
                    executor = _build_exec_tool(
                        source=source, cfg=cfg, engine=engine,
                        allowed_tables=vote_allowed,
                        forbidden_pairs=forbidden_pairs,
                        gov=gov, gov_active=gov_active, stats=vote_stats,
                        max_rows=max(1, min(2000,
                                            int(config.NL2SQL_MAX_ROWS or 200))))
                    outcomes = []
                    ok_count = 0
                    for cand in cands:
                        res = await executor(cand.get("sql") or "")
                        if "rows" in res:
                            ok_count += 1
                            outcomes.append(res.get("rows"))
                        else:
                            outcomes.append(None)
                    idx = vote_index(outcomes)
                    candidate_stats = {"count": len(cands), "choice": idx + 1,
                                       "vote": idx + 1, "vote_ok": ok_count}
                    if (idx != 0 or not baseline_ok) and cands[idx].get("sql"):
                        chosen = cands[idx]
                        generated = {"sql": chosen["sql"]}
                        payload_version = str(chosen.pop("payload_version", "") or "")
                        llm_extra = None
            baseline_ok = bool(generated.get("sql")) and not generated.get("not_answerable")
            if (not config.NL2SQL_RESULT_VOTE
                    and config.NL2SQL_CANDIDATES >= 2 and attempt == 0
                    and retry_note is None and empty_fallback is None
                    and projection_fallback is None
                    and (not baseline_ok or should_generate_candidate(
                        q_retrieval, join_plan.joins, enabled=config.NL2SQL_CANDIDATES,
                        narrow=config.NL2SQL_CANDIDATE_NARROW))):
                alt_note = (
                    "Write an independent alternative SQL for the same question. "
                    "Use a different structure from your first answer (for example "
                    "a CTE or a subquery); do not repeat the same query.")
                try:
                    alt = await asyncio.wait_for(
                        generate_sql(
                            q_retrieval, engine=engine, table_name=source_object_id or ent,
                            columns=_prompt_columns(columns, include_desc=semantic_store),
                            joins=join_plan.joins,
                            related_tables=join_plan.related_tables,
                            joins_truncated=join_plan.truncated,
                            constraints=constraints,
                            concept_fields=concept_fields or None,
                            # 值同义词（P1）：零命中 / 开关关 ⇒ None（payload 键不出现）。
                            value_aliases=aliases or None,
                            semantics_digest=semantic_digest,
                            projection_contract=config.NL2SQL_PROJECTION_CONTRACT,
                            hints=hint_texts or None, plan=plan_text or None,
                            schema_preview=schema_preview or None,
                            preview_details=preview_details,
                            rank_hint=rank_hint, per_group_avg=per_group_avg,
                            exact_fields=exact_fields, hint_exactness=hint_exactness,
                            percentage_base=percentage_base, cte_hint=cte_hint,
                            nullif_hint=nullif_hint, single_column=single_column,
                            date_cast=date_cast, superlative_limit=superlative_limit,
                            null_order=null_order,
                            cte_join_hint=cte_join_hint,
                            grain_hint=grain_hint,
                            left_join_hint=left_join_hint,
                            dimension_joins=dimension_joins or None,
                            cte_joins=cte_joins or None,
                            answer_format=answer_format or None,
                            few_shots=few_shots or None,
                            forbidden_note=prompt_note(
                                forbidden_pairs,
                                {source_object_id}
                                | {str(t.get("table") or "")
                                   for t in (join_plan.related_tables or [])}),
                            tenant_id=tenant_id, kb_id=kb_id, user_id=user_id,
                            trace_id=trace_id,
                            retry_note=alt_note, today=today_text,
                            table_coverage=coverage,
                            question_time=question_time_payload,
                            table_note=table_note,
                            cross_table=extra_entities or None),
                        timeout=float(config.NL2SQL_LLM_TIMEOUT),
                    )
                except Exception as exc:  # noqa: BLE001 —— 候选是增能，失败保 baseline
                    logger.warning("第二候选生成失败（保留 baseline）: %s", exc)
                    alt = None
                if alt and alt.get("sql") and not alt.get("not_answerable"):
                    candidate_stats["count"] = 2
                    if not baseline_ok:
                        candidate_stats["choice"] = 2
                        generated = {"sql": alt["sql"]}
                        payload_version = str(alt.pop("payload_version", "") or "")
                        llm_extra = None
                    else:
                        picked = await select_candidate(
                            q_retrieval, [{"sql": generated["sql"]}, {"sql": alt["sql"]}],
                            tenant_id=tenant_id, kb_id=kb_id, user_id=user_id or "",
                            trace_id=trace_id)
                        candidate_stats["choice"] = int(picked.get("index", 0)) + 1
                        if candidate_stats["choice"] == 2:
                            generated = {"sql": alt["sql"]}
                            payload_version = str(alt.pop("payload_version", "") or "")
                            llm_extra = None
            if generated.get("not_answerable") and projection_fallback is not None:
                logger.info("NL→SQL 投影重写回 not_answerable，回退首发 SQL: kb=%s ds=%s",
                            kb_id, ds_id)
                generated = projection_fallback
                payload_version = projection_fallback_payload
                projection_code = projection_fallback_code
                projection_fallback = None
                llm_extra = projection_fallback_meta
            if generated.get("not_answerable") and precompile_fallback is not None:
                logger.info(
                    "NL→SQL schema 校验重写回 not_answerable，回退首发 SQL: kb=%s ds=%s",
                    kb_id, ds_id)
                generated = precompile_fallback
                payload_version = precompile_fallback_payload
                precompile_fallback = None
                llm_extra = precompile_fallback_meta
            if generated.get("not_answerable"):
                return fail(tenant_id, user_id, username, ip, q, ds_id, "not_answerable",
                            generated.get("reason") or "用该实体的列答不了",
                            audit_extra=_audit_extra(llm_extra, retried, first_error),
                            scene=observe.build_scene(
                                evolution_run=evolution_run_id, verified_stale=verified_stale_code,
                                value_alias_rewrite=alias_rewrites or None,
                                multiturn=config.NL2SQL_MULTITURN, hints_meta=hints_meta, anchor=ent,
                                recorder=recorder, retried=retried,
                                first_error=first_error or "",
                                rounds=(llm_extra or {}).get("rounds"),
                                concept_fields=len(concept_fields),
                                concept_columns=n_concept_cols,
                                mapping_slots=mapping_slots,
                                payload_version=payload_version,
                                projection_violation=projection_code,
                                projection_retried=projection_retried,
                                precompile_violation=precompile_code,
                                precompile_retried=precompile_retried,
                                exec_stats=exec_stats, empty_retried=empty_retried, value_stats=value_stats,
                                plan_stats=plan_stats, preview_stats=preview_stats,
                                format_stats=format_stats,
                                candidate_stats=candidate_stats,
                                schema_retrieval=schema_retrieval_scene),
                            kb_id=kb_id, entity_name=ent,
                            record_evidence=record_evidence)

            # 给 guard 一份「这次允许碰哪些表」的清单：锚点（有物理表名就只用物理表名，
            # 缺失才回退实体名）+ 这次实际注入给模型的
            # 那几张 join 表（1 跳），**再加多跳路径上的表**。
            # ⚠️ **路径表必须再与编译 schema 求交**（Task 6C，2026-10-16）：血缘边现在来自
            # **表**（服务层写入时已回校编译 schema），但表行可能在 schema 重生成后**过期**
            # （或将来由 file / 平台摄取写入），直接并进去等于让陈旧/旁路来源**任意扩宽安全闸**。
            # 取交后，白名单仍只含**平台认识的表**；不在 schema 里的表 ② 本来也没有列信息、
            # 写不出可执行的 SQL，排掉它不损失能力。
            #
            # ⚠️ `row`（编译 schema 那一行）**只在多轮分支赋值**（单次档不拉它、不读
            # `entity_types`）—— 而 `path_tables` 也**只在多轮档才有**（单次档 `generate_sql`
            # 不产 `meta`）⇒ 单次档下这一项恒空、`row` 恒不被碰（条件表达式短路，不会
            # NameError）。brief 的原文在单次档会 `row` 未定义直接炸，此处是必要修正。
            known_tables = {str(e.get("source_object_id") or "").strip()
                            for e in ((row["entity_types"] if config.NL2SQL_MULTITURN else []) or [])
                            if isinstance(e, dict)}
            known_tables.discard("")
            path_tables = {str(t).strip()
                           for t in ((generated.get("meta") or {}).get("path_tables") or ())}
            path_tables.discard("")
            allowed_tables = (_anchor_tables(source_object_id, ent)
                              | {t["table"] for t in (join_plan.related_tables or [])}
                              | (path_tables & known_tables)
                              | preview_tables)
            # 虚拟发布源的白名单只认发布契约；编译 Schema 再旧、Join 规划再宽，
            # 都不能把未发布表带进 SQL。
            if virtual_allowed_tables is not None:
                allowed_tables = set(virtual_allowed_tables)
            # 先做方言函数名归一（SQLite 的 logical_and → Postgres bool_and），
            # 再进安全闸：安全闸只管读写边界，不负责跨方言函数名。
            generated_sql = normalize_dialect_sql(generated["sql"], engine)
            value_stats = {"calls": 0, "hits": 0}
            if config.NL2SQL_VALUE_LOOKUP:
                candidate_sql, value_stats = await self._ground_values(
                    generated_sql, source=source, cfg=cfg, engine=engine,
                    allowed_tables=allowed_tables)
                if candidate_sql != generated_sql:
                    # 确定性改写也可能让 SQL 变形；先过一次安全闸，不通过就用原文。
                    probe = scope.guard(
                        candidate_sql, engine=engine,
                        max_rows=effective_max_rows,
                        allowed_tables=allowed_tables)
                    if probe.ok:
                        generated_sql = candidate_sql
            # 管理发布表名有 `_0` 后缀；模型偶尔把编译实体名当表名写，
            # 只在补后缀后恰好命中白名单时做确定性替换（不猜表、不扩白名单）。
            generated_sql = patch_table_suffix(
                generated_sql, allowed_tables, engine=engine)
            guarded = scope.guard(generated_sql, engine=engine,
                                  max_rows=effective_max_rows,
                                  allowed_tables=allowed_tables,
                                  offset=offset)
            if not guarded.ok:
                if empty_fallback is not None:
                    logger.warning("NL→SQL 空结果重写被安全闸拒绝，回退原始空结果: kb=%s ds=%s",
                                   kb_id, ds_id)
                    generated = empty_fallback["generated"]
                    exec_sql = empty_fallback["sql"]
                    result = empty_fallback["result"]
                    elapsed_ms = empty_fallback["elapsed_ms"]
                    payload_version = empty_fallback["payload_version"]
                    llm_extra = empty_fallback["llm_extra"]
                    empty_fallback = None
                    break
                # ⚠️ 这是本特性里**安全权重最高**的事件（模型试图对生产库写一条 DELETE 被拦下），
                # 而「拦下」本身不是留痕：审计是出网的 fire-and-forget（单测里被换掉、生产里
                # 平台侧没起来也会丢），所以**本地日志与审计两条都要有**，一条兜另一条。
                # 少了这里，服务端既不知道拦过什么、也不知道拦过几次 —— 「某个源上模型正在
                # 反复尝试写操作」这种信号只有这两条路看得见。
                logger.warning("NL→SQL 生成结果被安全闸拒绝: kb=%s ds=%s engine=%s reason=%s sql=%s",
                               kb_id, ds_id, engine, guarded.reason, guarded.sql[:500])
                rejection_kind = guarded.kind or "guard"
                return fail(tenant_id, user_id, username, ip, q, ds_id,
                            "rejected_unsafe_sql", guarded.reason,
                            rejected_sql=guarded.sql,
                            rejection_kind=rejection_kind,
                            audit_extra=_audit_extra(llm_extra, retried, first_error),
                            scene=observe.build_scene(
                                evolution_run=evolution_run_id, verified_stale=verified_stale_code,
                                value_alias_rewrite=alias_rewrites or None,
                                multiturn=config.NL2SQL_MULTITURN, hints_meta=hints_meta, anchor=ent,
                                recorder=recorder, retried=retried,
                                first_error=first_error or "",
                                rounds=(llm_extra or {}).get("rounds"),
                                guard_reason=guarded.reason,
                                rejection_kind=rejection_kind,
                                concept_fields=len(concept_fields),
                                concept_columns=n_concept_cols,
                                mapping_slots=mapping_slots,
                                payload_version=payload_version,
                                projection_violation=projection_code,
                                projection_retried=projection_retried,
                                precompile_violation=precompile_code,
                                precompile_retried=precompile_retried,
                                exec_stats=exec_stats, empty_retried=empty_retried, value_stats=value_stats,
                                plan_stats=plan_stats, preview_stats=preview_stats,
                                format_stats=format_stats,
                                candidate_stats=candidate_stats,
                                schema_retrieval=schema_retrieval_scene),
                            kb_id=kb_id, entity_name=ent,
                            record_evidence=record_evidence)

            if virtual_publication:
                _contract_ok, _contract_reason = (
                    VirtualSemanticPublicationService.validate_query_contract(
                        guarded.sql, engine=engine,
                        publication=virtual_publication))
                if not _contract_ok:
                    return fail(
                        tenant_id, user_id, username, ip, q, ds_id,
                        "virtual_join_not_allowed", _contract_reason,
                        rejected_sql=guarded.sql,
                        audit_extra=_audit_extra(llm_extra, retried, first_error),
                        scene=observe.build_scene(
                            evolution_run=evolution_run_id,
                            verified_stale=verified_stale_code,
                            value_alias_rewrite=alias_rewrites or None,
                            multiturn=config.NL2SQL_MULTITURN,
                            hints_meta=hints_meta, anchor=ent,
                            recorder=recorder, retried=retried,
                            first_error=first_error or "",
                            guard_reason=_contract_reason,
                            rejection_kind="virtual_publication",
                            concept_fields=len(concept_fields),
                            concept_columns=n_concept_cols,
                            mapping_slots=mapping_slots,
                            payload_version=payload_version,
                            projection_violation=projection_code,
                            projection_retried=projection_retried,
                            precompile_violation=precompile_code,
                            precompile_retried=precompile_retried,
                            exec_stats=exec_stats,
                            empty_retried=empty_retried,
                            value_stats=value_stats,
                            plan_stats=plan_stats,
                            preview_stats=preview_stats,
                            format_stats=format_stats,
                            candidate_stats=candidate_stats,
                            schema_retrieval=schema_retrieval_scene),
                        kb_id=kb_id, entity_name=ent,
                        record_evidence=record_evidence)

            # A1b：执行前可构建性校验（列/别名）。只在 guard 通过后做；违规回一次
            # retry_note 再生成。它**不是安全闸**：解析失败/缺表一律 fail-open。
            if config.NL2SQL_PRECOMPILE_CHECK:
                _pc_v = check_precompile(
                    guarded.sql, engine=engine, schema_map=precompile_schema)
                if _pc_v is not None and precompile_retried:
                    # 第二次仍违规（Review Focus #5）：回退首发 SQL，不让第二条坏 SQL
                    # 覆盖它。两条都坏时，至少执行模型看过提示前的那条。
                    _pc_second_sql = generated_sql
                    if precompile_fallback is not None:
                        generated = precompile_fallback
                        payload_version = precompile_fallback_payload
                        llm_extra = precompile_fallback_meta
                        precompile_fallback = None
                        generated_sql = normalize_dialect_sql(generated["sql"], engine)
                        guarded = scope.guard(
                            generated_sql, engine=engine,
                            max_rows=effective_max_rows,
                            allowed_tables=allowed_tables)
                        if not guarded.ok:
                            # 首发 SQL 反而不安全（理论不可达：它此前已过 guard）：
                            # 退回第二条，别把安全闸的拒绝变成新出口。
                            generated = {"sql": _pc_second_sql}
                            generated_sql = _pc_second_sql
                            guarded = scope.guard(
                                generated_sql, engine=engine,
                                max_rows=effective_max_rows,
                                allowed_tables=allowed_tables)
                    precompile_code = _pc_v.code
                elif _pc_v is not None:
                    precompile_code = _pc_v.code
                    precompile_retried = True
                    precompile_fallback = dict(generated)
                    precompile_fallback_meta = llm_extra
                    precompile_fallback_payload = payload_version
                    retry_note = format_precompile_note(_pc_v, precompile_schema)
                    logger.info(
                        "NL→SQL schema 校验违规，重写一次: kb=%s ds=%s code=%s detail=%s",
                        kb_id, ds_id, _pc_v.code, _pc_v.detail)
                    continue
                else:
                    # 新 SQL 通过：上一轮的兜底不再相关（它只服务「这一轮生成失败」）。
                    precompile_fallback = None

            # 投影契约（A1）：标量问句多列 / SELECT * → 一次重写（不自动删列）。
            # ⚠️ 放在 guard **之后**（设计 §2.1）：先确认这条 SQL 本身可执行，再谈投影形状；
            # 否则一条会被安全闸拒的 SQL 会先触发重写、把 `rejected_unsafe_sql` 变成别的出口。
            if config.NL2SQL_PROJECTION_CONTRACT and not projection_retried:
                violation = check_projection(generated_sql, q_retrieval)
                if violation is not None:
                    projection_code = violation.code
                    projection_retried = True
                    # 保存首发，给重写失败留退路（审查 #4）。
                    projection_fallback = dict(generated)
                    projection_fallback_meta = llm_extra
                    projection_fallback_payload = payload_version
                    projection_fallback_code = projection_code
                    retry_note = _build_projection_note(violation)
                    logger.info(
                        "NL→SQL 投影违规，重写一次: kb=%s ds=%s code=%s detail=%s",
                        kb_id, ds_id, violation.code, violation.detail)
                    continue

            exec_sql = guarded.sql
            # “最高+最低”若模型只写了单行（ORDER BY … LIMIT 1），确定性补成两行
            # UNION（题 17/35）；补丁同样要过安全闸，失败则原样走下面的校验。
            if _EXTREME_HIGH.search(q) and _EXTREME_LOW.search(q):
                patched_sql = patch_extremes_pair(exec_sql, engine=engine)
                if patched_sql:
                    repaired = scope.guard(
                        patched_sql, engine=engine,
                        max_rows=effective_max_rows,
                        allowed_tables=allowed_tables)
                    if repaired.ok:
                        exec_sql = repaired.sql
                        logger.info(
                            "NL→SQL 极值成对补丁: kb=%s ds=%s", kb_id, ds_id)
            # 生成后、执行前的口径校验（2026-12-09）：日期谓词（单日等值 / LIKE 月词）
            # + 复合口径（期初/期末不能用极值差、增幅必须带除法）+ 源文件标识 +
            # 归属计数 TopN + “前N家”范围 + 多对象 LIMIT + 最新日期谓词。
            # 命中 → 汇总反馈重写一次；二次仍违规 → 拒答（不执行，避免拿口径错的
            # SQL 当答案）。
            violations: list[tuple[str, str]] = []
            check_date_columns = (
                set((coverage or {}).get("columns") or ())
                | set(extra_date_columns))
            date_column_tables = {
                str(column): str(source_object_id or ent)
                for column in ((coverage or {}).get("columns") or ())
                if str(column or "").strip()
            }
            date_column_tables.update(extra_date_columns)
            text_time_columns = {
                str(column.get("name") or "")
                for column in columns
                if isinstance(column, dict)
                and str(column.get("type") or "") == "text"
                and ("time" in str(column.get("description") or "").casefold()
                     or "时间" in str(column.get("description") or ""))
            }
            # 文本时间列的裸 ::timestamp 确定性补丁（模型重试常忽略 NULLIF 提示）；
            # 补丁同样过安全闸，失败则保持原 SQL 交给下面的校验。
            if text_time_columns:
                patched_sql = patch_time_casts(
                    exec_sql, time_columns=text_time_columns)
                if patched_sql:
                    repaired = scope.guard(
                        patched_sql, engine=engine,
                        max_rows=effective_max_rows,
                        allowed_tables=allowed_tables)
                    if repaired.ok:
                        exec_sql = repaired.sql
                        logger.info(
                            "NL→SQL 时间转换补丁: kb=%s ds=%s", kb_id, ds_id)
            inspection_columns = {
                str(column.get("name") or "")
                for column in columns
                if isinstance(column, dict)
                and "inspection_qty" in str(column.get("description") or "")
            }
            deleted_columns = {
                str(column.get("name") or "")
                for column in columns
                if isinstance(column, dict)
                and "deleted" in str(column.get("description") or "").casefold()
            }
            test_type_columns = {
                str(column.get("name") or "")
                for column in columns
                if isinstance(column, dict)
                and ("test_type" in str(column.get("description") or "").casefold()
                     or "测试类型" in str(column.get("description") or ""))
            }
            marker_columns = {
                str(column.get("name") or "")
                for column in columns
                if isinstance(column, dict)
                and ("标识" in str(column.get("description") or "")
                     or "标志" in str(column.get("description") or ""))
            }
            group_columns = {
                str(column.get("name") or "")
                for column in columns
                if isinstance(column, dict)
                and ("组别" in str(column.get("description") or "")
                     or "分组" in str(column.get("description") or ""))
            }
            if config.NL2SQL_DATE_GUARD and check_date_columns:
                reason = date_predicate_violation(
                    exec_sql, engine=engine,
                    date_columns=check_date_columns,
                    question_time=question_time_hint)
                if reason:
                    violations.append(("date_predicate_mismatch", reason))
            if config.NL2SQL_METRIC_SEMANTICS_GUARD:
                reason = metric_semantics_violation(
                    exec_sql, engine=engine, question=q)
                if reason:
                    violations.append(("metric_semantics_mismatch", reason))
            # “相差多少”必须返回差值（题 28：只列出两个原始值）。
            reason = difference_violation(exec_sql, engine=engine, question=q)
            if reason:
                violations.append(("difference_missing", reason))
            # 文本时间列不能裸 ::timestamp（题 9：空串转换失败）。
            reason = time_cast_violation(
                exec_sql, engine=engine, question=q,
                text_time_columns=text_time_columns)
            if reason:
                violations.append(("time_cast_unsafe", reason))
            # 时间差必须剔除负时长（题 7：出站早于进站拉低均值）。
            reason = negative_duration_violation(
                exec_sql, engine=engine, question=q,
                time_columns=text_time_columns)
            if reason:
                violations.append(("negative_duration", reason))
            # 卡单/停留时长不能以 NOW() 为基准（题 8：历史快照）。
            reason = now_based_duration_violation(
                exec_sql, engine=engine, question=q)
            if reason:
                violations.append(("now_based_duration", reason))
            # AOI 缺陷率必须只统计 inspection_qty>0 的行（题 6 异常行放大 19 倍）。
            reason = aoi_defect_rate_violation(
                exec_sql, engine=engine, question=q,
                inspection_columns=inspection_columns)
            if reason:
                violations.append(("aoi_defect_rate_unsafe", reason))
            # 有删除标记的表默认过滤 deleted = 0（题 6 漏过滤导致总量偏差）。
            reason = deleted_filter_violation(
                exec_sql, engine=engine, question=q,
                deleted_columns=deleted_columns,
                default_columns=soft_deleted_columns)
            if reason:
                violations.append(("deleted_filter_missing", reason))
            # 良率没指定首测时不能只算正常测试（题：上机测试良率按产品类型）。
            reason = yield_scope_violation(
                exec_sql, engine=engine, question=q,
                test_type_columns=test_type_columns)
            if reason:
                violations.append(("yield_scope_mismatch", reason))
            # 机台良率排名需过滤批次太少的机台（题 4 口径）。
            reason = machine_ranking_threshold_violation(
                exec_sql, engine=engine, question=q)
            if reason:
                violations.append(("machine_ranking_threshold", reason))
            # 重测回收必须给出 BIN1 回收率（题 5 短问）。
            reason = retest_recovery_violation(
                exec_sql, engine=engine, question=q)
            if reason:
                violations.append(("retest_recovery_missing", reason))
            # 源文件标识（b5/b7）不能当数据值过滤（题 96：c0 LIKE '%b5%' → None）。
            reason = file_token_literal_violation(exec_sql, engine=engine)
            if reason:
                violations.append(("file_token_literal", reason))
            # “归属最多/数量最多”必须是 GROUP BY + COUNT 的 TopN（题 99）。
            reason = group_count_violation(exec_sql, engine=engine, question=q)
            if reason:
                violations.append(("group_count_mismatch", reason))
            # 组别问题不能用“重点标识/标志”列过滤（题 66：c1='重点' → 0 行）。
            reason = group_marker_filter_violation(
                exec_sql, engine=engine, question=q,
                marker_columns=marker_columns,
                group_columns=group_columns)
            if reason:
                violations.append(("group_marker_filter_mismatch", reason))
            # “前 100 家”这类范围条件不能丢（题 99：SQL 少了排名 <= 100）。
            reason = rank_filter_violation(exec_sql, engine=engine, question=q)
            if reason:
                violations.append(("rank_filter_missing", reason))
            # “分别/哪些”要多个对象：GROUP BY 后不能 LIMIT 1（题 99）。
            reason = top_n_limit_violation(exec_sql, engine=engine, question=q)
            if reason:
                violations.append(("top_n_limit_mismatch", reason))
            # “最高和最低”要成对返回（题 17/35：只答了一半）。
            reason = extremes_pair_violation(exec_sql, engine=engine, question=q)
            if reason:
                violations.append(("extremes_pair_mismatch", reason))
            # “最新”必须按日期列取最新一天（题 99：join 后未限日期 → 多天）。
            reason = latest_date_violation(
                exec_sql, engine=engine, question=q,
                date_columns=check_date_columns, coverage=coverage,
                column_tables=date_column_tables)
            if reason:
                violations.append(("latest_date_missing", reason))
            if violations:
                predicate_code = violations[0][0]
                predicate_violation = "\n".join(text for _, text in violations)
                if not predicate_retried:
                    predicate_retried = True
                    retry_note = predicate_violation
                    extra_notes = _static_guard_notes(q, date_column_tables)
                    if extra_notes:
                        retry_note += "\n" + "\n".join(
                            note for note in extra_notes
                            if note not in retry_note)
                    logger.info(
                        "NL→SQL 口径违规，重写一次: kb=%s ds=%s code=%s "
                        "detail=%s sql=%s",
                        kb_id, ds_id, predicate_code, predicate_violation,
                        exec_sql[:600])
                    continue
                logger.info(
                    "NL→SQL 口径违规（重试后），拒答: kb=%s ds=%s code=%s sql=%s",
                    kb_id, ds_id, predicate_code, exec_sql[:600])
                return fail(
                    tenant_id, user_id, username, ip, q, ds_id,
                    predicate_code, predicate_violation,
                    scene=observe.build_scene(
                        multiturn=config.NL2SQL_MULTITURN,
                        hints_meta=hints_meta,
                        evolution_run=evolution_run_id,
                        verified_stale=verified_stale_code,
                        value_alias_rewrite=alias_rewrites or None,
                        anchor=ent, recorder=recorder,
                        mapping_slots=mapping_slots,
                        schema_retrieval=schema_retrieval_scene),
                    kb_id=kb_id, entity_name=ent,
                    record_evidence=record_evidence)
            if gov_active:
                gov_result = scope.rewrite(exec_sql, engine=engine)
                if not gov_result.ok:
                    if empty_fallback is not None:
                        logger.warning("NL→SQL 空结果重写被治理拒绝，回退原始空结果: kb=%s ds=%s",
                                       kb_id, ds_id)
                        generated = empty_fallback["generated"]
                        exec_sql = empty_fallback["sql"]
                        result = empty_fallback["result"]
                        elapsed_ms = empty_fallback["elapsed_ms"]
                        payload_version = empty_fallback["payload_version"]
                        llm_extra = empty_fallback["llm_extra"]
                        empty_fallback = None
                        break
                    logger.warning(
                        "NL→SQL 生成结果被治理策略拒绝: kb=%s ds=%s reason=%s sql=%s",
                        kb_id, ds_id, gov_result.reason, guarded.sql[:500])
                    rejection_kind = gov_result.kind or "deny"
                    return fail(
                        tenant_id, user_id, username, ip, q, ds_id,
                        "rejected_sensitive", gov_result.reason,
                        rejected_sql=guarded.sql,
                        rejection_kind=rejection_kind,
                        audit_extra=_audit_extra(llm_extra, retried, first_error),
                        scene=observe.build_scene(
                            evolution_run=evolution_run_id, verified_stale=verified_stale_code,
                            value_alias_rewrite=alias_rewrites or None,
                            multiturn=config.NL2SQL_MULTITURN, hints_meta=hints_meta, anchor=ent,
                            recorder=recorder, retried=retried,
                            first_error=first_error or "",
                            rounds=(llm_extra or {}).get("rounds"),
                            guard_reason=gov_result.reason,
                            rejection_kind=rejection_kind,
                            concept_fields=len(concept_fields),
                            concept_columns=n_concept_cols,
                            mapping_slots=mapping_slots,
                            payload_version=payload_version,
                                projection_violation=projection_code,
                                projection_retried=projection_retried,
                                precompile_violation=precompile_code,
                                precompile_retried=precompile_retried,
                                exec_stats=exec_stats, empty_retried=empty_retried, value_stats=value_stats,
                                plan_stats=plan_stats, preview_stats=preview_stats,
                                format_stats=format_stats,
                                candidate_stats=candidate_stats,
                                schema_retrieval=schema_retrieval_scene),
                        kb_id=kb_id, entity_name=ent,
                        record_evidence=record_evidence)
                exec_sql = gov_result.sql
                # 合成流量不写治理审计：与 `data_source.ask` 同属「这次提问留痕」，
                # 基准反复跑同一批题会把它刷成噪声（治理判定本身仍完整生效）。
                if not synthetic:
                    await _record_governance_audit(
                        tenant_id, kb_id, ds_id, user_id, gov_result.decisions,
                        guarded.sql)

            started = time.monotonic()
            try:
                result = await run_readonly(source, cfg, exec_sql)
            except Exception as exc:  # noqa: BLE001 —— 外部库的失败要归类，不是崩服务
                if empty_fallback is not None:
                    logger.warning("NL→SQL 空结果重写执行失败，回退原始空结果: ds=%s err=%s",
                                   ds_id, exc)
                    generated = empty_fallback["generated"]
                    exec_sql = empty_fallback["sql"]
                    result = empty_fallback["result"]
                    elapsed_ms = empty_fallback["elapsed_ms"]
                    payload_version = empty_fallback["payload_version"]
                    llm_extra = empty_fallback["llm_extra"]
                    empty_fallback = None
                    break
                info = classify_exec_error(exc)
                err = f"{type(exc).__name__}: {str(exc)[:200]}"
                # 对外只给 `safe_message`；原文（含 SQL/库报错）进审计与 scene 的
                # `exec_error.detail`，不把驱动错误直接回给调用方。
                logger.warning("NL→SQL 执行失败: ds=%s engine=%s category=%s err=%s",
                               ds_id, engine, info.category, exc)
                if b_retries < _RETRY_MAX and info.retryable:
                    # B（锚错兜底）：名字/语法类错误的正确名字在模型已得的上下文里
                    # （列清单 / joins 图 / 工具），把执行错误原样反馈回去再给它一次机会。
                    retried, first_error = True, err
                    b_retries += 1
                    retry_note = _build_retry_note(
                        exec_sql, err, with_tools=bool(config.NL2SQL_MULTITURN))
                    logger.warning("NL→SQL 执行失败(可修复)，将重试一次: ds=%s err=%s", ds_id, err)
                    continue
                return fail(tenant_id, user_id, username, ip, q, ds_id,
                            (_virtual_exec_reason(exc) if virtual_publication
                             else "exec_failed"),
                            (str(exc) if isinstance(exc, QueryConcurrencyExceeded)
                             else info.safe_message),
                            sql=exec_sql,
                            audit_extra={
                                **(_audit_extra(llm_extra, retried, first_error) or {}),
                                "exec_error_category": info.category,
                                "exec_error_detail": info.detail,
                            },
                            scene=observe.build_scene(
                                evolution_run=evolution_run_id, verified_stale=verified_stale_code,
                                value_alias_rewrite=alias_rewrites or None,
                                multiturn=config.NL2SQL_MULTITURN, hints_meta=hints_meta, anchor=ent,
                                recorder=recorder, retried=retried,
                                first_error=first_error or "",
                                exec_error={"category": info.category,
                                            "detail": info.detail},
                                rounds=(llm_extra or {}).get("rounds"),
                                concept_fields=len(concept_fields),
                                concept_columns=n_concept_cols,
                                mapping_slots=mapping_slots,
                                payload_version=payload_version,
                                projection_violation=projection_code,
                                projection_retried=projection_retried,
                                precompile_violation=precompile_code,
                                precompile_retried=precompile_retried,
                                exec_stats=exec_stats, empty_retried=empty_retried, value_stats=value_stats,
                                plan_stats=plan_stats, preview_stats=preview_stats,
                                format_stats=format_stats,
                                candidate_stats=candidate_stats,
                                schema_retrieval=schema_retrieval_scene),
                            kb_id=kb_id, entity_name=ent,
                            record_evidence=record_evidence)
            elapsed_ms = int((time.monotonic() - started) * 1000)
            # 百分比单位接地（2026-11-01）：只对 0 行 + 问句含 % 的题试一次缩放。
            # 候选必须重新过安全闸；任何失败都保留原始 0 行结果。
            if (config.NL2SQL_UNIT_GROUNDING
                    and int(result.get("row_count") or 0) == 0):
                for factor, candidate in scale_candidates(exec_sql, q):
                    probe = guard_sql(candidate, engine=engine,
                                      max_rows=effective_max_rows,
                                      allowed_tables=allowed_tables,
                                      forbidden_pairs=forbidden_pairs)
                    if not probe.ok:
                        continue
                    try:
                        scaled_at = time.monotonic()
                        scaled = await run_readonly(source, cfg, probe.sql)
                    except Exception as exc:  # noqa: BLE001 —— 增能项，失败保留原结果
                        logger.info("NL→SQL 单位缩放执行失败（保留原结果）: %s", exc)
                        continue
                    if int(scaled.get("row_count") or 0) > 0:
                        exec_sql = probe.sql
                        result = scaled
                        elapsed_ms += int((time.monotonic() - scaled_at) * 1000)
                        logger.info("NL→SQL 百分比单位缩放命中: factor=%s sql=%s",
                                    factor, exec_sql[:300])
                        break
            # CHESS 式可执行断言（2026-11-01）：结果级断言失败 → 带反馈重写一次。
            # 断言生成不看候选结果，判定看真实结果；任何一步失败都 fail-open。
            if (config.NL2SQL_UNIT_TESTER and not unit_retried
                    and unit_retries < 1 and attempt + 1 < max_attempts):
                assertions = await generate_assertions(
                    q, columns, tenant_id=tenant_id, kb_id=kb_id,
                    user_id=user_id or "", trace_id=trace_id)
                logger.info("NL→SQL 单元断言生成: ds=%s n=%s", ds_id, len(assertions))
                if assertions:
                    evaluation = await evaluate_assertions(
                        q, assertions, exec_sql, result.get("rows") or [],
                        columns, tenant_id=tenant_id, kb_id=kb_id,
                        user_id=user_id or "", trace_id=trace_id)
                    failed = failed_assertions(assertions, evaluation)
                    logger.info("NL→SQL 单元断言判定: ds=%s failed=%s", ds_id, len(failed))
                    if failed:
                        unit_retried = True
                        unit_retries += 1
                        retry_note = build_repair_note(failed)
                        logger.info(
                            "NL→SQL 单元断言失败，带反馈重写一次: ds=%s failed=%s",
                            ds_id, len(failed))
                        continue
            # 空结果修复（P0-2）：生成后强制反馈一次，不是模型主动调用的工具。
            # 合法空结果存在，所以只在开关打开时做，且最多一次；第二次仍空就接受。
            if (config.NL2SQL_EMPTY_REPAIR and not empty_retried
                    and empty_retries < 1 and attempt + 1 < max_attempts
                    and int(result.get("row_count") or 0) == 0):
                empty_retried = True
                empty_retries += 1
                empty_fallback = {"generated": dict(generated), "sql": exec_sql,
                                  "result": result, "elapsed_ms": elapsed_ms,
                                  "payload_version": payload_version, "llm_extra": llm_extra}
                retry_note = _build_empty_retry_note(exec_sql, columns)
                logger.info("NL→SQL 空结果，带反馈重生成一次: ds=%s sql=%s",
                            ds_id, exec_sql[:300])
                continue
            break

        if record_evidence:
            # 合成流量（演化基准臂）：成功档同样不写 `data_source.ask` 审计；
            # 观测仍由 `record_evidence` 单独把关（诊断靠它区分基准样本）。
            if not synthetic:
                self._audit(tenant_id, user_id, username, ip, ds_id, q, exec_sql,
                            result["row_count"], elapsed_ms,
                            extra=_audit_extra(llm_extra, retried, first_error))
            # #9 成功档
            self._observe(tenant_id=tenant_id, kb_id=kb_id, data_source_id=ds_id,
                          question=q, outcome="success", entity_name=ent,
                          sql=exec_sql, row_count=result["row_count"],
                          elapsed_ms=elapsed_ms,
                          total_ms=int((time.monotonic() - started_total) * 1000),
                          precompile_violation=precompile_code,
                          precompile_retried=precompile_retried,
                          scene=observe.build_scene(
                              evolution_run=evolution_run_id, verified_stale=verified_stale_code,
                              value_alias_rewrite=alias_rewrites or None,
                              multiturn=config.NL2SQL_MULTITURN, hints_meta=hints_meta, anchor=ent,
                              recorder=recorder, retried=retried,
                              first_error=first_error or "",
                              rounds=(llm_extra or {}).get("rounds"),
                              concept_fields=len(concept_fields),
                              concept_columns=n_concept_cols,
                              mapping_slots=mapping_slots,
                              payload_version=payload_version,
                              projection_violation=projection_code,
                              projection_retried=projection_retried,
                              precompile_violation=precompile_code,
                              precompile_retried=precompile_retried,
                              exec_stats=exec_stats, empty_retried=empty_retried, value_stats=value_stats,
                                plan_stats=plan_stats, preview_stats=preview_stats,
                                format_stats=format_stats,
                                candidate_stats=candidate_stats,
                                schema_retrieval=schema_retrieval_scene))
        # W3.3 M4：成功档影子对比（只记录不替换；开关默认关）。
        self._schedule_metric_shadow(
            tenant_id=tenant_id, kb_id=kb_id, data_source_id=ds_id,
            question=q, entity_name=ent, main_outcome="success",
            main_row_count=result.get("row_count"),
            main_elapsed_ms=elapsed_ms,
            main_cell=metric_shadow.first_cell(result),
            username=username, evolution_run_id=evolution_run_id,
            record_evidence=record_evidence, observe_only=observe_only,
            synthetic=synthetic,
        )
        logger.info("NL→SQL 问答: ds=%s engine=%s rows=%d truncated=%s elapsed_ms=%d",
                    ds_id, engine, result["row_count"], guarded.limit_applied, elapsed_ms)
        # 阶段一：字段级单位/展示名（来自编译 schema 的属性 description）。
        # 映射失败只回退列名，不猜单位；不影响主结果。
        column_meta: list[dict] = []
        try:
            row = await schema_read.load_compiled_row(tenant_id, kb_id, ds_id)
            attrs = attribute_map((row or {}).get("entity_types") or [], ent)
            column_meta = build_column_meta(
                exec_sql, result["columns"], attrs, engine=engine,
            )
        except Exception as exc:  # noqa: BLE001 — 单位是增益项，失败不影响答案
            logger.debug("result column meta failed: %s", exc)
            column_meta = [
                {"name": str(column), "display_name": str(column), "unit": ""}
                for column in result["columns"]
            ]
        managed_meta = await _managed_result_meta(
            tenant_id, kb_id, source_object_id)
        response = {
            "ok": True,
            "not_answerable": False,
            "data_source_id": ds_id,
            "source_name": ds_names.get(ds_id, ""),
            "entity_name": ent,
            "sql": exec_sql,
            "columns": result["columns"],
            "column_meta": column_meta,
            "rows": [[_jsonable(v) for v in row] for row in result["rows"]],
            "row_count": result["row_count"],
            "truncated": guarded.limit_applied,
            "offset": offset,
            "next_offset": (
                offset + len(result["rows"])
                if guarded.limit_applied else None),
            **managed_meta,
        }
        # AOI 双口径（题 6）：主 SQL 已剔除 inspection_qty=0 的异常行（推荐口径），
        # 再按「原始汇总（未清洗）」跑一次对照，回答里同时给出两个口径——
        # 这是题库演示「系统比人细心」的关键对照。对照是增益项，任何失败都忽略。
        caliber_compare = None
        raw_sql = strip_inspection_positive_filter(
            exec_sql, engine=engine, question=q,
            inspection_columns=inspection_columns)
        if raw_sql:
            probe = scope.guard(
                raw_sql, engine=engine, max_rows=effective_max_rows,
                allowed_tables=allowed_tables)
            if probe.ok:
                try:
                    raw_result = await run_readonly(source, cfg, probe.sql)
                except Exception as exc:  # noqa: BLE001 —— 对照失败不影响主答案
                    logger.info("AOI 原始口径对照执行失败（忽略）: %s", exc)
                else:
                    if int(raw_result.get("row_count") or 0) > 0:
                        caliber_compare = {
                            "label": "原始汇总（未清洗，含检验数为 0 的异常行）",
                            "columns": list(raw_result.get("columns") or []),
                            "rows": [[_jsonable(v) for v in row]
                                     for row in (raw_result.get("rows") or [])],
                            "row_count": raw_result.get("row_count"),
                            "sql": probe.sql,
                        }
        if caliber_compare:
            response["caliber_compare"] = caliber_compare
        return attach_blocks(response)

    @staticmethod
    async def _valid_evolution_run(tenant_id: str, run_id: str) -> str:
        """基准标记归属校验：`run_id` 必须是**本租户**的、当前 `status ∈ {running, adopting}` 的 run。

        `running` 覆盖发起 run 之后、人审之前的父本/候选评测与 probe —— router 模式下
        这是基准流量最大的来源；`adopting` 覆盖采纳阶段的 bench/smoke。两者之外的任何
        状态（`queued` / `evaluated` / `failed` / `dry-run` …）都不算基准标记。

        非空 `evolution_run_id` 会让观测整类排除在失败归因之外，因此不能只信调用方
        传进来的字符串。走 ORM `EvolutionRun`（表由 `models/evolution.py` 拥有）而
        不是裸 SQL：模型改名会自动跟随，无需同步改别处 SQL 字符串；若库表被改名而
        模型未跟进，这里会退化成「永不标记」并留下 warning。

        有效返回原 id，否则 `""`。**任何异常都退空串**（DB 挂了、会话坏了、查询形状
        不对都算）：漏标只会让基准样本多一条，而校验抛错会让真实用户的提问直接失败
        —— 代价不对称，所以这里是 fail-open。
        ⚠️ 这里**故意不重抛**编程错误集合（与同文件 `_load_lineage_edges` 相反），
        原因就是上一句：标记校验不值得让任何提问失败。
        """
        try:
            async with get_db_session() as session:
                row = (await session.execute(
                    select(EvolutionRun.id).where(
                        EvolutionRun.tenant_id == tenant_id,
                        EvolutionRun.id == run_id,
                        EvolutionRun.status.in_(("running", "adopting")),
                    )
                )).first()
                return run_id if row is not None else ""
        except Exception as exc:  # noqa: BLE001 —— fail-open：标记永远不能阻断提问
            # `exc_info=True`：区分「校验器坏了」（栈能看出来）与「DB 暂时不可用」。
            logger.warning("演化基准 run 归属校验失败，本次不标记：%s", exc,
                           exc_info=True)
            return ""

    @staticmethod
    async def _ensure_kb(tenant_id: str, kb_id: str):
        """KB 归属存在校验（不存在抛 `ResourceNotFoundError`，带租户 + 未软删过滤）。

        与 `FolderService._ensure_kb` / `TagService._ensure_kb` /
        `OntologySynonymService._ensure_kb` 同一句既有口径（`get_required`），
        只是那句是「在别人已经开好的 session 里调」，这里是独立入口、自己开一个。
        **不另造存在性查询**：这一句就是仓内「KB 必须存在」的既有定义。

        返回 KB 行：`ask_data_source` 入口还要读 `structured_enabled` 做软失败
        （未启用结构化 → `structured_disabled`，不答也不报错）。
        """
        async with get_db_session() as session:
            return await KnowledgeInfoRepository(session).get_required(kb_id, tenant_id)

    @staticmethod
    def _no_answer(reason_code: str, reason: str, **extra) -> dict:
        """答不了的标准形状 —— **生产路径一律经 `_fail` 调用**（直接调会绕过那条失败审计）。"""
        return {"ok": False, "not_answerable": True,
                "reason_code": reason_code, "reason": reason, **extra}

    @staticmethod
    def _scope_candidates(candidates: list[dict], data_source_id: str) -> list[dict]:
        """按请求指定的数据源收窄候选；没有指定源时原样返回。"""
        if not data_source_id:
            return list(candidates or [])
        return [c for c in (candidates or [])
                if str(c.get("data_source_id") or "") == str(data_source_id)]

    async def _fallback_anchor(self, tenant_id: str, kb_id: str, ds_id: str,
                              question: str):
        """无候选回退：从编译 schema 选确定性锚点；读不到就维持原拒答。"""
        try:
            row = await schema_read.load_compiled_row(tenant_id, kb_id, ds_id)
        except Exception:  # noqa: BLE001 —— 回退是增能项，失败退回 no_candidate
            return None
        if not row:
            return None
        name = choose_anchor(question, row.get("entity_types") or [])
        if not name:
            return None
        logger.info("NL→SQL 无候选回退锚点: ds=%s anchor=%s", ds_id, name)
        return {"data_source_id": ds_id, "entity_name": name}

    @staticmethod
    def _pick(candidates: list[dict], data_source_id: str, entity_name: str):
        """选源/选实体：**不自己发明打分规则**（spec §四）。

        - **两个都点名了 → 直接用**（spec §四「指定了 → 用它」）。词面匹配是「猜」的
          兜底，调用方点名的那一对**不需要先被匹配到**：实体到底存不存在由后面取列那一步
          兜（取不到 = `entity_gone`），那是**事实**判定，比「没进候选」准 —— 候选来自
          词面匹配 + 已确认的对齐，跟库里有没有那张表无关。
        - 只给了一个 → 在候选里按它收窄（另一个字段还得从候选拿）
        - 都没给且候选唯一 → 用它
        - 多个 → 不猜，把候选交回调用方
        """
        if data_source_id and entity_name:
            return {"data_source_id": data_source_id, "entity_name": entity_name}, None
        if data_source_id or entity_name:
            for c in candidates:
                if (not data_source_id or c.get("data_source_id") == data_source_id) and \
                   (not entity_name or c.get("entity_name") == entity_name):
                    return c, None
            return None, Nl2SqlService._no_answer(
                "no_candidate", "指定的数据源/实体不在该问题的候选里")
        if not candidates:
            return None, Nl2SqlService._no_answer(
                "no_candidate", "没有命中任何已对齐的数据实体")
        if len(candidates) > 1:
            return None, Nl2SqlService._no_answer(
                "ambiguous", "命中多个数据实体，需要指定 data_source_id / entity_name",
                candidates=candidates,
            )
        return candidates[0], None

    async def _attach_sample_rows(self, source, cfg: dict, engine: str,
                                  preview: list[dict]) -> dict:
        """P2-4b：给预览表各取 ≤N 行真实数据，挂到 `sample_rows`（失败 fail-open）。"""
        stats = {"sample_row_tables": 0, "sample_row_rows": 0,
                 "sample_row_chars": 0, "sample_row_errors": 0}
        budget = max(0, int(config.NL2SQL_SAMPLE_ROW_BUDGET))
        limit = max(1, int(config.NL2SQL_SAMPLE_ROW_LIMIT))
        timeout = float(config.NL2SQL_SAMPLE_ROW_TIMEOUT)
        max_tables = max(1, int(config.NL2SQL_SAMPLE_ROW_MAX_TABLES))
        for entry in preview[:max_tables]:
            if not isinstance(entry, dict) or budget <= 0:
                break
            sql = build_sample_sql(engine, entry.get("table"),
                                   entry.get("columns"), limit=limit)
            if not sql:
                continue
            try:
                result = await asyncio.wait_for(
                    source.run_query(cfg, sql, timeout=timeout), timeout=timeout)
            except Exception as exc:  # noqa: BLE001 —— 采样是增能，失败跳过该表
                stats["sample_row_errors"] += 1
                logger.info("NL→SQL 采样行失败（跳过该表）: engine=%s err=%s",
                            engine, type(exc).__name__)
                continue
            rows, used = normalize_rows(
                result, columns=entry.get("columns") or [], limit=limit,
                budget=budget, cell_chars=SAMPLE_CELL_CHARS)
            if not rows:
                continue
            entry["sample_rows"] = rows
            stats["sample_row_tables"] += 1
            stats["sample_row_rows"] += len(rows)
            stats["sample_row_chars"] += used
            budget -= used
        return stats

    async def _lookup_value_candidates(self, source, cfg: dict, predicate, *,
                                       engine: str) -> list:
        """查一列里包含该字面量的真实值（只读、超时、失败退空）。"""
        sql = build_lookup_sql(engine, predicate)
        if not sql:
            return []
        timeout = float(config.NL2SQL_VALUE_LOOKUP_TIMEOUT)
        try:
            result = await asyncio.wait_for(
                source.run_query(cfg, sql, timeout=timeout), timeout=timeout)
        except Exception:  # noqa: BLE001 —— 值查询是增能，失败退空
            return []
        return [row[0] for row in (result.get("rows") or []) if row]

    async def _ground_values(self, sql: str, *, source, cfg: dict, engine: str,
                             allowed_tables: set[str]) -> tuple[str, dict]:
        """v1 值接地：只做大小写/空白归一（不改拼写/缩写）。返回 (sql, stats)。"""
        stats = {"calls": 0, "hits": 0}
        allowed = [str(t).strip() for t in allowed_tables or ()
                   if str(t or "").strip()]
        replacements: dict[str, str] = {}
        for predicate in extract_literals(sql, engine):
            if not ref_matches(predicate.table, allowed):
                continue
            candidates = await self._lookup_value_candidates(
                source, cfg, predicate, engine=engine)
            stats["calls"] += 1
            picker = (pick_value_match if config.NL2SQL_VALUE_LOOKUP_FUZZY
                      else pick_case_match)
            match = picker(predicate.literal, candidates)
            if match:
                replacements[predicate.literal] = match
        if not replacements:
            return sql, stats
        rewritten = replace_literals(sql, replacements, engine)
        if rewritten == sql:
            return sql, stats
        stats["hits"] = len(replacements)
        logger.info("NL→SQL 值接地改写: ds_engine=%s replacements=%s",
                    engine, replacements)
        return rewritten, stats

    async def _auto_hints(self, *, tenant_id: str, kb_id: str, ds_id: str,
                          question: str, ent: str, join_plan, constraints: list,
                          abstract_entities: list,
                          exclude_metric_names: list[str] | None = None) -> list[str]:
        """组装生产侧 hints（A2）：编译 schema 的属性语义 + 抽象层的别名/枚举/指标。

        读口与 `_entity_columns` / `_load_concepts` 相同（版本化缓存，零额外会话）；
        任何一步缺失都只是「少几条 hint」，绝不抛 —— hints 是增能项，不能拖垮提问。

        `exclude_metric_names` 透传给 `build_auto_hints`：这些名字的指标定义已由
        请求级 hints 覆盖（验真 update 候选），不再注入库里的同名旧定义。
        """
        compiled = await schema_read.load_compiled_row(tenant_id, kb_id, ds_id)
        if not compiled:
            return []
        entity_types = compiled.get("entity_types") or []
        abstract_row = await schema_read.load_abstract_row(tenant_id, kb_id)
        abstract_schema: dict = {}
        if abstract_row and abstract_row.get("status") == "active":
            abstract_schema = abstract_row.get("schema") or {}
        # 1 跳邻居：related_tables 是物理表名，编译行按 source_object_id 反查实体。
        by_table = {str(e.get("source_object_id") or "").strip(): e
                    for e in entity_types if isinstance(e, dict)}
        related = []
        seen_tables: set[str] = set()
        for table in (join_plan.related_tables or [])[:MAX_RELATED_ENTITIES]:
            name = str((table or {}).get("table") or "").strip()
            compiled_entity = by_table.get(name)
            if compiled_entity is not None:
                related.append((compiled_entity, None))
                seen_tables.add(name)

        # 按抽象实体的落点补 hints：同一概念在其他数据源的物理表/列
        # 也参与本次提问的列语义提示，而不是只看当前数据源。
        anchor_abstract = next(
            (item for item in abstract_entities or []
             if isinstance(item, dict)
             and str(item.get("name") or "").strip() == ent),
            None,
        )
        if anchor_abstract is not None:
            for source in (anchor_abstract.get("sources") or []):
                if not isinstance(source, dict) or source.get("included") is False:
                    continue
                source_id = str(source.get("data_source_id") or "").strip()
                source_entity = str(source.get("entity_name") or "").strip()
                if not source_id or not source_entity or source_id == ds_id:
                    continue
                if len(related) >= MAX_RELATED_ENTITIES:
                    break
                source_row = await schema_read.load_compiled_row(
                    tenant_id, kb_id, source_id,
                )
                if not source_row:
                    continue
                for entity in source_row.get("entity_types") or []:
                    if not isinstance(entity, dict):
                        continue
                    table = str(entity.get("source_object_id") or "").strip()
                    if (
                        str(entity.get("name") or "").strip() != source_entity
                        and table.split(".")[-1] != source_entity
                    ):
                        continue
                    if table and table in seen_tables:
                        break
                    related.append((entity, None))
                    if table:
                        seen_tables.add(table)
                    break
        try:
            return build_auto_hints(
                question=question, entity_name=ent, entity_types=entity_types,
                abstract_entities=abstract_entities, constraints=constraints,
                metrics=list(abstract_schema.get("metrics") or []), related=related,
                exclude_metric_names=exclude_metric_names)
        except Exception as exc:  # noqa: BLE001 —— hints 是增能，组装失败退空
            logger.warning("自动 hints 组装失败（本次退空）：kb=%s ds=%s err=%s",
                           kb_id, ds_id, exc)
            return []

    async def _load_concepts(self, tenant_id: str, kb_id: str):
        """该库**已确认**对齐里的实体（v2 `row.schema["entities"]`）+ 数据源名映射。

        ⚠️ 只认 `status == "active"`：`get_by_kb` **不过滤状态**，而一条 `proposed`
        （人还没看过）的对齐若能驱动查询，就是「没人确认过的概念直接去查生产库」。
        spec 决策 1 的原话是「从①的概念候选接（**人工确认过的**对齐层）」，与①的决策 4
        （未确认的对齐不进检索）同源 —— 兄弟路径 `list_active_by_kbs` 也是这么卡的。

        行读取走 `schema_read.load_abstract_row`（P1 版本化读取的唯一读口）：它同时
        解析 active 版本并标注漂移；`status` 过滤仍在这里（读口不替调用方做业务判定）。
        数据源名与 schema 行是两次读（版本化缓存只覆盖 schema 行），语义与改动前一致。
        """
        row = await schema_read.load_abstract_row(tenant_id, kb_id)
        async with get_db_session() as session:
            ds_rows = await KnowledgeDataSourceRepository(session).list_by_kb(
                tenant_id, kb_id, offset=0, limit=500)
        ds_names = {d.id: d.name for d in ds_rows}
        if row is None or row["status"] != "active":
            return [], ds_names
        schema = row["schema"] if isinstance(row["schema"], dict) else {}
        return list(schema.get("entities") or []), ds_names

    async def _schema_retrieval(self, tenant_id: str, kb_id: str, ds_id: str,
                                question: str, entities: list[dict], *,
                                trace_id: str | None = None,
                                ) -> tuple[dict, dict[str, list[str]], list[dict]]:
        """N1-2 检索式 schema 选择 → `(stats, columns_by_table, extra_candidates)`。

        只在该源**编译行**上做（表块/证据值都来自它）；抽象实体进块做别名增强。
        **整体 fail-open**：schema 检索是增能项，读行或检索抛任何异常都退
        `({}, {}, [])` —— 提问继续走原来的词面候选，与开关关逐字节相同。
        """
        try:
            row = await schema_read.load_compiled_row(tenant_id, kb_id, ds_id)
            result = await schema_retrieval.retrieve_candidates(
                question,
                tenant_id=tenant_id, kb_id=kb_id, ds_id=ds_id,
                compiled=row if isinstance(row, dict) else {},
                abstract_entities=entities,
                top_k=config.NL2SQL_SCHEMA_RETRIEVAL_TOP_K,
                embed_topn=config.NL2SQL_SCHEMA_RETRIEVAL_EMBED_TOPN,
                mmr_lambda=config.NL2SQL_SCHEMA_RETRIEVAL_MMR_LAMBDA,
                timeout=config.NL2SQL_SCHEMA_RETRIEVAL_TIMEOUT,
                trace_id=trace_id)
        except Exception as exc:  # noqa: BLE001 —— 检索是增能，失败回退词面候选
            logger.warning("schema 检索失败（回退词面候选）: kb=%s ds=%s err=%s",
                           kb_id, ds_id, exc)
            return {}, {}, []
        return (result.get("stats") or {}, result.get("columns") or {},
                result.get("candidates") or [])

    async def _entity_columns(self, tenant_id: str, kb_id: str, ds_id: str, entity: str):
        """该实体的 `(物理表标识, 列清单, join 图, 列样本, 口径约束（整行原样，调用方按实体挑）)`。取不到（源已删/实体已消失）返回 None。

        第一项是编译 schema 里的 `source_object_id`（**限定名** `schema.table`，
        生成器填的物理表标识）；**存量行没有这个字段 → 给 `None`**，由调用方回退成
        实体名（= 单表那档的行为）。⚠️ **空白值等价于没有**（`strip` 后才判空）——
        与探测侧的 `evidence_key` 同一判据：不 strip 的话 `"  "` 会被当成真表名喂给模型，
        而探测那边已经按「没有物理表名」把证据写在了实体名下。第二项是列清单（列名 + 原始类型）。

        ⚠️ 第三项（join 图）**没有**「回退」这一档：join 要写两张确定的表，
        没有物理表名就不给这条边（见 `joins.eligible_joins` 的规矩 1）。

        第四项是**已按「像枚举」挑好的列样本**（`{列名: [值]}`，可能为空），
        由 `pick_samples` 从生成期探测落下的表证据（Task 3 的独立列 `evidence.tables`）里挑 ——
        表键**与写入方共用 `evidence_probe.evidence_key`**（空白值先 strip、再回退实体名），
        两边各写一遍就会出现「写进实体名那档、读却去查 `"  "`」的静默取不到。
        没探过证据 / 存量行给 `{}`，调用方按「没有证据」处理（一个键都不加）。

        第五项是人审确认过的**库口径约束**（`r.constraints` 原样，可能为空列表），
        由调用方 `filter_constraints` 按锚点实体挑（只收 entity/attribute 两级、
        必须带 `expression`、≤8 条（2026-10-12 起））。

        五样都从**同一行**编译 schema 里取 —— 不用再多查一次库、也不会出现
        「列和证据来自不同版本」的错配。抽象层只存 `(data_source_id, entity_name)` 两键，
        物理表名与关系都在这里就地取。

        行读取走 `schema_read.load_compiled_row`（P1 版本化读取的唯一读口）：一次拿到
        该源那一行（原实现是列整库再按 ds 过滤，语义等价）+ active 版本戳与漂移标注。
        五元组**逐字不变**。
        """
        row = await schema_read.load_compiled_row(tenant_id, kb_id, ds_id)
        if row is not None:
            entity_types = row["entity_types"]
            for e in entity_types:
                if isinstance(e, dict) and str(e.get("name") or "") == entity:
                    # `name` 给**物理列名**（生成 SQL 用）；`logical_name` 是本体的属性名
                    # （概念/证据/治理用它）。两者只在属性名被 slug 化时不同
                    # （`"Academic Year"` → `academic_year`）—— 2026-10-23 BIRD 实测：
                    # 只给 slug 会让模型查到不存在的列。
                    attrs = []
                    for a in (e.get("attributes") or []):
                        if not isinstance(a, dict):
                            continue
                        logical = str(a.get("name") or "")
                        if not logical:
                            continue
                        physical = str(a.get("physical_name") or "").strip() or logical
                        # N1-5：语义字段经 provenance 结算（manual > annotated >
                        # derived）；旧行没有 `semantic_sources` ⇒ 按 derived 生效。
                        resolved = semantics.resolve_attribute(a)

                        def _val(field):
                            item = resolved.get(field)
                            return item["value"] if item else None

                        role = str(_val("role") or "").strip()[:32]
                        unit = str(_val("unit") or "").strip()[:64]
                        grain = str(_val("grain") or "").strip()[:64]
                        values = list(_val("values") or [])
                        attrs.append({
                            "name": physical,
                            "logical_name": logical,
                            "type": str(a.get("type") or ""),
                            "description": str(_val("description") or "").strip(),
                            **({"role": role} if role else {}),
                            **({"unit": unit} if unit else {}),
                            **({"grain": grain} if grain else {}),
                            **({"values": values[:50]} if values else {}),
                        })
                    return (
                        str(e.get("source_object_id") or "").strip() or None,
                        attrs,
                        eligible_joins(row["relation_types"] or [], entity_types, entity),
                        # 证据是 Task 3 加的**独立列**，与 `entity_types` 同一行读到 ——
                        # 不会出现「列与证据来自不同版本」的错配（与 join 图同一条理由）。
                        (pick_examples if config.NL2SQL_COLUMN_EXAMPLES else pick_samples)(
                            (row["evidence"] or {}).get("tables") or {},
                            evidence_key(e),
                            # 证据按**属性名**（logical）记录；列清单的 `name` 可能是
                            # 物理名（带空格/大写），不能直接拿它查证据。
                            [{"name": a["logical_name"]} for a in attrs],
                        ),
                        # 口径约束也是同一行的列（P1-2 加的读口）；**本档只收
                        # entity/attribute 两级**（relation 级留给下一档）——
                        # 挑选用例见 `nl2sql/constraints.py`。**只读本数据源那一行**
                        # 的约束（按 `ds_id` 精确匹配）：KB 级那行（`data_source_id
                        # IS NULL`）的约束被有意排除（spec 决策 3）—— 库里 KB 级可能
                        # 存着一批 `unique_attribute`（如 15 条），它们**不服务 ②**，
                        # 别当 bug。
                        list(row["constraints"] or []),
                    )
        return None

    async def _compiled_row(self, tenant_id: str, kb_id: str, ds_id: str) -> dict:
        """该源那一行编译 schema 的**原始四列** —— 多轮档 `MultiturnContext` 的读料。

        与 `_entity_columns` 是**同一份读口、同一行**（`list_compiled_schemas` 再按
        `ds_id` 精确匹配），差别只在返回什么：这里给整行原料（`entity_types` /
        `relation_types` / `evidence` / `constraints` 原样），因为多轮档的三只工具
        各自带判据（`eligible_joins` 按实体翻正、`evidence_key` 先 strip 再回退、
        `filter_constraints` 只收 entity/attribute 两级）—— 把 `_entity_columns`
        已经挑好的那份塞进 ctx，等于让单次档的挑法替工具做决定。

        `_entity_columns` 的签名因此**不动**（P1-2 刚收口；那条路径有五元组契约）。
        取不到那行时回空值：调用点在这之前已经过了 `_entity_columns` 那道闸
        （行一定在，且实体也在），空值只是不让这里成为新的抛点。

        读口与 `_entity_columns` **同一份**（`schema_read.load_compiled_row`）：同一请求里
        第二次读同一行通常直接命中缓存（同一版本戳），不会再开一次会话。这里返回**副本**
        （`list`/`dict`），多轮档的工具消费不会碰到缓存里的对象。
        """
        row = await schema_read.load_compiled_row(tenant_id, kb_id, ds_id)
        if row is None:
            return {"entity_types": [], "relation_types": [], "evidence": {},
                    "constraints": []}
        return {
            "entity_types": list(row["entity_types"]),
            "relation_types": list(row["relation_types"]),
            "evidence": dict(row["evidence"]),
            "constraints": list(row["constraints"]),
        }

    @staticmethod
    def _audit_entry(tenant_id, user_id, username, ip, ds_id, outcome: str,
                     request_params: dict) -> dict:
        """两类记录共用的一层壳 —— 只有 `outcome` 与 `request_params` 分叉。

        同一个 `action="data_source.ask"`：一次提问就是一条记录，成败都在这一条 stream 里，
        查询「谁问过这个源、问成了没有」不用去两张表里对时间。
        """
        return {
            "tenant_id": tenant_id,
            "user_id": _audit_user_id(user_id),
            "username": username,
            "ip": ip,
            "log_type": "TASK",
            "action": "data_source.ask",
            "outcome": outcome,
            "service_name": "knowledge_base",
            "resource": ResourceType.DATA_SOURCE.value,
            "resource_id": str(ds_id),
            "request_params": request_params,
        }

    @staticmethod
    def _audit(tenant_id, user_id, username, ip, ds_id, question, sql, row_count,
               elapsed_ms: int, extra: dict | None = None) -> None:
        """一条成功审计：谁、哪个租户、哪个源、什么问句、生成的 SQL、执行耗时、行数（spec §七）。

        `elapsed_ms` 只算**执行**那一段（与行数并列的那一项）：生成 SQL 的模型时间由
        llm-gateway 那侧计量，两笔账不混在一条记录里。

        `extra` **只给多轮档用**（`rounds` / `tool_calls`，来自生成那步的 `meta`）：
        单次档**不传** ⇒ `request_params` 的键与今天逐字节相同（一个键都不多）。
        """
        params: dict = {"question": question[:200], "sql": sql[:500],
                        "row_count": row_count, "elapsed_ms": elapsed_ms}
        if extra:
            params.update(extra)
        schedule_emit(Nl2SqlService._audit_entry(
            tenant_id, user_id, username, ip, ds_id, "SUCCESS", params,
        ))

    @staticmethod
    def _audit_failed(tenant_id, user_id, username, ip, ds_id, question, reason_code: str,
                      reason: str = "", *, sql: str | None = None,
                      rejected_sql: str | None = None,
                      extra: dict | None = None) -> None:
        """一条**失败**审计（`outcome="FAILED"`）：与成功那条同 `action`，但 `request_params`
        里没有 `row_count`/`elapsed_ms`（这趟没执行），换成 `reason_code`（哪一档）+ `reason`
        + 可选的 `sql`（执行失败那条）/ `rejected_sql`（guard 拦下那条）。

        ⚠️ guard 拒绝那条的**既有键（`request_params["rejected_sql"]` 与 `reason_code`）一个不少**
        —— 既有用例 `test_rejected_sql_leaves_a_failed_audit_entry` 断言的正是它们。

        `extra` 为 B 重试的审计扩展键（`_audit_extra` 产出）：未重试时传 None、既有键一个不动。
        """
        params: dict = {"question": question[:200], "reason_code": reason_code}
        if reason:
            params["reason"] = reason[:200]
        if sql:
            params["sql"] = sql[:500]
        if rejected_sql:
            params["rejected_sql"] = rejected_sql[:500]
        if extra:
            params.update(extra)
        schedule_emit(Nl2SqlService._audit_entry(
            tenant_id, user_id, username, ip, ds_id, "FAILED", params))

    def _schedule_metric_shadow(
        self, *, tenant_id: str, kb_id: str, data_source_id: str, question: str,
        entity_name: str, main_outcome: str, main_reason_code: str = "",
        main_row_count: int | None = None, main_elapsed_ms: int | None = None,
        main_cell: tuple[bool, object] = (False, None),
        username: str = "", evolution_run_id: str = "",
        record_evidence: bool = True, observe_only: bool = False,
        synthetic: bool = False,
    ) -> None:
        """调度一次影子对比；**对主回答零副作用**（开关/条件不满足直接 return）。

        合成流量、observe_only、`record_evidence=False` 都不采样：这些不是真实
        用户提问（或不该留任何痕），影子表也不该被它们冲淡。
        """
        if not config.NL2SQL_METRIC_SHADOW:
            return
        if synthetic or not record_evidence or observe_only:
            return
        if evolution_run_id or username == EVOLUTION_USERNAME:
            return
        if not kb_id or not data_source_id:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # 纯同步上下文（脚本/测试）不补后台 loop：直接跳过
            return
        try:
            task = loop.create_task(self._run_metric_shadow(
                tenant_id=tenant_id, kb_id=kb_id,
                data_source_id=data_source_id, question=question,
                entity_name=entity_name, main_outcome=main_outcome,
                main_reason_code=main_reason_code,
                main_row_count=main_row_count,
                main_elapsed_ms=main_elapsed_ms, main_cell=main_cell,
            ))
            _shadow_tasks.add(task)
            task.add_done_callback(_on_shadow_done)
        except Exception as exc:  # noqa: BLE001 —— 调度失败不影响回答
            logger.warning("[metric-shadow] 调度失败（已吞）: %s", exc)

    async def _run_metric_shadow(
        self, *, tenant_id: str, kb_id: str, data_source_id: str, question: str,
        entity_name: str, main_outcome: str, main_reason_code: str = "",
        main_row_count: int | None = None, main_elapsed_ms: int | None = None,
        main_cell: tuple[bool, object] = (False, None),
    ) -> None:
        """影子任务本体：读 schema → 命中 → 编译 → 执行 → 比较 → 落库。

        **所有异常都收口成一行记录**（或 warning），绝不冒泡；更不修改主结果。
        """
        base = {
            "tenant_id": tenant_id,
            "knowledge_base_id": kb_id[:64],
            # 请求体来的值必须按列宽截断，否则 INSERT 失败会被 record 吞掉、
            # 这条样本静默消失。
            "data_source_id": str(data_source_id or "")[:64],
            "question": str(question or "")[:500],
            "entity_name": (str(entity_name)[:255] if entity_name else None),
            "main_outcome": main_outcome,
            "main_reason_code": main_reason_code or None,
            "main_row_count": main_row_count,
            "main_elapsed_ms": main_elapsed_ms,
        }
        started_at = time.perf_counter()

        async def record(status: str, agreement: str, **extra) -> None:
            entry = {**base, "status": status, "agreement": agreement}
            entry.update(extra)
            await metric_shadow.record(entry)

        pick = None
        try:
            abstract = await schema_read.load_abstract_row(tenant_id, kb_id)
            if not abstract or abstract.get("status") != "active":
                await record("no_metric", "not_comparable",
                             scene={"reason": "no_active_abstract"})
                return
            metrics = (abstract.get("schema") or {}).get("metrics") or []
            if not isinstance(metrics, list):
                await record("no_metric", "not_comparable",
                             scene={"reason": "metrics_not_list"})
                return
            pick = metric_shadow.pick_shadow_metric(question, metrics)
            if pick.status == metric_shadow.PICK_NONE:
                await record("no_metric", "not_comparable",
                             scene={"reason": "no_match"})
                return
            if pick.status == metric_shadow.PICK_NOT_EXECUTABLE:
                await record(
                    "not_executable", "not_comparable",
                    metric_name=pick.name[:255] or None,
                    match_kind=pick.match_kind[:16] or None,
                    matched_term=pick.matched_term[:255] or None,
                    scene={"reason": "no_executable"},
                )
                return

            metric = pick.metric or {}
            metric_name = str(metric.get("name") or pick.name or "")[:255]
            metric_type = str((metric.get("executable") or {}).get("metric_type")
                              or "")[:16] or None
            target = await self._ds.query_config(tenant_id, data_source_id)
            if target is None:
                await record(
                    "compile_error", "not_comparable",
                    metric_name=metric_name or None, metric_type=metric_type,
                    match_kind=pick.match_kind[:16] or None,
                    matched_term=pick.matched_term[:255] or None,
                    scene={"reason": "no_readonly_creds"},
                )
                return
            source, cfg = target
            engine = str(cfg.get("engine") or "")
            if normalize_engine(engine) != "postgres":
                # 编译器目前只出 PostgreSQL；其他方言若硬跑，只会把「不支持」
                # 伪装成执行失败，系统性污染覆盖率。
                await record(
                    "compile_error", "not_comparable",
                    metric_name=metric_name or None, metric_type=metric_type,
                    match_kind=pick.match_kind[:16] or None,
                    matched_term=pick.matched_term[:255] or None,
                    scene={"reason": "unsupported_dialect", "engine": engine[:32]},
                )
                return
            forbidden_pairs = await _load_forbidden_pairs(
                tenant_id, kb_id, data_source_id)
            compiled_row = await schema_read.load_compiled_row(
                tenant_id, kb_id, data_source_id)
            scope = {
                str(item.get("name")): item for item in metrics
                if isinstance(item, dict) and item.get("name")
            }
            compiled = preflight(
                metric, scope=scope, key=str(metric.get("name") or ""),
                compiled_row=compiled_row, data_source_id=data_source_id,
                max_rows=config.NL2SQL_MAX_ROWS,
            )
            result = await execute_metric(
                compiled, source=source, cfg=cfg, engine=engine,
                max_rows=config.NL2SQL_MAX_ROWS,
                forbidden_pairs=forbidden_pairs,
            )
            # 影子延迟含 schema 读取/命中/编译/执行：报告要回答的是「灰度成本」，
            # 只算 execute 会低估。
            elapsed_ms = int((time.perf_counter() - started_at) * 1000)
            shadow_row_count = int(result.get("row_count") or 0)
            agreement = metric_shadow.compare_results(
                main_outcome=main_outcome,
                main_row_count=main_row_count,
                main_cell=main_cell,
                shadow_row_count=shadow_row_count,
                shadow_cell=metric_shadow.first_cell(result),
            )
            await record(
                "exec_ok", agreement,
                metric_name=metric_name or None, metric_type=metric_type,
                match_kind=pick.match_kind[:16] or None,
                matched_term=pick.matched_term[:255] or None,
                compiled_sql=compiled.sql[:4000],
                shadow_row_count=shadow_row_count,
                shadow_elapsed_ms=elapsed_ms,
                scene={
                    "additivity": metric.get("additivity"),
                    # 适配器列形状不一致：PG/MySQL/MSSQL 是 list[str]，
                    # ClickHouse/Influx 是 list[dict]；统一走 helper。
                    "columns": metric_shadow.column_names(result)[:10],
                },
            )
        except MetricCompileError as exc:
            picked_metric = (pick.metric or {}) if pick is not None else {}
            await record(
                "compile_error", "not_comparable",
                metric_name=str(picked_metric.get("name") or "")[:255] or None,
                scene={"reason": exc.code, "error": str(exc)[:500]},
            )
        except MetricExecutionRejected as exc:
            picked_metric = (pick.metric or {}) if pick is not None else {}
            await record(
                "exec_failed", "not_comparable",
                metric_name=str(picked_metric.get("name") or "")[:255] or None,
                scene={"reason": "rejected", "error": str(exc)[:500]},
            )
        except Exception as exc:  # noqa: BLE001 —— 影子绝不冒泡
            logger.warning("[metric-shadow] 执行异常（已吞）: %s", exc)
            await record(
                "exec_failed", "not_comparable",
                scene={"reason": "exception",
                       "error": f"{type(exc).__name__}: {str(exc)[:400]}"},
            )

    def _fail(self, tenant_id, user_id, username, ip, question, ds_id, reason_code,
              reason: str, *, audit_extra: dict | None = None, scene: dict | None = None,
              kb_id: str = "", entity_name: str = "",
              record_evidence: bool = True, synthetic: bool = False,
              evolution_run_id: str = "", observe_only: bool = False,
              t0: float | None = None, **extra) -> dict:
        """**失败出口唯一收口**：落一条失败审计 + 一条观测行，再返回 `_no_answer(...)` 同一形状。

        `extra` 原样透传给 `_no_answer`（`sql` / `rejected_sql` / `candidates` 等）；
        其中 `sql`/`rejected_sql` 同时进审计与观测（给诊断看）。

        `synthetic=True`（演化基准臂的合成流量：合法 run id **且**演化身份）：
        **跳过失败审计**，观测照写（诊断仍要看见基准样本）。由 `ask_data_source`
        用 `partial` 统一绑定；普通提问恒为 False、行为逐字节不变。

        `t0` 是 `ask_data_source` 入口的 `time.monotonic()`：观测 `total_ms`
        走端到端耗时；`None`（直接调用 / 旧调用方）则退成空列。

        ⚠️ `audit_extra` / `scene` / `kb_id` / `entity_name` / `synthetic` / `t0` 必须是
        **显式具名参数**、不能落进 `**extra` —— 那会把它一并传进 `_no_answer(**extra)`、
        把内部键泄漏进响应体。

        观测是**旁路**：`_audit_failed` 一字未动；`_observe` 落行的**库写失败**被
        `observe.schedule_record` 调度的 `_write` 吞掉（与审计 `schedule_emit` 同姿势），
        不影响返回值。⚠️ 吞的范围只到**写**为止 —— `_observe` 自身的装配（建 entry
        dict）与 `schedule_record` 的**调度**动作（如有运行 loop 时的 `loop.create_task`；
        无 loop 时的后台投递则另裹有 try/except）不在此承诺内。
        """
        if record_evidence:
            if not synthetic:
                self._audit_failed(tenant_id, user_id, username, ip, ds_id, question,
                                   reason_code, reason,
                                   sql=extra.get("sql"),
                                   rejected_sql=extra.get("rejected_sql"),
                                   extra=audit_extra)
            self._observe(tenant_id=tenant_id, kb_id=kb_id,
                          data_source_id=ds_id, question=question,
                          outcome="failed", reason_code=reason_code,
                          reason=reason, entity_name=entity_name,
                          sql=extra.get("sql"),
                          rejected_sql=extra.get("rejected_sql"),
                          total_ms=(int((time.monotonic() - t0) * 1000) if t0 else None),
                          precompile_violation=str((scene or {}).get("precompile_violation") or ""),
                          precompile_retried=bool((scene or {}).get("precompile_retried")),
                          scene=scene or {})
            # W3.3 M4：失败档影子对比（失败样本最有价值；开关默认关）。
            self._schedule_metric_shadow(
                tenant_id=tenant_id, kb_id=kb_id, data_source_id=ds_id,
                question=question, entity_name=entity_name,
                main_outcome="failed", main_reason_code=reason_code,
                main_row_count=None, main_elapsed_ms=None,
                username=username, record_evidence=record_evidence,
                evolution_run_id=evolution_run_id, observe_only=observe_only,
                synthetic=synthetic,
            )
        return self._no_answer(reason_code, reason, **extra)

    def _observe(self, *, tenant_id: str, kb_id: str, data_source_id: str, question: str,
                 outcome: str, reason_code: str = "", reason: str = "",
                 entity_name: str = "", sql: str | None = None,
                 rejected_sql: str | None = None, row_count: int | None = None,
                 elapsed_ms: int | None = None, total_ms: int | None = None,
                 precompile_violation: str = "", precompile_retried: bool = False,
                 scene: dict | None = None) -> None:
        """装配一条观测行 → `observe.schedule_record`（**测试打桩点 = `observe.schedule_record`**）。

        截断口径（设计 §3.1，**有意比审计宽**）：question 500 / reason 500 / sql·rejected_sql 1000。
        空串一律归 None（列可空，别把「无」写成空串）——**NOT NULL 列除外**：
        `data_source_id` 留空串（保住诊断分组键 `str(resource_id or "")` 的既有口径）。
        """
        observe.schedule_record({
            "tenant_id": tenant_id,
            "knowledge_base_id": kb_id,
            "data_source_id": data_source_id or "",
            "question": str(question or "")[:observe.MAX_QUESTION_CHARS],
            "outcome": outcome,
            "reason_code": reason_code or None,
            "reason": (str(reason or "")[:observe.MAX_REASON_CHARS]) or None,
            "entity_name": entity_name or None,
            "sql": (str(sql or "")[:observe.MAX_SQL_CHARS]) or None,
            "rejected_sql": (str(rejected_sql or "")[:observe.MAX_SQL_CHARS]) or None,
            "row_count": row_count,
            "elapsed_ms": elapsed_ms,
            "total_ms": total_ms,
            "precompile_violation": precompile_violation[:32] or None,
            "precompile_retried": bool(precompile_retried),
            "scene": scene or {},
        })


def _jsonable(value):
    """把驱动交回来的单元格转成 JSON 原生值。

    `Decimal` / `datetime` 是真实库里最常见的两种（计数、时间戳），**不是边缘情况**。
    整数型 Decimal 保持成 `int`（「有多少家」必须回数字 `32`，不是 `"32"`），
    其余 Decimal 落 `float`；日期时间走 ISO 串；UUID / bytes 等一律 `str()`。

    非有限 Decimal（`Infinity` / `-Infinity` / `NaN`）**先挡掉**：`int()` 会抛
    `OverflowError`，而那时查询**已经成功**了 —— 一个畸形单元格能把 200 变成 500；
    `float("nan")` 又不是合法 JSON。回 `str()` 至少是个能看见的值。
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, decimal.Decimal):
        if not value.is_finite():
            return str(value)
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    return str(value)


__all__ = ["Nl2SqlService"]
