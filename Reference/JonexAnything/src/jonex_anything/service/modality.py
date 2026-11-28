"""富化段（spec §5.8 / §5.9 / D3 / D11）：VLM 生成 content → `enrich_chunks` 写回。

**两条入口共用本模块**（D3）—— 图**都从参数进来**，本模块自己不取图：
- ingest 内联：`images_by_ordinal` 按 `img_path` 从刚解出的 zip 里解出来；
- 重跑富化：图已被资产段落进对象存储，由重跑入口按锚点（`image_idx` + `aext`）
  取回后同样以 `images_by_ordinal` 传进来。

重跑不能靠重解析 —— MinerU `hybrid-engine` 有**跑间非确定性**（实测同一 PDF 两次
解析有 11/2677 项正文微差），重解析会换掉整份投影、`chunk_index` 全变，
已富化结果连同 `aext` 锚点一起作废。
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from jonex_anything.domain.chunk.tokenizer import count_tokens, tokenizer_available
from jonex_anything.domain.modality.content import DEFAULT_BUDGET, compose
from jonex_anything.domain.modality.gate import is_layout_artifact, read_dimensions
from jonex_anything.domain.modality.prompts import chart_prompt, image_prompt
from jonex_anything.domain.modality.targets import ModalityTarget, collect_targets
from jonex_anything.infra.settings import Settings, get_settings
from jonex_anything.infra.vlm import VlmConfig, ask_about_image
from jonex_anything.kernel.errors import AppError
from jonex_anything.service.assets import AssetStorageLoader, load_asset_storage
from jonex_anything.service.enrich import enrich_chunks
from jonex_anything.storage.repository import (
    ChunkContentUpdate,
    fetch_chunks_by_doc,
)

logger = structlog.get_logger(__name__)

_MIME_BY_EXT = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                "gif": "image/gif", "webp": "image/webp", "bmp": "image/bmp"}


@dataclass
class ModalityStats:
    vlm_ok: int = 0
    empty_reply: int = 0
    no_json: int = 0
    abandoned: int = 0
    vlm_failed: int = 0
    # 「没有字节」与「读不出尺寸」是**两类不同的失败**（同 `ReenrichImages` 把
    # `skipped_no_aext` / `fetch_failed` 分开计数的那条纪律）：
    # - `no_image` = 图**根本没到手上**（zip 里缺这一项、ordinal 对不上、
    #   重跑时对象存储里没有），要往**上游/资产段**查；
    # - `undecodable` = 字节**到了但读不出尺寸**（截断 / 半张图 / 不是图片），
    #   要往**解析产物质量**查。
    # 合成一个数就答不出「是链路上游没准备好，还是这批图本身是坏的」——
    # 而这正是运维拿到 `SUCCEEDED` 之后唯一能看的两个数。
    no_image: int = 0
    # 上游**明确没给**位图（原生态 Office 解析实测：MinerU 发出的 `chart` item
    # `img_path` 是空串）—— **有意跳过**，与 `gated` 同类。它与 `no_image` 分开的
    # 理由就是上面那条：`no_image` 要能**干净地**表示「该有却没有、得去查」，
    # 而这一档是「本来就没有」。⚠ 只有 ingest 传得进来这个集合（见
    # `domain/modality/targets.bitmapless_ordinals` 的 docstring）：
    # 重跑路径读不到 `img_path`，那边的同类目标仍落 `no_image`。
    no_bitmap: int = 0
    undecodable: int = 0
    gated: int = 0
    written: int = 0
    anchor_patches_skipped: int = 0
    # tiktoken 不可用时预算检查整条跳过（`content._fits`）⇒ `no_json` / `abandoned`
    # 恒为 0 **不是好消息**，是「没测过」。与 P2 的 `oversize_text_chunks` 同一条纪律：
    # 读那两个数之前先看这一位（🔧 2026-09-27 订正：这条纪律的书写处在
    # `tokenizer.py:73-76` 的 `chars_for_tokens` docstring；原引用 `text_packer.py:239`
    # 指不到东西 —— 那一位是**别处**的注释，位移之后更成了一行空白）。
    tokenizer_available: bool = True


# VLM 图像识别的计量 scene（固定值，不随部署变）：`raganything_vlm` 已被
# Rag-anything 占用，复用会丢失引擎区分度。
_VLM_SCENE = "jonex_anything_vlm"


def _vlm_config(
    settings: Settings,
    *,
    tenant_id: str | None = None,
    kb_id: str | None = None,
    doc_id: str | None = None,
    scene: str | None = None,
) -> VlmConfig:
    return VlmConfig(
        base_url=settings.vlm_base_url,
        model=settings.vlm_model,
        api_key=settings.vlm_api_key,
        timeout=settings.vlm_timeout,
        tenant_id=tenant_id,
        kb_id=kb_id,
        doc_id=doc_id,
        scene=scene,
    )


async def _ask_one(
    target: ModalityTarget,
    raw: bytes,
    ext: str,
    *,
    caption: str | None,
    config: VlmConfig,
) -> tuple[str | None, str]:
    """返回 `(组装后的 content, degrade 标记)`；调用方据标记计数。

    `content is None` ⇒ 这次没东西可写回（保留 P2 的占位），三种降级各有一个标记。

    `caption` 由调用方**先解析好**（显式图注优先、占位回落）再传进来：解析要用到
    `captions_by_ordinal` 那份映射，而它是 `enrich_modality` 的入参 ——
    不属于「问一次 VLM」这件事。
    """
    # 图注作**上下文**喂进去（P2 §5.7）。它绝不替代 VLM 的输出 ——
    # 「按 D6 字面：有文字就不调 VLM」会让一张带图注的图永远不被看过。
    prompt = chart_prompt(caption) if target.ctype == "chart" else image_prompt(caption)
    reply = await ask_about_image(
        raw,
        mime=_MIME_BY_EXT.get(ext, "image/jpeg"),
        prompt=prompt,
        config=config,
    )
    result = compose(reply, budget=DEFAULT_BUDGET, count_tokens=count_tokens)
    return result.text, result.degraded


async def enrich_modality(
    session: AsyncSession,
    *,
    tenant_id: str,
    kb_id: str,
    doc_id: str,
    images_by_ordinal: Mapping[int, bytes],
    img_paths_by_ordinal: Mapping[int, str],
    settings: Settings | None = None,
    asset_outcome=None,
    captions_by_ordinal: Mapping[int, str] | None = None,
    bitmapless_ordinals: Collection[int] = (),
    descriptions_out: dict[int, str] | None = None,
) -> ModalityStats:
    """对一份已落库的文档执行富化段。调用方负责提交事务。

    **只改模态目标行的 `content`**，并顺带把资产段已确认的 `aext` 一起补进锚点。
    其余行（正文 / 表格 / 版式四类 / code / list / equation）**一字不动**。

    `img_paths_by_ordinal` 本函数**用不上**（扩展名的来源是 `asset_outcome.uploaded`
    与锚点里的 `aext`）：留着它是为了与资产段**同一个形状**，让两条入口（内联 /
    重跑）传给 `enrich_modality` 的都是同一对映射，不必各自裁剪。

    `captions_by_ordinal`（`image_idx` → **真图注**，取自 `parsed_spans.text`）
    **只有重跑路径需要传**，而且语义是**「传了就以它为准」**（不是「显式优先、缺了回落」）：
    它是**稀疏**的，洞 = **这张图没有图注** —— 此时什么都不加。理由见下面 `_prepare`
    里的分支：重跑时 `target.placeholder` 是**上一轮 VLM 的输出**，回落等于把旧答案
    当新读出结果喂回模型。不传才回落占位正文 —— 那是 ingest 路径（富化发生在写入
    **之前**，占位就是切片器填的真图注），故 `service/orchestrator.py` 一行未动。

    `bitmapless_ordinals`（`image_idx` 集合，**只有 ingest 传得进来**）＝ 上游明确
    没有位图的那批号（原生态 Office 的 `chart` 实测就是空 `img_path`，
    见 `domain/modality/targets.bitmapless_ordinals`）。它们记 `no_bitmap`
    （**有意跳过**），不记 `no_image` —— 后者从此只表示「该有却没有」。
    默认空 ⇒ 行为与改动前逐字相同（重跑路径就吃默认值：库里没存 `img_path`，
    它**判不出来**，那是「判不出来」而不是「发现异常」）。

    `descriptions_out`（P4b）是调用方提供的**回填字典**：成功的逐图描述按
    `image_idx → 正文` 写进去（空正文不写 —— 与「不写空串进库」同一口径）。
    它不改变返回值 / 计数 / 日志形状：writer 侧要的是「这次富化产生了哪些描述」，
    而 `ModalityStats` 只有计数、没有正文。**只有拿到正文的目标**会写（含 `no_json`
    降级 —— 它仍有正文）；完全没有正文的失败目标不写（写了会让 content.md 把旧占位
    当描述）。

    **本函数不抛 VLM 类异常**：单张失败只计数（D11）。只有
    `enrich_chunks` 自己抛的 `ValidationError`（写回契约 2/6/7 被违反）会冒出去 ——
    那是调用方的代码 bug，必须响亮。
    """
    cfg = settings or get_settings()
    stats = ModalityStats(tokenizer_available=tokenizer_available())

    records = await fetch_chunks_by_doc(
        session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id
    )
    targets = collect_targets(records)
    if not targets:
        return stats

    # 资产段已确认能写 aext 的（没有资产段时是空 dict）
    uploaded: dict[int, str] = getattr(asset_outcome, "uploaded", {}) or {}
    # 作用域来自本次调用的入参（与写回用的是同一组），直接带进 VLM 配置 ——
    # 网关据此记 Token 归属；缺失维度由客户端侧不发头。
    vlm_cfg = _vlm_config(
        cfg,
        tenant_id=tenant_id,
        kb_id=kb_id,
        doc_id=doc_id,
        scene=_VLM_SCENE,
    )
    semaphore = asyncio.Semaphore(max(1, cfg.vlm_concurrency))

    async def _prepare(target: ModalityTarget):
        """返回 `(target, content 或 None, degraded)`。"""
        # **判在 `no_image` 之前**：这一档的字节本来就不存在，「没取到」不是它的
        # 描述；漏了这道前置，每个无位图目标都会先落进 `no_image`，分流就白做了。
        if target.image_idx in bitmapless_ordinals:
            stats.no_bitmap += 1
            return target, None, "no_bitmap"
        raw = images_by_ordinal.get(target.image_idx)
        if not raw:
            # 字节没到手上（`ReenrichImages.skipped_no_aext` / `fetch_failed` 那一类）
            stats.no_image += 1
            return target, None, "no_image"
        dims = read_dimensions(raw)
        if dims is None:
            # 字节到了、解不开（截断 / 半张图 / 根本不是图片）
            stats.undecodable += 1
            return target, None, "undecodable"
        if is_layout_artifact(*dims):
            # 与资产段**同一个判据**，不是各判一遍
            stats.gated += 1
            return target, None, "gated"

        ext = uploaded.get(target.image_idx) or target.aext or "jpg"
        if captions_by_ordinal is not None:
            # **传了映射就以映射为准**：`captions_by_ordinal` 是**稀疏**的
            # （`span.text` 为空的图不产出条目，而图没有 `img_caption` / `img_footnote`
            # 是**常态**）。洞 = **这张图没有图注**，什么都不加。
            # ⚠ **不许**回落占位正文：重跑时占位正文是**上一轮的 VLM 输出**，
            # 拿它当图注喂回去，模型会把旧数值当新读出结果回显。
            caption = captions_by_ordinal.get(target.image_idx) or None
        else:
            # 不传映射 = ingest 路径（富化发生在写入**之前**）：那时占位正文就是切片器
            # 填的 `span.text`（`content = span.text or ""`）—— **就是**真图注，
            # 而洞时的空串什么也不加、无害。
            caption = target.placeholder or None
        async with semaphore:
            for attempt in range(cfg.vlm_max_retries + 1):
                try:
                    text, degraded = await _ask_one(
                        target, raw, ext, caption=caption, config=vlm_cfg
                    )
                    return target, text, degraded
                except AppError as exc:
                    if attempt >= cfg.vlm_max_retries:
                        stats.vlm_failed += 1
                        logger.warning(
                            "modality_vlm_failed",
                            chunk_index=target.chunk_index,
                            image_idx=target.image_idx,
                            error=exc.message,
                        )
                        return target, None, "vlm_failed"
        return target, None, "vlm_failed"  # pragma: no cover —— 循环必返回

    results = await asyncio.gather(
        *(_prepare(t) for t in targets), return_exceptions=False
    )

    updates: list[ChunkContentUpdate] = []
    for target, text, degraded in results:
        patch: dict[str, object] = {}
        if target.image_idx in uploaded:
            patch["aext"] = uploaded[target.image_idx]
        # 降级计数**与「有没有正文可写」无关**：`no_json` 恰恰是**写成功**的那一档
        # （丢了 JSON、保住了自然语言，spec §5.7 降级 2）。把它塞进 `text is None`
        # 分支里，这个计数就永远到不了 1 —— 而它正是「模型给的 JSON 超预算了」
        # 唯一的观测面。
        if degraded == "empty_reply":
            stats.empty_reply += 1
        elif degraded == "no_json":
            stats.no_json += 1
        elif degraded == "abandoned":
            stats.abandoned += 1
        if text is None:
            # **不写 content** ⇒ 保留 P2 的占位值（不是写空串）
            if patch:
                # 正文没拿到、锚点仍要补：不发这条，`aext` 永远补不上
                updates.append(
                    ChunkContentUpdate(chunk_index=target.chunk_index, anchor_patch=patch)
                )
            continue
        # 拿到了可写回的产物（`full`，或丢了 JSON 的 `no_json` 降级）
        stats.vlm_ok += 1
        if descriptions_out is not None and text.strip():
            # P4b：交付段（content.md / content_list）要把 VLM 描述写进 item。
            # 空正文不写 —— 与「不写空串进库」同口径（`text is None` 已在上方
            # `continue`；这里的 strip 只为挡住纯空白）。
            descriptions_out[target.image_idx] = text
        updates.append(
            ChunkContentUpdate(
                chunk_index=target.chunk_index, content=text, anchor_patch=patch
            )
        )

    if updates:
        result = await enrich_chunks(
            session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id, updates=updates
        )
        stats.written = result.updated
        stats.anchor_patches_skipped = result.anchor_patches_skipped

    logger.info(
        "modality_enriched",
        tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id, **vars(stats),
    )
    return stats


@dataclass(frozen=True)
class ReenrichImages:
    """重跑取图的产物 + **两类失败的分别计数**（spec §5.9「各自计数」）。

    `skipped_no_aext` 与 `fetch_failed` **不是一件事**：
    - 前者是**有意跳过**（当初上传没成功、被成本闸筛掉，**或被重建抹掉** —— 见
      `service/rebuild.py::rebuild_chunks` 的 docstring）—— 这一档**连 `get_bytes`
      都不调**；
    - 后者是**真的试过**（存储里没有 / 读抛了）。
    合成一个数就答不出「是链路上游没准备好，还是对象存储那边出事了」。

    `unavailable` 单独一位（D10 装载失败）：它发生时上面两个计数都是 0，而
    「这份文档本来就没有模态目标」也是全零 —— 端点响应里必须分得开。
    """

    images: dict[int, bytes]
    skipped_no_aext: int = 0
    fetch_failed: int = 0
    unavailable: bool = False


async def load_images_from_storage(
    *,
    tenant_id: str,
    kb_id: str,
    doc_id: str,
    targets: Sequence[ModalityTarget],
    storage_loader: AssetStorageLoader = load_asset_storage,
) -> ReenrichImages:
    """重跑富化时从平台对象存储按**锚点**取图（spec §5.9）。

    键推导 = `build_asset_key(tenant, kb, doc, image_idx, aext)` —— 与检索侧
    `search_service._build_references` 推的是**同一个键**，这是「看得见的图」与
    「被检索到的引用」能对上的前提。

    **没有 `aext` 的目标直接跳过**：三种成因 —— 当初上传没成功、被成本闸筛掉，
    或**被重建抹掉**（`/chunks:rebuild` 重生成投影时 `aext` 一并消失：机制与实测见
    `service/rebuild.py::rebuild_chunks` 的 docstring）。
    三种都重跑不了，且**不拿重解析兜底** —— MinerU 的跑间非确定性（§6.2）
    会让重解析换掉整份投影（`chunk_index` 全变），已富化结果连同锚点一起作废。

    只回 `images`（没有 `img_path` 那一项）：重跑路径下扩展名只从 `aext` 来，
    `enrich_modality` 已经会读 `target.aext` —— 内联路径那一项在这里恒空，
    留着它只会让调用方以为它有意义。
    """
    loaded = storage_loader()
    if loaded is None:
        logger.warning(
            "reenrich_storage_unavailable",
            tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id,
        )
        return ReenrichImages(images={}, unavailable=True)
    storage, build_asset_key, _normalize, _content_type = loaded

    images: dict[int, bytes] = {}
    skipped_no_aext = fetch_failed = 0
    for target in targets:
        if not target.aext:
            # 见 docstring：三种成因都重跑不了（上传没成 / 成本闸 / 被重建抹掉 ——
            # 后者见 `service/rebuild.py::rebuild_chunks`）—— 与下面「取不到」分开计数
            skipped_no_aext += 1
            continue
        key = build_asset_key(
            tenant_id, kb_id, doc_id, target.image_idx, target.aext
        )
        try:
            images[target.image_idx] = await storage.get_bytes(key)
        except Exception as exc:  # noqa: BLE001 —— 单张取不到不使整批失败
            fetch_failed += 1
            logger.warning(
                "reenrich_image_missing",
                image_idx=target.image_idx, key=key, error=str(exc),
            )
    logger.info(
        "reenrich_images_loaded",
        tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id,
        wanted=len(targets), loaded=len(images),
        skipped_no_aext=skipped_no_aext, fetch_failed=fetch_failed,
    )
    return ReenrichImages(
        images=images, skipped_no_aext=skipped_no_aext, fetch_failed=fetch_failed
    )
