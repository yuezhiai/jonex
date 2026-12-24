"""规则引擎自己的文件表：上传落行 + 解析（走 jonex-anything）。

边界（R11）：文件归 `logic_engine.knowledge_documents`，上传仍由网关接收、按 kb_type
分发到这里；解析改走 `atomic.jonex_anything.v1`（atomic-rag 要下线）。

解析流程：

```text
上传 → 落行(status=uploaded)
  文本类  → 直接读字节写 parsed_text，status=parsed
  其它    → insert(file_url|local_path) 拿 task_id，status=parsing
            → 轮询 get_task_status(PENDING→PARSING→PROJECTING→SUCCEEDED|FAILED)
            → SUCCEEDED: list_chunks 按 chunk_index 拼成 parsed_text，status=parsed
            → FAILED:    status=parse_failed + 错误写 parse_error
```

为什么解析在**上传时**就发起、而不是等审查：审查是批次级的，一份 PDF 解析几十秒，
放到 capture 里会拖慢整批；上传时先跑，审查时通常已经 parsed。
"""

from __future__ import annotations

import asyncio
import base64
import os
import uuid
from datetime import datetime
from typing import Optional

from jonex_core.common import get_logger
from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import ResourceNotFoundError
from jonex_core.common.object_storage import get_object_storage_for
from jonex_core.common.tenant import require_tenant

from ..models.logic_kb import (
    STATUS_PARSE_FAILED,
    STATUS_PARSED,
    STATUS_PARSING,
    STATUS_UPLOADED,
    LogicKnowledgeDocument,
)
from ..repository.logic_kb_repository import LogicKnowledgeDocumentRepository

logger = get_logger("logic_engine.documents")

TEXT_MIME_TYPES = frozenset({
    "application/json", "application/xml", "application/x-yaml", "application/yaml",
})
PARSE_TIMEOUT_ENV = "LOGIC_PARSE_TIMEOUT_SECONDS"


def _is_text_like(mime_type: str, file_name: str) -> bool:
    mime = (mime_type or "").strip().lower()
    if mime.startswith("text/") or mime in TEXT_MIME_TYPES:
        return True
    if not mime:
        return (file_name or "").lower().endswith((".txt", ".md", ".csv", ".json", ".yaml", ".yml"))
    return False


class LogicDocumentService:
    """文件表读写 + 解析编排。"""

    def __init__(
        self,
        *,
        session_cm=get_db_session,
        storage_for=get_object_storage_for,
        anything_client=None,
    ) -> None:
        self._session_cm = session_cm
        self._storage_for = storage_for
        self._anything = anything_client

    def _anything_client(self):
        if self._anything is None:
            from jonex_core.capability.atomic.jonex_anything.client import (
                get_jonex_anything_client,
            )

            self._anything = get_jonex_anything_client()
        return self._anything

    async def _load(self, session, tenant_id: str, document_id: str) -> LogicKnowledgeDocument:
        row = await LogicKnowledgeDocumentRepository(session).get_scoped(tenant_id, document_id)
        if row is None:
            raise ResourceNotFoundError(
                message=f"文件不存在: {document_id}", details={"document_id": document_id},
            )
        return row

    # ── 写：注册上传 ──────────────────────────────────────────────────────
    async def register(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        *,
        doc_id: str = "",
        file_name: str,
        file_size: int = 0,
        mime_type: str = "",
        storage_backend: str = "local",
        storage_key: str = "",
        content_hash: str = "",
        folder_id: str = "",
        metadata: Optional[dict] = None,
    ) -> dict:
        """落一行文件记录；同一 doc_id 重复上传按幂等更新。

        同一份文件（content_hash 相同）在本库已有材料时**复用那一份**，不新建行、不重解析：
        实测把同一张标签图传两次会解析出两份一模一样的描述，审查里也会出现两条重复材料。
        """
        tenant_id = require_tenant(tenant_id)
        document_id = doc_id or uuid.uuid4().hex
        async with self._session_cm() as session:
            repo = LogicKnowledgeDocumentRepository(session)
            if content_hash:
                existing = await repo.find_by_content_hash(tenant_id, knowledge_base_id, content_hash)
                if existing is not None and str(existing.id) != document_id:
                    payload = existing.to_dict()
                    payload["duplicate_of"] = str(existing.id)
                    return payload
            row = await repo.get_scoped(tenant_id, document_id)
            if row is None:
                row = await repo.create(
                    id=document_id,
                    tenant_id=tenant_id,
                    knowledge_base_id=knowledge_base_id,
                    folder_id=folder_id or "",
                    file_name=file_name or "",
                    file_size=int(file_size or 0),
                    mime_type=mime_type or "",
                    storage_backend=storage_backend or "local",
                    storage_key=storage_key or "",
                    content_hash=content_hash or "",
                    status=STATUS_UPLOADED,
                    extra_metadata=metadata or {},
                    is_deleted=0,
                )
            else:
                row.file_name = file_name or row.file_name
                row.file_size = int(file_size or row.file_size or 0)
                row.mime_type = mime_type or row.mime_type
                row.storage_backend = storage_backend or row.storage_backend
                row.storage_key = storage_key or row.storage_key
                if content_hash:
                    row.content_hash = content_hash
                if folder_id:
                    row.folder_id = folder_id
            await session.commit()
            payload = row.to_dict()

        if payload["status"] == STATUS_PARSED:
            return await self.get_document(tenant_id, document_id)
        return await self.start_parse(tenant_id, document_id)

    async def start_parse(self, tenant_id: str, document_id: str) -> dict:
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await self._load(session, tenant_id, document_id)
            snapshot = row.to_dict()

        if _is_text_like(snapshot.get("mime_type") or "", snapshot.get("file_name") or ""):
            try:
                data = await self._storage_for(
                    snapshot.get("storage_backend") or "local",
                ).get_bytes(snapshot.get("storage_key") or "")
            except Exception as exc:  # noqa: BLE001
                return await self._mark_failed(tenant_id, document_id, f"读取原文失败: {exc}")
            async with self._session_cm() as session:
                row = await self._load(session, tenant_id, document_id)
                row.parsed_text = data.decode("utf-8", errors="replace")
                row.status = STATUS_PARSED
                row.parsed_at = datetime.now()
                row.parse_error = ""
                await session.commit()
                return row.to_dict()

        try:
            task = await self._submit_to_engine(snapshot)
        except Exception as exc:  # noqa: BLE001
            logger.warning("投递解析任务失败: doc=%s %s", document_id, exc)
            return await self._mark_failed(tenant_id, document_id, str(exc)[:500])
        async with self._session_cm() as session:
            row = await self._load(session, tenant_id, document_id)
            row.parse_task_id = str((task or {}).get("task_id") or "")
            row.status = STATUS_PARSING
            row.parse_error = ""
            await session.commit()
            payload = row.to_dict()

        # 投递完就地起一个轮询任务：之前只有 capture/规制解析会顺手 ensure_parsed，
        # 上传材料在界面上会一直停在 parsing，直到有人点刷新（实测 5 张图全卡住）。
        # 进程重启丢任务不要紧：capture 的 ensure_parsed 仍是权威路径，会懒兜底。
        asyncio.create_task(self._poll_until_parsed(tenant_id, document_id))
        return payload

    async def _poll_until_parsed(
        self, tenant_id: str, document_id: str, *, attempts: int = 60, interval: float = 5.0,
    ) -> None:
        """后台把 parsing 推到终态；超过 attempts*interval 就放弃，交给懒兜底。"""
        for _ in range(attempts):
            await asyncio.sleep(interval)
            try:
                payload = await self.refresh(tenant_id, document_id)
            except Exception as exc:  # noqa: BLE001 —— 轮询失败不该影响上传方
                logger.warning("解析状态轮询失败: doc=%s %s", document_id, exc)
                return
            if (payload or {}).get("status") in (STATUS_PARSED, STATUS_PARSE_FAILED):
                return

    async def _submit_to_engine(self, snapshot: dict) -> dict:
        """把文件交给 jonex-anything：优先给**共享卷上的本地路径**，拿不到才退回预签名 URL。

        为什么要先落共享卷：对象存储的预签名 URL 在引擎侧实测会 403（同一 URL 在宿主机、
        logic-engine、jonex-anything 三处都是 403，说明是签名/桶策略问题，不是网络），
        而引擎要求 local_path 落在它自己的 KB_INPUT_DIR 内。logic-engine 也挂了同一个
        inputs 卷，所以直接下载到该卷再传路径，既绕开签名问题，也不怕 URL 过期。
        """
        backend = snapshot.get("storage_backend") or "local"
        key = snapshot.get("storage_key") or ""
        storage = self._storage_for(backend)
        local_path: Optional[str] = None
        file_url = ""
        fs_path = getattr(storage, "fs_path", None)
        if fs_path is not None:
            local_path = fs_path(key)
        if not local_path:
            local_path = await self._stage_to_shared_volume(storage, key, snapshot)
        if not local_path:
            file_url = await storage.presigned_url(key, snapshot["tenant_id"])
        return await self._anything_client().insert(
            tenant_id=snapshot["tenant_id"],
            knowledge_base_id=snapshot["knowledge_base_id"],
            document_id=snapshot["id"],
            file_name=snapshot.get("file_name") or None,
            file_url=file_url or "",
            local_path=local_path,
            # 引擎侧上限 128 字符，且同键不同载荷会被拒（"idempotency_key 已属于另一个作用域"）。
            # 键里必须带文档 id：只用 content_hash 会让"同内容的新文档"和"上次失败重试"
            # 撞在一起 —— 实测重试就被这条挡住过。
            # 带一次性 nonce：失败后重试必须新建 ingest 任务（同键会命中旧的 FAILED 任务被复用）
            idempotency_key=f"{snapshot['id']}:{(snapshot.get('content_hash') or '')[:24]}:{uuid.uuid4().hex[:8]}",
        )

    async def _stage_to_shared_volume(self, storage, key: str, snapshot: dict) -> Optional[str]:
        """把对象存储里的文件下载到共享 inputs 卷，返回引擎能读的绝对路径。

        路径按 `{KB_INPUT_DIR}/logic-parse/{doc}/{file_name}` 组织：与引擎挂载点一致，
        同文档重复投递命中同一路径（不会无限堆临时文件）。
        """
        root = os.getenv("KB_INPUT_DIR", "/app/inputs").rstrip("/")
        document_id = str(snapshot.get("id") or "")
        file_name = str(snapshot.get("file_name") or "file")
        safe_name = "".join(
            char for char in file_name if char.isalnum() or char in "._-"
        ) or "file"
        target_dir = f"{root}/logic-parse/{document_id}"
        target = f"{target_dir}/{safe_name}"
        try:
            os.makedirs(target_dir, exist_ok=True)
            await storage.get_to_path(key, target)
        except Exception as exc:  # noqa: BLE001 —— 落卷失败就退回预签名 URL
            logger.warning("落共享卷失败（退回预签名 URL）: key=%s %s", key, exc)
            return None
        if not os.path.exists(target):
            return None
        return target
    async def _mark_failed(self, tenant_id: str, document_id: str, message: str) -> dict:
        async with self._session_cm() as session:
            row = await self._load(session, tenant_id, document_id)
            row.status = STATUS_PARSE_FAILED
            row.parse_error = message or "解析失败"
            await session.commit()
            return row.to_dict()

    # ── 写：推进解析状态 ──────────────────────────────────────────────────
    async def refresh(
        self, tenant_id: str, document_id: str, *, retry_failed: bool = False,
    ) -> dict:
        """刷新解析状态。

        `retry_failed=True`（用户手动刷新触发）：上次解析失败时重投一次。
        默认 False（capture 的 ensure_parsed / 轮询）保持「失败即终态、不自动重试」。
        """
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await self._load(session, tenant_id, document_id)
            snapshot = row.to_dict()
        if snapshot["status"] == STATUS_PARSED:
            return snapshot
        if snapshot["status"] == STATUS_PARSE_FAILED:
            if not retry_failed:
                return snapshot
            return await self.start_parse(tenant_id, document_id)
        task_id = snapshot.get("parse_task_id") or ""
        if not task_id:
            return await self.start_parse(tenant_id, document_id)

        try:
            task = await self._anything_client().get_task_status(
                task_id=task_id, tenant_id=tenant_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("查询解析状态失败: doc=%s %s", document_id, exc)
            return snapshot
        state = str((task or {}).get("status") or "").upper()
        if state == "FAILED":
            return await self._mark_failed(
                tenant_id, document_id,
                str((task or {}).get("error_message") or (task or {}).get("error_code") or "解析失败"),
            )
        if state != "SUCCEEDED":
            return snapshot

        try:
            chunks = await self._anything_client().list_chunks(
                document_id=document_id,
                knowledge_base_id=snapshot["knowledge_base_id"],
                tenant_id=tenant_id,
            )
        except Exception as exc:  # noqa: BLE001
            return await self._mark_failed(tenant_id, document_id, f"读取解析结果失败: {exc}")
        items = sorted(
            (chunks or {}).get("chunks") or [],
            key=lambda item: int(item.get("chunk_index") or 0),
        )
        parsed_text = "\n".join(str(item.get("content") or "") for item in items).strip()
        if not parsed_text:
            return await self._mark_failed(tenant_id, document_id, "解析结果为空")
        async with self._session_cm() as session:
            row = await self._load(session, tenant_id, document_id)
            row.parsed_text = parsed_text
            row.status = STATUS_PARSED
            row.parsed_at = datetime.now()
            row.parse_error = ""
            await session.commit()
            return row.to_dict()

    async def ensure_parsed(
        self, tenant_id: str, document_id: str, *, timeout_seconds: Optional[float] = None,
    ) -> dict:
        """审查前确保解析产物在手：没解析过就推进，还在解析就等（有上限）。"""
        try:
            timeout = float(
                timeout_seconds if timeout_seconds is not None
                else os.getenv(PARSE_TIMEOUT_ENV, "180")
            )
        except ValueError:
            timeout = 180.0
        loop = asyncio.get_event_loop()
        deadline = loop.time() + max(1.0, timeout)
        while True:
            row = await self.refresh(tenant_id, document_id)
            if row.get("status") in (STATUS_PARSED, STATUS_PARSE_FAILED):
                return row
            if loop.time() >= deadline:
                return row
            await asyncio.sleep(2.0)

    # ── 读 ────────────────────────────────────────────────────────────────
    async def list_documents(
        self, tenant_id: str, knowledge_base_id: str, *, folder_id: str = "",
    ) -> list[dict]:
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            rows = await LogicKnowledgeDocumentRepository(session).list_by_kb(
                tenant_id, knowledge_base_id, folder_id=folder_id,
            )
            return [row.to_dict() for row in rows]

    async def get_document(self, tenant_id: str, document_id: str) -> dict:
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            return (await self._load(session, tenant_id, document_id)).to_dict()

    async def parsed_text(self, tenant_id: str, document_id: str) -> str:
        """正文单独取：`to_dict` 不带它（列表页不需要几十 KB 的正文）。"""
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            return (await self._load(session, tenant_id, document_id)).parsed_text or ""

    async def file_data_url(self, tenant_id: str, document_id: str) -> dict:
        """原文图片的 data URL（内联 base64，前端 <img> 直接显示）。

        只处理 image/*；其它类型返回空 data_url（前端仍走文本/正文展示）。
        """
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await self._load(session, tenant_id, document_id)
        snapshot = row.to_dict()
        mime = str(snapshot.get("mime_type") or "").lower()
        if not mime.startswith("image/"):
            return {
                "document_id": document_id,
                "file_name": snapshot.get("file_name") or "",
                "mime_type": mime,
                "data_url": "",
            }
        data = await self._storage_for(snapshot.get("storage_backend") or "local").get_bytes(
            snapshot.get("storage_key") or ""
        )
        encoded = base64.b64encode(data).decode("ascii")
        return {
            "document_id": document_id,
            "file_name": snapshot.get("file_name") or "",
            "mime_type": mime,
            "data_url": f"data:{mime};base64,{encoded}",
        }

    async def chunk_spans(self, tenant_id: str, document_id: str) -> dict:
        """原文坐标（bbox）：按 chunk 返回 span 列表 + chunk 文本。

        前端用 chunk 文本算出「引文 quote → 全局偏移」，再与 span 的 text_start/text_end
        求交，命中的 span 用 bbox 在图片上画高亮框。
        """
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await self._load(session, tenant_id, document_id)
        snapshot = row.to_dict()
        kb_id = str(snapshot["knowledge_base_id"])
        chunks = await self._anything_client().list_chunks(
            document_id=document_id, knowledge_base_id=kb_id, tenant_id=tenant_id,
        )
        items = sorted(
            (chunks or {}).get("chunks") or [],
            key=lambda item: int(item.get("chunk_index") or 0),
        )
        indexes = [int(item.get("chunk_index") or 0) for item in items]
        spans_by_index: dict[int, list] = {}
        if indexes:
            try:
                spans_resp = await self._anything_client().list_chunk_spans(
                    document_id=document_id, knowledge_base_id=kb_id,
                    tenant_id=tenant_id, chunk_indexes=indexes,
                ) or {}
                for entry in spans_resp.get("items") or []:
                    spans_by_index[int(entry.get("chunk_index") or 0)] = entry.get("spans") or []
            except Exception as exc:  # noqa: BLE001 —— 坐标拿不到就降级为纯文本高亮
                logger.warning("读取原文坐标失败: doc=%s %s", document_id, exc)
        return {
            "document_id": document_id,
            "chunks": [
                {
                    "chunk_index": int(item.get("chunk_index") or 0),
                    "content": str(item.get("content") or ""),
                    "spans": spans_by_index.get(int(item.get("chunk_index") or 0), []),
                }
                for item in items
            ],
        }

    async def soft_delete(self, tenant_id: str, document_id: str) -> dict:
        """软删：行留着（历史快照/计划仍按 id 读得到），只是不再出现在清单里。"""
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await self._load(session, tenant_id, document_id)
            row.is_deleted = 1
            await session.commit()
            return row.to_dict()

    async def find_by_content_hash(
        self, tenant_id: str, knowledge_base_id: str, content_hash: str,
    ) -> Optional[dict]:
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await LogicKnowledgeDocumentRepository(session).find_by_content_hash(
                tenant_id, knowledge_base_id, content_hash,
            )
            return row.to_dict() if row is not None else None


__all__ = ["LogicDocumentService"]
