"""knowledge-base 客户端：logic_engine 只经 Sidecar /invoke 取 KB 数据。

**不 import capabilities.knowledge_base**（执行计划 §4.4 import 边界）：
知识库包的 `__init__` 会聚合 20+ 服务模块，会把整条实现链拖进本镜像。
"""

from __future__ import annotations

import os
from typing import Any, Optional

import httpx

from jonex_core.common.exceptions import UpstreamServiceError

KB_CAPABILITY_ID = "business.knowledge_base.v1"


def _sidecar_url() -> str:
    return (os.getenv("SIDECAR_URL") or "http://localhost:8001").rstrip("/")


def _gateway_key() -> str:
    return os.getenv("GATEWAY_API_KEY") or os.getenv("INTERNAL_API_KEY") or ""


class KnowledgeBaseClient:
    """按 action 调 knowledge-base 能力的薄客户端。"""

    def __init__(self, *, timeout: float = 60.0, transport: Optional[httpx.AsyncBaseTransport] = None) -> None:
        self._timeout = timeout
        self._transport = transport

    async def invoke(self, action: str, data: dict, *, tenant_id: str) -> Any:
        payload = {"capability_id": KB_CAPABILITY_ID, "payload": {"action": action, "data": data}}
        headers = {
            "X-API-Key": _gateway_key(),
            "X-Tenant-ID": tenant_id,
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(
            base_url=_sidecar_url(), timeout=self._timeout, transport=self._transport,
        ) as client:
            response = await client.post("/invoke", json=payload, headers=headers)
        if response.status_code >= 400:
            raise UpstreamServiceError(
                message=f"knowledge-base 调用失败: HTTP {response.status_code}",
                details={"action": action, "status": response.status_code},
            )
        body = response.json()
        if not body.get("success", True):
            # error_details 必须带出来：知识库按内容判重时会给出 duplicate_document_id，
            # 调用方靠它复用已存在的文档，而不是把重复上传当成失败。
            raise UpstreamServiceError(
                message=f"knowledge-base 返回错误: {body.get(chr(109)+chr(101)+chr(115)+chr(115)+chr(97)+chr(103)+chr(101))}",
                details={
                    "action": action,
                    "code": body.get("code"),
                    **(body.get("error_details") or {}),
                },
            )
        return body.get("data")

    async def document_parse_text(
        self, knowledge_base_id: str, document_id: str, *, tenant_id: str,
    ) -> str:
        """取文档解析出的正文（走 KB 的解析结果，不自己解析）。"""
        payload = await self.invoke(
            "get_document_parse_result",
            {"knowledge_base_id": knowledge_base_id, "document_id": document_id},
            tenant_id=tenant_id,
        )
        data = payload or {}
        if not isinstance(data, dict):
            return ""
        for key in ("markdown", "text", "content", "raw_text"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return value

        # 真形状：{"documents": {"documents": [{content_summary|content|text}, ...]}}
        # 每个 element 是一段解析产物（MinerU 的文本块 + VLM 的图片描述），把它们按顺序拼起来。
        container = data.get("documents")
        if isinstance(container, dict):
            container = container.get("documents")
        parts: list[str] = []
        if isinstance(container, list):
            for item in container:
                if not isinstance(item, dict):
                    continue
                for key in ("content", "content_summary", "text", "markdown"):
                    value = item.get(key)
                    if isinstance(value, str) and value.strip():
                        parts.append(value)
                        break
        if not parts:
            chunks = data.get("chunks") or []
            parts = [str(item.get("content") or "") for item in chunks if isinstance(item, dict)]
        return "\n".join(part for part in parts if part.strip())

    async def project_ontology_facts(
        self, knowledge_base_id: str, *, tenant_id: str,
        document_id: Optional[str] = None, limit: int = 500,
    ) -> dict:
        """当前图谱 → 事实清单（只读；供审查侧做对照）。"""
        return await self.invoke(
            "project_ontology_facts",
            {"knowledge_base_id": knowledge_base_id, "document_id": document_id, "limit": limit},
            tenant_id=tenant_id,
        )

    async def project_logic_review_instances(
        self,
        knowledge_base_id: str,
        *,
        tenant_id: str,
        document_id: str,
        run_id: str,
        file_name: str = "",
        instances: list[dict] | None = None,
    ) -> dict:
        """规则审查合格事实 → KB 本体实例（编译资产），写 Neo4j。"""
        return await self.invoke(
            "project_logic_review_instances",
            {
                "knowledge_base_id": knowledge_base_id,
                "document_id": document_id,
                "run_id": run_id,
                "file_name": file_name,
                "instances": instances or [],
            },
            tenant_id=tenant_id,
        )

    async def semantic_context(self, knowledge_base_id: str, *, tenant_id: str) -> dict:
        data = await self.invoke(
            "get_ontology_semantic_context", {"knowledge_base_id": knowledge_base_id}, tenant_id=tenant_id,
        )
        return data or {}

    async def realize_logic_review_abox(
        self,
        knowledge_base_id: str,
        *,
        tenant_id: str,
        scope: str,
        snapshot_id: str,
        ontology_context_hash: str,
        abox_assertions: list[dict],
        mode: str,
        snapshot_canonicalizer_version: str = "",
    ) -> dict:
        data = await self.invoke(
            "realize_logic_review_abox",
            {
                "knowledge_base_id": knowledge_base_id,
                "scope": scope,
                "snapshot_id": snapshot_id,
                "ontology_context_hash": ontology_context_hash,
                "snapshot_canonicalizer_version": snapshot_canonicalizer_version,
                "abox_assertions": abox_assertions,
                "mode": mode,
            },
            tenant_id=tenant_id,
        )
        return data or {}

    async def list_documents(
        self, knowledge_base_id: str, *, tenant_id: str, folder_id: str = "",
    ) -> list[dict]:
        payload = {"knowledge_base_id": knowledge_base_id}
        if folder_id:
            payload["folder_id"] = folder_id
        data = await self.invoke("list_documents", payload, tenant_id=tenant_id) or {}
        items = data.get("items") if isinstance(data, dict) else data
        return list(items or [])

    async def get_document(
        self, knowledge_base_id: str, document_id: str, *, tenant_id: str,
    ) -> dict:
        data = await self.invoke(
            "get_document", {"knowledge_base_id": knowledge_base_id, "document_id": document_id},
            tenant_id=tenant_id,
        )
        return data or {}
