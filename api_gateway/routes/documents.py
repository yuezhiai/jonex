"""文档上传入口（按知识库类型分发）。

为什么单独一个路由文件、且不挂在 `/knowledge-base` 前缀下：上传是**网关的入口**，
落到哪张文件表由知识库类型决定 —— 规则引擎（jonex_logic）落 logic_engine 自己的文件表，
其余落 knowledge_base。把这条路径留在 knowledge-base 下，等于在路由上宣称
"规则引擎的文件也归知识库"，与它独立部署的定位冲突。
"""

from __future__ import annotations

import hashlib
import os
from typing import Any, Optional
from uuid import uuid4

from fastapi import APIRouter, File, Form, Request, UploadFile

from api_gateway.routes.knowledge_base import (
    _LOGIC_CAPABILITY_ID,
    _call_kb_capability,
    _invoke_sidecar_capability,
    _is_logic_kb,
    _media_type_with_charset,
    _parse_upload_metadata,
    logger,
)
from jonex_core.common import get_object_storage
from jonex_core.common.exceptions import InvalidParameterError
from jonex_core.common.i18n import translate
from jonex_core.common.object_storage import build_object_key
from jonex_core.common.response import success_response
from jonex_core.common.tenant import extract_tenant_id

router = APIRouter()


@router.post("/documents/upload", summary="上传文档（按知识库类型分发）")
async def upload_document(
    request: Request,
    file: UploadFile = File(None, description="上传的文件（COS 直传模式可不传）"),
    knowledge_base_id: str = Form(..., min_length=1, max_length=128, description="知识库 ID"),
    storage_key: Optional[str] = Form(None, description="COS 预上传后的对象键（COS 直传模式）"),
    storage_backend: Optional[str] = Form(None, description="存储后端，cos 或 local"),
    doc_id: Optional[str] = Form(None, description="文档 ID（COS 直传模式）"),
    file_name: Optional[str] = Form(None, description="文件名（COS 直传模式必传）"),
    mime_type: Optional[str] = Form(None, description="文件 MIME 类型"),
    folder_id: Optional[str] = Form(None, description="文件夹 ID（归属到指定文件夹）"),
    metadata: Optional[str] = Form(None, description="额外元数据（JSON 字符串）"),
):
    """上传文档：字节由网关接收，按 kb_type 分发到对应引擎的文件表。

    两种模式：
    - 传统模式：网关接收字节 → 写对象存储 → 把 storage_key 交给能力层
    - 直传模式：客户端先 PUT 到对象存储，这里只带 storage_key 确认
    """
    tenant_id = extract_tenant_id(request)
    # 先解析再落对象：metadata 非法时不该把文件写进存储留下孤儿对象
    parsed_metadata = _parse_upload_metadata(metadata)

    payload: dict[str, Any] = {
        "knowledge_base_id": knowledge_base_id,
    }
    if folder_id:
        payload["folder_id"] = folder_id

    if storage_key:
        if doc_id:
            payload["doc_id"] = doc_id
        payload["file_name"] = file_name or storage_key.rsplit("/", 1)[-1]
        payload["file_path"] = storage_key
        payload["storage_key"] = storage_key
        # S3 兼容：前端未显式指定时跟随平台全局配置，不硬编码 cos
        _env_backend = (os.getenv("OBJECT_STORAGE_BACKEND", "local") or "local").strip().lower()
        payload["storage_backend"] = storage_backend or (
            _env_backend if _env_backend in ("cos", "s3") else "local"
        )
        if mime_type:
            payload["mime_type"] = mime_type
    else:
        if file is None:
            raise InvalidParameterError(
                message=translate(
                    "err.kb.cos_upload_or_storage_key",
                    fallback="传统模式必须上传文件，或直传模式请传入 storage_key",
                )
            )
        content = await file.read()
        if not content:
            raise InvalidParameterError(
                message=translate("err.kb.upload_file_required", fallback="上传文件不能为空")
            )

        backend = os.getenv("OBJECT_STORAGE_BACKEND", "local").strip().lower()
        doc_id = str(uuid4())
        new_key = build_object_key(tenant_id, knowledge_base_id, doc_id, file.filename)
        await get_object_storage().put_bytes(
            new_key, content, content_type=_media_type_with_charset(file.content_type)
        )

        payload["doc_id"] = doc_id
        payload["file_name"] = file.filename or "unnamed"
        payload["mime_type"] = file.content_type
        # 内容哈希随上传带下去：引擎侧据此复用同内容材料，不再重复解析、重复入库
        payload["content_hash"] = hashlib.sha256(content).hexdigest()
        payload["file_size"] = len(content)
        payload["storage_key"] = new_key
        payload["storage_backend"] = backend
        logger.info("Gateway 上传文件: backend=%s key=%s (%d bytes)", backend, new_key, len(content))

    if parsed_metadata:
        payload["metadata"] = parsed_metadata

    if await _is_logic_kb(request, knowledge_base_id):
        # 规则引擎：文件归 logic_engine 自己的表，解析也由它接 jonex-anything
        logic_payload = {
            "knowledge_base_id": knowledge_base_id,
            "doc_id": payload.get("doc_id") or "",
            "file_name": payload.get("file_name") or "",
            "file_size": payload.get("file_size") or 0,
            "mime_type": payload.get("mime_type") or "",
            "storage_backend": payload.get("storage_backend") or "local",
            "storage_key": payload.get("storage_key") or payload.get("file_path") or "",
            "content_hash": payload.get("content_hash") or "",
            "folder_id": payload.get("folder_id") or "",
            "metadata": payload.get("metadata") or {},
        }
        result = await _invoke_sidecar_capability(
            request, "upload_logic_document", logic_payload,
            capability_id=_LOGIC_CAPABILITY_ID, timeout=180.0,
        )
        return success_response(data=result)

    result = await _call_kb_capability(request, "upload_document", payload)
    return success_response(data=result)


@router.post("/documents/upload-only", summary="上传文档（只落文件、不触发处理）")
async def upload_document_only(
    request: Request,
    file: UploadFile = File(None, description="上传的文件（直传模式可不传）"),
    knowledge_base_id: str = Form(..., min_length=1, max_length=128, description="知识库 ID"),
    storage_key: Optional[str] = Form(None, description="预上传后的对象键（直传模式）"),
    storage_backend: Optional[str] = Form(None, description="存储后端，cos 或 local"),
    doc_id: Optional[str] = Form(None, description="文档 ID（直传模式）"),
    file_name: Optional[str] = Form(None, description="文件名（直传模式必传）"),
    mime_type: Optional[str] = Form(None, description="文件 MIME 类型"),
    folder_id: Optional[str] = Form(None, description="文件夹 ID"),
    metadata: Optional[str] = Form(None, description="额外元数据（JSON 字符串）"),
):
    """**只落文件、不触发解析/编译**。

    与 `/documents/upload` 的唯一区别：能力层收到 `trigger_processing=false`，
    文档行停在 PENDING，不建接管行、不提交任务。任务定义执行时，前端先调本接口
    拿到 `{document_id, file_name}`，再作为 `inputs.document` 传给执行接口。

    ⚠️ 不能复用 `/documents/upload`：那条会在上传时立刻提交系统定义的处理任务，
    同一份文件会被处理两遍。
    """
    tenant_id = extract_tenant_id(request)
    parsed_metadata = _parse_upload_metadata(metadata)

    payload: dict[str, Any] = {"knowledge_base_id": knowledge_base_id}
    if folder_id:
        payload["folder_id"] = folder_id

    if storage_key:
        if doc_id:
            payload["doc_id"] = doc_id
        payload["file_name"] = file_name or storage_key.rsplit("/", 1)[-1]
        payload["file_path"] = storage_key
        payload["storage_key"] = storage_key
        _env_backend = (os.getenv("OBJECT_STORAGE_BACKEND", "local") or "local").strip().lower()
        payload["storage_backend"] = storage_backend or (
            _env_backend if _env_backend in ("cos", "s3") else "local"
        )
        if mime_type:
            payload["mime_type"] = mime_type
    else:
        if file is None:
            raise InvalidParameterError(
                message=translate(
                    "err.kb.cos_upload_or_storage_key",
                    fallback="传统模式必须上传文件，或直传模式请传入 storage_key",
                )
            )
        content = await file.read()
        if not content:
            raise InvalidParameterError(
                message=translate("err.kb.upload_file_required", fallback="上传文件不能为空")
            )
        backend = os.getenv("OBJECT_STORAGE_BACKEND", "local").strip().lower()
        doc_id = str(uuid4())
        new_key = build_object_key(tenant_id, knowledge_base_id, doc_id, file.filename)
        await get_object_storage().put_bytes(
            new_key, content, content_type=_media_type_with_charset(file.content_type)
        )
        payload["doc_id"] = doc_id
        payload["file_name"] = file.filename or "unnamed"
        payload["mime_type"] = file.content_type
        # 内容哈希随上传带下去：引擎侧据此复用同内容材料，不再重复解析、重复入库
        payload["content_hash"] = hashlib.sha256(content).hexdigest()
        payload["file_size"] = len(content)
        payload["storage_key"] = new_key
        payload["storage_backend"] = backend

    if parsed_metadata:
        payload["metadata"] = parsed_metadata

    result = await _call_kb_capability(request, "upload_document_only", payload)
    # 对外契约用 `document_id`（执行接口的 inputs.document 取这个键）
    data = dict(result or {})
    if "document_id" not in data and data.get("id"):
        data["document_id"] = data["id"]
    return success_response(data=data)


__all__ = ["router"]
