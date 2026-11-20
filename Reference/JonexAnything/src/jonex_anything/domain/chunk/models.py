"""chunk 层的纯数据类型。无 IO、无 DB。"""

from __future__ import annotations

from dataclasses import dataclass

from jonex_anything.storage.repository import SpanRef


@dataclass(frozen=True)
class SpanUnit:
    """句子化的产物：打包的最小单位。一个 span 可切成多个 unit。

    `is_boundary_forced` 描述的是**右边界**：True 表示该 unit 的右边界不是句末符
    （只能由 span 边界兜底）。整块分不出句时，唯一那个 unit 恒为 True。
    """

    span_reading_order: int
    span_type: str
    text: str
    char_offset: int
    is_boundary_forced: bool
    is_heading: bool


@dataclass(frozen=True)
class ChunkDraft:
    """发号前的 chunk。

    `order_key` = `(该 chunk 首个 unit 所在 span 的 reading_order, 包内子序号)`，
    `chunker.build_chunks` 按它排序后从 0 发号（不变量 11）。

    **`file_source` 不在这里拼**：它要 `chunk_index`，而本层的各打包器都还不知道自己的
    最终编号（表格块与契约行会插进来）。故 draft 只带**锚点参数**，由 `chunker` 统一
    调 `build_file_source(chunk_index=最终编号, **fs_anchors)` —— 字符串只在那一处成型。
    """

    order_key: tuple[int, int]
    content: str
    fs_anchors: dict[str, object]
    spans: tuple[SpanRef, ...]


@dataclass
class ChunkStats:
    """观测计数（spec §8 的指标全集）。"""

    # §5.5 步骤 1 的**空壳表**：MinerU 根本没给出可用的 `table_body`
    # （键缺失 / 非字符串 / 空串）。跳过、不产 chunk —— 这是本层**两条 P3 无法原地修复**
    # 的有损动作之一（P2 已定稿发号，被跳过的表没有行可以改），要补只能重新入库。
    # 另一条是**产块守卫挡下的版式类**（`chunk_emit_skipped_by_type`）：同形状
    # ——span 里没有文字、也没有 chunk 行可改，见 `chunker.should_emit_chunk`。
    table_shells_skipped: int = 0
    # §8 的**表格归一化失败**（与上面分开计）：`table_body` 有非空文本，但网格化后
    # 解析不出任何行。**这不是「MinerU 没给文字」，而是我们的解析没吃下它** ——
    # 两者对 P3 的诊断含义相反（前者要 VLM 看图 / re-ingest，后者是解析器缺陷），
    # 合在一个计数里会让「6 个空壳」既读不出是哪种，也盖掉真的解析失败。
    tables_unparsed: int = 0
    unsplittable_blocks: int = 0
    # token 口径（1200-token 断言，`text_packer` 的冲刷处）、**只覆盖文本包**、
    # 且 tokenizer 不可用即整条跳过（恒 0 —— 读它前先看 `tokenizer_available`）。
    oversize_text_chunks: int = 0
    # **字符口径**超限观测（A13 / I2）：`len(content) > budget` 的产出 chunk 数，
    # 在 `chunker.build_chunks` 的**发号出口**对全部路径统一统计（文本包 / 表格 /
    # 契约行全兜 —— 任何上游新路径或回归产生超限片都会落在这里）。
    # 与 `oversize_text_chunks` 互补：字符口径**恒可测**、不依赖 tokenizer。
    # ⚠ 非零**不全是缺陷**：设计内豁免（文本路径的单超长 unit —— 见
    # `unsplittable_blocks`；契约路径的长块 —— `code` 等本就无预算概念；恒定前缀
    # 超/贴预算的极端态 —— 表格片的 caption+表头+标记，或**文本包的超长标题包头**
    # （`_render_head` 超裁限时截断显示 + overflow 回退完整标题 ⇒ 其后每个正文包
    # 固带该前缀，实测标题 2000 字 ⇒ 20 包全超、`unsplittable_blocks`=0：超的
    # 既不是 unit 也不是记账；此类与表格前缀同构，任何切分都不可能更小）都会合法超限。
    # 它是**观测面**，用来区分「设计内超限」与「记账缝隙」（如 A13 修复前的表格续段标记）。
    oversize_chars_chunks: int = 0
    cols_unnamed: int = 0
    cells_hard_cut: int = 0
    packs_cross_page: int = 0
    # 噪声门**实际丢弃**的块数。**B 侧恒为 0**：**噪声门**在本层没有任何丢弃点 ——
    # 它在 `src/` 里唯一的调用者 `observe_noise_gate_hits` 只写 `stats`、不删块
    # （文本路径按 D7 也不在噪声门的适用范围里 —— ⚠️ 与下条写 `page_footnote`
    # 「豁免」**不是同一个「范围」**：D7 约束的是**门的作用域**，`text` 与
    # `page_footnote` 都在其外；D2 定的是**观测面**，`page_footnote` **在里面**、
    # `text` 不在 —— 故前者会被计数、却不会被丢。版式类不进文本路径、另走契约路径
    # `chunker._contract_drafts`，⚠️ 2026-09-28 起在**那里**被产块守卫挡下（连占位行
    # 都不产，丢弃数记在 `chunk_emit_skipped_by_type`）、口径见 `pack_text_spans`）。
    # 字段保留供 A/B 口径对照。
    # ⚠️ **别与下面的 `noise_gate_hits_by_type` 混读**：那个是**假想**的丢弃数
    # （「本会命中噪声门」），这个是**真实**的丢弃数；两者相加或互相替代都是错的。
    blocks_dropped_noise: int = 0
    # 末尾标题（`[正文, 标题]` / 纯标题文档）：被消费成包头候选、后面却没有包可挂
    # ⇒ 正文里进不了任何 chunk（与基线 A 一致的既有行为，此处只是把它**变得可观测**）。
    # 单位是**标题 unit**（一个标题块通常就 1 个 unit）。计数口径见 `pack_text_spans`。
    trailing_headings_dropped: int = 0
    file_source_degraded: int = 0
    contract_placeholder_chunks: int = 0
    tokenizer_available: bool = True

    # ── 甲阶段新增（spec D5/D6/D7）──────────────────────────────────
    # 整篇 `text_level` 全空且 text span 数达阈值 ⇒ 回落正则（D6）。
    # **局部缺失不触发**（I4）；`text_level IS NULL` 是合法状态（I3）。
    # ⚠️ 单位是**文档**（`pack_text_spans` 每调用一次 +1），不是 span ——
    # 同表的 `blocks_dropped_noise` 单位是 span，两种口径别混读。
    text_level_unavailable: int = 0
    # 提取期 `_text_level_of` 已把非正整数归一为 None，此处正常恒 0；
    # 留着是因为 domain 层不该假设上游一定干净（第二道闸，见 `is_valid_text_level`）。
    text_level_invalid: int = 0
    # 噪声门命中数，**按 span_type 分列**。
    #
    # ⚠️ **语义是「观测」不是「丢弃」**：它数的是「**若**施加噪声门**本会**被判为噪声
    # 的块数」。**噪声门**在本设计下没有丢弃点——版式类按 D7 不进文本路径、
    # `page_footnote` 按 D7 豁免；所以**噪声门的**「实际丢弃」语义恒为 0、没有信息量
    # （那个数在 `blocks_dropped_noise` 里，B 侧恒 0）。⚠️ 但**本层确有真的丢弃点** ——
    # 产块守卫（`chunker.should_emit_chunk`），与噪声门无关，它的数记在
    # `chunk_emit_skipped_by_type`（见该字段）。
    # **别把这两个字段相加或互相替代**：一个是真的丢，一个是假想的丢。
    #
    # 三态（**调用方判 `is None`，不要判真值** —— `{}` 是 falsy，判真值会把
    # 「跑过但零命中」与「没跑」重新塌成一个值）：
    #   `None`        —— 这一步没跑（老快照 / 走别的入口构造的 `ChunkStats`）
    #   `{}`          —— 跑过、零命中
    #   `{type: n}`   —— 跑过、有命中
    #
    # 观测面 = **除 `text` 外的一切 span 类型** —— 即**非文本路径类型**
    # （`TEXT_PATH_TYPES` 的补集，`table` / `list` / `code` / `image` 等硬块**全在内**）
    # **+ `page_footnote`**；**排除 `text`**（它的「短且重复」是合法内容特征，
    # 见 §2.2 第 3 条）。
    # ⚠️ **别把观测面读成「版式类」**：D7 说的版式类是 `header` / `footer` /
    # `page_number` / `aside_text` 那几类，是它的**真子集** —— 键里出现 `table` /
    # `list` 属正常产出（真实语料先冒头的就是这两类），不是接线错误。
    # ⚠️ **当前非文本路径类型的 `SpanRecord.text` 多为 `None`**（`extractor._text_of`
    # 只对 `{text, page_footnote, equation}` 透传 + `code` / `table` / `image` / `chart`
    # 放行文本，`list` 与版式类**都没有分支**）⇒ 它们的命中数**可能是该类 span 的
    # 普查、零判定力**（走空串分支恒判真，实测三份报告命中块文本全空）。
    # 修复属**另立任务**（改 `_text_of` 会动 `SpanRecord.text`，牵动下游渲染 /
    # 富化 / 评测基线）；本批如实记档、不动它。
    # 产地是 `text_packer.observe_noise_gate_hits`。
    noise_gate_hits_by_type: dict[str, int] | None = None

    # ── 产块守卫（spec 2026-09-28 产块守卫 / D1）────────────────────
    # 被 `chunker.should_emit_chunk` 挡下的 span，**按类型分列**计数。
    # **三态**（与上面的 `noise_gate_hits_by_type` **同契约**）：`None` = 没跑 /
    # `{}` = 跑过且零丢弃 / `{type: n}` = 分列丢弃数。**判 `is None`，不要判真值**。
    # ⚠️ **三个计数不可相加、不可互相替代**：
    #   - 本字段 = **本守卫**导致的真实丢弃（无产块路径 / 空内容且无富化路径）；
    #   - `blocks_dropped_noise` = **噪声门**导致的真实丢弃（当前恒 0）；
    #   - `noise_gate_hits_by_type` = **假想**命中（「本会判噪声」），**不施加**。
    # 产地是 `chunker._contract_drafts`。
    chunk_emit_skipped_by_type: dict[str, int] | None = None

    # ── 乙阶段新增：语义档（spec §4.5）──────────────────────────────
    # **必须分类，不能只有一个 `semantic_fallback_count`** —— 生产上看到
    # 「回落 10000 次」根本分不清是开关关了、文档太大、网关挂了、还是 scorer 有 bug。
    # 单位**一律是文档**（`record_semantic_counters` 每篇至多记一条），
    # 与同表的 `blocks_dropped_noise`（单位 span）口径不同，别混读。
    #
    # 九项里前八项是 spec §4.5 的清单，`semantic_unit_stream_drift` 是**补白 B4**：
    # 它记的是「打包时看到的 unit 流与打分时不是同一条」——即 `build_text_units`
    # 的**单一定义保证被破坏**。这条在结构上不可达（两者共用同一函数、同一 spans），
    # 故它一响就是实现缺陷；正因如此才要独立成项，折进别的桶会把这个信号淹掉。
    semantic_disabled: int = 0
    semantic_skipped_small: int = 0
    semantic_skipped_large: int = 0
    semantic_embedding_unavailable: int = 0
    semantic_embedding_bad_length: int = 0
    semantic_batch_failed: int = 0
    semantic_scorer_error: int = 0
    semantic_nonfinite_score: int = 0
    semantic_unit_stream_drift: int = 0
