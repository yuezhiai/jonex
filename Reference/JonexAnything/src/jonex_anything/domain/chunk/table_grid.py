"""`table_body` HTML → 网格（spec §5.5 步骤 2-3）。

**用标准库 `html.parser`**，不引入解析依赖（全局约束里没有 bs4，也不打算加）。

**表头推断（有意简化）**：只做 0 / 1 级 —— 首行至少一格有字，且有字的格非纯数字、长度 ≤ 40
才判表头（空格不算违规：`<th></th>` 是合法表头占位）；不处理多行表头，也不抽 `notes`
（旧实现有，代价是复杂度）。判错的两个后果都可观测：
多行表头 → 首行进数据行；无表头表 → 列名全 `col_N` → 由 D18 例外兜住。

**表头推断要求行数 ≥ 2**：只有存在至少一个后续行时，才把首行当表头；否则首行**降为数据行**，
列名随之退化为 `col_N`。裁定接受这个代价 —— 那一行本来就是内容，不是列名。两条后果都被挡住：
单行表若被吞成表头，`data_rows` 为空 → 下游 `pack_table_spans` 静默地既不产 chunk、也不加任何
计数，却仍占一个 `table_idx`（**表格路径内**、空壳跳过之外的另一条**静默**有损路径）；若保留了首行、
却又拿它当列名，表头行与数据行会重发同一串文本 —— 正是 `col_N` 这个代价要避免的复读。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser

_HEADER_CELL_MAX_LEN = 40
_SPAN_MAX = 1000
_COL_PLACEHOLDER_RE = re.compile(r"col_\d+")

_TAG_TD, _TAG_TH, _TAG_TR = "td", "th", "tr"


@dataclass(frozen=True)
class TableGrid:
    header: list[str]
    data_rows: list[list[str]]
    n_cols: int
    header_inferred: bool
    has_named_columns: bool


class _Parser(HTMLParser):
    """只收集 `tr` / `td` / `th` 与文本；其余标签一律忽略。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[dict]] = []
        self._row: list[dict] | None = None
        self._cell: dict | None = None

    def _flush_cell(self) -> None:
        """把未闭合的格收进当前行。

        `</td>` 缺席时（截断、`<td>a<td>b`、`<td>a</tr>`）文本只能在这里救回来：
        否则会被下一个 `<td>` 覆盖、或被 `</tr>` 连行一起丢掉。
        """
        if self._cell is not None and self._row is not None:
            self._row.append(self._cell)
        self._cell = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == _TAG_TR:
            self._row = []
        elif tag in (_TAG_TD, _TAG_TH):
            self._flush_cell()  # 兄弟格抢先到达时，上一个未闭合的格先落行
            a = dict(attrs)
            self._cell = {
                "text": "",
                "colspan": _positive_int(a.get("colspan")),
                "rowspan": _positive_int(a.get("rowspan")),
            }

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell["text"] += data

    def handle_endtag(self, tag: str) -> None:
        if tag in (_TAG_TD, _TAG_TH):
            self._flush_cell()
        elif tag == _TAG_TR:
            self._flush_cell()  # 格子必须赶在收行之前落行，否则整行文字凭空消失
            if self._row is not None:
                self.rows.append(self._row)
            self._row = None

    def close(self) -> None:  # noqa: D102 —— 闭合未闭合的格与行（畸形 HTML）
        super().close()
        # 未闭合的 <td> 走不到 handle_endtag，文本得在这里收进行里；
        # 否则 `<table><tr><td>a` 这种被截断的表会被整表判空（返回 None）。
        self._flush_cell()
        if self._row:
            self.rows.append(self._row)
            self._row = None


def _positive_int(raw: str | None) -> int:
    """缺失/非数字按 1；再大的跨度也钳到 `_SPAN_MAX`。

    钳位必须在这里做（而不是 `_expand` 里）：`_expand` 在 `parse_table_body`
    的 try/except 之外，`colspan="99999999"` 会变成一次无界分配。
    """
    try:
        v = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 1
    return min(v, _SPAN_MAX) if v >= 1 else 1


def _expand(rows: list[list[dict]]) -> list[list[str]]:
    """colspan 右填（格内文本只放第一格）、rowspan 下填。"""
    out: list[list[str]] = []
    carry: dict[int, tuple[int, list[str]]] = {}

    for raw in rows:
        row: list[str] = []
        col = 0

        def flush_carry() -> None:
            nonlocal col
            while col in carry:
                remain, cells = carry[col]
                row.extend(cells)
                if remain - 1 > 0:
                    carry[col] = (remain - 1, cells)
                else:
                    del carry[col]
                col += len(cells)

        for cell in raw:
            flush_carry()
            text = " ".join(cell["text"].split())
            cells = [text] + [""] * (cell["colspan"] - 1)
            row.extend(cells)
            if cell["rowspan"] > 1:
                carry[col] = (cell["rowspan"] - 1, cells)
            col += len(cells)
        flush_carry()
        out.append(row)

    width = max((len(r) for r in out), default=0)
    for r in out:
        r.extend([""] * (width - len(r)))
    return out


def _looks_like_header(row: list[str]) -> bool:
    """空格不参与判定，但至少要有一格有字（`<th></th>` 是合法占位）。"""
    filled = [c.strip() for c in row if c.strip()]
    if not filled:
        return False
    for c in filled:
        if len(c) > _HEADER_CELL_MAX_LEN:
            return False
        if c.replace(",", "").replace(".", "").isdigit():
            return False
    return True


def parse_table_body(html: str) -> TableGrid | None:
    """HTML → `TableGrid`；没有可用行时返回 `None`。"""
    if not html or not html.strip():
        return None
    parser = _Parser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # noqa: BLE001 —— 畸形 HTML 不得让整批失败
        return None

    rows = [r for r in _expand(parser.rows)]
    if not rows or not any(any(c.strip() for c in r) for r in rows):
        return None

    if len(rows) > 1 and _looks_like_header(rows[0]):
        header_row, data_rows, inferred = rows[0], rows[1:], True
    else:
        # 表头推断要求 **行数 ≥ 2**：只有存在至少一个后续行时，才把首行当表头；否则
        # （单行表，或首行本就不像表头）首行一律降为数据行，列名退化为 `col_N`。
        # 吞掉单行表的首行 → `data_rows` 为空（下游零 chunk、零计数却占一个 `table_idx`）；
        # 留住首行却仍拿它当列名 → 表头行复读数据行。两条都按裁定挡掉。
        header_row, data_rows, inferred = [], rows, False

    n_cols = max(len(header_row), max((len(r) for r in data_rows), default=0))
    header = [
        (header_row[i].strip() if i < len(header_row) and header_row[i].strip() else f"col_{i}")
        for i in range(n_cols)
    ]
    has_named = any(not _COL_PLACEHOLDER_RE.fullmatch(h) for h in header)

    return TableGrid(
        header=header,
        data_rows=data_rows,
        n_cols=n_cols,
        header_inferred=inferred,
        has_named_columns=has_named,
    )
