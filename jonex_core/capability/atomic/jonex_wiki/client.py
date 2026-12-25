# [jonex] 新增文件 — Jonex Wiki 客户端（knowledge_base 侧接口）
#
# 注：B1 单容器后，引擎侧 HTTP 客户端（原 JonexWikiEngineClient）已移除——
# JonexWikiCapability 进程内 import jonex_wiki 直接调 WikiApplication，不经 HTTP 转调。
# 本文件只保留 knowledge_base → Sidecar → capability /invoke 的调用侧接口。
import logging
from abc import ABC, abstractmethod

logger = logging.getLogger(__name__)


class JonexWikiClient(ABC):
    """knowledge_base 调 jonex_wiki 的抽象接口。"""

    @abstractmethod
    async def init_kb(self, kb_name: str, tenant_id: str, kb_id: str) -> dict: ...

    @abstractmethod
    async def compile_parsed_document(self, kb_name: str, parsed_artifact: dict,
                                      tenant_id: str, kb_id: str) -> dict: ...

    async def compile_parsed_documents(self, kb_name: str, documents: list[dict],
                                       tenant_id: str, kb_id: str,
                                       *, model: str = "") -> dict:
        """[jonex] P3b（方案 B）：``model`` = **本次编译任务**要用的模型。

        空串 = 本次不指定 ⇒ 引擎回落部署默认。平台只在发起任务时给值，
        引擎不存任何 KB 级配置副本。
        """
        raise NotImplementedError

    async def apply_document_changes(self, tenant_id: str, kb_id: str, *, change_id: str,
                                     parent_bundle: str, documents: list[dict],
                                     remove_document_ids: list[str], model: str = "") -> dict:
        raise NotImplementedError

    @abstractmethod
    async def apply_schema(self, kb_name: str, tenant_id: str, kb_id: str, *,
                           schema_version: int, config: dict, agents_md: str) -> dict: ...

    @abstractmethod
    async def remove_document(self, kb_name: str, document_id: str,
                              tenant_id: str, kb_id: str,
                              *, model: str = "") -> dict:
        """删除文档（引擎侧顺带排一次重编）；`model` = 这次重编该用的模型。

        ⚠️ `model` 是 2026-10-21 起「编译模型走任务快照透传」的一部分：服务层
        `JonexWikiService.remove_document` 会传它，引擎适配器读 `data["model"]`
        写进任务快照。**契约两侧必须同时有它** —— 之前服务层加了、远端 client
        没加，每次删除都 `TypeError`，引擎侧文档永远删不掉（同名重传还会撞
        「已存在同名文档」）。
        """

    async def get_document_chunks(self, document_id: str, tenant_id: str, kb_id: str) -> dict:
        raise NotImplementedError

    @abstractmethod
    async def delete_kb(self, kb_name: str, tenant_id: str, kb_id: str) -> dict: ...

    @abstractmethod
    async def query(self, kb_name: str, question: str, tenant_id: str, kb_id: str,
                    return_trace: bool = False, thinking_mode: str | None = None, query_context: dict | None = None,
                    trace_id: str | None = None, previous_query_id: str | None = None) -> dict: ...

    @abstractmethod
    async def status(self, kb_name: str, tenant_id: str, kb_id: str) -> dict: ...

    async def query_graph(self, tenant_id: str, kb_id: str, operation: str, **options) -> dict:
        raise NotImplementedError

    async def scenario(self, tenant_id: str, kb_id: str, operation: str, scenario_id: str = "", options: dict | None = None, *, actor: str = "") -> dict:
        raise NotImplementedError

    async def query_resources(self, tenant_id: str, kb_id: str, operation: str, options: dict) -> dict:
        raise NotImplementedError

    async def authored_edit(self, tenant_id: str, kb_id: str, operation: str, **options) -> dict:
        raise NotImplementedError

    @abstractmethod
    async def list_graph(self, kb_name: str, tenant_id: str, kb_id: str,
                         document_id: str = "") -> dict: ...

    @abstractmethod
    async def list_page_graph(self, kb_name: str, tenant_id: str, kb_id: str) -> dict:
        """带语义的全库图（pages + links，含 kind / why_visit），供 MCP 列式浏览。

        返回 ``{pages, links, page_total, link_total, truncated, truncated_reason}``；
        ``page_total`` / ``link_total`` 是**图源上限截断前**的真实计数。
        """

    @abstractmethod
    async def read_page(self, kb_name: str, path: str, tenant_id: str, kb_id: str, *,
                        bundle_sha: str = "") -> dict: ...

    @abstractmethod
    async def list_wiki_contents(self, kb_name: str, tenant_id: str, kb_id: str,
                                 document_id: str = "", view: str = "") -> dict: ...

    @abstractmethod
    async def get_wiki_backlinks(self, kb_name: str, path: str, tenant_id: str, kb_id: str,
                                 document_id: str = "", *, bundle_sha: str = "") -> dict: ...

    @abstractmethod
    async def get_wiki_claims(self, kb_name: str, tenant_id: str, kb_id: str, *,
                              path: str = "", document_id: str = "",
                              limit: int = 500) -> dict: ...

    @abstractmethod
    async def get_outline(self, kb_name: str, tenant_id: str, kb_id: str,
                          document_id: str = "", *, bundle_sha: str = "", view: str = "") -> dict: ...

    async def preview_composition(self, tenant_id: str, kb_id: str, request: dict) -> dict:
        raise NotImplementedError("Composition preview requires a Wiki engine")

    async def draft_outline(self, kb_name: str, tenant_id: str, kb_id: str,
                            request: dict, user_id=None) -> dict: ...

    async def adjust_outline(self, kb_name: str, tenant_id: str, kb_id: str,
                             request: dict, user_id=None) -> dict: ...

    async def get_compile_status(self, kb_name: str, task_id: str,
                                 tenant_id: str, kb_id: str) -> dict: ...

    @abstractmethod
    async def list_compile_tasks(self, kb_name: str, tenant_id: str, kb_id: str,
                                 document_id: str = "") -> dict: ...

    @abstractmethod
    async def recompile(self, kb_name: str, tenant_id: str, kb_id: str,
                        doc_name=None, all_docs: bool = False) -> dict: ...

    @abstractmethod
    async def parse_status(self, kb_name: str, tenant_id: str, kb_id: str) -> dict:
        """编译前预检（只读）：哪些文档的解析产物已过期、过期在哪一项。

        返回 ``{"kb_id", "documents": [{document_id, source_name,
        content_generation, status, needs_reparse, severity, drift, blocking,
        warnings, refresh_method}], "needs_reparse_count", "warning_count"}``。

        ``drift`` 是全部漂移项（诊断用）；``blocking`` 是其中真正阻断编译的子集
        （产物版本 / 打包预算 / 体检策略 / 文本编码 / MinerU 版本）；``warnings``
        是**软门**漂移（解析代码重构、注释、规则清单增删）——只告警，不算
        ``needs_reparse``，也不触发自动重解析。``status`` 为 ``current`` 且
        ``warnings`` 非空时 ``severity == "warn"``。
        """


class RemoteJonexWikiClient(JonexWikiClient):
    """通过 Sidecar /invoke 调用 jonex_wiki 适配器容器（生产用）。"""

    def __init__(self, endpoint: str = None, capability_id: str = "atomic.jonex_wiki.v1"):
        import httpx
        from jonex_core.common.config import get_config

        cfg = get_config()
        # [jonex] 内部鉴权必须用配置的网关 key：Sidecar 侧 _gateway_api_key_matches
        # 是**精确比对** GATEWAY_API_KEY，任何硬编码字面量都会 401（曾因硬编码
        # "jonex_test_gateway" 导致 jonex_wiki 检索全量失败，被 search_service
        # 误报为「未找到相关信息」）。与 openkb / rag 客户端保持一致。
        self._client = httpx.AsyncClient(
            base_url=(endpoint or cfg.SIDECAR_URL or "http://sidecar:8000").rstrip("/"),
            headers={"X-API-Key": cfg.GATEWAY_API_KEY},
            timeout=300,
        )
        self._capability_id = capability_id

    async def _invoke(self, action: str, data: dict, tenant_id: str, kb_id: str,
                      trace_id: str | None = None) -> dict:
        from jonex_core.common.exceptions import InvalidParameterError, ResourceNotFoundError
        from jonex_core.common.wiki_search_session import FOLLOWUP_MESSAGES, WikiFollowupError

        body = {
            "capability_id": self._capability_id,
            "payload": {"action": action, "knowledge_base_id": kb_id, "data": data},
            "tenant_id": tenant_id,
        }
        from jonex_core.common.sidecar_client import post_sidecar
        # [jonex] 平台检索 trace 透传：**只发追踪号，不发调用身份**。
        # Sidecar 以 X-Jonex-Trace-Id 作本次调用的 trace_id、另生成自己的 request_id
        # —— 这样每次嵌套原子调用各占一条 monitor.call_log，不会顶掉外层 MCP 行。
        # trace 仍由 Sidecar 作为 request_id 传给下游能力，最终成为引擎侧每次模型调用
        # 的 X-Jonex-Trace-Id，计量归集口径不变。
        headers = {"X-Jonex-Trace-Id": trace_id} if trace_id else None
        resp = await post_sidecar(self._client, body, tenant_id, headers=headers)
        result = resp.json()
        if not result.get("success"):
            err_code = (result.get("details") or {}).get("error_code", "")
            message = str(result.get("message") or "Jonex Wiki invoke failed")
            # 编译批量入参被引擎拒绝时留下形状摘要：`Parameter validation failed`
            # 只说「校验没过」，不说是空列表还是缺字段，排障时无从下手。
            if action == "compile_parsed_documents":
                documents = data.get("documents") or []
                logger.warning(
                    "[jonex] compile_parsed_documents 被引擎拒绝: kb=%s "
                    "docs=%d keys=%s err_code=%s",
                    kb_id,
                    len(documents),
                    [sorted(d) if isinstance(d, dict) else type(d).__name__
                     for d in documents[:2]],
                    err_code,
                )
            if action == "query_start" and data.get("previous_query_id") and err_code in FOLLOWUP_MESSAGES:
                raise WikiFollowupError(err_code)
            # [jonex] 引擎 err_code（conflict / not_found / validation_failed / …）是**稳定且
            # 不翻译**的机器信号，必须随异常带出去：调用方若靠 message 文案分支，会在引擎或
            # 适配器任何一次本地化/改词之后**静默失效**（自愈变死代码，比不写更糟）。
            # message 只作给人看的说明。
            machine = {"engine_error_code": err_code}
            if err_code in ("not_found",):
                raise ResourceNotFoundError(message=message, details=machine)
            if action in {"apply_document_changes", "authored_edit", "read_page", "list_wiki_outline"} and err_code == "conflict":
                from jonex_core.common.exceptions import ResourceConflictError

                raise ResourceConflictError(message=message, details=machine)
            if err_code in ("conflict", "validation", "validation_failed", "missing_tenant", "MISSING_PARAM"):
                raise InvalidParameterError(message=message, details=machine)
            raise RuntimeError(f"Jonex Wiki invoke failed: {message}")
        return result["data"]

    async def init_kb(self, kb_name, tenant_id, kb_id):
        return await self._invoke("init_kb", {"kb": kb_name}, tenant_id, kb_id)

    async def compile_parsed_document(self, kb_name, parsed_artifact, tenant_id, kb_id,
                                      *, model: str = ""):
        """入库平台已解析产物。parsed_artifact = {source_path, source_name, document_id}。"""
        data = {"kb": kb_name, **parsed_artifact}
        if model:
            data["model"] = model
        return await self._invoke("compile_parsed_document", data, tenant_id, kb_id)

    async def compile_parsed_documents(self, kb_name, documents, tenant_id, kb_id,
                                       *, model: str = ""):
        data = {"kb": kb_name, "documents": documents}
        if model:
            data["model"] = model
        from httpx import ReadTimeout

        try:
            return await self._invoke("compile_parsed_documents", data, tenant_id, kb_id)
        except ReadTimeout:
            # The engine serializes this batch under the KB version lock and
            # reuses identical delivery receipts. A lost response after intake
            # must not mark the entire window failed. Replay this batch once.
            if not all(doc.get("document_id") and doc.get("source_path") for doc in documents):
                raise
            logger.warning("Wiki batch response timed out, recovering receipt kb=%s docs=%d", kb_id, len(documents))
            return await self._invoke("compile_parsed_documents", data, tenant_id, kb_id)

    async def apply_document_changes(self, tenant_id, kb_id, *, change_id, parent_bundle,
                                     documents, remove_document_ids, model=""):
        return await self._invoke("apply_document_changes", {
            "change_id": change_id, "parent_bundle": parent_bundle,
            "documents": documents, "remove_document_ids": remove_document_ids, "model": model,
        }, tenant_id, kb_id)

    async def apply_schema(self, kb_name, tenant_id, kb_id, *, schema_version, config, agents_md):
        return await self._invoke("apply_schema", {
            "kb": kb_name, "schema_version": schema_version,
            "config": config, "agents_md": agents_md,
        }, tenant_id, kb_id)

    async def remove_document(self, kb_name, document_id, tenant_id, kb_id, *, model: str = ""):
        """删除文档。`model` 只在非空时下发（空 = 引擎回落部署默认，与
        `compile_parsed_document` 同一条口径）。"""
        data = {"kb": kb_name, "document_id": document_id}
        if model:
            data["model"] = model
        return await self._invoke("remove_document", data, tenant_id, kb_id)

    async def get_document_chunks(self, document_id, tenant_id, kb_id):
        return await self._invoke("get_document_chunks", {"document_id": document_id}, tenant_id, kb_id)

    async def delete_kb(self, kb_name, tenant_id, kb_id):
        return await self._invoke("delete_kb", {"kb": kb_name}, tenant_id, kb_id)

    async def query(self, kb_name, question, tenant_id, kb_id, return_trace: bool = False,
                    thinking_mode: str | None = None, progress_session: str | None = None, query_context: dict | None = None,
                    trace_id: str | None = None, previous_query_id: str | None = None):
        # Start once, then poll with short Sidecar calls. A multi-step Agent
        # query must not hold a single HTTP request open for its whole run.
        import asyncio
        import json
        from contextlib import suppress
        from jonex_core.common.wiki_search_session import FOLLOWUP_MESSAGES, WikiFollowupError

        start = await self._invoke("query_start", {
            "kb": kb_name, "question": question,
            **({"thinking_mode": thinking_mode} if thinking_mode is not None else {}),
            **({'query_context': query_context} if query_context is not None else {}),
            **({"trace_id": trace_id} if trace_id else {}),
            **({"previous_query_id": previous_query_id} if previous_query_id is not None else {}),
        }, tenant_id, kb_id, trace_id=trace_id)
        task_id = str(start.get("task_id") or "")
        if not task_id:
            raise RuntimeError("jonex_wiki query: missing task_id")
        redis = key = None
        try:
            if progress_session:
                from jonex_core.common.cache import get_redis_client
                from jonex_core.common.wiki_search_session import SESSION_TTL, session_key
                redis = get_redis_client()
                key = session_key(tenant_id, progress_session)
                bound = await redis.eval("""
                    if redis.call('HGET', KEYS[1], 'status') ~= 'running' then return 0 end
                    redis.call('HSET', KEYS[1], ARGV[1], ARGV[2], ARGV[3], ARGV[4])
                    redis.call('EXPIRE', KEYS[1], ARGV[5])
                    return 1
                """, 1, key, f"query:{kb_id}", task_id, f"scope:{kb_id}",
                    json.dumps({"ids":start.get("source_document_ids"),"bundle_sha":start.get("bundle_sha")}), SESSION_TTL)
                if not bound:
                    raise RuntimeError("Wiki search cancelled")
            last_progress = None
            wait_ms = 1000 if progress_session else 4000
            while True:
                if redis is not None:
                    session_status = await redis.hget(key, "status")
                    if session_status not in ("running", b"running"):
                        raise RuntimeError("Wiki search cancelled")
                    await redis.expire(key, SESSION_TTL)
                poll_start = asyncio.get_running_loop().time()
                state = await self._invoke("query_status", {"query_id": task_id, "wait_ms": wait_ms,
                    "return_trace": return_trace}, tenant_id, kb_id, trace_id=trace_id)
                status = state.get("status")
                progress = state.get("progress") or {}
                if redis is not None and progress.get("seq") != last_progress:
                    await redis.hset(key, f"progress:{kb_id}", json.dumps(progress, ensure_ascii=False))
                    last_progress = progress.get("seq")
                if status == "done":
                    return state.get("result") or {}
                if status in ("failed", "cancelled"):
                    error_code = str(state.get("error") or "").partition(":")[0]
                    if status == "failed" and previous_query_id is not None and error_code in FOLLOWUP_MESSAGES:
                        raise WikiFollowupError(error_code)
                    raise RuntimeError(f"jonex_wiki query {status}: {state.get('error') or 'no detail'}")
                if status not in ("queued", "running"):
                    raise RuntimeError("jonex_wiki query: invalid task state")
                # Older Wiki services return immediately without waiting.
                remaining = 0.8 - (asyncio.get_running_loop().time() - poll_start)
                if remaining > 0:
                    await asyncio.sleep(remaining)
        except BaseException:
            # Stop/disconnect/error must not leave a worker running in the background.
            with suppress(Exception, asyncio.CancelledError):
                await asyncio.shield(self._invoke("cancel_query", {"query_id": task_id},
                                                  tenant_id, kb_id, trace_id=trace_id))
            raise

    async def status(self, kb_name, tenant_id, kb_id):
        return await self._invoke("status", {"kb": kb_name}, tenant_id, kb_id)

    async def compilation_state(self, tenant_id, kb_id, paused=None):
        action = ("compilation_state" if paused is None else
                  "pause_compilation" if paused else "resume_compilation")
        return await self._invoke(action, {}, tenant_id, kb_id)

    async def query_graph(self, tenant_id, kb_id, operation, **options):
        return await self._invoke("query_graph", {"operation": operation, **options}, tenant_id, kb_id)

    async def scenario(self, tenant_id, kb_id, operation, scenario_id="", options=None, *, actor=""):
        return await self._invoke("scenario", {"operation": operation, "scenario_id": scenario_id,
            "options": options or {}, "actor": actor}, tenant_id, kb_id)

    async def query_resources(self, tenant_id, kb_id, operation, options):
        return await self._invoke("query_resources", {"operation": operation, "options": options}, tenant_id, kb_id)

    async def list_graph(self, kb_name, tenant_id, kb_id, document_id: str = ""):
        return await self._invoke("list_graph", {"kb": kb_name, "document_id": document_id},
                                  tenant_id, kb_id)

    async def list_page_graph(self, kb_name, tenant_id, kb_id):
        # v1 MCP 不传 document_id，保留字段以便后续扩展（契约 §4.4）。
        return await self._invoke("list_page_graph", {"kb": kb_id, "document_id": ""},
                                  tenant_id, kb_id)

    async def read_page(self, kb_name, path, tenant_id, kb_id, *, bundle_sha=""):
        data = {"kb": kb_name, "path": path}
        if bundle_sha:
            data["bundle_sha"] = bundle_sha
        return await self._invoke("read_page", data, tenant_id, kb_id)

    async def list_wiki_contents(self, kb_name, tenant_id, kb_id, document_id: str = "",
                                 view: str = ""):
        """[jonex] view="counts" 只要三类页数（资产 tab 统计卡用），缺省返回页面条目。"""
        payload: dict = {"kb": kb_name, "document_id": document_id}
        if view:
            payload["view"] = view
        return await self._invoke("list_wiki_contents", payload, tenant_id, kb_id)

    async def get_wiki_backlinks(self, kb_name, path, tenant_id, kb_id, document_id: str = "", *, bundle_sha=""):
        data = {"kb": kb_name, "path": path, "document_id": document_id}
        if bundle_sha:
            data["bundle_sha"] = bundle_sha
        return await self._invoke("get_wiki_backlinks", data, tenant_id, kb_id)

    async def get_wiki_claims(self, kb_name, tenant_id, kb_id, *, path: str = "",
                              document_id: str = "", limit: int = 500):
        return await self._invoke("get_wiki_claims",
                                  {"kb": kb_name, "path": path,
                                   "document_id": document_id, "limit": limit},
                                  tenant_id, kb_id)

    async def get_outline(self, kb_name, tenant_id, kb_id, document_id: str = "", *, bundle_sha="", view=""):
        data = {"kb": kb_name, "document_id": document_id}
        if bundle_sha:
            data["bundle_sha"] = bundle_sha
        if view:
            data["view"] = view
        return await self._invoke("list_wiki_outline", data, tenant_id, kb_id)

    async def authored_edit(self, tenant_id, kb_id, operation, **options):
        return await self._invoke("authored_edit", {"operation": operation, **options}, tenant_id, kb_id)

    async def preview_composition(self, tenant_id, kb_id, request):
        return await self._invoke("preview_wiki_composition", {"kb": kb_id, "request": request}, tenant_id, kb_id)

    async def draft_outline(self, kb_name, tenant_id, kb_id, request, user_id=None):
        return await self._invoke("draft_wiki_outline",
                                  {"kb": kb_name, **request, "user_id": user_id},
                                  tenant_id, kb_id)

    async def adjust_outline(self, kb_name, tenant_id, kb_id, request, user_id=None):
        return await self._invoke("adjust_wiki_outline",
                                  {"kb": kb_name, **request, "user_id": user_id},
                                  tenant_id, kb_id)

    async def get_compile_status(self, kb_name, task_id, tenant_id, kb_id):
        return await self._invoke("get_compile_status", {"kb": kb_name, "task_id": task_id},
                                  tenant_id, kb_id)

    async def list_compile_tasks(self, kb_name, tenant_id, kb_id, document_id: str = ""):
        return await self._invoke("list_compile_tasks", {"kb": kb_name, "document_id": document_id},
                                  tenant_id, kb_id)

    async def recompile(self, kb_name, tenant_id, kb_id, doc_name=None, all_docs=False):
        return await self._invoke("recompile", {
            "kb": kb_name, "doc_name": doc_name, "all_docs": all_docs,
        }, tenant_id, kb_id)

    async def parse_status(self, kb_name, tenant_id, kb_id):
        return await self._invoke("parse_status", {"kb": kb_name}, tenant_id, kb_id)


class MockJonexWikiClient(JonexWikiClient):
    """测试桩（与 MockOpenKBClient 对齐）。"""

    async def init_kb(self, *a, **kw): return {"kb": "mock", "created": True}
    async def compile_parsed_document(self, *a, **kw): return {"status": "compiled"}
    async def apply_schema(self, *a, **kw): return {"applied": True, "schema_version": kw.get("schema_version", 1)}
    async def remove_document(self, *a, **kw): return {"status": "removed"}
    async def get_document_chunks(self, document_id, *a, **kw):
        return {"doc_id": document_id, "total": 0, "chunks": [], "kb_type": "jonex_wiki"}
    async def delete_kb(self, *a, **kw): return {"status": "deleted"}
    async def query(self, *a, **kw): return {"answer": "mock answer"}
    async def status(self, *a, **kw): return {"documents": 0}
    async def list_graph(self, *a, **kw): return {"entities": [], "relationships": []}
    async def list_page_graph(self, *a, **kw):
        return {"pages": [], "links": [], "page_total": 0, "link_total": 0,
                "truncated": False, "truncated_reason": []}
    async def read_page(self, *a, **kw): return {"path": "", "content": ""}
    async def list_wiki_contents(self, *a, view: str = "", **kw):
        # [jonex] counts 视图与条目视图的返回形状不同，桩按 view 分流
        if view == "counts":
            return {"summaries": 0, "concepts": 0, "entities": 0, "document_id": ""}
        return {"summaries": [], "concepts": [], "entities": [], "document_id": ""}
    async def get_wiki_backlinks(self, *a, **kw): return {"total": 0, "items": []}
    async def get_wiki_claims(self, *a, **kw): return {"total": 0, "items": []}
    async def get_outline(self, *a, **kw): return {"outline": None, "pages": [], "topic_edges": []}
    async def draft_outline(self, *a, **kw): return {"outline": None, "pages": [], "topic_edges": []}
    async def adjust_outline(self, *a, **kw): return {"outline": None, "pages": [], "topic_edges": []}
    async def get_compile_status(self, *a, **kw): return {"status": "completed"}
    async def list_compile_tasks(self, *a, **kw): return {"tasks": []}
    async def recompile(self, *a, **kw): return {"results": []}
    async def compilation_state(self, *a, **kw):
        return {"kb_id": kw.get("kb_id", ""), "paused": False,
                "parsed_source_count": 0, "published_source_count": 0, "tasks": []}

    async def parse_status(self, *a, **kw):
        return {"kb_id": kw.get("kb_id", ""), "documents": [], "needs_reparse_count": 0}


def get_jonex_wiki_client(capability_id: str = "atomic.jonex_wiki.v1") -> JonexWikiClient:
    """获取 Jonex Wiki Client。通过 CapabilityLocator 读取模式，一期只支持 remote。"""
    from jonex_core.capability.locator import get_locator, CapabilityMode

    spec = get_locator().get_spec(capability_id)

    if spec.mode == CapabilityMode.MOCK:
        return MockJonexWikiClient()

    if spec.mode == CapabilityMode.REMOTE:
        from jonex_core.common.config import get_config

        cfg = get_config()
        return RemoteJonexWikiClient(
            endpoint=spec.endpoint or cfg.SIDECAR_URL or "http://sidecar:8000",
            capability_id=capability_id,
        )

    raise ValueError(f"不支持的 Jonex Wiki 能力模式：{spec.mode}")
