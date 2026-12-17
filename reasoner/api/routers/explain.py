"""解释端点：黑盒最小公理集（`/tbox/explain`）。"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from jonex_core.common.response import success_response

from ...contracts import ExplainRequest
from ...engines.base import EngineRequest
from ...errors import EngineUnavailable, GuardRejected
from ...guards import GUARD_VERSION, resolve_guard_route, scan_capabilities
from ..deps import get_registry, get_settings, get_store
from .shared import guard_rejection_message, load_artifact

router = APIRouter()


@router.post("/tbox/explain")
async def explain_subsumption(
    payload: ExplainRequest,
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
    text = data.decode("utf-8", errors="ignore")
    decision = scan_capabilities(text)
    if decision.route == "reject":
        raise GuardRejected(
            message="TBox 含守卫拒绝的构造: " + ", ".join(decision.reasons),
            details={
                "guard_route": decision.route,
                "guard_version": GUARD_VERSION,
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
            details={"guard_route": decision.route},
        )
    engine = registry.get(resolved.engine)
    explain = getattr(engine, "explain_subsumption", None)
    if explain is None:
        raise EngineUnavailable(
            message=f"引擎 {engine.name} 不支持蕴含解释",
            details={"engine": engine.name},
        )
    engine_manifest = (
        payload.manifest.dict()
        if payload.manifest is not None
        else {"tbox_hash": tbox_hash}
    )
    result = await explain(
        EngineRequest(artifact_bytes=data, manifest=engine_manifest),
        payload.sub,
        payload.sup,
    )
    result.update(
        {
            "engine": engine.name,
            "engine_version": engine.version,
            "tbox_hash": tbox_hash,
            "guard_route": decision.route,
        }
    )
    return success_response(result)


__all__ = ["router"]
