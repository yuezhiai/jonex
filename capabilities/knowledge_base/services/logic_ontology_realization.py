"""冻结审核 ABox 的只读 OWL semantic realization。

该动作属于 knowledge-base 能力边界。logic_engine 只能经内部 invoke 提交已冻结的
ABox assertion。RuleSet 已经完成确定性结论，本模块只调用外部 Reasoner，返回
可审计的类型补全、解释和冲突，绝不写本体或改变 RuleSet 结论。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from collections import defaultdict
from dataclasses import dataclass
from itertools import combinations
from typing import Any
from urllib.parse import quote

import httpx
from jonex_core.common.exceptions import (
    InvalidParameterError,
    ResourceConflictError,
    ServiceTimeoutError,
    ServiceUnavailableError,
    UpstreamServiceError,
)
from jonex_core.common.tenant import require_tenant

from .ontology_reasoning.axiom_checks import build_index
from .ontology_reasoning.context import ReasoningContext
from .ontology_reasoning.schema_context import SchemaContext
from .ontology_semantic_context import resolve_ontology_semantic_context

_SUPPORTED_MODES = {"shadow", "assist"}
_TBOX_EXPORT_VERSION = "logic-review-owl-tbox-v1"


def _canonical(payload: Any) -> str:
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str,
    )


def _sha256(payload: Any) -> str:
    if isinstance(payload, bytes):
        data = payload
    else:
        data = _canonical(payload).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _entity_name(context: SchemaContext, key: str) -> str:
    return str((context.entities.get(key) or {}).get("name") or key)


@dataclass(frozen=True)
class _PreparedAssertion:
    individual_id: str
    class_key: str
    asserted_type: str
    fact_path: str
    observation_id: str


def _reasoning_context(semantic) -> ReasoningContext:
    """Build the local view directly from the already-read frozen semantic context."""
    schema = semantic.effective_compiled_schema
    return ReasoningContext(
        merged_schema=schema,
        axioms=list(semantic.active_axioms),
        schema_context=SchemaContext.from_schema(schema),
        fingerprint=semantic.semantic_fingerprint,
    )


def _prepare_assertions(
    abox_assertions: list[dict], schema_context: SchemaContext,
) -> list[_PreparedAssertion]:
    prepared: list[_PreparedAssertion] = []
    for raw in abox_assertions:
        if not isinstance(raw, dict):
            raise InvalidParameterError(message="ABox assertion 必须是对象")
        individual_id = str(raw.get("individual_id") or "").strip()
        class_ref = str(raw.get("class") or raw.get("class_name") or "").strip()
        fact_path = str(raw.get("fact_path") or "").strip()
        if not individual_id or not class_ref or not fact_path:
            raise InvalidParameterError(
                message="ABox assertion 缺少 individual_id、class 或 fact_path",
            )
        class_key = schema_context.resolve_entity(class_ref)
        if not class_key:
            raise InvalidParameterError(
                message=f"ABox assertion 引用了未映射的 ontology class: {class_ref}",
                details={"fact_path": fact_path, "class": class_ref},
            )
        prepared.append(_PreparedAssertion(
            individual_id=individual_id,
            class_key=class_key,
            asserted_type=_entity_name(schema_context, class_key),
            fact_path=fact_path,
            observation_id=str(raw.get("observation_id") or ""),
        ))
    return prepared


def _conflicts(
    prepared: list[_PreparedAssertion], index,
) -> list[dict]:
    grouped: dict[str, list[_PreparedAssertion]] = defaultdict(list)
    for assertion in prepared:
        grouped[assertion.individual_id].append(assertion)
    conflicts: list[dict] = []
    for individual_id, typed in grouped.items():
        for left, right in combinations(typed, 2):
            if not index.classes_disjoint(left.class_key, right.class_key):
                continue
            conflicts.append({
                "code": "ontology_disjoint_type",
                "severity": "manual_review",
                "individual_id": individual_id,
                "source_fact_paths": sorted({left.fact_path, right.fact_path}),
                "asserted_types": [left.asserted_type, right.asserted_type],
                "message": "同一审核实体被断言为互斥 ontology 类型",
            })
    return sorted(
        conflicts,
        key=lambda item: (
            str(item["individual_id"]),
            tuple(item["source_fact_paths"]),
            tuple(item["asserted_types"]),
        ),
    )


def _explanations(entities: list[dict]) -> list[dict]:
    return [
        {
            "kind": "type_inference",
            "source_fact_paths": entity["source_fact_paths"],
            "message": (
                f"{entity['asserted_types'][0]} 被推导为 "
                + "、".join(entity["inferred_types"])
            ) if entity["inferred_types"] else (
                f"{entity['asserted_types'][0]} 没有额外父类推导"
            ),
            "ontology_paths": entity["proof"],
        }
        for entity in entities
    ]


def _class_iri(base_iri: str, class_key: str) -> str:
    return f"{base_iri}class/{quote(class_key, safe='-._~')}"


def _tbox_identity(reasoning: ReasoningContext) -> tuple[str, str]:
    """Hash the R11-supported logical projection before choosing its namespace."""
    schema_context = reasoning.schema_context
    supported = {"subClassOf", "equivalentClass", "disjointWith"}
    axioms: list[dict] = []
    for axiom in reasoning.axioms:
        if str(axiom.get("status") or "") != "active":
            continue
        kind = str(axiom.get("kind") or "")
        if kind not in supported:
            continue
        subject = axiom.get("subject") or {}
        object_ref = axiom.get("object") or {}
        subject_key = schema_context.resolve_entity(subject.get("ref"))
        object_key = schema_context.resolve_entity(object_ref.get("ref"))
        if subject_key and object_key:
            axioms.append({
                "kind": kind,
                "subject": subject_key,
                "object": object_key,
            })
    logical_hash = _sha256({
        "version": _TBOX_EXPORT_VERSION,
        "classes": sorted(schema_context.entities),
        "axioms": sorted(axioms, key=lambda item: (
            item["kind"], item["subject"], item["object"],
        )),
    })
    return logical_hash, hashlib.sha256(logical_hash.encode("utf-8")).hexdigest()


def _build_remote_tbox(semantic, reasoning: ReasoningContext, *, scope: str) -> tuple[bytes, dict, dict[str, str]]:
    """Emit the exact R11-supported TBox projection as deterministic Turtle.

    This exports the subset R11 sends to the remote engine: named classes plus
    active subClassOf, equivalentClass and disjointWith axioms. It prevents the
    remote engine from receiving a broader, differently interpreted ontology.
    """
    schema_context = reasoning.schema_context
    logical_hash, tbox_hash = _tbox_identity(reasoning)
    base_iri = f"urn:jonex:logic-owl:{tbox_hash}#"
    iri_by_key = {
        key: _class_iri(base_iri, key)
        for key in sorted(schema_context.entities)
    }
    lines = [
        "@prefix owl: <http://www.w3.org/2002/07/owl#> .",
        "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .",
        "",
    ]
    for key in sorted(iri_by_key):
        lines.append(f"<{iri_by_key[key]}> a owl:Class .")
    triples: set[tuple[str, str, str]] = set()
    predicates = {
        "subClassOf": "http://www.w3.org/2000/01/rdf-schema#subClassOf",
        "equivalentClass": "http://www.w3.org/2002/07/owl#equivalentClass",
        "disjointWith": "http://www.w3.org/2002/07/owl#disjointWith",
    }
    for axiom in reasoning.axioms:
        if str(axiom.get("status") or "") != "active":
            continue
        kind = str(axiom.get("kind") or "")
        predicate = predicates.get(kind)
        if predicate is None:
            continue
        subject = axiom.get("subject") or {}
        object_ref = axiom.get("object") or {}
        subject_key = schema_context.resolve_entity(subject.get("ref"))
        object_key = schema_context.resolve_entity(object_ref.get("ref"))
        if not subject_key or not object_key:
            continue
        triples.add((iri_by_key[subject_key], predicate, iri_by_key[object_key]))
    for subject, predicate, object_iri in sorted(triples):
        lines.append(f"<{subject}> <{predicate}> <{object_iri}> .")
    lines.append("")
    content = "\n".join(lines).encode("utf-8")
    artifact_sha256 = _sha256(content)
    object_key = f"reasoner/v1/tbox/{tbox_hash}/{artifact_sha256[:16]}.ttl"
    manifest_key = f"reasoner/v1/tbox/{tbox_hash}/{artifact_sha256[:16]}.manifest.json"
    manifest = {
        "contract_version": "1.0",
        "tbox_hash": tbox_hash,
        "logical_hash": logical_hash,
        "artifact": {
            "object_key": object_key,
            "sha256": artifact_sha256,
            "bytes": len(content),
            "content_type": "text/turtle",
        },
        "format": "ttl",
        "profile": "DL",
        "class_count": len(iri_by_key),
        "axiom_count": len(triples) + len(iri_by_key),
        "imports": [],
        "source": "logic_review_owl_tbox_v1",
        # These keys are ignored by the external Pydantic contract but retained in the
        # stored manifest and enrichment record for replay/audit correlation.
        "semantic_fingerprint": semantic.semantic_fingerprint,
        "schema_fingerprint": semantic.schema_fingerprint,
        "axiom_fingerprint": semantic.axiom_fingerprint,
        "scope": scope,
        "manifest_object_key": manifest_key,
        "iri_mapping": {
            iri_by_key[key]: _entity_name(schema_context, key)
            for key in sorted(iri_by_key)
        },
    }
    return content, manifest, iri_by_key


class _TboxArtifactDelivery:
    """Minimal MinIO delivery client shared by KB and reasoner through the manifest contract."""

    def __init__(self) -> None:
        self.bucket = (os.getenv("REASONER_S3_BUCKET") or "reasoner").strip()
        self.endpoint_url = (os.getenv("REASONER_S3_ENDPOINT_URL") or "http://minio:9000").strip()
        self.access_key = (os.getenv("REASONER_S3_ACCESS_KEY") or "").strip()
        self.secret_key = (os.getenv("REASONER_S3_SECRET_KEY") or "").strip()
        self.region = (os.getenv("REASONER_S3_REGION") or "us-east-1").strip()
        self.addressing_style = (os.getenv("REASONER_S3_ADDRESSING_STYLE") or "path").strip()

    async def deliver(self, content: bytes, manifest: dict) -> None:
        if not self.bucket or not self.endpoint_url or not self.access_key or not self.secret_key:
            raise ServiceUnavailableError(
                message="remote OWL reasoner artifact storage is not configured",
                details={"required": [
                    "REASONER_S3_BUCKET", "REASONER_S3_ENDPOINT_URL",
                    "REASONER_S3_ACCESS_KEY", "REASONER_S3_SECRET_KEY",
                ]},
            )
        await asyncio.to_thread(self._deliver_sync, content, manifest)

    def _deliver_sync(self, content: bytes, manifest: dict) -> None:
        import boto3
        from botocore.config import Config

        client = boto3.client(
            "s3",
            endpoint_url=self.endpoint_url,
            aws_access_key_id=self.access_key,
            aws_secret_access_key=self.secret_key,
            region_name=self.region,
            config=Config(s3={"addressing_style": self.addressing_style}),
        )
        try:
            client.head_bucket(Bucket=self.bucket)
        except Exception:
            client.create_bucket(Bucket=self.bucket)
        artifact = manifest["artifact"]
        object_key = str(artifact["object_key"])
        try:
            head = client.head_object(Bucket=self.bucket, Key=object_key)
            if str((head.get("Metadata") or {}).get("sha256") or "") == str(artifact["sha256"]):
                return
        except Exception:
            pass
        # The object key contains the content SHA. Replacing an incompatible object is
        # safe and makes interrupted uploads retryable; the reasoner verifies SHA again.
        client.put_object(
            Bucket=self.bucket,
            Key=object_key,
            Body=content,
            ContentType="text/turtle",
            Metadata={"sha256": str(artifact["sha256"])},
        )
        manifest_payload = {
            key: value for key, value in manifest.items()
            if key not in {"iri_mapping"}
        }
        client.put_object(
            Bucket=self.bucket,
            Key=str(manifest["manifest_object_key"]),
            Body=_canonical(manifest_payload).encode("utf-8"),
            ContentType="application/json",
        )


class RemoteReasonerClient:
    """Thin, fail-closed HTTP adapter for ``POST /v1/abox/realize``."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout_seconds: float | None = None,
        client_factory=None,
    ) -> None:
        self.base_url = (base_url or os.getenv("REASONER_BASE_URL") or "http://reasoner-api:8020").rstrip("/")
        self.api_key = api_key if api_key is not None else (os.getenv("REASONER_API_KEY") or "")
        self.timeout_seconds = float(
            timeout_seconds if timeout_seconds is not None
            else (os.getenv("REASONER_REALIZE_TIMEOUT_SECONDS") or "120")
        )
        self._client_factory = client_factory or httpx.AsyncClient

    async def realize(self, payload: dict) -> dict:
        if not self.api_key:
            raise ServiceUnavailableError(
                message="remote OWL reasoner API key is not configured",
                details={"required": ["REASONER_API_KEY"]},
            )
        try:
            async with self._client_factory(
                base_url=self.base_url, timeout=self.timeout_seconds,
            ) as client:
                response = await client.post(
                    "/v1/abox/realize",
                    json=payload,
                    headers={"X-API-Key": self.api_key},
                )
        except httpx.TimeoutException as exc:
            raise ServiceTimeoutError(
                message="remote OWL reasoner realization timed out",
                details={"path": "/v1/abox/realize"}, cause=exc,
            ) from exc
        except httpx.HTTPError as exc:
            raise ServiceUnavailableError(
                message="remote OWL reasoner is unavailable",
                details={"path": "/v1/abox/realize"}, cause=exc,
            ) from exc
        try:
            body = response.json()
        except ValueError:
            body = {}
        if response.status_code >= 400:
            details = body.get("details") if isinstance(body, dict) else {}
            message = body.get("message") if isinstance(body, dict) else ""
            if response.status_code in {401, 403, 503}:
                raise ServiceUnavailableError(
                    message=str(message or f"remote OWL reasoner returned {response.status_code}"),
                    details=details or {},
                )
            raise UpstreamServiceError(
                message=str(message or f"remote OWL reasoner returned {response.status_code}"),
                details={**(details or {}), "status_code": response.status_code},
            )
        if not isinstance(body, dict):
            raise UpstreamServiceError(message="remote OWL reasoner returned a malformed response")
        data = body.get("data", body)
        if not isinstance(data, dict):
            raise UpstreamServiceError(message="remote OWL reasoner returned malformed data")
        return data


def _remote_entities(
    *, prepared: list[_PreparedAssertion], response: dict, labels_by_iri: dict[str, str],
) -> list[dict]:
    types_by_individual: dict[str, list[str]] = {}
    for item in response.get("results") or []:
        if not isinstance(item, dict):
            continue
        individual_id = str(item.get("iri") or "")
        raw_types = [str(value) for value in (item.get("types") or [])]
        names = sorted({labels_by_iri[value] for value in raw_types if value in labels_by_iri})
        types_by_individual[individual_id] = names
    entities: list[dict] = []
    for assertion in prepared:
        realized = list(types_by_individual.get(assertion.individual_id) or [])
        if assertion.asserted_type not in realized:
            realized.append(assertion.asserted_type)
        realized = sorted(set(realized))
        inferred = [item for item in realized if item != assertion.asserted_type]
        entities.append({
            "individual_id": assertion.individual_id,
            "source_fact_paths": [assertion.fact_path],
            "observation_id": assertion.observation_id,
            "asserted_types": [assertion.asserted_type],
            "realized_types": realized,
            "inferred_types": inferred,
            "proof": [
                f"remote:{response.get('engine') or 'unknown'}:{item}"
                for item in inferred
            ],
        })
    return entities


async def _remote_realization(
    *, semantic, reasoning: ReasoningContext, prepared: list[_PreparedAssertion],
    scope: str, snapshot_id: str,
) -> dict:
    """Deliver a deterministic TBox manifest and realize this frozen ABox remotely.

    A remote failure propagates to logic_engine, which stores the enhancement as
    unavailable. It never substitutes a locally realized result.
    """
    content, manifest, iri_by_key = _build_remote_tbox(semantic, reasoning, scope=scope)
    await _TboxArtifactDelivery().deliver(content, manifest)
    individuals = [
        {"iri": assertion.individual_id, "class_iri": iri_by_key[assertion.class_key]}
        for assertion in prepared
    ]
    abox_key = _sha256({
        "snapshot_id": snapshot_id,
        "individuals": sorted(individuals, key=lambda item: (item["iri"], item["class_iri"])),
    })
    delivery_manifest = {
        key: value for key, value in manifest.items()
        if key not in {"semantic_fingerprint", "schema_fingerprint", "axiom_fingerprint", "scope", "manifest_object_key", "iri_mapping"}
    }
    response = await RemoteReasonerClient().realize({
        "manifest": delivery_manifest,
        "individuals": individuals,
        "mode": "A",
        "abox_key": abox_key,
        "datasource": {"kind": "document", "snapshot": snapshot_id},
    })
    entities = _remote_entities(
        prepared=prepared,
        response=response,
        labels_by_iri={
            iri: _entity_name(reasoning.schema_context, key)
            for key, iri in iri_by_key.items()
        },
    )
    remote = {
        "status": "succeeded",
        "reasoner_engine": str(response.get("engine") or "remote"),
        "reasoner_version": str(response.get("engine_version") or ""),
        "tbox_manifest": manifest,
        "entities": entities,
        "explanations": _explanations(entities),
        # The remote API returns realized types. This deterministic projection formats
        # declared disjoint axioms as review findings; it is not a local realization.
        "conflicts": _conflicts(prepared, build_index(reasoning.schema_context, reasoning.axioms)),
        "conflict_detector": "frozen_disjoint_axiom_projection",
        "remote_response": {
            "tbox_hash": response.get("tbox_hash"),
            "guard_route": response.get("guard_route"),
            "cached": bool(response.get("cached")),
            "mode": response.get("mode"),
        },
    }
    return remote


async def realize_logic_review_abox(
    tenant_id: str,
    knowledge_base_id: str,
    *,
    scope: str,
    snapshot_id: str,
    ontology_context_hash: str,
    abox_assertions: list[dict],
    mode: str,
    snapshot_canonicalizer_version: str = "",
) -> dict:
    """Realize frozen assertions exclusively through the external Reasoner.

    A current semantic fingerprint mismatch rejects the request. This prevents an old
    snapshot from being enriched with a newly edited TBox.
    """
    tenant_id = require_tenant(tenant_id)
    mode = str(mode or "").strip().lower()
    if mode not in _SUPPORTED_MODES:
        raise InvalidParameterError(message="OWL 审核增强模式必须是 shadow 或 assist")
    if not str(scope or "").strip() or not str(snapshot_id or "").strip():
        raise InvalidParameterError(message="OWL 审核增强缺少 scope 或 snapshot_id")
    if not isinstance(abox_assertions, list):
        raise InvalidParameterError(message="abox_assertions 必须是数组")
    from .ontology_canonical import CANONICALIZER_VERSION

    snapshot_version = str(snapshot_canonicalizer_version or "").strip()
    if snapshot_version and snapshot_version != CANONICALIZER_VERSION:
        raise ResourceConflictError(
            message=(
                f"本体语义指纹算法版本已变化（快照 {snapshot_version}，"
                f"当前 {CANONICALIZER_VERSION}），无法复用历史快照进行增强"
            ),
            details={
                "snapshot_id": snapshot_id,
                "reason": "canonicalizer_version_mismatch",
                "snapshot_canonicalizer_version": snapshot_version,
                "current_canonicalizer_version": CANONICALIZER_VERSION,
            },
        )
    semantic = await resolve_ontology_semantic_context(
        tenant_id, knowledge_base_id, auto_compile=False,
    )
    current_hash = semantic.semantic_fingerprint
    if ontology_context_hash and ontology_context_hash != current_hash:
        raise ResourceConflictError(
            message="本体语义上下文已变化，拒绝使用当前 TBox 增强历史快照",
            details={
                "snapshot_id": snapshot_id,
                "expected_ontology_context_hash": ontology_context_hash,
                "current_ontology_context_hash": current_hash,
            },
        )
    reasoning = _reasoning_context(semantic)
    prepared = _prepare_assertions(abox_assertions, reasoning.schema_context)
    return await _remote_realization(
        semantic=semantic,
        reasoning=reasoning,
        prepared=prepared,
        scope=scope,
        snapshot_id=snapshot_id,
    )


__all__ = [
    "RemoteReasonerClient",
    "_build_remote_tbox",
    "realize_logic_review_abox",
]
