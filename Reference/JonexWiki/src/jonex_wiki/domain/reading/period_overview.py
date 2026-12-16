"""Prepare exact two-period totals and regional changes from one source table."""

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP, localcontext
import re

from jonex_wiki.domain.reading.source_table_observations import verified_source_table


_OVERVIEW_SCOPE = tuple(re.compile(pattern, re.IGNORECASE) for pattern in (
    r"概括|总结|综述|简述|变化|\b(?:summari[sz]e|summary|overview|compare|chang(?:e|ed|es))\b",
    r"总体|总量|整体|合计|\b(?:overall|total)\b",
    r"两(?:个|处)?(?:报告)?(?:区域|地区|分区)|\b(?:two|both) (?:reporting )?(?:regions|areas|districts)\b",
    r"原因|缘由|为何|为什么|\b(?:causes?|reasons?|why)\b",
))
_WIDER_SCOPE = re.compile(
    r"预测|估算未来|从图中|\b(?:forecast|predict|from the chart|across sources)\b", re.IGNORECASE,
)
_REGION = re.compile(r"(?:reporting\s+)?(?:region|area|district)|报告区域|区域|地区|分区|辖区", re.IGNORECASE)
_YEAR = re.compile(r"(?<!\d)[0-9]{4}(?!\d)")
_PERIOD = re.compile(r"([0-9]{4})\s*年?\s*[（(]([^()（）%‰]{1,24})[）)]")
_AMOUNT = re.compile(r"(?:0|[1-9][0-9]*|[1-9][0-9]{0,2}(?:,[0-9]{3})+)(?:\.[0-9]{1,6})?")
_OTHER_TABLE = re.compile(r"^[ \t]*\|[^\n]+\|[ \t]*$|<table\b", re.MULTILINE | re.IGNORECASE)
_TABLE_PREFIX = re.compile(r"^(?:table\s+\d+|表\s*\d+)[.．:：\s]+", re.IGNORECASE)
_TABLE_REGION_SUFFIX = re.compile(r"\s+(?:by|across) (?:reporting )?regions?$|\s*[（(]分区[）)]$", re.IGNORECASE)
# Explicit translations for narrow matching, with no unit-based guesses.
_MEASURES = tuple(re.compile(pattern, re.IGNORECASE) for pattern in (
    r"用电|耗电|电力消耗|\belectricity (?:use|usage|consumption)\b|\b(?:use|consumption) of electricity\b",
    r"天然气|燃气|\b(?:natural gas|gas (?:use|usage|consumption))\b",
    r"用水|耗水|\bwater (?:use|usage|consumption)\b",
    r"燃油|燃料消耗|\bfuel (?:use|usage|consumption)\b",
    r"排放量|温室气体|\b(?:emissions?|carbon footprint)\b",
))


def asks_for_period_overview(question):
    return not _WIDER_SCOPE.search(question) and all(pattern.search(question) for pattern in _OVERVIEW_SCOPE)


def _measure_matches(question, table_title, observation):
    if not isinstance(table_title, str) or not table_title or observation.split("\n", 1)[0].strip() != table_title:
        return False
    label = _TABLE_REGION_SUFFIX.sub("", _TABLE_PREFIX.sub("", table_title)).strip()
    registered = {index for index, pattern in enumerate(_MEASURES) if pattern.search(label)}
    requested = {index for index, pattern in enumerate(_MEASURES) if pattern.search(question)}
    if registered or requested:
        return len(registered) == 1 and requested == registered
    if re.search(r"[\u3400-\u9fff]", label):
        return len(label) >= 3 and label in question
    return len(label.split()) >= 2 and bool(re.search(r"(?<!\w)" + re.escape(label) + r"(?!\w)", question, re.I))


def _format_number(value):
    whole, decimal, fraction = format(value, ",f").partition(".")
    fraction = fraction.rstrip("0")
    return whole + decimal + fraction if fraction else whole


@dataclass(frozen=True)
class PeriodRow:
    label: str
    earlier: str
    later: str
    change: Decimal
    percent_change: Decimal


@dataclass(frozen=True)
class PeriodOverview:
    years: tuple[str, str]
    unit: str
    rows: tuple[PeriodRow, ...]
    evidence: dict[str, str]

    def render(self, question):
        earlier, later = self.years
        chinese = bool(re.search(r"[\u3400-\u9fff]", question))
        total = self.rows[-1]
        if chinese:
            def chinese_change(row):
                label = "下降" if row.change < 0 else "增加" if row.change > 0 else "持平"
                return (f"{label} {_format_number(abs(row.change))} {self.unit}"
                        f"（{_format_number(abs(row.percent_change))}%）" if row.change else label)

            regions = "，".join(
                f"{row.label} 从 {row.earlier} {self.unit} 变为 {row.later} {self.unit}，{chinese_change(row)}"
                for row in self.rows[:-1]
            )
            return (f"表中合计从 {earlier} 年的 {total.earlier} {self.unit} 变为 {later} 年的 "
                    f"{total.later} {self.unit}，{chinese_change(total)}。{regions}。")

        def english_change(row):
            if not row.change:
                return f"remained at {row.earlier} {self.unit}"
            label = "decreased" if row.change < 0 else "increased"
            return (f"{label} by {_format_number(abs(row.change))} {self.unit} "
                    f"({_format_number(abs(row.percent_change))}%), from {row.earlier} {self.unit} "
                    f"to {row.later} {self.unit}")

        regions = " and ".join(f"{row.label} {english_change(row)}" for row in self.rows[:-1])
        return f"From {earlier} to {later}, the reported total {english_change(total)}. {regions}."


def prepare_period_overview(ledger, path, text, question):
    proof = verified_source_table(ledger, ledger.source_paths[path], text)
    if not proof:
        return None
    entry, observation, offset, indexed_rows = proof
    if (not _measure_matches(question, entry["table"]["title"], observation)
            or _OTHER_TABLE.search(text[:offset]) or _OTHER_TABLE.search(text[offset + len(observation):])):
        return None
    rows = [row for _, row in indexed_rows]
    if len(rows) != 4 or len(rows[0]) != 3 or not _REGION.fullmatch(rows[0][0]):
        return None
    earlier, later = (_PERIOD.fullmatch(header) for header in rows[0][1:])
    if (not earlier or not later or earlier[1] >= later[1] or earlier[2] != later[2]
            or not set(_YEAR.findall(question)) <= {earlier[1], later[1]}):
        return None
    unit = earlier[2]
    if (unit != unit.strip() or not re.fullmatch(r"[^\W\d_][^\W\d_ ./°·]*", unit)
            or re.search(r"percentage|percent|百分点", unit, re.IGNORECASE)):
        return None

    labels = [row[0].casefold() for row in rows[1:]]
    if (not all(labels) or len(set(labels)) != 3 or labels[-1] not in {"total", "合计", "总计"}
            or any(len(label) > 40 or any(char in label for char in "<>[]`|") for label in labels)):
        return None
    amounts = [cell for row in rows[1:] for cell in row[1:]]
    if any(len(cell) > 16 or not _AMOUNT.fullmatch(cell) for cell in amounts):
        return None
    values = [tuple(Decimal(cell.replace(",", "")) for cell in row[1:]) for row in rows[1:]]
    if (any(not old for old, _ in values)
            or tuple(sum(column) for column in zip(*values[:-1], strict=True)) != values[-1]):
        return None

    comparisons = []
    with localcontext() as context:
        context.prec = 48
        for (label, old_text, new_text), (old, new) in zip(rows[1:], values, strict=True):
            change = new - old
            percent = (100 * change / old).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            comparisons.append(PeriodRow(label, old_text, new_text, change, percent))

    first_line = text.count("\n", 0, offset) + 1
    first_row, last_row = indexed_rows[0][0], indexed_rows[-1][0]
    evidence = {"path": path, "locator": f"lines {first_line + first_row}-{first_line + last_row}",
                "quote": "\n".join(observation.split("\n")[first_row:last_row + 1])}
    return PeriodOverview((earlier[1], later[1]), unit, tuple(comparisons), evidence)
