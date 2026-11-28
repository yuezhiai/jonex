"""后台编排主体（spec §5.1）。

顺序固定：取文件 → 解析 → 提取 → 一次写入投影 → 资产段 → 富化段 →
产物交付（若任务行点名）→ 收尾。交付在 `SUCCEEDED` 之前、富化段之后：
编译侧要等 parse 报成功才提交，而产物要带富化段产出的描述。
**每一步各自一个事务**：解析要几分钟，不能把它圈在一个长事务里（会长期占住
advisory lock 所在的连接，且崩溃时回滚代价大）。

**P3b 那两段必须在写投影那个事务之后**：写回契约 2 要求 `chunk_index` 对应的行
**已存在**（富化只改既有行，不允许新建）。同时它们的失败语义**不同档**：
资产段 / 富化段炸了都不改任务结论（增强不是存档点，D11），
唯独 `enrich_chunks` 抛的 `ValidationError` 是调用方代码 bug、必须响亮。

失败一律落进任务行 —— 容器重启后 KB 仍能从这张表读出确定结论（D7/D12）。
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import select

from jonex_anything.domain.media import decide_media_kind
from jonex_anything.domain.modality.targets import (
    bitmapless_ordinals,
    image_paths_by_ordinal,
)
from jonex_anything.domain.span.extractor import extract_spans
from jonex_anything.domain.span.models import MediaKind
from jonex_anything.infra.fetch import copy_local_to_tempfile, fetch_to_tempfile
from jonex_anything.infra.mineru import ParseResult, parse_file
from jonex_anything.infra.mineru_dual import parse_sheet, plan_sheet_legs
from jonex_anything.infra.settings import get_settings
from jonex_anything.infra.text_parse import (
    decode_text,
    is_text_format,
    parse_text_file,
)
from jonex_anything.kernel.errors import AppError, ExternalServiceError, ValidationError
from jonex_anything.service.artifact_delivery import (
    deliver_content_list,
    deliver_content_md,
)
from jonex_anything.service.assets import upload_image_assets
from jonex_anything.service.audio import build_audio_payload
from jonex_anything.service.ingest import drafts_to_records, ingest_projection
from jonex_anything.service.modality import enrich_modality
from jonex_anything.service.preview import upload_preview_pdf
from jonex_anything.service.quality_report import (
    build_quality_report,
    persist_quality_report,
    upload_parse_markdown,
)
from jonex_anything.service.tasks import (
    TERMINAL_STATUSES,
    advance_task,
    resolve_modality_enrich,
)
from jonex_anything.storage.models import IngestTask

logger = structlog.get_logger(__name__)

FetchFn = Callable[..., Awaitable[Path]]
ParseFn = Callable[..., Awaitable[ParseResult]]
ParseAudioFn = Callable[..., Awaitable[ParseResult]]


async def _real_fetch(url: str, *, max_bytes: int, timeout: float) -> Path:
    return await fetch_to_tempfile(url, max_bytes=max_bytes, timeout=timeout)


async def _real_parse(path: Path, *, preset: str | None, media_kind: MediaKind) -> ParseResult:
    settings = get_settings()
    # 纯文本快路径（spec 2026-10-07 §2.1）：文本无渲染面，**不进 MinerU** ——
    # 对面的类型门（pdf + image + office）对 .txt/.md 恒定
    # `HTTP 400 Unsupported file type`，从前把 `text_parse` 的 `None` 译成
    # 「不下发 profile 照样提交」，等在后面的就是一个必败的解析周期。
    # 判据是**后缀**（`preset` 只进日志）：租户自建解析器的名字不在平台词表里，
    # 但文件还是 .txt。`media_kind` 跟着入参走（与 `parse_file` 同一口径）。
    if is_text_format(path.name):
        content_list = parse_text_file(path)
        logger.info(
            "text_fast_path_used", file_name=path.name, preset=preset,
            items=len(content_list),
        )
        # 快路径也交付 md（解码 + 换行归一后的原文）：平台侧的相似检测与
        # 质量证据都以解析产物 md 为准，不依赖引擎 chunk 投影（其顺序与
        # 可见时机都不可靠）。字节与原文件一致，只是编码已归一为 UTF-8。
        raw = decode_text(path.read_bytes())
        md = raw.replace("\r\n", "\n").replace("\r", "\n").encode()
        return ParseResult(
            content_list=content_list, media_kind=media_kind, md=md,
        )
    # 表格双路分流（spec 2026-10-04 §2.1）：按**后缀**定形两条腿。
    # `None`（非表格 / render_only 回退档）回落 `parse_file` —— 那里有 preset 翻译，
    # 回退档要的正是「与历史逐字节同路」，这里不另造近似路径。
    plan = plan_sheet_legs(
        path.name,
        mode=settings.mineru_sheet_parse_mode,
        fit_xlsx_width=settings.mineru_xlsx_fit_width,
    )
    if plan is None:
        return await parse_file(
            path,
            preset=preset,
            media_kind=media_kind,
            base_url=settings.mineru_base_url,
            timeout=settings.mineru_timeout,
            poll_interval=settings.mineru_poll_interval,
            backend=settings.mineru_backend,
            # Office 先转 PDF 再解析（默认关，spec §5.11 / D8）。它改的是**存量解析口径**，
            # 所以是独立开关、独立提交：开着上线 = 同一份 pptx 的 item 形状整体换一套。
            convert_office=settings.mineru_convert_office,
            # .xlsx 打印设置归一（宽表列切修复；见 infra/office_normalize.py 与 settings 注释）
            fit_xlsx_width=settings.mineru_xlsx_fit_width,
            # 125 的入口鉴权（2026-10-28）
            api_key=settings.mineru_api_key,
        )
    return await parse_sheet(
        path,
        plan=plan,
        media_kind=media_kind,
        base_url=settings.mineru_base_url,
        timeout=settings.mineru_timeout,
        poll_interval=settings.mineru_poll_interval,
        backend=settings.mineru_backend,
        # 125 的入口鉴权（2026-10-28）
        api_key=settings.mineru_api_key,
    )


async def _real_parse_audio(
    path: Path,
    *,
    file_name: str,
    enrich: bool,
    tenant_id: str | None = None,
    kb_id: str | None = None,
    doc_id: str | None = None,
) -> ParseResult:
    """audio 档的解析出口：ASR → 分组 → 摘要 → payload（`service/audio.py`）。

    `enrich` 由调用方**解析后**传入（`run_ingest` 里 `resolve_modality_enrich`
    的结果）—— 本函数不再解一次：两处各解一次就有两个真值（spec §4.8）。

    形状 = `ParseResult` 的 audio 档：`images={}` / `converted_pdf=None`
    （音频没有位图、没有预览 PDF —— 资产/预览段因此天然空转，spec §2.7）。
    """
    payload = await build_audio_payload(
        path,
        file_name=file_name,
        enrich=enrich,
        tenant_id=tenant_id,
        kb_id=kb_id,
        doc_id=doc_id,
    )
    return ParseResult(
        content_list=payload, media_kind="audio", images={}, converted_pdf=None
    )


@dataclass(frozen=True)
class IngestDeps:
    """可注入的出口。生产用默认实现；用例替掉 fetch/parse 就完全不碰网络。

    推送出口已随产物边界收缩一并删除（2026-09-24）：引擎不再有任何出站写。

    `parse_audio` 是 audio 档的**独立出口**（A11）：音频解析 = 网络 + LLM
    （ASR + 摘要链），与 `parse` 的 MinerU 语义不同路。独立出口让既有用例的
    替身零波及（`parse` 签名不动）；`preset` 对音频**不消费**（`audio_transcribe`
    在引擎映射表恒 None，spec §4.8）。
    """

    fetch: FetchFn = _real_fetch
    parse: ParseFn = _real_parse
    parse_audio: ParseAudioFn = _real_parse_audio


def _decide_media_kind(file_name: str | None) -> MediaKind:
    """判 `media_kind`：**MIME 传 `None`、只给任务行上的文件名**。

    两个都是踩过的坑，各有一条用例钉住：

    - **MIME 不许透传**：`decide_media_kind` 的一级判据「MIME 命中但不是音视频前缀」
      会**直接返回 `document`、不再看扩展名**。而对象存储 / HTTP 网关把视频报成
      `application/octet-stream` 极常见 —— 透进来等于把视频判成文档（编排本来也
      拿不到 MIME，这里只是不让后来者「顺手」加）。
    - **文件名取任务行的，不取 `temp_path.name`**：下载落在 `tmpXXXXXXXX.<ext>`，
      原始文件名当场就丢了（`infra/fetch.py`），拿临时名判就是按临时后缀下结论。
    """
    return decide_media_kind(None, file_name)


def _with_descriptions(
    content_list: list,
    img_paths_by_ordinal: Mapping[int, str],
    descriptions: Mapping[int, str],
) -> list:
    """把富化段产出的描述按 `img_path → image_idx` 反查写进 content_list item。

    交付（content_list.json / content.md）要在解析产物上带上 VLM 描述，而富化段
    只回 `image_idx → 正文`（`descriptions_out`）。反查键必须与资产段/富化段
    **同一套序数**（`img_paths_by_ordinal`）—— 自己重算一遍会让描述挂到别的图上，
    而且不会报错（写进另一张图的 item，格式完全合法）。

    **不修改原对象**：`content_list` 已经参与了 `extract_spans` 与投影，交付只是
    它的一个读者；就地写会把 `description` 带进本不该有它的下游。只在真的写入时
    复制 list / item。`description` 已有的**非空值不覆盖**：上游自己的描述优先。
    """
    if not descriptions:
        return content_list
    ordinal_of_path = {path: idx for idx, path in img_paths_by_ordinal.items()}
    annotated: list = []
    for item in content_list:
        if not isinstance(item, dict):
            annotated.append(item)
            continue
        img_path = item.get("img_path")
        idx = ordinal_of_path.get(img_path) if isinstance(img_path, str) else None
        text = descriptions.get(idx) if idx is not None else None
        if text and not item.get("description"):
            with_description = dict(item)
            with_description["description"] = text
            annotated.append(with_description)
        else:
            annotated.append(item)
    return annotated


async def run_ingest(task_id: str, *, deps: IngestDeps, session_factory) -> None:
    """跑完一个摄取任务。**不抛异常** —— 失败落进任务行（调用方是后台任务，抛了没人接）。

    第一件事是**认领**：`select(...).with_for_update()` 的行锁让「检查 + 推进」
    对另一个执行流原子。要守的不变量是**只有赢得 `PENDING → PARSING` 的那一次执行
    才可以写终态** —— 同 `idempotency_key` 的第二次投递（KB 的响应丢了之后重试，
    也就是幂等键存在的全部理由）会走到这里，而被它复用的那一行通常**已经在跑**。
    """
    temp_path: Path | None = None
    try:
        # `get_settings()` 必须留在 `try` **里面**：`Settings` 的 api_key validator 抛的是
        # 裸 `ValueError`（不是 `AppError`），冷缓存下构造失败会**在碰任何行之前**逃出
        # 后台任务 —— 任务永远停在 `PENDING`，日志里只有一条没人接的异常。硬要求是
        # 绝对的：任何失败都要落进任务行。
        settings = get_settings()
        async with session_factory() as session:
            # 后台任务没有租户上下文（见 `get_task_any_tenant` 的 docstring）；
            # 任务行本身是自包含的，后续每一步都从它取作用域
            claim = (
                await session.execute(
                    select(IngestTask)
                    .where(IngestTask.task_id == task_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if claim is None:
                logger.error("ingest_task_missing", task_id=task_id)
                return
            if claim.status in TERMINAL_STATUSES:
                # 重复投递撞上已跑完的任务：定论已经在行里，**不覆盖**。这里不拦的话，
                # 下一步的 `advance_task(to="PARSING")` 会抛 `TerminalTaskError`，而
                # 「记录失败」那一步会**再抛一次**并逃出本函数 —— 后台任务抛异常没人接。
                logger.warning(
                    "ingest_task_already_terminal", task_id=task_id, status=claim.status
                )
                return
            if claim.status != "PENDING":
                # **已经被另一个执行流认领**（`PARSING`/`PROJECTING`）⇒ 直接退出，
                # 不碰它。放它过去就是那条把在跑的任务打死的路：`advance_task(to="PARSING")`
                # 撞「状态回退」抛 `ValidationError` ⇒ 下面 `except AppError` 把它写成
                # `FAILED`（`FAILED` 从任何非终态都可达，合法）⇒ 原跑那一路的下一次推进
                # 撞 `TerminalTaskError`、投影事务回滚 ⇒ 文档 `FAILED` 且没有数据，而
                # `FAILED` 是终态、同 key 重试会立刻返回 —— 没人清得掉。
                logger.warning(
                    "ingest_task_already_claimed", task_id=task_id, status=claim.status
                )
                return
            scope = dict(tenant_id=claim.tenant_id, kb_id=claim.kb_id, doc_id=claim.doc_id)
            file_url, file_name, preset = claim.file_url, claim.file_name, claim.preset
            # 富化开关**从任务行上取**（`None` = 没给过，回落 env 总闸）：
            # 与 file_url / preset 同一处取，后面的富化段才有得判。
            claim_modality_enrich = claim.modality_enrich
            # [jonex] P3b：jonex_wiki 库要的原始解析产物（MinerU content_list + images），
            # 与富化开关同一处取 —— 任务行上的值，`None` = 没指定。
            claim_deliver_raw_artifact = claim.deliver_raw_artifact
            # [jonex] P4b：产物格式（openkb 要 `content_md`）与 local 存储的共享卷
            # 路径。两者都在**第一段事务里**取（行锁内），与上面两个开关同源 ——
            # 后续每一步都只看这份快照，任务行中途被人改写也不影响本次执行。
            claim_artifact_kind = claim.deliver_artifact_kind
            claim_local_path = claim.local_path
            # 行锁一直持有到本事务提交：这中间没有第二个执行流能通过上面那道闸门
            await advance_task(session, task_id=task_id, to="PARSING")

        media_kind = _decide_media_kind(file_name)
        # 富化开关**在 fetch 之前解析一次**（A11）：audio 档的 `parse_audio` 需要
        # 它（摘要链的开关）、富化段也复用同一结果 —— 两处各解一次就有两个真值。
        enrich = resolve_modality_enrich(claim_modality_enrich, settings)
        if claim_local_path:
            # [jonex] P4b：local 对象存储 —— 文件已在共享卷上，**复制**到临时文件
            # 再解析。不能直接用源路径：结尾的 `temp_path.unlink()` 会把共享卷上的
            # 原文件删掉（编译侧和其他消费者还要读它）。越界（不在 `KB_INPUT_DIR`
            # 内）由 `copy_local_to_tempfile` 抛 `ExternalServiceError` ⇒ 任务 FAILED。
            temp_path = copy_local_to_tempfile(claim_local_path)
        else:
            temp_path = await deps.fetch(
                file_url, max_bytes=settings.fetch_max_bytes,
                timeout=settings.fetch_timeout,
            )
        if media_kind == "audio":
            # `file_name or ""`：audio 档只可能由**后缀档**判出（MIME 档在任务行
            # 路径恒 None），file_name 必有值 —— 这层兜底只防类型上的 None。
            # 作用域从任务行快照来（与后续投影/富化同源），音频摘要链据此发
            # `X-Jonex-Tenant-Id/Kb-Id/Doc-Id`。
            parsed = await deps.parse_audio(
                temp_path,
                file_name=file_name or "",
                enrich=enrich,
                tenant_id=scope["tenant_id"],
                kb_id=scope["kb_id"],
                doc_id=scope["doc_id"],
            )
        else:
            parsed = await deps.parse(temp_path, preset=preset, media_kind=media_kind)
        content_list, media_kind = parsed.content_list, parsed.media_kind
        drafts = extract_spans(content_list, media_kind=media_kind)

        async with session_factory() as session:
            await advance_task(session, task_id=task_id, to="PROJECTING")
        async with session_factory() as session:
            result, stats, chunks = await ingest_projection(
                session, **scope, drafts=drafts, media_kind=media_kind
            )
            # 这个事务**只提交切片**（P3b 起）：终态与计数一起留到最后写，见下方
            # `SUCCEEDED`。原因是下面两段都在**另一个连接**上干活（各自开 session），
            # 只看得见已提交的行 —— 写回契约 2 要的就是「`chunk_index` 对应的行已存在」。

        # 🔧 **计数必须落在日志里**（2026-09-27 补，整支评审 I2）。`ChunkStats` **不落库**，
        # 而 spec §4.5 给九项语义计数的**全部理由**是「生产上看到『回落 10000 次』要能
        # 分辨成因」—— 只挂在 `/chunks:rebuild` 的响应上时，**主路径（ingest）上这些计数
        # 没有任何读者**：文档按 ingest 入库，语义档到底为什么没生效，生产上无从观测。
        # 打在这里而不是收尾的 `ingest_succeeded`：此刻投影事务已经提交、计数已经终值
        # （`record_semantic_counters` 在 `ingest_projection` 内部就写完了），而下面
        # 资产 / 富化两段与计数无关（各自另有 `*_stage_done` / `*_stage_crashed`）。
        # `stats` 那部分与 `rebuild.py` 的 `**vars(stats)` 同源（全量字段、同一个快照
        # 形状），另加 `task_id` 便于按任务 grep。
        logger.info("chunk_stats", task_id=task_id, **vars(stats))

        # ── P3b 资产段（spec §5.1 事务2）─────────────────────────────────
        # **必须在投影事务之后**：写回契约 2 要求 `chunk_index` 对应的行已存在。
        #
        # ⚠ **两张映射在 `asset_upload_enabled` 开关之外构造**（2026-09-24 评审订正）。
        # 富化段吃的就是它们，而这件事与「图有没有落对象存储」**无关**：内联路径下图
        # 本来就在内存里（`parsed.images`）。把构造塞进开关的 `if` 里 ⇒
        # `asset_upload_enabled=false` 会**静默关掉整个富化** —— 每个模态目标都落进
        # `stats.no_image`，无报错、无 WARNING、任务照样 `SUCCEEDED`、计数看着也"正常"。
        # 「关掉资产段是想省对象存储」，不是「想关掉富化」（后者有自己的 `modality_enrich`）。
        images_by_ordinal: dict[int, bytes] = {}
        img_paths_by_ordinal: dict[int, str] = {}
        # 上游**明确没给位图**的号（原生态 Office 实测：`chart` item 的 `img_path`
        # 是空串）。记它只为把富化段的 `no_image` 洗干净 —— 那些号以前全落进
        # `no_image`，让运维分不清「该查上游」与「本来就没有」。
        #
        # ⚠ **算在 `if parsed.images` 之外**，与上面两张映射同一条纪律（见上方那段
        # 「开关之外构造」的注释）：它描述的是**产物形状**，与「这次有没有解出图」
        # 无关。放进守卫里，一份「图全无位图、一张都没解出来」的产物会把它整段跳过，
        # 那些号正好重新落回 `no_image` —— 恰是本次要分开的那一档。
        bitmapless = bitmapless_ordinals(drafts, content_list)
        if parsed.images:
            img_paths_by_ordinal = image_paths_by_ordinal(drafts, content_list)
            images_by_ordinal = {
                ordinal: parsed.images[path]
                for ordinal, path in img_paths_by_ordinal.items()
                if path in parsed.images
            }

        # 资产段失败**不阻塞**后续：图已经在上面那两张映射里 ⇒ 富化照跑，
        # 只是 `.aext` 不写、富化将来重跑不了（重跑只能靠锚点取图，没有 `aext` 的目标
        # 一律跳过 —— 见 `service/modality.load_images_from_storage`）。
        asset_outcome = None
        if settings.asset_upload_enabled and parsed.images:
            try:
                asset_outcome = await upload_image_assets(
                    tenant_id=scope["tenant_id"],
                    kb_id=scope["kb_id"],
                    doc_id=scope["doc_id"],
                    images_by_ordinal=images_by_ordinal,
                    img_paths_by_ordinal=img_paths_by_ordinal,
                )
            except Exception:  # noqa: BLE001 —— 资产段是增强，不许带崩 ingest
                logger.exception("asset_stage_crashed")
                asset_outcome = None

        # ── 预览段（双路提案 §5 落地清单 4）─────────────────────────────
        # 渲染腿 zip 里的转换 PDF 落 preview.pdf 键（KB 查看原文读它）。一律认
        # `parsed.converted_pdf`、**不按后缀判**：非表格 office 只要渲染腿跑过
        # （preset=document_parse → office-to-pdf）也会带上 —— 与
        # `preview_upload_enabled`（`JONEX_ANYTHING_PREVIEW_UPLOAD_ENABLED`）
        # 的覆盖同义。
        # 与资产段同档：best-effort，炸了只记日志、不改任务结论（D11）。
        if settings.preview_upload_enabled and parsed.converted_pdf:
            try:
                await upload_preview_pdf(
                    tenant_id=scope["tenant_id"],
                    kb_id=scope["kb_id"],
                    doc_id=scope["doc_id"],
                    pdf_bytes=parsed.converted_pdf,
                )
            except Exception:  # noqa: BLE001 —— 预览是增强，不许带崩 ingest
                logger.exception("preview_stage_crashed")

        # ── 解析质量证据：MinerU 的 md 落对象存储 ──────────────────────
        # 与资产段 / 预览段同档：best-effort，炸了只记日志、不改任务结论（D11）。
        # md **只作证据展示**（人看「MinerU 到底认出了什么」），**不作判定基准** ——
        # 它与 content_list 同源（同一份 middle.json 的两个 make_mode），且是真子集。
        # 计数**留着给下一段**（质量报告的 `md` 段只在这次上传成功时才给键）。
        md_counts = None
        if parsed.md:
            try:
                md_counts = await upload_parse_markdown(
                    tenant_id=scope["tenant_id"], kb_id=scope["kb_id"],
                    doc_id=scope["doc_id"], md_bytes=parsed.md,
                )
            except Exception:  # noqa: BLE001 —— 证据落盘是增强，不许带崩 ingest
                logger.exception("parse_md_stage_crashed")

        # ── 解析质量报告（单元一 DQ-A5，**观测档**：只提示、不拦截）─────────
        # 位置由两处约束的合取定下：① 投影事务**之后** —— 指标要吃 `chunks` 与
        # `stats`（`ingest_projection` 刚交回来的那一份本体），而质检**不改产物**，
        # 放事务外才不会拖长那把 document 锁；② md 上传段**之后** —— 报告里的 `md`
        # 段只在**对象确实落进存储**时才给键（拿不到 `uploaded == 1` 就不给）。
        # 与资产段 / 预览段同档 best-effort：炸了只记日志，**绝不让任务变 FAILED**（D11）。
        # ⚠ `content_list` / `drafts` **同一条链上的原物**：`content_list` 就是喂给
        # `extract_spans` 的那一个对象（**不重新解析、不另取一份** —— 源侧指标的分子
        # 分母必须来自同一批 item）；`records` 由 `drafts_to_records`（唯一的字段清单）
        # 现搬，与投影那次逐字相同。
        try:
            report = build_quality_report(
                tenant_id=scope["tenant_id"], kb_id=scope["kb_id"], doc_id=scope["doc_id"],
                content_list=content_list, drafts=drafts,
                chunks=chunks, records=drafts_to_records(drafts),
                stats=stats, parsed=parsed, media_kind=media_kind,
                md_counts=md_counts,
            )
            await persist_quality_report(session_factory, task_id=task_id, report=report)
        except Exception:  # noqa: BLE001 —— 质检是观测，不许带崩 ingest（D11）
            logger.exception("quality_stage_crashed", task_id=task_id)

        # ── P3b 富化段（spec §5.1 事务3，可跳过）─────────────────────────
        # P4b：`descriptions` 是交付段的输入（`image_idx → VLM 正文`）—— 富化段
        # 只回计数、不回正文，故由这里提供回填字典。不富化 / 富化失败时保持空，
        # 交付产物里就没有 `description` 字段（与 rag 链关富化同形）。
        descriptions: dict[int, str] = {}
        if enrich:
            if not settings.vlm_base_url.strip() or not settings.vlm_model.strip():
                # 明确失败，不静默跳过：任务行上要能区分「配错了」与「有意不富化」
                raise ExternalServiceError(
                    "VLM 未配置（JONEX_ANYTHING_VLM_BASE_URL / JONEX_ANYTHING_VLM_MODEL 为空）"
                )
            try:
                async with session_factory() as session:
                    modality_stats = await enrich_modality(
                        session,
                        tenant_id=scope["tenant_id"],
                        kb_id=scope["kb_id"],
                        doc_id=scope["doc_id"],
                        images_by_ordinal=images_by_ordinal,
                        img_paths_by_ordinal=img_paths_by_ordinal,
                        settings=settings,
                        asset_outcome=asset_outcome,
                        bitmapless_ordinals=bitmapless,
                        descriptions_out=descriptions,
                    )
                logger.info("modality_stage_done", task_id=task_id, **vars(modality_stats))
            except ValidationError:
                raise            # 调用方 bug，必须响亮（spec §7）
            except Exception:    # noqa: BLE001 —— 富化是增强，任务仍 SUCCEEDED（D11）
                logger.exception("modality_stage_crashed", task_id=task_id)

        # ── P3b/P4b 解析产物交付（必须在 SUCCEEDED 之前）─────────────────
        # 位置契约：任务中心的 compile 步是在 parse 步报成功后才会提交的 —— 落在
        # SUCCEEDED 之后就永远看不到产物。P4b 起从「投影之前」**后移到富化段之后**：
        # openkb 的 content.md / wiki 的 content_list.json 都要带上 VLM 描述，而描述
        # 是富化段的产出。
        # **写盘失败必须抛出**（⇒ 任务 FAILED）：吞掉的话编译侧会因为「产物不存在」
        # 静默跳过/退化，表现为文档永远编译不出来且没有任何报错。
        # 有效格式：`artifact_kind`（P4b）优先；旧调用方只开 `deliver_raw_artifact`
        # ⇒ 按 `content_list` 处理（P3b 语义刻意保持不变）。
        kind = claim_artifact_kind or (
            "content_list" if claim_deliver_raw_artifact else None
        )
        if kind and isinstance(content_list, list) and content_list:
            annotated = _with_descriptions(
                content_list, img_paths_by_ordinal, descriptions
            )
            # 路径口径与 KB 侧逐字一致（`jonex_wiki_service` / `openkb_service`）：
            # `{KB_INPUT_DIR}/parsed/{doc_id}/`，读的是 `os.environ`（无引擎前缀）。
            inputs_root = os.getenv("KB_INPUT_DIR", "/app/inputs")
            if kind == "content_md":
                deliver_content_md(
                    annotated,
                    document_id=scope["doc_id"],
                    inputs_root=inputs_root,
                    images_by_path=parsed.images,
                )
            else:
                deliver_content_list(
                    annotated,
                    document_id=scope["doc_id"],
                    inputs_root=inputs_root,
                    images_by_path=parsed.images,
                )

        # 两段都过完才判成功（spec §5.1 的流程：`SUCCEEDED` 在事务2/3 **之后**）。
        # 顺序反过来（把 `SUCCEEDED` 写在投影那个事务里）看着更「安全」，实际会让上面
        # 那条「契约违例要判失败」的出口**失效**：终态不可改写，`_mark_failed` 只能把
        # 原因记进日志。计数与终态一起写。
        async with session_factory() as session:
            await advance_task(
                session, task_id=task_id,
                to="SUCCEEDED",
                span_count=result.span_count, chunk_count=result.chunk_count,
            )

        logger.info("ingest_succeeded", task_id=task_id, **scope,
                    spans=result.span_count, chunks=result.chunk_count)
    except AppError as exc:
        await _mark_failed(task_id, session_factory, exc)
    except Exception as exc:                       # noqa: BLE001 —— 后台任务不能抛
        await _mark_failed(
            task_id, session_factory,
            AppError(f"摄取未预期失败：{exc}"),
        )
        logger.exception("ingest_unexpected_error", task_id=task_id)
    finally:
        if temp_path is not None:
            # **删临时文件绝不逃出本函数**：`unlink` 抛的不止 `FileNotFoundError`
            # （那一个已被 `missing_ok=True` 吸收）—— 只读 / 写满的 tmpfs、句柄未释放
            # 都会给 `PermissionError`/`OSError`。而这里是 `finally` 的最后一步：
            # 真抛了，不但逃出后台任务，还会**顶掉正在传播的那个原异常** ——
            # `CancelledError`（`TaskRunner.stop()` 取消在跑任务）就常从这里经过，
            # 一条清理失败能把 shutdown 的正常收敛搅成「抛在取消路径上的另一个异常」。
            try:
                temp_path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("temp_file_not_removed", task_id=task_id,
                               path=str(temp_path), error=str(exc))


async def _mark_failed(task_id: str, session_factory, exc: AppError) -> None:
    """把失败落进任务行。**这一步同样不许抛**。

    它是从 `run_ingest` 的 `except` 分支里被调到的 —— 再抛就没人接了，而「写不进去」
    的原因恰恰都是**不该让编排再抛**的那些：任务已是终态（`TerminalTaskError`，
    定论已在行里）、库此刻不可用、错误码超列宽。留一条 WARNING 即可，
    行里的结论要么已经写上了，要么由 KB 的超时巡检兜底（D12）。
    """
    try:
        async with session_factory() as session:
            await advance_task(
                session, task_id=task_id, to="FAILED",
                error_code=exc.code, error_message=exc.message[:2000],
            )
    except AppError as record_exc:
        logger.warning(
            "ingest_failure_not_recorded", task_id=task_id,
            error=str(record_exc), original_error=exc.message,
        )
    except Exception:                              # noqa: BLE001 —— 同上，不许逃出后台任务
        logger.exception("ingest_failure_record_crashed", task_id=task_id)
    else:
        logger.info("ingest_failed", task_id=task_id, error_code=exc.code,
                    error_message=exc.message)


class TaskRunner:
    """容器内的后台任务运行器。**故意做得很薄**：P4 才有队列、优先级与恢复。"""

    def __init__(self, *, max_concurrency: int) -> None:
        self._max_concurrency = max_concurrency
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._tasks: set[asyncio.Task] = set()

    async def start(self) -> None:
        """起点。P3a 没有要预热的资源（任务直接 `create_task` 出去），
        与 `stop()` 成对留着 —— P4 换真队列时，worker 的启动挂在这里。"""
        logger.info("task_runner_started", max_concurrency=self._max_concurrency)

    def submit(self, coro: Awaitable[Any]) -> None:
        """把一个协程丢进后台跑（超过并发上限的排队等信号量）。"""

        async def _run() -> None:
            async with self._semaphore:
                await coro

        task = asyncio.create_task(_run())
        self._tasks.add(task)
        # 完成即从集合里摘掉：`stop()` 只该去取消**还在跑**的，而已完成的任务
        # 留在集合里会让每次 stop 都多 gather 一遍（且 gather 已完成任务会
        # 原样抛出它的异常 —— 后台任务的异常不该在 shutdown 路径上炸出来）
        task.add_done_callback(self._tasks.discard)

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        logger.info("task_runner_stopped")
