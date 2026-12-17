"""worker 主循环。

失败分类决定是否重试：

- 制品缺失 → `artifact_missing`，不重试；
- 引擎不可用/超时（5xxx）→ `engine_unavailable`，重试一次；
- 引擎超时（30 分钟）→ `engine_timeout`，不重试（毒任务）；
- 其它 → `internal_error`，不重试。
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from contextlib import suppress
from typing import Any, Dict

from jonex_core.common.exceptions import ServiceError

from .. import artifacts, contracts
from ..engines.base import EngineRequest
from ..errors import ArtifactNotFound, GuardRejected
from ..guards import GUARD_VERSION, scan_capabilities
from ..jobs import JOB_KIND_COMPILE, utcnow

logger = logging.getLogger(__name__)


class WorkerLoop:
    def __init__(
        self, *, repository, store, registry, settings, artifact_repository=None
    ):
        self.repository = repository
        self.store = store
        self.registry = registry
        self.settings = settings
        self.artifact_repository = artifact_repository

    async def run_once(self) -> bool:
        """认领并处理一个作业；队列为空返回 False。"""
        job = await self.repository.claim_next()
        if job is None:
            return False
        await self.process(job)
        return True

    async def process(self, job) -> None:
        # 作业级心跳：长任务期间必须持续刷新，否则会被 `_reclaim_stale`
        # 当成崩溃回收（也可让运维从 DB 直接看出 worker 是否还活着）。
        heartbeat = asyncio.create_task(self._heartbeat(job.id))
        try:
            await self._process(job)
        finally:
            heartbeat.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat

    async def _heartbeat(self, job_id: str) -> None:
        interval = max(float(self.settings.job_heartbeat_seconds), 0.01)
        while True:
            await asyncio.sleep(interval)
            try:
                await self.repository.touch_heartbeat(job_id)
            except Exception as exc:  # noqa: BLE001 - 心跳失败不终止作业
                logger.warning("job heartbeat 失败 id=%s: %s", job_id, exc)

    async def _process(self, job) -> None:
        try:
            manifest = (job.request or {}).get("manifest") or {}
            object_key = (manifest.get("artifact") or {}).get("object_key")
            if not object_key:
                raise ArtifactNotFound(
                    message="作业请求缺少 manifest.artifact.object_key",
                    details={"job_id": job.id},
                )

            data = await self.store.get_bytes(object_key)
            decision = scan_capabilities(
                data.decode("utf-8", errors="ignore")
            )
            if decision.route == "reject":
                raise GuardRejected(
                    message="TBox 含守卫拒绝的构造: "
                    + ", ".join(decision.reasons),
                    details={
                        "guard_route": decision.route,
                        "guard_version": GUARD_VERSION,
                        "unsupported": [
                            item.dict() for item in decision.unsupported
                        ],
                        "reasons": decision.reasons,
                    },
                )
            # 守卫要求专用引擎时，作业引擎必须一致：不能把 HasKey/builtin
            # TBox 静默交给 fake（会产出伪造结论）。
            required_engines = {
                "hermit": "HermiT（HasKey/DatatypeDefinition）",
                "openllet": "Openllet（白名单 SWRL builtin）",
            }
            if (
                decision.route in required_engines
                and job.engine != decision.route
            ):
                raise GuardRejected(
                    message=(
                        f"守卫要求 {required_engines[decision.route]}，"
                        f"但作业引擎是 {job.engine!r}"
                    ),
                    details={
                        "guard_route": decision.route,
                        "guard_version": GUARD_VERSION,
                        "engine": job.engine,
                        "reasons": decision.reasons,
                    },
                )

            engine = self.registry.get(job.engine)
            request = EngineRequest(artifact_bytes=data, manifest=manifest)

            if job.kind == JOB_KIND_COMPILE:
                result = await asyncio.wait_for(
                    engine.compile(request),
                    timeout=self.settings.compile_timeout_seconds,
                )
                payload = await self._write_compile_artifacts(
                    job, manifest, result, decision
                )
            else:
                result = await asyncio.wait_for(
                    engine.validate(request),
                    timeout=self.settings.compile_timeout_seconds,
                )
                payload = await self._write_validate_report(
                    job, result, decision
                )

            await self.repository.mark_succeeded(job.id, payload)
            logger.info(
                "job ok: id=%s kind=%s engine=%s edges=%s",
                job.id,
                job.kind,
                result.engine,
                len(result.taxonomy_edges),
            )
        except ArtifactNotFound as exc:
            await self._fail(job, "artifact_missing", exc, retryable=False)
        except GuardRejected as exc:
            await self._fail(job, "guard_rejected", exc, retryable=False)
        except asyncio.TimeoutError as exc:
            await self._fail(job, "engine_timeout", exc, retryable=False)
        except ServiceError as exc:
            # 超时是毒任务（引擎自身 30 分钟级超时）：重试一次只会再占半小时 worker。
            kind = (getattr(exc, "details", None) or {}).get("kind")
            if kind == "timeout":
                await self._fail(job, "engine_timeout", exc, retryable=False)
            else:
                # 其余 5xxx：引擎暂时不可用，允许重试一次。
                await self._fail(job, "engine_unavailable", exc, retryable=True)
        except Exception as exc:  # noqa: BLE001 - worker 不能因单任务崩溃
            await self._fail(job, "internal_error", exc, retryable=False)

    # ── 制品 ────────────────────────────────────────────────

    async def _write_compile_artifacts(
        self, job, manifest, result, decision
    ) -> Dict[str, Any]:
        tbox_hash = job.tbox_hash or manifest.get("tbox_hash") or ""
        cache_key = job.cache_key or contracts.build_cache_key(
            tbox_hash=tbox_hash,
            engine=result.engine,
            engine_version=result.engine_version,
            guard_version=job.guard_version or self.settings.guard_version,
            profile=result.profile,
            contract_version=job.contract_version or "1.0",
        )
        keys = artifacts.artifact_keys(tbox_hash, cache_key)

        report = result.to_result_dict()
        meta = {
            "tbox_hash": tbox_hash,
            "cache_key": cache_key,
            "engine": result.engine,
            "engine_version": result.engine_version,
            "guard_version": job.guard_version or self.settings.guard_version,
            "guard_route": decision.route,
            "guard": decision.to_dict(),
            "profile": result.profile,
            "contract_version": job.contract_version or "1.0",
            "consistent": result.consistent,
            "complete": result.complete,
            "truncated": result.truncated,
            "counts": dict(result.counts),
            "elapsed_ms": result.elapsed_ms,
            "created_at": utcnow().isoformat(),
        }

        blobs = {
            "taxonomy": (
                artifacts.serialize_taxonomy(result.taxonomy_edges),
                "application/gzip",
            ),
            "unsat": (artifacts.serialize_json(result.unsat_classes), "application/json"),
            "property_table": (
                artifacts.serialize_json(result.property_table),
                "application/json",
            ),
            "report": (artifacts.serialize_json(report), "application/json"),
            "meta": (artifacts.serialize_json(meta), "application/json"),
        }
        for name, (payload, content_type) in blobs.items():
            await self.store.put_bytes(
                keys[name], payload, content_type=content_type
            )
            await self._record_artifact(
                keys[name],
                payload,
                kind="tbox",
                job_id=job.id,
                tbox_hash=tbox_hash,
                meta={
                    "engine": result.engine,
                    "cache_key": cache_key,
                    "part": name,
                },
            )

        payload = dict(report)
        payload["artifacts"] = keys
        payload["guard"] = decision.to_dict()
        payload["guard_route"] = decision.route
        payload["guard_version"] = (
            job.guard_version or self.settings.guard_version
        )
        return payload

    async def _write_validate_report(
        self, job, result, decision
    ) -> Dict[str, Any]:
        report_key = f"reasoner/v1/reports/{job.id}/report.json"
        report = result.to_result_dict()
        payload_bytes = artifacts.serialize_json(report)
        await self.store.put_bytes(
            report_key,
            payload_bytes,
            content_type="application/json",
        )
        await self._record_artifact(
            report_key,
            payload_bytes,
            kind="report",
            job_id=job.id,
            tbox_hash=job.tbox_hash,
            meta={"engine": result.engine},
        )
        payload = dict(report)
        payload["report_key"] = report_key
        payload["guard"] = decision.to_dict()
        payload["guard_route"] = decision.route
        payload["guard_version"] = (
            job.guard_version or self.settings.guard_version
        )
        return payload

    async def _record_artifact(
        self, object_key, data, *, kind, job_id, tbox_hash=None, meta=None
    ) -> None:
        """best-effort 登记制品索引：失败只告警，不影响作业结论。"""
        if self.artifact_repository is None:
            return
        try:
            await self.artifact_repository.record(
                object_key=object_key,
                kind=kind,
                tbox_hash=tbox_hash,
                artifact_sha256=hashlib.sha256(data).hexdigest(),
                size_bytes=len(data),
                job_id=job_id,
                meta=meta or {},
            )
        except Exception as exc:  # noqa: BLE001 - 索引是旁路
            logger.warning("制品索引登记失败 key=%s: %s", object_key, exc)

    # ── 失败回写 ────────────────────────────────────────────

    async def _fail(self, job, code: str, exc: Exception, *, retryable: bool) -> None:
        message = str(exc) or exc.__class__.__name__
        logger.warning(
            "job failed: id=%s code=%s retryable=%s error=%s",
            job.id,
            code,
            retryable,
            message,
        )
        await self.repository.mark_failed(
            job.id, code, message, retryable=retryable
        )
