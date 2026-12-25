"""Turn edits on a pinned version into explicit changes, before materialization."""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from difflib import SequenceMatcher
import hashlib
import json
import re
import sqlite3
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from jonex_wiki.domain.reading.article_links import MARKDOWN_LINK, resolve_link, authored_link_targets
from jonex_wiki.domain.reading.authored_tables import _registered_tables
from jonex_wiki.domain.scope import date_keys, dates_intersect
from jonex_wiki.kernel.errors import ConflictError, ValidationError


class CellEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    op: Literal["add", "replace", "delete"]
    table_id: str = Field(min_length=1, max_length=256)
    row: int = Field(ge=1, le=1048576)
    column: int = Field(ge=1, le=16384)
    expected: str = Field(max_length=32768)
    value: str = Field(default="", max_length=32768)


def fingerprint(*values):
    return hashlib.sha256(json.dumps(values, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def value_of(cell):
    value = cell.get("cached_value") if cell.get("formula") else cell.get("raw_value")
    return "" if value is None else str(value)


def grid(view, source):
    path = view.verified_file_path(source["tables"])
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    db.row_factory = sqlite3.Row
    return closing(db)


def read_table(db, table_id):
    row = db.execute("SELECT * FROM logical_tables WHERE table_id=?", (table_id,)).fetchone()
    if not row:
        raise ConflictError("表格已变化，请重新定位修改项目")
    return dict(row)


def point(db, table, row, column):
    if not (table["row_start"] <= row <= table["row_end"]
            and table["column_start"] <= column <= table["column_end"]):
        raise ValidationError("编辑位置超出绑定表格")
    sheet = table["sheet_id"]
    anchor = db.execute("SELECT row_start,column_start FROM merges WHERE sheet_id=? "
                        "AND ? BETWEEN row_start AND row_end AND ? BETWEEN column_start AND column_end",
                        (sheet, row, column)).fetchone()
    if anchor and tuple(anchor) != (row, column):
        raise ValidationError("请修改合并区域的主单元格")
    cell = db.execute("SELECT * FROM cells WHERE sheet_id=? AND row_index=? AND column_index=?",
                      (sheet, row, column)).fetchone()
    if cell is None:
        from jonex_wiki.domain.reading.table_reading import _coordinate
        example = db.execute("SELECT coordinate FROM cells WHERE sheet_id=? LIMIT 1", (sheet,)).fetchone()
        coordinate = (f"R{row}C{column}" if example and re.fullmatch(r"R\d+C\d+", example[0] or "")
                      else _coordinate(row, column))
        return dict(row_index=row, column_index=column, coordinate=coordinate, empty_kind="not_stored")
    if cell["formula"] or cell["date_candidate"]:
        raise ValidationError("请在已有输入单元格修改，公式和日期轴不能直接覆盖")
    return dict(cell)


def binding(db, table, cell):
    """A check on rebinding, never an identity derived solely from row number."""
    r, c = cell["row_index"], cell["column_index"]
    header = db.execute(
        "SELECT payload_json FROM interpretations WHERE table_id=? ORDER BY version DESC LIMIT 1",
        (table["table_id"],)).fetchone()
    rows = json.loads(header[0]).get("header_rows") if header else None
    rows = rows or [table["row_start"]]
    values = db.execute(
        "SELECT column_index,raw_value FROM cells WHERE sheet_id=? AND row_index=? AND "
        "column_index BETWEEN ? AND ? AND column_index<>? AND formula IS NULL ORDER BY 1",
        (table["sheet_id"],r,table["column_start"],table["column_end"],c))
    context = [(j,v) for j,v in values if v]
    headers = [row[0] for i in rows if i < r for row in db.execute(
        "SELECT raw_value FROM cells WHERE sheet_id=? AND row_index=? AND column_index=?",
        (table["sheet_id"],i,c))]
    return fingerprint(context,headers) if context else None


def field_names(db, table):
    """Use unambiguous column paths only. A changed interpretation must never pick a neighbour."""
    record = db.execute("SELECT payload_json FROM interpretations WHERE table_id=? "
                        "ORDER BY version DESC LIMIT 1", (table["table_id"],)).fetchone()
    rows = json.loads(record[0]).get("header_rows") if record else None
    columns = defaultdict(list)
    for r in rows or [table["row_start"]]:
        for c, raw in db.execute("SELECT column_index,raw_value FROM cells WHERE sheet_id=? AND "
                                 "row_index=? AND column_index BETWEEN ? AND ? AND formula IS NULL",
                                 (table["sheet_id"], r, table["column_start"], table["column_end"])):
            if raw and str(raw).strip():
                columns[c].append(" ".join(str(raw).split()))
    names = {c: fingerprint(v) for c,v in columns.items()}
    from collections import Counter
    count = Counter(names.values())
    return {c:name for c,name in names.items() if count[name] == 1}


def field_binding(db, table, cell):
    """Anchor the field to a named, unique independent key from this row."""
    names = field_names(db, table)
    r,c = cell["row_index"],cell["column_index"]
    if c not in names or r == table["row_start"]:
        return None
    for k,raw in db.execute("SELECT column_index,raw_value FROM cells WHERE sheet_id=? AND row_index=? "
                            "AND column_index<>? AND formula IS NULL ORDER BY column_index",
                            (table["sheet_id"],r,c)):
        if k not in names or not raw:
            continue
        count = db.execute("SELECT COUNT(*) FROM cells WHERE sheet_id=? AND column_index=? "
                           "AND row_index BETWEEN ? AND ? AND raw_value=?",
                           (table["sheet_id"],k,table["row_start"],table["row_end"],raw)).fetchone()[0]
        if count == 1:
            return [names[c],names[k],raw]
        # Repeated row labels require the full independent context. An arbitrary
        # measure elsewhere in the row is not a substitute for a primary key.
        break
    return None


def row_conditions(db, table, cell):
    """Compare explicit sibling dimensions even when the independent row key stayed unique."""
    columns = field_names(db,table)
    dimensions = {}
    for c, name in columns.items():
        if c == cell["column_index"]:
            continue
        header = db.execute("SELECT raw_value FROM cells WHERE sheet_id=? AND row_index=? AND column_index=?",
                            (table["sheet_id"],table["row_start"],c)).fetchone()
        if not header or not re.search(
            r"单位|币种|期间|日期|年份|时间|适用|条件|区域|地区|部门|口径|范围|版本|对象|生效|例外|"
            r"unit|currency|date|period|region|scope|year|department|condition|version",
            str(header[0]), re.I):
            continue
        raw = db.execute("SELECT raw_value FROM cells WHERE sheet_id=? AND row_index=? AND column_index=?",
                         (table["sheet_id"],cell["row_index"],c)).fetchone()
        dimensions[name] = raw[0] if raw else None
    return dimensions


def _dates(db, table, cell):
    from .coherent_catalog import _native_calendar_alias
    sheet = db.execute("SELECT * FROM sheets WHERE sheet_id=?", (table["sheet_id"],)).fetchone()
    epoch = dict(sheet).get("date_epoch") if sheet else None
    dates = set()
    for item in db.execute(
            "SELECT * FROM cells WHERE sheet_id=? AND ((column_index=? AND row_index BETWEEN ? AND ?) "
            "OR (row_index=? AND column_index BETWEEN ? AND ?))",
            (table["sheet_id"], cell["column_index"], table["row_start"], min(cell["row_index"]-1, table["row_start"]+23),
             cell["row_index"], table["column_start"], cell["column_index"]-1)):
        data = dict(item)
        dates.update(date_keys(_native_calendar_alias(data, epoch) or value_of(data), table=True))
    return sorted(dates, key=str)


def _same_date(text, dates):
    asked = date_keys(text)
    return not dates or not asked or dates_intersect(asked, dates)


def make_cell(view, path, table_path, owner, op, *, line=1, relocate=False):
    source, tid = owner
    with grid(view, source) as db:
        table = read_table(db, tid)
        cell = point(db, table, op.row, op.column)
        old = value_of(cell)
        if old != op.expected:
            raise ConflictError("表格内容已变化，请重新读取后修改")
        if not relocate and ((op.op == "add") != (not old) or (op.op == "delete") != (not op.value.strip())):
            raise ValidationError("操作与单元格当前值不符")
        if not relocate and old == op.value:
            return None
        duplicates = [] if not old else db.execute(
            "SELECT * FROM cells WHERE sheet_id=? AND raw_value=? AND row_index BETWEEN ? AND ? "
            "AND column_index BETWEEN ? AND ? LIMIT 65",
            (table["sheet_id"], old, table["row_start"],table["row_end"],
             table["column_start"],table["column_end"])).fetchall()
        dates = _dates(db, table, cell)
        same = sum(dates == _dates(db,table,dict(item)) for item in duplicates) if dates else 0
        identity = db.execute(
            "SELECT column_index,raw_value FROM cells WHERE sheet_id=? AND row_index=? AND column_index<>? "
            "AND column_index BETWEEN ? AND ? AND formula IS NULL AND coalesce(raw_value,'')<>'' "
            "ORDER BY column_index LIMIT 1", (table["sheet_id"],op.row,op.column,
                                               table["column_start"],table["column_end"])).fetchone()
        return dict(kind="cell", conditions=row_conditions(db,table,cell), field=field_binding(db,table,cell), row_key=list(identity) if identity else None, unique=len(duplicates)==1, dated_unique=same==1 and len(duplicates)<65, path=path, line=line, table_path=table_path, table_id=tid,
                    document_id=source["document_id"], source_id=source["source_id"],
                    row=op.row, column=op.column, sheet_id=table["sheet_id"],
                    sheet_name=db.execute("SELECT name FROM sheets WHERE sheet_id=?", (table["sheet_id"],)).fetchone()[0],
                    coordinate=cell["coordinate"], anchor=binding(db, table, cell),
                    dates=dates, original=old, value=op.value,
                    grid_revision=view.file_reference(source["tables"]).sha256)


def _links(path, line):
    for link in MARKDOWN_LINK.finditer(line):
        target = resolve_link(path, link[2])
        if target:
            yield target, re.search(r"[#&]span=(\d+)-(\d+)", link[2])


def _visible(text):
    return MARKDOWN_LINK.sub("", text).strip(" ·\n")


def _pairs(before, after):
    # Conservatively bind complete tokens. A suffix insertion can change
    # the value of a Chinese item without removing a single character.
    split = r"[，、,；;。！？\n\t|：:（）()\s]+"
    a, b = re.split(split, before), re.split(split, after)
    if len(a) != len(b):
        for kind, i, j, _, _ in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
            if kind == "delete":
                for token in a[i:j]:
                    if token:
                        yield token, ""
        return
    for old, new in zip(a, b):
        if old and old != new:
            yield old, new


def _prose_cells(view, path, line, before, after, tables, article=""):
    linked = {target for target, _ in _links(path, before) if target in tables}
    detached = not linked
    if detached and article:
        # A table can be attached below a paragraph, with the citation on a
        # separate line. Require an independent row/column scope in that case.
        refs = {target for target,_ in _links(path,before) if target.startswith("sources/articles/")}
        linked = {target for target,_ in _links(path,article) if target in tables
                  and (not refs or f"sources/articles/{tables[target][0]['source_id']}.md" in refs)}
        if not refs and not date_keys(before):
            return
    if not linked or len(after) > 8192 or before.lstrip().startswith("|"):
        return
    words = list(_pairs(_visible(before), _visible(after)))
    if not words:
        return
    # A physical cell may hold a whole list. Keep its separators and change
    # only a complete, uniquely identifiable item, including on deletion.
    found = defaultdict(list)
    for key in linked:
        source, tid = tables[key]
        with grid(view, source) as db:
            table = read_table(db, tid)
            for old, new in words:
                boundary = re.compile(r"(?:^|(?<=[，、,；;|\n]))\s*(" + re.escape(old) + r")\s*(?=$|[，、,；;|\n])")
                count = 0
                for row in db.execute("SELECT * FROM cells WHERE sheet_id=? AND instr(raw_value,?)>0 "
                                      "AND row_index BETWEEN ? AND ? AND column_index BETWEEN ? AND ?",
                                      (table["sheet_id"],old,table["row_start"],table["row_end"],
                                       table["column_start"],table["column_end"])):
                    matches = list(boundary.finditer(row["raw_value"]))
                    if not matches:
                        continue
                    count += len(matches)
                    if count > 64:
                        raise ConflictError("同名项目过多，请在表格中指定修改位置")
                    dates = _dates(db,table,dict(row))
                    if detached:
                        labels = [s for s, in db.execute("SELECT raw_value FROM cells WHERE sheet_id=? "
                            "AND row_index=? AND column_index BETWEEN ? AND ? AND formula IS NULL",
                            (table["sheet_id"],row["row_index"],table["column_start"],row["column_index"]-1))]
                        if not any(s and len(s.strip())>=2 and s.strip().casefold() in before.casefold() for s in labels):
                            continue
                        if not refs and not dates:
                            continue
                    if _same_date(before, dates):
                        found[old,new].extend((key,row,m.span(1)) for m in matches)
    targets = {}
    for (_,new), candidates in found.items():
        if len(candidates) != 1:
            raise ConflictError("文章关联多个同名项目，请直接在下方表格中修改")
        key,row,(a,b) = candidates[0]
        edits = targets.setdefault((key,row["row_index"],row["column_index"],row["raw_value"]), [])
        edits.append((a,b,new))
    for (key,row,col,old), edits in targets.items():
        value = old
        for a,b,new in sorted(edits,reverse=True):
            if not new:
                if b < len(value):
                    b += 1
                elif a:
                    a -= 1
            value = value[:a]+new+value[b:]
        op = CellEdit(op="replace" if value else "delete", table_id=tables[key][1], expected=old,
                      value=value,row=row,column=col)
        yield make_cell(view, path, key, tables[key], op, line=line)


def _citation_boundary(line):
    # CommonMark accepts both numbered markers and unordered lists. A decimal
    # like 1.2 needs to stay in the same paragraph.
    return (line.startswith(("#", "!", "|", ">", "```", "~~~", "---", "***", "___"))
            or re.match(r"(?:[-+*]|[0-9]{1,9}[.)])(?:\s|$)", line) is not None)


def quantity_citation(lines, index):
    """A writer section may contain several paragraphs and one trailing citation.

    Never leave the section, skip over an intervening reference or borrow the
    provenance of a separate list, code block, or table.
    """
    current = lines[index]
    if MARKDOWN_LINK.search(current) or _citation_boundary(current.lstrip()):
        return current
    for n in range(index + 1, len(lines)):
        candidate = lines[n].strip()
        if not candidate:
            continue
        if _citation_boundary(candidate):
            break
        if MARKDOWN_LINK.search(candidate):
            return candidate
    return current


def _quantity_span(view, path, line, before, change, owners):
    """Resolve a scaled value only in the prior paragraph's own cited ranges."""
    from .quantity_edits import quantities

    old, new = change
    targets = {}
    texts = {}
    for source, span in _links(path, before):
        if not span or not source.startswith("sources/articles/") or source not in owners:
            continue
        if source not in texts:
            texts[source] = view.read_text(source)
        text = texts[source]
        lo, hi = map(int, span.groups())
        if not 0 <= lo < hi <= len(text):
            continue
        # Inspect boundaries outside the citation too. A partial amount cannot
        # turn $1352 into 352 or a fragment of one date into another date.
        start = max(0, lo-64)
        for token in quantities(text[start:hi+64]):
            if not lo <= start+token.start < start+token.end <= hi:
                continue
            if token.unit != old.unit or token.amount != old.amount:
                continue
            replacement = token.render(new.amount)
            a, b = start+token.start+token.number_at, start+token.start+token.number_end
            sid, document_id = owners[source]
            targets[source, a] = dict(
                kind="span", path=path, line=line, source_id=sid, source_path=source,
                document_id=document_id, start=a, original=text[a:b],
                value=replacement[token.number_at:len(replacement)-(len(token.raw)-token.number_end)],
                left=text[max(0,a-36):a], right=text[b:b+36],
                source_revision=view.file_reference(source).sha256,
                quantity={"before": old.raw, "after": new.raw})
    if len(targets) > 1:
        raise ConflictError("引用中存在多个单位和数值相同的原文位置，请分别核实后更正")
    return next(iter(targets.values()), None)


def _comparison_span(view, path, line, before, after, owners, lines):
    """The writer puts citations below a Markdown table, outside the data rows.

    Match an entire ordered row in a cited source. In particular, a number
    repeated on a different row must never select or update that row.
    """
    if not (before.endswith("|") and after.startswith("|") and after.endswith("|")):
        return
    left, right = ([cell.strip() for cell in row[1:-1].split("|")] for row in (before, after))
    if len(left) != len(right) or len(left) < 2 or not all(left) or r"\|" in before:
        return
    indices = [i for i, (old, new) in enumerate(zip(left, right)) if old != new]
    number = r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
    if not indices or not all(re.fullmatch(number, left[i]) and re.fullmatch(number, right[i]) for i in indices):
        return
    end = line
    while end < len(lines) and lines[end].lstrip().startswith("|"):
        end += 1
    if end < len(lines) and not lines[end].strip():
        end += 1
    if end >= len(lines) or _visible(lines[end]):
        return
    cited = [(source, span) for source, span in _links(path, lines[end])
             if span and source.startswith("sources/articles/") and source in owners]
    if not cited:
        return
    if len(indices) != 1:
        raise ConflictError("请分次更正对照表同一行中的多个数值")
    index = indices[0]
    pieces = [re.escape(cell) for cell in left]
    pieces[index] = "(" + pieces[index] + ")"
    row = re.compile(r"^[ \t]*(?:\|[ \t]*)?" + r"(?:[ \t]*\|[ \t]*|[ \t]+)".join(pieces)
                     + r"[ \t]*(?:\|[ \t]*)?\r?$", re.M)
    targets = {}
    for source, span in cited:
        text = view.read_text(source)
        lo, hi = map(int, span.groups())
        if not 0 <= lo < hi <= len(text):
            continue
        # Inspect the actual line boundary, including for partial source ranges.
        for match in row.finditer(text, text.rfind("\n", 0, lo)+1, min(len(text), hi+1)):
            if match.end() < len(text) and text[match.end()] != "\n":
                continue
            if text[match.start():lo].strip() or text[hi:match.end()].strip():
                continue
            a, b = match.span(1)
            sid, document_id = owners[source]
            targets[source, a] = dict(
                kind="span", path=path, line=line, source_id=sid, source_path=source,
                document_id=document_id, start=a, original=left[index], value=right[index],
                left=text[max(0,a-36):a], right=text[b:b+36],
                source_revision=view.file_reference(source).sha256)
    if len(targets) != 1:
        raise ConflictError("对照表数值无法唯一对应引用中的完整原文行，请核对行名与各列后再更正")
    return next(iter(targets.values()))


def _prose_span(view, path, line, before, after, owners, article="", lines=None):
    """Bind a single literal change only within explicitly cited source spans."""
    a, b = _visible(before), _visible(after)
    if not a or a == b or max(len(a),len(b)) > 8192 or a.startswith(("#", "|", "!")):
        return
    # Appending a sentence to a cited paragraph does not edit its source.
    # A punctuation-only anchor would otherwise silently insert an unrelated
    # assertion into the source, the search index and future evidence.
    if b.startswith(a) and a.endswith((".", "!", "?", "。", "！", "？")):
        return
    from .quantity_edits import quantity_change
    if change := quantity_change(a, b):
        citation = quantity_citation(lines, line-1) if lines else before
        return _quantity_span(view, path, line, citation, change, owners)
    changes = [(i,j,u,v) for tag,i,j,u,v in SequenceMatcher(None,a,b,autojunk=False).get_opcodes() if tag != "equal"]
    if not changes:
        return
    i, j = changes[0][0], changes[-1][1]
    u, v = changes[0][2], changes[-1][3]
    # Include an entire numeric token, including when a digit was inserted.
    # Otherwise "100" -> "120" would create a change targeting only "0".
    while i and u and a[i-1].isdigit() and b[u-1].isdigit():
        i -= 1
        u -= 1
    while j < len(a) and v < len(b) and a[j].isdigit() and b[v].isdigit():
        j += 1
        v += 1
    if i == j and i and u:
        i -= 1
        u -= 1
    if j-i > 1024 or len(a) > 8192:
        return
    candidates = {}
    own = [(p,span) for p,span in _links(path,before) if span]
    # A generated source paragraph can be split into multiple display
    # paragraphs with its reference placed only after the last paragraph.
    texts = {}
    # Each context and source has only one uniqueness answer for this
    # change, regardless of how many links cite it. Never scan both entire
    # documents again per citation (often thousands in a long article).
    unique = {}
    registered = {}
    windows = []
    anchors = set()
    for padding in ((24, 12, 6, 3, 0) if own else (24, 12, 6)):
        lo, hi = max(0, i-padding), min(len(a), j+padding)
        needle = a[lo:hi]
        if not needle or (not own and (len(needle) - (j-i) < 10 or article.count(needle) != 1)):
            continue
        windows.append((lo, needle))
    if not windows:
        return
    for source, span in own or _links(path,article):
        if not span or not source.startswith("sources/articles/"):
            continue
        if source not in registered:
            registered[source] = source in view.list_entries(source)
        if not registered[source]:
            continue
        start, end = map(int, span.groups())
        if source not in texts:
            texts[source] = view.read_text(source)
        text = texts[source]
        if not 0 <= start < end <= len(text):
            continue
        excerpt = text[start:end]
        for lo, needle in windows:
            if (len(needle) < 2 and needle != excerpt) or excerpt.count(needle) != 1:
                continue
            if not own:
                key = source, needle
                if key not in unique:
                    unique[key] = text.count(needle) == 1
                if not unique[key]:
                    continue
            offset = start + excerpt.index(needle) + i-lo
            if source not in owners:
                continue
            sid, document_id = owners[source]
            # A unique surrounding phrase identifies the field even when a
            # different cited paragraph contains the same bare number.
            if len(needle) - (j-i) >= 10 and text.count(needle) == 1 and a.count(needle) == 1:
                anchors.add((source, offset))
            candidates[source, offset] = dict(
                kind="span", path=path, line=line, source_id=sid, source_path=source,
                document_id=document_id, start=offset, original=a[i:j], value=b[u:v],
                left=text[max(0,offset-36):offset], right=text[offset+j-i:offset+j-i+36],
                source_revision=view.file_reference(source).sha256)
            break
    if len(candidates) == 1:
        return next(iter(candidates.values()))
    if len(anchors) == 1:
        return candidates[next(iter(anchors))]
    if candidates:
        raise ConflictError("修改对应多处原文，请分别指定需要更正的内容")


def _infer_changes(view, path, prior, revised, tables, owners):
    from jonex_wiki.domain.reading.authored_edits import _patches
    proposed = []
    old = prior.splitlines()
    new = revised.splitlines()
    for a, b, updated in _patches(old, new):
        if not updated:
            for n in range(a, b):
                proposed.append(_prose_span(view, path, n+1, old[n], "", owners,prior))
            continue
        if len(updated) != b-a:
            # Reflow often inserts blank lines into a cited statement. Bind
            # against its original citation, not the new physical line count.
            before = "".join(line.strip() for line in old[a:b])
            after = "".join(line.strip() for line in updated)
            if before and after and before != after and max(len(before), len(after)) <= 8192:
                cells = list(_prose_cells(view, path, a+1, before, after, tables, prior))
                proposed.extend(cells or [_prose_span(view, path, a+1, before, after, owners, prior)])
            continue
        for n, after in enumerate(updated, a):
            if old[n] == after or len(old[n]) > 8192:
                continue
            if old[n].lstrip().startswith("|") and len(after) <= 8192:
                proposed.append(_comparison_span(view, path, n+1, old[n].strip(), after.strip(), owners, old))
                continue
            cells = list(_prose_cells(view, path, n+1, old[n], after, tables,prior))
            proposed.extend(cells)
            if not cells:
                proposed.append(_prose_span(view, path, n+1, old[n], after, owners, prior, old))
    return proposed


def upgrade_edits(view, records):
    """Recover v1 decisions once, against their actual article, before rendering a new head."""
    if not records.get("articles") or records.get("quantity_bindings") == 2:
        return []
    legacy = "facts" not in records
    records["quantity_bindings"] = 2
    from jonex_wiki.domain.reading.authored_articles import _source_paths
    from jonex_wiki.domain.reading.direct_file_evidence import _BundleEvidenceAccess
    owners = _source_paths(_BundleEvidenceAccess(view._dir))
    tables = _registered_tables(view)
    proposed = []
    for path, article in records["articles"].items():
        if article.get("orphaned") or path not in view.list_entries(path) or not article.get("automatic_body"):
            continue
        revised = view.read_text(path)
        if legacy:
            proposed.extend(_infer_changes(view, path, article["automatic_body"], revised, tables, owners))
            continue
        # Pre-existing decisions can be prose only. Recover *only* independently
        # confirmed conversions. Never infer across a shifted or ambiguous range.
        from .quantity_edits import quantity_change
        from jonex_wiki.domain.reading.authored_edits import _patches
        old = article["automatic_body"].splitlines()
        for start, end, updated in _patches(old, revised.splitlines()):
            if end-start != len(updated):
                continue
            for n, after in enumerate(updated, start):
                change = quantity_change(_visible(old[n]), _visible(after))
                if not change or MARKDOWN_LINK.findall(old[n]) != MARKDOWN_LINK.findall(after):
                    continue
                try:
                    citation = quantity_citation(old, n)
                    if citation != quantity_citation(revised.splitlines(), n) and citation != old[n]:
                        continue
                    decision = _quantity_span(view, path, n+1, citation, change, owners)
                except ConflictError:
                    continue
                if decision and not any(fact["source_id"] == decision["source_id"]
                                        for fact in records.get("facts", {}).values()):
                    proposed.append(decision)
    return merge_changes(records, proposed, view)


def project_native(view, records, native):
    """Consume the same validated cells for embedded Markdown tables and the grid editor."""
    if not native:
        return []
    tables = _registered_tables(view)
    index = {(source["source_id"],tid): key for key,(source,tid) in tables.items()}
    proposed = []
    for item in native:
        if item.get("calculation"):
            continue
        key = index[item["source_id"], item["table_id"]]
        op = CellEdit(op="delete" if not item["value"] else "replace" if item["original"] else "add",
                      table_id=item["table_id"], expected=item["original"], value=item["value"],
                      row=item["row"], column=item["column"])
        citation = item["citation"]
        proposed.append(make_cell(view, citation["path"], key, tables[key], op, line=citation["line"]))
    return merge_changes(records, proposed, view)


def combined(*batches):
    changes = {}
    for batch in batches:
        for edit in batch:
            key = edit["fact_id"]
            if key in changes and changes[key]["value"] != edit["value"]:
                raise ConflictError("文章和表格对同一事实有不同改动，请统一后发布")
            changes[key] = edit
    return list(changes.values())


def _retire_appended_sentences(view, request, bodies, records):
    """Undo legacy source projections only for the exact resolved addition."""
    if not records.get("manual_preview") or not request.decisions:
        return
    for patch in records["manual_preview"]:
        path = patch["source_path"]
        quote = patch["original"].strip().rstrip("。.!?！？")
        if not quote or quote in bodies[path]:
            continue
        for fact in records.get("facts", {}).values():
            mark = fact.get("original", "")
            if (fact.get("kind") != "span" or fact.get("path") != path or fact.get("suspended")
                    or mark not in (".", "!", "?", "。", "！", "？")):
                continue
            value = fact["value"]
            if not value.startswith(mark) or value[1:].strip().rstrip("。.!?！？") != quote:
                continue
            start = fact["start"]
            text = view.read_text(fact["source_path"])
            if (fact.get("intent") == "rule" or text[start:start+len(value)] != value
                    or view.read_text(path).count(quote) != 1):
                raise ConflictError("关联更正已有变化，请先核对原文和生效规则")
            # Use the regular fact pipeline to restore offsets, links,
            # evidence and postings together, without rewriting older versions.
            yield {**fact, "original": value, "value": mark, "actor": request.actor_id, "intent": "correct"}


def compile_changes(view, request, bodies, records, owners):
    """Validate against the original registered article, never browser-provided links."""
    tables = _registered_tables(view)
    proposed = list(_retire_appended_sentences(view, request, bodies, records))
    if proposed:
        # A source restoration is a consequence of this single decision.
        # Keep both audit entries, with the user's action last so the normal
        # confirmation step can verify the exact decision and seal its time.
        history = records["history"]
        action = history.pop()
        try:
            return merge_changes(records, proposed, view)
        finally:
            history.append(action)
    for edit in request.articles:
        prior = view.read_bytes(edit.path).decode()
        links = set(authored_link_targets(edit.path, prior)) & tables.keys()
        for op in edit.operations:
            bound = [key for key in links if tables[key][1] == op.table_id]
            if len(bound) != 1 or edit.base_revision != view.manifest_hash:
                raise ConflictError("表格与当前文章或版本不匹配，请重新打开")
            proposed.append(make_cell(view, edit.path, bound[0], tables[bound[0]], op))
        if getattr(edit, "intent", "correct") != "editorial":
            proposed.extend(_infer_changes(view, edit.path, prior, bodies[edit.path], tables, owners))
        for item in proposed:
            if item and item["path"] == edit.path:
                item.update(intent=getattr(edit,"intent","correct"), actor=edit.actor_id)
    return merge_changes(records, proposed, view)


def located_record(view,item):
    if "catalog.sqlite" not in view.list_entries("catalog.sqlite"):
        return None
    from contextlib import closing
    from jonex_wiki.adapters.fact_overlay import locator_db
    with closing(locator_db(view)) as db:
        rows = db.execute("SELECT DISTINCT record FROM record_locations WHERE source_id=? "
                          "AND status='located' AND start_char<=? AND end_char>=? LIMIT 2",
                          (item["source_id"],item["start"],item["start"]+len(item["original"]))).fetchall()
    return rows[0][0] if len(rows)==1 else None


def merge_changes(records, proposed, view=None):
    ledger = records.setdefault("facts", {})
    changes = {}
    for item in proposed:
        if not item:
            continue
        target = (item["source_id"], item.get("table_id"), item.get("row"), item.get("column"), item.get("start"))
        key = next((k for k, fact in ledger.items() if target == (
            fact["source_id"], fact.get("table_id"), fact.get("row"), fact.get("column"), fact.get("start"))), None)
        if item["kind"] == "span":
            a = item["start"]
            b = a + len(item["original"])
            overlaps = [(k,f) for k,f in ledger.items() if f["kind"]=="span"
                        and f["source_id"]==item["source_id"] and k not in changes
                        and a < f["start"] + len(f["value"]) and f["start"] < b]
            if len(overlaps)>1:
                raise ConflictError("改动跨越多条已有修订，请分别修改")
            if overlaps:
                key,existing = overlaps[0]
                i = existing["start"]
                j = i+len(existing["value"])
                if i<=a and b<=j:
                    # Editing one word inside a prior correction updates the same
                    # decision. Replay still replaces its original full range.
                    value = existing["value"]
                    item = {**item,"start":i,"original":value,
                            "value":value[:a-i]+item["value"]+value[b-i:]}
                elif a<=i and j<=b:
                    old = item["original"]
                    ledger[key] = {**existing,"left":item["left"],"right":item["right"],
                                   "original":old[:i-a]+existing["original"]+old[j-a:]}
                else:
                    raise ConflictError("片段仅覆盖部分已有修订，请按完整字段修改")
        if not key and item["kind"] == "span" and view:
            if rid := located_record(view,item):
                item["record_id"]=rid
        # A single record may still contain multiple independent fields.
        key = key or "fact_" + fingerprint(target, item.get("record_id"), item.get("anchor"), item.get("source_revision"))[:32]
        if key in changes and changes[key]["value"] != item["value"]:
            raise ConflictError("同一事实存在两项不同的人工决定，请选择要保留的值")
        item["fact_id"] = key
        changes[key] = item
        previous = ledger.get(key, item)
        if key in ledger and item["value"] == previous["original"] and item.get("intent") != "rule":
            from .fact_comparison import follow_source
            follow_source(records,previous)
            ledger.pop(key)
            records.setdefault("history", []).append({
                "id": key, "action": "follow", "actor": item.get("actor", ""),
                "document_ids": [item["document_id"]]})
            continue
        ledger[key] = {**item, "original": previous["original"]}
        for field in ("anchor", "row_key", "field", "grid_revision", "left", "right", "source_revision", "record_id"):
            if field in previous:
                ledger[key][field] = previous[field]
    return list(changes.values())
