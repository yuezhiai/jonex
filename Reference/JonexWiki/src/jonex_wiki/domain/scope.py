"""Shared inclusive calendar constraints. Unknown dimensions never prove identity."""
from __future__ import annotations

from calendar import monthrange
from datetime import date, timedelta
import re
import unicodedata

_DAY = re.compile(
    r"(?<![\d.￥¥$])(?:(?P<year>(?:19|20)\d{2})\s*[-/.年]\s*)?"
    r"(?P<month>1[0-2]|0?[1-9])\s*(?P<sep>[-/.]|月)\s*"
    r"(?P<day>3[01]|[12]\d|0?[1-9])(?P<suffix>日|号)?(?![\d.%元块])"
)
_END = re.compile(r"\s*(?:至|到|~|–|—|-|to)\s*(?:(\d{4})[年./-])?(?:(\d{1,2})[月./-])?(\d{1,2})(?:日|号)?(?![\d.%元])",re.I)
_PERIOD = re.compile(r"(?<!\d)(?:(19\d\d|20\d\d)\s*年?\s*)?(?:(1[0-2]|0?[1-9])月(?!\d)|第?([一二三四1-4])季度|Q([1-4])\b)", re.I)
_HALF = re.compile(r"(?<!\d)(?:(19\d\d|20\d\d)\s*年?\s*)?(上半年|下半年|H[12](?!\d))", re.I)
_EN_DAY = re.compile(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+"
                     r"(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+((?:19|20)\d\d))?\b",re.I)
_RELATIVE = {"昨天": -1, "今天": 0, "明天": 1, "后天": 2, "前天": -2}
_QUARTER = {"一": 1, "二": 2, "三": 3, "四": 4}


def calendar_ranges(text, *, table=False, today=None):
    """Return (optional year, first, last). Yearless comparisons use leap year 2000."""
    text = unicodedata.normalize("NFKC", text)
    occupied = set()
    until = 0
    for match in _DAY.finditer(text):
        if match.start() < until:
            continue
        year = int(match["year"]) if match["year"] else None
        if not year and not match["suffix"] and match["sep"] != "月":
            if table or (match["sep"] == "." and not re.search(
                    r"(?:日期|日程|时间|日历|星期|周[一二三四五六日]|号|当天|当日|至|到|—|~)", text)):
                continue
        try:
            first = last = date(year or 2000, int(match["month"]), int(match["day"]))
            end = _END.match(text, match.end())
            if end:
                y, m, d = end.groups()
                month = int(m or first.month)
                last = date(int(y or (first.year + (month < first.month))), month, int(d))
                if last < first:
                    continue
                until = end.end()
        except ValueError:
            continue
        occupied.add(match.start())
        yield year, first, last
    for match in _EN_DAY.finditer(text):
        from calendar import month_abbr
        year = int(match[3]) if match[3] else None
        try:
            day = date(year or 2000, list(month_abbr).index(match[1].title()), int(match[2]))
        except ValueError:
            continue
        yield year,day,day
    if table:
        return
    for match in _HALF.finditer(text):
        year = int(match[1]) if match[1] else None
        y = year or 2000
        first = 1 if match[2].lower() in ("上半年","h1") else 7
        yield year,date(y,first,1),date(y,first+5,monthrange(y,first+5)[1])
    for match in _PERIOD.finditer(text):
        if match.start() in occupied:
            continue
        year, month, quarter, q = match.groups()
        y = int(year or 2000)
        a = int(month) if month else (_QUARTER.get(quarter) or int(quarter or q)) * 3 - 2
        b = a if month else a + 2
        yield int(year) if year else None, date(y, a, 1), date(y, b, monthrange(y,b)[1])
    if today:
        for label, delta in _RELATIVE.items():
            if label in text:
                day = today + timedelta(days=delta)
                yield day.year, day, day
        for label, delta in (("上周",-1),("本周",0),("这周",0),("下周",1)):
            for occurrence in re.finditer(label + "([一二三四五六日天])?", text):
                start = today + timedelta(days=7 * delta - today.weekday())
                if occurrence[1]:
                    day = start + timedelta(days=min("一二三四五六日天".index(occurrence[1]),6))
                    yield day.year, day, day
                else:
                    yield start.year, start, start + timedelta(days=6)
        for label, delta in (("上季度",-1),("本季度",0),("下季度",1)):
            if label in text:
                y,q = divmod(today.year*4+(today.month-1)//3+delta,4)
                month = q*3+1
                yield y,date(y,month,1),date(y,month+2,monthrange(y,month+2)[1])
        for label, delta in (("上月", -1), ("本月", 0), ("下月", 1)):
            if label in text:
                y, m = divmod(today.year * 12 + today.month - 1 + delta, 12)
                yield y, date(y, m+1, 1), date(y, m+1, monthrange(y, m+1)[1])


def date_keys(text, *, table=False, today=None):
    """Compatibility keys for day lookup. Never materialize an unbounded range."""
    result = set()
    for year, first, last in calendar_ranges(text, table=table, today=today):
        days = (last-first).days
        if days > 366:
            continue
        for offset in range(days + 1):
            d = first + timedelta(days=offset)
            result.add((d.year if year else None, d.month, d.day))
    return result


def normalize_scope(fields):
    """Keep arbitrary domain keys. Ranges and exclusions retain their structure."""
    def value(item):
        if isinstance(item, str):
            return " ".join(unicodedata.normalize("NFKC", item).casefold().split())
        if isinstance(item, dict):
            return {k: value(v) for k, v in item.items()}
        if isinstance(item, (list, tuple)):
            return [value(v) for v in item]
        return item
    return {k: value(v) for k, v in fields.items() if v is not None and v != ""}


_ALIASES = {"区域":"地区","region":"地区","location":"地区","对象":"适用对象","audience":"适用对象",
            "适用范围":"范围","scope":"范围","condition":"条件","version":"版本","currency":"币种","unit":"单位","department":"部门",
            "role":"角色","channel":"渠道","product":"产品","model":"型号","timezone":"时区"}


def _dimensions(fields):
    result = {}
    for key,value in normalize_scope(fields).items():
        key = _ALIASES.get(key,key)
        result[key] = None if key in result and result[key]!=value else value
    return result


def _interval(a,b):
    # Closed by default. Open ends are explicit, so "older than 18" and
    # "18 and over" are distinguishable without inventing an epsilon.
    bounds = {"start","end","include_start","include_end"}
    if any(not {"start","end"}<=set(r)<=bounds for r in (a,b)):
        return "unknown"
    kind = type(a["start"])
    if kind not in (str,int,float,date) or any(type(r[x])!=kind for r in (a,b) for x in ("start","end")):
        return "unknown"
    if any(type(r.get(x,True)) != bool for r in (a,b) for x in ("include_start","include_end")):
        return "unknown"
    if kind == str:
        try:
            a,b = ({**r,"start":date.fromisoformat(r["start"]),"end":date.fromisoformat(r["end"])} for r in (a,b))
        except ValueError:
            return "unknown"
    def bounds_of(r):
        return (r["start"],not r.get("include_start",True)),(r["end"],r.get("include_end",True))
    (a1,a2),(b1,b2) = bounds_of(a),bounds_of(b)
    def empty(x,y):
        return x[0]>y[0] or (x[0]==y[0] and (x[1] or not y[1]))
    if empty(a1,a2) or empty(b1,b2):
        return "unknown"
    if empty(max(a1,b1),min(a2,b2)):
        return "disjoint"
    if (a1,a2)==(b1,b2):
        return "equal"
    if a1<=b1 and a2>=b2:
        return "contains"
    if b1<=a1 and b2>=a2:
        return "within"
    return "overlap"


def compare_scope(left, right):
    """Only an explicit contradiction excludes a candidate. Missing is not universal."""
    left, right = _dimensions(left), _dimensions(right)
    unknown = not left or left.keys() != right.keys()
    relations = set()
    for key in left.keys() & right.keys():
        a, b = left[key], right[key]
        for candidate,allowed in ((a,b),(b,a)):
            if isinstance(candidate,dict) and set(candidate)=={"exclude"} and isinstance(candidate["exclude"],list):
                if type(allowed) in (str,int,float) and allowed in candidate["exclude"]:
                    return "disjoint"
        if isinstance(a,list) and type(b) in (str,int,float):
            b = [b]
        if isinstance(b,list) and type(a) in (str,int,float):
            a = [a]
        if isinstance(a, list) and isinstance(b, list):
            if not a or not b or not all(type(x) in (str, int, float) for x in a + b):
                unknown = True
                continue
            x, y = set(a), set(b)
            if x.isdisjoint(y):
                return "disjoint"
            if x != y:
                relations.add("contains" if x > y else "within" if x < y else "overlap")
        elif isinstance(a,dict) and isinstance(b,dict):
            match = _interval(a,b)
            if match=="disjoint":
                return match
            if match=="unknown":
                unknown = True
            elif match!="equal":
                relations.add(match)
        elif a is None or b is None:
            unknown = True
        elif a == b:
            continue
        elif type(a) is type(b) and isinstance(a, (str, int, float)):
            return "disjoint"
        else:
            unknown = True
    if unknown:
        return "unknown"
    if len(relations) > 1:
        return "overlap"
    return next(iter(relations), "equal")


# These are preservation hints. A missing cue must not imply that a rule
# applies everywhere, and a phrase alone never authorizes a replacement.
_QUALIFIER_RES = (
    ("date", _DAY),
    ("period", _PERIOD),
    ("period", _HALF),
    ("date", _EN_DAY),
    ("exception", re.compile(r"(?:除外|除非|不含|不适用|排除|除(?!了)|except\b|excluding\b)[^，。；,\n]{1,48}", re.I)),
    ("threshold", re.compile(r"(?:至少|超过|不超过|不少于|小于|大于|低于|高于|[<>≤≥]=?)\s*-?\d+(?:\.\d+)?\s*[%\w]{0,4}")),
    ("amount", re.compile(r"(?<!\d)\d[\d,.]*\s*(?:亿|万|千)?(?:元|美元|欧元|人民币)")),
    ("unit", re.compile(r"(?<!\d)\d+(?:\.\d+)?\s*(?:公斤|千克|公里|毫升|平方米|人次|小时|分钟)")),
    ("period", re.compile(r"\b(?:1[89]|20)\d{2}\b(?:\s*(?:-|–|to|until)\s*(?:1[89]|20)\d{2})?")),
    ("percent", re.compile(r"(?<!\d)\d+(?:[.,]\d+)?\s?%")),
    ("amount", re.compile(r"(?:[$€£¥]|\b(?:USD|EUR|GBP|CNY|RMB|JPY)\b)\s?\d[\d,\.]*")),
    ("unit", re.compile(r"\b\d+(?:[.,]\d+)?\s?(?:kg|km|mi|m|ft|ha|acres?|tonnes?|t|MW|GW|kWh|MWh|bps)\b")),
)

_DIMENSION = re.compile(
    r"(?<![a-zA-Z])(?P<key>地区|区域|范围|适用对象|对象|适用范围|条件|版本|机构|部门|角色|产品|型号|渠道|币种|口径|单位|时区|场景|状态|有效期|"
    r"region|location|audience|scope|condition|version|currency|unit|department|role|channel|product|model|timezone)\s*[:=：]\s*"
    r"(?P<value>[^：:，。；,;|？?\n]{1,80})", re.I)


def explicit_scope(text):
    fields = {}
    for match in _DIMENSION.finditer(unicodedata.normalize("NFKC", text)):
        key = match["key"].casefold()
        value = match["value"].strip()
        if key in fields and fields[key] != value:
            fields[key] = None
        else:
            fields[key] = value
    return normalize_scope(fields)


def qualifiers(text, *, limit=16):
    text = str(text or "")
    hints = list(explicit_scope(text).items())[:limit]
    for kind, pattern in _QUALIFIER_RES:
        for match in pattern.finditer(text):
            hint = kind, " ".join(match.group(0).split())
            if hint not in hints:
                hints.append(hint)
            if len(hints) >= limit:
                break
        if len(hints) >= limit:
            break
    return [{"kind": kind, "value": value} for kind,value in hints[:limit]]


def dates_intersect(left, right):
    """A missing year may match a known year, never override a contradictory one."""
    days = {}
    for year, month, day in left:
        days.setdefault((month,day), set()).add(year)
    for year, month, day in right:
        if years := days.get((month,day)):
            if year is None or None in years or year in years:
                return True
    return False
