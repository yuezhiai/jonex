from fastapi import APIRouter, Depends, Request
from sqlalchemy import select

from jonex_wiki.api.deps import require_tenant
from jonex_wiki.kernel.errors import ConflictError, ValidationError
from jonex_wiki.kernel.task import TaskKind, TaskStatus
from jonex_wiki.storage.models import TaskRow
from jonex_wiki.storage.repos import DocumentRepo, TaskRepo

router = APIRouter(prefix="/api/v1/kbs/{kb_id}", tags=["compile"])


@router.post("/compile", status_code=202)
async def trigger_compile(kb_id: str, request: Request,
                          tenant_id: str = Depends(require_tenant)):
    sf = request.app.state.session_factory
    executor = request.app.state.executor
    settings = request.app.state.settings
    app = request.app.state.app
    async with app.layout.version_lock(tenant_id, kb_id), sf() as s:
        await app._require_no_mixed_compile(s, tenant_id, kb_id)
        # 幂等:queued/compiling → 409
        running = (await s.execute(select(TaskRow).where(
            TaskRow.tenant_id == tenant_id, TaskRow.kb_id == kb_id,
            TaskRow.kind == TaskKind.compile.value,
            TaskRow.status.in_([TaskStatus.queued.value, TaskStatus.compiling.value])))).scalars().first()
        if running is not None:
            raise ConflictError(f"该知识库已有进行中的编译任务 {running.task_id}")
        docs = await DocumentRepo().list_parsed_for_compile(s, tenant_id, kb_id)
        if not docs:
            raise ValidationError("该知识库没有已解析文档,无法编译")
        if len(docs) > settings.compile_max_documents:
            raise ValidationError(f"编译文档数超限: docs={len(docs)}/{settings.compile_max_documents}")
        # [jonex] P3b（方案 B）：可选 model = 本次编译要用的模型快照；缺省 = 部署默认
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 — 空 body / 非 JSON 一律当没带
            body = {}
        compile_model = str((body or {}).get("model") or "").strip()
        task = await TaskRepo().create(s, tenant_id=tenant_id, kb_id=kb_id,
                                       kind=TaskKind.compile, compile_model=compile_model)
        await s.commit()
        executor.submit(task)
        return {"task_id": task.task_id, "status": task.status}


@router.get("/versions")
async def list_versions(kb_id: str, request: Request,
                        tenant_id: str = Depends(require_tenant)):
    return await request.app.state.app.authored_versions(tenant_id, kb_id)


@router.post("/versions/{bundle_sha}/rollback")
async def rollback_version(kb_id: str, bundle_sha: str, request: Request, expected_current: str = "",
                           tenant_id: str = Depends(require_tenant)):
    return await request.app.state.app.restore_authored(tenant_id, kb_id, bundle_sha, expected_current)


@router.get("/authored-edit")
async def get_authored_edit(kb_id: str, path: str, request: Request, bundle_sha: str = "",
                            tenant_id: str = Depends(require_tenant)):
    return await request.app.state.app.get_authored_edit(tenant_id, kb_id, path, bundle_sha)


@router.post("/authored-publications")
async def publish_authored(kb_id: str, body: dict, request: Request,
                           tenant_id: str = Depends(require_tenant)):
    return await request.app.state.app.publish_authored(tenant_id, kb_id, body)


@router.get("/authored-assets/{asset_id}")
async def read_authored_asset(kb_id: str, asset_id: str, request: Request, bundle_sha: str = "",
                              tenant_id: str = Depends(require_tenant)):
    from starlette.responses import Response
    data, asset = await request.app.state.app.read_authored_asset(tenant_id, kb_id, asset_id, bundle_sha)
    return Response(data, media_type=asset["mime_type"],
                    headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})
