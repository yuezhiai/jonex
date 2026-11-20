"""切片总装（spec §5.1）：三条路径合流 → 按阅读顺序发号 → `ChunkInput[]`。

- **文本路径**：`text` / `page_footnote` → 句子化 → 边界 → 打包
- **表格路径**：`table` → 网格化 → 行组切分
- **契约路径**：其余全部（`image` / `chart` / `code` / `list` / `equation` / `av` 三类…）
  经 `should_emit_chunk` **放行后** → 1 item = 1 chunk 的**占位行**，内容归 P3（D4 / D14）；
  被守卫挡下的（版式四类 / 空内容且无富化路径）**不进 chunk 流**，
  只记 `stats.chunk_emit_skipped_by_type`（spec 2026-09-28 产块守卫）

**发号在 P2 定稿**（D14）：P3 只原地改 `content`，不增删、不重排 ——
否则「从 0 连续 + 阅读顺序」这条不变量会变成两个阶段各维护一遍。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict

from jonex_anything.domain.chunk.boundaries import BoundaryProvider
from jonex_anything.domain.chunk.file_source import build_file_source
from jonex_anything.domain.chunk.models import ChunkDraft, ChunkStats
from jonex_anything.domain.span.models import SpanRecord
from jonex_anything.domain.chunk.table_packer import pack_table_spans
from jonex_anything.domain.chunk.text_packer import (
    DEFAULT_BUDGET,
    DEFAULT_MAX_TOKENS,
    TEXT_PATH_TYPES,
    pack_text_spans,
)
from jonex_anything.domain.chunk.tokenizer import tokenizer_available
from jonex_anything.storage.repository import ChunkInput, SpanRef

PLACEHOLDER_CTYPE_FALLBACK = "text"


def build_chunks(
    spans: Sequence[SpanRecord],
    *,
    tenant_id: str,
    kb_id: str,
    doc_id: str,
    media_kind: str = "document",
    budget: int = DEFAULT_BUDGET,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    provider: BoundaryProvider | None = None,
) -> tuple[list[ChunkInput], ChunkStats]:
    """把一批 span 切成 chunk。**纯函数**（无 IO / 无 DB / 无网络）。

    `provider` 由调用方在**前置步**里算好（乙阶段 T5）：语义档要走网络，
    而这里必须无 IO —— 故只接**结果**，不接 scorer（补白 B1）。
    `None` ⇒ `pack_text_spans` 取默认 `StructuralProvider()`（乙阶段之前的原行为）。
    """
    stats = ChunkStats()
    stats.tokenizer_available = tokenizer_available()

    drafts: list[ChunkDraft] = []
    drafts.extend(
        pack_text_spans(
            spans, stats=stats, budget=budget, max_tokens=max_tokens,
            provider=provider,
        )
    )
    drafts.extend(
        pack_table_spans(spans, doc_id=doc_id, stats=stats, budget=budget)
    )
    drafts.extend(_contract_drafts(spans, stats))

    # 阅读顺序定稿：order_key = (首个 unit 所在 span 的 reading_order, 包内子序号)
    drafts.sort(key=lambda d: d.order_key)

    out: list[ChunkInput] = []
    for index, draft in enumerate(drafts):
        # A13 / I2：字符口径超限观测 —— 在**发号出口**统一统计，兜全部路径
        # （合法超限来源与读法见 `ChunkStats.oversize_chars_chunks`）。
        if len(draft.content) > budget:
            stats.oversize_chars_chunks += 1
        file_source, degraded = build_file_source(
            tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id,
            chunk_index=index, **draft.fs_anchors,
        )
        if degraded:
            stats.file_source_degraded += 1
        out.append(
            ChunkInput(
                chunk_index=index,
                content=draft.content,
                file_source=file_source,
                spans=list(draft.spans),
            )
        )
    return out, stats


IMAGE_ASSET_CTYPES: frozenset[str] = frozenset({"image", "chart"})

# 版式类：`header` / `footer` / `page_number` / `aside_text`（**与 spec D7 的
# 「版式类」逐字对齐**，两处都写「逐字对齐」就是提醒将来同步）。
# **它们不进 chunk 流**（spec 2026-09-28 产块守卫 D1）：这四类没有富化路径
# （P3 的**富化闸门**是 `modality.targets.MODALITY_CTYPES`，用在 `targets.py:213`；
# `IMAGE_ASSET_CTYPES` 管的是**寻址**（锚点带不带 `image_idx`）—— 两者今天同集、
# 语义不同，`targets.py:38-41` 有专门警告。规则 ② **借用**后者做判据
# （`domain.chunk` 不依赖 `domain.modality`；而且 `modality.targets`
# **反向 import 了本模块** —— `targets.py:21-24` 取 `IMAGE_ASSET_CTYPES` /
# `image_asset_ordinals`）⇒ 作为**模块级 import** 加不了（会成环）；
# 真到分叉那天，把闸门常量挪到中立模块、或在 `should_emit_chunk` 内延迟 import 即可）；
# ⚠️ **两者一旦分叉，本判据必须改为按富化闸门判断**），
# 而它们的文本在提取阶段就被丢了
# （`extractor._text_of` 的透传集合只有 `{text, page_footnote, equation}` 三类，
# 版式类**不在其中**）⇒ **守卫前**产出来的只会是**永远空着**
# 的占位块 —— 实测一份 200 页 PDF：758 条，占全部 chunk 的 30%
# （**守卫之后这 758 条一条都不产**，逐类计数见 `chunk_emit_skipped_by_type`）。
# ⚠️ **与 `_text_of` 修复解耦**：即便将来 `_text_of` 让版式类带上文本，它们
# **仍然不产块**（本守卫只看类型、不看内容）—— 届时的文本用于包头候选 / 页面定位。
LAYOUT_TYPES: frozenset[str] = frozenset(
    {"header", "footer", "page_number", "aside_text"}
)


def should_emit_chunk(span_type: str, content: str) -> bool:
    """产块守卫（spec 2026-09-28 产块守卫 §4.1）：这个契约类 span 该进 chunk 流吗？

    ⚠️ **只对契约路径类型有意义 —— 不要把它接到文本路径上**：`TEXT_PATH_TYPES`
    （`text` / `page_footnote`）的留走由 D7 定，与本谓词无关 ——
    `should_emit_chunk("page_footnote", "")` 会返回 `False`（它不在 `LAYOUT_TYPES`，
    空内容又不在 `IMAGE_ASSET_CTYPES`），而 `page_footnote` 恰恰是**要留**的那一类。
    今天接不错，靠的是唯一调用点 `_contract_drafts` **先按 `TEXT_PATH_TYPES` 早退**。
    （行为上并无洞：文本路径的空文本 span 本来也产不出 chunk —— 缺的只是**记录**。）

    两条规则，按顺序判 —— 任一命中即**不产块**：

    ① `span_type in LAYOUT_TYPES`：版式类，没有富化路径 ⇒ 只会产出永远空着的占位块；
    ② `content.strip()` 为空 **且** 该类型不在 `IMAGE_ASSET_CTYPES` 里：
       兜底覆盖 `equation` / `code` / `list`、**av 三类**（`chapter` / `segment` /
       `slide` —— `extractor._AV_GROUPS` 的 span_type，既不在 `LAYOUT_TYPES`
       也不在 `IMAGE_ASSET_CTYPES`）以及**将来新增的未知类型**；
       ⚠️ 挡下 av 三类**不丢内容**：空 `content` 的 chunk 本来也推不出去（P3a 的
       推送口径是「`content` 非空的 chunk 才推」），而它们的 span 仍在投影里；
       `image` / `chart` **例外** —— 它们的空占位块留给 P3 原地替换。

    ⚠️ 只看**类型与内容**，**不看** `is_noise_block` / `noise_gate_hits_by_type`：
    后两者是**假想命中**观测（D1 的理由）—— 它们的判据在版式类上恒为真（文本恒空
    ⇒ 走空串分支），拿它们当守卫会让行为随 `_text_of` 修复而漂移。
    ⚠️ 调用方负责**记账**（`stats.chunk_emit_skipped_by_type`），本函数不碰 stats。
    """
    if span_type in LAYOUT_TYPES:
        return False
    if not content.strip() and span_type not in IMAGE_ASSET_CTYPES:
        return False
    return True


def image_asset_ordinals(spans: Sequence[SpanRecord]) -> dict[int, int]:
    """`reading_order` → `image_idx`：本文档全部带图资产的 span 按 `reading_order`
    升序 0-based 编号 —— **序数空间的唯一定义**（产出侧与消费侧共用这一个函数）。

    ⚠ 为什么是 `image` **+ `chart`**（2026-09-26 订正）：`chart` item 实测**也带
    `img_path`**、也在 MinerU 的 zip 里，前端/平台按 `image_idx` 拼资产地址
    （`GET /documents/{id}/assets/{image_idx}`）时它和 `image` 是同一类东西。
    原先只数 `image` ⇒ `chart` 行**一个号都拿不到** ⇒ 富化侧 `collect_targets`
    要求 `image_idx`、把整类 chart 跳过 —— 生产里 40 个 chart 从没富化过
    （`modality_targets_skipped`）。

    两处**不算进来**：
    - `table`：它的 item **也带 `img_path`**（实测 469 张表格截图在同一 zip 里），
      但表格走自己的 chunk 路径、不是「图资产」，混进来会让整条序数**平移**、
      已上传的 `img_{idx}.ext` 随之全错。
    - 其它契约类（`code` / `list` / `equation`）：没有图，挂一个号只会制造第二个
      含义不明的 `chunk_index`。

    **刻意不沿用**旧实现的「该图在全部非文本块中的序数」（旧切片层
    `stages.py:620-625, 645`）：那个序数一旦上游增删任一非文本块就会平移，
    已上传的对象键 `img_{idx}.ext` 随之失效（P1 spec §11.5 记录的正是这条）。

    ⚠ **`reading_order` 在这里是去重后编号的 —— 去重是显式的，不是 dict 语义的偶然。**

    重复号**在生产里不可达**：`parsed_spans` 上有 `uq_spans_doc_order`
    （`(tenant_id, kb_id, doc_id, reading_order)` 唯一，2026-09-26 在本机库核实存在），
    且提取器按**稠密递增**发号（`extractor.py` 的 `reading_order=i` / `=idx`）——
    重复号连落库都过不去（`IntegrityError`，响亮、且发生在资产段**之前**）。

    但真发生时要给出**定义好的**号：不去重的话 `enumerate` 会把它当两个位置，
    于是号**平移并留洞**，而同一号的两张图还会拿到**同一个** `image_idx`
    （资产键 `img_{idx}.ext` 互撞、后者覆盖前者）。去重后按**不同号**稠密编号，
    退化方向是确定的、不再是偶然。用例：`test_重复_reading_order_按去重后的号稠密编号`。
    """
    return {
        ro: idx
        for idx, ro in enumerate(
            sorted({s.reading_order for s in spans if s.span_type in IMAGE_ASSET_CTYPES})
        )
    }


def _contract_drafts(spans: Sequence[SpanRecord], stats: ChunkStats) -> list[ChunkDraft]:
    """**放行后的**契约类：1 item = 1 chunk 的占位行（D14）。

    ⚠️ **先过产块守卫**（spec 2026-09-28 产块守卫 / D1）：版式类四类
    （`header` / `footer` / `page_number` / `aside_text`）与「空内容且无富化路径」
    的条目**不进 chunk 流**，只记 `stats.chunk_emit_skipped_by_type`。
    ⇒ 本函数的射程 = 「**放行后**的契约类」，不再等于「除 text / table 外的一切」。

    ⚠️ 本函数也是**唯一**允许调用 `should_emit_chunk` 的地方：那个谓词**只对契约路径
    类型有意义**（文本路径类型的留走由 D7 定），下面**先按 `TEXT_PATH_TYPES` 早退**
    就是这条前提的物理保证 —— 别把守卫挪到文本路径上去当通用闸门。

    `content` 填**现有能拿到的原文**（`list` → `list_items`；其余 → `text`；
    拿不到就空串），P3 用 VLM / LLM 生成的内容**原地替换**它。

    **`image` / `chart` 行另外带 `image_idx`**（P3 补不了：D14 只允许它改
    `content`，而平台的图片引用链按这个锚点拼 `GET /documents/{id}/assets/{image_idx}`
    与 `asset_url`）。口径见 `image_asset_ordinals`。
    """
    # 三态：本函数**跑过**就至少是 `{}`（`None` 严格留给「没跑」）——
    # 与 `text_packer.observe_noise_gate_hits` 同契约（见 `ChunkStats` 字段注释）。
    # ⚠️ **本函数对每份 `ChunkStats` 只许调用一次**：下面按类型记账走 `+=` / `.get`
    # **累加**，而兄弟字段 `noise_gate_hits_by_type` 是**整体赋值**
    # （`stats.noise_gate_hits_by_type = observe_noise_gate_hits(...)`）⇒ 二次调用会把
    # 同一批 span **双计**（`{}` 那一档从结果上还看不出来）。结构上今天不可达
    # （`build_chunks` 每次新建 `ChunkStats`、本函数只有一个调用点），此处只把前提写明。
    if stats.chunk_emit_skipped_by_type is None:
        stats.chunk_emit_skipped_by_type = {}
    image_ordinals = image_asset_ordinals(spans)
    out: list[ChunkDraft] = []
    for span in spans:
        if span.span_type in TEXT_PATH_TYPES or span.span_type == "table":
            continue
        if span.span_type == "list":
            content = span.list_items or ""
        else:
            content = span.text or ""
        if not should_emit_chunk(span.span_type, content):
            # 只记账、不进 drafts。**span 投影不动**：它已由 `replace_projection`
            # 写进 `parsed_spans`，本守卫只决定「要不要为它产一条 chunk」。
            stats.chunk_emit_skipped_by_type[span.span_type] = (
                stats.chunk_emit_skipped_by_type.get(span.span_type, 0) + 1
            )
            continue
        fs_anchors: dict[str, object] = {
            "page": span.page_idx,
            "tstart": span.time_start,
            "tend": span.time_end,
            "ctype": span.span_type or PLACEHOLDER_CTYPE_FALLBACK,
        }
        # `image_idx` **只给带图资产的契约行**（`image` / `chart`，键有则必为整数）：
        # 它不是通用的位置锚点 —— 所有位置都由 `chunk_index` + `reading_order` 表达，
        # 给没有图的契约类也挂一个只会制造第二个含义不明的序数。它们的 `fs_anchors`
        # 里**没有这个键**（不是 None、不是空段）。哪些类带图见 `IMAGE_ASSET_CTYPES`。
        # `aext` 一律不写：扩展名要等 P3 真正上传资产后才知道。
        if span.span_type in IMAGE_ASSET_CTYPES:
            fs_anchors["image_idx"] = image_ordinals[span.reading_order]
        stats.contract_placeholder_chunks += 1
        out.append(
            ChunkDraft(
                order_key=(span.reading_order, 0),
                content=content,
                fs_anchors=fs_anchors,
                spans=(
                    # **偏移刻意留空**（连 `list` 那种 `content == span.list_items`
                    # 逐字相同的情形也不填）。理由不是「算不出来」，而是算了会**变成
                    # 错的**：契约行的 `content` 是待替换的占位（D14），P3 会用 VLM /
                    # LLM 把整行**原地换掉** —— 那一刻 P2 记下的 `[text_start, text_end)`
                    # 就指向新正文里的另一段字符了，而库里没有任何东西会提示它已失效。
                    # 与其留一个「重建时正确、P3 改完后静默错位」的偏移，不如留 None
                    # （`validate_inputs` 要求两者同生同灭，故成对给）。
                    # 文本路径的偏移不受此影响：那里的 `content` 由 P2 定稿、P3 不改。
                    SpanRef(
                        reading_order=span.reading_order,
                        text_start=None,
                        text_end=None,
                    ),
                ),
            )
        )
    return out


def chunk_stats_dict(stats: ChunkStats) -> dict[str, object]:
    """给日志 / 响应用的可序列化视图。

    值域**不再是纯计数器**：含**两列**按 `span_type` 分列的**小表**，
    各带一句语义（**别当成一回事**）：

    - `noise_gate_hits_by_type`（`dict[str, int] | None`）：**假想**命中 ——
      「本会判噪声」的块数，**不施加**（见 `ChunkStats` 该字段的说明）；
    - `chunk_emit_skipped_by_type`（`dict[str, int] | None`）：**真实**丢弃 ——
      被 `chunker.should_emit_chunk` 挡下、**真的没产块**的行数。

    故返回类型是 `object` 而不是 `int | bool`。
    """
    return asdict(stats)
