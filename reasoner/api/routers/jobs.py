"""运维端点：作业查询/取消、制品索引查询。"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Query
from jonex_core.common.exceptions import ResourceNotFoundError
from jonex_core.common.response import success_response

from ...contracts import JobView
from ..deps import get_artifact_repository, get_repository

router = APIRouter()


@router.get("/jobs")
async def list_jobs(
    status: Optional[str] = Query(default=None),
    kind: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    repository=Depends(get_repository),
):
    rows = await repository.list_jobs(status=status, kind=kind, limit=limit)
    return success_response(
        [JobView(**row.to_dict()).dict() for row in rows]
    )


@router.get("/jobs/{job_id}")
async def get_job(job_id: str, repository=Depends(get_repository)):
    job = await repository.get(job_id)
    if job is None:
        raise ResourceNotFoundError(
            message=f"作业不存在: {job_id}", details={"job_id": job_id}
        )
    return success_response(JobView(**job.to_dict()).dict())


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, repository=Depends(get_repository)):
    job = await repository.mark_cancelled(job_id)
    return success_response(JobView(**job.to_dict()).dict())


@router.get("/artifacts")
async def list_artifacts(
    kind: Optional[str] = Query(default=None),
    prefix: Optional[str] = Query(default=None),
    tbox_hash: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    artifact_repository=Depends(get_artifact_repository),
):
    """列出制品索引行；对象本体仍在 MinIO，这里只返回键与元数据。"""
    rows = await artifact_repository.list_all(
        kind=kind, prefix=prefix, tbox_hash=tbox_hash, limit=limit
    )
    return success_response(
        {
            "counts": await artifact_repository.counts(),
            "items": [
                {
                    "object_key": row.object_key,
                    "kind": row.kind,
                    "tbox_hash": row.tbox_hash,
                    "artifact_sha256": row.artifact_sha256,
                    "size_bytes": row.size_bytes,
                    "job_id": row.job_id,
                    "meta": row.meta,
                    "created_at": row.created_at.isoformat(),
                    "last_written_at": row.last_written_at.isoformat(),
                }
                for row in rows
            ],
        }
    )


__all__ = ["router"]
