# -*- coding: utf-8 -*-
"""阶段 1.5：复杂表格的受控转换（发布前）。

一期发布只接受「单级稳定表头、无汇总行」的简单单表。真实报表常见
二级表头、合计行、宽表和缺失单位，本模块把这些**可确定修复**的结构
转成发布口径：

```text
二级表头 → 展平（分组标签跨合并单元格补齐，与二级表头拼接）
合计/小计行 → 默认剔除（可在转换预览里保留）
行列不齐 → 按表头宽度补齐/截断
列数/行数 → 使用发布容量（200 列 / 10 万行 / 500 万单元格），
            不再套用轻量问表的 30 列 / 500 行限制
单位 → 表头显式单位；同比/占比等比例列与人数列只给**建议**，
       发布前必须由转换预览确认（否则按缺单位阻断）
```

硬边界：三级以上表头、数据区合并、表头不可恢复、非原生格式仍拒绝；
所有转换写入 spec 的 `transformations`，进入 `build_spec_hash`，可追溯。
"""
from __future__ import annotations

import re
from typing import Any, Optional

from jonex_core.capability.atomic.rag.table_query import parse_decimal
from jonex_core.capability.atomic.rag.table_reader import (
    FIDELITY_DEGRADED,
    FIDELITY_UNSAFE,
    FIDELITY_VERIFIED,
    TableDocument,
    extract_units,
)

PUBLISH_MAX_ROWS = 100_000
PUBLISH_MAX_COLS = 500
PUBLISH_MAX_CELLS = 5_000_000

#: 转换可以修复的拒绝原因；其余（数据区合并、表头不可恢复等）仍阻断。
CONVERTIBLE_REASONS = frozenset({
    "multi_level_header", "summary_rows", "ragged_rows", "merged_cells",
    "col_limit", "row_limit", "cell_limit", "unit_missing",
    # 非 xlsx/csv 没有原生表格元数据：不是结构缺陷，从归一化网格起步
    # 再走受控转换/质量门禁即可。
    "table_meta_missing",
})

_SUMMARY_LABELS = ("合计", "小计", "总计", "汇总", "共计", "total", "subtotal")
_RATIO_HINTS = ("同比", "环比", "占比", "比例", "增速", "增长率", "变化率")
_COUNT_HINTS = (("人数", "人"), ("户数", "户"), ("客户数", "户"))
#: 括号里的单位优先（`收入（万元）`）；裸 `extract_units` 会把「人均」的
#: 「人」当成单位，必须先看括号。
_PAREN_UNIT = re.compile(r"[（(【\[][^）)】\]]{1,10}[）)】\]]")
_COLUMN_ROLES = ("dimension", "metric", "ignore")
_COLUMN_TYPES = ("text", "numeric")
_HEADER_SEP = " · "


class PublishTableError(Exception):
    """表格不满足发布口径；`reasons` 供预览/发布返回结构化原因。"""

    def __init__(self, code: str, message: str,
                 *, reasons: Optional[list[str]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.reasons = list(reasons or [])


def _clean(value: Any) -> str:
    return " ".join(str(value or "").split()).strip()


def _looks_numeric(value: Any) -> bool:
    return parse_decimal(value) is not None


def _infer_type(rows: list[list[str]], index: int) -> str:
    values = [
        str(row[index]) for row in rows
        if index < len(row) and str(row[index]).strip()
    ]
    if values and sum(1 for value in values if _looks_numeric(value)) >= max(
        2, len(values) // 2
    ):
        return "numeric"
    return "text"


def _fill_group_labels(headers: list[str], merged_cells: list[dict]) -> list[str]:
    """把第一行分组合并单元格的标签补到被合并的每一列。"""
    filled = list(headers)
    for merged in merged_cells or []:
        if not isinstance(merged, dict):
            continue
        if merged.get("row_start") != 0 or merged.get("row_end") != 0:
            continue
        try:
            start = int(merged.get("col_start"))
            end = int(merged.get("col_end"))
        except (TypeError, ValueError):
            continue
        label = _clean(filled[start]) if 0 <= start < len(filled) else ""
        if not label:
            continue
        for index in range(max(0, start), min(end, len(filled) - 1) + 1):
            if not _clean(filled[index]):
                filled[index] = label
    return filled


def _column_parts(top: str, sub: str) -> list[str]:
    parts: list[str] = []
    for text in (_clean(top), _clean(sub)):
        if text and (not parts or text != parts[-1]):
            parts.append(text)
    return parts


def _unit_in_parens(name: str) -> str:
    for match in _PAREN_UNIT.finditer(name):
        units = extract_units([match.group(0)])
        if units:
            return units[0]
    return ""


def suggest_unit(parts: list[str]) -> str:
    """列单位建议：比例类优先 `%`，其次括号单位，再退人名/户数。"""
    name = _HEADER_SEP.join(parts)
    sub = parts[-1] if len(parts) > 1 else ""
    if any(hint in sub for hint in _RATIO_HINTS):
        return "%"
    paren = _unit_in_parens(name)
    if paren:
        return paren
    units = extract_units([name])
    if units:
        return units[0]
    for keyword, unit in _COUNT_HINTS:
        if keyword in name:
            return unit
    return ""


def _dedupe(headers: list[str]) -> list[str]:
    seen: dict[str, int] = {}
    out: list[str] = []
    for index, header in enumerate(headers):
        name = _clean(header) or f"col_{index}"
        count = seen.get(name, 0) + 1
        seen[name] = count
        out.append(name if count == 1 else f"{name} ({count})")
    return out


def normalize_transform(raw: Any) -> dict:
    """转换覆盖参数归一；未知键丢弃，非法值 400。"""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise PublishTableError("invalid_transform", "转换参数必须是对象")
    out: dict = {}
    if "header_rows" in raw and raw.get("header_rows") is not None:
        try:
            header_rows = int(raw["header_rows"])
        except (TypeError, ValueError) as exc:
            raise PublishTableError(
                "invalid_transform", "header_rows 必须是 1 或 2") from exc
        if header_rows not in (1, 2):
            raise PublishTableError(
                "invalid_transform", "header_rows 必须是 1 或 2")
        out["header_rows"] = header_rows
    if "exclude_summary_rows" in raw:
        value = raw.get("exclude_summary_rows")
        if not isinstance(value, bool):
            raise PublishTableError(
                "invalid_transform", "exclude_summary_rows 必须是布尔值")
        out["exclude_summary_rows"] = value
    for key in ("preface_rows", "trim_top", "trim_bottom"):
        if key in raw and raw.get(key) is not None:
            try:
                value = int(raw[key])
            except (TypeError, ValueError) as exc:
                raise PublishTableError(
                    "invalid_transform", f"{key} 必须是非负整数") from exc
            if value < 0:
                raise PublishTableError(
                    "invalid_transform", f"{key} 必须是非负整数")
            out[key] = value
    if "description" in raw:
        out["description"] = _clean(raw.get("description"))[:1000]
    # transpose（2026-12-09）：横向表（指标在行、实体在列）→ 列转行。
    # 只做形状归一；列范围校验在 `transform_document`（需要文档实际宽度）。
    if "transpose" in raw and raw.get("transpose") is not None:
        value = raw.get("transpose")
        if not isinstance(value, dict):
            raise PublishTableError("invalid_transform", "transpose 必须是对象")
        plan: dict = {}
        for key in ("index_column", "start_column", "end_column",
                    "skip_rows", "column_names_row"):
            if key in value and value.get(key) is not None:
                try:
                    number = int(value[key])
                except (TypeError, ValueError) as exc:
                    raise PublishTableError(
                        "invalid_transform", f"transpose.{key} 必须是整数") from exc
                if number < 0:
                    raise PublishTableError(
                        "invalid_transform", f"transpose.{key} 必须是非负整数")
                plan[key] = number
        if "entity_name" in value:
            plan["entity_name"] = _clean(value.get("entity_name"))[:64] or "实体"
        names = value.get("column_names")
        if names is not None:
            if isinstance(names, dict):
                plan["column_names"] = {
                    str(key)[:128]: _clean(item)[:64]
                    for key, item in names.items() if _clean(item)
                }
            elif isinstance(names, list):
                plan["column_names"] = [_clean(item)[:64] for item in names]
            else:
                raise PublishTableError(
                    "invalid_transform", "transpose.column_names 必须是数组或对象")
        out["transpose"] = plan
    columns = raw.get("columns")
    if columns is not None:
        if not isinstance(columns, list):
            raise PublishTableError(
                "invalid_transform", "columns 必须是数组")
        normalized: list[dict] = []
        for item in columns:
            if not isinstance(item, dict):
                raise PublishTableError(
                    "invalid_transform", "columns 条目必须是对象")
            try:
                index = int(item.get("index"))
            except (TypeError, ValueError) as exc:
                raise PublishTableError(
                    "invalid_transform", "列覆盖项必须带整数 index") from exc
            if index < 0:
                raise PublishTableError(
                    "invalid_transform", "列覆盖项 index 必须是非负整数")
            entry: dict = {"index": index}
            if "name" in item:
                name = _clean(item.get("name"))[:128]
                if not name:
                    raise PublishTableError(
                        "invalid_transform", f"第 {index} 列显示名不能为空")
                entry["name"] = name
            if "unit" in item:
                entry["unit"] = _clean(item.get("unit"))[:64]
            if "type" in item:
                kind = str(item.get("type") or "").strip().lower()
                if kind not in _COLUMN_TYPES:
                    raise PublishTableError(
                        "invalid_transform", f"第 {index} 列类型只能是 text/numeric")
                entry["type"] = kind
            if "role" in item:
                role = str(item.get("role") or "").strip().lower()
                if role not in _COLUMN_ROLES:
                    raise PublishTableError(
                        "invalid_transform",
                        f"第 {index} 列角色只能是 dimension/metric/ignore")
                entry["role"] = role
            normalized.append(entry)
        out["columns"] = normalized
    return out


def _fill_merged_data(
    data: list[list[str]], merged_cells: list[dict], header_rows: int,
) -> int:
    """把数据区合并单元格按左上值填充到整个合并范围。

    报表里大量「同组多行」的纵向合并，不填就会得到空行/空值；横向合并
    按同一值展开（预览会展示展开结果，由管理员确认）。返回填充单元格数。
    """
    filled = 0
    for merged in merged_cells or []:
        if not isinstance(merged, dict) or merged.get("in_data") is not True:
            continue
        try:
            row_start = int(merged.get("row_start"))
            row_end = int(merged.get("row_end"))
            col_start = int(merged.get("col_start"))
            col_end = int(merged.get("col_end"))
        except (TypeError, ValueError):
            continue
        # 表头行（含二级表头）已由展平逻辑处理，这里只填数据行
        if row_start < header_rows:
            continue
        start = row_start - header_rows
        end = row_end - header_rows
        if start < 0 or start >= len(data):
            continue
        anchor = ""
        if col_start < len(data[start]):
            anchor = str(data[start][col_start] or "").strip()
        if not anchor:
            continue
        for row_index in range(start, min(end, len(data) - 1) + 1):
            row = data[row_index]
            for col_index in range(col_start, min(col_end, len(row) - 1) + 1):
                if not str(row[col_index] or "").strip():
                    row[col_index] = anchor
                    filled += 1
    return filled


_YEAR_TEXT = re.compile(r"^(19|20)\d{2}$")


def _suggest_preface_rows(document: TableDocument) -> int:
    """表格首行像标题/图例、下一行才像表头时，建议跳过 1 行。

    判据保守：首行**原始**非空单元格很少、下一行明显更完整，且原判定是单级表头。
    读取器会把空表头推断填充成“品类/列N”（`stats.inferred_headers`），这些
    推断值不能算作“表头已填满”——否则「标题行 + 列名行 + 年份二级表头」的
    报表会被误判为单级完整表头，标题行留在表头、年份语义整段丢失。
    """
    if int(document.header_levels or 1) != 1 or not document.rows:
        return 0
    width = len(document.headers)
    if width <= 0:
        return 0
    inferred = {
        int(index)
        for index in ((document.stats or {}).get("inferred_headers") or [])
        if str(index).isdigit() or isinstance(index, int)
    }
    header_filled = sum(
        1 for index, value in enumerate(document.headers)
        if _clean(value) and index not in inferred
    )
    first_filled = sum(1 for value in document.rows[0] if _clean(value))
    if (
        header_filled <= max(2, width // 3)
        and first_filled >= max(3, header_filled + 2)
        and first_filled >= max(3, width // 4)
    ):
        return 1
    return 0


def _suggest_header_rows(document: TableDocument, preface_rows: int) -> int:
    """跳过说明行后，下一行是多列年份 → 建议按二级表头展平。"""
    if preface_rows <= 0 or len(document.rows) <= preface_rows:
        return 0
    candidate = document.rows[preface_rows]
    years = sum(1 for value in candidate if _YEAR_TEXT.match(_clean(value)))
    non_empty = sum(1 for value in candidate if _clean(value))
    if years >= 2 and non_empty >= 2:
        return 2
    return 0


def _transpose_values(
    headers: list[str], rows: list[list[str]], plan: dict, applied: list[str],
) -> tuple[list[str], list[list[str]]]:
    """指标在行、实体在列 → 实体在行、指标在列。

    输入是**已展平表头/已剔汇总行**的数据区（`rows`）：`index_column` 是行标签
    （指标名），`start_column` 起每列是一个实体（分公司）。输出首列是实体名，
    其余列是指标名（原行标签），每行一个实体。
    """
    index_column = int(plan.get("index_column", 0))
    start_column = int(plan.get("start_column", 1))
    skip_rows = int(plan.get("skip_rows", 0))
    entity_name = str(plan.get("entity_name") or "实体")
    column_names = plan.get("column_names")
    data = [list(row) for row in rows[skip_rows:]]
    if not data:
        raise PublishTableError("no_data_rows", "转置前没有数据行")
    width = max((len(row) for row in data), default=0)
    if not 0 <= index_column < width:
        raise PublishTableError(
            "invalid_transform", "transpose.index_column 超出列范围")
    end_column = int(plan.get("end_column") or width)
    end_column = min(max(end_column, 0), width)
    if not index_column < start_column < end_column:
        raise PublishTableError(
            "invalid_transform",
            "transpose.start_column 必须大于 index_column 且小于 end_column")
    names_row = plan.get("column_names_row")
    if names_row is not None:
        try:
            names_row = int(names_row)
        except (TypeError, ValueError) as exc:
            raise PublishTableError(
                "invalid_transform",
                "transpose.column_names_row 必须是整数") from exc
        if not 0 <= names_row < len(data):
            raise PublishTableError(
                "invalid_transform",
                "transpose.column_names_row 超出数据行范围")
    metric_data = [
        row for index, row in enumerate(data) if index != names_row
    ]
    if not metric_data:
        raise PublishTableError("no_data_rows", "转置后没有指标行")
    metric_names = _dedupe([
        _clean(row[index_column]) if index_column < len(row) else ""
        for row in metric_data
    ])
    metric_names = [name or f"col_{index}" for index, name in enumerate(metric_names)]
    entity_indexes = list(range(start_column, end_column))
    names: list[str] = []
    names_source = data[names_row] if names_row is not None else []
    for order, column_index in enumerate(entity_indexes):
        header = _clean(headers[column_index]) if column_index < len(headers) else ""
        from_row = (
            _clean(names_source[column_index])
            if column_index < len(names_source) else ""
        )
        if isinstance(column_names, dict):
            name = str(column_names.get(header) or "").strip()
        elif isinstance(column_names, list) and order < len(column_names):
            name = str(column_names[order] or "").strip()
        else:
            name = ""
        names.append(name or from_row or header or f"col_{column_index}")
    out_rows = [
        [name] + [
            str(row[column_index]) if column_index < len(row) else ""
            for row in metric_data
        ]
        for name, column_index in zip(names, entity_indexes)
    ]
    applied.append(f"transpose:{len(entity_indexes)}")
    return [entity_name] + metric_names, out_rows


def _shared_prefix(values: list[str]) -> str:
    cleaned = [value for value in values if value]
    if not cleaned:
        return ""
    prefix = cleaned[0]
    for value in cleaned[1:]:
        while prefix and not value.startswith(prefix):
            prefix = prefix[:-1]
        if not prefix:
            break
    return prefix if len(prefix) >= 2 else ""


def suggest_transpose(document: TableDocument) -> dict:
    """识别「指标在行、实体在列」的横向表，给转换预览一个转置建议。

    真实报表经常多一层：指标名列之后还有一列「实体名行」（如 row3 的
    「合计 / 分公司01 / 分公司05 …」），再往后才是数值列。只按
    `start_column=1` 转置会把「合计」列当成实体、把实体名行当成指标，
    预览出来就是「实体=列2/列3…、组别=合计/分公司01…」。

    判据保守：找数据区里「大部分是非空文本、数值很少」的行作为
    `column_names_row`；从它之后找第一个数值列作为 `start_column`，跳过
    「合计/总计/汇总」列。返回
    `{suggested, index_column, start_column, end_column, column_names_row, entity_name}`。
    只建议、不自动转置 —— 由人在预览里确认 `transpose` 参数。
    """
    rows = [row for row in (document.rows or []) if row]
    headers = [str(header or "") for header in (document.headers or [])]
    if len(rows) < 2 or len(headers) < 3:
        return {"suggested": False}
    index_column = 0
    names_row: Optional[int] = None
    best_text = 0
    for row_index, row in enumerate(rows):
        values = [
            _clean(row[column])
            for column in range(index_column + 1, len(row))
        ]
        non_empty = [value for value in values if value]
        if len(non_empty) < max(2, int(len(values) * 0.5)):
            continue
        numeric = sum(1 for value in non_empty
                      if parse_decimal(value) is not None)
        if numeric > max(1, int(len(non_empty) * 0.2)):
            continue
        if len(non_empty) > best_text:
            best_text = len(non_empty)
            names_row = row_index
    data_rows = rows[(names_row + 1) if names_row is not None else 0:]
    if not data_rows:
        return {"suggested": False}
    width = max((len(row) for row in data_rows), default=0)
    last_column = 0
    for row in data_rows:
        for column in range(width):
            if column < len(row) and _clean(row[column]):
                last_column = max(last_column, column)
    if last_column <= index_column + 1:
        return {"suggested": False}
    start_column: Optional[int] = None
    for column in range(index_column + 1, last_column + 1):
        values = [
            _clean(row[column]) for row in data_rows
            if column < len(row) and _clean(row[column])
        ]
        if len(values) < 2:
            continue
        numeric = sum(1 for value in values if parse_decimal(value) is not None)
        if numeric < max(2, int(len(values) * 0.8)):
            continue
        # 「合计/总计/汇总」列不是实体列（合计行另行计算）。
        header = ""
        if (names_row is not None and names_row < len(rows)
                and column < len(rows[names_row])):
            header = _clean(rows[names_row][column])
        elif column < len(headers):
            header = _clean(headers[column])
        if any(label.casefold() in header.casefold()
               for label in _SUMMARY_LABELS):
            continue
        start_column = column
        break
    if start_column is None:
        return {"suggested": False}
    if names_row is not None:
        entity_values = [
            _clean(rows[names_row][column])
            for column in range(start_column, last_column + 1)
            if column < len(rows[names_row])
            and _clean(rows[names_row][column])
        ]
        return {
            "suggested": True,
            "index_column": index_column,
            "start_column": start_column,
            "end_column": last_column + 1,
            "column_names_row": names_row,
            # 显式实体名：转置时 `skip_rows` 会跳过实体名行，不能再靠
            # `column_names_row`（行索引会随 skip 偏移，容易错一行）。
            "column_names": entity_values,
            "entity_name": _shared_prefix(entity_values) or "实体",
        }
    # 没有明显的实体名行：退回「首列文本 + 其余列数值」的保守判断。
    numeric_columns = 0
    total_columns = 0
    for column in range(1, len(headers)):
        values = [
            _clean(row[column]) for row in rows
            if column < len(row) and _clean(row[column])
        ]
        if len(values) < 2:
            continue
        total_columns += 1
        numeric = sum(1 for value in values if parse_decimal(value) is not None)
        if numeric >= max(2, int(len(values) * 0.8)):
            numeric_columns += 1
    if total_columns < 2 or numeric_columns < max(
            2, int(total_columns * 0.8)):
        return {"suggested": False}
    return {
        "suggested": True,
        "index_column": 0,
        "start_column": 1,
        "end_column": last_column + 1,
        "entity_name": "实体",
    }


def transform_document(
    document: TableDocument,
    *,
    header_rows: int,
    exclude_summary_rows: bool = True,
    trim_top: int = 0,
    trim_bottom: int = 0,
    preface_rows: int = 0,
    description: str = "",
    transpose: Optional[dict] = None,
) -> tuple[TableDocument, dict]:
    """把二级表头/汇总行/行列不齐的表转成单级表；返回新文档与转换记录。"""
    if header_rows not in (1, 2):
        raise PublishTableError("header_levels_gt_2", "一期只支持 1~2 级表头")
    if preface_rows < 0:
        raise PublishTableError("invalid_transform", "preface_rows 不能为负")
    if preface_rows and preface_rows > len(document.rows):
        raise PublishTableError("no_data_rows", "跳过说明行后没有表头行")

    notes = ""
    if preface_rows:
        # 被跳过的标题/图例/说明行不能丢：拼成表说明，随 spec 落库，
        # 供数据资产列表、表注释和 Table 元数据实体使用。
        note_parts: list[str] = []
        for row in [document.headers] + list(document.rows[:preface_rows - 1]):
            for value in row or []:
                text = _clean(value)
                if text and text not in note_parts:
                    note_parts.append(text)
        notes = "；".join(note_parts)[:2000]
        headers = list(document.rows[preface_rows - 1])
        data = [list(row) for row in document.rows[preface_rows:]]
        merged_cells: list[dict] = []
        for merged in document.merged_cells or []:
            if not isinstance(merged, dict):
                continue
            try:
                row_start = int(merged.get("row_start")) - preface_rows
                row_end = int(merged.get("row_end")) - preface_rows
            except (TypeError, ValueError):
                continue
            if row_end < 0:
                continue
            merged_cells.append({
                **merged,
                "row_start": max(0, row_start),
                "row_end": row_end,
                "in_data": row_start > 0,
            })
    else:
        headers = list(document.headers)
        data = [list(row) for row in document.rows]
        merged_cells = list(document.merged_cells or [])

    if header_rows == 2 and not data:
        raise PublishTableError(
            "no_data_rows", "二级表头缺少表头第二行或数据行")

    top = _fill_group_labels(headers, merged_cells)
    if header_rows == 2:
        sub = list(data[0])
        data = data[1:]
    else:
        sub = []

    width = len(top)
    if len(sub) < width:
        sub.extend([""] * (width - len(sub)))
    parts_per_column = [
        _column_parts(top[index] if index < len(top) else "",
                      sub[index] if index < len(sub) else "")
        for index in range(width)
    ]
    headers = _dedupe([
        _HEADER_SEP.join(parts) if parts else f"col_{index}"
        for index, parts in enumerate(parts_per_column)
    ])

    applied: list[str] = []
    if preface_rows:
        applied.append(f"skip_preface_rows:{preface_rows}")
    if header_rows == 2:
        applied.append("flatten_header:2")
    merged_filled = _fill_merged_data(data, merged_cells, header_rows)
    if merged_filled:
        applied.append(f"fill_merged_cells:{merged_filled}")
    if trim_top:
        data = data[trim_top:]
        applied.append(f"trim_top:{trim_top}")
    if trim_bottom:
        data = data[:max(0, len(data) - trim_bottom)]
        applied.append(f"trim_bottom:{trim_bottom}")

    rows: list[list[str]] = []
    dropped_summary = 0
    ragged = 0
    for row in data:
        values = [str(value or "") for value in row]
        if exclude_summary_rows and values:
            first = _clean(values[0]).casefold()
            # 只认**前缀**：汇总行是“合计/小计/总计…”开头；“一、全收入（净）合计”
            # 这类指标名里带“合计”的行不是汇总行（b4 真机误删）。
            if any(first.startswith(label) for label in _SUMMARY_LABELS):
                dropped_summary += 1
                continue
        if len(values) != width:
            ragged += 1
            values = (values + [""] * width)[:width]
        rows.append(values)
    if dropped_summary:
        applied.append(f"drop_summary_rows:{dropped_summary}")
    if ragged:
        applied.append(f"normalize_ragged_rows:{ragged}")
    if not rows:
        raise PublishTableError(
            "no_data_rows", "转换后没有数据行（可能全部被汇总行过滤）")

    if transpose:
        # 转置作用于展平/剔汇总后的数据区；列名映射的键用**转置前**的表头。
        headers, rows = _transpose_values(headers, rows, transpose, applied)
        parts_per_column = [[header] for header in headers]
        width = len(headers)

    columns = []
    for index, parts in enumerate(parts_per_column):
        suggestions = suggest_unit(parts)
        columns.append({
            "index": index,
            "source_name": headers[index],
            "header_parts": parts,
            "suggested_unit": suggestions,
            "suggested_type": _infer_type(rows, index),
            "ratio_hint": bool(
                len(parts) > 1 and any(h in parts[-1] for h in _RATIO_HINTS)),
        })

    transformed = TableDocument(
        source=document.source,
        sheet_name=document.sheet_name,
        table_index=document.table_index,
        headers=headers,
        rows=rows,
        header_levels=1,
        merged_cells=[],
        origin=dict(document.origin or {}),
        units=[
            unit for unit in (suggest_unit(parts) for parts in parts_per_column)
            if unit
        ],
        fidelity=FIDELITY_VERIFIED,
        reasons=[],
        stats={
            "row_count": len(rows),
            "column_count": len(headers),
            "cell_count": len(rows) * len(headers),
        },
    )
    meta = {
        "applied": applied,
        "original_fidelity": document.fidelity,
        "original_reasons": list(document.reasons or []),
        "source_header_levels": int(document.header_levels or 1),
        "header_rows": header_rows,
        "preface_rows": preface_rows,
        "notes": notes,
        "description": str(description or notes or "").strip()[:1000],
        "exclude_summary_rows": bool(exclude_summary_rows),
        "dropped_summary_rows": dropped_summary,
        "ragged_rows_normalized": ragged,
        "columns": columns,
        # 转置参数必须随发布保存：否则“编辑转换”只看到 applied 里的
        # transpose:N，无法还原转置（横表会重新按未转置预览并读取失败）。
        "transpose": dict(transpose) if transpose else {},
    }
    return transformed, meta


def prepare_publish_document(
    document: TableDocument,
    raw_transform: Any = None,
    *,
    allow_transform: bool = True,
    max_rows: Optional[int] = None,
    max_cols: Optional[int] = None,
    max_cells: Optional[int] = None,
) -> tuple[TableDocument, dict, dict[int, dict], set[int]]:
    """校验 + 转换；返回 `(文档, 转换记录, 列覆盖, 比例列索引)`。

    `allow_transform=False`（自动发布）只接受本身已 verified 的表，
    不会替复杂表做静默转换。
    """
    overrides = normalize_transform(raw_transform)
    if not allow_transform:
        if document.fidelity != FIDELITY_VERIFIED:
            raise PublishTableError(
                "not_verified", "该表格未通过可信度检查，不能自动发布",
                reasons=list(document.reasons or []),
            )
        return document, {}, {}, set()

    if document.fidelity == FIDELITY_UNSAFE:
        raise PublishTableError(
            "table_unsafe", "该表格结构不安全，不能发布为数据资产",
            reasons=list(document.reasons or []),
        )
    blocking = set(document.reasons or []) - CONVERTIBLE_REASONS
    if blocking:
        raise PublishTableError(
            "unconvertible_table", "该表格包含一期无法转换的结构",
            reasons=sorted(blocking),
        )

    source_header_levels = int(document.header_levels or 1)
    if source_header_levels > 2:
        raise PublishTableError(
            "header_levels_gt_2", "一期只支持 1~2 级表头",
            reasons=["header_levels_gt_2"],
        )
    if "preface_rows" in overrides:
        preface_rows = int(overrides.get("preface_rows") or 0)
    else:
        # 首行像标题/图例时自动跳过；预览会展示结果，管理员可再改。
        preface_rows = _suggest_preface_rows(document)
    if "header_rows" in overrides:
        header_rows = int(overrides.get("header_rows") or 1)
    else:
        header_rows = (
            _suggest_header_rows(document, preface_rows)
            or max(source_header_levels, 1)
        )
    if header_rows > 2:
        raise PublishTableError(
            "header_levels_gt_2", "一期只支持 1~2 级表头",
            reasons=["header_levels_gt_2"],
        )

    need_transform = bool(
        overrides
        or document.fidelity != FIDELITY_VERIFIED
        or header_rows > 1
        or preface_rows > 0
    )
    if not need_transform:
        return document, {}, {}, set()

    transformed, meta = transform_document(
        document,
        header_rows=header_rows,
        exclude_summary_rows=bool(overrides.get("exclude_summary_rows", True)),
        trim_top=int(overrides.get("trim_top", 0)),
        trim_bottom=int(overrides.get("trim_bottom", 0)),
        preface_rows=preface_rows,
        description=str(overrides.get("description") or ""),
        transpose=overrides.get("transpose") or None,
    )

    row_count = len(transformed.rows)
    column_count = len(transformed.headers)
    row_limit = int(max_rows or PUBLISH_MAX_ROWS)
    col_limit = int(max_cols or PUBLISH_MAX_COLS)
    cell_limit = int(max_cells or PUBLISH_MAX_CELLS)
    if row_count > row_limit:
        raise PublishTableError(
            "row_limit", f"行数 {row_count} 超过发布上限 {row_limit}")
    if column_count > col_limit:
        raise PublishTableError(
            "col_limit", f"列数 {column_count} 超过发布上限 {col_limit}")
    if row_count * column_count > cell_limit:
        raise PublishTableError(
            "cell_limit", f"单元格数超过发布上限 {cell_limit}")

    column_overrides: dict[int, dict] = {}
    for item in overrides.get("columns") or []:
        column_overrides[int(item["index"])] = item

    ratio_indexes = {
        int(column["index"]) for column in meta["columns"]
        if column.get("ratio_hint")
        and "unit" not in column_overrides.get(int(column["index"]), {})
    }
    meta["unit_hint_required"] = sorted(ratio_indexes)
    return transformed, meta, column_overrides, ratio_indexes


FIDELITY_NORMALIZED = "normalized"


def converted_table_usable(
    document: TableDocument, meta: dict,
) -> tuple[bool, list[str]]:
    """转换后质量门禁：通过则 document_safe 视为 `normalized`。

    只做确定性检查；单位缺失仍是告警，不阻断。
    """
    if meta.get("error"):
        return False, [str(meta.get("error"))]
    if not document.headers or not document.rows:
        return False, ["no_rows_or_columns"]
    named = sum(
        1 for value in document.headers
        if str(value or "").strip()
        and not str(value).strip().lower().startswith("col_")
    )
    if named < max(1, len(document.headers) // 2):
        return False, ["header_too_sparse"]
    non_empty = sum(
        1 for row in document.rows
        if any(str(value or "").strip() for value in row)
    )
    if non_empty < max(1, len(document.rows) // 2):
        return False, ["rows_too_sparse"]
    if len(document.headers) > PUBLISH_MAX_COLS:
        return False, ["col_limit"]
    if len(document.rows) > PUBLISH_MAX_ROWS:
        return False, ["row_limit"]
    if len(document.headers) * len(document.rows) > PUBLISH_MAX_CELLS:
        return False, ["cell_limit"]
    return True, []


def assess_document_safe_table(
    document: TableDocument,
) -> tuple[str, TableDocument, dict]:
    """document_safe 的「先转换、后判定」：返回 `(fidelity, 文档, meta)`。

    - 原生 verified / unsafe 原样返回；
    - 其余先跑受控转换；转换后质量门禁通过 → `normalized`；
    - 转换失败/质量不足 → `degraded`，但**保留行内容**（由调用方加风险标注）。
    """
    if document.fidelity == FIDELITY_UNSAFE:
        return FIDELITY_UNSAFE, document, {}
    if document.fidelity == FIDELITY_VERIFIED:
        return FIDELITY_VERIFIED, document, {}
    try:
        prepared, meta, _overrides, _suppressed = prepare_publish_document(
            document, None,
        )
    except PublishTableError as exc:
        return FIDELITY_DEGRADED, document, {
            "error": exc.code,
            "reasons": exc.reasons,
        }
    usable, reasons = converted_table_usable(prepared, meta)
    if usable:
        return FIDELITY_NORMALIZED, prepared, meta
    meta = {**meta, "quality_reasons": reasons}
    return FIDELITY_DEGRADED, prepared, meta


__all__ = [
    "CONVERTIBLE_REASONS",
    "FIDELITY_NORMALIZED",
    "PUBLISH_MAX_CELLS",
    "PUBLISH_MAX_COLS",
    "PUBLISH_MAX_ROWS",
    "PublishTableError",
    "assess_document_safe_table",
    "converted_table_usable",
    "normalize_transform",
    "prepare_publish_document",
    "suggest_unit",
    "transform_document",
]
