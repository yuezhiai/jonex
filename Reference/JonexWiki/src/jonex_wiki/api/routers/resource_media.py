from fastapi import APIRouter, Depends, Request
from jonex_wiki.api.deps import require_tenant
from jonex_wiki.domain.reading.resource_stream import media_response, source_original_response
from jonex_wiki.kernel.errors import NotFoundError
from jonex_wiki.storage.repos import DocumentRepo

router = APIRouter()

@router.get("/images/{kb_id}/{asset_id}")
async def read_image(kb_id: str, asset_id: str, revision: str, document_id: str,
                     request: Request, variant: str = "preview",
                     tenant_id: str = Depends(require_tenant)):
    from jonex_wiki.domain.reading.image_stream import image_response
    app = request.app.state.app
    return await image_response(request.app.state.app.layout, tenant_id, kb_id, revision,
        asset_id, document_id, variant, request.headers,
        visibility_guard=lambda pub: app._ensure_read_visible(tenant_id, kb_id, pub))

@router.get("/media/{kb_id}/{object_id}")
async def read_media(kb_id: str, object_id: str, revision: str, request: Request,
                     tenant_id: str = Depends(require_tenant)):
    app = request.app.state.app
    return await media_response(app.layout, tenant_id, kb_id, revision, object_id, request.headers,
        visibility_guard=lambda pub: app._ensure_read_visible(tenant_id, kb_id, pub))


@router.get("/original/{kb_id}/{document_id}")
async def read_source_original(kb_id: str, document_id: str, revision: str, request: Request,
                               tenant_id: str = Depends(require_tenant)):
    app = request.app.state.app

    async def require_visible(_publication):
        async with app.session_factory() as session:
            document = await DocumentRepo().get(session, tenant_id, kb_id, document_id)
            if document is None or document.deleted_at is not None:
                raise NotFoundError("RESOURCE_ORIGINAL_UNAVAILABLE")

    return await source_original_response(app.layout, tenant_id, kb_id, revision, document_id,
                                          request.headers, visibility_guard=require_visible)
