"""core 引擎 query 分支接线（§6.3）。

旧 dev 的 BundleReader/search/synthesize 同步查询替换为后台异步：
resolve_published 锁 bundle_sha → ArtifactStoreAdapter.open_revision →
LLMWikiV1Engine.query → query_tasks.result。
"""
from contextlib import nullcontext
import json
import logging
import time
from typing import Any

from jonex_wiki.adapters.artifact_store import ArtifactStoreAdapter
from jonex_wiki.adapters.bundle_view import read_revision_header
from jonex_wiki.adapters.cancel import CancelPortAdapter
from jonex_wiki.adapters.model_port import ModelPortAdapter
from jonex_wiki.domain.engine.compile.engine import LLMWikiV1Engine
from jonex_wiki.kernel.errors import NotFoundError, QueryFollowupError
from jonex_wiki.kernel.runtime_env import runtime_environment
from jonex_wiki.storage.layout import Layout
from jonex_wiki.storage.models import QueryTaskRow
from jonex_wiki.storage.repos import QueryTaskRepo

log = logging.getLogger(__name__)
_MAX_PREVIOUS_QUESTION_CHARS = 512


async def resolve_previous_question(session, *, tenant_id: str, kb_id: str,
                                    query_id: str, bundle_sha: str | None) -> str:
    """Read only the previous question and version, never its result."""
    if not isinstance(query_id, str) or not query_id.startswith("qry-") or len(query_id) > 64:
        raise QueryFollowupError()
    row = await QueryTaskRepo().completed_question(
        session, tenant_id=tenant_id, kb_id=kb_id, query_id=query_id,
        max_chars=_MAX_PREVIOUS_QUESTION_CHARS,
    )
    if row is None or not row[0].strip() or not row[1]:
        raise QueryFollowupError()
    question, previous_bundle = row
    if previous_bundle != bundle_sha:
        raise QueryFollowupError(publication_changed=True)
    return question.strip()


def _dump_citations(citations) -> list:
    out = []
    for c in citations:
        if hasattr(c, "model_dump"):
            out.append(c.model_dump(mode="json"))
        elif isinstance(c, dict):
            out.append(c)
        else:
            out.append(str(c))
    return out


# [jonex] 平台侧「检索链路」公开投影（Jonex /search/jonex_wiki 的 reasoning 数据源）。
#
# 原始 QueryRunResult.trace 是内部审计事件流（query_budget_exhausted /
# model_stopped_incomplete ...），detail 可能携带模型中间产物；而平台会把推理链落库
# 并回给前端，所以出网必须经白名单：只放行「检索/阅读轨迹」事件，且只保留公开字段。
# 新增事件必须在此显式登记，未登记的一律丢弃（默认关闭，而不是默认放行）。
_PUBLIC_TRACE_FIELDS = {
    "query_constraint_policy": ("policy", "automatic_answer_replacement",
        "natural_language_coverage", "mentioned_document_ids"),
    'query_images_used': ('count',),
    "image_tool_result": ("tool", "status", "total", "query", "asset_id", "read_id", "delivered_sha256", "actual_image_delivered"),
    "retrieval_policy": ("strategy", "retrieval_ms"),
    "visual_evidence": ("filename", "resource_kind", "document_id", "resource_id",
        "requested_seconds", "sampled", "reference_url", "located", "bytes_read", "bytes",
        "image_request_attempted", "model_request_contains_image", "model_response_received",
        "answer_cited_resource",
        "delivered_sha256", "error"),
    "evidence_checklist": ("items", "source"),
    "adaptive_reasoning": ("reason", "requested_effort", "status", "reasoning_tokens"),
    "search_progress": ("replans", "stopped_after_repeat"),
    "query_read_reuse": ("progress_source_reads_reused", "native_table_verifications_reused",
                         "agent_reads_skipped", "composition_calls"),
    "indexed_evidence_preflight": ("passages",),
    "retrieval_entry": ("strategy", "paths", "navigation_paths", "semantic", "graph_used",
        "named_document_ids", "named_source_paths", "semantic_applied_paths"),
    "source_read_alias": ("requested_path", "resolved_path", "basis", "support"),
    # wiki_search: query + 候选前沿；wiki_read: 实读路径；表格读: 结果计数
    "tool_result": (
        "tool", "query", "paths", "candidate_paths", "frontier_paths",
        "count", "success", "cached", "table_id", "status", "cells", "has_more",
        "operation", "matched_count",
        "graph_candidate_paths", "graph_revision", "graph_backend", "table_candidate_paths",
    ),
    "reading_material_delivered": ("path", "source_id", "unit_id", "unit_kind",
        "selected_level", "pages", "page_count", "truncated", "whole_unit", "body_bytes"),
    "reading_material_budget_limited": ("path", "source_id", "unit_id", "unit_kind", "reason"),
    "table_material_too_large": ("tool", "source_id", "table_id", "unit_kind",
        "reason", "body_bytes", "citation_count"),
    "table_tool_normalized_to_table": ("tool", "source_id", "table_id", "body_bytes", "citation_count"),
    "table_problem_coverage_validated": ("table_id", "literal", "combine", "branches", "coverage"),
    "table_tool_normalized_to_workbook": ("tool", "source_id", "table_id", "body_bytes", "citation_count"),
    "search_rewritten": ("from", "to"),
    "search_constraints_preserved": ("terms", "query"),
    "unread_frontier_recovery": ("reason", "paths", "limit"),
    "located_rows_recovery": ("reason", "scopes", "coverage", "match_limit"),
    "source_evidence_read": ("paths", "kind"),
    # keep-and-search-v1：claim 未准入的生成页读取时，回挂其原始来源区间
    "evidence_fallback_read": ("paths", "kind", "generated_claim", "spans"),
    "read_repeated": ("paths", "of_step"),
    "chapter_forced_navigation": ("paths", "from", "page_numbers"),
}
_PUBLIC_TRACE_MAX_ENTRIES = 240
_PUBLIC_TRACE_MAX_STRING = 300
_PUBLIC_TRACE_MAX_LIST = 40


def _public_trace_value(value: Any) -> Any:
    """递归截断一个公开字段值，保证出网体积有界。"""
    if isinstance(value, str):
        return value[:_PUBLIC_TRACE_MAX_STRING]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (list, tuple)):
        return [_public_trace_value(item) for item in list(value)[:_PUBLIC_TRACE_MAX_LIST]]
    if isinstance(value, dict):
        return {str(key): _public_trace_value(item)
                for key, item in list(value.items())[:20]}
    return str(value)[:_PUBLIC_TRACE_MAX_STRING]


def _dump_public_trace(trace) -> list:
    """把引擎内部 trace 投影成平台可落库的「检索链路」（白名单 + 有界）。"""
    out: list = []
    for entry in trace or []:
        event = str(getattr(entry, "event", "") or "")
        allowed = _PUBLIC_TRACE_FIELDS.get(event)
        if not allowed:
            continue
        detail = getattr(entry, "detail", None)
        if not isinstance(detail, dict):
            detail = {}
        if event == "query_read_reuse":
            detail = {key: value for key in allowed
                      if type(value := detail.get(key)) is int and value >= 0}
            if not detail:
                continue
        out.append({
            "event": event,
            "detail": {key: _public_trace_value(detail[key])
                       for key in allowed if key in detail},
        })
        if len(out) >= _PUBLIC_TRACE_MAX_ENTRIES:
            break
    return out


def _dump_spans(spans) -> list:
    """CR-TRACE-002 公开 span（tool/model/step/synthesis/evidence）。

    该契约本身保证 input_summary/result_summary/evidence 只含公开信息（不含 prompt、
    凭据、正文全文、CoT），event_type 是内部提示位、序列化前剥掉。
    """
    out: list = []
    for span in spans or []:
        try:
            out.append(span.model_dump(mode="json", exclude={"event_type"}))
        except Exception:  # noqa: BLE001 — span 形状异常不得影响查询结果
            continue
    return out


def create_query_runner(session_factory, settings, layout: Layout, gw, executor=None):
    engine = LLMWikiV1Engine()

    async def runner(row: QueryTaskRow, *, thinking_mode: str | None = None,
                     trace_id: str | None = None) -> dict:
        start = time.monotonic()
        tenant_id, kb_id = row.tenant_id, row.kb_id
        cancel = CancelPortAdapter(executor, row.query_id) if executor else None

        # The options contain only the server-bound prior task ID. Revalidate
        # the reference before executing a queued task against its pinned Bundle.
        options_path = layout.kb_dir(tenant_id, kb_id) / "query-options" / (row.query_id + ".json")
        query_options = json.loads(options_path.read_text()) if options_path.is_file() else {}
        previous_query_id = query_options.get("previous_query_id")
        previous_question = None
        version_guard = layout.version_lock(tenant_id, kb_id) if previous_query_id is not None else nullcontext()
        from jonex_wiki.domain.source_visibility import bundle_document_ids, ensure_sources_visible, ensure_current_facts
        async with version_guard, session_factory() as session:
            published = (layout.versions_dir(tenant_id, kb_id, row.bundle_sha)
                         if row.bundle_sha else layout.resolve_published(tenant_id, kb_id))
            if previous_query_id is not None:
                active = layout.resolve_published(tenant_id, kb_id)
                if not row.bundle_sha or not active or active.name != row.bundle_sha or not active.is_dir():
                    raise QueryFollowupError(publication_changed=True)
                previous_question = await resolve_previous_question(
                    session, tenant_id=tenant_id, kb_id=kb_id,
                    query_id=previous_query_id, bundle_sha=row.bundle_sha,
                )
            if published is None or not published.is_dir():
                raise NotFoundError(f"知识库 {kb_id} 无已发布 bundle")
            ensure_current_facts(layout, tenant_id, kb_id, published)
            bundle_sha = published.name
            await ensure_sources_visible(session, tenant_id, kb_id, published)

        # 2) ports
        store = ArtifactStoreAdapter(layout, tenant_id=tenant_id, kb_id=kb_id)
        model = ModelPortAdapter(gw, scene=None, tenant_id=tenant_id, kb_id=kb_id)

        # 3) revision + request（dict 形状,engine.query 兼容）。
        #    bundle_key 用目录哈希（版本目录名）；revision_id 用 core 内容派生身份
        #    （revision.json.revision_id = rev_*），与 decode_previous_files 一致。
        core_revision_id = bundle_sha
        try:
            core_revision_id = read_revision_header(published).get("revision_id") or bundle_sha
        except (OSError, ValueError):
            pass
        revision = {
            "bundle_key": bundle_sha,
            "context_id": kb_id,
            "tenant_id": tenant_id,
            "id": core_revision_id,
            "revision_id": core_revision_id,
            "status": "active",
        }
        request = {"question": row.question}

        # 4) Agent reads the pinned publication directly.
        environment = settings.runtime_env()
        if query_options.get("query_context"):
            request["query_context"] = query_options["query_context"]
        from jonex_wiki.adapters.query_progress import QueryProgressAdapter
        from jonex_wiki.kernel.query_progress import query_progress
        ports = {"store": store, "model": model}
        from jonex_wiki.adapters.claims_query import ClaimsQueryExecutor
        request['run_id'] = row.query_id
        from jonex_wiki.domain.query.thinking import agent_effort
        mode = thinking_mode or query_options.get("thinking_mode")
        ports['agent_direct'] = ClaimsQueryExecutor(gw, settings, effort=agent_effort(mode) if mode else None)
        async with QueryProgressAdapter(session_factory, tenant_id, row.query_id) as progress:
            with runtime_environment(environment), query_progress(progress.record):
                result = await engine.query(
                    request, revision, ports, cancel=cancel,
                    **({"trace_id": trace_id} if trace_id else {}),
                    **({"previous_question": previous_question} if previous_question is not None else {}),
                )
        result.config["retrieval_strategy"] = result.config.get("query_backend", "claims_evidence")

        from jonex_wiki.adapters.bundle_view import DirectoryBundleView
        from jonex_wiki.domain.engine.query.media import attach_media, present_selected_images
        citations = attach_media(_dump_citations(result.citations), DirectoryBundleView(
            tenant_id=tenant_id, context_id=kb_id, revision_dir=published), row.question, result.answer)
        out = {
            "answer": present_selected_images(result.answer, citations),
            "citations": citations,
            "unverified_citations": list(result.unverified_citations),
            "incomplete": result.incomplete,
            "incomplete_reason": result.incomplete_reason,
            "recovery_notes": result.recovery_notes,
            "search_calls": result.search_calls,
            "read_calls": result.read_calls,
            "tool_calls": result.tool_calls,
            "model_calls": result.model_calls,
            "stop_reason": result.stop_reason,
            "token_usage": dict(result.token_usage or {}),
            "config": dict(result.config or {}),
            # [jonex] 平台侧检索链路：内部 trace 经白名单投影 + 公开 span 时间线。
            # 两者都在平台侧按需消费（/search/jonex_wiki 的 reasoning / turns）。
            "trace": _dump_public_trace(result.trace),
            "spans": _dump_spans(getattr(result, "spans", None)),
            "request_id": row.query_id,
            "bundle_sha": bundle_sha,
            # Conservative scope for replaying an answer after source removal:
            # an Agent can inspect any source in its pinned Bundle, even when
            # it does not emit a successfully verified citation. Avoid silently
            # truncating this set, which would make replay checks unsound.
            "source_document_ids": (sorted(bundle_document_ids(published))
                                    if len(bundle_document_ids(published)) <= 10000 else None),
            "latency_ms": int((time.monotonic() - start) * 1000),
        }
        ensure_current_facts(layout, tenant_id, kb_id, published)
        log.info("query done kb=%s sha=%s latency_ms=%d", kb_id, bundle_sha, out["latency_ms"])
        return out

    return runner
