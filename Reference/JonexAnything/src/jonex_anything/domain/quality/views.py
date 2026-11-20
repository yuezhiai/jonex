"""切块侧指标的两个输入构造器（`CorpusItem` / `ChunkView`）——**全仓唯一一份实现**。

为什么住在生产（`src/jonex_anything/`）而不是评估台：离线评测台（`evals/run.py`）与
在线质检必须对同一份语料产出**逐值一致**的 `CorpusItem` / `ChunkView`（spec §7.1：
「复用同一函数，不重写」），而 `evals/` 在仓库根、**不随引擎打包**
（`pyproject.toml` 的 `packages = ["src/jonex_anything"]`）⇒ 容器里的生产代码 import
不到它。依赖方向本来就是 `evals → jonex_anything`：评估台**反向 import 本模块**，
构造逻辑只有这一份，漂移在结构上不可达（「两处各写一份、靠测试抓漂移」是本仓按
Important 缺陷处理的那类做法）。

⚠️ 三条**不许走样**的构造口径 —— 每条都是静默失效点（错了不报错，只给貌似合理的数）：

1. `text_level` **原样透传**原始 `content_list` item 的值，**不经任何归一**；
2. `span_refs`（`content` 坐标，每包重置）与 `source_refs`（源坐标，跨包不重置）
   **两条都要**、不可互换；
3. `block_indexes` 要**排除只进包头行的标题 span**（③ 的「上方标题」与 ④ 的层级
   计数都按它算）。

另有两支**同范围洗法**（`text_views` / `source_lengths`）—— 它们同样是「离线与在线
共用同一份变换」：`output_char_ratio` 要求分子分母**同范围**，两边各写一份洗法就会
「只洗一边、虚高 83% 且看不出来」（见 `text_views` 的 docstring）。

本模块是**纯构造**（与 `metrics.py` 同档：无 IO、无 DB、无网络）—— 读文件、跑提取器 /
切片器、出报告都是调用方（离线台 / 在线质检组装）的事。
"""

from __future__ import annotations

from collections.abc import Sequence

from jonex_anything.domain.chunk.text_packer import TEXT_PATH_TYPES
from jonex_anything.domain.chunk.text_rules import (
    build_repeat_index,
    is_heading_like,
    is_noise_block,
)
from jonex_anything.domain.quality.metrics import ChunkView, CorpusItem
from jonex_anything.domain.span.models import SpanRecord
from jonex_anything.storage.repository import ChunkInput


def corpus_items(content_list: list[dict]) -> list[CorpusItem]:
    """`content_list`（**原始 item**）→ 指标输入 A（`CorpusItem`）。

    建**两列**标题口径（列语义见 `metrics.truth_summary` / `TRUTH_MODELS`）：

    - **`regex_rule` 列**（`is_regex_heading`）：`is_heading_like` **且** 非噪声
      （`is_noise_block` + 全文档短块重复预扫 C3）—— 这是**甲阶段 T3 之前**切片器
      用的那道闸门，如今**只作旧规则对照**（不再与切片器同源，见下）。
      不过噪声这一关的短块（页码 `1`、幻灯片标签 `2.6`…）当年两个打包器都会丢弃、
      不可能出现在包头里，拿它当「应有的标题」会让 ③ 恒判错（计划原文的实现就是
      这样：`is_heading=bool(text) and is_heading_like(text)`）。
    - **`text_level` 列**：MinerU 对 `text` item 的原始标注（有值 ⇒ 标题）。
      与生产代码无关 —— 独立信号。语料没标时由 `truth_summary()` 报「不可用」，
      **不回落**到正则判据。

    ⚠️ **T3 起「同源」关系已经变了**：切片器的标题判据切到 `text_level` 真值
    （整篇无真值才回落正则，`text_packer._heading_of`），而 `regex_rule` 列仍是
    **当年那条正则**。故该列：① 不再是生产判据；② 不再因同源而「自证」——
    它现在只是一份**历史口径**，拿它与新切片器比会得到「大幅退步」的假象
    （实测 PPTX 语料：regex_rule 0.108 vs text_level 0.53 —— 前者是**旧闸门**的
    分数，不是本期改坏了的证据）。要判本期改得对不对，看 `text_level` 列。

    ⚠️ **2026-10-08：正则判据本身已修订**（sticky 包头污染修复：编号分支补
    「无换行 / 非句末符」两闸、中文冒号入句末符、`<|…|>` 占位符排除；见
    `text_rules.is_heading_like`）—— 本列引用的是共享函数、随之同步变化；
    与修复前跑出的历史数字（含上面的 0.108）不可直接比。

    ⚠️ **`text_level` 必须读原始 item，不许从 `SpanRecord` 造**：在线的
    `SpanRecord.text_level` 已被提取期 `_text_level_of` 归一（`0` / `-1` / `true` /
    字符串 → `None`），而本函数是**原样透传**（非整数标注由 `truth_summary()`
    计数报出，不在这里静默吃掉）⇒ 从 SpanRecord 造会让两口径对同一份语料差几项，
    **对齐测试永远过不了**（且那两把尺子各说各话，没有任何一侧会报错）。

    `reading_order` = **原始下标**（`enumerate(content_list)`，非 dict 项只跳过、
    留下的洞**保留**）—— 它是与 `SpanRecord` / `span_refs` 对齐的键，压缩序号会让
    两侧错位且不报错（同 `SpanDraft`「`reading_order` 允许有洞」的口径）。
    """
    repeat_index = build_repeat_index(
        (item.get("text") or "") for item in content_list
        if isinstance(item, dict) and item.get("type") in TEXT_PATH_TYPES
    )
    return [
        CorpusItem(
            reading_order=i,
            text=(item.get("text") or item.get("table_body") or ""),
            is_regex_heading=(
                bool(item.get("text"))
                and is_heading_like(item["text"])
                and not is_noise_block(item["text"], repeat_index)
            ),
            is_table=item.get("type") == "table",
            # 原样透传：非整数标注由 truth_summary 计数报出，不在这里静默吃掉
            text_level=item.get("text_level"),
            is_text_path=item.get("type") in TEXT_PATH_TYPES,
            is_heading_like=bool(item.get("text")) and is_heading_like(item["text"]),
        )
        for i, item in enumerate(content_list)
        if isinstance(item, dict)
    ]


def chunk_views(
    chunks: Sequence[ChunkInput], records: Sequence[SpanRecord]
) -> list[ChunkView]:
    """切片器产物（`ChunkInput`）+ 源 span（`SpanRecord`）→ 指标输入 B（`ChunkView`）。

    两条路各自只有一处调用：离线 = `evals/run.py::_run_b_chunks`，在线 = 质检组装
    （单元一 Task 8）—— 都走本函数。`records` 只用来构
    `reading_order → span_type` 的映射，供 `kind` 三分类（`span_type` 与 `content` /
    `spans` 一样是切片器已经写下的事实，这里只读、不重算）。

    逐 chunk 的搬运口径：

    - **包头**：`head_layout()` 切出 `heading` / `heading_full` / `body_start`。
    - **`block_indexes` 只算正文**：只渲染进包头（含溢出回退行）的标题 span 不算
      正文块（过滤处有理由）。
    - **`kind` 三分类**：该 chunk 引用的 `span_type` 全在 `TEXT_PATH_TYPES` →
      `"text"`；只有 `table` → `"table"`；其余 → `"contract"`（占位行）。无引用
      （空集）按文本路径论。
    """
    span_types = {r.reading_order: r.span_type for r in records}
    out: list[ChunkView] = []
    for c in chunks:
        # 包头行 / 截断时的完整包头 / 正文起始偏移（head_end）：只渲染进包头
        # （含溢出回退行）的标题 span 不算正文块，否则 ③ 的「上方标题」会把 chunk
        # 自己的标题排除、④ 会凭空多算一级。
        head, heading_full, head_end = head_layout(c.content)
        body_refs = [
            s for s in c.spans if s.text_end is None or s.text_end > head_end
        ]
        kinds = {span_types.get(s.reading_order) for s in c.spans} - {None}
        if kinds <= TEXT_PATH_TYPES:
            kind = "text"
        elif kinds == {"table"}:
            kind = "table"
        else:
            kind = "contract"
        out.append(
            ChunkView(
                content=c.content,
                heading=head,
                block_indexes=tuple(sorted({s.reading_order for s in body_refs})),
                # ⚠️ **两条引用通道，坐标系不同、消费方也不同**（`ChunkView` 的字段说明），
                # 同源同序、只换一对端点，别把其中一条改成另一条：
                #   `span_refs`   = `content` 坐标（原点 = 本包包头之后的 `body_base`，
                #                   **每包重置**）→ ⑤ `traceability_rate` 与 `body_coverage`。
                #   `source_refs` = **源 span 文本**坐标（跨包**不**重置）→ 只有
                #                   `content_coverage`（源侧覆盖率）。
                # 把 `span_refs` 换成源坐标会让第二包的 `source_start > len(content)`：
                # ⑤ 一次性报出成百条 `out_of_bounds`（读成「打包器偏移算错」），而
                # `body_coverage` 把那批区间丢进 `s < e` 过滤里**静默下沉** —— 两个
                # 后果方向相反、互相掩盖。故两条并存。
                # 两条都取 `c.spans`（含只渲染进包头行的标题 span）：`source_*` 的契约
                # 就是「属于该 span 的字符，**含被消费进包头行的标题字符**」
                # （`SpanRef` 的字段说明）—— 包头行也是产出，那些字符没丢。
                span_refs=tuple(
                    (s.reading_order, s.text_start, s.text_end) for s in c.spans
                ),
                source_refs=tuple(
                    (s.reading_order, s.source_start, s.source_end) for s in c.spans
                ),
                kind=kind,
                heading_full=heading_full,
                body_start=head_end,
            )
        )
    return out


def text_views(chunks: Sequence[ChunkView]) -> list[ChunkView]:
    """只留**文本路径**的 chunk（`kind == "text"`）—— 「同范围」契约的**唯一**落点。

    为什么这必须是**一份**实现：`output_char_ratio` 的分子**不按 `kind` 过滤**
    （它的 docstring 逐字写着这条调用契约），而分母（`source_lengths`）只放文本路径
    的源 span。只洗了那一边、这边原样传，表格 / 契约 chunk 的输出就会**只进分子、
    不进分母**：pptx 实测 33712/11279 = **2.99**，而对齐口径是 18348/11279 = 1.63
    —— **虚高约 83%**，且「pptx 明显 > PDF」这个预期结论照样成立，报告里看不出来。
    离线台与在线质检共用本函数 ⇒ 两边不可能各自洗成不同范围（模块头：构造逻辑
    只有一份，漂移在结构上不可达）。
    """
    return [c for c in chunks if c.kind == "text"]


def source_lengths(corpus: Sequence[CorpusItem]) -> dict[int, int]:
    """`reading_order → 源文本长度`，**只算文本路径**（`is_text_path`）。

    ⚠️ **口径不许走样**：口径 = **`TEXT_PATH_TYPES`（`it.is_text_path`）**——
    `pptx_1436` 上是 **1288 项 / 11279 字符**；**不是** `span_type == "text"` 那套
    （1282 项 / 11237 字符，差的 6 项是 `page_footnote`）。两个数按各自口径都能独立
    复现，**别拿 11237 去核 B 侧**（`metrics.content_coverage` 的 docstring 记着同一条）。
    为什么分母只算文本路径：表格 / 契约类按网格**重渲染**，「源长度」不是字符概念。

    它同时是 `content_coverage` 与 `output_char_ratio` 的分母 —— 后者的调用契约是
    **两边同范围**（配 `text_views`），范围口径在这里定一次、消费方不许再各写一份。
    """
    return {it.reading_order: len(it.text or "") for it in corpus if it.is_text_path}


def head_layout(content: str) -> tuple[str | None, str | None, int]:
    """切分包头：`(包头行, 截断时的完整包头, 正文起始偏移)`。

    **唯一来源**：A 臂（`evals/run.py::run_a`，旧打包器的近似回映）与 B 侧的
    `chunk_views` 都读它 —— `body_start` / `heading_full` 在别处各写一份就会漂移。

    **为什么需要这一刀**：包头超 8% 预算时按 spec §5.4 写死的形式截断成
    `【A / 关于…】`，同时把**完整包头**回退成正文首行（A 的 `_render_pack_head`
    与 B 的 `_render_head` 同约定、同形态）—— 于是 `lines[1]` 就是未截断的包头。
    ③ 拿它做精确比对，而不是拿截断行去 `split(" / ")`（那会把一个**正确**的长标题
    报成违规）。没有包头 / 未截断时第二项为 `None`。
    """
    lines = content.split("\n")
    if not lines or not lines[0].startswith("【"):
        return None, None, 0
    head_line = lines[0]
    body_start = len(head_line) + 1
    heading_full: str | None = None
    if head_line.endswith("…") and len(lines) > 1 and lines[1].endswith("】"):
        heading_full = lines[1]
        body_start += len(lines[1]) + 1
    return head_line, heading_full, body_start
