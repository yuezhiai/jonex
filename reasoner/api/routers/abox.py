"""ABox realization 端点（`/abox/realize`）：模式 A/B/C 与缓存。"""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends
from jonex_core.common.response import success_response

from ...contracts import RealizeRequest
from ...engines.base import EngineRequest
from ...errors import EngineUnavailable, GuardRejected, ReasonerError
from ...guards import resolve_guard_route, scan_capabilities
from ..deps import (
    get_artifact_repository,
    get_registry,
    get_settings,
    get_store,
)
from .abox_support import (
    ABOX_MODES,
    abox_cache_key,
    abox_results,
    to_turtle_bytes_async,
    validate_abox_datasource,
)
from .shared import guard_rejection_message, load_artifact, record_artifact

router = APIRouter()


@router.post("/abox/realize")
async def realize_abox(
    payload: RealizeRequest,
    store=Depends(get_store),
    registry=Depends(get_registry),
    settings=Depends(get_settings),
    artifact_repository=Depends(get_artifact_repository),
):
    mode = (payload.mode or "A").upper()
    if mode not in ABOX_MODES:
        raise ReasonerError(
            message=f"未知 ABox 模式 {payload.mode!r}（可选 A/B/C）",
            details={"mode": payload.mode},
        )
    validate_abox_datasource(payload, mode)
    datasource_summary = (
        payload.datasource.dict() if payload.datasource is not None else None
    )
    dataset_version = (
        payload.datasource.dataset_version
        if payload.datasource is not None and payload.datasource.dataset_version
        else payload.dataset_version
    )
    graph_version = (
        payload.datasource.graph_version
        if payload.datasource is not None and payload.datasource.graph_version
        else payload.graph_version
    )

    # Mode C：ETL/预建模已物化派生类型，不调用引擎、不读 TBox。
    if mode == "C":
        grouped: dict[str, list[str]] = {}
        for item in payload.pre_inferred_types:
            grouped.setdefault(item.iri, [])
            if item.class_iri not in grouped[item.iri]:
                grouped[item.iri].append(item.class_iri)
        return success_response(
            {
                "results": abox_results(payload, grouped),
                "engine": "pre_inferred",
                "engine_version": "",
                "tbox_hash": (payload.manifest.tbox_hash if payload.manifest else ""),
                "guard_route": "pre_inferred",
                "mode": mode,
                "cacheable": False,
                "cached": False,
                "dataset_version": dataset_version,
                "graph_version": graph_version,
                "datasource": datasource_summary,
            }
        )

    data, tbox_hash, _manifest = await load_artifact(
        manifest=payload.manifest,
        content=payload.content,
        store=store,
        settings=settings,
    )
    decision = scan_capabilities(data.decode("utf-8", errors="ignore"))
    if decision.route == "reject":
        raise GuardRejected(
            message="TBox 含守卫拒绝的构造: " + ", ".join(decision.reasons),
            details={"guard_route": decision.route, "reasons": decision.reasons},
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
    realize = getattr(engine, "realize", None)
    if realize is None:
        raise EngineUnavailable(
            message=f"引擎 {engine.name} 不支持 realization",
            details={"engine": engine.name},
        )

    cache_key = abox_cache_key(tbox_hash, payload, engine.name)
    object_key = f"reasoner/v1/abox/{tbox_hash}/{cache_key}.json"
    if mode == "A":
        try:
            if await store.exists(object_key):
                cached = json.loads(
                    (await store.get_bytes(object_key)).decode("utf-8")
                )
                return success_response(
                    {
                        "results": cached.get("results") or [],
                        "engine": cached.get("engine") or engine.name,
                        "engine_version": cached.get("engine_version")
                        or engine.version,
                        "tbox_hash": tbox_hash,
                        "guard_route": decision.route,
                        "mode": mode,
                        "cacheable": True,
                        "cached": True,
                        "dataset_version": dataset_version,
                        "graph_version": graph_version,
                        "datasource": datasource_summary,
                    }
                )
        except Exception:  # noqa: BLE001 - 缓存读失败退化为实时计算
            pass

    fmt = str((payload.manifest.format if payload.manifest else "") or "ttl").lower()
    ttl = await to_turtle_bytes_async(data, fmt, engine)
    from rdflib import Graph, URIRef
    from rdflib.namespace import RDF

    graph = Graph().parse(data=ttl, format="turtle")
    for item in payload.individuals:
        graph.add((URIRef(item.iri), RDF.type, URIRef(item.class_iri)))
    combined = graph.serialize(format="turtle").encode("utf-8")
    types = await realize(
        EngineRequest(artifact_bytes=combined, manifest={"format": "ttl"})
    )
    grouped: dict[str, list[str]] = {}
    for individual, cls in types or []:
        grouped.setdefault(str(individual), [])
        if str(cls) not in grouped[str(individual)]:
            grouped[str(individual)].append(str(cls))
    # 物化类型（Mode C 产物 / 上游 ETL）并入结果，但只补缺。
    for item in payload.pre_inferred_types:
        grouped.setdefault(item.iri, [])
        if item.class_iri not in grouped[item.iri]:
            grouped[item.iri].append(item.class_iri)

    results = abox_results(payload, grouped)
    cacheable = mode == "A"
    if cacheable:
        try:
            blob = json.dumps(
                {
                    "results": results,
                    "engine": engine.name,
                    "engine_version": engine.version,
                    "tbox_hash": tbox_hash,
                    "mode": mode,
                },
                ensure_ascii=False,
            ).encode("utf-8")
            await store.put_bytes(
                object_key, blob, content_type="application/json"
            )
            await record_artifact(
                artifact_repository,
                object_key,
                blob,
                kind="abox",
                tbox_hash=tbox_hash,
                meta={"engine": engine.name, "mode": mode},
            )
        except Exception:  # noqa: BLE001 - 缓存写失败不影响本次结果
            pass
    return success_response(
        {
            "results": results,
            "engine": engine.name,
            "engine_version": engine.version,
            "tbox_hash": tbox_hash,
            "guard_route": decision.route,
            "mode": mode,
            "cacheable": cacheable,
            "cached": False,
            "dataset_version": dataset_version,
            "graph_version": graph_version,
            "datasource": datasource_summary,
        }
    )


__all__ = ["router"]
