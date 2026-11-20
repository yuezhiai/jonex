# -*- coding: utf-8 -*-
"""[jonex] A18 前置段：jxa 全量 chunk 灌 LightRAG + 读回校验。

自 raganything/service/task_manager.py L3604-3795 搬迁（P1）。
行为逐字不变；仅触点改写：self._http_client → deps.http_client，
ns token 定义改从本包 nstoken 取（原为 raganything.pipeline.stages）。
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Optional

from .deps import CompileDeps
from .nstoken import inject_ns_token as _inject_ns_token
from .sanitize import _fragment_piece_form, _fragments_match_content, _sanitize_for_dedupe
from .table_context import (
    _parse_anchor_kv,
    _table_context_items_from_chunks,
    _write_table_context,
)

logger = logging.getLogger(__name__)


def _content_readable_under_records(
    expected: str, record_sanitized: set, record_contents: dict,
) -> bool:
    """success 锚没有逐条落地时，**内容**是否仍可读（合并/重切场景的容忍判据）。

    现场（2026-10-20，05_集团汇总…md）：文本块打包把相邻块并成一条读回记录，
    锚 1 消失、内容并在锚 2 的记录里；旧口径「success 锚必须逐条落地」据此把
    整次本体抽取判失败，且任务中心侧不会收口 → 编译子任务永久 running。
    锚是**定位**，内容才是**证据**：内容可在（精确或作为某条记录的子串，或
    反向分片覆盖）就不算丢数据；内容读不到仍然响亮失败。
    """
    key = _sanitize_for_dedupe(expected).strip()
    if not key:
        return True
    if key in record_sanitized:
        return True
    for contents in record_contents.values():
        pieces = [p for p in (_fragment_piece_form(c) for c in contents) if p]
        if any(key in p for p in pieces):
            return True
        # 反向分片：读回的是期望内容的碎片，且合计覆盖期望内容（同 duplicated 口径）
        if pieces and all(p in key for p in pieces) and sum(len(p) for p in pieces) >= len(key):
            return True
    return False


async def ingest_engine_chunks(deps: CompileDeps, task, chunks: list) -> None:
    """把平台随任务带来的 jxa 全量 chunk 灌入 LightRAG 并做读回校验。

    步骤（顺序重要）：
      1. 锚校验：`doc=/tenant=/kb=` 三元与任务一致；不符 ⇒ 抛（错锚会静默读回空）。
      2. **先合成表格存档**（用**原始** content、`_inject_ns_token` 之前）；
         **恒写档**：无表格片 ⇒ 覆盖写空列表（消「旧档回放 + P0-b 闸门误杀」）。
      3. 逐条灌库：空 content 跳过计数；`_inject_ns_token` 注入 → `upload_text`
         （条级重试 3 次指数退避，env `RAG_ONTOLOGY_INGEST_UPLOAD_RETRIES`）。
      4. 等全量终态：`batch_track_status` 只作**结束时机**——orphan 释放
         （empty=True）与 failed 轨**都不构成放行/判死**（真伪交读回裁决）；
         等待异常也只是 warning。
      5. 读回校验（唯一裁决；**按条 status 分流**，补充波定稿）：
         读回通道（列表端点）剥 ns marker ⇒ 全部比对用**注入前内容**；
         `success` ⇒ 该锚必须落地（重切场景锚继承，成立）；
         `duplicated` ⇒ 该内容必须可读——内容门保证「同 sanitize 内容在
         工作区仅一条记录、锚=首推锚」，跨代旧锚场景锚可能漂移，故按
         内容面容忍，另补分片形态（超限片重切后「全片」不再逐条在场）；
         若该内容不可读且无合格分片（同锚异内容被拒 ⇒ 静默陈旧）⇒ 抛；
         未知状态 ⇒ 锚或内容任一在场。canary 条件比对保留：锚恰 1 条
         记录者内容须等于本地提交内容（sanitize 后）。

    任何失败一律 raise（worker 的 `_fail_task` 落 FAILED + error_message）。
    """
    document_id = task.document_id or ""
    if not chunks or not document_id:
        raise RuntimeError(
            f"[jonex][A18] engine_chunks 前置段输入不完整: "
            f"doc={document_id!r} chunks={len(chunks or [])}"
        )

    # 1. 锚校验
    for chunk in chunks:
        kv = _parse_anchor_kv(chunk.get("file_source") or "")
        if (
            kv.get("doc") != document_id
            or kv.get("tenant") != task.tenant_id
            or kv.get("kb") != task.kb_id
        ):
            raise RuntimeError(
                "[jonex][A18] engine_chunks 锚校验失败（doc/tenant/kb 与任务不一致）: "
                f"chunk={kv.get('chunk')} doc={kv.get('doc')!r} "
                f"tenant={kv.get('tenant')!r} kb={kv.get('kb')!r}；任务 "
                f"doc={document_id!r} tenant={task.tenant_id!r} kb={task.kb_id!r}"
            )

    # 2. 合成表格存档（原始 content）并恒写档
    table_items = _table_context_items_from_chunks(chunks)
    if _write_table_context(task, table_items) is None:
        raise RuntimeError(
            f"[jonex][A18] 表格上下文存档写入失败（doc={document_id}）"
            "——含表格片文档无档会被 P0-b 闸门硬失败，拒绝带缺档继续"
        )
    logger.info(
        "[jonex][A18] 表格上下文存档已合成 %d 条（含空档）: doc=%s",
        len(table_items), document_id,
    )

    # 3. 逐条灌库（条级重试，指数退避）

    upload_retries = max(1, int(os.getenv("RAG_ONTOLOGY_INGEST_UPLOAD_RETRIES", "3")))
    track_ids: set = set()
    original_by_anchor: dict = {}  # 锚 → 原始内容（读回通道剥 ns marker，比对一律用注入前内容）
    file_source_by_anchor: dict = {}  # 锚 → 原始 file_source（读回仍缺时按原锚重推）
    # 读回裁决期望（按条 status 分流的三个桶；补充波定稿）：
    require_anchor: dict = {}     # success 条 ⇒ 锚必须落地（值=原始内容，报错抽样用）
    require_content: dict = {}    # duplicated 条 ⇒ sanitize 内容可读或该条锚为分片形态（值=锚集合）
    require_either: dict = {}     # 未知状态兜底 ⇒ 锚或内容任一在场（值=内容键）
    skipped_empty = 0
    for chunk in chunks:
        content = chunk.get("content") or ""
        file_source = chunk.get("file_source") or ""
        if not content.strip():
            skipped_empty += 1
            continue
        anchor = _parse_anchor_kv(file_source).get("chunk") or ""
        pushed = _inject_ns_token(content, task.tenant_id, task.kb_id, document_id)
        content_key = _sanitize_for_dedupe(content)  # 读回剥 marker ⇒ 键用注入前内容
        original_by_anchor.setdefault(anchor, content)
        file_source_by_anchor.setdefault(anchor, file_source)

        last_err: Optional[Exception] = None
        res = None
        for attempt in range(1, upload_retries + 1):
            try:
                res = await deps.http_client.upload_text(
                    pushed, file_source, tenant_id=task.tenant_id, kb_id=task.kb_id,
                )
                if getattr(res, "track_id", ""):
                    track_ids.add(res.track_id)
                last_err = None
                break
            except Exception as e:  # noqa: BLE001
                last_err = e
                if attempt < upload_retries:
                    await asyncio.sleep(2 ** (attempt - 1))
        if last_err is not None:
            raise RuntimeError(
                f"[jonex][A18] chunk 灌库失败（doc={document_id} chunk={anchor}，"
                f"重试 {upload_retries} 次）: {last_err}"
            ) from last_err

        status = (getattr(res, "status", "") or "") if res is not None else ""
        if status == "duplicated":
            require_content.setdefault(content_key, set()).add(anchor)
        elif status == "success":
            require_anchor[anchor] = content
        else:
            require_either[anchor] = content_key
    logger.info(
        "[jonex][A18] 灌库完成: doc=%s pushed=%d skipped_empty=%d tracks=%d"
        "（require_anchor=%d require_content=%d require_either=%d）",
        document_id, len(original_by_anchor), skipped_empty, len(track_ids),
        len(require_anchor), len(require_content), len(require_either),
    )

    # 4. 等全量终态（batch 底座；empty/failed 不作真伪结论，只影响结束时机）
    if track_ids:
        try:
            terminal, pending = await deps.http_client.batch_track_status(
                sorted(track_ids),
                tenant_id=task.tenant_id, kb_id=task.kb_id,
                max_wait_seconds=float(os.getenv("RAG_ONTOLOGY_INGEST_WAIT_SEC", "1800")),
                per_track_timeout_seconds=float(
                    os.getenv("RAG_ONTOLOGY_INGEST_PER_TRACK_SEC", "900")
                ),
            )
            logger.info(
                "[jonex][A18] 轨道等待结束: doc=%s terminal=%d pending=%d"
                "（orphan 释放与 failed 均不作真伪结论，交读回裁决）",
                document_id, len(terminal), len(pending),
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "[jonex][A18] 轨道等待异常，直接进读回校验: doc=%s err=%s",
                document_id, e,
            )

    # 5. 读回校验（唯一裁决；缺条目时**先重试几轮**——LightRAG 的 chunk 列表是
    #    最终一致的，轨道终态不保证列表端点立刻可见；现场 2026-10-20 就撞到
    #    「5 条只读到 4 条」的瞬时缺口，几秒后第 5 条出现。）
    readback_attempts = max(1, int(os.getenv("RAG_ONTOLOGY_READBACK_ATTEMPTS", "3")))
    readback_delay = max(0.0, float(os.getenv("RAG_ONTOLOGY_READBACK_RETRY_SEC", "5")))

    def _evaluate_readback(readback):
        records = [r for r in ((readback or {}).get("chunks") or []) if isinstance(r, dict)]
        record_anchors: set = set()
        record_sanitized: set = set()
        record_contents: dict = {}
        for rec in records:
            anchor = _parse_anchor_kv(rec.get("file_path") or "").get("chunk")
            content = rec.get("content") or ""
            # 无锚记录也计入 record_sanitized（内容门全局语义，内容在场即证据）
            record_sanitized.add(_sanitize_for_dedupe(content))
            if not anchor:
                continue
            record_anchors.add(anchor)
            record_contents.setdefault(anchor, []).append(content)

        missing_anchors: list = []
        merged_anchors: list = []
        for anchor, content in require_anchor.items():
            if anchor in record_anchors:
                continue
            if _content_readable_under_records(content, record_sanitized, record_contents):
                merged_anchors.append(anchor)
            else:
                missing_anchors.append(anchor)
        missing_anchors.sort()
        merged_anchors.sort()
        missing_contents = sorted(
            key[:48] for key, anchors in require_content.items()
            if key not in record_sanitized
            and not _fragments_match_content(key, anchors, record_contents)
        )
        missing_either = sorted(
            a for a, key in require_either.items()
            if a not in record_anchors and key not in record_sanitized
        )
        return (records, missing_anchors, merged_anchors,
                missing_contents, missing_either, record_contents)

    async def _read_back_loop(attempts: int, delay: float):
        result = ([], [], [], [], [], {})
        for attempt in range(1, attempts + 1):
            readback = await deps.http_client.get_document_chunks(
                document_id, tenant_id=task.tenant_id, kb_id=task.kb_id,
            )
            result = _evaluate_readback(readback)
            records, missing_anchors, _merged, missing_contents, missing_either, _rc = result
            if not (missing_anchors or missing_contents or missing_either):
                return result
            if attempt < attempts:
                logger.warning(
                    "[jonex][A18] 读回缺条目，%.1fs 后重试（%d/%d）: doc=%s "
                    "锚缺=%s 内容缺=%s 未知=%s 记录数=%d",
                    delay, attempt, attempts, document_id,
                    missing_anchors[:5], missing_contents[:3], missing_either[:5],
                    len(records),
                )
                if delay > 0:
                    await asyncio.sleep(delay)
        return result

    result = await _read_back_loop(readback_attempts, readback_delay)
    records, missing_anchors, merged_anchors, missing_contents, missing_either, record_contents = result

    # 5a. 读回仍缺 success 锚 → **按原锚重推一次再读回**。
    #     现场 2026-10-21：首次 upload 返回 success，但读回 5/6（锚 '0' 缺席），
    #     重试 10s 仍无；用户手动重试时系统重新上传该条（upload 又返回 success）
    #     后才可读。说明「upload success」不等于「已持久化可见」——只等读回
    #     救不回来，必须重推缺失锚。重推失败不额外抛，最终仍按缺失判失败。
    repush_enabled = os.getenv("RAG_ONTOLOGY_REPUSH_ENABLED", "1").lower() not in (
        "0", "false", "no", "off")
    repush_anchors = [
        a for a in missing_anchors
        if repush_enabled and a and a in require_anchor
        and a in file_source_by_anchor
    ]
    if repush_anchors:
        logger.warning(
            "[jonex][A18] 读回仍缺 success 锚，按原锚重推 %d 条后重读: doc=%s anchors=%s",
            len(repush_anchors), document_id, repush_anchors[:5],
        )
        repush_tracks: set = set()
        for anchor in repush_anchors:
            try:
                pushed = _inject_ns_token(
                    require_anchor[anchor], task.tenant_id, task.kb_id, document_id)
                res = await deps.http_client.upload_text(
                    pushed, file_source_by_anchor[anchor],
                    tenant_id=task.tenant_id, kb_id=task.kb_id,
                )
                track_id = getattr(res, "track_id", "")
                if track_id:
                    repush_tracks.add(track_id)
            except Exception as exc:  # noqa: BLE001 —— 重推是补救，最终判据仍是读回
                logger.warning(
                    "[jonex][A18] 缺失锚重推失败（按缺失继续判）: doc=%s anchor=%s err=%s",
                    document_id, anchor, exc,
                )
        if repush_tracks:
            try:
                await deps.http_client.batch_track_status(
                    sorted(repush_tracks),
                    tenant_id=task.tenant_id, kb_id=task.kb_id,
                    max_wait_seconds=float(os.getenv("RAG_ONTOLOGY_REPUSH_WAIT_SEC", "120")),
                    per_track_timeout_seconds=float(
                        os.getenv("RAG_ONTOLOGY_REPUSH_TRACK_SEC", "60")),
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "[jonex][A18] 缺失锚重推轨道等待异常，直接重读: doc=%s err=%s",
                    document_id, exc,
                )
        result = await _read_back_loop(readback_attempts, readback_delay)
        records, missing_anchors, merged_anchors, missing_contents, missing_either, record_contents = result

    if merged_anchors:
        logger.warning(
            "[jonex][A18] success 锚未逐条落地但内容可读（合并/重切），容忍 %d/%d 条: "
            "doc=%s anchors=%s",
            len(merged_anchors), len(require_anchor), document_id, merged_anchors[:5],
        )
    if missing_anchors or missing_contents or missing_either:
        raise RuntimeError(
            f"[jonex][A18] 读回校验失败：doc={document_id} "
            f"success 锚缺席 {len(missing_anchors)}/{len(require_anchor)}"
            f"（示例 {missing_anchors[:5]}）；"
            f"duplicated 内容不可读 {len(missing_contents)}/{len(require_content)}"
            f"（示例 {missing_contents[:3]}）；"
            f"未知状态未落地 {len(missing_either)}/{len(require_either)}"
            f"（示例 {missing_either[:5]}）；读回记录数={len(records)}"
        )

    # 5b. canary（T1-④ 实测「sanitize 后保真」⇒ 采纳；两侧均按注入前内容的
    # sanitize 后 strip 比对——读回通道剥 ns marker）
    canary_failures = []
    for anchor, contents in record_contents.items():
        expected = original_by_anchor.get(anchor)
        if expected is None or len(contents) != 1:
            continue
        record_key = _sanitize_for_dedupe(contents[0]).strip()
        expected_key = _sanitize_for_dedupe(expected).strip()
        # 精确相等 = 原样；任一方向包含 = 合并/重切（内容仍在，不是重建残留）。
        # 只有「互不包含」才是疑似旧内容残留 —— 保留原来那类响亮失败。
        if not (
            record_key == expected_key
            or expected_key in record_key
            or record_key in expected_key
        ):
            canary_failures.append(anchor)
    if canary_failures:
        raise RuntimeError(
            f"[jonex][A18] canary 校验失败：锚恰 1 条记录但内容与本地注入不一致，"
            f"doc={document_id} anchors={canary_failures[:5]}"
            "（疑似 rebuild 重叠锚旧内容残留）"
        )
