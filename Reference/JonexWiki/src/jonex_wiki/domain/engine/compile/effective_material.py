"""Publish changes once into the canonical reader files, never the uploaded file."""
from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from contextlib import closing, nullcontext
from decimal import Decimal
from io import BytesIO
import hashlib
import json
import os
import stat
import tempfile
import zlib
import re
import sqlite3
from jonex_wiki.domain.scope import date_keys

from .fact_changes import binding, field_names, located_record, _dates, grid, point, read_table, value_of, _same_date
from .table_navigation import full_table_path, full_table_file
from ..query.table_reader import full_table_body
from jonex_wiki.domain.reading.article_links import MARKDOWN_LINK, authored_link_targets, resolve_link
from jonex_wiki.domain.reading.authored_tables import _number, _SUM
from jonex_wiki.kernel.errors import ConflictError
from jonex_wiki.kernel.telemetry import current_runtime_telemetry, telemetry_stage


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def _tables(view):
    return {source["source_id"]: source for source in json.loads(view.read_bytes("sources/registry.json"))["sources"]}


def _locate(view, facts):
    """Only the original version or a unique unchanged contextual anchor can inherit a change."""
    if not facts:
        return []
    sources = _tables(view)
    changes = []
    for fact in facts.values():
        source = sources.get(fact["source_id"])
        if source and source["document_id"] != fact["document_id"]:
            raise ConflictError("来源身份与原修订不符，请核实文档")
        if not source:
            matches = [s for s in sources.values() if s["document_id"] == fact["document_id"]]
            if not matches:
                continue
            if len(matches)!=1:
                raise ConflictError("同一文档有多份新来源，请核对修订位置")
            source = matches[0]
            fact["source_id"] = source["source_id"]
            if fact["kind"] == "span":
                from jonex_wiki.domain.reading.direct_file_evidence import _BundleEvidenceAccess
                fact["source_path"] = _BundleEvidenceAccess(view._dir).article(fact["source_id"])
                if not fact["source_path"]:
                    raise ConflictError("来源未提供可修订的原文")
        saved = fact
        fact = dict(fact)
        if fact["kind"] == "span":
            text = view.read_text(fact["source_path"])
            token = fact["left"] + fact["original"] + fact["right"]
            updated = fact["left"] + fact["value"] + fact["right"]
            if text.count(token) != 1:
                if text.count(updated) == 1:
                    saved["start"] = text.index(updated) + len(fact["left"])
                    continue
                left, right = fact["left"], fact["right"]
                if min(len(left),len(right)) < 6 or text.count(left) != 1 or text.count(right) != 1:
                    raise ConflictError("修订所依据的原文已变化，请重新定位这条知识")
                a,b = text.index(left)+len(left), text.index(right)
                if not 0 <= b-a <= 1024 or "\n" in text[a:b]:
                    raise ConflictError("修订涉及多个段落，请重新定位这条知识")
                saved["original"] = fact["original"] = text[a:b]
                token = text[a-len(left):b+len(right)]
            saved["start"] = fact["start"] = text.index(token) + len(fact["left"])
            saved.pop("record_id",None)
            if rid := located_record(view,fact):
                saved["record_id"] = fact["record_id"] = rid
        else:
            with grid(view, source) as db:
                if view.file_reference(source["tables"]).sha256 != fact["grid_revision"]:
                    # A source hash participates in both native IDs. A new upload
                    # can change them even if the same sheet merely gained a row.
                    candidates = []
                    if not fact.get("anchor"):
                        raise ConflictError("缺少独立定位依据，请核对新版表格")
                    for raw in db.execute(
                            "SELECT t.* FROM logical_tables t JOIN sheets s USING(sheet_id) WHERE s.name=?",
                            (fact.get("sheet_name"),)):
                        table = dict(raw)
                        if table["table_id"] not in source.get("table_ids", ()):
                            continue
                        sheet, a, b = table["sheet_id"],table["row_start"],table["row_end"]
                        if fact.get("field"):
                            target, key, label = fact["field"]
                            names = {name:c for c,name in field_names(db,table).items()}
                            if target not in names or key not in names:
                                continue
                            for r, in db.execute("SELECT row_index FROM cells WHERE sheet_id=? AND "
                                    "column_index=? AND raw_value=? AND formula IS NULL AND row_index BETWEEN ? AND ?",
                                    (sheet,names[key],label,a+1,b)):
                                candidates.append((table,point(db,table,r,names[target])))
                                if len(candidates)>1:
                                    break
                        else:
                            # Legacy bindings require the entire verified row and header.
                            if not (table["column_start"] <= fact["column"] <= table["column_end"]):
                                continue
                            query = ("SELECT c.* FROM cells c WHERE c.sheet_id=? AND c.column_index=? "
                                     "AND c.row_index BETWEEN ? AND ? AND c.formula IS NULL AND coalesce(c.date_candidate,0)=0")
                            args = [sheet,fact["column"],a,b]
                            if fact.get("row_key"):
                                query += (" AND EXISTS(SELECT 1 FROM cells k WHERE k.sheet_id=c.sheet_id AND "
                                          "k.row_index=c.row_index AND k.column_index=? AND k.raw_value=?)")
                                args.extend(fact["row_key"])
                            for row in db.execute(query,args):
                                if binding(db,table,dict(row)) == fact["anchor"]:
                                    candidates.append((table,dict(row)))
                                if len(candidates)>1:
                                    break
                        if len(candidates)>1:
                            raise ConflictError("表格修订对应多个位置，请选择目标")
                    if len(candidates) != 1:
                        raise ConflictError("表格修订无法唯一对应新版记录，请重新选择目标")
                    table, cell = candidates[0]
                    from .fact_changes import make_cell, CellEdit
                    rebound = make_cell(view, fact["path"], full_table_path(fact["source_id"], table["table_id"]),
                        (source, table["table_id"]), CellEdit(
                            op="replace" if value_of(cell) else "add", table_id=table["table_id"],
                            expected=value_of(cell),value=fact["value"],
                            row=cell["row_index"],column=cell["column_index"]),relocate=True)
                    if rebound:
                        for key in ("conditions", "unique", "dated_unique", "row_key", "anchor", "field"):
                            fact[key] = rebound[key]
                    fact.update(row=cell["row_index"], column=cell["column_index"], dates=_dates(db,table,cell),
                                coordinate=cell["coordinate"], sheet_id=table["sheet_id"],
                                table_id=table["table_id"], table_path=full_table_path(fact["source_id"],table["table_id"]))
                    fact.update(grid_revision=view.file_reference(source["tables"]).sha256,
                                original=value_of(cell))
                    saved.update(fact)
                    if value_of(cell) == fact["value"]:
                        continue
                else:
                    table = read_table(db, fact["table_id"])
                cell = point(db, table, fact["row"], fact["column"])
                if value_of(cell) != fact["original"]:
                    raise ConflictError("表格记录已变化，无法安全继承原修改")
        changes.append(fact)
    return changes


def rebind(view, facts, *, records=None):
    """Locate against *pristine* evidence, then validate decisions before projection."""
    from .fact_decisions import reconcile_bindings
    return reconcile_bindings(view, facts, records, _locate)


_REFERENCES = re.compile(
    r"(?<![A-Z0-9_])(?:(?:'((?:[^']|'')+)'|([\w.]+))!)?\$?([A-Z]{1,3})\$?(\d+)"
    r"(?:\s*:\s*\$?([A-Z]{1,3})\$?(\d+))?",re.I)


def _formula_changes(db, by_sheet):
    """Follow direct and rectangular dependencies across sheets, including chained totals."""
    def column(token):
        n = 0
        for ch in token.upper():
            n = n * 26 + ord(ch) - 64
        return n

    names = {name.casefold():sid for sid,name in db.execute("SELECT sheet_id,name FROM sheets")}
    affected = {(sid,r,c):v for sid,items in by_sheet.items() for (r,c),v in items.items()}
    formulas = {}
    for row in db.execute("SELECT * FROM cells WHERE formula IS NOT NULL AND formula<>''"):
        sheet = row["sheet_id"]
        areas = []
        # Whole columns/rows, structured references, unresolved names and
        # dynamic expressions cannot safely retain the parser's cached result.
        expr = _REFERENCES.sub("0", row["formula"])
        residual = re.sub(r"\b[A-Za-z_][\w.]*\s*(?=\()", "", expr)
        uncertain = bool(re.search(r"[\w\[\]:!$]", re.sub(r"[0-9]", "", residual)))
        if uncertain:
            areas.append((None, 0, 0, 0, 0))
        for quoted, name, col1, r1, col2, r2 in _REFERENCES.findall(row["formula"]):
            sid = names.get((quoted or name).replace("''","'").casefold()) if quoted or name else sheet
            x, y = column(col1),column(col2 or col1)
            a, b = int(r1),int(r2 or r1)
            areas.append((sid,min(a,b),max(a,b),min(x,y),max(x,y)))
        formulas[sheet,row["row_index"],row["column_index"]] = (row, areas)

    def includes(areas, position):
        sheet,r,c = position
        return any(sheet==sid and a<=r<=b and x<=c<=y for sid,a,b,x,y in areas)

    pending = {}
    frontier = set(affected)
    while frontier:
        found = {pos for pos, (row,areas) in formulas.items() if
                 any(area[0] is None for area in areas) or
                 any(includes(areas, point) for point in frontier) or
                 re.search(r"\b(?:INDIRECT|OFFSET)\s*\(", row["formula"],re.I)}
        pending.update({pos:formulas.pop(pos) for pos in found})
        frontier = found
    while pending:
        ready = [pos for pos,(_,areas) in pending.items() if not any(includes(areas,p) for p in pending)]
        # Unknown functions and cycles must not retain the old result.
        for pos in ready or list(pending):
            row,areas = pending.pop(pos)
            result = None
            if ready and _SUM.fullmatch(row["formula"]) and len(areas)==1 and areas[0][0] is not None:
                sheet,a,b,x,y = areas[0]
                old = current = Decimal(0)
                valid = True
                for cell in db.execute("SELECT * FROM cells WHERE sheet_id=? AND row_index BETWEEN ? AND ? "
                                       "AND column_index BETWEEN ? AND ?",(sheet,a,b,x,y)):
                    key = (sheet,cell["row_index"],cell["column_index"])
                    original = value_of(dict(cell))
                    value = affected.get(key,original)
                    if value is None or cell["formula"] and cell["cached_value"] is None:
                        valid = False
                        break
                    before,after = _number(original or "0"),_number(value or "0")
                    if before is None or after is None:
                        valid = False
                        break
                    old += before
                    current += after
                if valid and old == _number(row["cached_value"]):
                    result = format(current,"f")
            affected[pos] = result
            yield pos,result


def update_grid(db, edits):
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA secure_delete=ON")
    by_sheet = defaultdict(dict)
    for edit in edits:
        table = read_table(db, edit["table_id"])
        r,c = edit["row"], edit["column"]
        cell = point(db, table, r, c)
        if table["sheet_id"] != edit["sheet_id"] or value_of(cell) != edit["original"]:
            raise ConflictError("表格目标与基础版本不符")
        if cell.get("empty_kind") == "not_stored":
            db.execute("INSERT OR IGNORE INTO cells(sheet_id,row_index,column_index,coordinate,raw_type,"
                       "date_candidate,hidden_row,hidden_column) VALUES (?,?,?,?,'s',0,0,0)",
                       (table["sheet_id"],r,c,cell["coordinate"]))
        by_sheet[table["sheet_id"]][r,c] = edit["value"]
    computed = list(_formula_changes(db, by_sheet))
    touched = set()
    for sheet, updates in by_sheet.items():
        for (r,c), value in updates.items():
            db.execute("UPDATE cells SET raw_value=?,cached_value=NULL,empty_kind=?,"
                       "raw_type=CASE WHEN raw_type='n' AND ? THEN 'n' ELSE 's' END "
                       "WHERE sheet_id=? AND row_index=? AND column_index=?",
                       (value or None, None if value else "blank", _number(value) is not None,sheet,r,c))
    for (sheet,r,c),value in computed:
        db.execute("UPDATE cells SET cached_value=? WHERE sheet_id=? AND row_index=? AND column_index=?",
                   (value,sheet,r,c))
        by_sheet[sheet][r,c] = value
    for sheet, updates in by_sheet.items():
        for (r,c), value in updates.items():
            db.execute("DELETE FROM table_terms WHERE sheet_id=? AND row_index=? AND column_index=?",(sheet,r,c))
            for tid, in db.execute("SELECT table_id FROM logical_tables WHERE sheet_id=? AND "
                                   "? BETWEEN row_start AND row_end AND ? BETWEEN column_start AND column_end",
                                   (sheet,r,c)):
                touched.add(tid)
                if value:
                    db.execute("INSERT INTO table_terms VALUES(?,?,?,?,?)",(tid,value,sheet,r,c))
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='table_observations'").fetchone():
        for tid in touched:
            # The parser's original HTML can contain an entire obsolete copy.
            db.execute("UPDATE table_observations SET raw_item_json=json_remove(raw_item_json, "
                       "'$.text', '$.raw_item') WHERE table_id=? AND json_valid(raw_item_json)", (tid,))
    return touched


def _preview_rows(db, text, edits):
    """Match the parser's exact sheet + range marker. Never search by cell value."""
    from .source_prep.spreadsheet_view import _display

    if "样例（最多 20 行，不代表全表）" not in text:
        return {}
    result = {}
    db.row_factory = sqlite3.Row
    for sid, in db.execute("SELECT sheet_id FROM sheets"):
        for t in db.execute("SELECT t.*, s.name FROM logical_tables t JOIN sheets s USING(sheet_id) "
                            "WHERE sheet_id=?", (sid,)):
            a, b, x, y = t["row_start"], t["row_end"], t["column_start"], t["column_end"]
            marker = f"工作表：{t['name']}；范围：R{a}C{x}:R{b}C{y}；解释状态："
            if marker not in text:
                continue
            prefix = "样例（最多 20 行，不代表全表）：\n"
            start = text.find(prefix, text.index(marker))
            if start == -1 or text.count(marker) != 1:
                raise ConflictError("表格样例定位不唯一，请重新编译来源")
            cells = {(v["row_index"], v["column_index"]): dict(v) for v in db.execute(
                "SELECT * FROM cells WHERE sheet_id=? AND row_index BETWEEN ? AND ? "
                "AND column_index BETWEEN ? AND ?", (sid,a,min(b,a+20),x,y))}
            for row in range(a, min(b,a+20)+1):
                result[t["table_id"],row] = (start + len(prefix),
                    " | ".join(_display(cells.get((row,col), {})) for col in range(x,y+1)))
    return result


def _markdown_cells(db, edits, path, text):
    """PDF/native tables can also appear as literal Markdown in the source.

    Bind against a complete row. A value appearing in more than one table
    cannot locate a row on its own, even when it looks like a rare amount.
    """
    changes = []
    if "|" not in text:
        return changes
    for edit in edits:
        table = read_table(db, edit["table_id"])
        values = {c: value for c,value in db.execute(
            "SELECT column_index,raw_value FROM cells WHERE sheet_id=? AND row_index=? AND "
            "column_index BETWEEN ? AND ?", (table["sheet_id"],edit["row"],
                                             table["column_start"],table["column_end"]))}
        row = [str(values.get(c) or "") for c in range(table["column_start"],table["column_end"]+1)]
        if len(row) < 2 or not any(row):
            continue
        index = edit["column"] - table["column_start"]
        line = "| " + " | ".join(row) + " |"
        if line not in text:
            continue
        if text.count(line) != 1:
            raise ConflictError("来源包含重复表格行，请先核对对应位置")
        pos = text.index(line) + 2 + sum(len(x)+3 for x in row[:index])
        changes.append(dict(start=pos,original=row[index],value=edit["value"],source_path=path))
    return changes


def _project_grid(db, edits, path, text, spans):
    db.row_factory = sqlite3.Row
    before = _preview_rows(db, text, edits)
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='table_observations'").fetchone():
        from html import escape
        for edit in edits:
            if not edit.get("unique") or not edit["original"]:
                continue
            for raw, in db.execute("SELECT raw_item_json FROM table_observations WHERE table_id=?",
                                   (edit["table_id"],)):
                token = ">" + escape(edit["original"]) + "</td>"
                for m in re.finditer(re.escape(token),raw or ""):
                    left = raw[max(0,m.start()-80):m.start()].split("<tr>")[-1]
                    if len(left)>10:
                        edit.setdefault("_mirrors",[]).append(
                            (left+token, left+">"+escape(edit["value"])+"</td>"))
    if not before:
        for item in _markdown_cells(db, edits, path, text):
            spans[edits[0]["source_id"]].append(item)
        for entries in spans.values():
            entries.sort(key=lambda entry:entry["start"])
    touched = update_grid(db, edits)
    if before:
        after = _preview_rows(db, text, edits)
        offsets = {}
        for key, (start, old) in before.items():
            tid, _ = key
            if tid not in touched:
                continue
            pos = offsets.get(tid, start)
            offsets[tid] = pos + len(old) + 1
            value = after[key][1]
            if old == value:
                continue
            if text[pos:pos+len(old)] != old:
                raise ConflictError("表格样例和原生单元格不一致，无法同步修改")
            spans[edits[0]["source_id"]].append(dict(start=pos,original=old,value=value,source_path=path))
        for entries in spans.values():
            entries.sort(key=lambda entry:entry["start"])
    return touched


def _move(position, edits, *, end=False):
    if position is None:
        return position
    delta = 0
    for edit in edits:
        a, old, new = edit["start"], edit["original"], edit["value"]
        b = a + len(old)
        if position < a or (position == a and (old or not end)):
            break
        if position < b:
            return a + delta + (len(new) if end else 0)
        delta += len(new) - len(old)
    return position + delta


class _SpanOffsets:
    """Map a batch of validated, ordered edits without rescanning it for every span."""

    def __init__(self, edits):
        self.starts = []
        self.ends = []
        self.new_lengths = []
        self.shifts = [0]
        self.insertions = defaultdict(int)
        for edit in edits:
            a = edit["start"]
            old, new = len(edit["original"]), len(edit["value"])
            self.starts.append(a)
            self.ends.append(a + old)
            self.new_lengths.append(new)
            self.shifts.append(self.shifts[-1] + new - old)
            if not old:
                self.insertions[a] += new

    def move(self, position, *, end=False):
        if position is None:
            return None
        i = bisect_left(self.starts, position)
        if i and position < self.ends[i - 1]:
            return self.starts[i - 1] + self.shifts[i - 1] + (self.new_lengths[i - 1] if end else 0)
        return position + self.shifts[i] + (self.insertions.get(position, 0) if end else 0)

    def intersects(self, start, end):
        i = bisect_left(self.starts, end)
        return i > 0 and start < self.ends[i - 1]


def _edited_text(text, edits):
    boundary = len(text)
    parts = []
    for edit in reversed(edits):
        a = edit["start"]
        b = a + len(edit["original"])
        if not 0 <= a <= b <= boundary or text[a:b] != edit["original"]:
            raise ConflictError("原文已变化或修改范围重叠，请重新定位")
        parts.extend((text[b:boundary], edit["value"]))
        boundary = a
    parts.append(text[:boundary])
    return "".join(reversed(parts))


def _replace_literal(text, edit):
    old, new = edit["original"], edit["value"]
    if not old or old == new:
        return text
    # Do not update the substring of another word or the prefix of the new value.
    pattern = re.escape(old)
    if old[0].isascii() and old[0].isalnum():
        pattern = r"(?<![a-zA-Z0-9])" + pattern
    if old[-1].isascii() and old[-1].isalnum():
        pattern += r"(?![a-zA-Z0-9])"
    if edit["kind"] == "cell" and len(old) == 1 and not old.isascii():
        pattern = r"(?<![\u3400-\u9fff])" + pattern + r"(?![\u3400-\u9fff])"
    if new and old in new:
        # Exclude already-correct values, even if the change adds a prefix.
        i = new.index(old)
        if i:
            pattern = "(?<!" + re.escape(new[:i]) + ")" + pattern
        if i+len(old) < len(new):
            pattern += "(?!" + re.escape(new[i+len(old):]) + ")"
    matches = list(re.finditer(pattern, text))
    if len(matches) == 1:
        match = matches[0]
        left, right = text[:match.start()], text[match.end():]
        if not new:
            if right.startswith(("、", "，", ", ")):
                right = right[1:].lstrip()
            elif left.endswith(("、", "，", ",")):
                left = left[:-1]
        return left + new + right
    return text


def _cites_span(path, text, edit):
    for link in MARKDOWN_LINK.finditer(text):
        if resolve_link(path,link[2]) != edit["source_path"]:
            continue
        span = re.search(r"[#&]span=(\d+)-(\d+)",link[2])
        if span and int(span[1]) <= edit["start"] < int(span[2]):
            return True
    return False


def anchored_quote(path, body, edit, field):
    """Require a unique quote and a registered range even if the link moved."""
    if edit["kind"]!="span" or not _cites_span(path,body,edit):
        return None
    for width in (24,12,6):
        left,right = edit["left"][-width:],edit["right"][:width]
        phrase = left+edit[field]+right
        if len(left)+len(right)>=10 and body.count(phrase)==1:
            return phrase,len(left)
    return None


def _patch(before, after, offset=0):
    """A minimal replacement relative to the immutable input buffer."""
    from os.path import commonprefix
    i = len(commonprefix((before, after)))
    j = len(commonprefix((before[i:][::-1], after[i:][::-1])))
    return offset + i, offset + len(before) - j, after[i:len(after)-j]


def _parallel(text, patches):
    end = len(text) + 1
    previous = None
    for a, b, value in sorted(set(patches), reverse=True):
        if b > end or previous == a:
            raise ConflictError("多条修订命中同一段内容，请核对适用范围")
        text = text[:a] + value + text[b:]
        previous = end = a
    return text


def _quantity_citations(lines):
    """The same next-citation lookup as quantity_citation, in one reverse pass."""
    from .fact_changes import _citation_boundary
    following = None
    result = list(lines)
    for n in range(len(lines) - 1, -1, -1):
        line = lines[n]
        candidate = line.strip()
        if not candidate:
            if following:
                result[n] = following
            continue
        # For subsequent lines, a boundary stops the search even if the
        # boundary line also contains a Markdown reference.
        boundary = _citation_boundary(candidate)
        cited = bool(MARKDOWN_LINK.search(line))
        if not boundary and not cited and following:
            result[n] = following
        if boundary:
            following = None
        elif cited:
            following = candidate
    return result


def propagate(bodies, changes):
    """Only rewrite literal projections with a matching evidence link and scope."""
    if not changes:
        return {}
    touched = {}
    for path, text in bodies.items():
        links = set(authored_link_targets(path, text))
        relevant = [e for e in changes if e.get("table_path",e.get("source_path")) in links]
        if not relevant:
            continue
        spans = defaultdict(list)
        for edit in relevant:
            if edit["kind"] == "span":
                spans[edit["source_path"]].append(edit)
        for values in spans.values():
            values.sort(key=lambda edit: edit["start"])
        offsets = {target: _SpanOffsets(values) for target, values in spans.items()}

        def remap(link):
            mapping = offsets.get(resolve_link(path, link[2]))
            if not mapping:
                return link[0]
            def adjusted(match):
                a, b = map(int, match.groups())
                return f"span={mapping.move(a)}-{mapping.move(b,end=True)}"
            return re.sub(r"span=(\d+)-(\d+)", adjusted, link[0])

        quotes = {id(e):anchored_quote(path,text,e,"original") for e in relevant if e["kind"]=="span"}
        already = {id(e) for e in relevant if e["kind"]=="span" and anchored_quote(path,text,e,"value")}
        # A paragraph may have several claims sharing just one terminal link.
        # Bind repeated quotations by their verified order within this source.
        positions={}
        grouped=defaultdict(list)
        for e in relevant:
            if e["kind"]=="span" and e.get("context_key") and _cites_span(path,text,e):
                left,right=e["left"].split("\n")[-1][-12:],e["right"].split("\n")[0][:12]
                grouped[(e["source_path"],left,e["original"],right)].append(e)
        for (_,left,old,right),rows in grouped.items():
            needle=left+old+right
            if needle and text.count(needle)==len(rows):
                for m,e in zip(re.finditer(re.escape(needle),text),sorted(rows,key=lambda r:r["start"])):
                    pos=m.start()+len(left)
                    positions[id(e)]=(text.count("\n",0,pos),pos-text.rfind("\n",0,pos)-1)
        lines = text.splitlines(keepends=True)
        cell_edits = any(edit["kind"] == "cell" for edit in relevant)
        quantity_edits = {id(edit): edit["quantity"] for edit in relevant if edit.get("quantity")}
        quantity_lines = _quantity_citations(lines) if quantity_edits else ()
        if quantity_edits:
            from .quantity_edits import quantity_change
            quantity_edits = {key: quantity_change(change["before"], change["after"])
                              for key, change in quantity_edits.items()}
        for n, line in enumerate(lines):
            if line.lstrip().startswith(("#", "!")):
                continue
            linked = set(authored_link_targets(path, line)) if cell_edits else ()
            patches = []
            for edit in relevant:
                if edit["kind"] == "cell":
                    if not _same_date(line, edit["dates"]):
                        continue
                    if edit["table_path"] not in linked:
                        # Writers may cite the source paragraph in the sentence
                        # and put the actual table link at the end of the section.
                        field = edit.get("row_key")
                        label = str(field[1]).strip().casefold() if field else ""
                        if (not edit.get("unique") or len(label)<2 or label not in line.casefold()
                                or f"sources/articles/{edit['source_id']}.md" not in linked):
                            continue
                    if not edit.get("unique", True) and not edit.get("dated_unique"):
                        continue
                    if not edit.get("unique", True) and not date_keys(line):
                        continue
                elif id(edit) in positions:
                    line_no, start=positions[id(edit)]
                    if n==line_no:
                        patches.append((start,start+len(edit["original"]),edit["value"]))
                    continue
                elif edit.get("quantity"):
                    if not _cites_span(path, quantity_lines[n], edit):
                        continue
                    from .quantity_edits import quantities
                    before, after = quantity_edits[id(edit)]
                    masked = MARKDOWN_LINK.sub(lambda m: " " * len(m[0]), line)
                    matches = [q for q in quantities(masked)
                               if q.unit == before.unit and q.amount == before.amount]
                    if len(matches) == 1:
                        token = matches[0]
                        patches.append((token.start, token.end, token.render(after.amount)))
                    continue
                elif id(edit) in already:
                    continue
                elif anchor := quotes.get(id(edit)):
                    # A paragraph can contain the same number for two different
                    # fields. Change the confirmed position only, once.
                    phrase,offset = anchor
                    if phrase in line:
                        start = line.index(phrase)+offset
                        patches.append((start, start + len(edit["original"]), edit["value"]))
                    continue
                elif not _cites_span(path,line,edit):
                    continue
                elif any(ch.isdigit() for ch in edit["original"]):
                    # A broad span containing the same digits is not a field
                    # binding. Short standalone values need exact neighbours.
                    needle = edit["left"][-4:]+edit["original"]+edit["right"][:4]
                    if needle not in line:
                        continue
                parts = re.split(r"(\[[^\]\n]+\]\([^\n)]+\))", line)
                offset = 0
                for i, part in enumerate(parts):
                    if not i % 2:
                        result = _replace_literal(part, edit)
                        if result != part:
                            patches.append(_patch(part, result, offset))
                    offset += len(part)
            lines[n] = _parallel(line, patches)
        updated = MARKDOWN_LINK.sub(remap, "".join(lines)) if spans else "".join(lines)
        if updated != text:
            touched[path] = updated.encode()
    return touched


def _update_records(db, source, old, new, offsets, revision):
    """Rebuild only records whose evidence intersects the batch's changed range."""
    from .material_aggregation import fts_text, record_labels, encoded
    affected = {}
    for rid, index, a, b in db.execute(
            "SELECT record,span_no,start_char,end_char FROM record_locations WHERE source_id=? "
            "AND status='located' AND start_char<=? AND end_char>=?",
            (source, offsets.ends[-1], offsets.starts[0])):
        excerpt = new[offsets.move(a):offsets.move(b, end=True)]
        if old[a:b] != excerpt:
            affected.setdefault(rid, {})[index] = excerpt
    changes = {}
    for rid, excerpts in affected.items():
        row = db.execute("SELECT ordinal,payload FROM records WHERE id=?", (rid,)).fetchone()
        if row is None:  # Lightweight catalogs may only carry a claim location.
            continue
        oid, raw = row
        record = json.loads(zlib.decompress(raw))
        labels = record_labels(record)
        names = fts_text(" ".join(v[0] for v in labels.values()))
        db.execute("INSERT INTO search(search,rowid,names,body) VALUES('delete',?,?,?)",
                   (oid, names, fts_text(record.get("proposition", ""))))
        for index, excerpt in excerpts.items():
            span = record["source_spans"][index]
            span.update(text=excerpt, source_sha256=revision,
                        passage_text_sha256=hashlib.sha256(excerpt.encode()).hexdigest())
            if "source_excerpt" in span:
                span["source_excerpt"] = excerpt
            if isinstance(span.get("start_char"), int):
                span["end_char"] = span["start_char"] + len(excerpt)
        from .source_contribution import normalize_proposition, qualifiers
        proposition = "\n".join(dict.fromkeys(excerpts.values()))
        record.update(proposition=proposition, normalized_proposition=normalize_proposition(proposition),
                      qualifiers=qualifiers(proposition), original_names={}, entity_mentions=[],
                      link_proposals=[], topic_hint="")
        for ref in record.get("evidence", []):
            if ref.get("source_id") == source:
                ref["excerpt"] = proposition
        changes[rid] = proposition
        db.execute("DELETE FROM occurrences WHERE record=?", (oid,))
        db.execute("UPDATE records SET payload=? WHERE ordinal=?", (zlib.compress(encoded(record).encode()), oid))
        db.execute("INSERT INTO search(rowid,names,body) VALUES(?,?,?)", (oid, "", fts_text(record["proposition"])))


    return changes


def json_line_candidates(identifiers):
    """Cheap negative test for string identifiers in UTF-8 JSONL.

    The full JSON parser still resolves any plausible match. A JSON string
    may use Unicode escapes, optional escaped slashes, or UTF-16/32 input;
    those forms must never be excluded merely because bytes differ.
    """
    identifiers = tuple(set(identifiers))
    if not all(isinstance(value, str) for value in identifiers):
        return lambda line: True
    needles = tuple(_json(value)[1:-1] for value in identifiers)
    escaped_slash = any(b"/" in value for value in needles)
    if len(needles) == 1:
        needle, = needles

        def possible(line):
            return (needle in line or b"\\u" in line or b"\x00" in line
                    or escaped_slash and b"\\/" in line)
    else:
        def possible(line):
            return (any(needle in line for needle in needles) or b"\\u" in line or b"\x00" in line
                    or escaped_slash and b"\\/" in line)
    return possible


def _legacy_claim_line_pairs(db, lines, revised):
    # An automatically extracted quote is no longer a verbatim excerpt of
    # the archived passage. Never certify the revised value as an original.
    links = defaultdict(set)
    for claim_id, page, record in db.execute(
            "SELECT claim_id,page_path,record_id FROM legacy_claims WHERE record_id IN (SELECT value FROM json_each(?))",
            (_json(list(revised)).decode(),)):
        links[claim_id,page].add(record)
    if not links:
        for line in lines:
            yield line, line
        return
    possible = json_line_candidates(claim_id for claim_id, _ in links)
    for line in lines:
        if not possible(line) or not line.strip():
            yield line, line
            continue
        row = json.loads(line)
        targets = links.get((row.get("claim_id"),row.get("page_path")))
        if not targets:
            yield line, line
            continue
        row.update(text="\n".join(dict.fromkeys(revised[rid] for rid in sorted(targets))),
                   source_spans=[], evidence=[], unresolved_evidence=[],
                   support_status="NOT_ENOUGH_INFO", support_reason="superseded_by_authored_evidence")
        yield line, _json(row)+b"\n"


def _legacy_claims(db, raw, revised):
    output = BytesIO()
    for _, projected in _legacy_claim_line_pairs(db, BytesIO(raw), revised):
        output.write(projected)
    return output.getvalue()


def _span_index(db, source, old, new, offsets, write):
    """Shift offsets exactly once, including all unaffected following pages."""
    from .material_aggregation import fts_text
    revision = hashlib.sha256(new.encode()).hexdigest()
    recorder = current_runtime_telemetry()
    with telemetry_stage(recorder, "final_effective_records"):
        revised = _update_records(db, source, old, new, offsets, revision)
    db.execute("UPDATE objects SET revision=?,payload=json_set(payload,'$.canonical_text_digest',?) "
               "WHERE kind='source' AND id=?", (revision,revision,source))
    # All source locators adopt the source checksum. Only the affected
    # coordinate interval needs individual mapping; a fixed-width replacement
    # cannot shift the boundaries after its right edge.
    for table in ("source_page_spans", "record_locations", "units"):
        db.execute(f"UPDATE {table} SET source_revision=? WHERE source_id=?", (revision, source))
        where = "source_id=? AND end_char>=?"
        params = (source, offsets.starts[0])
        if offsets.shifts[-1] == 0:
            where += " AND start_char<=?"
            params += (offsets.ends[-1],)
        changed_rows = []
        for rid, a, b in db.execute(f"SELECT rowid,start_char,end_char FROM {table} WHERE {where}", params):
            start, last = offsets.move(a), offsets.move(b, end=True)
            if (a, b) != (start, last):
                changed_rows.append((start, last, rid))
        db.executemany(f"UPDATE {table} SET start_char=?,end_char=? WHERE rowid=?", changed_rows)

    from .coherent_catalog import digest
    changed_units, changed_objects = [], []
    for oid, uid, title, path, payload, previous_content in db.execute(
            "SELECT ordinal,objects.id,title,path,payload,units.content_revision "
            "FROM units CROSS JOIN objects ON objects.kind='unit' AND objects.id=units.id "
            "WHERE units.source_id=? AND json_extract(objects.payload,'$.source_id')=?",
            (source, source)).fetchall():
        data = json.loads(payload)
        a, b = data["start_char"], data["end_char"]
        i, j = offsets.move(a), offsets.move(b, end=True)
        after = new[i:j]
        # Units strictly outside the edited interval preserve their content
        # even when upstream edits shift their absolute coordinates. Avoid
        # slicing a second large string solely to compare equal text.
        before = after if b < offsets.starts[0] or a > offsets.ends[-1] else old[a:b]
        scope = data.setdefault("scope", {})
        if before != after:
            for search, in db.execute("SELECT id FROM catalog_search_objects WHERE object=? AND origin='object'", (oid,)):
                db.execute("INSERT INTO catalog_search(catalog_search,rowid,title,body) VALUES('delete',?,?,?)",
                           (search, fts_text(title), fts_text(before)))
                db.execute("INSERT INTO catalog_search(rowid,title,body) VALUES(?,?,?)",
                           (search, fts_text(title), fts_text(after)))
            if path:
                write(path, before, after)
        # Recompute the content identity from the exact body and heading.
        # Old revisions may predate the current heading/locator contract.
        content = digest([after, scope.get("heading_path"), scope.get("original_article_title")])
        scope["body_sha256"] = hashlib.sha256(after.encode()).hexdigest()
        data.update(start_char=i, end_char=j, source_revision=revision, content_revision=content)
        scope.update(article_start=i, article_end=j)
        if content != previous_content:
            changed_units.append((content, uid))
        changed_objects.append((digest([revision, i, j, content]), _json(data).decode(), oid))
    db.executemany("UPDATE units SET content_revision=? WHERE id=?", changed_units)
    db.executemany("UPDATE objects SET revision=?,payload=? WHERE ordinal=?", changed_objects)

    return revised


def _claim_line_pairs(lines, offsets_by_source, originals, texts):
    possible = json_line_candidates(offsets_by_source)
    for line in lines:
        if not line.strip():
            yield line, b""
            continue
        if not possible(line):
            yield line, line.rstrip(b"\r\n") + b"\n"
            continue
        claim = json.loads(line)
        changed = False
        for loc in claim.get("source_locations", ()):
            source = loc.get("source_id")
            if source not in offsets_by_source or loc.get("status") != "located":
                continue
            a,b = loc["start_char"],loc["end_char"]
            offsets = offsets_by_source[source]
            i,j = offsets.move(a),offsets.move(b,end=True)
            if (a, b) != (i, j):
                loc.update(start_char=i,end_char=j)
                changed = True
            if originals[source][a:b] != texts[source][i:j]:
                changed = True
                claim["proposition"] = texts[source][i:j]
                from jonex_wiki.domain.scope import qualifiers
                claim["qualifiers"] = qualifiers(claim["proposition"])
                claim["name_leads"] = []
                claim["relation_leads"] = []
        projected = _json(claim) + b"\n" if changed else line.rstrip(b"\r\n") + b"\n"
        yield line, projected


def _claims(raw, offsets_by_source, originals, texts):
    lines = BytesIO(raw) if isinstance(raw, (bytes, bytearray, memoryview)) else raw
    for _, projected in _claim_line_pairs(lines, offsets_by_source, originals, texts):
        if projected:
            yield projected


def _rewrite_claim_lines(staging, files, path, transform):
    """Hash the registered input and atomically replace it only if bytes change.

    A changed line starts an output file. Copy its preceding bytes from
    the still-open source inode and verify that prefix against the first pass.
    Unchanged files need no temporary output and shared inodes are never edited.
    """
    target = staging / path
    if (path not in {"claims.jsonl", "claims/index.jsonl"} or path not in files
            or not target.resolve().is_relative_to(staging.resolve())):
        raise ValueError("UNREGISTERED_EFFECTIVE_MATERIAL")

    def identity(info):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    temp = None
    try:
        with os.fdopen(os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or identity(info) != identity(target.lstat()):
                raise ValueError("INVALID_CLAIM_PROJECTION_SOURCE")
            input_hash = hashlib.sha256()
            prefix_size = 0
            for original, projected in transform(source):
                if temp is None:
                    if original == projected:
                        input_hash.update(original)
                        prefix_size += len(original)
                        continue
                    temp = tempfile.NamedTemporaryFile(dir=target.parent, suffix=".tmp", delete=False)
                    output_hash = hashlib.sha256()
                    copied = 0
                    while copied < prefix_size:
                        chunk = os.pread(source.fileno(), min(1024*1024, prefix_size - copied), copied)
                        if not chunk:
                            raise ValueError("INVALID_CLAIM_PROJECTION_PREFIX")
                        temp.write(chunk)
                        output_hash.update(chunk)
                        copied += len(chunk)
                    if output_hash.digest() != input_hash.digest():
                        raise ValueError("INVALID_CLAIM_PROJECTION_PREFIX")
                input_hash.update(original)
                temp.write(projected)
                output_hash.update(projected)
            if (input_hash.hexdigest() != files[path]
                    or identity(os.fstat(source.fileno())) != identity(info)
                    or identity(target.lstat()) != identity(info)):
                raise ValueError("CLAIM_PROJECTION_SOURCE_CHANGED")
            if temp is not None and output_hash.hexdigest() != files[path]:
                temp.close()
                os.replace(temp.name, target)
                files[path] = output_hash.hexdigest()
                temp = None
    finally:
        if temp is not None:
            temp.close()
            os.unlink(temp.name)


def _changes(edits):
    cells, spans = defaultdict(list), defaultdict(list)
    for item in edits:
        (cells if item["kind"] == "cell" else spans)[item["source_id"]].append(item)
    for entries in spans.values():
        entries.sort(key=lambda e:e["start"])
    return cells,spans


def writer_material(view, facts, records=None):
    """Expose effective inputs to automatic writing without modifying its sealed parent."""
    from .fact_comparison import plan
    changes = rebind(view, facts) if records is None else plan(view,records)
    if records is not None and not changes:
        return None
    cells,spans = _changes(changes)
    sources = _tables(view) if cells else {}
    result = {}
    if cells:
        from jonex_wiki.domain.reading.direct_file_evidence import _BundleEvidenceAccess
        access = _BundleEvidenceAccess(view._dir)
    for sid, edits in cells.items():
        path = access.article(sid)
        text = view.read_text(path) if path else ""
        with grid(view,sources[sid]) as db, closing(sqlite3.connect(":memory:")) as local:
            db.backup(local)
            for tid in _project_grid(local, edits, path, text, spans):
                result[full_table_path(sid,tid)] = full_table_body(local,sid,tid)
    # Keep the source's offsets while assembling packets, then substitute only
    # within the applicable evidence spans, before serialization to the model.
    return result,spans


def materialize(staging, files, records, write, detach, *, dependency_cache=None,
                digest_catalog=True, stream_claims=False):
    """All mutations are copy-on-write and precede the publication digest.

    With stream_claims enabled, the two JSONL projections update the supplied
    file checksums themselves. Callers needing claim-specific write callback
    side effects keep the default byte-based path.
    """
    from .coherent_catalog import index_native_cells
    changes = records.pop("pending", [])
    if not changes:
        return
    from jonex_wiki.adapters.immutable_packs import Packs, drop_stale
    packs = Packs(staging)
    cells,spans = _changes(changes)
    sources = {s["source_id"]:s for s in json.loads((staging/"sources/registry.json").read_bytes())["sources"]}
    catalog = staging/"catalog.sqlite"
    if catalog.is_file():
        with telemetry_stage(current_runtime_telemetry(), "final_effective_detach"):
            detach(catalog)
    def replace_file(path,old,new):
        if path in files and old:
            text = packs.read(staging, path, files).decode("utf-8")
            if text.count(old) == 1:
                write(path, text.replace(old,new,1).encode())
    changed = set()
    with (closing(sqlite3.connect(catalog)) if catalog.is_file() else nullcontext(None)) as db:
        if db:
            db.execute("PRAGMA secure_delete=ON")
        for sid,edits in cells.items():
            path = sources[sid]["tables"]
            if path not in files or not (staging/path).resolve().is_relative_to(staging.resolve()):
                raise ValueError("UNREGISTERED_GRID")
            detach(staging/path)
            with closing(sqlite3.connect(staging/path)) as data:
                data.row_factory = sqlite3.Row
                data.execute("PRAGMA secure_delete=ON")
                data.execute("BEGIN")
                article = f"sources/articles/{sid}.md"
                if db:
                    owner = db.execute("SELECT path FROM objects WHERE kind='source' AND id=?", (sid,)).fetchone()
                    if owner:
                        article = owner[0]
                text = (staging/article).read_text() if article in files else ""
                touched = _project_grid(data, edits, article, text, spans)
                affected = {(sid,tid) for tid in touched}
                if db:
                    index_native_cells(db,staging,changed=affected,remove=True)
                data.commit()
                for tid in touched:
                    target = full_table_path(sid,tid)
                    if target in files:
                        write(target,full_table_file(data,sid,tid,path))
                changed.update(affected)
            with (staging/path).open("rb") as stream:
                files[path] = hashlib.file_digest(stream,"sha256").hexdigest()
        if db and changed:
            index_native_cells(db,staging,changed=changed)
        if changed and "compile_agent.json" in files:
            info = json.loads((staging/"compile_agent.json").read_bytes())
            for _,tid in changed:
                info.get("table_navigation",{}).pop(tid,None)
            write("compile_agent.json",_json(info))
        old_texts,new_texts,revised = {},{},{}
        offsets_by_source = {}
        recorder = current_runtime_telemetry()
        for sid, edits in spans.items():
            path = edits[0]["source_path"]
            if path not in files:
                raise ValueError("UNREGISTERED_SOURCE")
            old = old_texts[sid] = (staging/path).read_text()
            new = new_texts[sid] = _edited_text(old,edits)
            offsets = offsets_by_source[sid] = _SpanOffsets(edits)
            write(path,new.encode())
            for fact in (*records.get("facts",{}).values(),*records.get("source_effects",{}).values()):
                if fact["source_id"] == sid and fact["kind"] == "span":
                    fact["start"] = offsets.move(fact["start"])
            if db:
                with telemetry_stage(recorder, "final_effective_span_index"):
                    revised.update(_span_index(db,sid,old,new,offsets,replace_file))
        if db and revised and "claims.jsonl" in files:
            with telemetry_stage(recorder, "final_effective_legacy_claims"):
                path = "claims.jsonl"
                if stream_claims:
                    _rewrite_claim_lines(staging, files, path,
                                         lambda lines: _legacy_claim_line_pairs(db, lines, revised))
                else:
                    raw = (staging/path).read_bytes()
                    effective = _legacy_claims(db,raw,revised)
                    if raw != effective:
                        write(path,effective)
        if spans and "claims/index.jsonl" in files:
            with telemetry_stage(recorder, "final_effective_claim_index"):
                path = "claims/index.jsonl"
                if stream_claims:
                    _rewrite_claim_lines(staging, files, path,
                                         lambda lines: _claim_line_pairs(lines, offsets_by_source, old_texts, new_texts))
                else:
                    raw = (staging/path).read_bytes()
                    output = BytesIO()
                    for line in _claims(raw,offsets_by_source,old_texts,new_texts):
                        output.write(line)
                    effective = output.getvalue()
                    if raw != effective:
                        write(path,effective)
        from .publication_projection import refresh_projections
        refresh_projections(staging, files, db, cells, spans, old_texts, revised, write,
                            dependency_cache=dependency_cache, packs=packs)
        drop_stale(packs, files)
        if db:
            with telemetry_stage(recorder, "final_effective_commit"):
                db.commit()
    # A caller that will immediately rebuild and seal the index may omit the
    # intermediate digest. It still must hash the final SQLite bytes before
    # publication; all existing callers request the digest by default.
    if digest_catalog and catalog.is_file():
        with telemetry_stage(recorder, "final_effective_catalog_digest"):
            with catalog.open("rb") as stream:
                files["catalog.sqlite"] = hashlib.file_digest(stream,"sha256").hexdigest()
