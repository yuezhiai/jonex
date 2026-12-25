"""Compare independently inserted statements, without inventing a source binding.

Only current article text can enter the public correction index. Decisions and
the exact spans used to apply them live in the private edit ledger.
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from decimal import Decimal

from jonex_wiki.kernel.errors import ConflictError, ValidationError

from .fact_comparison import norm
from .fact_decisions import HOLD, digest, issue, plain_value, record_action, remember

PREFIX = "authored_"
_UNITS = (r"工作日|自然日|天|小时|分钟|个月|次|人|美元|欧元|元|公斤|毫升|页|[%％]|"
          r"business days?|calendar days?|days?|hours?|minutes?|months?|pages?")
_ONES = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
_TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()
_WORDS = {w: n for n, w in enumerate(_ONES)}
_WORDS.update({word + ("-" + _ONES[i] if i else ""): 10 * n + i
               for n, word in enumerate(_TENS, 2) for i in range(10)})
_NUMBER = re.compile(
    r"(?<![\d.,零〇一二三四五六七八九十百千万])"
    r"(?:\b(?P<words>[a-z]{3,9}(?:-[a-z]{3,5})?)\s*\((?P<digits>\d{1,2})\)|"
    r"(?P<number>[+-]?\d{1,18}(?:,\d{3})*(?:\.\d+)?|[一二三四五六七八九]?十[一二三四五六七八九]?|[一二三四五六七八九]))"
    r"\s*(?:个\s*)?(?P<unit>" + _UNITS + r")(?![A-Za-z])", re.I)
_MODAL = re.compile(r"不允许|不可以|无需|必须|不得|允许|可以|禁止|\b(?:must not|cannot|can|may not|may|must)\b", re.I)
_FIELD = re.compile(r"[^:：，,]{2,80}[:：](?!\s*//)\s*([^:：，,]{1,80})")
_TITLE = re.compile(r"《[^》\n]{2,96}》")
_NUM = {s: str(i) for i, s in enumerate("零一二三四五六七八九")}
_POLARITY = {"不允许": "-", "不得": "-", "禁止": "-", "不可以": "-", "允许": "+", "可以": "+",
             "cannot": "-", "can": "+", "maynot": "-", "may": "+", "mustnot": "-", "must": "!"}


def _canonical(value, kind):
    if kind == "modal":
        return _POLARITY.get(norm(value), norm(value))
    if kind == "field":
        return norm(value)
    match = _NUMBER.fullmatch(value)
    raw = (match["number"] or match["digits"]).replace(",", "")
    if "十" in raw:
        tens, ones = raw.split("十")
        raw = _NUM.get(tens, "1") + _NUM.get(ones, "0")
    return Decimal(_NUM.get(raw, raw))


def _slot(sentence):
    numbers = list(_NUMBER.finditer(sentence))
    modals = list(_MODAL.finditer(sentence))
    if len(numbers) == 1:
        hit = numbers[0]
        # Keep a spelled-out number and its parenthetical digits in one
        # replaceable span, only when both spellings provably agree.
        if not hit["words"] or _WORDS.get(hit["words"].lower()) == int(hit["digits"]):
            yield *hit.span(), norm(hit["unit"]).removesuffix("s")
    if len(modals) == 1:
        yield *modals[0].span(), "modal"
    if not numbers and not modals and (match := _FIELD.fullmatch(sentence)):
        yield *match.span(1), "field"


def _statements(rows, articles):
    for row in rows:
        text, path = row["quote"], row["path"]
        if len(text) > 4096 or "](" in text or "|" in text or HOLD in text:
            continue
        for sentence in re.finditer(r"(?:[^。！？；;.\r\n]|\.(?!\s|$))+", text):
            raw = sentence[0].strip()
            if not 3 <= len(raw) <= 512:
                continue
            start = sentence.start() + sentence[0].index(raw)
            for a, b, unit in _slot(raw):
                frame = norm(raw[:a] + "…" + raw[b:]).strip(" .")
                if len(frame) < 3:
                    continue
                # Different articles need an explicit common authority.
                title = _TITLE.search(frame)
                scope = title[0] if title else path
                years = tuple(re.findall(r"\d{4}年", frame))
                at = start + a
                ident = digest([path, row["line"], at, text])
                yield (scope, years, unit), frame, {
                    "id": ident, "document_id": f"{articles[path][0][:120]} · 第 {row['line']} 行",
                    "source_path": path, "line": row["line"], "start": at, "unit": unit,
                    "original": raw[a:b], "left": raw[:a], "right": raw[b:],
                    "text": text, "span": [start, start + len(raw)], "row_id": row["id"],
                }


def _similar(scope, frame):
    """Bound comparisons to qualified clauses with the same non-numeric scope."""
    if not scope.startswith("《"):
        return set()
    text = re.sub(r"\d{4}年", "", frame.replace(scope, ""))
    if re.search(r"\d|[()]|除外|仅限|如果|地区|之前|之后|以下|以上|不超过|至少", text):
        return set()
    return set(zip(text, text[1:]))


def _clauses(text):
    # Seek the relatively rare separators. Matching a repeated alternative
    # on every character also allocates backtracking state for very long lines.
    left = 0
    for stop in re.finditer(r"[。！？；;]|\.(?=\s|$)", text):
        if stop.start() > left:
            yield left, text[left:stop.start()]
        left = stop.end()
    if left < len(text):
        yield left, text[left:]


def _counter_evidence(view, records, articles, groups, by_id):
    """Find direct counterexamples in the registered source of a newly stated fact.

    Read at most 8 documents and 4 MiB. Only direct links to the effective
    article count. A matching sentence with the value removed is required,
    including qualifiers, subject and units. Keep offsets into unmodified text.
    """
    from jonex_wiki.domain.reading.article_links import authored_link_targets

    if view is None or not groups:
        return {}
    pending = {x.get("source_id") for x in records.get("pending", [])}
    paths = set(view.list_entries("sources/articles/"))
    lookups = defaultdict(lambda: defaultdict(list))
    links = {}
    for (_, _, unit), clauses in groups.items():
        for frame, proofs in clauses.items():
            if len(frame) < 12 or unit == "field" or len(proofs) != 1:
                continue
            proof, = proofs
            row = by_id[proof["row_id"]]
            path = row["path"]
            if path not in links:
                links[path] = paths.intersection(authored_link_targets(path, articles[path][1]))
            # Avoid assigning a sentence to the wrong document in a synthesis.
            if len(links[path]) != 1 or len(row.get("source_ids", ())) != 1:
                continue
            sid, = row["source_ids"]
            if sid in pending or f"sources/articles/{sid}.md" not in links[path]:
                continue
            lookups[sid][unit, frame].append(proof)

    remaining = 4 * 1024 * 1024
    matches = defaultdict(list)
    for sid in sorted(lookups)[:8]:
        source = f"sources/articles/{sid}.md"
        if (view._dir / source).stat().st_size > remaining:
            continue
        raw = view.read_bytes(source)
        remaining -= len(raw)
        text = raw.decode()
        # Every matching frame contains its literal left and right halves.
        # Most edits touch one or two facts. Reject unrelated clauses before
        # running value extraction, without excluding line-wrapped PDF text.
        anchors = {max(frame.split(norm("…")), key=len) for _, frame in lookups[sid]}
        fast = len(anchors) <= 12 and all(anchors)
        # Line breaks inside a PDF sentence are layout. Preserve them in the
        # citation, normalize only for matching. Do not join separate sentences.
        for offset, clause in _clauses(text):
            value = clause.strip()
            if not 12 <= len(value) <= 1024 or "|" in value or "](" in value or HOLD in value:
                continue
            if fast:
                normalized = norm(value)
                if not any(part in normalized for part in anchors):
                    continue
            start = offset + clause.index(value)
            for a, b, unit in _slot(value):
                if unit == "field":
                    continue
                frame = norm(value[:a] + "…" + value[b:]).strip(" .")
                for proof in lookups[sid].get((unit, frame), ()):
                    hits = matches[proof["id"]]
                    if len(hits) >= 2:
                        continue
                    hits.append(dict(id=digest([sid, start, value]), document_id=sid, source_id=sid,
                                     source_path=source, start=start + a, unit=unit, original=value[a:b],
                                     left=value[:a], right=value[b:], text=value, span=[0, len(value)],
                                     origin_start=start, line=None, manual=False,
                                     coordinate=f"字符 {start}–{start + len(value)}"))
    # Repetition under different headings can be a real change of scope.
    return {key: values[0] for key, values in matches.items() if len(values) == 1}


def index_conflicts(records, rows, articles, view=None):
    """Replace only the authored subset of the ledger, including on rebase."""
    reviews = records.setdefault("reviews", {})
    saved = records.setdefault("source_decisions", {})
    groups = defaultdict(dict)
    for scope, frame, proof in _statements(rows, articles):
        groups[scope].setdefault(frame, []).append(proof)
    live = set()
    by_id = {row["id"]: row for row in rows}
    counters = _counter_evidence(view, records, articles, groups, by_id)
    for scope, clauses in groups.items():
        # Exact grouping is linear. Fuzzy comparisons are optional and
        # bounded even if an editor pastes thousands of clauses.
        candidates = []
        for frame, proofs in sorted(clauses.items()):
            grams = _similar(scope[0], frame) if scope[2] not in ("modal", "field") else set()
            if len(grams) >= 8 and len(clauses) <= 64:
                related = [f for f, g in candidates if len(g & grams) >= max(8, .55 * min(len(g), len(grams)))]
                if len(related) == 1:
                    clauses[related[0]].extend(proofs)
                    proofs.clear()
                    continue
                candidates.append((frame, grams))
        for frame, evidence in clauses.items():
            counter = counters.get(evidence[0]["id"]) if len(evidence) == 1 else None
            if counter:
                evidence = [*evidence, counter]
            if len({_canonical(e["original"], e["unit"]) for e in evidence}) < 2:
                continue
            key = PREFIX + digest([scope, frame])
            live.add(key)
            # A revision identifier changes even for an unrelated edit.
            # Keep the digest bound to the actual statement and coordinates.
            row_ids = {e["id"]: e.pop("row_id") for e in evidence if "row_id" in e}
            title = evidence[0]["left"] + "…" + evidence[0]["right"]
            case = issue(key, "sources", "人工修订待核 · " + title[:140], evidence, current=HOLD,
                         message=("人工描述与关联文档中的原句不同。请核对适用条件，裁决只修改 Wiki。"
                                  if counter else "两处或以上人工描述可能不一致。请核对条件和原文，未裁决时问答保留不同说法。"))
            prior = saved.get(key)
            if prior and prior["digest"] == case["digest"]:
                reviews.pop(key, None)
                continue
            saved.pop(key, None)
            remember(records, case)
            for e in evidence:
                if e is counter:
                    continue
                link = {"id": key, "span": e["span"]}
                if counter:
                    link["counter"] = {"source": counter["source_id"], "start": counter["origin_start"],
                                       "length": len(counter["text"]), "digest": digest(counter["text"])}
                by_id[row_ids[e["id"]]].setdefault("disputes", []).append(link)
    for items in (reviews, saved):
        for key in list(items):
            if key.startswith(PREFIX) and key not in live:
                items.pop(key)


def resolve(records, command, actor, bodies):
    """Return edits anchored to the original lines. Never project them onto uploaded sources."""
    key, action = command["id"], command["action"]
    reviews = records["reviews"]
    saved = records.setdefault("source_decisions", {})
    case = (saved if action == "follow" else reviews).get(key)
    if not actor or not case or command.get("digest") != case["digest"]:
        raise ConflictError("修订依据已变化，请刷新后重新核对")
    reason = str(command.get("reason") or "").strip()
    value = str(command.get("value") or "").strip()
    if len(reason) > 1000 or len(value) > 128 or not plain_value(value):
        raise ValidationError("请填写有效的核对内容")
    evidence = case["evidence"]
    if action == "follow":
        saved.pop(key)
        if key.startswith("semantic_"):
            reviews[key] = {**case, "state": "open", "current": HOLD}
    elif action == "defer":
        case["state"] = "deferred"
    elif action == "independent":
        saved[key] = {**case, "state": "active", "current": "分别适用"}
        reviews.pop(key)
    elif action in ("source", "replace", "coexist"):
        if action == "source":
            value = next((e["original"] for e in evidence if e["id"] == command.get("evidence_id")), "")
            if key.startswith("semantic_"):
                # A PDF's physical line breaks are not article paragraphs.
                # Keep the exact source evidence in the ledger and citations.
                value = re.sub(r"\s*[\r\n]+\s*", " ", value)
                if not plain_value(value) or re.match(r"(?:[#>*+-]\s|!?\[|\d+[.)]\s)", value):
                    raise ValidationError("原句含有特殊标记，请直接在 Wiki 中修订")
        counter = next((e for e in evidence if e.get("manual") is False), None)
        if counter and action == "coexist":
            raise ValidationError("请直接在 Wiki 中补充适用条件，来源原句不参与改写")
        if counter and action == "source" and value and command["evidence_id"] != counter["id"]:
            saved[key] = {**case, "state": "active", "current": value}
            reviews.pop(key)
            record_action(records, case, actor, action, value, reason)
            return []
        conditions = command.get("conditions") or {}
        if action == "coexist":
            if (not isinstance(conditions, dict) or set(conditions) != {e["id"] for e in evidence}
                    or any(not isinstance(s, str) or not s.strip() or len(s) > 160 or not plain_value(s)
                           or re.search(r"[\r\n。；|]", s) for s in conditions.values())
                    or len({norm(s) for s in conditions.values()}) != len(evidence)):
                raise ValidationError("请逐条填写不同的适用条件")
        elif not value or re.search(r"[\r\n|]", value):
            raise ValidationError("请选择有效依据或更正值")
        elif evidence[0]["unit"] != "field" and not any(
                a == 0 and b == len(value) and unit == evidence[0]["unit"] for a, b, unit in _slot(value)):
            raise ValidationError("更正值必须保留同一种单位或约束类型")
        patches = []
        pages = {}
        verified = set()
        # Apply from right to left so offsets remain exact even for
        # multiple statements in the same paragraph.
        for e in sorted(evidence, key=lambda item: item["start"], reverse=True):
            if e is counter:
                continue
            path, line = e["source_path"], e["line"]
            original = e["original"]
            revised = value if action != "coexist" else f"（{conditions[e['id']].strip()}）{original}"
            if original == revised:
                continue
            if path not in bodies:
                raise ConflictError("文章已变化，请刷新后核对")
            if path not in pages:
                pages[path] = bodies[path].splitlines(keepends=True)
            lines = pages[path]
            if not 1 <= line <= len(lines) or ((path, line) not in verified and lines[line - 1].strip() != e["text"]):
                raise ConflictError("原句已变化，请刷新后核对")
            verified.add((path, line))
            text = lines[line - 1]
            pos = len(text) - len(text.lstrip()) + e["start"]
            if text[pos:pos + len(original)] != original:
                raise ConflictError("修订位置已变化")
            lines[line - 1] = text[:pos] + revised + text[pos + len(original):]
            # Preserve provenance without adding markup to the edited text.
            # Never let a quote inside a larger conditional stand for the whole line.
            if (counter and action == "source" and command["evidence_id"] == counter["id"]
                    and lines[line - 1].strip().rstrip("。.!?！？") == revised.rstrip("。.!?！？")):
                links = records["articles"][path].setdefault("adopted_sources", {})
                links[str(line)] = dict(source=counter["source_id"], start=counter["origin_start"],
                                        length=len(counter["text"]), digest=digest(counter["text"]),
                                        line_digest=digest(lines[line - 1].strip()))
            patches.append(dict(source_path=path, original=original, value=revised, coordinate=f"第 {line} 行"))
        bodies.update({path: "".join(lines) for path, lines in pages.items()})
        record_action(records, case, actor, action, value, reason)
        return patches
    else:
        raise ValidationError("无效的人工修订核对操作")
    record_action(records, case, actor, action, reason=reason)
    return []


_INTEGER = re.compile(r"[+-]?(?:\d{1,18}|\d{1,3}(?:,\d{3}){1,5})")
_TOTAL = re.compile(r"(?:\btotal\b|合计|总计|总数)([^:：。;\n]{0,100})[:：]\s*"
                    r"([+-]?[\d,]+)(?![\d,]|\.\d|[%％])", re.I)


def _column_check(db, table, field, edits):
    """Require a contiguous series, a matching label and a proven old total."""
    first, last = table["row_start"], table["row_end"]
    left, right = table["column_start"], table["column_end"]
    if last - first > 128 or right - left > 64 or field == left:
        return
    rows = db.execute(
        "SELECT row_index,column_index,coordinate,raw_value,formula FROM cells WHERE sheet_id=? "
        "AND row_index BETWEEN ? AND ? AND column_index IN (?,?) ORDER BY row_index",
        (table["sheet_id"], first, last, left, field))
    cells = {(r, c): (coord, str(raw or "").strip(), formula) for r, c, coord, raw, formula in rows}
    label = cells.get((first, field), ("", "", None))[1]
    if not 2 <= len(label) <= 80:
        return
    points = []
    for r in range(first + 1, last + 1):
        cell = cells.get((r, field))
        if not cell or not cell[1]:
            break
        if cell[2] or not _INTEGER.fullmatch(cell[1]):
            return
        points.append(r)
    if len(points) < 2 or not set(edits).issubset(points):
        return
    if any(any(cells.get((r, field), ("", "", None))[1:]) for r in range(points[-1] + 1, last + 1)):
        return
    old = {r: str(e["original"]) for r, e in edits.items()}
    if any(not _INTEGER.fullmatch(v) for v in old.values()):
        return
    values = {r: int(cells[r, field][1].replace(",", "")) for r in points}
    before = sum(int(old[r].replace(",", "")) if r in old else v for r, v in values.items())
    current = sum(values.values())
    if before == current:
        return
    matches = []
    for r in range(points[-1] + 1, last + 1):
        address, summary, formula = cells.get((r, left), ("", "", None))
        if formula or len(summary) > 500:
            continue
        for match in _TOTAL.finditer(summary):
            if (norm(label) in norm(match[1]) and _INTEGER.fullmatch(match[2])
                    and int(match[2].replace(",", "")) == before):
                matches.append((r, address))
    if len(matches) != 1:
        return
    row, address = matches[0]
    edit = next(iter(edits.values()))
    return dict(source=edit["source_id"], table_id=edit["table_id"], sheet=edit["sheet_name"],
                label=label, first=points[0], last=points[-1], column=field, summary_row=row,
                summary_column=left, summary_cell=address, total=current, stated=before,
                range=cells[points[0], field][0] + ":" + cells[points[-1], field][0])


def table_warnings(root, files, facts):
    """Read only the effective grid of explicitly corrected columns. No source writes."""
    grouped = defaultdict(dict)
    for f in facts.values():
        if f["kind"] == "cell" and f.get("sheet_name") and f.get("value") != f.get("original"):
            grouped[f["source_id"], f["table_id"], f["column"]][f["row"]] = f
    if not grouped or "sources/registry.json" not in files:
        return []
    registry = json.loads((root / "sources/registry.json").read_bytes())
    paths = {source["source_id"]: source.get("tables") for source in registry["sources"]}
    warnings = []
    for (source, table_id, col), edits in sorted(grouped.items())[:64]:
        path = paths.get(source)
        if not path or path not in files or not (root / path).resolve().is_relative_to(root.resolve()):
            continue
        with closing(sqlite3.connect((root / path).resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            db.row_factory = sqlite3.Row
            table = db.execute("SELECT * FROM logical_tables WHERE table_id=?", (table_id,)).fetchone()
            if table and (warning := _column_check(db, table, col, edits)):
                warnings.append(warning)
    return warnings
