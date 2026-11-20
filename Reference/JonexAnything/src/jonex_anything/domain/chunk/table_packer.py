"""表格打包器（spec §5.5）。

公理：**行是语义原子，永不从行中间切**；行内唯一合法边界是 ` | `（单元格）。
索引口径（D16，写死）：row = **数据行**（表头不计），cell = colspan 展开后的**渲染格序号**，
均 0-based 右开。转 1-based 只发生在面向人的续段标记里。
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Sequence

from jonex_anything.domain.chunk.models import ChunkDraft, ChunkStats
from jonex_anything.domain.chunk.table_grid import TableGrid, parse_table_body
from jonex_anything.domain.span.models import SpanRecord
from jonex_anything.storage.repository import SpanRef

MARKDOWN_MAX_COLS = 6
CELL_SEP = " | "
_SELF_DESC_INFIX = ": "
_CELL_ROW_LEAD = "| "
_CELL_ROW_TAIL = " |"
DEFAULT_BUDGET = 1260
_TABLE_COLS_MAX = 60


def table_signature(doc_id: str, table_idx: int, header: Sequence[str]) -> str:
    """D17：`md5(f"{doc_id}|{table_idx}|{header}")[:8]`。

    不再是纯粹的表头指纹 —— 加 `doc_id` 与 `table_idx` 之后，跨文档同名表不再合并到
    同一个 Neo4j 节点（本体侧 `table_node_name` 只用 sig 造节点名，不带 doc 维度）。
    """
    raw = f"{doc_id}|{table_idx}|{'|'.join(header)}"
    return hashlib.md5(raw.encode()).hexdigest()[:8]


def _self_describing(grid: TableGrid) -> bool:
    """D18 的自描述形态：宽表（> 6 列）+ 存在具名列 → 逐格写成 `列名: 值`。"""
    return grid.n_cols > MARKDOWN_MAX_COLS and grid.has_named_columns


def _render_cell_row(values: Sequence[str]) -> str:
    return _CELL_ROW_LEAD + CELL_SEP.join(values) + _CELL_ROW_TAIL


def _render_row(grid: TableGrid, values: Sequence[str], *, start: int = 0) -> str:
    """渲染一行数据。

    D18：**列名全失效时不来自描述** —— 自描述形态（`col_0: v`）会命中检索侧
    `col_\\d+\\s*:` 的低质判据（命中 ≥4 且占具名键 ≥50%），于是「宽表 + 表头失效」的
    每一段都会被平台自己静默滤掉。回退 markdown 形态：数据照常保留，只不再产假列名键。
    """
    if _self_describing(grid):
        names = grid.header[start : start + len(values)]
        return CELL_SEP.join(
            f"{name}{_SELF_DESC_INFIX}{value}" for name, value in zip(names, values)
        )
    return _render_cell_row(values)


def _rendered_widths(
    grid: TableGrid, cells: Sequence[str], *, start: int = 0
) -> tuple[int, list[int]]:
    """`(行级固定开销, 每格真实渲染宽度)` —— 与 `_render_row` 的渲染形态同源。

    恒等式：`overhead + Σwidths + len(CELL_SEP) * (k - 1) == len(_render_row(...))`。
    切分预算只能按这里估：自描述形态每格还多出 `列名: `（一段多出 `Σlen(列名) + 2k`），
    按原始文本估宽会低估 → 切出来的段超预算（Finding 2）。
    """
    if _self_describing(grid):
        names = grid.header[start : start + len(cells)]
        return 0, [
            len(name) + len(_SELF_DESC_INFIX) + len(cell)
            for name, cell in zip(names, cells)
        ]
    return len(_CELL_ROW_LEAD) + len(_CELL_ROW_TAIL), [len(cell) for cell in cells]


def _group_key_column(rows: Sequence[Sequence[str]], n_cols: int) -> int | None:
    """自左至右第一个存在**连续重复值**的列（确定性规则，spec §5.5 步骤 5）。"""
    for c in range(n_cols):
        best = run = 1
        last = rows[0][c]
        for row in rows[1:]:
            value = row[c]
            if value and value == last:
                run += 1
                best = max(best, run)
            else:
                run = 1
            last = value
        if best >= 2:
            return c
    return None


def _continuation_marker(group_value: str | None, row_hint: int) -> str:
    """续段标记的**文本**（A13：其长度是段预算必须预留的字符数，两处同源）。

    面向人、用 1-based 行号：有分组值用 `（续：{值}）`，否则 `（续：第 N 行）`。
    `_segments`（预算预留）与 `_draft`（拼装）都从这里取 —— 分开写会静默分叉
    （标记改一处、记账不改 ⇒ 段超限卷土重来）。
    """
    return f"（续：{group_value}）" if group_value else f"（续：第 {row_hint} 行）"


def _segments(
    rows: Sequence[Sequence[str]],
    *,
    budget: int,
    prefix_len: int,
    render: Callable[[Sequence[str]], int],
) -> list[tuple[str | None, list[Sequence[str]], int, int]]:
    """切段：装到装不下为止，**但退回最后一个分组边界**；组自身超预算才在组内切。

    返回 `[(分组值, 行, row_start, row_end)]`，`row_*` 是**文档内的数据行下标**。
    """
    if not rows:
        return []
    key_col = _group_key_column(rows, max(len(r) for r in rows))
    out: list[tuple[str | None, list[Sequence[str]], int, int]] = []
    start = 0
    n = len(rows)

    while start < n:
        # 续段标记（第 2 段起）拼在 caption 行尾 ⇒ 是段内容的一部分，必须预留
        # （A13：段恒 ≤ budget）。首段（`start == 0`）无标记。取值与 `_draft` 同源：
        # 分组值 `rows[start][key_col]`、行号 `start + 1`。
        seg_prefix = prefix_len
        if start > 0:
            gv = rows[start][key_col] if key_col is not None else None
            seg_prefix += len(_continuation_marker(gv, start + 1))
        width = seg_prefix
        end = start
        last_boundary = start
        while end < n:
            cost = render(rows[end]) + 1
            if width + cost > budget:
                break
            width += cost
            end += 1
            if key_col is not None and end < n and rows[end][key_col] != rows[end - 1][key_col]:
                last_boundary = end

        if end == start:
            end = start + 1                      # 单行自身超预算 → 单独成段
        elif end < n and last_boundary > start:
            end = last_boundary                  # 分组边界优先
        group_value = rows[start][key_col] if key_col is not None else None
        out.append((group_value, list(rows[start:end]), start, end))
        start = end
    return out


def _split_row_by_cells(
    row: Sequence[str],
    *,
    prefix_len: int,
    budget: int,
    widths: Sequence[int],
    overhead: int,
    extra_first: int = 0,
    extra_rest: int = 0,
) -> list[tuple[list[str], int, int, bool]]:
    """单行超预算：按 ` | ` 边界切。返回 `[(格切片, cell_start, cell_end, 是否硬切)]`。

    `widths` / `overhead` 必须来自 `_rendered_widths`（与 `_render_row` 同源）：
    估算走的是**真实渲染**宽度，自描述形态的 `列名: ` 前缀已计入，切出来的段不会超预算。

    `extra_first` / `extra_rest`：本片的续段标记长度（A13）—— 首片与其余片可能不同
    （段 1 的首片无标记、其后各片有；调用方按 `continuation` 填）。**逐片**预留，
    不统一扣：统一扣会把首片的可用宽度也压掉，把本可按 ` | ` 切的格挤成硬切（有损）。

    **单个单元格自身超预算时才退化为字符硬切**：把该格按剩余预算切碎，碎片各自成段，
    并让它们的格区间**保持同一 `[i, i+1)`** —— 重叠是硬切的本质，不是 bug。
    硬切有损（该行已无法按锚点无损重建），故必须计数（`cells_hard_cut`）。
    ⚠ 该计数数的是**碎片段数**，不是单元格数：一个 400 字单元格在 budget=60 下报 11
    （实测）。评估台按这个口径读它。
    """
    cells = list(row)
    n = len(cells)
    # 每格的「非文本部分」：markdown 形态为 0，自描述形态为 `列名: ` 的长度 ——
    # 硬切时只有文本可切，这截前缀必须从可用预算里先扣掉。
    fixed = [w - len(c) for w, c in zip(widths, cells)]
    out: list[tuple[list[str], int, int, bool]] = []
    start = 0
    first_piece = True

    while start < n:
        room = max(
            1,
            budget - prefix_len - overhead - (extra_first if first_piece else extra_rest),
        )
        taken = 0
        width = 0
        while start + taken < n:
            cost = widths[start + taken] + (len(CELL_SEP) if taken else 0)
            if taken and width + cost > room:
                break
            width += cost
            taken += 1

        if taken == 1 and width > room:
            piece_len = max(1, room - fixed[start])
            piece = cells[start][:piece_len]
            cells[start] = cells[start][piece_len:]
            out.append(([piece], start, start + 1, True))
            first_piece = False
            if not cells[start]:
                start += 1                 # 该格切完了 → 下一格
            continue

        out.append((cells[start : start + taken], start, start + taken, False))
        first_piece = False
        start += taken
    return out


def _page_end_for(spans: Sequence[SpanRecord], index: int) -> int | None:
    """D21：后继**紧邻连续空壳** table span 的最大 `page_idx`；无空壳则 `None`（= 不写）。"""
    base = spans[index].page_idx
    end = base
    j = index + 1
    while j < len(spans):
        nxt = spans[j]
        if nxt.span_type != "table" or (nxt.text or "").strip():
            break
        if nxt.page_idx is not None:
            end = nxt.page_idx if end is None else max(end, nxt.page_idx)
        j += 1
    return end if end != base else None


def pack_table_spans(
    spans: Sequence[SpanRecord],
    *,
    doc_id: str,
    stats: ChunkStats,
    budget: int = DEFAULT_BUDGET,
) -> list[ChunkDraft]:
    """把表格类 span 打包成 chunk。

    **两种「不产 chunk」分开计**（spec 自己就把它们放在不同的小节里）：

    - `table_shells_skipped` = §5.5 步骤 1 的**空壳表**：`table_body` 键缺失 / 非字符串 /
      空串 —— MinerU 根本没给出文字。
    - `tables_unparsed` = §8「表格归一化失败」：`table_body` 有非空文本，但网格化后
      一行都解析不出来 —— **是我们的解析没吃下 MinerU 给的文字**。

    早期版本把两者合流进 `table_shells_skipped`。合流会让 P3 读不出该往哪边修：
    空壳是数据源限制（要 VLM 看图或 re-ingest），解析失败是解析器缺陷（改代码）。
    在已提交的三份语料上 `tables_unparsed` 恒为 0（6 个跳过的表**全是**键缺失），
    但计数口径不该靠「实测恰好没发生」来成立。

    ⚠ **空壳表与产块守卫挡下的版式类是两条 P3 原地补不回来的有损动作**（旧措辞写作
    「本层唯一的有损动作」，不成立）。下表列出的**四条**会丢内容的路径，**都已计数、可观测**，
    按「丢的内容还在不在投影里」分档（⚠️ **本表不声称穷举**：`file_source_degraded` 的
    240 字节降级链另有产地，见 `file_source.py` 的「四级降级链」）：

    | 有损路径 | 计数 | 丢的内容还在投影里吗 |
    | --- | --- | --- |
    | 空壳表跳过（本函数） | `table_shells_skipped` | **不在**（span 无 `text`，且没产出 chunk） |
    | 产块守卫挡下的版式类（`chunker`） | `chunk_emit_skipped_by_type` | **不在**（span 无 `text`，且没产出 chunk） |
    | 末尾标题丢弃（`text_packer`） | `trailing_headings_dropped` | 在（标题 span 行仍持有 `text`） |
    | 单元格硬切（本函数） | `cells_hard_cut` | 在（碎片段都产出了 chunk） |

    上表按**同一个判据**分档，「**不在**」那两行的共同形状是「上游没给出文字 + 本层没产出
    chunk 行」；`table_shells_skipped`（§5.5 步骤 1 的空壳表）与 `chunk_emit_skipped_by_type`
    （产块守卫）**都**满足它 ⇒ **本表四条里「行都不存在」的是这两条、不是一条**：P2 已把发号
    定稿，P3 只允许**原地改 content**，这两种被跳过的块**都没有行可以改**、span 里也没有文字
    —— 内容本来就不在投影里。（`tables_unparsed` 同样不产 chunk 行，但**不在本表**：那是
    **解析失败**、不是「有损动作」，且它的 `span.text` 非空 —— 内容还在投影里。）
    ⚠️ **但这两条的恢复路径不同**：**空壳表**可（尝试）走**既有手段** —— 重新入库一次
    （re-ingest），或让解析侧这次真的给出 `table_body`；**版式类这两条路都不通** —— 守卫
    规则 ① **无条件按类型挡**（`chunker.should_emit_chunk` 里 `span_type in LAYOUT_TYPES`
    那一支），而富化闸门
    `targets.MODALITY_CTYPES = {image, chart}`（`targets.py:42`）**不含这四类**
    （`TEXT_PATH_TYPES` 也不含，`text_packer.py:38`）⇒ **re-ingest 一遍这四类仍一条 chunk
    都不产，VLM 也碰不到它**。要恢复它只能动**产出层**：改守卫（规则 ① 不再按类型挡）或改
    `_text_of`（让四类带上文本）—— 且后者**还要连同守卫一起改**才算数（守卫只看类型，见
    `chunker.py` 里「**与 `_text_of` 修复解耦**」那条声明）⇒ **属另立任务**。
    见 JONEX_CHANGES.md「P2 的三条…」。
    """
    drafts: list[ChunkDraft] = []
    table_idx = 0

    for i, span in enumerate(spans):
        if span.span_type != "table":
            continue

        html = (span.text or "").strip()
        if not html:
            # §5.5 步骤 1：MinerU 没给出 table_body（实测 6 个全是键完全缺失）
            stats.table_shells_skipped += 1
            continue
        grid = parse_table_body(html)
        if grid is None:
            # §8：给了非空 HTML，却解析不出任何行
            stats.tables_unparsed += 1
            continue

        idx = table_idx
        table_idx += 1
        sig = table_signature(doc_id, idx, grid.header)
        if not grid.has_named_columns:
            stats.cols_unnamed += 1

        caption = f"表格明细：【表】{span.caption}" if span.caption else "表格明细：【表】"
        header_line = _render_cell_row(grid.header)
        cols = "\x1f".join(grid.header)
        # caption 行 + 表头行 + 两个换行：每段正文的固定前缀
        prefix_len = len(caption) + len(header_line) + 2

        def render(cells: Sequence[str], _grid: TableGrid = grid) -> int:
            return len(_render_row(_grid, cells))

        continuation = False
        for group_value, rows, row_start, row_end in _segments(
            grid.data_rows, budget=budget, prefix_len=prefix_len, render=render,
        ):
            seg_text = "\n".join([caption, header_line, *[_render_row(grid, r) for r in rows]])
            # 续段标记拼在 caption 行尾 ⇒ 是段/片内容的一部分（与 `_segments` 的预留、
            # `_draft` 的拼装同源）。本段带不带标记由 `continuation` 定；单行切分时
            # 首片随本段、其后各片恒为续段（切完一片 `continuation` 就翻真）。
            marker_len = len(_continuation_marker(group_value, row_start + 1))
            if len(seg_text) + (marker_len if continuation else 0) <= budget:
                drafts.append(
                    _draft(
                        span, len(drafts), seg_text, page_end=_page_end_for(spans, i),
                        table_idx=idx, table_sig=sig, table_cols=cols,
                        row_start=row_start, row_end=row_end,
                        cell_start=None, cell_end=None,
                        continuation=continuation, group_value=group_value,
                        row_hint=row_start + 1,
                    )
                )
                continuation = True
                continue

            # 单行段仍超预算 → 按单元格切（估宽与真实渲染同源，见 `_rendered_widths`）
            # ⚠ 前提：**多行段到不了这里** —— `_segments` 的预留（每行 +1、换行另计）
            # 保证多行段必过上一条外检。该前提一旦被改坏，本路径只切 `rows[0]`、
            # 会**静默丢掉 `rows[1:]`**（内容级损坏）⇒ 显式断言把静默变响亮
            # （独立评审 2026-10-10 Finding 2；数学论证见 `_segments` 注释）。
            assert len(rows) == 1, "片路径只处理单行段；多行段应在外检处通过"
            overhead, widths = _rendered_widths(grid, rows[0])
            # 片的续段标记逐片预留：本段是续段则首片也有，否则首片无、其后各片有。
            for cells, cell_start, cell_end, hard in _split_row_by_cells(
                rows[0], prefix_len=prefix_len, budget=budget,
                widths=widths, overhead=overhead,
                extra_first=marker_len if continuation else 0,
                extra_rest=marker_len,
            ):
                if hard:
                    stats.cells_hard_cut += 1
                text = "\n".join([caption, header_line, _render_row(grid, cells, start=cell_start)])
                drafts.append(
                    _draft(
                        span, len(drafts), text, page_end=_page_end_for(spans, i),
                        table_idx=idx, table_sig=sig, table_cols=cols,
                        row_start=row_start, row_end=row_end,
                        cell_start=cell_start, cell_end=cell_end,
                        continuation=continuation, group_value=group_value,
                        row_hint=row_start + 1,
                    )
                )
                continuation = True

    return drafts


def _draft(
    span: SpanRecord,
    sub_index: int,
    content: str,
    *,
    page_end: int | None,
    table_idx: int,
    table_sig: str,
    table_cols: str,
    row_start: int,
    row_end: int,
    cell_start: int | None,
    cell_end: int | None,
    continuation: bool,
    group_value: str | None,
    row_hint: int,
) -> ChunkDraft:
    """组装一个 `table_row` draft。续段标记只在这里加（面向人，用 1-based 行号）。"""
    if continuation:
        marker = _continuation_marker(group_value, row_hint)
        lines = content.split("\n")
        lines[0] = f"{lines[0]}{marker}"
        content = "\n".join(lines)

    return ChunkDraft(
        order_key=(span.reading_order, sub_index),
        content=content,
        fs_anchors={
            "page": span.page_idx,
            "page_end": page_end,
            "table_idx": table_idx,
            "table_sig": table_sig,
            "table_cols": table_cols[:_TABLE_COLS_MAX],
            "row_start": row_start,
            "row_end": row_end,
            "cell_start": cell_start,
            "cell_end": cell_end,
            "ctype": "table_row",
        },
        spans=(SpanRef(reading_order=span.reading_order, text_start=None, text_end=None),),
    )
