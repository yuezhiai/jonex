# [jonex] Jonex新增文件 — JonexAnything Atomic Capability（进程内 import 引擎，B1 单容器）
"""JonexAnything 的 atomic 适配器（spec §5.7）。

与 `jonex_wiki` 的 B1 形态同构：`initialize()` 里 **进程内 import** 引擎包并建门面，
不经 HTTP。租户一律取 `CapabilityRequest.tenant_id`，**不读 payload**。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from jonex_core.capability.base import BaseCapability
from jonex_core.capability.models import (
    CapabilityMetadata,
    CapabilityRequest,
    CapabilityResponse,
    CapabilityType,
)

logger = logging.getLogger(__name__)

# payload 形状沿用平台既有约定：`{action, knowledge_base_id, data}`
# （两端钉死：`jonex_anything/client.py` 的 `_invoke` 与 `jonex_wiki_adapter.py:259-262`）
_ACTIONS: frozenset[str] = frozenset({
    "insert", "get_task_status", "list_chunks", "list_chunk_spans",
    "delete_projection", "get_delivery",
    "get_quality_report", "get_quality_reports", "get_bad_quality_tasks",
})

# 各 action 在 `data` 里必须有的字段
_REQUIRED_DATA: dict[str, tuple[str, ...]] = {
    # `insert` 的**来源**是二选一（`file_url` 或 `local_path`，P4b 起 local 存储
    # 没有预签名 URL）—— 它不在这张「全必填」表里，由 `validate_input` 单独判。
    "insert": ("document_id",),
    "get_task_status": ("task_id",),
    "list_chunks": ("document_id",),
    "list_chunk_spans": ("document_id",),
    "delete_projection": ("document_id",),
    "get_delivery": ("document_id",),
    "get_quality_report": ("document_id",),
    "get_quality_reports": ("document_ids",),
    # 全部是可选筛选（kb_ids / limit / since_days），没有必填字段
    "get_bad_quality_tasks": (),
}

# 批量质量摘要的上限：列表页一页最多 100（前后端同一道闸）。静默截断会让
# 「第 101 份文档没有徽标」看起来像后端没数据，故超限一律 400。
_QUALITY_BATCH_MAX = 100

# 需要 KB 上下文的 action —— `get_task_status` / `list_chunks` 都不在内：前者按
# task_id 定位；后者按 `(tenant, kb, doc)` 三元组定位（KB 由 payload 顶层带过来），
# 照 `get_task_status` 的位置放（spec §5.10 第 2 段）。
_KB_REQUIRED_ACTIONS: frozenset[str] = frozenset({
    "insert", "list_chunk_spans", "delete_projection", "get_delivery",
})

# 单次跨度定位读口最多接受的 chunk 数。引擎侧 `fetch_spans_for_chunks` 是
# 「每 doc 一次 IN (...)`」—— 上界不封，一条请求就能拼出任意大的 IN 列表。
# 超限一律 400，不静默截断（静默截断会让页面另一半「没有 bbox」且不报错）。
_SPAN_BATCH_MAX = 200

# `parsed_chunks.chunk_index` / `parsed_chunk_spans.chunk_index` 是 PostgreSQL
# integer(int4)。越界值不会在校验层被拒绝，而会在 asyncpg 参数绑定时抛
# `DataError` —— 它不是引擎的 `AppError`，会落进 `execute` 的通用 catch 变成
# 500「内部错误」。引擎自己的 `/spans:batch` 用同一上界（`api/routers/spans.py`
# 的 `_require_int4_chunk_index`），本读口与它同口径。
_INT4_MAX = 2**31 - 1

# 详情页 chunk 读口的 limit 闸。**与引擎 HTTP 端点分开记**：那个端点默认封 200 是给
# 「没有分页界面的未知调用方」兜底；本 adapter 的调用方只有平台详情页，`None` 表示
# **不封顶** —— 详情页要的就是这份文档的全部 chunk（旧链路与 llm-wiki 分支同口径）。
# 在这里封 200，一份 2128 chunk 的文档会**静默**少显示（前端只渲染 `chunks`，
# 连 `total` 都不看）。
_CHUNK_LIMIT_MAX = 1000


class JonexAnythingCapability(BaseCapability):
    """JonexAnything 摄取能力（进程内引擎，B1 形态）。

    由 deploy/start_capability.py 加载（CAPABILITY_KIND=atomic, CAPABILITY_NAME=jonex_anything）。
    门面 `JonexAnythingApplication` 只做「建任务 → 入队」与「读任务状态」，毫秒级返回；
    取件 / 解析 / 投影（切片）在后台 runner 里跑，不占调用方连接。

    `list_chunks` 是**只读投影**，直读引擎仓储而不经门面 —— 门面没有这条读口，
    而它要么给门面加方法（动引擎）、要么在这里直读；后者才是「本任务纯平台侧」的做法。
    """

    def __init__(self) -> None:
        # `super().__init__()` 建 `_metadata` —— 漏了它 `registry.register()` 会在
        # `get_metadata()` 上 AttributeError，容器直接起不来。
        super().__init__()
        self._app = None

    def _build_metadata(self) -> CapabilityMetadata:
        return CapabilityMetadata(
            capability_id="jonex_anything",
            capability_name="JonexAnything Ingest",
            capability_type=CapabilityType.ATOMIC,
            version="v1",
            description="JonexAnything 解析产物溯源层 — 取件/解析/投影（切片），进程内 import 引擎",
        )

    async def initialize(self) -> None:
        # 幂等：本仓有「按调用初始化」的先例（`atomic/rag/client.py:336-338` 每次调用都
        # `await self._adapter.initialize()`，因为它自带幂等）。没有这条守卫，第二次
        # 初始化会新建一个门面并丢掉第一个 —— 它的 `TaskRunner` / DB 连接池再也收不回来
        # （`shutdown()` 只关得掉最后一个）。
        if self._app is not None:
            return

        # **函数内 import**：模块级 import 会把引擎依赖拉进平台的每一个进程
        # （包括不跑这个能力的那些）。B1 的范本就是这么处理的。
        from jonex_anything.application import JonexAnythingApplication

        from jonex_anything.service.orchestrator import IngestDeps
        from .wiki_assets import capture_wiki_parse

        app = JonexAnythingApplication(deps=IngestDeps(parse=capture_wiki_parse))
        # **成功之后才赋值**：`start()` 抛异常时 `_app` 必须留在 `None` ——
        # 提前赋值会留下一个「门面对象在、runner 没起来」的半启动态，
        # 后续 `shutdown()` 会对着它调 `stop()`，而真正的失败原因被这个假象盖住。
        await app.start()
        self._app = app
        logger.info("jonex_anything_capability_initialized")

    async def shutdown(self) -> None:
        if self._app is not None:
            await self._app.shutdown()
            self._app = None

    def register_routes(self, app) -> None:
        """把交付面挂成**独立子应用**（rev2 §4.1）。

        ⚠ **不能**在这里对 `app` 直接 `add_exception_handler`：本钩子在 lifespan 内
        被调（`deploy/start_capability.py` 的 lifespan），而 starlette 0.36 的
        `middleware_stack` 在首个请求前（即 lifespan 开始时）已构建、异常处理器表
        随之冻结 —— 之后注册**静默无效**（实测：import 期 401 / lifespan 期 500）。
        子应用的首个请求发生在挂载之后，其异常栈构建时处理器已在位；错误形状
        随之为引擎形（不会与能力 app 的平台壳混淆）。

        ⚠ 子应用必须关掉 auto-docs：`FastAPI()` 构造时就注册 `/docs`（Swagger），
        先于 include 进来的 `/docs` **列表端点** —— 不关的话 `/delivery/docs`
        会被 Swagger 抢走（200 HTML 而不是 401 / 列表）。
        """
        # 函数内 import（与 initialize() 同纪律）：模块级 import 会把引擎依赖
        # 拉进平台的每一个进程。
        from fastapi import FastAPI

        from jonex_anything.api.app import install_error_handlers
        from jonex_anything.api.routers import delivery

        sub = FastAPI(
            title="JonexAnything delivery",
            docs_url=None,
            redoc_url=None,
            openapi_url=None,
        )
        install_error_handlers(sub)
        sub.include_router(delivery.router)
        app.mount("/delivery", sub)

    async def validate_input(self, request: CapabilityRequest) -> bool:
        # **必须 async**：`BaseCapability.__call__` 里是 `await self.validate_input(...)`，
        # 写成同步会每次调用都 `TypeError: object bool can't be used in 'await' expression`。
        payload = request.payload or {}
        action = payload.get("action")
        if action not in _ACTIONS:
            return False
        if action in _KB_REQUIRED_ACTIONS:
            kb_id = payload.get("knowledge_base_id") or (payload.get("data") or {}).get("kb_id")
            if not str(kb_id or "").strip():
                return False
        data = payload.get("data") or {}
        if not all(
            str(data.get(field) or "").strip() for field in _REQUIRED_DATA[action]
        ):
            return False
        if action == "list_chunk_spans":
            # 缺省 / `None` = 没指定：由 `_list_chunk_spans` 按空集合处理（返回空
            # `items`）。**不猜「全文档」** —— 一次 racy 的全量 span 读没有调用方
            # 要为它付代价，而猜错的代价是响应体暴涨。
            indexes = data.get("chunk_indexes")
            if indexes is None:
                return True
            # `bool` 是 `int` 的子类：`True` 会混过 `isinstance(x, int)`，
            # 在读口里变成 `chunk_index=1`（一个合法但**不是调用方本意**的读）。
            return (
                isinstance(indexes, list)
                and len(indexes) <= _SPAN_BATCH_MAX
                and all(
                    isinstance(x, int)
                    and not isinstance(x, bool)
                    and 0 <= x <= _INT4_MAX
                    for x in indexes
                )
            )
        if action == "get_quality_reports":
            # 通用必填检查只看「非空」；`str([])` 是 `"[]"`（truthy），空列表会漏过去。
            # 这里显式限死「非空字符串数组、1..100」。
            ids = data.get("document_ids")
            return (
                isinstance(ids, list)
                and 1 <= len(ids) <= _QUALITY_BATCH_MAX
                and all(isinstance(x, str) and x.strip() for x in ids)
            )
        if action == "get_bad_quality_tasks":
            kb_ids = data.get("kb_ids")
            if kb_ids is not None and (
                not isinstance(kb_ids, list)
                or not 1 <= len(kb_ids) <= _QUALITY_BATCH_MAX
                or not all(isinstance(x, str) and x.strip() for x in kb_ids)
            ):
                return False
            limit = data.get("limit", 50)
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
                return False
            since_days = data.get("since_days")
            if since_days is not None and (
                isinstance(since_days, bool)
                or not isinstance(since_days, int)
                or not 1 <= since_days <= 3650
            ):
                return False
            return True
        if action == "insert":
            # P4b：来源二选一 —— 预签名 URL（对象存储）或共享卷本地路径（local
            # 存储）。两个都没有 = 引擎没有任何东西可解析，必须在这里挡成 400；
            # 放进去会让 `ensure_task` 抛校验错，同样 400，但那时「知识库/租户」
            # 的上下文已经进了一层，排查面更大。
            if not (
                str(data.get("file_url") or "").strip()
                or str(data.get("local_path") or "").strip()
            ):
                return False
            # P4b：`artifact_kind` 的值域校验。拼错（如 `content_markdown`）若放过去，
            # 交付段会静默按 `content_list` 落盘 —— 编译侧读不到 `content.md`，
            # 正是本线最忌讳的「静默退化」。空串/缺省 = 没指定（旧布尔档），放行。
            kind = str(data.get("artifact_kind") or "").strip()
            return not kind or kind in ("content_list", "content_md")
        return True

    async def execute(self, request: CapabilityRequest) -> CapabilityResponse:
        from jonex_anything.kernel.errors import AppError

        payload = request.payload or {}
        data = dict(payload.get("data") or {})
        kb_id = str(payload.get("knowledge_base_id") or data.get("kb_id") or "")
        try:
            return await self._dispatch(payload.get("action"), request, data, kb_id)
        except AppError as exc:
            # 引擎业务错误：`code` 是跨进程契约（client 侧按它映射 JonexException），
            # 所以放在**最后**展开 —— 引擎 detail 里若也有 `error_code`，不许盖掉它。
            return CapabilityResponse.error(
                request.request_id, exc.status_code, exc.message,
                details={**(exc.detail or {}), "error_code": exc.code},
            )
        except Exception as exc:  # noqa: BLE001 —— 适配器边界必须兜住
            logger.exception("jonex_anything_capability_failed")
            return CapabilityResponse.error(
                request.request_id, 500, f"JonexAnything 内部错误：{exc}",
                details={"error_code": "JONEX_ANYTHING_INTERNAL"},
            )

    async def _dispatch(
        self, action: str | None, request: CapabilityRequest,
        data: dict, kb_id: str,
    ) -> CapabilityResponse:
        tenant_id = request.tenant_id

        if action == "insert":
            from .wiki_assets import wiki_parse_submission

            artifact_kind = str(data.get("artifact_kind") or "").strip() or None
            with wiki_parse_submission(
                tenant_id, kb_id, data["document_id"], data.get("content_generation"), artifact_kind
            ) as capture:
                task_id = await self._app.submit_ingest(
                    tenant_id=tenant_id,
                    kb_id=kb_id,
                    doc_id=data["document_id"],
                    # P4b：local 存储没有预签名 URL —— `file_url` 可以缺席，由
                    # `local_path` 顶上（`validate_input` 已保证两者至少一个）。
                    file_url=data.get("file_url") or "",
                    file_name=data.get("file_name"),
                    preset=data.get("preset"),
                    idempotency_key=data.get("idempotency_key"),
                    # per-task 富化开关（spec §5.12 / D4 第二层）：**缺省不发** ——
                    # payload 里没这个键就是 `None`，由引擎按全局总闸（`resolve_modality_enrich`）
                    # 判。**不许写成 `data.get(..., False)`**：那会把「没指定」翻成
                    # 「这份文档明确不要富化」，方向正好相反且没有任何报错。
                    modality_enrich=data.get("modality_enrich"),
                    # 原始解析产物交付开关（P3b）：与 `modality_enrich` 同纪律 ——
                    # 缺省不发（`None` = 没指定，不交付）。**不许写成
                    # `data.get(..., False)`**：那会把「没指定」翻成「明确不要」。
                    deliver_raw_artifact=data.get("deliver_raw_artifact"),
                    # P4b：产物格式 / local 路径。与上面同纪律 —— 缺省不发（`None` =
                    # 没指定）。`artifact_kind` 优先于旧布尔；`local_path` 非空时引擎
                    # 优先读共享卷，**不许**写成 `data.get(..., "")`（空串会变成显式值）。
                    # ⚠ `artifact_kind` **必须与 `validate_input` 的 strip 口径一致**：
                    # 校验按 strip 后判定，转发却给原值时，`" content_md "` 会通过校验、
                    # 又在引擎侧按 `== "content_md"` 比不过 ⇒ 静默退回 content_list ——
                    # 正是值域校验要堵的那类静默退化。
                    artifact_kind=artifact_kind,
                    # ⚠ 与 `validate_input` 的 strip 口径一致：纯空白的 `local_path` 必须转发
                    # 成 `None` —— 否则引擎把它当真值去复制（`claim_local_path` 为真），
                    # 复制失败 → 任务 FAILED，而调用方以为自己只给了 `file_url`。
                    local_path=(
                        str(data.get("local_path")).strip() or None
                        if data.get("local_path") is not None
                        else None
                    ),
                    # 平台代次（rev2 §4.4）：**仅溯源**、原样透传；缺省 `None` = 没给，
                    # 不许写成 `data.get(..., 0)` —— 那会把「没指定」翻成「明确第 0 代」。
                    content_generation=data.get("content_generation"),
                )
                if capture is not None:
                    capture.task_id = task_id
            return CapabilityResponse.ok(request.request_id, data={"task_id": task_id})

        if action == "list_chunks":
            return await self._list_chunks(request, data, kb_id)

        if action == "get_delivery":
            return CapabilityResponse.ok(request.request_id, data=await _read_engine_delivery(
                tenant_id=tenant_id, kb_id=kb_id, doc_id=data["document_id"]))

        if action == "list_chunk_spans":
            return await self._list_chunk_spans(request, data, kb_id)

        if action == "delete_projection":
            deleted = await _delete_engine_projection(
                tenant_id=tenant_id, kb_id=kb_id, doc_id=data["document_id"],
            )
            return CapabilityResponse.ok(request.request_id, data={
                "doc_id": data["document_id"], "deleted": deleted,
            })

        if action == "get_quality_report":
            snap = await _read_latest_ingest_task(
                tenant_id=tenant_id, kb_id=kb_id, doc_id=data["document_id"],
            )
            if snap is None:
                # 从未摄取过的文档：与 `get_task_status` 同口径，按「任务不存在」
                # 返回 —— 平台读侧据此区分「没跑过」与「跑过没报告」。
                return CapabilityResponse.error(
                    request.request_id, 404, "任务不存在",
                    details={"error_code": "task_not_found"},
                )
            return CapabilityResponse.ok(request.request_id, data={
                "doc_id": data["document_id"],
                "task_id": snap.task_id,
                "status": snap.status,
                # 原样带出三态：`None` = 没跑 / 该路径不产报告；`{}` = 跑过零。
                # **不要在这里 `or {}`** —— 那会把两者合并。
                "quality_report": snap.quality_report,
            })

        if action == "get_quality_reports":
            ids = [str(x).strip() for x in data["document_ids"]]
            snaps = await _read_latest_ingest_tasks(
                tenant_id=tenant_id, kb_id=kb_id, doc_ids=ids,
            )
            # 未知文档**不出现在** `reports` 里（不补空快照）—— 平台据此区分
            # 「从未摄取」与「摄取过但没报告」。
            return CapabilityResponse.ok(request.request_id, data={"reports": {
                doc: {
                    "task_id": snap.task_id,
                    "status": snap.status,
                    "quality_report": snap.quality_report,
                }
                for doc, snap in snaps.items()
            }})

        if action == "get_bad_quality_tasks":
            since = None
            since_days = data.get("since_days")
            if since_days is not None:
                since = datetime.now(timezone.utc) - timedelta(days=int(since_days))
            anomalies = await _read_bad_quality_tasks(
                tenant_id=tenant_id,
                kb_ids=[str(x).strip() for x in (data.get("kb_ids") or [])] or None,
                limit=int(data.get("limit", 50)),
                since=since,
            )
            items = [
                {
                    "task_id": a.task_id,
                    "kb_id": a.kb_id,
                    "document_id": a.doc_id,
                    "verdict": (a.quality_report or {}).get("verdict"),
                    "reasons": (a.quality_report or {}).get("reasons") or [],
                    "occurred_at": (
                        a.occurred_at.isoformat() if a.occurred_at else None
                    ),
                }
                for a in anomalies
            ]
            return CapabilityResponse.ok(request.request_id, data={
                "items": items, "total": len(items),
            })

        if action != "get_task_status":
            # `validate_input` 已经把 action 限死在 `_ACTIONS` 内，只有**直接调
            # `execute()`**（绕过 `__call__`）才会落到这里。显式拒绝，别让一个
            # `KeyError('task_id')` 冒充「JonexAnything 内部错误」的 500。
            return CapabilityResponse.error(
                request.request_id, 400, f"未实现 action {action}",
                details={"error_code": "MISSING_PARAM"},
            )

        view = await self._app.get_task_status(
            task_id=data["task_id"], tenant_id=tenant_id
        )
        if view is None:
            # 跨租户与不存在同口径返回 None（引擎侧如此），这里也不区分：
            # 区分会给「猜到 task_id」的人一个存在性探针。
            return CapabilityResponse.error(
                request.request_id, 404, "任务不存在",
                details={"error_code": "task_not_found"},
            )
        identity = await _read_engine_task_identity(task_id=data["task_id"], tenant_id=tenant_id)
        return CapabilityResponse.ok(request.request_id, data={
            **identity,
            "status": view.status,
            "chunk_count": view.chunk_count,
            "error_code": view.error_code,
            "error_message": view.error_message,
        })

    async def _list_chunks(
        self, request: CapabilityRequest, data: dict, kb_id: str,
    ) -> CapabilityResponse:
        """按 `(tenant, kb, doc)` 列出切片投影。**纯读，不写引擎。**

        切片结果只在**引擎库**（`parsed_chunks`）。平台侧详情页的 chunk 列表
        按文档粘性分流（`document_service._get_engine_chunks`）：新链路（jxa）
        文档经本读口读取；rag 链文档走 LightRAG 投影（spec §5.10 / A18-D9）。
        """
        # 引擎的 `ValidationError` 是 `AppError` ⇒ `execute` 的兜底把它翻成 400 +
        # `error_code=validation_error`，与引擎 HTTP 端点同一套码。校验放在**读库之前**：
        # 坏 limit 不该换来一次会话与一次全表扫描（查完再丢掉，正是这道闸要拦的）。
        from jonex_anything.kernel.errors import ValidationError

        limit = data.get("limit")
        if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int)
            or not 1 <= limit <= _CHUNK_LIMIT_MAX
        ):
            raise ValidationError(
                f"limit 必须在 1..{_CHUNK_LIMIT_MAX}", detail={"limit": limit}
            )

        rows = await _read_engine_chunks(
            tenant_id=request.tenant_id, kb_id=kb_id, doc_id=data["document_id"],
        )
        # `total` 是**全量**计数而不是本页条数：分页的调用方靠它渲染总页数，写成
        # `len(page)` 会第一页对、第二页少一半。不传 limit 就一个都不截（见常量注释）。
        page = rows if limit is None else rows[:limit]
        return CapabilityResponse.ok(request.request_id, data={
            "doc_id": data["document_id"],
            "total": len(rows),
            "chunks": [
                {"chunk_index": r.chunk_index, "content": r.content,
                 "file_source": r.file_source}
                for r in page
            ],
        })

    async def _list_chunk_spans(
        self, request: CapabilityRequest, data: dict, kb_id: str,
    ) -> CapabilityResponse:
        """按 `(tenant, kb, doc, chunk_indexes)` 读切片→span 的位置投影。

        **纯读**。响应里每个 item 都带 `file_source`：KB 层要用它做旧引用一致性
        校验（引用里存的 anchor 与当前 chunk 的锚点串是否仍指向同一处），所以
        这条读口不能只回 bbox。

        空 `chunk_indexes`（缺省 / `[]`）直接回空 `items`，**不展开成全文档**：
        「没指定要哪几片」与「要整份文档」是两件事，猜后者会把一次定位请求
        放大成整篇读。

        未知 `chunk_index` **不出现在** `items` 里（不补空壳）—— 调用方请求的
        是「这几片的定位」，没投影的那片本来就没有可回的东西。
        """
        doc_id = data["document_id"]
        # 不在这里做类型转换：形状归 `validate_input`。静默 `int("3")` 会把
        # 一个调用方 bug 变成一次合法查询，排查时看不出任何痕迹。
        indexes = list(data.get("chunk_indexes") or [])
        if not indexes:
            return CapabilityResponse.ok(request.request_id, data={
                "doc_id": doc_id, "items": [],
            })

        spans_by_key, chunks_by_index = await _read_engine_span_projection(
            tenant_id=request.tenant_id, kb_id=kb_id, doc_id=doc_id,
            chunk_indexes=indexes,
        )
        # span 原文（ParsedSpan.text）：image/table 这类 span 没有 text_start/text_end，
        # 调用方（规则引擎的标注）要靠 text 做「引文 → bbox」的匹配。
        span_texts: dict[int, str] = {}
        try:
            from jonex_anything.infra.db import session_scope
            from jonex_anything.storage.models import ParsedSpan
            from sqlalchemy import select as _select

            async with session_scope() as session:
                rows = (await session.execute(
                    _select(ParsedSpan.span_id, ParsedSpan.text).where(
                        ParsedSpan.tenant_id == request.tenant_id,
                        ParsedSpan.kb_id == kb_id,
                        ParsedSpan.doc_id == doc_id,
                    )
                )).all()
                span_texts = {int(row.span_id): (row.text or "") for row in rows}
        except Exception:  # noqa: BLE001 —— 原文读不到就只回坐标（调用方按无 text 降级）
            span_texts = {}

        # 原序组装：调用方按自己给的顺序渲染，别改成按 chunk_index 排 ——
        # 那会让「高亮第 2 片先于第 1 片」这类顺序信息静默消失。
        items = []
        for index in indexes:
            chunk = chunks_by_index.get(index)
            if chunk is None:
                continue
            items.append({
                "chunk_index": index,
                "file_source": chunk.file_source,
                # 逐字段 dict（不用 `dataclasses.asdict`）：读口的 `SpanRow` 是
                # dataclass，但测试替身与未来任何 duck-typed 行对象都只要能取
                # 属性即可 —— 字段名与 `SpanRow` 一一对应。
                "spans": [
                    {
                        "span_id": s.span_id,
                        "span_type": s.span_type,
                        "page_idx": s.page_idx,
                        "bbox": s.bbox,
                        "origin": s.origin,
                        "ordinal": s.ordinal,
                        "text_start": s.text_start,
                        "text_end": s.text_end,
                        "time_start": s.time_start,
                        "time_end": s.time_end,
                        "text": span_texts.get(s.span_id, ""),
                    }
                    for s in spans_by_key.get((doc_id, index), [])
                ],
            })
        return CapabilityResponse.ok(request.request_id, data={
            "doc_id": doc_id, "items": items,
        })


async def _read_engine_task_identity(*, task_id: str, tenant_id: str) -> dict:
    from jonex_anything.infra.db import session_scope
    from jonex_anything.service.tasks import get_task
    async with session_scope() as session:
        row = await get_task(session, task_id=task_id, tenant_id=tenant_id)
        if row is None:
            from jonex_anything.kernel.errors import NotFoundError
            raise NotFoundError("任务不存在")
        return {"task_id": row.task_id, "document_id": row.doc_id, "knowledge_base_id": row.kb_id,
                "content_generation": row.content_generation}


async def _read_engine_delivery(*, tenant_id: str, kb_id: str, doc_id: str) -> dict:
    """Platform-only projection of existing public delivery in one repeatable-read transaction."""
    from jonex_anything.api.routers.delivery import _read_snapshot_inputs, _asset_list
    from jonex_anything.infra.db import delivery_read_scope
    from jonex_anything.service.bundle import build_snapshot_payload, compute_bundle_sha
    from jonex_anything.storage.repository import fetch_spans_for_chunks
    from jonex_anything.storage.models import ParsedSpan
    from sqlalchemy import select

    async with delivery_read_scope() as session:
        task, meta, chunks, count = await _read_snapshot_inputs(
            session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id)
        spans = await fetch_spans_for_chunks(session, tenant_id=tenant_id, kb_id=kb_id,
            items=[(doc_id, c.chunk_index) for c in chunks]) if chunks else {}
        # SpanRecord intentionally omits the persisted span_id. Read scoped ORM
        # rows here so image bindings can use the actual chunk-span relation.
        native_spans = (await session.execute(select(ParsedSpan).where(
            ParsedSpan.tenant_id == tenant_id, ParsedSpan.kb_id == kb_id,
            ParsedSpan.doc_id == doc_id).order_by(ParsedSpan.reading_order))).scalars().all()
        payload = build_snapshot_payload(tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id,
            task=task, meta=meta, chunks=chunks, span_count=count, assets=_asset_list(chunks),
            bundle_sha=compute_bundle_sha(tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id, chunks=chunks))
        payload["task"] = {"task_id": task.task_id if task else None,
            "content_generation": getattr(task, "content_generation", None),
            "status": str(getattr(task, "status", "UNKNOWN"))}
        # Read the persisted observations in the SAME snapshot, rather than
        # trusting an unversioned content_list.json left on the shared volume.
        from jonex_anything.domain.chunk.file_source import parse_file_source
        from jonex_core.capability.atomic.jonex_anything.delivery_projection import project_content_items
        from .wiki_assets import load_wiki_image_proofs

        image_proofs = load_wiki_image_proofs(tenant_id, kb_id, doc_id, task, native_spans)
        content_items, quality_gaps, image_assets = project_content_items(
            native_spans, chunks, spans, payload.get("assets", []), doc_id, parse_file_source,
            image_proofs=image_proofs,
        )
        payload["content_items"], payload["delivery_quality_gaps"] = content_items, quality_gaps
        if image_assets:
            payload["wiki_image_proofs"] = image_assets
        for chunk in payload.get("chunks", []):
            chunk["spans"] = [{key: getattr(span, key, None) for key in (
                "span_id", "span_type", "ordinal", "page_idx", "bbox", "origin",
                "text_start", "text_end", "time_start", "time_end")}
                for span in spans.get((doc_id, chunk["chunk_index"]), [])]
    return payload


async def _delete_engine_projection(
    *, tenant_id: str, kb_id: str, doc_id: str,
) -> dict[str, int]:
    """删除引擎库的单文档投影（归档/删除/销毁的清理口）。

    函数内 import 引擎依赖，理由同 `_read_engine_chunks`。幂等：没有投影时全 0。
    """
    from jonex_anything.infra.db import session_scope
    from jonex_anything.storage.repository import delete_projection

    async with session_scope() as session:
        return await delete_projection(
            session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id,
        )


async def _read_engine_chunks(*, tenant_id: str, kb_id: str, doc_id: str) -> list:
    """读引擎库的 chunk 投影（B1：引擎与适配器同进程）。

    **函数内 import**（与 `initialize()` 里 import 门面同一条规矩）：这两处都是引擎
    依赖，模块级 import 会把它们拉进平台的每一个进程 —— 平台 venv 里连
    `jonex_anything.storage.repository` 都导不进来（要 `structlog`）。

    **只搬三列**（`chunk_index` / `content` / `file_source`）：`file_source` 是平台侧
    唯一的定位来源（页码 / 字符区间 / 时间轴 / 表格行 / 图片序号全在里面），解析归
    平台那份**宽松**解析器做 —— 引擎 HTTP 端点那份 `_to_out` 用的是 pydantic v2 语法，
    而平台侧钉的是 `pydantic<2`（导入即 ImportError），且这条 in-process 读路本来
    就不经过那个路由。
    """
    from jonex_anything.infra.db import session_scope
    from jonex_anything.storage.repository import fetch_chunks_by_doc

    async with session_scope() as session:
        return await fetch_chunks_by_doc(
            session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id,
        )


async def _read_engine_span_projection(
    *, tenant_id: str, kb_id: str, doc_id: str, chunk_indexes: list[int],
) -> tuple[dict[tuple[str, int], list], dict[int, object]]:
    """读引擎库的「切片 → span」位置投影 + 每片的 `file_source`。

    返回 `(spans_by_key, chunks_by_index)`：

    - `spans_by_key`：`(doc_id, chunk_index) -> list[SpanRow]`，顺序由引擎的
      `ordinal` 定（`fetch_spans_for_chunks` 已排好）。
    - `chunks_by_index`：`chunk_index -> ChunkRecord`，**不存在的片不出现**
      （`fetch_chunk_by_index` 返回 `None`）。

    两个读口共用**同一连接 + 同一事务**：PostgreSQL READ COMMITTED 下每条语句
    各取一次快照，所以这里**不保证单快照**，只是把「span 已换、chunk 还是旧
    锚点」的中间态窗口缩到最小；分成两次会话会显著放大该窗口，调用方拿它做
    一致性校验时可能把并发重建误判成「引用失效」。

    **函数内 import**（与 `_read_engine_chunks` 同一条规矩）：平台 venv 里导不进
    `jonex_anything.*` 的依赖树。本函数同时是测试的 patch 点。
    """
    from jonex_anything.infra.db import session_scope
    from jonex_anything.storage.repository import (
        fetch_chunk_by_index,
        fetch_spans_for_chunks,
    )

    async with session_scope() as session:
        spans_by_key = await fetch_spans_for_chunks(
            session,
            tenant_id=tenant_id,
            kb_id=kb_id,
            items=[(doc_id, index) for index in chunk_indexes],
        )
        chunks_by_index: dict[int, object] = {}
        for index in chunk_indexes:
            chunk = await fetch_chunk_by_index(
                session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id,
                chunk_index=index,
            )
            if chunk is not None:
                chunks_by_index[index] = chunk
        return spans_by_key, chunks_by_index


async def _read_latest_ingest_task(*, tenant_id: str, kb_id: str, doc_id: str):
    """读引擎库最近一次摄取任务（质量报告读口）。

    函数内 import 引擎依赖，理由同 `_read_engine_chunks`：平台 venv 里导不进
    `jonex_anything.*` 的依赖树。**没有任务返回 None**，由调用方翻成 404。
    """
    from jonex_anything.infra.db import session_scope
    from jonex_anything.storage.repository import fetch_latest_ingest_task

    async with session_scope() as session:
        return await fetch_latest_ingest_task(
            session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id,
        )


async def _read_latest_ingest_tasks(*, tenant_id: str, kb_id: str, doc_ids: list[str]):
    """批量版 `_read_latest_ingest_task`（列表页用）。"""
    from jonex_anything.infra.db import session_scope
    from jonex_anything.storage.repository import fetch_latest_ingest_tasks

    async with session_scope() as session:
        return await fetch_latest_ingest_tasks(
            session, tenant_id=tenant_id, kb_id=kb_id, doc_ids=doc_ids,
        )


async def _read_bad_quality_tasks(*, tenant_id: str, kb_ids, limit: int, since):
    """读引擎库最近 `verdict='bad'` 的任务（数据运营异常清单）。"""
    from jonex_anything.infra.db import session_scope
    from jonex_anything.storage.repository import fetch_bad_quality_tasks

    async with session_scope() as session:
        return await fetch_bad_quality_tasks(
            session, tenant_id=tenant_id, kb_ids=kb_ids,
            since=since, limit=limit,
        )
