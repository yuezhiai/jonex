# -*- coding: utf-8 -*-
"""[jonex] 表格可信度读取（阶段 0A）：xlsx / csv 原生读取 + 分级。

定位：`spreadsheet_normalizer` 负责「把 xlsx 渲染成与 MinerU 对齐的 table
item」，本模块负责「在渲染之前判断这张表能不能被可信地问数」。两者分开是
因为职责不同：前者改 HTML 文本（影响 RAG 检索），后者只产出可信度与结构
元数据（影响 RAG 证据块与临时轻量问表的准入），不改变解析产物。

可信度只有三档（方案 §4.3）：

- ``verified``：简单单表，可用于 RAG 证据块；阶段 0B 起可用于临时轻量问表。
- ``degraded``：结构或单位有疑点，RAG 只出摘要/风险提示，不索引行级内容。
- ``unsafe``：表头无法恢复或没有数据行，只保留文件说明。

一期只对 ``.xlsx`` / ``.csv`` 给 ``verified``；其他格式（PDF/Word/HTML
表格）一律 ``degraded`` —— 方案明确要求先安全降级，不追求还原。

判据刻意保守：拿不准就降级。降级的代价是「少答一个数值问题」，误判的
代价是「用错行错列的数据给出一个看起来可信的答案」。
"""
from __future__ import annotations

import csv
import io
import logging
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable, Optional

try:
    import openpyxl
except ImportError:  # pragma: no cover — 依赖缺失时 xlsx 整体降级
    openpyxl = None  # type: ignore[assignment]

from .spreadsheet_normalizer import render_cell

logger = logging.getLogger(__name__)

FIDELITY_VERIFIED = "verified"
FIDELITY_DEGRADED = "degraded"
FIDELITY_UNSAFE = "unsafe"

#: 阶段 0B 小表资格（方案 §4.3）。这里只用于分级，不用于执行。
MAX_SMALL_TABLE_ROWS = 500
MAX_SMALL_TABLE_COLS = 30
MAX_SMALL_TABLE_CELLS = 10_000

#: 单位词表：只做**识别**，不做换算。最长优先匹配（"亿元"先于"元"）。
_UNIT_TOKENS = (
    "亿元", "万元", "千元", "元", "亿", "万",
    "%", "％", "‰", "千分比", "百分点", "个百分点",
    "户", "人", "个", "笔", "倍", "次", "张", "台", "辆",
    "吨", "千克", "克", "平方米", "平方公里", "米", "公里",
    "天", "日", "月", "年",
)
_UNIT_RE = re.compile(
    "|".join(re.escape(token) for token in sorted(_UNIT_TOKENS, key=len, reverse=True))
)

_SUMMARY_LABELS = ("合计", "小计", "总计", "汇总", "共计", "total", "subtotal")
_NUMERIC_RE = re.compile(r"^[+-]?[\d,，]+(?:\.\d+)?%?$")


@dataclass(frozen=True)
class TableDocument:
    """一张表的可信度快照。

    ``rows`` / ``headers`` 是**渲染后**的字符串（与 spreadsheet_normalizer
    同口径），只用于结构判定，不进入问数结果。
    """

    source: str
    sheet_name: str
    table_index: int
    headers: list[str]
    rows: list[list[str]]
    header_levels: int
    merged_cells: list[dict] = field(default_factory=list)
    origin: dict = field(default_factory=dict)
    units: list[str] = field(default_factory=list)
    fidelity: str = FIDELITY_DEGRADED
    reasons: list[str] = field(default_factory=list)
    stats: dict = field(default_factory=dict)

    @property
    def answerable(self) -> bool:
        """是否允许进入 RAG 证据块（阶段 0A 的唯一用途）。"""
        return self.fidelity != FIDELITY_UNSAFE


def extract_units(texts: Iterable[str]) -> list[str]:
    """从表头/标题文本提取单位词（去重保序，最长优先）。"""
    seen: list[str] = []
    blob = "\n".join(str(text or "") for text in texts)
    for match in _UNIT_RE.finditer(blob):
        token = match.group(0)
        if token not in seen:
            seen.append(token)
    return seen


def _looks_numeric(value: str) -> bool:
    text = str(value or "").strip().replace(" ", "")
    if not text:
        return False
    return bool(_NUMERIC_RE.match(text))


def _has_numeric_column(rows: list[list[str]]) -> bool:
    """任一一列有 ≥2 个数值单元格即视为数值列（避免单例误判）。"""
    if not rows:
        return False
    width = max((len(row) for row in rows), default=0)
    for col in range(width):
        numeric = sum(
            1 for row in rows
            if col < len(row) and _looks_numeric(row[col])
        )
        if numeric >= 2:
            return True
    return False


def _has_summary_rows(rows: list[list[str]]) -> bool:
    """首列出现「合计/小计/总计/汇总」等标签即认为混入汇总行。"""
    for row in rows:
        if not row:
            continue
        label = str(row[0] or "").strip().lower()
        if any(token in label for token in _SUMMARY_LABELS):
            return True
    return False


def _ragged_rows(headers: list[str], rows: list[list[str]]) -> int:
    width = len(headers)
    return sum(1 for row in rows if len(row) != width)


def classify_table(
    *,
    source: str,
    headers: list[str],
    rows: list[list[str]],
    header_levels: int = 1,
    merged_cells: Optional[list[dict]] = None,
    units: Optional[list[str]] = None,
    extra_reasons: Optional[list[str]] = None,
) -> tuple[str, list[str]]:
    """纯函数：结构 + 单位 → ``(fidelity, reasons)``（方案 §4.3 初始资格）。"""
    normalized_headers = [str(h or "").strip() for h in (headers or [])]
    merged_cells = list(merged_cells or [])
    reasons: list[str] = list(extra_reasons or [])

    if source not in ("xlsx", "csv"):
        return FIDELITY_DEGRADED, reasons + ["non_native_format"]

    if not normalized_headers or all(
        not header or header.lower().startswith("col_")
        for header in normalized_headers
    ):
        return FIDELITY_UNSAFE, reasons + ["header_unrecoverable"]

    if not rows:
        return FIDELITY_UNSAFE, reasons + ["no_data_rows"]

    if header_levels > 1:
        reasons.append("multi_level_header")

    data_merges = [m for m in merged_cells if m.get("in_data")]
    if data_merges:
        reasons.append("merged_cells")

    if len(rows) > MAX_SMALL_TABLE_ROWS:
        reasons.append("row_limit")
    if len(normalized_headers) > MAX_SMALL_TABLE_COLS:
        reasons.append("col_limit")
    if len(rows) * len(normalized_headers) > MAX_SMALL_TABLE_CELLS:
        reasons.append("cell_limit")

    if _ragged_rows(normalized_headers, rows):
        reasons.append("ragged_rows")

    if _has_summary_rows(rows):
        reasons.append("summary_rows")

    if not (units or []) and _has_numeric_column(rows):
        reasons.append("unit_missing")

    # 判据之间有重叠时只保留一次（顺序稳定，便于前端与回归断言）。
    deduped = list(dict.fromkeys(reasons))
    if deduped:
        return FIDELITY_DEGRADED, deduped
    return FIDELITY_VERIFIED, []


def _trim_row(values: list[str]) -> list[str]:
    end = len(values)
    while end > 0 and not values[end - 1].strip():
        end -= 1
    return values[:end]


def _first_value_col(row_cells: list[Any]) -> Optional[int]:
    for cell in row_cells:
        if render_cell(cell).strip():
            return int(cell.column)
    return None


def _header_merge_origin_col(ws: Any, row_idx: int, first_col: int) -> int:
    """区域首行的列原点：首个非空列，以及与其相邻的横向合并空区的最左列。

    表头分组常写成「左侧合并空区 + 右侧置顶标签」（如 `A1:G1` 为空、
    `H1` 才写“综合排名及得分变动”）。这类横向合并空区里的列（营业部名称、
    所在省份等）必须留在区域内，否则整段丢列。只左扩与首列**相邻**的合并区，
    避免把隔着空列的远处合并标题拉进来。
    """
    origin = first_col
    merged_collection = getattr(ws, "merged_cells", None)
    merged_ranges = getattr(merged_collection, "ranges", None) or []
    candidates = sorted(
        (int(merged.min_col), int(merged.max_col))
        for merged in merged_ranges
        if int(merged.min_row) <= row_idx <= int(merged.max_row)
        and int(merged.max_col) < first_col
    )
    changed = True
    while changed:
        changed = False
        for min_col, max_col in candidates:
            if max_col >= origin - 1 and min_col < origin:
                origin = min_col
                changed = True
    return origin


def _sheet_regions(ws: Any) -> list[dict]:
    """把一个 sheet 按「全空行」切成连续区域（与 spreadsheet_normalizer 同规则）。"""
    regions: list[dict] = []
    current: list[tuple[int, int, list[str]]] = []

    def _flush() -> None:
        if current:
            regions.append({
                "start_row": current[0][0],
                "end_row": current[-1][0],
                "origin_col": current[0][1],
                "rows": [(row_idx, values) for row_idx, _, values in current],
            })
            current.clear()

    for row_cells in ws.iter_rows():
        values = _trim_row([render_cell(cell) for cell in row_cells])
        first_col = _first_value_col(row_cells)
        if first_col is None or not values:
            _flush()
            continue
        # 左端空列裁掉（区域列原点以**区域首行**的第一个非空列为准）。
        # ⚠ 不能逐行各裁各的：二级表头/首列为空的数据行会比表头少一截，
        # 后续按列索引对齐时整体左移（b1.xlsx 实测「分支机构」行把
        # 「本年」错位到第 0 列）。区域首行确定原点后，后续行缺的左端
        # 补空串、多出的左端裁掉。
        # 区域首行还要把横向合并空区纳入原点：只按首个非空列取原点会把
        # 「A1:G1 空 + H1 有标签」表头左侧的实际列整段丢掉。
        origin_col = (
            current[0][1] if current
            else _header_merge_origin_col(ws, int(row_cells[0].row), first_col)
        )
        values = values[first_col - 1:]
        if first_col > origin_col:
            values = [""] * (first_col - origin_col) + values
        elif first_col < origin_col:
            values = values[origin_col - first_col:]
        current.append((int(row_cells[0].row), origin_col, values))
    _flush()
    return regions


def _merged_cells_in_region(
    ws: Any, *, start_row: int, end_row: int, origin_col: int,
) -> list[dict]:
    """区域内的合并单元格 → 相对坐标 + 是否落在数据区。"""
    out: list[dict] = []
    for merged in ws.merged_cells.ranges:
        if merged.max_row < start_row or merged.min_row > end_row:
            continue
        if merged.max_col < origin_col:
            continue
        out.append({
            "row_start": int(merged.min_row - start_row),
            "row_end": int(merged.max_row - start_row),
            "col_start": int(merged.min_col - origin_col),
            "col_end": int(merged.max_col - origin_col),
            # 表头行（相对第 0 行）之后即数据区
            "in_data": int(merged.min_row - start_row) > 0,
        })
    return out


def _header_levels(region: dict, merged_cells: list[dict]) -> int:
    """表头层级粗判：表头行有跨列合并 / 二级表头 → 2，否则 1。

    只认「合并」这一确定性信号；不做 LLM 或启发式列名推断（那是
    table-grid-v2 L2 的职责，且本模块只用于降级判定，不用于修正数据）。
    """
    header_row = region["rows"][0][0]
    header_span = any(
        merged["row_start"] == 0 and merged["row_end"] == 0
        and merged["col_end"] > merged["col_start"]
        for merged in merged_cells
    )
    if header_span:
        return 2
    if len(region["rows"]) >= 3:
        second = region["rows"][1][1]
        first = region["rows"][0][1]
        # 第二行全是短文本、且与表头等宽，视为二级表头（保守：只在列数一致时认）
        if (
            second
            and len(second) == len(first)
            and all(0 < len(str(value).strip()) <= 10 for value in second)
            and not any(_looks_numeric(value) for value in second)
        ):
            return 2
    return 1


def _region_rows(region: dict) -> tuple[list[str], list[list[str]]]:
    headers = list(region["rows"][0][1])
    rows = [list(values) for _, values in region["rows"][1:]]
    return headers, rows


def _units_for_region(ws: Any, region: dict, headers: list[str]) -> list[str]:
    """单位只从表头 + 表格上方 3 行的说明文本提取（不猜数据行）。"""
    texts = list(headers)
    start_row = region["start_row"]
    for row_idx in range(max(1, start_row - 3), start_row):
        try:
            texts.extend(
                render_cell(cell) for cell in ws[row_idx]
            )
        except Exception:  # noqa: BLE001 — 说明行读取失败不影响表本身
            continue
    return extract_units(texts)


def read_xlsx_documents(file_path: str) -> list[TableDocument]:
    """读取 xlsx 的每张表（仅用于判定；解析产物仍由 normalizer 产出）。"""
    try:
        with open(file_path, "rb") as stream:
            return _read_xlsx_stream(stream, file_path)
    except Exception as exc:  # noqa: BLE001 — 判定失败一律降级，不阻断解析
        logger.warning("table_reader: xlsx 打开失败（%s）: %s", file_path, exc)
        return []


def _read_xlsx_stream(stream: Any, label: str) -> list[TableDocument]:
    """file-like（路径打开的文件或 BytesIO）→ TableDocument 列表。"""
    if openpyxl is None:
        return []
    try:
        # read_only=False：合并单元格与坐标只在正常模式下可靠。
        # 单文件 50MB 上限（方案 §11.1）下可接受；解析主轨仍用 read_only。
        wb = openpyxl.load_workbook(stream, data_only=True, read_only=False)
    except Exception as exc:  # noqa: BLE001 — 判定失败一律降级，不阻断解析
        logger.warning("table_reader: xlsx 打开失败（%s）: %s", label, exc)
        return []

    documents: list[TableDocument] = []
    try:
        for sheet_index, ws in enumerate(wb.worksheets):
            table_index = 0
            for region in _sheet_regions(ws):
                headers, rows = _region_rows(region)
                if not headers:
                    # 空区域不产生 table item（normalizer 也不会）。
                    continue
                # ⚠ 单行区域（标题/说明段）**保留**并计一个 table_index：
                # spreadsheet_normalizer 对每个「空行分隔区域」都产出一个
                # table item（含单行标题），索引按区域顺序递增。这里若跳过
                # 单行区域，后续数据表的 index 会整体前移，document_safe 下
                # 按 (sheet, table_idx) 对齐就会错位（实测：标题+表头两段时
                # 数据表被对到 unsafe 标题上，verified 行全被抑制）。
                # 单行区域 classify_table 会判 unsafe（no_data_rows），
                # 与 normalizer 那边「无数据行 → fallback text」一致。
                merged = _merged_cells_in_region(
                    ws,
                    start_row=region["start_row"],
                    end_row=region["end_row"],
                    origin_col=region["origin_col"],
                )
                units = _units_for_region(ws, region, headers)
                levels = _header_levels(region, merged)
                fidelity, reasons = classify_table(
                    source="xlsx",
                    headers=headers,
                    rows=rows,
                    header_levels=levels,
                    merged_cells=merged,
                    units=units,
                )
                documents.append(TableDocument(
                    source="xlsx",
                    sheet_name=str(ws.title or ""),
                    table_index=table_index,
                    headers=headers,
                    rows=rows,
                    header_levels=levels,
                    merged_cells=merged,
                    origin={
                        "sheet_index": sheet_index,
                        "row": region["start_row"],
                        "column": region["origin_col"],
                    },
                    units=units,
                    fidelity=fidelity,
                    reasons=reasons,
                    stats={
                        "row_count": len(rows),
                        "column_count": len(headers),
                        "cell_count": len(rows) * len(headers),
                    },
                ))
                table_index += 1
    except Exception as exc:  # noqa: BLE001 — 单 sheet 失败不拖垮全文档
        logger.warning("table_reader: xlsx 判定失败（%s）: %s", label, exc)
    finally:
        wb.close()
    return documents


def _decode_csv(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "gbk", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _csv_dialect(text: str) -> type[csv.Dialect] | csv.Dialect:
    sample = text[:65536]
    try:
        return csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        return csv.excel


def _read_csv_bytes(data: bytes, source_name: str) -> list[TableDocument]:
    text = _decode_csv(data)
    dialect = _csv_dialect(text)
    reader = csv.reader(text.splitlines(), dialect)
    raw_rows = [
        [str(cell).strip() for cell in row]
        for row in reader
    ]

    rows = [row for row in raw_rows if any(cell.strip() for cell in row)]
    if not rows:
        return []

    headers = _trim_row(rows[0])
    data_rows = [row[:len(headers)] if len(row) > len(headers) else row
                 for row in rows[1:]]
    units = extract_units(headers)
    fidelity, reasons = classify_table(
        source="csv",
        headers=headers,
        rows=data_rows,
        header_levels=1,
        merged_cells=[],
        units=units,
    )
    return [TableDocument(
        source="csv",
        sheet_name=Path(source_name).stem,
        table_index=0,
        headers=headers,
        rows=data_rows,
        header_levels=1,
        merged_cells=[],
        origin={"sheet_index": 0, "row": 1, "column": 1},
        units=units,
        fidelity=fidelity,
        reasons=reasons,
        stats={
            "row_count": len(data_rows),
            "column_count": len(headers),
            "cell_count": len(data_rows) * len(headers),
        },
    )]


def read_csv_documents(file_path: str) -> list[TableDocument]:
    """读取 csv 的单个连续表区域。"""
    try:
        return _read_csv_bytes(Path(file_path).read_bytes(), file_path)
    except Exception as exc:  # noqa: BLE001 — 判定失败一律降级
        logger.warning("table_reader: csv 读取失败（%s）: %s", file_path, exc)
        return []


class _HTMLTableParser(HTMLParser):
    """把解析产物里的 HTML 表格拆成行/单元格（含 rowspan/colspan）。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[dict]]] = []
        self._table_depth = 0
        self._table: list[list[dict]] = []
        self._row: list[dict] = []
        self._cell: Optional[dict] = None
        self._cell_depth = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "table":
            self._table_depth += 1
            if self._table_depth == 1:
                self._table = []
            return
        if self._table_depth != 1:
            return
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th"):
            values = dict(attrs)
            try:
                rowspan = max(1, int(values.get("rowspan") or 1))
            except (TypeError, ValueError):
                rowspan = 1
            try:
                colspan = max(1, int(values.get("colspan") or 1))
            except (TypeError, ValueError):
                colspan = 1
            self._cell = {"text": "", "rowspan": rowspan, "colspan": colspan}
            self._cell_depth = 1 if tag == "td" else 0
        elif tag == "br" and self._cell is not None:
            self._cell["text"] += "\n"
        elif self._cell_depth and tag in ("p", "div"):
            self._cell["text"] += "\n"

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "table":
            if self._table_depth == 1 and self._table:
                self.tables.append(self._table)
                self._table = []
            self._table_depth = max(0, self._table_depth - 1)
            return
        if self._table_depth != 1:
            return
        if tag in ("td", "th") and self._cell is not None:
            self._row.append(self._cell)
            self._cell = None
            self._cell_depth = 0
        elif tag == "tr" and self._row:
            self._table.append(self._row)
            self._row = []

    def handle_data(self, data):
        if self._cell is not None and self._table_depth == 1:
            self._cell["text"] += data


def _html_cell_text(value: str) -> str:
    return re.sub(r"[ \t ]+", " ", str(value or "")).strip()


def _html_table_grid(cells: list[list[dict]]) -> tuple[list[str], list[list[str]], list[dict]]:
    grid: list[list[Optional[str]]] = []
    merges: list[dict] = []
    for row_index, row in enumerate(cells):
        while len(grid) <= row_index:
            grid.append([])
        col = 0
        for cell in row:
            while col < len(grid[row_index]) and grid[row_index][col] is not None:
                col += 1
            text = _html_cell_text(cell.get("text"))
            rowspan = int(cell.get("rowspan") or 1)
            colspan = int(cell.get("colspan") or 1)
            for dr in range(rowspan):
                target_row = row_index + dr
                while len(grid) <= target_row:
                    grid.append([])
                for dc in range(colspan):
                    target_col = col + dc
                    while len(grid[target_row]) <= target_col:
                        grid[target_row].append(None)
                    if grid[target_row][target_col] is None:
                        grid[target_row][target_col] = text
                    if rowspan > 1 or colspan > 1:
                        merges.append({
                            "row": row_index,
                            "column": col,
                            "rowspan": rowspan,
                            "colspan": colspan,
                            "in_data": row_index > 0 or rowspan > 1,
                        })
            col += colspan
    if not grid:
        return [], [], []
    width = max(len(row) for row in grid)
    normalized = [
        [str(value or "") for value in row] + [""] * (width - len(row))
        for row in grid
    ]
    headers = _trim_row(normalized[0])
    rows = [
        row[:len(headers)] + [""] * max(0, len(headers) - len(row))
        for row in normalized[1:]
        if any(cell.strip() for cell in row)
    ]
    return headers, rows, merges


def read_html_table_documents(
    text: str, source_name: str,
) -> list[TableDocument]:
    """从解析产物的 HTML 表格构造 TableDocument（PDF/Word/PPT/Markdown）。"""
    parser = _HTMLTableParser()
    try:
        parser.feed(str(text or ""))
    except Exception as exc:  # noqa: BLE001
        logger.warning("table_reader: HTML 表格解析失败（%s）: %s", source_name, exc)
        return []
    documents: list[TableDocument] = []
    sheet = Path(source_name or "table").stem
    for table_index, cells in enumerate(parser.tables):
        headers, rows, merges = _html_table_grid(cells)
        if not headers or not rows:
            continue
        reasons = ["table_meta_missing"]
        if any(merge.get("in_data") for merge in merges):
            reasons.append("merged_cells")
        units = extract_units(headers)
        documents.append(TableDocument(
            source="table",
            sheet_name=sheet,
            table_index=table_index,
            headers=headers,
            rows=rows,
            header_levels=1,
            merged_cells=merges,
            origin={"sheet_index": 0, "row": 0, "column": 0},
            units=units,
            fidelity=FIDELITY_DEGRADED,
            reasons=reasons,
            stats={
                "row_count": len(rows),
                "column_count": len(headers),
                "cell_count": len(rows) * len(headers),
            },
        ))
    return documents


def read_table_documents(file_path: str) -> list[TableDocument]:
    """按扩展名分派；不支持的格式返回空列表（调用方按 degraded 处理）。"""
    suffix = Path(file_path).suffix.lower()
    if suffix == ".xlsx":
        return read_xlsx_documents(file_path)
    if suffix == ".csv":
        return read_csv_documents(file_path)
    return []


def read_table_documents_from_bytes(
    data: bytes, file_name: str,
) -> list[TableDocument]:
    """字节版读取（KB 侧从对象存储直接取原文件，不落临时文件）。"""
    suffix = Path(file_name or "").suffix.lower()
    try:
        if suffix == ".xlsx":
            return _read_xlsx_stream(io.BytesIO(data), file_name)
        if suffix == ".csv":
            return _read_csv_bytes(data, file_name)
    except Exception as exc:  # noqa: BLE001 — 判定失败按空表处理
        logger.warning(
            "table_reader: 字节读取失败（%s）: %s", file_name, exc,
        )
    return []


def documents_by_table_key(documents: list[TableDocument]) -> dict[tuple[str, int], TableDocument]:
    """按 (sheet_name, table_index) 建索引，供解析阶段与 table item 对齐。"""
    out: dict[tuple[str, int], TableDocument] = {}
    for document in documents:
        out[(document.sheet_name, document.table_index)] = document
    return out


__all__ = [
    "FIDELITY_DEGRADED",
    "FIDELITY_UNSAFE",
    "FIDELITY_VERIFIED",
    "MAX_SMALL_TABLE_CELLS",
    "MAX_SMALL_TABLE_COLS",
    "MAX_SMALL_TABLE_ROWS",
    "TableDocument",
    "classify_table",
    "documents_by_table_key",
    "extract_units",
    "read_csv_documents",
    "read_html_table_documents",
    "read_table_documents",
    "read_table_documents_from_bytes",
    "read_xlsx_documents",
]
