"""解析质量报告（单元一 · 批次 A+B「能测」）—— 本单元的新家。

三件事，与 `assets.py` / `preview.py` 平级：

1. **md 落盘**（DQ-A1b）：`upload_parse_markdown`。
2. **报告组装**（DQ-A4/A5）：`build_quality_report` —— **纯计算**（无 DB、无网络；
   唯一的越界点是 md 键要走一次平台的 best-effort 装载点，见下），两条路径
   （ingest / rebuild）共用同一份组装代码（Task 7 的边界：构造只有一份）。
3. **写回**（DQ-A5）：`persist_quality_report` —— 只在 **ingest** 路径调用；
   `rebuild_chunks` 是管理端点、**没有任务行**，它只把报告放进返回值（不落库）。

**证据 md 的约束**：MinerU 的 md 只作**证据展示**（人看「MinerU 到底认出了什么」），
**不作判定基准** —— 它与 content_list 同源（同一份 middle.json 的两个 make_mode），
且是真子集。对象键由平台侧 `build_parse_md_key` 构造
（`{COS_KEY_PREFIX:-jonex}/kb/{t}/{kb}/{doc}/parse.md`，与 `preview.pdf` 同前缀同层级），
键名/键位必须与将来的读方逐字一致。

`jonex_core` 导入走**函数内 best-effort**（与 `service/assets.py` / `service/preview.py`
同一条 D10 纪律）：模块级 import 会让独立 compose / 裸跑在 import 期就炸。语义也与
资产段 / 预览段同档：**增强**，单次失败只记日志、不改任务结论（编排层另有 try/except 兜底）。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass

import structlog
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from jonex_anything.domain.chunk.chunker import chunk_stats_dict
from jonex_anything.domain.chunk.models import ChunkStats
from jonex_anything.domain.quality.metrics import (
    TRUTH_TEXT_LEVEL,
    body_coverage,
    content_coverage,
    heading_retention,
    length_distribution,
    output_char_ratio,
    sentence_cut_rate,
    topic_mix_rate,
    traceability_rate,
)
from jonex_anything.domain.quality.models import Metric, QualityReport
from jonex_anything.domain.quality.source_metrics import source_metrics
from jonex_anything.domain.quality.thresholds import judge
from jonex_anything.domain.quality.views import (
    chunk_views,
    corpus_items,
    source_lengths,
    text_views,
)
from jonex_anything.domain.span.models import MediaKind, SpanDraft, SpanRecord
from jonex_anything.infra.mineru import ParseResult
from jonex_anything.storage.models import IngestTask
from jonex_anything.storage.repository import ChunkInput

logger = structlog.get_logger(__name__)

# 装载点：返回 `(storage, build_parse_md_key)` 或 `None`（平台不可用）。
# 公开名 —— 它是 `upload_parse_markdown` 的注入点，测试与编排层一起用。
ParseMdStorageLoader = Callable[[], "tuple | None"]


def load_parse_md_storage():
    """**best-effort** 取平台对象存储与 md 键构造器（D10）。**不用模块级 import**（同 preview.py）。

    `None` = 任一步不可用（调用方整体跳过）。
    """
    try:
        from jonex_core.common.object_storage import (  # noqa: PLC0415
            build_parse_md_key,
            get_object_storage,
        )

        return get_object_storage(), build_parse_md_key
    except Exception as exc:  # noqa: BLE001 —— best-effort
        logger.warning("parse_md_storage_unavailable", error=str(exc))
        return None


@dataclass
class ParseMdCounts:
    uploaded: int = 0
    failed: int = 0
    unavailable: bool = False


async def upload_parse_markdown(
    *, tenant_id: str, kb_id: str, doc_id: str, md_bytes: bytes | None,
    storage_loader: ParseMdStorageLoader = load_parse_md_storage,
) -> ParseMdCounts:
    """把 MinerU 的 md 落到对象存储（**best-effort：任何失败都不抛**）。

    `md_bytes` 为 None = 这份产物没有 md，是**正常态**（同 preview.py 的
    `if not pdf_bytes: return PreviewCounts()`），不是错误 —— 提前收工、
    **不碰装载点**：不该被装载失败盖成「平台不可用」。
    """
    if not md_bytes:
        return ParseMdCounts()
    # 装载点也在 try 内：自定义 loader 抛错（不是返回 None）同样收口成 failed ——
    # docstring 的「任何失败都不抛」要成真，直连调用方的契约才是真诚的。
    try:
        loaded = storage_loader()
        if loaded is None:
            return ParseMdCounts(unavailable=True)
        storage, build_parse_md_key = loaded
        key = build_parse_md_key(tenant_id, kb_id, doc_id)
        await storage.put_bytes(key, md_bytes, content_type="text/markdown")
    except Exception as exc:  # noqa: BLE001 —— 单次失败不使 ingest 失败
        logger.warning("parse_md_upload_failed", tenant_id=tenant_id, kb_id=kb_id,
                       doc_id=doc_id, error=str(exc))
        return ParseMdCounts(failed=1)
    logger.info("parse_md_uploaded", tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id,
                bytes=len(md_bytes))
    return ParseMdCounts(uploaded=1)


# ── DQ-A4/A5：报告组装 + 写回（单元一「能测」的落点）───────────────────────────
#
# **拆成两个函数是刻意的**（2026-10-14 控制器裁定）：`build_quality_report` 是纯计算、
# 两条路径共用；`persist_quality_report` 只管写回、只有 ingest 路径调它。
# `rebuild_chunks` 是 `/chunks:rebuild` 的管理端点、**全链没有任务行** ⇒ 它只需要
# 前半截（报告进 `RebuildResult` 的返回值，不落库）。
# **不采纳**「`session=None` 当模式开关」：用参数缺席切换行为，弱于「调另一个函数」
# （调用方手滑传 `None` 不报错），且写回那套纪律会失去唯一的家。

#: `stage` 的取值：**对齐平台既有 `step_code`**（`_NODE_BY_STEP` 的 `parse`），
#: 不是新造枚举（spec §5.4）。本期只有这一个阶段。
_STAGE_PARSE = "parse"

#: 报告里 md 摘要的**字符**上限。md 全文可能达 MB 级（百页 PDF）⇒ 不进 JSONB
#: （spec §5.3），只留「够人认出这是哪份产物」的一小段。
_MD_DIGEST_CHARS = 500

#: 先按上限的 4 倍字节解码（UTF-8 单字符最多 4 字节）再按字符裁 —— 避免把一个
#: 多字节序列拦腰截断（截断处那半个序列由 `errors="ignore"` 丢掉）。
_MD_DIGEST_DECODE_BYTES = _MD_DIGEST_CHARS * 4

#: 写回用的 session 工厂（生产 = `infra.db.session_scope`，用例里是替身）。
#: 形状与 `run_ingest(session_factory=…)` 同一个口头契约：调用一次得一个异步上下文
#: 管理器，**退出时提交**（写口自己不 commit —— 与 `replace_projection` 同约定）。
SessionFactory = Callable[[], "AbstractAsyncContextManager[AsyncSession]"]


def _md_digest(md_bytes: bytes) -> str:
    """md 摘要：前 `_MD_DIGEST_CHARS` 个**字符**。

    ⚠ 不用 `errors="replace"`：截断处补出来的正是 U+FFFD —— 而 U+FFFD 是本仓
    `mojibake_rate` 在量的东西，不该由我们自己往报告里塞。
    """
    text = md_bytes[:_MD_DIGEST_DECODE_BYTES].decode("utf-8", errors="ignore")
    return text[:_MD_DIGEST_CHARS]


def _md_evidence(
    parsed: ParseResult | None,
    md_counts: ParseMdCounts | None,
    *,
    tenant_id: str,
    kb_id: str,
    doc_id: str,
) -> dict[str, object] | None:
    """报告里的 `md` 段：**只在对象确实在存储里**时才给键。

    判据是**上传段的返回**（`counts.uploaded == 1`），不是「有没有 md 字节」：
    报告声称一个取不到的键，前端拿它去取就是 404，而报告却写着它存在 —— 同一类
    静默失败。故 `failed` / `unavailable` / 压根没跑那次上传（`md_counts is None`）
    一律 `None`（= 没有可展示的证据，不是错误）。

    键**现算**（`load_parse_md_storage()` 的第二元，与上传段同一个构造器）：模块头
    把「键名/键位必须与将来的读方逐字一致」写死，而它是纯函数 ⇒ 重算安全。
    装载点拿不到（平台不可用）⇒ `None`：宁可没有证据，也不给一个取不到的键。
    """
    if parsed is None or not parsed.md or md_counts is None or md_counts.uploaded != 1:
        return None
    loaded = load_parse_md_storage()
    if loaded is None:
        return None
    _, build_parse_md_key = loaded
    return {
        "key": build_parse_md_key(tenant_id, kb_id, doc_id),
        "digest": _md_digest(parsed.md),
    }


def _as_metric(raw: dict) -> Metric:
    """指标函数的原始形状（`_metric()` 的产出）→ `Metric`。**逐字同构的逆变换。**

    `Metric.to_dict()` 与 `_metric()` 的输出是同一份形状（`{value, checked, total,
    **extra}`、扁平），故这里是纯拆装：`extra` = 除前三键以外的全部键 —— 不挑不选，
    函数报什么就带什么（`n_ok` / `mismatch_examples` / `truth` … 一个都不丢）。
    """
    return Metric(
        value=raw["value"], checked=raw["checked"], total=raw["total"],
        extra={k: v for k, v in raw.items() if k not in ("value", "checked", "total")},
    )


def _length_metric(raw: dict) -> Metric:
    """② 长度分布 —— 8 个切块侧指标里**唯一不经 `_metric()`** 的那个（返回裸 dict）。

    裸 dict 连 `value` / `checked` / `total` 都没有，故必须手工定标（裁定：
    **每个维度的 `value` 承载头号标量**，`None` 只表示「没测」）：

    - `value = oversize_ratio`（该维度里唯一**有方向性**的量：超限切片占比，越大越坏）;
    - `checked = total = n_tokens`（那个标量的样本量 —— 不是 `n_chunks`：
      两条分布里只有 token 那条谈得上「超限」）；
    - 分布统计量（`chars_p50/p95/max`、`tokens_p50/p95/max`）与 `n_chunks`、
      `tokenizer_available` 进 `extra`。

    tokenizer 不可用 ⇒ `n_tokens == 0` ⇒ `value is None` —— 那是**真·没测**
    （没有 token 就没有「超限」可言），与契约一致，不是占位。
    """
    return Metric(
        value=raw["oversize_ratio"], checked=raw["n_tokens"], total=raw["n_tokens"],
        extra={
            "n_chunks": raw["n_chunks"],
            "chars_p50": raw["chars_p50"], "chars_p95": raw["chars_p95"],
            "chars_max": raw["chars_max"],
            "tokens_p50": raw["tokens_p50"], "tokens_p95": raw["tokens_p95"],
            "tokens_max": raw["tokens_max"],
            "tokenizer_available": raw["tokenizer_available"],
        },
    )


def build_quality_report(
    *,
    tenant_id: str,
    kb_id: str,
    doc_id: str,
    chunks: Sequence[ChunkInput],
    records: Sequence[SpanRecord],
    stats: ChunkStats,
    content_list: list[dict] | None = None,
    drafts: Sequence[SpanDraft] | None = None,
    parsed: ParseResult | None = None,
    media_kind: MediaKind = "document",
    md_counts: ParseMdCounts | None = None,
) -> QualityReport:
    """组装一份解析质量报告。**纯计算**（无 DB、无网络、不落库），两条路径共用。

    输入分两组，各自**同给同不给**：

    - **投影侧**（两条路径都有）：`chunks` / `records` / `stats` —— 切片器与提取器的
      产物。`records` 只用来构 `reading_order → span_type` 映射（`chunk_views` 的口径）。
      ⚠ 两个视角不可互换：`views` 要 `records`（`SpanRecord`）、源侧要 `drafts`
      （`SpanDraft`）—— 字段由 `service/ingest.drafts_to_records` 那一处清单搬运。
    - **源侧**（只有 ingest 有）：`content_list` / `drafts` / `parsed`。**全给或全不给** ——
      给一半不是「部分可用」，是调用方 bug：静默按「源侧拿不到输入」出报告
      （`source=None`）会让调用方以为源侧测过了。rebuild 路径从 DB 读 `SpanRecord`，
      没有 `content_list` / `middle_json` ⇒ 三个都缺 ⇒ `source=None`
      （**结构性不可用**，≠「跑过零」的 `{}`）。

    切块侧 8 条里，**5 条要源侧输入**，rebuild 上因此**键缺失**（= 不适用，
    `source_metrics` 立的四态家法），不是漏做：

    | 缺的维度 | 缺的是哪种输入 |
    |---|---|
    | `heading_retention` | `CorpusItem`（来自 `content_list`，**不许从 `SpanRecord` 造**） |
    | `topic_mix_rate` | 同上 |
    | `traceability_rate` | 同上（还要 items 的 `text` 做逐条对照） |
    | `content_coverage` | `source_lengths`（来自 `CorpusItem.is_text_path`） |
    | `output_char_ratio` | 同上 |

    三档判定（`verdict` / `reasons` / `attribution`）由 `domain.quality.thresholds.judge`
    在指标算完后跑出（Task 10 标定；阈值与逐维理由都在那个模块里）：
    `"ok"` = **已标定判据评过且全未命中**（不是「全维度通过」），`"bad"` = 命中，
    `None` = **一条判据都不适用**（今天只有 rebuild：源侧输入结构性拿不到）。⚠️ 两处
    `attribution="unknown"` 的**来路不同**，别合并：ingest 是「没有命中 ⇒ 没有要归的
    因」（枚举里没有中立档）、rebuild 是「源侧输入拿不到 ⇒ 判据全评不了」（结构性）。
    载荷另带 `calibrated_rules`（本次**真的评过**的判据名）：`"ok"` 只说「评过的那几条
    没命中」、说不出评过几条，消费侧靠它渲染「ok（已标定 N 条判据未见命中）」——
    三者的字段级语义分工见 `QualityReport` 的 docstring。
    """
    # 源侧三件套**同给同不给**（见 docstring）：给一半会静默降级成「源侧不可用」，
    # 与调用方的预期不符，且下游（报告消费者）读不出这是调用方 bug。
    missing = sorted(
        name
        for name, value in
        (("content_list", content_list), ("drafts", drafts), ("parsed", parsed))
        if value is None
    )
    if missing and len(missing) != 3:
        raise ValueError(
            f"源侧输入要么同给、要么同不给（缺：{missing}）—— 给一半会静默按"
            "「源侧拿不到输入」出报告（source=None），没人会在下游发现"
        )
    has_source = not missing

    views = chunk_views(chunks, records)
    # 包头的三列（③④⑤）与两条源侧相对指标都要 `CorpusItem`（原始 `content_list`，
    # **不许从 `SpanRecord` 造** —— 两口径的 `text_level` 不一样，见 views.docstring）。
    items = corpus_items(content_list) if has_source else None

    chunking: dict[str, Metric] = {
        # ① / ② / ⑤ 的正文覆盖率：纯 chunks 输入 ⇒ 两条路径都产（rebuild 的 3 条）。
        "sentence_cut_rate": _as_metric(sentence_cut_rate(views)),
        "length_distribution": _length_metric(length_distribution(views)),
        # ⑤ 的正文覆盖率是**独立维度**。⚠️ `traceability_rate` 的 `extra` 里另**自带**
        # 一份同名明细（那是该函数在 evals 侧的既定形状，组装处不改写函数输出）——
        # 两处同源、同值，不是两份度量。
        "body_coverage": _as_metric(body_coverage(views)),
    }
    if items is not None:
        # ③④ 的 `truth` **显式传** `text_level`（MinerU 的独立标注列）：它是本期真值档，
        # 另一列 `regex_rule` 只是旧规则对照（默认值恰好也是它，但本仓调用点一律显式传）。
        chunking["heading_retention"] = _as_metric(
            heading_retention(views, items, truth=TRUTH_TEXT_LEVEL)
        )
        chunking["topic_mix_rate"] = _as_metric(
            topic_mix_rate(views, items, truth=TRUTH_TEXT_LEVEL)
        )
        chunking["traceability_rate"] = _as_metric(traceability_rate(views, items))

    source: dict[str, Metric] | None = None
    if has_source:
        assert drafts is not None and parsed is not None    # 上面那道闸已保证
        # 页数分母只来自 `middle_json["pdf_info"]`（拿不到 ⇒ 三条页类维度报「没测」，
        # **不回落** `max(page_idx)+1`）；av/audio 档 `media_kind != "document"` ⇒
        # 三条页类维度**键缺失**（不适用）。
        source = source_metrics(
            drafts, middle_json=parsed.middle_json, media_kind=media_kind
        )

    if items is not None:
        lengths = source_lengths(items)
        cc = content_coverage(views, source_lengths=lengths)
        # 🔴 硬闸（与 `evals/run.py:275` 是同一件事，但**在线侧的判据在 2026-10-15
        # 评审时第二次收窄**）：防的是「`chunk_views` 哪天不产 `source_refs`」——
        # 那个字段有默认值 `()`，不产它**不报错**，`content_coverage` 会返回
        # `checked == 0` 且 `value` 落在**告警端**（0.0 = 「源在、一个字都没被覆盖」
        # 那一档），报告读起来正好是反的。唯一破绽是 `checked`，故把它变成响亮失败。
        #
        # 判据 = **有文本路径 chunk ⇒ `checked` 必须 > 0**；放行条件 = *没有*文本路径
        # chunk（`text_views(views) == []`，判据对它无从谈起）。两条实测依据
        # （2026-10-15，Task 10 标定的真机样本）：
        #
        #   ① **放行侧不回归**：真机 3/3 份表格档（`硬体服务器部署信息.xlsx` /
        #      `TCE…xlsx` / `TCE…xls`）的 `kinds` 全 `table`、`text_views == 0`（文本项
        #      全是尾随标题，`pack_text_spans` 按设计一条都不产）⇒ 判据**不表态**、
        #      照样出报告；它们的 `source_chars` 是 17/128/128 而 `checked == 0`，
        #      那是**设计形态**不是故障（表格 chunk 按网格重渲染、没有源坐标）。
        #   ② **为什么不是 `any(c.source_refs for c in views)`**（评审实测的漏网形状）：
        #      那是**严格更弱**的判据 —— `source_refs` 元组非空就放行，而**端点可以
        #      全是 `None`**：`SpanRef.source_start/source_end` 默认就是 `None`、全仓
        #      **没有任何校验点**（`storage/repository.py` 的 `SpanRef` 逐字写着「靠
        #      生产者约定」——只在文本打包器一处成对产出），对齐用例的源坐标定义域
        #      检查又**显式排除端点全 `None`**（`tests/test_quality_alignment.py`）。
        #      实测形状「文本路径源 `source_chars=4`、chunk 带 `source_refs` 但端点全
        #      `None`」在那一版下**放行** ⇒ 报告出 `content_coverage value=0.0 /
        #      checked=0` 且 `verdict="ok"`；原闸（`source_chars > 0 ⇒ checked > 0`）
        #      在同一输入上**必抛**。⇒ 端点全 `None` 与空元组**同罪**（都进不了
        #      `checked`），判据必须锚在 `checked` 上，不能锚在「引用存不存在」上。
        #
        # ⚠️ 计划要求的「**照抄**离线台的断言」在在线语境下做不到：在线/离线两道闸
        # 从此**不同义**。离线 4 份语料全是文本型好文档（无表格档/空文档），
        # `evals/run.py:275` 保持无条件的 `checked > 0` **是对的**（它只跑自己的语料）；
        # 代价是离线语料哪天加一份表格档或空文档，`run.py` 会当场抛（潜在坑，留档）。
        assert not text_views(views) or cc["checked"] > 0, (
            "有文本路径 chunk 却一条能进 `checked` 的 source_refs 都没有：没接上"
            "（见 domain.quality.views.chunk_views 的 source_refs —— 端点全为 None "
            "与空元组同罪）—— 数字会反向（0.0 落在告警端），别信它。"
        )
        chunking["content_coverage"] = _as_metric(cc)
        # 分子分母**同范围**（`output_char_ratio` 的调用契约）：`chunks` 先滤到
        # `kind == "text"`，`source_lengths` 只放 `is_text_path` —— 两边的洗法都来自
        # `views`（全仓唯一一份），喂错会**静默虚高约 83%**。
        chunking["output_char_ratio"] = _as_metric(
            output_char_ratio(text_views(views), source_lengths=lengths)
        )

    # 三档判定（Task 10 标定）：**在指标都算完之后**跑，判据只读上面这两坨
    # （`source` / `chunking`）—— 判定不改任何指标，也不碰 IO。
    judgment = judge(source=source, chunking=chunking)

    return QualityReport(
        stage=_STAGE_PARSE,
        verdict=judgment.verdict,
        reasons=judgment.reasons,
        calibrated_rules=judgment.calibrated_rules,
        source=source,
        chunking=chunking,
        chunk_stats=chunk_stats_dict(stats),      # ChunkStats 白拿（全量字段）
        attribution=judgment.attribution,
        # **契约不是展示文本**：`stage="parse"` 声明的动作集（spec §5.4），UI 据此渲染
        # 按钮 —— 与「这份文档该不该修」无关，好文档也给 `("reparse",)`。
        suggested_actions=("reparse",),
        md=_md_evidence(parsed, md_counts, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id),
    )


async def persist_quality_report(
    session_factory: SessionFactory, *, task_id: str, report: QualityReport
) -> None:
    """把报告写进任务行（`ingest_tasks.quality_report`）。**best-effort：任何失败都不抛。**

    **自己的 session**：编排层传进来的是 `session_factory`（生产 = `infra.db.session_scope`），
    本函数自己开一条 —— 质检**不在投影事务里**（写回不该拖长那把 document 锁），
    与资产段 / 预览段同档：炸了只记日志、**绝不让任务变 FAILED**（D11）。
    提交由 session 作用域负责（写口自己不 commit，同 `replace_projection` 的约定）。

    ⚠ 只被 **ingest** 路径调用：`rebuild_chunks` 没有任务行，它把报告放返回值里
    （报告挂到「并非产出它的任务行」上是语义上的谎）。
    """
    try:
        async with session_factory() as session:
            await session.execute(
                update(IngestTask)
                .where(IngestTask.task_id == task_id)
                .values(quality_report=report.to_dict())
            )
    except Exception as exc:  # noqa: BLE001 —— 质检是观测，不许带崩 ingest（D11）
        logger.warning("quality_report_persist_failed", task_id=task_id, error=str(exc))
