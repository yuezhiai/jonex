"""编译端点：守卫通过后创建异步 compile 作业（永远 202，按 cache_key 幂等）。"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from jonex_core.common.response import success_response

from ...contracts import (
    CompileRequest,
    JobAccepted,
    build_cache_key,
    enforce_manifest_limits,
)
from ...errors import ArtifactIntegrityError, EngineUnavailable, GuardRejected, PayloadTooLarge
from ...guards import GUARD_VERSION, resolve_guard_route, scan_capabilities
from ...jobs import JOB_KIND_COMPILE
from ..deps import get_registry, get_repository, get_settings, get_store
from .shared import guard_rejection_message, sha256_hex

router = APIRouter()


@router.post("/tbox/compile")
async def compile_tbox(
    payload: CompileRequest,
    repository=Depends(get_repository),
    store=Depends(get_store),
    registry=Depends(get_registry),
    settings=Depends(get_settings),
):
    manifest = payload.manifest
    manifest.ensure_supported()
    enforce_manifest_limits(manifest)
    if manifest.artifact.bytes and manifest.artifact.bytes > settings.max_artifact_bytes:
        raise PayloadTooLarge(
            message=f"manifest 声明 {manifest.artifact.bytes} 字节超过上限",
            details={
                "bytes": manifest.artifact.bytes,
                "max_bytes": settings.max_artifact_bytes,
            },
        )

    # 编译前必须过能力守卫：reject 不创建作业；high 构造不能被降级到 fake。
    data = await store.get_bytes(manifest.artifact.object_key)
    if len(data) > settings.max_artifact_bytes:
        raise PayloadTooLarge(
            message=f"制品实际 {len(data)} 字节超过上限",
            details={"bytes": len(data), "max_bytes": settings.max_artifact_bytes},
        )
    digest = sha256_hex(data)
    if manifest.artifact.sha256 and manifest.artifact.sha256 != digest:
        raise ArtifactIntegrityError(
            message="制品哈希与 manifest 声明不一致",
            details={
                "declared": manifest.artifact.sha256,
                "actual": digest,
                "object_key": manifest.artifact.object_key,
            },
        )

    decision = scan_capabilities(data.decode("utf-8", errors="ignore"))
    if decision.route == "reject":
        raise GuardRejected(
            message="TBox 含守卫拒绝的构造: " + ", ".join(decision.reasons),
            details={
                "guard_route": decision.route,
                "guard_version": GUARD_VERSION,
                "unsupported": [item.dict() for item in decision.unsupported],
                "reasons": decision.reasons,
            },
        )

    resolved = resolve_guard_route(
        decision,
        requested=payload.engine,
        available=registry.names(),
        default=settings.default_engine,
    )
    if resolved.rejected:
        raise EngineUnavailable(
            message=guard_rejection_message(decision),
            details={
                "guard_route": decision.route,
                "required_engine": decision.route,
                "guard_version": GUARD_VERSION,
                "reasons": decision.reasons,
            },
        )
    engine = registry.get(resolved.engine)
    profile = payload.profile or manifest.profile or "DL"
    cache_key = build_cache_key(
        tbox_hash=manifest.tbox_hash,
        engine=engine.name,
        engine_version=engine.version,
        guard_version=settings.guard_version,
        profile=profile,
        contract_version=manifest.contract_version,
    )

    job, deduplicated = await repository.create(
        kind=JOB_KIND_COMPILE,
        request={
            "manifest": manifest.dict(),
            "guard": decision.to_dict(),
            "guard_route": decision.route,
        },
        cache_key=cache_key,
        tbox_hash=manifest.tbox_hash,
        artifact_sha256=digest,
        artifact_object_key=manifest.artifact.object_key,
        engine=engine.name,
        engine_version=engine.version,
        guard_version=settings.guard_version,
        contract_version=manifest.contract_version,
        profile=profile,
        priority=payload.priority,
    )
    return success_response(
        JobAccepted(
            job_id=job.id,
            kind=job.kind,
            status=job.status,
            cache_key=cache_key,
            deduplicated=deduplicated,
            engine=engine.name,
            guard_route=decision.route,
            guard_version=settings.guard_version,
            warnings=list(resolved.warnings),
        ).dict(),
        status_code=202,
    )


__all__ = ["router"]
