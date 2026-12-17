"""ABox realization 的纯函数助手（缓存键、数据源校验、结果组装、格式转换）。

与路由分离：这些函数不依赖 FastAPI 依赖注入，单元测试可直接调用。
"""
from __future__ import annotations

import hashlib
import json

from ...contracts import RealizeRequest
from ...engines.base import EngineRequest
from ...errors import EngineUnavailable, ReasonerError

ABOX_MODES = {"A", "B", "C"}


async def to_turtle_bytes_async(data: bytes, fmt: str, engine) -> bytes:
    if fmt in ("ttl", "turtle"):
        return data
    if fmt in ("rdfxml", "xml"):
        from rdflib import Graph

        return (
            Graph()
            .parse(data=data, format="xml")
            .serialize(format="turtle")
            .encode("utf-8")
        )
    convert = getattr(engine, "to_turtle", None)
    if convert is None:
        raise EngineUnavailable(
            message=f"引擎 {getattr(engine, 'name', '')} 不支持制品格式转换",
            details={"format": fmt},
        )
    return await convert(
        EngineRequest(artifact_bytes=data, manifest={"format": fmt})
    )


def abox_cache_key(
    tbox_hash: str, payload: RealizeRequest, engine_name: str
) -> str:
    """ABox 缓存身份：显式 abox_key 优先，否则按断言集合规范化哈希。"""
    if payload.abox_key:
        raw = payload.abox_key
    else:
        raw = json.dumps(
            sorted(
                [[item.iri, item.class_iri] for item in payload.individuals]
                + [
                    [item.iri, item.class_iri]
                    for item in payload.pre_inferred_types
                ]
            ),
            ensure_ascii=False,
        )
    datasource = payload.datasource
    if datasource is not None:
        # M7c2：数据源版本必须进入缓存键，否则数据变化后会命中旧结果。
        raw += "|ds=" + ":".join(
            str(item or "")
            for item in (
                datasource.kind,
                datasource.snapshot,
                datasource.graph_version,
                datasource.dataset_version,
                datasource.mapping_version,
            )
        )
    return hashlib.sha256(
        f"{tbox_hash}|{raw}|{engine_name}".encode("utf-8")
    ).hexdigest()[:24]


def validate_abox_datasource(payload: RealizeRequest, mode: str) -> None:
    """M7c2：按模式校验数据源版本必填项（reasoner 只校验，不连库）。"""
    datasource = payload.datasource
    if datasource is None:
        # 兼容旧调用：仍允许显式 dataset_version/graph_version。
        if mode == "B" and not (payload.dataset_version or payload.graph_version):
            raise ReasonerError(
                message="Mode B 需要数据源快照版本（datasource.snapshot 或 dataset_version）",
                details={"mode": mode, "kind": "rdbms"},
            )
        return
    kind = (datasource.kind or "document").lower()
    if kind not in {"document", "neo4j", "rdbms", "prebuilt", "r2rml"}:
        raise ReasonerError(
            message=f"未知 ABox 数据源类型 {datasource.kind!r}",
            details={"kind": datasource.kind},
        )
    if mode == "B":
        if kind == "neo4j":
            if not datasource.graph_version:
                raise ReasonerError(
                    message="Mode B/Neo4j 需要 graph_version",
                    details={"kind": kind},
                )
        elif kind == "r2rml":
            if not (datasource.mapping_version and datasource.snapshot):
                raise ReasonerError(
                    message="Mode B/R2RML 需要 mapping_version 与 DB snapshot",
                    details={"kind": kind},
                )
        elif kind == "rdbms":
            if not datasource.snapshot:
                raise ReasonerError(
                    message="Mode B/RDBMS 需要 snapshot（LSN/SCN/GTID）",
                    details={"kind": kind},
                )
    if mode == "C":
        if kind == "prebuilt" and not (
            datasource.dataset_version or payload.pre_inferred_types
        ):
            raise ReasonerError(
                message="Mode C/prebuilt 需要 dataset_version 或 pre_inferred_types",
                details={"kind": kind},
            )


def abox_results(payload: RealizeRequest, grouped: dict[str, list[str]]):
    return [
        {
            "iri": item.iri,
            "class_iri": item.class_iri,
            "types": sorted(grouped.get(item.iri, [])),
        }
        for item in payload.individuals
    ]


__all__ = [
    "ABOX_MODES",
    "abox_cache_key",
    "abox_results",
    "to_turtle_bytes_async",
    "validate_abox_datasource",
]
