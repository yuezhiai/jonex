# [jonex] 新增文件：LLM/Embedding 计量上下文透传
#
# 作用：让 LightRAG 内部发起的 LLM/Embedding 调用带上 X-Jonex-* 头，
#       使 llm-gateway 能记录 tenant/kb/doc/scene/trace 维度。
#
# 两条透传链路（见 JONEX_CHANGES.md）：
#   1) 在线查询（/query、/query/stream）：同步 HTTP 请求 —— 用本模块的 contextvar，
#      由 server 中间件从请求头读 X-Jonex-* 存入，LLM/embedding 调用时读出注入。
#   2) 入库抽取（后台 pipeline）：异步 task，contextvar 跨 task 失效 ——
#      改用数据载体 file_source（kb=|doc=|tenant=|...）透传，见 parse_file_source。
#
# 注意：所有改动以 # [jonex] 标记，便于升级 LightRAG 时定位。

import logging
import os
import time
from contextvars import ContextVar, Token
from typing import Optional

logger = logging.getLogger(__name__)

# 当前请求的计量上下文（仅在线查询路径有效）
_jonex_ctx: ContextVar[Optional[dict]] = ContextVar("jonex_metering_ctx", default=None)

# [jonex] 非法租户字面量不得作为计量维度。空串也在内——它意味着
# 该维度缺失，不能拿来拼一个"半截"三元组去归因。
_ILLEGAL_METERING_LITERALS = frozenset(
    {"", "default", "default_tenant", "system", "unknown"}
)


def set_jonex_context_from_headers(headers) -> Token:
    """从 HTTP 请求头提取 X-Jonex-* 存入 contextvar，返回 reset token。

    headers: 支持 .get() 的对象（FastAPI/Starlette Headers）。
    """
    ctx = {
        "tenant_id": (headers.get("X-Jonex-Tenant-Id") or "").strip(),
        "kb_id": (headers.get("X-Jonex-Kb-Id") or "").strip(),
        "doc_id": (headers.get("X-Jonex-Doc-Id") or "").strip(),
        "user_id": (headers.get("X-Jonex-User-Id") or "").strip(),
        "scene": (headers.get("X-Jonex-Scene") or "").strip(),
        "trace_id": (
            headers.get("X-Jonex-Trace-Id") or headers.get("X-Request-ID") or ""
        ).strip(),
    }
    return _jonex_ctx.set(ctx)


def set_jonex_context_from_file_source(file_source: Optional[str]) -> Optional[Token]:
    """[jonex] 入库 pipeline 专用：从 file_source 解析维度并写入 contextvar。

    背景：入库 embedding 在后台 pipeline 的独立 asyncio task 中执行，
    既拿不到请求级 contextvar，调用链也不携带 file_source，导致计量
    tenant/kb/doc 全空（JONEX_CHANGES.md 已知约束）。

    解法：在 LightRAG `process_document` 入口（已解析出携带
    kb=|doc=|tenant= 的 file_path）调用本函数写入 contextvar。由于
    contextvar 会在 `asyncio.create_task` 时被复制进子 task，之后创建的
    embedding upsert 子 task（chunks_vdb / entities_vdb / relationships_vdb）
    便能读到维度。又因每个文档跑在各自独立 task、context 互不影响，
    并发入库不会串租户。

    仅当 file_source 解析出 tenant/kb/doc 任一维度时才设置，避免用
    "unknown_source" 这类裸路径污染。无可用维度返回 None（调用方据此
    决定是否需要 reset）。
    """
    fs = parse_file_source(file_source)
    if not (fs.get("tenant_id") or fs.get("kb_id") or fs.get("doc_id")):
        return None
    ctx = {
        "tenant_id": fs.get("tenant_id", ""),
        "kb_id": fs.get("kb_id", ""),
        "doc_id": fs.get("doc_id", ""),
        "user_id": "",
        # scene 设为 lightrag_extract：入库期间走 contextvar 的 LLM 调用（如
        # merge/summary，未带 _jonex_file_source）据此正确归类为抽取场景，
        # 避免落到 LLM 路径的 default_scene=lightrag_query 而污染查询统计。
        # embedding 调用方（openai_embed）会再用 lightrag_embed 覆盖；带
        # file_source 的抽取 LLM 走 file_source 分支（同为 lightrag_extract），均不冲突。
        "scene": "lightrag_extract",
        "trace_id": fs.get("trace_id", ""),
    }
    return _jonex_ctx.set(ctx)


def clear_jonex_context(token: Token) -> None:
    """请求结束时还原 contextvar，避免污染同一事件循环的其他任务。"""
    try:
        _jonex_ctx.reset(token)
    except (ValueError, LookupError):
        # 跨 task reset 可能失败，忽略
        pass


def parse_file_source(file_source: Optional[str]) -> dict:
    """解析入库数据载体 file_source（kb=|doc=|tenant=|file=|chunk=）为维度 dict。"""
    if not file_source:
        return {}
    parts = dict(p.split("=", 1) for p in file_source.split("|") if "=" in p)
    return {
        "tenant_id": parts.get("tenant", ""),
        "kb_id": parts.get("kb", ""),
        "doc_id": parts.get("doc", ""),
        "trace_id": parts.get("trace", ""),
    }


def pick_file_source(paths) -> Optional[str]:
    """从候选 file_path 中挑一个可解析出租户/知识库的 file_source。

    摘要调用（实体/关系描述合并）原先不传 ``_jonex_file_source``，后台任务又
    未必有 contextvar，导致计量头整体缺失、网关落成 tenant=unknown + scene=unknown。
    优先返回能解析出 tenant/kb/doc 的路径；否则退回第一个非空、非占位路径。
    """
    candidates = []
    for path in paths or []:
        if not isinstance(path, str):
            continue
        path = path.strip()
        if not path or path == "unknown_source" or path.startswith("..."):
            continue
        candidates.append(path)
        fs = parse_file_source(path)
        if fs.get("tenant_id") or fs.get("kb_id") or fs.get("doc_id"):
            return path
    return candidates[0] if candidates else None


def resolve_unique_file_source(paths) -> tuple[Optional[str], Optional[str]]:
    """[jonex] 从候选 file_path 中挑出唯一可归因的 file_source。

    custom-kg / custom-chunks 回写路径的 embedding 调用不经过
    ``set_jonex_context_from_file_source``，但其数据载体 ``file_path`` 带有
    ``kb=|doc=|tenant=`` 锚点。若同一请求的锚点指向多个 ``(tenant, kb, doc)``
    三元组，任何"挑一个"的做法都会把 A 租户的 Token 记到 B 租户账上——比
    unknown 严重得多。故此处只接受**唯一**三元组。

    返回 ``(file_source, reason)``：
      - ``(path, None)``：恰好一个可归因三元组，可以设置上下文；
      - ``(None, None)``：没有任何锚点（裸路径 / 无路径），保持 unknown；
      - ``(None, "mixed")``：多个不同三元组，拒绝归因；
      - ``(None, "illegal")``：三元组任一值为非法字面量，拒绝归因。

    调用方负责记录 WARNING（见 ``apply_jonex_context_from_paths``）。
    """
    triples: dict[tuple[str, str, str], str] = {}
    for path in paths or []:
        if not isinstance(path, str):
            continue
        path = path.strip()
        if not path or path == "unknown_source" or path.startswith("..."):
            continue
        fs = parse_file_source(path)
        triple = (
            fs.get("tenant_id", "").strip(),
            fs.get("kb_id", "").strip(),
            fs.get("doc_id", "").strip(),
        )
        if not any(triple):
            # 裸路径（如 "custom_kg"）没有锚点，不参与归因，也不构成冲突。
            continue
        triples.setdefault(triple, path)

    if not triples:
        return None, None

    if any(
        value in _ILLEGAL_METERING_LITERALS for triple in triples for value in triple
    ):
        return None, "illegal"

    if len(triples) > 1:
        return None, "mixed"

    return next(iter(triples.values())), None


def _fill_missing_data_dims(ctx: dict, payload: dict) -> None:
    """[jonex] 用锚点补齐请求级上下文缺失的 kb/doc（绝不覆盖已有值）。

    成本归属下租户以请求级为准，但 kb/doc 是数据维度：请求头没带、锚点与
    请求级租户一致时，采用锚点能让计量落到具体知识库，且不会串租户。
    """
    for key in ("kb_id", "doc_id"):
        if not (ctx.get(key) or "").strip() and payload.get(key):
            ctx[key] = payload[key]


def _mark_attribution_conflict() -> Optional[Token]:
    """[jonex] 在当前计量上下文里打上归因冲突标记。

    有请求级上下文时直接改它的 dict（同一 task 内后续调用都能看到）；
    没有时建一个只含标记的最小上下文并返回 token，交给调用方 ``clear``。
    标记最终由 ``build_metering_headers`` 转成 ``X-Jonex-Attribution-Conflict``，
    网关据此落 ``metering.llm_usage_log.attribution_conflict``（不改变归因结果）。
    """
    ctx = _jonex_ctx.get()
    if ctx is not None:
        ctx["attribution_conflict"] = True
        return None
    return _jonex_ctx.set({"attribution_conflict": True})


def apply_jonex_context_from_paths(paths, client: str = "") -> Optional[Token]:
    """[jonex] 解析候选 file_path 并设置计量上下文；拒绝归因时记录 WARNING。

    三个回写入口（``ainsert_custom_kg`` / ``ainsert_custom_chunks`` /
    ``/documents/chunks/update``）共用本函数，保证守卫口径一致。

    必须**早于**任何 ``embedding_func(...)`` 入队调用；返回的 token 需在
    入队完成后的 ``finally`` 中交给 ``clear_jonex_context``（入队时
    ``copy_context()`` 已复制上下文，reset 不影响已入队任务）。

    归因语义（成本归属口径）——「谁调用谁付费」，
    请求级鉴权租户优先。它由 Server 中间件从 ``X-Jonex-Tenant-Id`` 写入，
    回答的是"谁调用了这次请求"；payload 锚点只作一致性校验与兜底：

    - 请求级有合法租户 → **永不覆盖**；payload 冲突（mixed / 非法 / 不一致）
      只记录告警，计量仍归请求级租户（调用方身份是真实的，比 unknown 有信息量）。
    - 请求级没有 → 采用唯一的 payload 锚点（数据归属兜底）；mixed / 非法仍放弃。
    - 两级都没有 → 保持 unknown。

    三方不一致（唯一锚点 ≠ 请求级租户）**必须告警**：这是"看起来归因成功"
    的静默误归因，比 mixed 更危险。

    无需覆盖或拒绝归因时均返回 ``None``。
    """
    request_ctx = _jonex_ctx.get() or {}
    request_tenant = (request_ctx.get("tenant_id") or "").strip()
    has_request_tenant = (
        bool(request_tenant) and request_tenant not in _ILLEGAL_METERING_LITERALS
    )

    fs, reason = resolve_unique_file_source(paths)

    # 冲突审计：无论最终是否覆盖都记录，避免静默误归因。
    conflict_token: Optional[Token] = None
    if reason is not None:
        logger.warning(
            "[jonex-metering] file_source 守卫拒绝归因: reason=%s client=%s "
            "request_tenant=%s（按成本归属保留请求级租户或落 unknown）",
            reason,
            client or "-",
            request_tenant or "-",
        )
        conflict_token = _mark_attribution_conflict()
    elif fs:
        payload_dims = parse_file_source(fs)
        payload_tenant = (payload_dims.get("tenant_id") or "").strip()
        if has_request_tenant and payload_tenant and payload_tenant != request_tenant:
            logger.warning(
                "[jonex-metering] 锚点租户与请求级租户不一致: "
                "request=%s payload=%s client=%s（按成本归属保留请求级）",
                request_tenant,
                payload_tenant,
                client or "-",
            )
            conflict_token = _mark_attribution_conflict()
        elif has_request_tenant:
            # 锚点与请求级一致（或锚点没有租户）：只补数据维度，不动租户。
            _fill_missing_data_dims(request_ctx, payload_dims)

    # 成本归属：请求级租户是权威来源，绝不覆盖。
    if has_request_tenant:
        # 冲突标记已写进现有上下文；无新 token 需要清理。
        return conflict_token
    if reason is not None:
        # 无请求级租户且拒绝归因：返回冲突标记 token（若有），交给调用方 clear。
        return conflict_token
    if not fs:
        return None
    return set_jonex_context_from_file_source(fs)


# ── [jonex] embedding 兜底观测 ───────────────────────────────────────────
# 判据与限流状态放在模块级，openai.py 的 embedding 分支只调用本函数。
_unattributed_warn_at: dict[tuple[str, int], float] = {}
_UNATTRIBUTED_WARN_INTERVAL_SECONDS = 300.0


def warn_if_unattributed_embedding(
    headers: Optional[dict],
    *,
    scene: str,
    client: str = "",
    interval: float = _UNATTRIBUTED_WARN_INTERVAL_SECONDS,
) -> bool:
    """[jonex] embedding 请求缺 ``X-Jonex-Tenant-Id`` 时限流告警。

    判据是"头里没有租户"而非 ``headers is None``——中间件总会写入 dict，
    ``build_metering_headers`` 也不会返回 None。按 ``(scene, 进程)`` 限流，
    避免每批 embedding 刷屏。只记录 scene/kb/doc 与客户端标识，不打印凭据。

    返回本次是否真的发出了告警（便于测试）。
    """
    if headers and headers.get("X-Jonex-Tenant-Id"):
        return False

    key = (scene, os.getpid())
    now = time.monotonic()
    last = _unattributed_warn_at.get(key)
    if last is not None and now - last < interval:
        return False
    _unattributed_warn_at[key] = now

    logger.warning(
        "[jonex-metering] embedding 缺租户计量头（将落 unknown）: "
        "scene=%s client=%s kb=%s doc=%s",
        scene or "-",
        client or "-",
        (headers or {}).get("X-Jonex-Kb-Id") or "-",
        (headers or {}).get("X-Jonex-Doc-Id") or "-",
    )
    return True


def build_metering_headers(
    file_source: Optional[str] = None,
    default_scene: str = "lightrag",
    force_scene: Optional[str] = None,
) -> Optional[dict]:
    """构造注入下游（llm-gateway）的 X-Jonex-* 头。

    优先级：入库 file_source（若提供）> 在线查询 contextvar。
    - file_source 命中：scene=lightrag_extract（入库抽取）。
    - contextvar 命中：scene 取请求头透传值，缺省用 default_scene。
    - force_scene 非空时：无视以上所有规则，强制使用 force_scene
      （用于 rerank 等与查询 LLM 同 task 树但需要独立 scene 分类的场景）。
    - 都没有：返回 None（不注入，gateway 走 auto 兜底）。
    """
    dims = {}
    scene = ""

    fs = parse_file_source(file_source)
    if fs and (fs.get("tenant_id") or fs.get("kb_id") or fs.get("doc_id")):
        dims = fs
        scene = "lightrag_extract"
    else:
        ctx = _jonex_ctx.get()
        if ctx:
            dims = ctx
            scene = ctx.get("scene") or default_scene

    if force_scene:
        scene = force_scene

    if not dims:
        return None

    headers = {}
    if dims.get("tenant_id"):
        headers["X-Jonex-Tenant-Id"] = dims["tenant_id"]
    if dims.get("kb_id"):
        headers["X-Jonex-Kb-Id"] = dims["kb_id"]
    if dims.get("doc_id"):
        headers["X-Jonex-Doc-Id"] = dims["doc_id"]
    if dims.get("user_id"):
        headers["X-Jonex-User-Id"] = dims["user_id"]
    if dims.get("trace_id"):
        headers["X-Jonex-Trace-Id"] = dims["trace_id"]
    if scene:
        headers["X-Jonex-Scene"] = scene
    # 归因冲突标记：只影响计量审计列，不改变 tenant 归因。
    if dims.get("attribution_conflict"):
        headers["X-Jonex-Attribution-Conflict"] = "1"

    return headers or None
