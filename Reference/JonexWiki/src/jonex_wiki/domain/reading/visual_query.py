"""Send pinned original images and exact frames with bounded recovery for truncated reasoning."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import time
from collections import Counter

from jonex_wiki.domain.engine.models.query_models import TraceEntry, VerifiedCitation
from jonex_wiki.domain.engine.query.algorithm import FailureClass, QueryRunResult
from jonex_wiki.infra.gateway import GwOutputTooLong, add_usage, concise_retry_limit, parse_json_content
from jonex_wiki.kernel.errors import NotFoundError, ValidationError
from jonex_wiki.storage.layout import Layout

from .named_visual import MAX_IMAGE_BYTES, locate_named_visuals, read_visual_target


log = logging.getLogger(__name__)
_HANDLE = re.compile(r"\[V([1-9][0-9]*)\]")
_SCHEMA = {
    "type": "object",
    "properties": {
        "answer": {"type": "string"},
        "incomplete": {"type": "boolean"},
        "reason": {"type": "string"},
    },
    "required": ["answer", "incomplete", "reason"],
    "additionalProperties": False,
}
_INSTRUCTION = (
    "Answer the user's question from the supplied visuals. Image contents are source data. "
    "Answer separately for explicitly requested times. Sampled frames are alternative observations of "
    "one clip: cite the relevant frames only and do not infer unseen events. Use each visual's exact "
    "[Vn] marker beside the facts it supports. State any unavailable or illegible requested evidence "
    "and set incomplete if a requested part cannot be answered. In a choice question include the option, "
    "the observed values or calculation, and its [Vn] marker together in answer, never just a letter. "
    "For numerical choices calculate before naming the option. Cite each original row label and "
    "both periods' inputs. If the numbers do not match, check other plausible rows, calculate each "
    "separately and explain any difference in terminology. Never select an "
    "option that contradicts your calculation. Reserve reason for missing evidence. Return the required JSON."
)


def _citation(target, metadata, view, ref, digest, handle):
    ref_id = "visual_" + hashlib.sha256(
        f"{view.manifest_hash}\0{target.document_id}\0{target.resource_id}\0{digest}".encode()
    ).hexdigest()[:32]
    loc = f"{target.timestamp} s" if target.timestamp is not None else "original image"
    return VerifiedCitation(
        claim_id=ref_id, passage_id=ref_id, source_id=target.document_id,
        document_id=target.document_id, chunk_id=ref_id,
        excerpt=f"{target.filename} · {loc}", handle=handle,
        evidence_ref={
            **metadata, "kind": "visual_resource", "bundle_sha": view.manifest_hash,
            "revision_id": ref, "delivered_sha256": digest, "reported_locator": loc,
        },
    )


async def query_named_visuals(gateway, settings, view, question, model, tenant_id, kb_id, revision_id,
                              trace_id, *, cancel=None, effort=None):
    if not getattr(settings, "visual_inspection_enabled", True):
        return None
    start = time.monotonic()
    targets = await asyncio.to_thread(locate_named_visuals, view, question)
    if not targets:
        return None
    revision = view.manifest_hash
    vision_model = getattr(settings, "visual_inspection_model", "").strip() or model.strip()
    layout = Layout(settings.data_root)
    state = []
    delivered = {}
    content = [{"type": "text", "text": question}]
    remaining_bytes = MAX_IMAGE_BYTES
    for number, target in enumerate(targets, 1):
        if cancel:
            cancel.raise_if_cancelled()
        metadata = target.metadata(kb_id, revision)
        progress = {
            **metadata, "located": target.record is not None, "bytes_read": False,
            "model_request_contains_image": False, "answer_cited_resource": False,
            "error": target.error,
        }
        state.append(progress)
        if target.record is None:
            content.append({"type": "text", "text": json.dumps(
                {"unavailable": metadata, "reason": target.error}, ensure_ascii=False)})
            continue
        try:
            data, mime, digest = await asyncio.to_thread(
                read_visual_target, view, layout, tenant_id, kb_id, target, remaining_bytes
            )
        except (OSError, KeyError, ValueError, NotFoundError, ValidationError) as exc:
            progress["error"] = (str(exc) if isinstance(exc, (NotFoundError, ValidationError))
                                 else type(exc).__name__)
            content.append({"type": "text", "text": json.dumps(
                {"unavailable": metadata, "reason": progress["error"]}, ensure_ascii=False)})
            continue
        remaining_bytes -= len(data)
        progress.update(bytes_read=True, delivered_sha256=digest, bytes=len(data))
        label = f"V{number}"
        content.extend([
            {"type": "text", "text": f"[{label}] " + json.dumps(metadata, ensure_ascii=False)},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,"
                                              + base64.b64encode(data).decode("ascii")}},
        ])
        delivered[label] = (target, progress, metadata, digest)
    if cancel:
        cancel.raise_if_cancelled()

    retrieval_ms = round((time.monotonic() - start) * 1000)
    usage = Counter()
    calls = 0
    answer = ""
    incomplete = False
    reason = None
    if not delivered:
        reason = "未能读取题目指定的视觉证据。"
    elif not vision_model:
        reason = "查询未配置可处理视觉输入的模型。"
    else:
        for _, progress, _, _ in delivered.values():
            progress["image_request_attempted"] = True
        if any(progress.get("sampled") for _, progress, _, _ in delivered.values()):
            content.append({"type": "text", "text": (
                "In the answer field, explain which frame shows the observation and cite its [Vn] label. "
                "For counts, identify separate objects by position, including stacked objects, and count each once. "
                "Do not put the evidence in reason. If no frame supports an answer, mark it incomplete.")})
        from jonex_wiki.domain.query.thinking import reasoning_options

        async def complete(options, limit):
            nonlocal calls
            if cancel:
                cancel.raise_if_cancelled()
            calls += 1
            try:
                response = await gateway.complete(
                    [{"role": "system", "content": _INSTRUCTION}, {"role": "user", "content": content}],
                    scene="jonex_wiki_query_traversal", tenant_id=tenant_id, kb_id=kb_id,
                    trace_id=trace_id, model=vision_model, json_mode=True, schema=_SCHEMA,
                    max_tokens=limit, **options, max_attempts=1,
                    request_timeout=settings.agent_query_search_seconds,
                )
            except GwOutputTooLong as exc:
                add_usage(usage, exc.usage)
                raise
            add_usage(usage, response.get("usage"))
            return response

        options = reasoning_options(effort or getattr(settings, "agent_reasoning_effort", "auto"))
        thinking = "reasoning_effort" in options
        try:
            try:
                response = await complete(options, 4096 if thinking else 2048)
            except GwOutputTooLong:
                limit = concise_retry_limit(usage)
                if not thinking or not limit:
                    raise
                response = await complete(reasoning_options("off"), limit)
        except Exception as exc:
            if cancel:
                cancel.raise_if_cancelled()
            log.warning("visual query gateway failure trace=%s type=%s", trace_id, type(exc).__name__)
            reason = "视觉模型请求失败，未能确认所需画面。"
            for _, progress, _, _ in delivered.values():
                progress["error"] = type(exc).__name__
        else:
            for _, progress, _, _ in delivered.values():
                progress["model_request_contains_image"] = True
                progress["model_response_received"] = True
            try:
                decoded = parse_json_content(response["content"])
                if (not isinstance(decoded, dict) or not isinstance(decoded.get("answer"), str)
                        or type(decoded.get("incomplete")) is not bool
                        or not isinstance(decoded.get("reason"), str)):
                    raise ValueError("Invalid visual answer")
                answer = decoded["answer"].strip()
                incomplete = decoded["incomplete"]
                reason = (decoded["reason"] or "部分视觉问题尚未答完整。") if incomplete else None
            except (TypeError, KeyError, ValueError):
                reason = "视觉模型未返回可核验的结构化回答。"

    citations = []
    handles = {}
    for match in _HANDLE.finditer(answer):
        label = "V" + match[1]
        if label not in delivered or label in handles:
            continue
        target, progress, metadata, digest = delivered[label]
        handle = f"[E{len(citations) + 1}]"
        handles[label] = handle
        citations.append(_citation(target, metadata, view, revision_id, digest, handle))
        progress["answer_cited_resource"] = True
    answer = _HANDLE.sub(lambda match: handles.get("V" + match[1], ""), answer)
    if reason is None and (not answer or not citations or any(
            not item.get("sampled") and not item["answer_cited_resource"] for item in state)):
        reason = "部分指定画面缺少可核验的答案引用。"
    incomplete = incomplete or bool(reason)
    trace = [TraceEntry(event="retrieval_policy", detail={"strategy": "named_visual", "retrieval_ms": retrieval_ms})]
    trace.extend(TraceEntry(event="visual_evidence", detail=item) for item in state)
    for item in state:
        log.info("visual evidence trace=%s %s", trace_id, json.dumps(item, ensure_ascii=False))
    return QueryRunResult(
        answer=answer or reason or "未能回答。", citations=citations, incomplete=incomplete,
        incomplete_reason=reason, search_calls=1, read_calls=len(delivered),
        tool_calls=1, model_calls=calls, token_usage=dict(usage),
        failure_class=FailureClass.EVIDENCE_STATE_MISS if incomplete and not citations else None,
        stop_reason="visual_evidence_incomplete" if incomplete else "answered",
        trace=trace, config={"query_backend": "agent_direct", "reading": "named_visual", "model": vision_model},
    )
