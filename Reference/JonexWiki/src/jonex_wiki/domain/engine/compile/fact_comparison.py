"""Index explicit, comparable observations by context. Never infer precedence from upload order."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from datetime import datetime
from decimal import Decimal

from jonex_wiki.kernel.errors import ConflictError, ValidationError

from .fact_decisions import HOLD, digest, issue, plain_value, record_action, remember

_AMOUNT = re.compile(
    r"(?<![\d.])([-+]?\d+(?:,\d{3})*(?:\.\d+)?)\s*([万亿千]?)(元|美元|欧元|人|次|个工作日|个自然日|天|小时|分钟|公斤|毫升|%|％)(?![A-Za-z])"
)
_MODAL = re.compile(r"不可以|可以|不得|允许|禁止|不允许|必须|无需")
# A scheme separator in a URL is not a field/value boundary.
_FIELD = re.compile(r"^([^：:，,]{2,100})[：:](?!\s*//)\s*([^，,。；;]{1,128})$")
_DIM = re.compile(
    r"单位|币种|期间|日期|年份|时间|适用|条件|区域|地区|部门|口径|范围|版本|对象|生效日|例外|"
    r"(?<![a-z])(?:unit|currency|date|period|region|scope|year|condition|version)(?![a-z])",
    re.I,
)


def norm(s):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(s))).casefold()


def equivalent(raw):
    text = norm(raw)
    match = _AMOUNT.fullmatch(text)
    if not match:
        return text
    value = Decimal(match[1].replace(",", "")) * {"": 1, "千": 1000, "万": 10000, "亿": 100000000}[match[2]]
    return str(value.normalize()) + match[3]


def observations(row):
    if "context_key" in row:
        yield row
        return
    text = row["original"]
    section = ""
    dimensions = {}
    block = 0
    previous_end = 0
    logical_line = 0
    standalone = not re.search(r"[\r\n。！？；;]", text.strip().rstrip("。；;"))
    # Adjacent speaker turns report events at different points in a
    # conversation. Their amounts are not snapshots of a single shared field.
    blocks = re.compile(r"\n[ \t\r]*\n")
    speakers = re.compile(r"(?m)^[ \t]*([A-Za-z])[:：][ \t]+")
    turns = {i for i, part in enumerate(blocks.split(text)) if len(set(speakers.findall(part))) > 1}
    for match in re.finditer(r"[^。！？；;\r\n]+", text):
        line = match[0].strip()
        if not line:
            continue
        logical_line += 1
        block += len(blocks.findall(text, previous_end, match.start()))
        previous_end = match.end()
        if line.startswith("#"):
            section = norm(line.strip("# "))[:160]
            dimensions = {}
            continue
        dimension = _FIELD.fullmatch(line)
        # A fully qualified label copied from a logical table can also occur
        # in narrative material. Match the complete label, never only a value.
        if dimension and "·" in dimension[1] and not dimensions:
            i, j = dimension.span(2)
            i, j = i + match.start() + match[0].index(line), j + match.start() + match[0].index(line)
            label = dimension[1].strip()
            yield {
                **row,
                "kind": "span",
                "start": row.get("start", 0) + i,
                "original": text[i:j],
                "left": text[max(0, i - 36) : i],
                "right": text[j : j + 36],
                "path": row["source_path"],
                "title": label,
                "context_key": norm("table|" + label),
            }
            continue
        if dimension and _DIM.search(dimension[1]):
            dimensions[norm(dimension[1])] = norm(dimension[2])
            continue
        if not line or len(line) > 1024 or "|" in line or "](" in line or line.startswith(("!", "<")):
            continue
        if block in turns and speakers.match(line):
            continue
        start = match.start() + match[0].index(line)
        values = [m.span() for m in _AMOUNT.finditer(line)]
        # A shared amount can still be governed by opposite conditions.
        values.extend(m.span() for m in _MODAL.finditer(line))
        label_only = not values and dimension and not _DIM.search(dimension[1])
        if label_only:
            if (re.match(r"[^:：]*\d:\d\d(?::\d\d)?\b", line)
                    or re.match(r"[a-zA-Z][\w+.-]*:[a-zA-Z][\w.-]*:", line)):
                continue
            values = [dimension.span(2)]
        for a, b in values:
            context = line[:a] + "…" + line[b:]
            if len(norm(context)) < 3:
                continue
            i, j = start + a, start + b
            unit_match = _AMOUNT.fullmatch(text[i:j])
            unit = norm(unit_match[3]) if unit_match else ""
            scope = norm(section + "|" + context + "|" + unit) + digest(dimensions)
            item = {
                **row,
                "kind": "span",
                "start": row.get("start", 0) + i,
                "original": text[i:j],
                "left": text[max(0, i - 36) : i],
                "right": text[j : j + 36],
                "path": row["source_path"],
                "title": context[:160],
                "context_key": scope,
                "conditions": dict(dimensions),
            }
            if label_only:
                # A bare name/value pair has no intrinsic subject. A local
                # paragraph distinguishes repeated forms inside one document,
                # but its ordinal never identifies a record across documents.
                item["field_block"] = block
                item["field_scoped"] = bool(standalone or section or dimensions)
                item["field_line"] = logical_line
            yield item


def _interval_series(rows):
    """Recognize a consecutive list of distinct, ordered, zoned intervals.

    A pair alone may be two drafts of the same deadline. Do not generalize
    across documents, ambiguous local times, edited values or overlapping rows.
    """
    if len(rows) < 3 or any("manual" in item for item in rows):
        return False
    last = None
    for row in rows:
        try:
            start, end = (datetime.fromisoformat(s.strip()) for s in row["original"].split("/"))
        except ValueError:
            return False
        if (start.tzinfo is None or end.tzinfo is None or start >= end
                or last is not None and start < last):
            return False
        last = end
    return True


def compare_observations(rows):
    by_context = defaultdict(dict)
    for row in rows:
        for item in observations(row):
            identity = digest(
                [
                    item["document_id"],
                    item["source_id"],
                    item.get("source_path"),
                    item.get("start"),
                    item.get("table_id"),
                    item.get("coordinate"),
                ]
            )
            by_context[item["context_key"]][identity] = {
                **item,
                "id": identity,
                "fact_id": "src_" + identity,
            }
    cases = []
    for key, items in sorted(by_context.items()):
        evidence = list(items.values())
        if len(evidence) > 1 and all("field_block" in e for e in evidence):
            blocks_by_owner = defaultdict(set)
            for e in evidence:
                blocks_by_owner[e["source_id"]].add(e["field_block"])
            if any(len(blocks) > 1 for blocks in blocks_by_owner.values()):
                continue
            if len(blocks_by_owner) == 1:
                ordered = sorted(evidence, key=lambda e: e["start"])
                # An intervening logical row is evidence for a separate
                # record, even when extraction collapsed the blank lines.
                if any(b["field_line"] != a["field_line"] + 1 for a, b in zip(ordered, ordered[1:])):
                    continue
                if _interval_series(ordered):
                    continue
            if len(blocks_by_owner) > 1 and not all(e["field_scoped"] for e in evidence):
                continue
        # A repeated bare field in one document can describe different
        # parties (e.g. two signature blocks). A label alone is not a row key.
        if (len(evidence) > 1 and len({e["source_id"] for e in evidence}) == 1
                and all(e["kind"] == "span" and re.fullmatch(r"[^:：]+[:：]\s*…", e["title"])
                        and not e.get("conditions") and not _AMOUNT.fullmatch(e["original"])
                        and not _MODAL.fullmatch(e["original"]) for e in evidence)):
            blocks = [e.get("left", "").strip().splitlines()[:-1] for e in evidence]
            labels = [norm("\n".join(block).strip().split("\n")[-1]) for block in blocks]
            if all(labels) and len(set(labels)) == len(labels):
                continue
        # Repeating row labels describe a multi-valued field. Without a second
        # independent key, neither the row number nor the value proves identity.
        native = [(r["source_id"], r["table_id"]) for r in evidence if r["kind"] == "cell"]
        if len(set(native)) != len(native):
            continue
        human = {e["manual"] for e in evidence if "manual" in e}
        if (
            len(evidence) > 1
            and len({equivalent(e["original"]) for e in evidence} | {equivalent(x) for x in human}) > 1
        ):
            cases.append(
                issue(
                    "multi_" + digest(key),
                    "sources",
                    min(e["title"] for e in evidence),
                    evidence,
                    current=next(iter(human)) if len(human) == 1 else HOLD,
                )
            )
    return cases


def _native(view, source):
    from .fact_changes import grid, value_of

    if not source.get("tables") or not source.get("table_ids"):
        return
    with grid(view, source) as db:
        for t in db.execute("SELECT * FROM logical_tables"):
            if t["table_id"] not in source["table_ids"]:
                continue
            from itertools import groupby

            cells = db.execute(
                "SELECT * FROM cells WHERE sheet_id=? AND row_index BETWEEN ? AND ? "
                "AND column_index BETWEEN ? AND ? ORDER BY row_index,column_index",
                (t["sheet_id"], t["row_start"], t["row_end"], t["column_start"], t["column_end"]),
            )
            headers = {}
            for r, group in groupby(cells, key=lambda c: c["row_index"]):
                row = {c["column_index"]: dict(c) for c in group}
                if r == t["row_start"]:
                    headers = {k: value_of(v) for k, v in row.items()}
                    continue
                label = value_of(row.get(t["column_start"], {}))
                if not label or not headers.get(t["column_start"]):
                    continue
                scope = [(h, value_of(row.get(k, {}))) for k, h in headers.items() if _DIM.search(h)]
                for c, cell in row.items():
                    h = headers.get(c)
                    v = value_of(cell)
                    if c == t["column_start"] or not h or not v or cell.get("formula") or _DIM.search(h):
                        continue
                    title = " · ".join(
                        x
                        for x in [
                            t["title"] or "",
                            headers[t["column_start"]] + " " + label,
                            h,
                            *[f"{k} {s}" for k, s in scope],
                        ]
                        if x
                    )
                    yield dict(
                        document_id=source["document_id"],
                        source_id=source["source_id"],
                        kind="cell",
                        context_key=norm("table|" + title),
                        title=title,
                        table_id=t["table_id"],
                        row=r,
                        column=c,
                        coordinate=cell["coordinate"],
                        original=v,
                    )


def _collect(view, records):
    from jonex_wiki.domain.reading.direct_file_evidence import _BundleEvidenceAccess

    from .effective_material import _tables

    access = _BundleEvidenceAccess(view._dir)
    previous = records.get("observation_index", {})
    index = {}
    for sid, source in _tables(view).items():
        path = access.article(sid)
        versions = {name: view.file_reference(name).sha256 for name in (path, source.get("tables")) if name}
        stamp = digest([7, versions, source["document_id"], source.get("table_ids")])
        cached = previous.get(sid, {})
        if stamp != cached.get("stamp"):
            items = []
            if path:
                items = list(
                    observations(
                        dict(
                            source_id=sid,
                            document_id=source["document_id"],
                            source_path=path,
                            start=0,
                            original=view.read_text(path),
                        )
                    )
                )
            items.extend(_native(view, source))
            cached = {"items": items, "stamp": stamp}
        index[sid] = cached
        yield from cached["items"]
    records["observation_index"] = index


def _expand(view, case):
    from .effective_material import _tables, full_table_path
    from .fact_changes import CellEdit, make_cell

    for item in case["evidence"]:
        if item["kind"] != "cell" or item.get("historical"):
            continue
        source = _tables(view)[item["source_id"]]
        target = full_table_path(item["source_id"], item["table_id"])
        op = CellEdit(
            op="replace",
            row=item["row"],
            column=item["column"],
            table_id=item["table_id"],
            expected=item["original"],
            value=HOLD,
        )
        item.update(make_cell(view, target, target, (source, item["table_id"]), op) or {})


def _overlap(x, y):
    if (x["source_id"], x["kind"]) != (y["source_id"], y["kind"]):
        return False
    if x["kind"] == "cell":
        return (x.get("table_id"), x["row"], x["column"]) == (y.get("table_id"), y["row"], y["column"])
    return x["start"] < y["start"] + max(1, len(y["original"])) and y["start"] < x["start"] + max(
        1, len(x["original"])
    )


def _with_bindings(rows, bindings):
    by_source = defaultdict(list)
    for b in bindings:
        if not b.get("suspended"):
            by_source[b["source_id"]].append(b)
    if not by_source:
        yield from rows
        return
    rows = list(rows)
    from collections import Counter

    counts = Counter(r["context_key"] for r in rows)
    for row in rows:
        if counts[row["context_key"]] < 2:
            continue
        hits = [b for b in by_source[row["source_id"]] if _overlap(row, b)]
        if len(hits) == 1:
            b = hits[0]
            manual = b["value"]
            if b["kind"] == "span":
                start = b["start"] - row["start"]
                end = start + len(b["original"])
                if start < 0 or row["original"][start:end] != b["original"]:
                    raise ConflictError("更正跨越多个比较字段，请按字段分别更正")
                manual = row["original"][:start] + manual + row["original"][end:]
            row = {**row, "linked": b["fact_id"], "manual": manual}
        elif hits:
            raise ConflictError("多次更正涉及同一比较字段，请合并成一项更正")
        yield row


def review_changes(view, records, changes):
    """A correction may diverge from a second, formerly identical source."""
    if not changes:
        return []
    if "sources/registry.json" not in view.list_entries("sources/registry.json"):
        return []
    if "observation_index" not in records:
        list(_collect(view, records))
    for edit in changes:
        if any(_overlap(edit, row) for row in records.get("source_effects", {}).values()):
            raise ConflictError("该处已有来源决定，请先在知识核对中修改或撤销")
    rows = (item for group in records["observation_index"].values() for item in group["items"])
    new_ids = {e["fact_id"] for e in changes}
    patches = []
    for case in compare_observations(_with_bindings(rows, changes)):
        if not any(row.get("linked") in new_ids for row in case["evidence"]):
            continue
        _expand(view, case)
        remember(records, case)
        for row in case["evidence"]:
            if row.get("linked"):
                continue
            patch = {**row, "value": HOLD}
            records.setdefault("source_effects", {})[row["fact_id"]] = patch
            patches.append(patch)
    return patches


def follow_source(records, fact):
    """Remember an explicit release for this scope, never for the entire document."""
    if not fact:
        return
    scopes = set(records.get("following", []))
    for obs in records.get("observation_index", {}).get(fact["source_id"], {}).get("items", ()):
        if _overlap(fact, obs):
            scopes.add(digest([obs["document_id"], obs["context_key"]]))
    records["following"] = sorted(scopes)


def _versions(old_index, rows, records, skip):
    """Compare only unique observations in the same document lineage and scope."""
    old = defaultdict(list)
    current = defaultdict(list)

    def identity(row):
        return row["document_id"], row["context_key"]

    for source in old_index.values():
        for row in source["items"]:
            old[identity(row)].append(row)
    for row in rows:
        current[identity(row)].append(row)
    following = set(records.get("following", []))
    records["following"] = sorted(following & {digest(k) for k in current}) if following else []
    for key, items in current.items():
        if following and digest(key) in following:
            continue
        if len(items) != 1 or len(old.get(key, ())) != 1 or key[1] in skip:
            continue
        before = old[key][0]
        incoming = items[0]
        if incoming.get("linked") or any(_overlap(incoming, f) for f in records.get("facts", {}).values()):
            continue
        case_id = "multi_version_" + digest(key)
        previous = records.get("reviews", {}).get(case_id) or records.get("source_decisions", {}).get(
            case_id
        )
        if previous:
            prior = next(row for row in previous["evidence"] if row.get("historical"))
            if equivalent(prior["original"]) == equivalent(incoming["original"]):
                continue
            if equivalent(before["original"]) == equivalent(incoming["original"]):
                before = prior
        if equivalent(before["original"]) == equivalent(incoming["original"]):
            continue
        historic = {**before, "historical": True, "id": "prior_" + digest(key)}
        latest = {**incoming, "id": "current_" + digest(key), "fact_id": "version_" + digest(key)}
        yield issue(case_id, "sources", incoming["title"], [historic, latest], current=HOLD)


def plan(view, records):
    from .effective_material import rebind

    changes = rebind(view, records.setdefault("facts", {}), records=records)
    if "sources/registry.json" not in view.list_entries("sources/registry.json"):
        return changes
    reviews = records.setdefault("reviews", {})
    saved = records.setdefault("source_decisions", {})
    effects = records["source_effects"] = {}
    live = set()
    old = records.get("observation_index", {})
    rows = list(_collect(view, records))
    cases = compare_observations(_with_bindings(rows, records["facts"].values()))
    skip = {e["context_key"] for case in cases for e in case["evidence"]}
    cases.extend(_versions(old, rows, records, skip))
    for case in cases:
        key = case["id"]
        _expand(view, case)
        live.add(key)
        prior = saved.get(key)
        if prior and prior["digest"] == case["digest"]:
            values = prior["values"]
            reviews.pop(key, None)
        else:
            saved.pop(key, None)
            remember(records, case)
            values = {}
        for row in case["evidence"]:
            if row.get("linked") or row.get("historical"):
                continue
            value = values.get(row["id"], HOLD)
            effect = {**row, "value": value}
            effects[row["fact_id"]] = effect
            if value != row["original"]:
                changes.append(effect)
    for entries in (reviews, saved):
        for key in list(entries):
            if key.startswith("multi_") and key not in live:
                entries.pop(key)
    return changes


def choose_sources(records, case, command, actor):
    action = command["action"]
    rows = case["evidence"]
    if any(row.get("bound") for row in rows):
        raise ConflictError("请先解除或核对关联的人工更正")
    values = {r["id"]: r["original"] for r in rows}
    manual = str(command.get("value") or "").strip()
    historical = any(r.get("historical") for r in rows)
    if historical and action in ("independent", "coexist"):
        raise ValidationError("前代材料只能用来比较，请选择生效值")
    if action == "source":
        if command.get("evidence_id") not in values:
            raise ConflictError("请选择本次证据中的一项")
        manual = values[command["evidence_id"]]
    if action == "human":
        if case.get("current") == HOLD or not any(e.get("linked") for e in rows):
            raise ConflictError("缺少唯一人工决定")
        manual = case["current"]
    if action in ("replace", "source", "rule", "human"):
        values = dict.fromkeys(values, manual)
    elif action == "coexist":
        scopes = command.get("conditions") or {}
        if (
            set(scopes) != set(values)
            or not all(isinstance(s, str) and 0 < len(s.strip()) <= 160 for s in scopes.values())
            or len({norm(s) for s in scopes.values()}) != len(values)
            or not all(plain_value(s) for s in scopes.values())
        ):
            raise ValidationError("请为各个来源填写不同的适用条件")
        values = {k: f"{v}（{scopes[k].strip()}）" for k, v in values.items()}
    elif action == "follow":
        values = dict.fromkeys(values, HOLD)
    elif action != "independent":
        raise ValidationError("无效的来源处理方式")
    patches = []
    for row in rows:
        if row.get("historical"):
            continue
        if row.get("linked"):
            if action == "human":
                continue
            key = row["linked"]
            fact = records["facts"].pop(key, None)
            if not fact:
                raise ConflictError("该更正已撤回，请重新读取")
            records.get("reviews", {}).pop("edit_" + key, None)
            effect = {**row, "value": row["manual"]}
            records["source_effects"][row["fact_id"]] = effect
            row.pop("linked", None)
            row.pop("manual", None)
        else:
            effect = records["source_effects"][row["fact_id"]]
        value = values[row["id"]]
        if effect["value"] != value:
            patches.append({**effect, "original": effect["value"], "value": value})
            effect["value"] = value
    if action != "human" and not historical:
        raw = [{k: v for k, v in e.items() if k not in ("id", "fact_id")} for e in rows]
        revised = compare_observations(raw)
        if revised and all(e["kind"] == "span" for e in rows):
            case = {**case, "digest": revised[0]["digest"]}
    if action == "follow":
        records["source_decisions"].pop(case["id"], None)
        records["reviews"][case["id"]] = {**case, "state": "open", "current": HOLD}
    else:
        records.setdefault("source_decisions", {})[case["id"]] = {
            **case,
            "state": "active",
            "current": manual,
            "action": action,
            "values": values,
            "actor": actor,
        }
        records["reviews"].pop(case["id"], None)
    record_action(records, case, actor, action, manual, str(command.get("reason") or ""))
    return patches
