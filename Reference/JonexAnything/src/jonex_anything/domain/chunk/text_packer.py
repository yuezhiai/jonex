"""文本打包器（spec §5.4）：`SpanUnit[]` + 边界 → `ChunkDraft[]`。

**冲刷条件**：预算满 / 遇边界 / 输入结束。边界里「硬块前切」这一条要按**全量
spans** 补判（硬块不在 unit 流里，见 `_hard_block_cuts`）。
**包头**：`【A / B】\n`，取最近 2 个标题；超 `max(16, budget*0.08)` 时截断显示，
完整包头回退为正文首行（沿用旧实现 `_render_pack_head` 的 overflow 语义，零信息损失）。
标题块被消费、不再作为正文出现；包内若出现新标题，**归属下一包**（边界在标题前）。
**包首页**（= `page` 锚点 = `pspans` 的 `0@` entry，沿用基线 A）：包内**新收**标题
⇒ 取标题页；只是**继承**包头（长小节续包）⇒ 取首个正文块页，避免页码被拉回标题页。
**标题判据**（甲阶段 D5/D6）：`span.text_level`（MinerU 真值，走 `is_valid_text_level`），
**不再看文本长相**；整篇无真值且文本 span 数达 `TEXT_LEVEL_FALLBACK_MIN_SPANS` 时
才回落正则（局部缺失不回落，I4）。包头裁剪（`HEAD_LEVELS`）不受层级影响（D13）。
**两套坐标**（甲阶段 T5b）：`flush` 同时写出 `SpanRef.text_start` / `text_end`
（**`content` 坐标系**，`cursor` 每包从 `body_base` 重新起算）与 `source_start` /
`source_end`（**源 span 文本坐标系**，端点取 `SpanUnit.char_offset`、跨包不重置）。
后者供 `content_coverage`（源侧覆盖率）使用 —— 拿前者冒充它，被拆到第二包的片段会
**假装从源 0 开始**，让「源里丢了多少」算成覆盖良好。表格 / 契约路径不填（保持 `None`）。
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping, Sequence

from jonex_anything.domain.chunk.boundaries import BoundaryProvider, StructuralProvider
from jonex_anything.domain.chunk.models import ChunkDraft, ChunkStats, SpanUnit
from jonex_anything.domain.chunk.sentence import is_unsplittable, split_sentences
from jonex_anything.domain.chunk.text_rules import (
    build_repeat_index,
    is_heading_like,
    is_noise_block,
    is_valid_text_level,
)
from jonex_anything.domain.chunk.tokenizer import count_tokens
from jonex_anything.domain.span.models import SpanRecord
from jonex_anything.storage.repository import SpanRef

TEXT_PATH_TYPES: frozenset[str] = frozenset({"text", "page_footnote"})
HEAD_LEVELS = 2
DEFAULT_BUDGET = 1260
DEFAULT_MAX_TOKENS = 1200
# 整篇无真值时回落正则的**下界**（spec D6 初值，待 T6 用语料校准）。
# 它挡的不是「样本太少、不够代表性」，而是**短文档上正则的过冲**：
# 正则极易把仅有的几个 span 全判成标题 ⇒ 整篇没有正文 ⇒ 一个 chunk 都不产。
TEXT_LEVEL_FALLBACK_MIN_SPANS = 5

# 噪声门**观测**面（spec D2）：**除 `text` 外的一切 span 类型** —— 即
# **非文本路径类型**（`TEXT_PATH_TYPES` 的补集，`table` / `list` / `code` / `image` /
# `equation` / `chart` 这些硬块**全在内**）+ `page_footnote`。
# ⚠️ **这个集合不是「版式类」**：D7 说的版式类是 `header` / `footer` /
# `page_number` / `aside_text` 那几类（同一份说明见 `build_text_units`），
# 它是本观测面的**真子集**。所以 `{'list': 132}` 念作「132 个会命中的 list 块」，
# **不是**「132 个页眉页脚」—— 后者正是把它读成版式类时会得到的错解。
# ⚠️ 但**当前**这些类型的 `SpanRecord.text` 多为 `None`（`extractor._text_of`
# 只对 `{text, page_footnote, equation}` / `code` / `table` / `image` / `chart` 放行，
# `list` 与版式类**都没有分支**）⇒ 命中数**可能是该类 span 的普查、零判定力**。
# `text` 排除在外：它的「短且重复」是合法内容特征（幻灯片小标签），计进来只会淹没信号。
# 从 `TEXT_PATH_TYPES` **派生**而不是另写一个字面量集合：将来路由改了，
# 这里跟着变，不会出现「两处各写一份」的漂移。
_OBSERVE_EXCLUDED_TYPES: frozenset[str] = TEXT_PATH_TYPES - {"page_footnote"}

_HEAD_OPEN, _HEAD_SEP, _HEAD_CLOSE = "【", " / ", "】"


def pspans_str(
    entries: Sequence[tuple[int, int]], *, start_page: int | None
) -> str | None:
    """页边界表 `0@{包首页};{off}@{页};…`（与旧实现同格式）。

    **首 entry 恒为 `0@{包首页}`** —— 这是格式不变量，不是可选的精度增强。
    消费方按它做完整性校验：`_split_text_by_pspans`（`capabilities/knowledge_base/
    services/search_service.py`）对 `entries[0][0] != 0` 的串**直接返回 None**
    （不报错、不计数），`resolve_page_by_offset`（`jonex_core/common/file_source_util.py`）
    也以「首 entry 恒为 `0@{标题页}`」为约定；旧实现同样是 `[(0, page_start)] + cur_pspans`。
    `start_page` 取本包的 `page` 锚点（新收标题 ⇒ 标题页；续包 ⇒ 首个正文块页，见 `flush`）。

    **单处真实断点也要写**：有了前置 entry，`len(entries) > 1` 就等价于「包内确有断点」，
    故阈值天然落回旧实现的「两处」（前置 entry + ≥1 真实断点）语义 —— 包内唯一那处
    跨页不会无处可查。抑制规则仍是「首尾同页不写」，即**跨页才写**（页序回环时不写）。
    """
    if start_page is None:
        return None
    all_entries = [(0, start_page), *entries]
    if len(all_entries) > 1 and all_entries[0][1] != all_entries[-1][1]:
        return ";".join(f"{off}@{pg}" for off, pg in all_entries)
    return None


def _head_max_len(budget: int) -> int:
    return max(16, int(budget * 0.08))


def _render_head(
    heads: Sequence[tuple[str, int]], budget: int
) -> tuple[str, str, list[tuple[int, int, int]]]:
    """渲染包头。

    返回 `(包头行, 溢出文本, [(reading_order, 包头行内起, 包头行内止)])`。
    溢出文本为空串表示未截断；非空时由调用方插到正文首行。
    """
    if not heads:
        return "", "", []
    full = _HEAD_OPEN + _HEAD_SEP.join(h[0] for h in heads) + _HEAD_CLOSE
    ranges: list[tuple[int, int, int]] = []
    cursor = len(_HEAD_OPEN)
    for text, ro in heads:
        ranges.append((ro, cursor, cursor + len(text)))
        cursor += len(text) + len(_HEAD_SEP)

    limit = _head_max_len(budget)
    if len(full) <= limit:
        return full + "\n", "", ranges
    return full[: max(1, limit - 1)] + "…\n", full, ranges


def _head_prefix_len(heads: Sequence[tuple[str, int]], budget: int) -> int:
    """包头（含溢出回退行）占用的字符数 —— 正文的起始偏移。"""
    if not heads:
        return 0
    head_line, overflow, _ = _render_head(heads, budget)
    return len(head_line) + (len(overflow) + 1 if overflow else 0)


def _src_span(unit: SpanUnit) -> tuple[int, int]:
    """unit 的文本在**本 span 文本内**的区间 `[start, end)`（甲阶段 T5b）。

    `char_offset` 由 `sentence.split_sentences` 设定，是**源 span 坐标系**的端点；
    它是 `SpanRef.source_start` / `source_end` 的唯一来源。**三处调用**（正文片段、
    包头条目合并、包头条目新建）必须永远同源 —— 分叉的表现是「包头与正文的源区间
    口径各算一套」，静默、且直接改变 `content_coverage` 的数值。故收成一处定义。
    """
    return (unit.char_offset, unit.char_offset + len(unit.text))


def _hard_block_cuts(
    units: Sequence[SpanUnit], spans: Sequence[SpanRecord]
) -> frozenset[int]:
    """硬块落在相邻两个文本 unit 之间 ⇒ 切（spec §5.3 优先级 2「硬边界前切」）。

    **为什么必须在打包器里补这一刀**：`pack_text_spans` 只对**文本路径**的 span
    句子化，硬块（表格 / 图片 / 公式 / 代码 / 图表…）因此**不在 `units` 里** ——
    `StructuralProvider` 的 `nxt.span_type in HARD_BOUNDARY_TYPES` 判据在 unit 流上
    永远看不见它们（`SpanUnit.span_type` 只可能是 `text` / `page_footnote`，
    与 `HARD_BOUNDARY_TYPES` 无交集）。缺这一刀时，一个包会**横跨**表格 / 图片：
    文本与硬块虽各成 chunk，但包的 `page` / `pspans` 锚点与包头归属会跨过硬块，
    与基线 A 分包逐值不可比。

    基线 A 的同一刀是显式的「硬块前先冲刷 pending」（`Reference/Rag-anything/
    raganything/pipeline/stages.py:2746` 的 `table` 分支、`:2759` 的
    「image/equation 等：不产出 chunk，但作为硬边界打断相邻文本块的打包」），
    且**判据是「非文本 item」而非 `HARD_BOUNDARY_TYPES` 那五类**（`list` 等契约类
    同样打断）。故这里按 `span_type not in TEXT_PATH_TYPES` 取全集。

    判据落在 `reading_order` 区间上：硬块的 `reading_order` **严格**落在两个相邻
    unit 的之间。同 span 的多个 unit 之间恒不切（与 `StructuralProvider` 的
    「同一 span 内不切」同规则），故 `lo >= hi` 直接跳过。
    """
    hard_orders = sorted(
        s.reading_order for s in spans if s.span_type not in TEXT_PATH_TYPES
    )
    if not hard_orders:
        return frozenset()

    cuts: set[int] = set()
    last = len(hard_orders) - 1
    for i in range(len(units) - 1):
        lo = units[i].span_reading_order
        hi = units[i + 1].span_reading_order
        if lo >= hi:
            continue
        j = bisect_right(hard_orders, lo)
        if j <= last and hard_orders[j] < hi:
            cuts.add(i)
    return frozenset(cuts)


def _text_path_spans(spans: Sequence[SpanRecord]) -> list[SpanRecord]:
    """文本路径的 span 过滤 —— **本模块唯一的一份**（`build_text_units` 与
    `pack_text_spans` 共用）。

    两处若各写一份 comprehension，改一处漏一处就是**静默**降级：`pack_text_spans`
    的 `pages` 比 unit 流窄时，多出来的那类 unit 在 `pages` 里查不到，而三处取值
    （`pack_start_page` / `body_pages` / 页跟踪）**全走 `.get()`** ⇒ 不报错，
    只是那些包的 `page` / `pspans` 锚点悄悄退化成 `None`（`pspans_str` 见
    `start_page is None` 直接回 `None`）。收成一处定义，这类漂移在结构上不成立。
    """
    return [s for s in spans if s.span_type in TEXT_PATH_TYPES]


def build_text_units(
    spans: Sequence[SpanRecord], *, stats: ChunkStats
) -> list[SpanUnit]:
    """把文本路径的 span 切成 unit 流 —— **本模块唯一的一份定义**。

    打分前置步（`service/semantic_scoring.py`）与 `pack_text_spans` **都调它**。
    为什么要抽出来：语义 scores 按 unit **身份**键控，两处若各算一份 unit 流，
    任何一处改动都会让查表**静默错配**（把别处的 score 用在这里）。抽成单一
    定义后，漂移在结构上不可能 —— 这是本仓反复栽的「两条路径静默漂移」的防法。

    **返回的是本函数新建的一个可变 `list`**：调用方拿到的是自己的表，可以自由消费、
    也可以改它 —— 改它不影响入参 `spans`，也不影响别人的返回值。
    （`SpanUnit` 本身是 frozen 的，装它的这个 list 不是。）

    ⚠️ **入参 `stats` 是就地累加的**：本函数会写 `text_level_invalid` /
    `text_level_unavailable`（标题判据那一段）与 `unsplittable_blocks`（句子化循环里）
    三项，而 `build_chunks → pack_text_spans` **也会**带着自己的 stats 再调一次本函数。
    ⇒ 借用 unit 流的调用方**必须每次传一份一次性 `ChunkStats()`**（前置步就是这么
    做的，`service/semantic_scoring.py`）：跨调用复用同一份，这三项就会**每篇文档
    双计**，且只在开语义档时发生（A/B 对照因此系统性偏移）。
    """
    text_spans = _text_path_spans(spans)

    # ── 标题判据的组装（甲阶段 D5/D6）────────────────────────────────
    # 有真值 ⇒ 用真值；整篇都空且 span 够多 ⇒ 回落正则。真正会走到回落的场景是
    # **旧版 / 尚未吐 `text_level` 的 MinerU 文档解析结果**（新解析器给 `text` item
    # 标层级）；不是 AV —— AV 的 span_type 只有 `chapter`/`segment`/`slide`，
    # 不在 `TEXT_PATH_TYPES` 里，`text_spans` 恒为空、本函数直接返回空表。
    # **局部缺失不触发回落**（I4）：缺席意味着「这块不是标题」，是合法状态（I3）。
    # 下界（`TEXT_LEVEL_FALLBACK_MIN_SPANS`）不是「够多了才值得」，而是**防正则把
    # 短文档的唯一那几个 span 全判成标题 ⇒ 整篇没有正文 ⇒ 一个 chunk 都不产**。
    invalid = sum(1 for s in text_spans if s.text_level is not None
                  and not is_valid_text_level(s.text_level))
    stats.text_level_invalid += invalid
    usable = any(is_valid_text_level(s.text_level) for s in text_spans)
    fallback = (not usable) and len(text_spans) >= TEXT_LEVEL_FALLBACK_MIN_SPANS
    if fallback:
        stats.text_level_unavailable += 1

    def _heading_of(span: SpanRecord) -> bool:
        if fallback:
            return is_heading_like(span.text or "")
        return is_valid_text_level(span.text_level)

    units: list[SpanUnit] = []
    # 噪声门只作用**版式类**（D7）。本函数的输入 `text_spans` 上方已限定为
    # `TEXT_PATH_TYPES`（= `text` / `page_footnote`），**两者都按正文承载类型豁免** ——
    # 它们的「重复」是合法内容特征（幻灯片小标签、逐页脚注），不是页眉页脚信号。
    # 版式类（`header` / `footer` / `page_number` / `aside_text`…）不进这条路径
    # （见上方 `text_spans` 过滤）、**也不在这里被丢** —— 故此处不再过滤。
    # ⚠️ 2026-09-28 订正：原文接的是「它们改由契约路径接手占位行」，**产块守卫之后这句
    # 已不成立** —— 版式类进 `chunker._contract_drafts` 就被 `should_emit_chunk` 挡下、
    # **连占位行都没有**（只记 `ChunkStats.chunk_emit_skipped_by_type`）。
    # 于是 `blocks_dropped_noise` 在本阶段恒为 0（丢弃归守卫、计数在另一个字段）
    # —— 字段与口径都保留，供 A/B 对照：
    # T4 之前基线 A 只扫 `type == "text"` 的项、B 略宽（一份重复 3 次的脚注在 B 会
    # 被当噪音丢掉），A/B 的这个数**不可逐值对齐**（评审 Task 3 轮的 ⚠️）。
    for span in text_spans:
        span_units = split_sentences(span, is_heading=_heading_of(span))
        if not span_units:
            continue
        # 标题块不算「分不出句」—— 它本就不该有句末符，且会被消费成包头
        if not _heading_of(span) and is_unsplittable(span_units):
            stats.unsplittable_blocks += 1
        units.extend(span_units)

    return units


def observe_noise_gate_hits(
    spans: Sequence[SpanRecord], repeat_index: Mapping[str, int]
) -> dict[str, int]:
    """**观测**（不是丢弃）：按 `span_type` 统计「若施加噪声门会被判为噪声」的块数。

    覆盖 **`span_type not in TEXT_PATH_TYPES` 的那一整片**（`table` / `list` /
    `code` / `image` / `equation` / `chart` 等硬块**全在内**）+ **`page_footnote`**；
    **不含 `text`** —— D7 已定论它是正文承载类型，其「重复」是合法内容特征
    （幻灯片小标签），计进来只会淹没信号。
    ⚠️ **上面这一片不是「版式类」**：D7 说的版式类是 `header` / `footer` /
    `page_number` / `aside_text` 那几类（同一份说明见 `build_text_units`），
    是它的**真子集**。返回的键里冒出一条 `table` / `list` 是正常产出、
    **不是**接线错误 —— 真实语料上先冒头的正是这两类。

    ⚠️ **当前这些类型的文本多为空**（`extractor._text_of` 不给 `list` 与版式类放行
    文本）⇒ 它们的命中**走的是空串分支、不是 C2/C3**：对**文本恒空**的类型
    （`list` / 版式类）数出来的就是**该类 span 的普查**、零判定力；其余类型则
    **可能**如此（实测三份报告的非空文本命中为 0 —— 但 genesis 的 6 个 `table`
    命中只占该类 21 个 span 的一部分）。别拿它判「哪些类型该丢」。

    ⚠️ **本函数不丢弃任何东西**，也不参与打包决策 —— 它是
    `ChunkStats.noise_gate_hits_by_type` 的**唯一产地**，调用它不改变切片产物。

    `repeat_index` 必须建在**全量 `spans`** 上：C3 的判据是「**全文**重复 ≥3 次」，
    而逐页重复的页眉**不在文本路径里** —— 索引只扫文本路径时，**版式类自身的重复
    一次都没数进去**，C3 在它身上读到的只是「同文在文本路径上的重复数」（D3）。

    返回**只含有命中的类型**；全无命中时返回 `{}`（`None` 严格留给「这一步没跑」）。
    """
    hits: dict[str, int] = {}
    for span in spans:
        stype = span.span_type
        if stype in _OBSERVE_EXCLUDED_TYPES:
            continue
        if is_noise_block(span.text or "", repeat_index):
            hits[stype] = hits.get(stype, 0) + 1
    return hits


def pack_text_spans(
    spans: Sequence[SpanRecord],
    *,
    stats: ChunkStats,
    budget: int = DEFAULT_BUDGET,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    provider: BoundaryProvider | None = None,
) -> list[ChunkDraft]:
    """把文本类 span 打包成 chunk。非文本类 span **原样跳过**（由表格 / 契约路径接手）。"""
    provider = provider or StructuralProvider()
    # 过滤式收在 `_text_path_spans` 一处（与 `build_text_units` 共用同一份定义）。
    # 下面 `pages` 消费的必须**就是** unit 流那批 span：两者一旦不同宽，缺的那类
    # unit 在 `pages` 里查不到、而取值全走 `.get()` ⇒ **静默**降级页锚点
    # （后果见 `_text_path_spans` 的 docstring）。
    text_spans = _text_path_spans(spans)
    pages = {s.reading_order: s.page_idx for s in text_spans}

    # 噪声门的重复索引，**建在全量 `spans` 上**（D3）：C3 判据是「全文重复 ≥3 次」，
    # 而逐页重复的页眉根本不在 `text_spans` 里 —— 用只扫文本路径的索引，**版式类自身
    # 的重复一次都不进索引**，C3 在它身上读到的是「同文在文本路径上的重复数」，
    # 与它自己的重复无关（同文不在文本路径上出现就恒为 0 ⇒ 判不出来）。
    # ⚠️ 这条限定**只对 C3 成立**：C2（≤4 字纯数字 / 罗马 / 符号）不需要任何索引，
    # `page_number` 的「12」即便索引只扫文本路径也照样计得出来；`is_noise_block` 里
    # `t = text.strip()` 之后紧跟的 `if not t: return True`（空串 / 纯空白）同样不看索引。
    # 该索引**只服务观测**（D1），不参与任何丢弃决策。
    repeat_index = build_repeat_index(s.text or "" for s in spans)
    # 观测（不是丢弃）：只写 stats，**下面没有任何分支读它** ⇒ 切片产物不受影响。
    stats.noise_gate_hits_by_type = observe_noise_gate_hits(spans, repeat_index)

    units = build_text_units(spans, stats=stats)
    if not units:
        return []

    # 硬块不在 unit 流里，`StructuralProvider` 看不见它们 → 补判（见该函数注释）
    boundaries = provider.boundaries(units) | _hard_block_cuts(units, spans)
    drafts: list[ChunkDraft] = []

    heads: list[tuple[str, int]] = []
    # 与 `heads` **同长同序**（只在 `heads[-HEAD_LEVELS:]` 处一起裁剪）：每个包头条目
    # 由**同一 reading_order 的连续标题 unit 拼接**而成（见下面的合并分支），这里按
    # unit 记它们的**源区间** `(span 内起点, span 内终点)` —— 端点由 `_src_span` 给出，
    # 与正文片段**同源同式**（T5b）。
    head_srcs: list[list[tuple[int, int]]] = []
    heads_fresh = True                           # 包头是否**本包内**新收（基线 A）
    body: list[SpanUnit] = []
    page_breaks: list[tuple[int, int]] = []      # (正文内偏移, 页)
    body_len = 0
    prev_page: int | None = None
    # 自上次**成功出包**以来被消费成包头候选的标题 unit 数。末尾仍 > 0 ⇒ 这些标题
    # 前面的包已经出完了、后面又没有包可挂，正文与包头里都不会出现（`trailing_headings_dropped`）。
    pending_heads = 0

    def pack_start_page(first_body_page: int | None) -> int | None:
        """本包的起始页（= `page` 锚点 = `pspans` 的 `0@` entry，基线 A）。

        本包**新收**标题（`heads_fresh`）⇒ 标题页（`heads[0]` 是包头首级）；只是
        **继承**包头（长小节续包）⇒ 首个正文块页，避免页码被拉回标题页（A 的
        review P0-2）。包开启（首正文块）与 `flush` 都从这里取值，`page` 锚点与
        页跟踪器的初值因此**同源**。
        """
        head_page = pages.get(heads[0][1]) if heads else None
        if heads_fresh and head_page is not None:
            return head_page
        return first_body_page

    def flush() -> None:
        nonlocal body, page_breaks, body_len, prev_page, heads_fresh, pending_heads
        if not body:
            return

        head_line, overflow, head_ranges = _render_head(heads, budget)
        body_base = _head_prefix_len(heads, budget)

        refs: dict[int, list[tuple[int, int]]] = {}       # content 坐标系（既有语义）
        src_refs: dict[int, list[tuple[int, int]]] = {}   # 源 span 文本坐标系（T5b）
        parts: list[str] = []
        cursor = body_base
        prev_ro: int | None = None
        for unit in body:
            if prev_ro is not None and unit.span_reading_order != prev_ro:
                parts.append("\n")
                cursor += 1
            start = cursor
            parts.append(unit.text)
            cursor += len(unit.text)
            refs.setdefault(unit.span_reading_order, []).append((start, cursor))
            # 源区间与 content 区间**同步**记录，端点由 `_src_span` 一处给出。它与
            # `cursor` 的关键区别：`cursor` 每个包都从 `body_base` 重新起算，而源端点
            # 不会 —— 同一 span 被拆到第二包时，只有这里报得出真实位置。
            src_refs.setdefault(unit.span_reading_order, []).append(_src_span(unit))
            prev_ro = unit.span_reading_order

        # 包头内的标题 span：溢出时完整包头落在正文首行，偏移随之平移
        head_base = len(head_line) if overflow else 0
        for ro, start, end in head_ranges:
            refs.setdefault(ro, []).append((head_base + start, head_base + end))

        # 包头条目的**源区间**：按条目（不是按 unit 逐个）记 —— 与 `_render_head` 的
        # `head_ranges` 一一对应，故用 `zip` 保序对齐。
        # **整条都算**，截断时也是：`_render_head` 的 `overflow` 恒为**完整**包头
        # （`full`，不是被截掉的那一段），调用方把它原样插到正文首行 —— 于是条目的
        # 每一个字符都渲染进了 `content`（被截断的只是**包头行**那份复制品，见本模块
        # 头「零信息损失」）。截断因此**不减少**源覆盖，取整条是精确值而非近似。
        # ⚠️ 本结论依赖上面那条溢出契约；若 `_render_head` 改成只回退截断掉的部分，
        # 这里必须跟着改成「只算真正渲染进去的那段」。
        # `strict=True`：两边长度对不上是**实现缺陷**，宁可当场炸，也不许静默少写几条
        # 源区间（少写的那几条会退化成 `source_start=None`，覆盖率随之下滑且无人报错）。
        for (ro, _head_start, _head_end), sources in zip(
            head_ranges, head_srcs, strict=True
        ):
            src_refs.setdefault(ro, []).append(
                (min(a for a, _ in sources), max(b for _, b in sources))
            )

        content = head_line + (overflow + "\n" if overflow else "") + "".join(parts)

        body_pages = [
            pages[u.span_reading_order]
            for u in body
            if pages.get(u.span_reading_order) is not None
        ]
        first_page = body_pages[0] if body_pages else None
        last_page = body_pages[-1] if body_pages else None
        # 包首页（基线 A `Reference/Rag-anything/raganything/utils.py:1265-1272`）
        page_start = pack_start_page(first_page)
        if page_start is not None and last_page is not None and page_start != last_page:
            stats.packs_cross_page += 1

        if max_tokens:
            n = count_tokens(content)
            if n is not None and n > max_tokens:
                stats.oversize_text_chunks += 1

        drafts.append(
            ChunkDraft(
                order_key=(body[0].span_reading_order, len(drafts)),
                content=content,
                fs_anchors={
                    "page": page_start,
                    # 与基线 A 同口径：`page_end` 恒 ≠ `page`（同页则不写）
                    "page_end": last_page if last_page != page_start else None,
                    "pspans": pspans_str(
                        [(body_base + off, pg) for off, pg in page_breaks],
                        start_page=page_start,
                    ),
                    "ctype": body[0].span_type,
                },
                spans=tuple(
                    SpanRef(
                        reading_order=ro,
                        text_start=min(a for a, _ in intervals),
                        text_end=max(b for _, b in intervals),
                        # 源区间（T5b）：`text_*` 的端点一个字节没动，`source_*` 是旁挂的
                        # 第二套坐标。`src_refs[ro]` 直接索引 —— 本函数的**每一次**
                        # `refs` 写入都在同处写 `src_refs`（正文循环 / 包头循环），
                        # 故键集恒等；将来多一条只写 `refs` 的路径会当场 KeyError
                        # （响亮地失败），不会静默退化成 `source_start=None`。
                        source_start=min(a for a, _ in src_refs[ro]),
                        source_end=max(b for _, b in src_refs[ro]),
                    )
                    for ro, intervals in sorted(refs.items())
                ),
            )
        )

        body = []
        page_breaks = []
        body_len = 0
        prev_page = None
        # 本包的包头已渲染成文字：此后 `heads` 进入「继承」态，续包首页取正文页
        # （基线 A 的 review P0-2）。空包提前返回时不改 —— 包内新收标题仍算 fresh。
        heads_fresh = False
        # 此刻挂着的标题都进了**这一包**（包头取最近两级），故它们不是「丢弃」。
        # 清零只在走到这里时发生（上面的空包早退不清），这正是判据「出包成功」。
        pending_heads = 0

    for i, unit in enumerate(units):
        # 边界：标题前 / 硬块前必切（标题由此归属**下一包**）
        if i > 0 and (i - 1) in boundaries:
            flush()
        if unit.is_heading:
            # 包头级数算的是**标题块（span）**数，不是 unit 数：同一 span 被句子化
            # 切出的连续标题 unit 合并成一级。否则 `1. 引言`（西文句末符在 `1.` 后
            # 有空白，按 §5.2 规则 2 会切）会占掉两级、且渲染成 `【1. /  引言】` ——
            # 既与基线 A 的块级包头不可比（`text_rules` 的「与旧实现同值」原则），
            # 也让 L1 ③ 的 `_headings_before`（按整块标题文本比对）永远对不上。
            if heads and heads[-1][1] == unit.span_reading_order:
                heads[-1] = (heads[-1][0] + unit.text, unit.span_reading_order)
                head_srcs[-1].append(_src_span(unit))
            else:
                heads.append((unit.text, unit.span_reading_order))
                head_srcs.append([_src_span(unit)])
            heads = heads[-HEAD_LEVELS:]
            head_srcs = head_srcs[-HEAD_LEVELS:]     # 与 `heads` 同步裁剪，别拆开写
            heads_fresh = True           # 新收标题：下一包以标题页计页（基线 A）
            pending_heads += 1           # 记账：它得等到某次成功出包才算「有着落」
            continue

        # 接缝换行（`need_sep` 的 1 字符）也是包内容 —— 必须进冲刷判据，否则贴线的包
        # 恰好超 1（A13：多 unit 包恒 ≤ budget）。判断用「当前包尾」的跨 span 关系，
        # 与下方 `need_sep` 同一判据（这里发生在 flush 前，故直接内联）。
        if body and (
            body_len + len(unit.text)
            + (1 if body[-1].span_reading_order != unit.span_reading_order else 0)
            + _head_prefix_len(heads, budget)
            > budget
        ):
            flush()

        page = pages.get(unit.span_reading_order)
        need_sep = bool(body) and body[-1].span_reading_order != unit.span_reading_order
        if not body:
            # 包开启（包首块 / 刚 flush 后的首块）：页跟踪器种入**本包起始页**
            # （基线 A `Reference/Rag-anything/raganything/utils.py:1276`
            # `prev_page = cur_page if cur_page is not None else page_start`）。
            # 留 `None` 会让「标题页 → 首正文块页」这一步永不入表，包的 `pspans`
            # 退化成 `None`，消费方回落 `page` 粗锚点 = **标题页** ⇒ 正文页码错
            # 一页（不是少一层精修）。续包 / 无标题包此处等于本块的页，比较不成立，
            # 不会凭空多出断点。
            prev_page = pack_start_page(page)
        if page is not None and prev_page is not None and page != prev_page:
            page_breaks.append((body_len + (1 if need_sep else 0), page))

        body.append(unit)
        body_len += len(unit.text) + (1 if need_sep else 0)
        prev_page = page

    flush()
    # 收尾冲刷之后仍挂着的标题 = 进了 `heads` 却没有任何包收留它们（末尾标题 /
    # 纯标题文档 / 标题与硬块相邻）：不产 chunk 是既有行为（与基线 A 一致，有既有
    # 用例钉着），但必须**可观测** —— 否则它是内容静默丢失。只在此处累加，故
    # 「成功出包之前消费的标题」永远不会被计入。
    if pending_heads:
        stats.trailing_headings_dropped += pending_heads
    return drafts
