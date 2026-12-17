"""TBox 端点：validate / convert / entailment-check。"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends
from jonex_core.common.exceptions import ServiceTimeoutError
from jonex_core.common.response import success_response

from ...contracts import (
    ConvertRequest,
    EntailmentAnswer,
    EntailmentRequest,
    EntailmentResponse,
    ValidateRequest,
    ValidateResponse,
)
from ...engines.base import EngineRequest
from ...errors import EngineUnavailable
from ...guards import GUARD_VERSION, resolve_guard_route, scan_capabilities
from ..deps import get_registry, get_repository, get_settings, get_store
from .shared import (
    enqueue_validate,
    guard_rejection_message,
    load_artifact,
    resolve_artifact,
    sha256_hex,
)

router = APIRouter()


@router.post("/tbox/validate")
async def validate_tbox(
    payload: ValidateRequest,
    repository=Depends(get_repository),
    store=Depends(get_store),
    registry=Depends(get_registry),
    settings=Depends(get_settings),
):
    data, tbox_hash, manifest = await resolve_artifact(payload, store, settings)
    contract_version = manifest.contract_version if manifest else "1.0"
    profile = (manifest.profile if manifest else None) or "DL"
    decision = scan_capabilities(data.decode("utf-8", errors="ignore"))

    if decision.route == "reject":
        # 守卫拒绝：不启动引擎，也不创建编译作业；把拒绝原因原样返回。
        return success_response(
            ValidateResponse(
                tbox_hash=tbox_hash,
                artifact_sha256=sha256_hex(data),
                engine="guard",
                engine_version=GUARD_VERSION,
                profile=profile,
                route="reject",
                reason="; ".join(decision.reasons) or "capability guard rejected",
                consistent=False,
                complete=False,
                truncated=False,
                unsupported=decision.unsupported,
                warnings=list(decision.reasons),
                guard_route="reject",
                guard_version=GUARD_VERSION,
            ).dict()
        )

    # 先解析守卫路由：异步 validate 也必须落到正确的引擎；
    # 未注册时直接 503，不能把白名单 builtin 的 TBox 排给 fake。
    resolved = resolve_guard_route(
        decision,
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

    if len(data) > settings.validate_sync_max_bytes:
        return await enqueue_validate(
            repository,
            store,
            manifest=manifest,
            content=data,
            tbox_hash=tbox_hash,
            contract_version=contract_version,
            engine=resolved.engine,
        )

    engine = registry.get(resolved.engine)
    try:
        result = await asyncio.wait_for(
            engine.validate(
                EngineRequest(
                    artifact_bytes=data,
                    manifest={"tbox_hash": tbox_hash, "profile": profile},
                )
            ),
            timeout=settings.validate_sync_timeout_seconds,
        )
    except asyncio.TimeoutError:
        return await enqueue_validate(
            repository,
            store,
            manifest=manifest,
            content=data,
            tbox_hash=tbox_hash,
            contract_version=contract_version,
            engine=resolved.engine,
        )

    merged_unsupported = list(result.unsupported)
    seen = {item.name for item in merged_unsupported}
    merged_unsupported.extend(
        item for item in decision.unsupported if item.name not in seen
    )
    warnings = list(result.warnings) + list(resolved.warnings)

    return success_response(
        ValidateResponse(
            tbox_hash=tbox_hash,
            artifact_sha256=sha256_hex(data),
            engine=result.engine,
            engine_version=result.engine_version,
            profile=result.profile,
            route=result.route,
            reason=result.reason,
            consistent=result.consistent,
            complete=result.complete,
            truncated=result.truncated,
            counts=result.counts,
            unsat_classes=result.unsat_classes,
            constructs=result.constructs,
            unsupported=merged_unsupported,
            warnings=warnings,
            elapsed_ms=result.elapsed_ms,
            cache_hit=False,
            guard_route=decision.route,
            guard_version=GUARD_VERSION,
        ).dict()
    )


@router.post("/tbox/convert")
async def convert_tbox(
    payload: ConvertRequest,
    store=Depends(get_store),
    registry=Depends(get_registry),
    settings=Depends(get_settings),
):
    data, tbox_hash, _manifest = await load_artifact(
        manifest=payload.manifest,
        content=payload.content,
        store=store,
        settings=settings,
    )
    engine = registry.get(payload.engine or settings.default_engine)
    convert = getattr(engine, "to_turtle", None)
    if convert is None:
        raise EngineUnavailable(
            message=f"引擎 {engine.name} 不支持制品格式转换",
            details={"engine": engine.name},
        )
    engine_manifest = (
        payload.manifest.dict()
        if payload.manifest is not None
        else {"tbox_hash": tbox_hash}
    )
    if payload.format:
        engine_manifest["format"] = payload.format
    ttl = await convert(
        EngineRequest(artifact_bytes=data, manifest=engine_manifest)
    )
    return success_response(
        {
            "ttl": ttl.decode("utf-8", errors="replace"),
            "engine": engine.name,
            "engine_version": engine.version,
            "tbox_hash": tbox_hash,
        }
    )


@router.post("/tbox/entailment-check")
async def entailment_check(
    payload: EntailmentRequest,
    store=Depends(get_store),
    registry=Depends(get_registry),
    settings=Depends(get_settings),
):
    data, tbox_hash, _manifest = await load_artifact(
        manifest=payload.manifest,
        content=payload.content,
        store=store,
        settings=settings,
    )
    engine = registry.get(payload.engine or settings.default_engine)
    pairs = [(query.sub, query.sup) for query in payload.queries]
    try:
        engine_manifest = (
            payload.manifest.dict()
            if payload.manifest is not None
            else {"tbox_hash": tbox_hash}
        )
        answers = await asyncio.wait_for(
            engine.check_subsumptions(
                EngineRequest(
                    artifact_bytes=data,
                    manifest=engine_manifest,
                ),
                pairs,
            ),
            timeout=settings.validate_sync_timeout_seconds,
        )
    except asyncio.TimeoutError as exc:
        raise ServiceTimeoutError(
            message="reasoner 抽样差分超时，请缩小抽样规模",
            details={"queries": len(pairs)},
            cause=exc,
        ) from exc

    return success_response(
        EntailmentResponse(
            engine=engine.name,
            engine_version=engine.version,
            results=[
                EntailmentAnswer(sub=sub, sup=sup, entails=bool(entails))
                for (sub, sup), entails in zip(pairs, answers)
            ],
        ).dict()
    )


__all__ = ["router"]
