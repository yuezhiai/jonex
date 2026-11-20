# [jonex] Jonex新增文件 — JonexAnything 客户端（knowledge_base 侧接口）
"""JonexAnything 客户端（spec §5.7）。

只支持 MOCK / REMOTE —— 与 `get_jonex_wiki_client()` 同构：引擎与适配器同进程
（B1），REMOTE 指向的就是那个能力容器。`LOCAL` 显式报错而不是静默回落。

调用链：`knowledge_base → Sidecar /invoke → atomic.jonex_anything.v1`。
payload 形状与 `jonex_wiki` 钉死同一套：`{action, knowledge_base_id, data}`；
`tenant_id` 走 body 顶层 + `X-Tenant-ID` 头，**不放进 payload**。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from jonex_core.capability.locator import CapabilityMode, get_locator
from jonex_core.common.exceptions import (
    AuthError,
    CapabilityInvokeError,
    InvalidParameterError,
    JonexException,
    OperationNotSupportedError,
    ResourceNotFoundError,
    UpstreamServiceError,
)

CAPABILITY_ID = "atomic.jonex_anything.v1"

# 引擎 `AppError.code` → 平台异常。**这是跨进程契约**（`jonex_anything/kernel/errors.py`
# 里每个 code 都带着一个有意的状态码），照它还原：
#   · 400 类（validation_error / file_source_unparsable / invalid_tenant）—— 调用方传错了；
#   · 502 类（upstream_error / fetch_failed）—— 责任在对面（取件 URL 过期 / MinerU 挂了），
#     塌成 500 会把排查方向指错；
#   · 401（unauthorized）—— 引擎侧鉴权失败；
#   · task_not_found 是适配器自己造的（引擎用 None 表示「不存在或跨租户」）。
_ENGINE_ERROR_MAP: dict[str, type[JonexException]] = {
    "task_not_found": ResourceNotFoundError,
    "validation_error": InvalidParameterError,
    "file_source_unparsable": InvalidParameterError,
    "invalid_tenant": InvalidParameterError,
    "MISSING_PARAM": InvalidParameterError,
    "unauthorized": AuthError,
    "upstream_error": UpstreamServiceError,
    "fetch_failed": UpstreamServiceError,
}

# `details.error_code` 缺失时的兜底：**被 `validate_input` 拦下的请求就是这种情况**
# —— 基类 `__call__` 造的 400 响应不带 details。没有这条，「document_id 传成 None」
# 会变成一个 500，而调用方据此决定「要不要重试」时会被误导。
_STATUS_FALLBACK_MAP: dict[int, type[JonexException]] = {
    400: InvalidParameterError,
    401: AuthError,
    404: ResourceNotFoundError,
    502: UpstreamServiceError,
}


class JonexAnythingClient(ABC):
    """knowledge_base 调 jonex_anything 的抽象接口。"""

    async def get_delivery(self, *, document_id: str, knowledge_base_id: str,
                           tenant_id: str) -> dict[str, Any]:
        """读取同一快照的任务身份、切片和时空锚点；不改变解析引擎。"""
        raise NotImplementedError("This adapter does not expose versioned delivery")

    @abstractmethod
    async def insert(self, *, file_url: str = "", tenant_id: str,
                     knowledge_base_id: str, document_id: str,
                     preset: str | None = None,
                     file_name: str | None = None,
                     idempotency_key: str | None = None,
                     modality_enrich: bool | None = None,
                     deliver_raw_artifact: bool | None = None,
                     artifact_kind: str | None = None,
                     local_path: str | None = None,
                     content_generation: int | None = None) -> dict[str, Any]:
        """投递一次摄取，立刻返回 `{"task_id": ...}`；执行在引擎后台跑。

        `idempotency_key` 是引擎侧的任务去重键：同键重复投递复用同一任务行，
        不会重复解析。要「同一文档重复上传不重复干活」就得带上它。

        `modality_enrich`（P3b / D4 第二层）是**per-task 富化开关**：
        `True` / `False` 明确覆盖引擎的全局总闸，`None` = **没指定、跟随总闸**。
        **`None` 时不上线**（`_invoke` 的 data 里没有这个键）—— 与 `preset` /
        `file_name` 同一口径：把 `None` 送出去等于让引擎去猜「是没给，还是显式要默认」。
        两侧都缺省不发，所以这一列在「没人指定」时**恒为 NULL**，而不是某个默认值。

        `deliver_raw_artifact`（P3b）是**per-task 原始解析产物交付开关**：为 `True`
        时引擎把 MinerU `content_list` 落到共享卷
        `{KB_INPUT_DIR}/parsed/{document_id}/`（jonex_wiki 编译读它）。
        与 `modality_enrich` 同纪律：**`None` 时不上线** —— 「没给」不等于
        「明确不要」，把两者合并会让缺省调用在将来语义变化时静默改向。

        `artifact_kind`（P4b）**点名产物格式**：`content_list`（wiki raw）或
        `content_md`（openkb 的 `content.md` + `assets/`）。它**优先于**
        `deliver_raw_artifact`：旧调用方只开布尔 = `content_list`，新调用方直接
        点名（openkb 走 `content_md`）。`None` 时不上线，同上面同纪律。

        `local_path`（P4b）是 **local 对象存储**文档在共享卷上的绝对路径：
        非空时引擎**优先读它**（复制到临时文件后解析），`file_url` 可以不传。
        守卫：路径必须落在引擎的 `KB_INPUT_DIR` 内，否则任务明确失败。
        `None` 时不上线（照旧走预签名 URL）。`file_url` 与 `local_path`
        **至少一个**：两者都空会在引擎侧校验期被拒（400，不是 500）。

        `content_generation`（rev2 §4.4）是**平台代次**：引擎只原样落列、**仅溯源**，
        语义由平台侧解释。与 `modality_enrich` 同纪律：**`None` 时不上线**，
        两侧都缺省不发 ⇒ 「没人给」恒为 NULL，而不是某个默认代次。

        **这里没有 `kb_type`，别再照 `RAGClient.insert` 的签名加回来。** KB 侧在
        调用**之前**就用 `kb_type` 完成了路由：`jonex_wiki` 自 P3b、`openkb` 自 P4b
        （2026-10-17）起都会走到这条链路，差异由 `artifact_kind` 表达
        （`content_list` / `content_md`），而不是把 `kb_type` 传进来。新链路里
        `kb_type` 仍然**没有消费者**：适配器的 `_dispatch` 不读它，
        引擎门面 `JonexAnythingApplication.submit_ingest` 也没有这个形参。加了就是
        一个「发得出去、没人读」的静默参数：`code=0` 照回、日志没有、效果没有，
        方向错了还会被报成「入库成功」。要加回来，先给 `submit_ingest` 开门。
        """
        ...

    @abstractmethod
    async def get_task_status(self, *, task_id: str, tenant_id: str) -> dict[str, Any]:
        """读任务状态。字段：status / chunk_count / error_code / error_message。

        按 `task_id` 定位，**不需要 KB**（跨租户查会抛 `ResourceNotFoundError`）。
        """
        ...

    @abstractmethod
    async def list_chunks(self, *, document_id: str, knowledge_base_id: str,
                          tenant_id: str, limit: int | None = None) -> dict[str, Any]:
        """读文档的 chunk 投影（详情页用）。返回 `{doc_id, total, chunks}`，每项三列：
        `chunk_index` / `content` / `file_source`（定位字段由平台从锚点解出）。

        按 `(tenant, kb, doc)` 三元组定位。**没入过库 / 不存在 ⇒ 空列表**，不抛 ——
        引擎侧口径如此：「没入过库」与「不存在」在投影表里是同一件事。

        ⚠ `tenant_id` 必须是**显式参数**（brief 给的签名漏了它）：投影表按租户隔离，
        `_invoke` 又必须把租户放进 body + `X-Tenant-ID` —— 与同类
        `get_task_status(*, task_id, tenant_id)` 同款。平台侧**没有可读的环境租户**
        （`TenantContext` 在请求路径上没人 set），少这个参数就是少一次定位。

        `limit=None` ⇒ **不封顶**（详情页要的是全量）；给了就按它截断（引擎侧闸：
        1..1000），而响应里的 `total` **始终是全量计数**。
        """
        ...

    @abstractmethod
    async def list_chunk_spans(self, *, document_id: str, knowledge_base_id: str,
                               tenant_id: str, chunk_indexes: list[int]) -> dict[str, Any]:
        """按 `(tenant, kb, doc)` 读指定切片的 span 位置投影（引用 bbox 定位用）。

        返回 `{doc_id, items}`，每项三列：`chunk_index` / `file_source` /
        `spans`（bbox 定位明细）。**未知 `chunk_index` 不出现在 `items` 里**
        （不补空壳）；空 `chunk_indexes` 回空 `items`，不展开成全文档。
        `file_source` 供 KB 层做引用一致性校验（引用锚点与当前 chunk 锚点串
        是否仍指向同一处），所以这条读口不能只回 bbox。

        批次上限（200）与 int4 上界由引擎侧校验，越界 ⇒ 400（映射成
        `InvalidParameterError`，调用方知道是「传错了」而不是「可重试」）。
        """
        ...

    @abstractmethod
    async def delete_projection(self, *, document_id: str,
                                knowledge_base_id: str,
                                tenant_id: str) -> dict[str, Any]:
        """删除文档在引擎库的 chunk/span 投影（归档、删除、销毁时调用）。

        **幂等**：本来没有投影就返回全 0，不抛 404。只删投影，不删 ingest
        任务行（历史与质量观测载体）。返回 `{doc_id, deleted:{spans,chunks,chunk_spans}}`。
        """
        ...

    @abstractmethod
    async def get_quality_report(self, *, document_id: str,
                                 knowledge_base_id: str,
                                 tenant_id: str) -> dict[str, Any]:
        """读文档**最近一次**摄取的解析质量报告。

        返回 `{doc_id, task_id, status, quality_report}`。`quality_report` 是引擎
        `QualityReport.to_dict()` 的整份；`None` = **没跑 / 该路径不产报告**
        （不是空对象——`{}` 是跑过零）。从未摄取过的文档由引擎返回 404，客户端
        按 `task_not_found` 映射成 `ResourceNotFoundError`。
        """
        ...

    @abstractmethod
    async def get_quality_reports(self, *, document_ids: list[str],
                                  knowledge_base_id: str,
                                  tenant_id: str) -> dict[str, dict[str, Any]]:
        """批量读质量报告：返回 `{doc_id: {task_id, status, quality_report}}`。

        **未知 / 跨作用域文档不出现在返回 dict 里**（不是补空），调用方据此
        区分「从未摄取」与「摄取过但没报告」。批量上限由引擎侧闸在 1..100。
        """
        ...

    @abstractmethod
    async def get_bad_quality_tasks(self, *, tenant_id: str,
                                    kb_ids: list[str] | None = None,
                                    limit: int = 50,
                                    since_days: int | None = None) -> dict[str, Any]:
        """读最近 `verdict='bad'` 的摄取任务（数据运营异常清单）。

        返回 `{items: [{task_id, kb_id, document_id, verdict, reasons, occurred_at}], total}`。
        **观测档**：档位差不改变任务结论、不拦截检索；`since_days=None` = 不限时间。
        """
        ...


class MockJonexAnythingClient(JonexAnythingClient):
    """测试桩（与 MockJonexWikiClient 对齐）：全部返回成功形状，不碰网络。"""

    async def insert(self, **kwargs: Any) -> dict[str, Any]:
        return {"task_id": "mock-task"}

    async def get_task_status(self, *, task_id: str, tenant_id: str) -> dict[str, Any]:
        return {"status": "SUCCEEDED", "chunk_count": 0,
                "error_code": None, "error_message": None}

    async def list_chunks(self, *, document_id: str, knowledge_base_id: str,
                          tenant_id: str, limit: int | None = None) -> dict[str, Any]:
        # 空列表而不是 None：调用方（详情页）直接遍历 `chunks`，回 None 会变成
        # 一次 AttributeError —— 桩替身旁路不该造出真实现给不出的形状。
        return {"doc_id": document_id, "total": 0, "chunks": []}

    async def list_chunk_spans(self, *, document_id: str, knowledge_base_id: str,
                               tenant_id: str, chunk_indexes: list[int]) -> dict[str, Any]:
        # 形状与真实现一致（每 item 三列）：调用方按 `chunk_index` 对齐引用锚点，
        # 桩回不齐的形状会让定位渲染把「没数据」显示成「定位失败」。
        return {
            "doc_id": document_id,
            "items": [
                {"chunk_index": i, "file_source": "", "spans": []}
                for i in chunk_indexes
            ],
        }

    async def delete_projection(self, *, document_id: str,
                                knowledge_base_id: str,
                                tenant_id: str) -> dict[str, Any]:
        return {
            "doc_id": document_id,
            "deleted": {"spans": 0, "chunks": 0, "chunk_spans": 0},
        }

    async def get_quality_report(self, *, document_id: str,
                                 knowledge_base_id: str,
                                 tenant_id: str) -> dict[str, Any]:
        # 形状与真实现逐字一致（含 `quality_report=None` 的有效档）。
        return {"doc_id": document_id, "task_id": None,
                "status": None, "quality_report": None}

    async def get_quality_reports(self, *, document_ids: list[str],
                                  knowledge_base_id: str,
                                  tenant_id: str) -> dict[str, dict[str, Any]]:
        # 桩「有任务、没报告」；不模拟未知文档（真实现里未知文档不出现）。
        return {
            doc_id: {"task_id": None, "status": None, "quality_report": None}
            for doc_id in document_ids
        }

    async def get_bad_quality_tasks(self, *, tenant_id: str,
                                    kb_ids: list[str] | None = None,
                                    limit: int = 50,
                                    since_days: int | None = None) -> dict[str, Any]:
        return {"items": [], "total": 0}


class RemoteJonexAnythingClient(JonexAnythingClient):
    """经 Sidecar `/invoke` 调用能力容器（生产用）。"""

    def __init__(self, endpoint: str | None = None,
                 capability_id: str = CAPABILITY_ID) -> None:
        import httpx

        from jonex_core.common.config import get_config

        cfg = get_config()
        # [jonex] 内部鉴权必须用**配置的**网关 key：Sidecar 侧 `_gateway_api_key_matches`
        # 是精确比对 GATEWAY_API_KEY，任何硬编码字面量都会 401。jonex_wiki 曾因
        # 硬编码 "jonex_test_gateway" 导致检索全量失败，且被上层误报成
        # 「未找到相关信息」—— 同一个坑不要再踩。
        self._client = httpx.AsyncClient(
            base_url=(endpoint or cfg.SIDECAR_URL or "http://sidecar:8000").rstrip("/"),
            headers={"X-API-Key": cfg.GATEWAY_API_KEY},
            timeout=300,
        )
        self._capability_id = capability_id

    async def _invoke(self, action: str, data: dict[str, Any], tenant_id: str,
                      kb_id: str = "") -> dict:
        payload: dict[str, Any] = {"action": action, "data": data}
        if kb_id:
            # 取任务不带 KB：它按 task_id 定位，多传一个无关参数只会让服务端多一处歧义。
            payload["knowledge_base_id"] = kb_id
        body = {
            "capability_id": self._capability_id,
            "payload": payload,
            "tenant_id": tenant_id,
        }
        resp = await self._client.post(
            "/invoke", json=body, headers={"X-Tenant-ID": tenant_id}
        )
        resp.raise_for_status()
        result = resp.json()
        if not result.get("success"):
            message = str(result.get("message") or "JonexAnything invoke failed")
            err_code = str((result.get("details") or {}).get("error_code") or "")
            exc_cls = _ENGINE_ERROR_MAP.get(err_code)
            if exc_cls is None:
                try:
                    status = int(result.get("code") or 0)
                except (TypeError, ValueError):
                    status = 0
                exc_cls = _STATUS_FALLBACK_MAP.get(status, CapabilityInvokeError)
            raise exc_cls(message=message, details={"error_code": err_code} if err_code else None)
        return result["data"]

    async def insert(self, *, file_url: str = "", tenant_id: str,
                     knowledge_base_id: str, document_id: str,
                     preset: str | None = None,
                     file_name: str | None = None,
                     idempotency_key: str | None = None,
                     modality_enrich: bool | None = None,
                     deliver_raw_artifact: bool | None = None,
                     artifact_kind: str | None = None,
                     local_path: str | None = None,
                     content_generation: int | None = None) -> dict[str, Any]:
        # 没有 `kb_type`：见抽象方法 docstring —— KB 侧在调用前已完成路由，
        # 这里没有消费者。加回来（并写进 data）只会造出一个静默参数。
        data: dict[str, Any] = {"document_id": document_id, "file_url": file_url}
        # 只带**实际给了值**的可选字段：`None` 上线路由成「引擎侧显式置空」的歧义。
        if file_name is not None:
            data["file_name"] = file_name
        if preset is not None:
            data["preset"] = preset
        if idempotency_key is not None:
            data["idempotency_key"] = idempotency_key
        # `None` = **没指定**（跟随引擎总闸），不上线：发出去会变成「显式置空」，
        # 而引擎的 `modality_enrich=None` 恰是「跟着总闸走」——两者撞在一起看不出区别，
        # 但一旦引擎侧将来给 `None` 换了含义，这条线就会静默改向。
        if modality_enrich is not None:
            data["modality_enrich"] = modality_enrich
        # P3b：`None` = 没指定（不交付），不上线 —— 与 `modality_enrich` 同纪律。
        if deliver_raw_artifact is not None:
            data["deliver_raw_artifact"] = deliver_raw_artifact
        # P4b：产物格式 / local 路径。`None` 不上线（同纪律）—— 尤其 `local_path`：
        # 发 `None` 出去会变成「显式置空」，与「没指定、走 file_url」再分不开。
        if artifact_kind is not None:
            data["artifact_kind"] = artifact_kind
        if local_path is not None:
            data["local_path"] = local_path
        # 只带**实际给了值**的可选字段：`None` = 没指定，不上线（与上面同纪律）。
        if content_generation is not None:
            data["content_generation"] = content_generation
        return await self._invoke("insert", data, tenant_id, knowledge_base_id)

    async def get_task_status(self, *, task_id: str, tenant_id: str) -> dict[str, Any]:
        return await self._invoke("get_task_status", {"task_id": task_id}, tenant_id)

    async def get_delivery(self, *, document_id: str, knowledge_base_id: str,
                           tenant_id: str) -> dict[str, Any]:
        return await self._invoke("get_delivery", {"document_id": document_id},
                                  tenant_id, knowledge_base_id)

    async def list_chunks(self, *, document_id: str, knowledge_base_id: str,
                          tenant_id: str, limit: int | None = None) -> dict[str, Any]:
        data: dict[str, Any] = {"document_id": document_id}
        # 与 `insert` 的可选字段同款：`None` 上线会把「不封顶」压成一个「显式上限」，
        # 让引擎去猜是哪种意思。
        if limit is not None:
            data["limit"] = limit
        return await self._invoke("list_chunks", data, tenant_id, knowledge_base_id)

    async def list_chunk_spans(self, *, document_id: str, knowledge_base_id: str,
                               tenant_id: str, chunk_indexes: list[int]) -> dict[str, Any]:
        return await self._invoke(
            "list_chunk_spans",
            {"document_id": document_id, "chunk_indexes": list(chunk_indexes)},
            tenant_id, knowledge_base_id,
        )

    async def delete_projection(self, *, document_id: str,
                                knowledge_base_id: str,
                                tenant_id: str) -> dict[str, Any]:
        return await self._invoke(
            "delete_projection", {"document_id": document_id},
            tenant_id, knowledge_base_id,
        )

    async def get_quality_report(self, *, document_id: str,
                                 knowledge_base_id: str,
                                 tenant_id: str) -> dict[str, Any]:
        return await self._invoke(
            "get_quality_report", {"document_id": document_id},
            tenant_id, knowledge_base_id,
        )

    async def get_quality_reports(self, *, document_ids: list[str],
                                  knowledge_base_id: str,
                                  tenant_id: str) -> dict[str, dict[str, Any]]:
        data = await self._invoke(
            "get_quality_reports", {"document_ids": list(document_ids)},
            tenant_id, knowledge_base_id,
        )
        return (data or {}).get("reports") or {}

    async def get_bad_quality_tasks(self, *, tenant_id: str,
                                    kb_ids: list[str] | None = None,
                                    limit: int = 50,
                                    since_days: int | None = None) -> dict[str, Any]:
        data: dict[str, Any] = {"limit": limit}
        if kb_ids is not None:
            data["kb_ids"] = list(kb_ids)
        if since_days is not None:
            data["since_days"] = since_days
        return await self._invoke("get_bad_quality_tasks", data, tenant_id)


def get_jonex_anything_client(capability_id: str = CAPABILITY_ID) -> JonexAnythingClient:
    """按 `capability_runtime.yaml` 的声明取 client。

    只支持 MOCK / REMOTE —— 与 `get_jonex_wiki_client()` 同构：引擎与适配器同进程
    （B1），REMOTE 指向的就是那个能力容器。**LOCAL 显式报错而不是静默回落**：
    `get_locator()` 对未声明的能力默认返回 LOCAL，静默给个假 client 会让入库
    一路「成功」而什么都没发生。
    """
    spec = get_locator().get_spec(capability_id)

    if spec.mode == CapabilityMode.MOCK:
        return MockJonexAnythingClient()

    if spec.mode == CapabilityMode.REMOTE:
        return RemoteJonexAnythingClient(
            endpoint=spec.endpoint, capability_id=capability_id
        )

    # `getattr(..., "value", ...)`：`spec.mode` 正常是 `CapabilityMode`，但清单里写了
    # 认不出的 mode 时 locator 已回落 LOCAL —— 报错文案不该在这条路径上再炸一次。
    mode = getattr(spec.mode, "value", spec.mode)
    raise OperationNotSupportedError(
        message=f"jonex_anything 不支持 {mode} 模式（引擎与适配器同进程，B1）："
                f"{capability_id}",
        details={"capability_id": capability_id, "mode": mode},
    )
