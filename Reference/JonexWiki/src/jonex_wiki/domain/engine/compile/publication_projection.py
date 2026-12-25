"""Keep derived reader artifacts in step with the edited primary evidence."""
from __future__ import annotations

from collections import defaultdict
from os.path import commonprefix
import hashlib
import json
import zlib

from jonex_wiki.domain.engine.json_artifacts import MARKER, load_json_artifact
from jonex_wiki.kernel.telemetry import count_work, current_runtime_telemetry, telemetry_stage


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()


def _forget(root, files, path, packs=None):
    if path in files:
        if packs and packs.get(path, files[path]):
            files.pop(path)
            return
        if not (root / path).resolve().is_relative_to(root.resolve()):
            raise ValueError("INVALID_ARTIFACT_PATH")
        (root / path).unlink()
        files.pop(path)


def _records(root, files, db, revised, write):
    """Publish the same effective records as the search index, including its reverse keys."""
    path = "source_contributions.json"
    if not revised or path not in files:
        return
    from .contribution_delta import project
    shard_digest = project(root, files, db, revised, write)
    if shard_digest is not None:
        _manifest_digest(root, files, write, shard_digest)
        return
    data = load_json_artifact(lambda p: (root / p).read_bytes(), path)
    index = defaultdict(list)
    for record in data["records"]:
        rid = record["record_id"]
        if rid in revised:
            row = db.execute("SELECT payload FROM records WHERE id=?", (rid,)).fetchone()
            updated = json.loads(zlib.decompress(row[0]))
            record.update({key:updated[key] for key in record if key in updated})
        index[record["normalized_proposition"]].append(rid)
    data["fact_index"] = {key: sorted(rows) for key,rows in index.items()}
    data.pop("digest", None)
    # Encode each canonical field once. The digest itself is a top-level
    # member and does not participate in the digest input. Insert it between
    # its sorted neighbours after hashing the immutable canonical bytes.
    from .bundle_codec import _canonical_bytes
    before = _canonical_bytes({key: value for key, value in data.items() if key < "digest"})
    after = _canonical_bytes({key: value for key, value in data.items() if key > "digest"})
    prefix = before[1:-1] + b"," if len(before) > 2 else b""
    suffix = b"," + after[1:-1] if len(after) > 2 else b""
    checksum = hashlib.sha256()
    checksum.update(b"{")
    checksum.update(prefix[:-1] if not suffix else prefix)
    checksum.update(suffix[1:] if suffix else b"")
    checksum.update(b"}")
    data["digest"] = checksum.hexdigest()
    field = b'"digest":' + _encode(data["digest"])
    write(path, b"".join((b"{", prefix, field, suffix, b"}")))
    _manifest_digest(root, files, write, data["digest"])
    for name in tuple(files):
        if name.startswith("json-shards/source_contributions/"):
            _forget(root, files, name)


def _manifest_digest(root, files, write, digest):
    if "manifest.json" in files:
        manifest = json.loads((root/"manifest.json").read_bytes())
        if "source_contributions" in manifest:
            manifest["source_contributions"]["digest"] = digest
            write("manifest.json", _encode(manifest))


def _contexts(source, edits):
    """An independent textual neighbourhood, never just a number or a dish name."""
    for edit in edits:
        old, new = edit["original"],edit["value"]
        pos = edit["start"]
        # An Excel preview stores the entire row as one span. Other views
        # may have extra columns, line breaks or a row-number prefix.
        if "kind" not in edit and len(old)>64:
            prefix = commonprefix((old,new))
            pos += len(prefix)
            old,new = old[len(prefix):],new[len(prefix):]
            suffix = commonprefix((old[::-1],new[::-1]))
            if suffix:
                old,new = old[:-len(suffix)],new[:-len(suffix)]
        left = source[max(0,pos-96):pos].rsplit("\n",1)[-1]
        right = source[pos+len(old):pos+len(old)+48].split("\n",1)[0]
        if not old or old == new:
            continue
        for a,b in ((left,right),(left[-56:],right[:24]),(left[-24:],right[:24]),(left[-12:],right[:12])):
            before = a + old + b
            if len(before.strip()) >= 10 and source.count(before)==1:
                yield before, a+new+b


def _quoted_pairs(pairs):
    return [(json.dumps(a, ensure_ascii=False)[1:-1], json.dumps(b, ensure_ascii=False)[1:-1])
            for a, b in pairs]


def _substitute(text, pairs):
    from .projection_aliases import Aliases
    if isinstance(pairs, Aliases):
        pairs = pairs.candidates(text)
    # Resolve against the same input. Overlapping neighbourhoods must neither
    # duplicate an insertion nor hide the next independent edit in a sentence.
    edits = set()
    for before, after in pairs:
        pos = text.find(before)
        if pos < 0:
            continue
        prefix = len(commonprefix((before,after)))
        x,y = before[prefix:],after[prefix:]
        suffix = len(commonprefix((x[::-1],y[::-1])))
        while pos >= 0:
            edits.add((pos+prefix,pos+len(before)-suffix,y[:len(y)-suffix]))
            pos = text.find(before,pos+len(before))
    if not edits:
        return text
    boundary = len(text)
    parts = []
    for start,end,new in sorted(edits,reverse=True):
        if end > boundary:
            raise ValueError("OVERLAPPING_EFFECTIVE_PROJECTIONS")
        parts.extend((text[end:boundary], new))
        boundary = start
    parts.append(text[:boundary])
    return "".join(reversed(parts))


def project_unique_cells(path,body,changes):
    """In a cycle A→B→C→A each patch must match the pre-edit material."""
    from .effective_material import _patch, _parallel, _replace_literal
    patches=[]
    for edit in changes:
        if edit["table_id"] in path and edit.get("unique"):
            updated=_replace_literal(body,edit)
            if updated!=body:
                patches.append(_patch(body,updated))
    return _parallel(body,patches)


def _scope_updates(root, files, affected, spans):
    """Recompute derived hints from the effective claims, preserving file metadata."""
    from ..source_scope import scope_mentions

    if not affected or "claims.jsonl" not in files:
        return {}
    groups = {sid: (set(), set()) for sid in affected}
    from .effective_material import json_line_candidates
    possible = json_line_candidates(groups)
    with (root / "claims.jsonl").open("rb") as stream:
        for line in stream:
            if not possible(line) or not line.strip():
                continue
            claim = json.loads(line)
            if claim.get("support_status") != "SUPPORTED" or claim.get("unresolved_evidence"):
                continue
            owners = {ref["source_id"] for ref in claim.get("evidence", [])} & groups.keys()
            if owners:
                names, periods = scope_mentions(claim.get("text", ""))
                for sid in owners:
                    groups[sid][0].update(name.strip() for name in names)
                    groups[sid][1].update(periods)
    # Superseded legacy claims lose their support status. Add only the
    # effective, corrected line, not the entire unreviewed source.
    for sid, edits in spans.items():
        source = (root / edits[0]["source_path"]).read_text()
        shift = 0
        for edit in edits:
            start = edit["start"] + shift
            end = start + len(edit["value"])
            shift += len(edit["value"]) - len(edit["original"])
            left = max(start - 1500, source.rfind("\n", 0, start) + 1)
            right = source.find("\n", end, end + 1500)
            names, periods = scope_mentions(source[left:right if right >= 0 else end+1500])
            groups[sid][0].update(name.strip() for name in names)
            groups[sid][1].update(periods)
    return groups


def _project_scope(path, body, groups):
    def update(scope):
        if not isinstance(scope, dict) or scope.get("source_id") not in groups:
            return False
        names, periods = groups[scope["source_id"]]
        if "period_mentions" in scope:
            scope["period_mentions"] = sorted(periods)
        if "subject_mentions" in scope:
            values = {(v["name"], v["basis"]) for v in scope["subject_mentions"]
                      if v["basis"] != "supported_clause_mention"}
            values.update((name, "supported_clause_mention") for name in names)
            scope["subject_mentions"] = [{"name": name, "basis": basis}
                                         for name, basis in sorted(values)[:16]]
        return True

    if not groups:
        return body
    if path.startswith("wiki/sources/"):
        prefix, marker, suffix = body.rpartition("## Source scope and version\n\n")
        if marker and suffix.startswith("{"):
            line, newline, rest = suffix.partition("\n")
            scope = json.loads(line)
            if update(scope):
                return prefix + marker + json.dumps(scope, ensure_ascii=False, sort_keys=True) + newline + rest
    elif path.startswith("json-shards/query/navigation/source_scopes/") or path == "query/navigation.json":
        data = json.loads(body)
        scopes = data.get("source_scopes", {}) if path == "query/navigation.json" else data
        changed = False
        for sid in scopes.keys() & groups.keys():
            changed |= update(scopes[sid])
        if changed:
            return _encode(data).decode()
    return body


def _ambiguous_aliases(root, files, contexts):
    # Track a neighbourhood once, even if multiple edited sources share it.
    # Once any independent document contains it, further matches cannot make
    # it safe for an unscoped reader projection.
    owners = defaultdict(set)
    for sid, pairs in contexts.items():
        for before, _ in pairs:
            owners[before].add(f"sources/articles/{sid}.md")
    ambiguous = set()
    for path in files:
        if not owners:
            break
        if not path.startswith("sources/articles/") or not path.endswith(".md"):
            continue
        candidates = [before for before, paths in owners.items() if paths != {path}]
        if not candidates:
            continue
        body = (root / path).read_text()
        for before in candidates:
            if before in body:
                ambiguous.add(before)
                owners.pop(before)
    return ambiguous


def refresh_projections(root, files, db, cells, spans, originals, revised, write, *, dependency_cache=None, packs=None):
    """Only the private compiler input retains the original archive.

    A source can contain many independent tables and claims. Preserve its
    structure and only change fragments independently located in that source.
    """
    if "revision.json" in files:
        rev = json.loads((root/"revision.json").read_bytes())
        if "compiler_state" in rev or "compiler_state_file" in rev:
            rev.pop("compiler_state",None)
            rev.pop("compiler_state_file",None)
            write("revision.json",_encode(rev))
    for path in tuple(files):
        if path in ("state/compiler.json","indexes/lexical.sqlite") or path.startswith("json-shards/state/compiler/"):
            _forget(root,files,path,packs)
    protected = {e.get("document_id") for values in cells.values() for e in values}
    protected.update(e.get("document_id") for values in spans.values() for e in values)
    for path in tuple(files):
        parts = path.split("/")
        if len(parts)==3 and parts[0]=="sources" and parts[1] in protected and parts[2].startswith(("original.","delivered-original.")):
            _forget(root,files,path,packs)
    recorder = current_runtime_telemetry()
    with telemetry_stage(recorder, "final_contribution_projection"):
        _records(root,files,db,revised,write)
    contexts = {sid:list(_contexts(originals[sid],edits)) for sid,edits in spans.items()}
    for sid,edits in cells.items():
        for e in edits:
            contexts.setdefault(sid,[]).extend(e.pop("_mirrors",()))
    # Repeated copies in separate documents are independent even when the
    # entire sentence matches. Only use unscoped aliases when ownership is unique.
    with telemetry_stage(recorder, "final_projection_alias_ownership"):
        ambiguous = _ambiguous_aliases(root, files, contexts)
    ids = {sid:hashlib.sha256(sid.encode()).hexdigest()[:16] for sid in contexts}
    with telemetry_stage(recorder, "final_scope_projection"):
        groups = _scope_updates(root, files, contexts, spans)
    # Every file/object uses one of four immutable patch sets per source.
    # Escape JSON strings only once and keep ownership filtering on raw text.
    from .projection_aliases import Aliases
    aliases = {}
    for sid, pairs in contexts.items():
        for local in (True, False):
            selected = pairs if local else [(a, b) for a, b in pairs if a not in ambiguous]
            if not local and len(selected) == len(pairs):
                for quoted in (False, True):
                    aliases[sid, False, quoted] = aliases[sid, True, quoted]
                continue
            aliases[sid, local, False] = Aliases(selected)
            quoted_pairs = _quoted_pairs(selected)
            aliases[sid, local, True] = (aliases[sid, local, False] if selected == quoted_pairs
                                         else Aliases(quoted_pairs))
    from .reader_projection_cache import windows
    native_digests = {
        sid: hashlib.sha256(_encode(["cells", [[edit["table_id"], edit.get("unique"),
                 edit.get("kind"), edit["original"], edit["value"]] for edit in edits]])).digest()
        for sid, edits in cells.items()
    }
    scope_digest = hashlib.sha256(_encode(["scope", {
        sid: [sorted(names), sorted(periods)] for sid, (names, periods) in groups.items()
    }])).digest()
    changed = set()
    with telemetry_stage(recorder, "final_projection_reader_files"):
        for path, reuse in windows(dependency_cache, files):
            quoted = not path.endswith(".md")
            scope_path = groups and (path.startswith(("wiki/sources/", "json-shards/query/navigation/source_scopes/"))
                                     or path == "query/navigation.json")
            patches = []
            for sid in contexts:
                here = sid in path or ids[sid] in path
                if path.startswith("sources/digests/") and not here:
                    continue
                selected = aliases[sid, here, quoted]
                if path.startswith(("wiki/table-views/","wiki/tables/")) and cells.get(sid):
                    if any(e["table_id"] in path and e.get("unique") for e in cells[sid]):
                        patches.append(("native", cells[sid], native_digests[sid]))
                elif selected:
                    patches.append(("literal", selected, selected.signature))
            if scope_path:
                patches.append(("scope", groups, scope_digest))
            if not patches:
                continue
            body = result = None
            tokens = reuse.vocabulary(files[path])
            original_input = True
            for operation, selected, signature in patches:
                # A preceding patch can introduce the next source's literal.
                # Use a no-op proof only while processing its exact input.
                proof = reuse.key(path, files[path], signature) if original_input else None
                if proof is not None and proof in reuse.previous:
                    reuse.retain(proof)
                    count_work("projection_reader_patches_reused")
                    continue
                if operation == "literal" and original_input and not selected.possible(tokens):
                    count_work("projection_reader_patches_rejected_by_terms")
                    continue
                if body is None:
                    count_work("projection_reader_files_read")
                    body = result = (packs.read(root, path, files).decode("utf-8") if packs
                                     else (root/path).read_text())
                    if tokens is None:
                        tokens = reuse.vocabulary(files[path], body)
                    if operation == "literal" and not selected.possible(tokens):
                        reuse.retain(proof)
                        continue
                if operation == "native":
                    result = project_unique_cells(path, result, selected)
                elif operation == "scope":
                    result = _project_scope(path, result, selected)
                else:
                    result = _substitute(result, selected)
                original_input = result == body
                if original_input:
                    reuse.retain(proof)
            if body is None:
                count_work("projection_reader_files_reused")
            elif result != body:
                if quoted and path.endswith(".json"):
                    json.loads(result)
                write(path,result.encode())
                changed.add(path)
                count_work("projection_reader_files_changed")
    if any(p.startswith("json-shards/") for p in changed):
        for path in tuple(files):
            if not path.startswith("query/") or not path.endswith(".json"):
                continue
            obj = json.loads((root/path).read_bytes())
            dirty = False
            for field in obj.get(MARKER,{}).get("fields",{}).values():
                for part in field["parts"]:
                    if part["path"] in changed:
                        part["sha256"]=files[part["path"]]
                        dirty = True
            if dirty:
                write(path,_encode(obj))
    if db:
        with telemetry_stage(recorder, "final_projection_catalog_objects"):
            for sid in contexts:
                selected = aliases[sid, True, True]
                if not selected:
                    continue
                # Complete each SELECT before mutating its table. Keyset paging
                # bounds live payload bytes and does not revisit earlier objects.
                last = None
                while True:
                    where = " AND object>?" if last is not None else ""
                    rows = db.execute("SELECT ordinal,payload FROM object_sources CROSS JOIN objects "
                                      "ON ordinal=object WHERE source_id=?" + where + " ORDER BY object LIMIT 256",
                                      (sid, last) if last is not None else (sid,)).fetchall()
                    if not rows:
                        break
                    last = rows[-1][0]
                    for oid,raw in rows:
                        if not isinstance(raw,str):
                            continue
                        revised = _substitute(raw, selected)
                        if revised!=raw:
                            db.execute("UPDATE objects SET payload=? WHERE ordinal=?",(revised,oid))
