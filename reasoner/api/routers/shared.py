"""路由层共享 helper：制品加载、暂存、入队、守卫文案、索引登记。

这些函数被多个端点复用（validate / compile / abox / explain），
因此从单个 `routes.py` 里抽出来集中维护；端点模块只做请求解析。
"""
from __future__ import annotations

import hashlib
from typing import Optional

from jonex_core.common.response import success_response

from ...contracts import JobAccepted, TboxManifest, enforce_manifest_limits
from ...errors import ArtifactIntegrityError, PayloadTooLarge
from ...jobs import JOB_KIND_VALIDATE

STAGED_KEY_TEMPLATE = "reasoner/v1/staged/{digest}/upload.ttl"

_GUARD_ENGINE_LABELS = {
    "hermit": "HermiT",
    "openllet": "Openllet",
    "konclude": "Konclude",
    "elk": "ELK",
}


def guard_rejection_message(decision) -> str:
    """守卫要求但未注册的引擎名（不能一律说 HermiT）。"""
    label = _GUARD_ENGINE_LABELS.get(decision.route, decision.route or "所需")
    return f"该 TBox 需要 {label} 引擎，但未注册"


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def record_artifact(
    artifact_repository, object_key, data, *, kind, tbox_hash=None, meta=None
) -> None:
    """best-effort 登记制品索引：失败不影响接口结果。"""
    if artifact_repository is None:
        return
    try:
        await artifact_repository.record(
            object_key=object_key,
            kind=kind,
            tbox_hash=tbox_hash,
            artifact_sha256=sha256_hex(data),
            size_bytes=len(data),
            meta=meta or {},
        )
    except Exception:  # noqa: BLE001 - 索引是旁路
        pass


async def load_artifact(
    *, manifest, content, store, settings
) -> tuple[bytes, str, Optional[TboxManifest]]:
    """返回 (bytes, tbox_hash, manifest)。inline 内容没有 manifest。"""
    if content is not None:
        data = content.encode("utf-8")
        if len(data) > settings.max_artifact_bytes:
            raise PayloadTooLarge(
                message=f"inline 内容 {len(data)} 字节超过上限",
                details={"bytes": len(data), "max_bytes": settings.max_artifact_bytes},
            )
        return data, sha256_hex(data), None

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
    return data, manifest.tbox_hash, manifest


async def resolve_artifact(payload, store, settings):
    return await load_artifact(
        manifest=payload.manifest,
        content=payload.content,
        store=store,
        settings=settings,
    )


async def stage_inline(content: bytes, tbox_hash: str, contract_version: str, store):
    """异步校验前把 inline 内容落到 MinIO，作业只带引用。"""
    digest = sha256_hex(content)
    key = STAGED_KEY_TEMPLATE.format(digest=digest)
    await store.put_bytes(key, content, content_type="text/turtle")
    return {
        "contract_version": contract_version,
        "tbox_hash": tbox_hash,
        "artifact": {"object_key": key, "sha256": digest, "bytes": len(content)},
        "format": "ttl",
    }


async def enqueue_validate(
    repository,
    store,
    *,
    manifest: Optional[TboxManifest],
    content: Optional[bytes],
    tbox_hash: str,
    contract_version: str,
    engine: str = "fake",
):
    if manifest is not None:
        manifest_payload = manifest.dict()
    else:
        manifest_payload = await stage_inline(
            content or b"", tbox_hash, contract_version, store
        )
    job, deduplicated = await repository.create(
        kind=JOB_KIND_VALIDATE,
        request={"manifest": manifest_payload},
        tbox_hash=tbox_hash,
        artifact_object_key=manifest_payload["artifact"]["object_key"],
        # 必须持久化守卫选中的引擎，否则 worker 会按仓储默认值 fake 跑
        # （白名单 builtin 的 TBox 会被伪造成 fake 报告）。
        engine=engine,
    )
    return success_response(
        JobAccepted(
            job_id=job.id,
            kind=job.kind,
            status=job.status,
            deduplicated=deduplicated,
        ).dict(),
        status_code=202,
    )


__all__ = [
    "STAGED_KEY_TEMPLATE",
    "enqueue_validate",
    "guard_rejection_message",
    "load_artifact",
    "record_artifact",
    "resolve_artifact",
    "sha256_hex",
    "stage_inline",
]
