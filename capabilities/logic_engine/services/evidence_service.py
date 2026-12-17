"""证据物化：把冻结输入副本读成事实观测，证据资格在**写入时**算好（执行计划 §9 R7）。

为什么单独成服务而不是塞进执行循环：物化是 job 的一个独立阶段
（`materializing_evidence`）。它失败之后要能按**同一份 snapshot** 重试，且不得重新
分类、重新复制输入或重新选规则版本 —— 那三件事在捕获阶段就冻完了。

幂等判据只有一条：这份快照里已经有该输入的观测，就直接复用。
表是 append-only，`(snapshot_id, document_input_id, fact_path, observation_ordinal)`
是唯一索引，写第二遍必然冲突，也没有第二遍的意义。
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import func, select

from jonex_core.common.database import get_db_session
from jonex_core.common.object_storage import get_object_storage_for

from ..evidence import check_eligibility, merge_eligibility, next_ordinal, qualified_from_verdict
from ..fact_derivation import DERIVED_CONFIDENCE, derive
from ..models.review_ledger import LogicFactObservation
from ..reader import READER_PROFILE_HASH, ReaderResult, _coerce
from ..reader_profiles import VLM_READER_PROFILE, read_document
from ..ruleset_eval import FactObservation
from ..semantic_extract import SEMANTIC_READER_PROFILE, extract_facts

#: 输入副本并发预取上限（纯 I/O；逐份串行取会让多文档批次白等）
logger = logging.getLogger(__name__)

CONCURRENCY_ENV = "LOGIC_REVIEW_CONCURRENCY"

#: 一轮里最多多少份文档可以触发模型补抽。超限不再调模型（文档照常按已抽到的事实求值，
#: 缺什么走 missing_fact 的处置），宁可多要人工复核，也不让一批几百分文档把网关打挂。
LLM_BUDGET_ENV = "LOGIC_LLM_GAP_DOCUMENT_BUDGET"
DEFAULT_LLM_BUDGET = 50


def resolve_llm_budget() -> int:
    """本轮允许多少份文档触发模型补抽（负数/非法值按 0 处理：显式要求不补抽）。"""
    try:
        return max(0, int(os.getenv(LLM_BUDGET_ENV, str(DEFAULT_LLM_BUDGET)) or DEFAULT_LLM_BUDGET))
    except (TypeError, ValueError):
        return DEFAULT_LLM_BUDGET


def budget_exhausted(used: int, budget: int) -> bool:
    """预算用尽判定：>= 而不是 >，budget=0 时第一条就不再调模型。"""
    return used >= budget


def _value_type(catalog, path: str) -> str:
    entry = catalog.get(path)
    return entry.value_type if entry is not None else "string"


class ReviewEvidenceService:
    """快照 → 事实观测（append-only 账本）。"""

    def __init__(
        self,
        *,
        session_cm=get_db_session,
        storage_for=get_object_storage_for,
    ) -> None:
        self._session_cm = session_cm
        self._storage_for = storage_for

    async def existing_counts(self, snapshot_id: str) -> dict[str, int]:
        """已经物化过的输入 → 观测条数：重试时跳过它们，不写第二遍。"""
        async with self._session_cm() as session:
            rows = (await session.execute(
                select(
                    LogicFactObservation.document_input_id,
                    func.count(),
                ).where(
                    LogicFactObservation.snapshot_id == snapshot_id,
                ).group_by(LogicFactObservation.document_input_id)
            )).all()
        return {str(row[0]): int(row[1]) for row in rows}

    async def materialize(
        self,
        *,
        snapshot_id: str,
        run_id: str,
        inputs: list[dict],
        catalog,
        tenant_id: str,
        knowledge_base_id: str,
        required_paths: Optional[set[str]] = None,
    ) -> dict:
        """逐输入产出并写入观测。已有观测的输入原样复用（幂等）。

        两段式抽取：确定性 reader 起底，只有「规则真正引用、但确定性档没抽到」的路径
        才补一次模型抽取。required_paths 为空（未传）= 不补抽，与旧行为一致。
        """
        done = await self.existing_counts(snapshot_id)
        # 底座用确定性档里最强的那个：ocr-blocks-v1 是 labeled-text-v1 的超集
        # （额外认块前缀行与 markdown 表格行），零成本、证据是字节偏移。
        # LOGIC_READER_PROFILE 保留为逃生口（例如整批强制走 semantic-v1 复算）。
        profile = os.getenv("LOGIC_READER_PROFILE") or VLM_READER_PROFILE or READER_PROFILE_HASH
        issues: list[dict] = []
        documents: dict[str, dict] = {}
        reused = False
        # 两段式抽取的记账：调了几次模型、补出几条事实、被问了几条缺口路径
        llm_documents = 0
        llm_added = 0
        gaps_asked = 0
        llm_budget = resolve_llm_budget()
        budget_used_up = False

        # 输入副本并发预取：这是纯 I/O，串行取会让多文档批次白等。
        # 逐文档的 reader / 语义抽取仍串行 —— LLM 按文档并发会同时打 llm-gateway，
        # 反而触发限流重试（实测过 RAG 侧那种「重试风暴」）。
        semaphore = asyncio.Semaphore(max(1, int(os.getenv(CONCURRENCY_ENV, "4") or 4)))
        payloads: dict[str, bytes] = {}
        read_errors: dict[str, str] = {}

        async def _prefetch(item: dict) -> None:
            input_id = str(item.get("id") or "")
            key = item.get("input_key") or ""
            if not input_id or not key or input_id in done:
                return
            async with semaphore:
                try:
                    payloads[input_id] = await self._storage_for(
                        item.get("input_backend") or "local",
                    ).get_bytes(key)
                except Exception as exc:
                    read_errors[input_id] = str(exc)[:200]

        await asyncio.gather(*[_prefetch(item) for item in inputs])

        for item in inputs:
            input_id = str(item.get("id") or "")
            if not input_id:
                continue
            if input_id in done:
                # 已物化：照样在结果里留一条（计数从账本来），重试路径才分得清
                # 「读到了但一条事实都没抽到」与「这份输入根本没物化成功」。
                reused = True
                documents[input_id] = {
                    "observations": done[input_id],
                    "skipped": [],
                    "reader": profile,
                    "reused": True,
                }
                continue
            key = item.get("input_key") or ""
            if not key:
                issues.append({"code": "input_key_missing", "document_id": item.get("document_id")})
                continue
            data = payloads.get(input_id)
            if data is None:
                issues.append({
                    "code": "input_read_failed",
                    "document_id": item.get("document_id"),
                    "message": read_errors.get(input_id, "read failed"),
                })
                continue

            text = data.decode("utf-8", errors="replace")
            path_profiles: dict[str, str] = {}
            if profile == SEMANTIC_READER_PROFILE:
                # 全量语义档（逃生口）：解析文本交给模型抽事实，校验与归一仍在本地
                result = await extract_facts(
                    text, catalog,
                    tenant_id=tenant_id, knowledge_base_id=knowledge_base_id,
                    document_input_id=input_id,
                    content_sha256=item.get("content_sha256") or "",
                )
                used_profile = SEMANTIC_READER_PROFILE
            else:
                result, used_profile = read_document(
                    text, catalog, profile=profile,
                    document_input_id=input_id,
                    content_sha256=item.get("content_sha256") or "",
                )
                if budget_exhausted(llm_documents, llm_budget):
                    # 预算用完：不再调模型，缺口留给 missing_fact 的处置
                    if not budget_used_up:
                        budget_used_up = True
                        issues.append({
                            "code": "llm_budget_exhausted",
                            "document_id": item.get("document_id"),
                            "message": f"本轮模型补抽预算 {llm_budget} 份已用完，其余文档只用确定性档",
                        })
                    supplement = {"llm_called": False, "added": 0, "asked": 0, "gap_paths": []}
                    result, used_profile = result, used_profile
                else:
                    result, used_profile, supplement = await self._supplement_gaps(
                        text=text,
                        catalog=catalog,
                        base=result,
                        base_profile=used_profile,
                        required_paths=required_paths,
                        tenant_id=tenant_id,
                        knowledge_base_id=knowledge_base_id,
                        document_input_id=input_id,
                        content_sha256=item.get("content_sha256") or "",
                    )
                if supplement["llm_called"]:
                    llm_documents += 1
                    llm_added += int(supplement.get("llm_added", supplement["added"]))
                    gaps_asked += int(supplement.get("llm_asked", supplement["asked"]))
                path_profiles.update(supplement.get("profiles") or {})

            rows = self._build_rows(
                snapshot_id=snapshot_id,
                run_id=run_id,
                input_id=input_id,
                catalog=catalog,
                result=result,
                frozen_text=text,
                profile=used_profile,
                path_profiles=path_profiles,
            )
            async with self._session_cm() as session:
                for row in rows:
                    session.add(row)
                await session.commit()
            documents[input_id] = {
                "observations": len(rows),
                "skipped": list(result.skipped),
                "reader": used_profile,
                "reused": False,
            }
            profile = used_profile

        return {
            "reused": reused,
            # 本次真的写了几个输入的观测（0 表示整段都从账本复用）
            "wrote_inputs": sum(1 for doc in documents.values() if not doc.get("reused")),
            "issues": issues,
            "documents": documents,
            "reader": profile,
            # 抽取口径：确定性档抽到多少、为缺口调了几次模型、补出几条
            "readers": {
                "deterministic": profile if profile != SEMANTIC_READER_PROFILE else "",
                "llm_documents": llm_documents,
                "llm_added_observations": llm_added,
                "gap_paths_asked": gaps_asked,
                "llm_document_budget": llm_budget,
                "llm_budget_exhausted": budget_used_up,
            },
        }

    async def _supplement_gaps(
        self,
        *,
        text: str,
        catalog,
        base,
        base_profile: str,
        required_paths: Optional[set[str]],
        tenant_id: str,
        knowledge_base_id: str,
        document_input_id: str,
        content_sha256: str,
    ):
        """确定性档留下的缺口交给模型一次（只补缺口，不改已有）。

        缺口 = 规则集引用(required_paths) ∩ 目录可抽路径 − 确定性档已产出。
        """
        empty = {"llm_called": False, "added": 0, "asked": 0, "gap_paths": [], "profiles": {}}
        if not required_paths:
            return base, base_profile, empty
        covered = {str(observation.path) for observation in base.observations}
        gaps = sorted(
            path for path in required_paths
            if path not in covered and catalog.get(path) is not None
        )
        if not gaps:
            return base, base_profile, empty

        # 只把缺口写进 prompt：模型不必再为已经读到的字段花 token
        gap_catalog = catalog.subset(gaps)
        try:
            supplement = await extract_facts(
                text, gap_catalog,
                tenant_id=tenant_id, knowledge_base_id=knowledge_base_id,
                document_input_id=document_input_id,
                content_sha256=content_sha256,
            )
        except Exception as exc:  # 模型不可用绝不能拖垮审查主链
            return base, base_profile, {
                **empty, "asked": len(gaps), "gap_paths": gaps,
                "llm_asked": len(gaps), "llm_added": 0, "error": str(exc)[:200],
            }

        covered = {str(observation.path) for observation in base.observations}
        added = tuple(
            observation for observation in supplement.observations
            if str(observation.path) not in covered
        )
        skipped = list(base.skipped)
        for item in supplement.observations:
            if str(item.path) in covered:
                # 两边都抽到了同一路径：保留已有值（确定性档证据是字节偏移），
                # 把不同读数记下来，交给人工，不悄悄改口径
                skipped.append({
                    "path": str(item.path),
                    "reason": "模型补抽与确定性 reader 读数不一致（保留确定性档）",
                })
        merged = ReaderResult(
            observations=tuple(base.observations) + added,
            evidence=tuple(base.evidence) + tuple(
                item for item in supplement.evidence
                if str(item.get("fact_path") or "") not in covered
            ),
            skipped=tuple(skipped) + tuple(supplement.skipped),
        )
        profiles = {str(item.path): SEMANTIC_READER_PROFILE for item in added}
        return merged, base_profile, {
            "llm_called": True,
            "added": len(added),
            "asked": len(gaps),
            "gap_paths": gaps,
            # 逐路径档位：账本要能分辨哪些事实来自模型补抽
            "profiles": profiles,
            "llm_asked": len(gaps),
            "llm_added": len(added),
        }

    @staticmethod
    def _build_rows(
        *,
        snapshot_id: str,
        run_id: str,
        input_id: str,
        catalog,
        result,
        frozen_text: str,
        profile: str,
        path_profiles: Optional[dict[str, str]] = None,
    ) -> list[LogicFactObservation]:
        """把一次 reader 结果变成待写入的观测行。

        资格对着**这次的输入副本**算（不是知识库里的当前文档），并且必须在写入前算：
        表是 append-only，事后补写不了。
        """
        rows: list[LogicFactObservation] = []
        # 同一 (input, path) 内从 0 递增：reader 的产出顺序就是观测顺序，写入后不再变
        counters: dict[tuple[str, str], int] = {}

        observations = {obs.path: obs for obs in result.observations}
        # 可推算的事实（到期日、版面面积）在这里补齐；已有值不覆盖，来源记在证据里
        _merged, derived = derive(observations, catalog)

        for derived_item in derived:
            path = derived_item["path"]
            rows.append(LogicFactObservation(
                id=uuid.uuid4().hex,
                snapshot_id=snapshot_id,
                run_id=run_id,
                document_input_id=input_id,
                fact_path=path,
                observation_ordinal=next_ordinal(counters, input_id, path),
                raw_value=str(derived_item["value"]),
                normalized_value=str(derived_item["value"]),
                value_type=_value_type(catalog, path),
                # 派生事实不是任何人"读"出来的：记派生口径，与 reader 档位区分开
                reader_profile_hash="derived",
                confidence=DERIVED_CONFIDENCE,
                eligibility="qualified",
                evidence_json={
                    "kind": "derived",
                    "derived_from": derived_item["derived_from"],
                    "note": derived_item["note"],
                    # derive 只补缺失的事实，所以它按定义就是合格的读取结果
                    "reader_qualified": True,
                },
                created_at=datetime.now(),
            ))

        for observation, evidence in zip(result.observations, result.evidence):
            verdict = check_eligibility(evidence, frozen_text)
            eligible = qualified_from_verdict(verdict) and observation.qualified
            payload = merge_eligibility(evidence, verdict)
            # reader 自己的 qualified 与证据资格是两件事：前者决定求值器怎么判（既有口径），
            # 后者只进账本供审计。存下来是为了「续跑到 running」时不必重跑 reader。
            payload["reader_qualified"] = bool(observation.qualified)
            rows.append(LogicFactObservation(
                id=uuid.uuid4().hex,
                snapshot_id=snapshot_id,
                run_id=run_id,
                document_input_id=input_id,
                fact_path=observation.path,
                observation_ordinal=next_ordinal(counters, input_id, observation.path),
                raw_value=str(observation.value),
                normalized_value=str(observation.value),
                value_type=_value_type(catalog, observation.path),
                # 记实际读取档位（确定性 / 语义）：账本要能回答"这条事实是谁读出来的"。
                # 早先这里写死常量，导致 ocr-blocks-v1 读出的行也标成 labeled-text-v1。
                reader_profile_hash=(path_profiles or {}).get(observation.path, profile),
                confidence=observation.confidence,
                eligibility="qualified" if eligible else "unqualified",
                eligibility_reason=verdict.get("reason") or "",
                evidence_json=payload,
                created_at=datetime.now(),
            ))
        return rows

    async def load(self, snapshot_id: str, catalog) -> dict:
        """读回已物化的观测：续跑 running、以及不重跑 reader 的前提。"""
        async with self._session_cm() as session:
            rows = (await session.execute(
                select(LogicFactObservation)
                .where(LogicFactObservation.snapshot_id == snapshot_id)
                .order_by(LogicFactObservation.observation_ordinal)
            )).scalars().all()

        documents: dict[str, dict] = {}
        for row in rows:
            entry = catalog.get(row.fact_path)
            value = _coerce(row.raw_value or "", entry.value_type) if entry else row.raw_value
            bucket = documents.setdefault(row.document_input_id, {"count": 0, "ids": {}, "observations": {}})
            bucket["count"] += 1
            bucket["ids"].setdefault(row.fact_path, []).append(row.id)
            if value is None:
                # 转不成声明类型的事实不参与求值（与 reader 的 skipped 口径一致）
                continue
            payload = row.evidence_json if isinstance(row.evidence_json, dict) else {}
            bucket["observations"][row.fact_path] = FactObservation(
                path=row.fact_path,
                value=value,
                # 0.0 是「置信度为零」，不是「没填」：用 or 会把它抬成 1.0，
                # 而求值器按 confidence < minimum_confidence 判不足，抬上去就是误放行。
                confidence=float(row.confidence if row.confidence is not None else 1.0),
                # 求值口径与物化前一致：看 reader 自己的 qualified，不看证据资格
                qualified=bool(payload.get("reader_qualified", True)),
            )
        return {"documents": documents}


__all__ = ["ReviewEvidenceService"]
