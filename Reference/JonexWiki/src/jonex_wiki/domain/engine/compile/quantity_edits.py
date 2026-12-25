"""Match a corrected, explicitly unit-labelled quantity to its cited source.

Scale conversion is exact. Never compare a bare numeral with a labelled amount
or infer a conversion rate, a reporting period or an omitted unit.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, localcontext
import re

_SCALES = {"": 0, "千": 3, "万": 4, "百万": 6, "千万": 7, "亿": 8, "十亿": 9,
           "万亿": 12, "thousand": 3, "million": 6, "billion": 9, "trillion": 12}
_UNITS = {
    "usd": ("US$", "USD", "美元", "$"), "eur": ("EUR", "欧元", "€"),
    "gbp": ("GBP", "英镑", "£"), "cny": ("CNY", "RMB", "人民币元", "人民币"),
    "jpy": ("JPY", "日元"), "hkd": ("HK$", "HKD", "港元"),
    "shares": ("shares", "股"), "people": ("people", "人"),
    "m": ("m", "米"), "km": ("km", "千米", "公里"), "kg": ("kg", "公斤", "千克"),
    "percent": ("%", "％"),
}
_DIMENSION = {name.casefold(): unit for unit, names in _UNITS.items() for name in names}


def _choices(names):
    return "(?:" + "|".join(re.escape(s) for s in sorted(names, key=len, reverse=True) if s) + ")"


_SCALE = _choices(_SCALES)
_UNIT = _choices(_DIMENSION)
_AMOUNT = re.compile(
    rf"(?<![A-Za-z0-9.,$+\-])(?P<prefix>{_UNIT})?[ \t]{{0,3}}"
    r"(?P<number>(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?)"
    rf"(?:[ \t]{{0,3}}(?P<scale>{_SCALE}))?(?:[ \t]{{0,3}}(?P<suffix>{_UNIT}))?"
    r"(?![0-9A-Za-z]|[.,]\d)", re.I,
)


@dataclass(frozen=True)
class Quantity:
    start: int
    end: int
    raw: str
    unit: str
    exponent: int
    amount: Decimal
    number_at: int
    number_end: int

    def render(self, value: Decimal) -> str:
        """Keep the source's spelling and scale, changing only the number."""
        with localcontext() as ctx:
            ctx.prec = 80
            number = value.scaleb(-self.exponent)
        original = self.raw[self.number_at:self.number_end]
        digits = max(len(original.partition(".")[2]), len(format(number, "f").partition(".")[2].rstrip("0")))
        rendered = format(number, ("," if "," in original else "") + f".{digits}f")
        return self.raw[:self.number_at] + rendered + self.raw[self.number_end:]


def quantities(text):
    for m in _AMOUNT.finditer(text):
        name = m["prefix"] or m["suffix"]
        if not name or (m["prefix"] and m["suffix"]) or len(m["number"]) > 48:
            continue
        start = m.start("prefix") if m["prefix"] else m.start("number")
        exponent = _SCALES[(m["scale"] or "").casefold()]
        unit = _DIMENSION[name.casefold()]
        if unit == "km":
            exponent += 3
            unit = "m"
        with localcontext() as ctx:
            ctx.prec = 80
            value = Decimal(m["number"].replace(",", "")).scaleb(exponent)
        yield Quantity(start, m.end(), text[start:m.end()], unit, exponent, value,
                       m.start("number")-start, m.end("number")-start)


def quantity_change(before, after):
    """Exactly one quantity changed, with unchanged surrounding wording."""
    if before == after or max(len(before), len(after)) > 8192:
        return None
    for left, right in zip(quantities(before), quantities(after)):
        if left.raw == right.raw:
            continue
        if (left.unit == right.unit and left.amount != right.amount
                and before[:left.start] == after[:right.start] and before[left.end:] == after[right.end:]):
            return left, right
        return None
    return None
