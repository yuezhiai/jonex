"""Version-bound review results. Never write into an immutable publication."""
from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import logging
import os
import re
import time
import uuid
from contextlib import contextmanager
from itertools import islice
from pathlib import Path
from weakref import WeakValueDictionary

from jonex_wiki.adapters.authored_facts import CORRECTIONS
from jonex_wiki.domain.engine.compile.fact_decisions import HOLD, digest, issue, remember
from jonex_wiki.domain.reading import _review_followups as followups
from jonex_wiki.domain.reading.authored_edits import encoded, metadata

PREFIX = "semantic_"
SCHEMA = "wiki.semantic_review.v11"
log = logging.getLogger(__name__)
_MAX_RECEIPT_BYTES = 16 * 1024 * 1024


class _ReviewAdmission:
    """Event-loop only. Workers never occupy an executor slot while paused."""
    def __init__(self):
        self.idle = asyncio.Event()
        self.idle.set()
        self.writers = 0

    @contextmanager
    def foreground(self):
        self.writers += 1
        self.idle.clear()
        try:
            yield
        finally:
            self.writers -= 1
            if self.writers == 0:
                self.idle.set()


def admission(app, scope):
    gates = app.__dict__.setdefault("_review_admission", WeakValueDictionary())
    gate = gates.get(scope)
    if gate is None:
        gate = gates[scope] = _ReviewAdmission()
    return gate


class _ReceiptFull(Exception):
    """The last readable, confirmed checkpoint has been retained."""



def _path(view):
    if (not getattr(view, "is_published_revision", False) or view._dir.parent.name != "versions"
            or view._dir.name != view.manifest_hash or not re.fullmatch(r"[0-9a-f]{64}", view.manifest_hash)):
        return None
    return view._dir.parent.parent / "authored-semantic" / (view.manifest_hash + ".json")


def _identity(view):
    return [SCHEMA, view.tenant_id, view.context_id, view.manifest_hash]


def _load(path, identity):
    try:
        if path.stat().st_size > _MAX_RECEIPT_BYTES:
            return {}
        data = json.loads(path.read_bytes())
        if (isinstance(data, dict) and data.get("identity") == identity and isinstance(data.get("status"), dict)
                and data.get("checksum") == digest(data.get("pairs"))
                and isinstance(data.get("pairs"), list)
                and ("progress_checksum" not in data or data["progress_checksum"] == digest(data["status"]))):
            return data
    except (OSError, ValueError):
        pass
    return {}


def read_result(view):
    path = _path(view)
    return _load(path, _identity(view)) if path else {}


def _receipt(view, status, pairs):
    return encoded(dict(identity=_identity(view), status=status, pairs=pairs, checksum=digest(pairs),
                        progress_checksum=digest(status), updated=time.time()))


def _write(layout, view, status, pairs=()):
    layout.atomic_write(_path(view), _receipt(view, status, pairs))


def _rows(view):
    if CORRECTIONS not in view._manifest_raw["files"]:
        return []
    return json.loads(view.read_bytes(CORRECTIONS))["changes"]


def _cases(view, rows, pairs, cache=None):
    """Materialize each side only from registered bytes. Ignore stale coordinates."""
    if not pairs:
        return
    registered = view._manifest_raw["files"]
    by_id = {r["id"]: r for r in rows}
    if cache is None:
        cache = {}

    def proof(anchor):
        start, length = anchor["start"], anchor["length"]
        if type(start) is not int or type(length) is not int or start < 0 or not 8 <= length <= 900:
            raise ValueError("invalid coordinates")
        if "row" in anchor:
            row = by_id[anchor["row"]]
            line = row["line"]
            path = row["path"]
            if path not in registered or not path.startswith("articles/authored/"):
                raise ValueError("unknown article")
            text = row["quote"]
            original = text[start:start + length]
            evidence = dict(document_id=f"{path.rsplit('/', 1)[-1][:105]} · 第 {line} 行",
                            source_path=path, start=start, line=line, text=text, manual=True,
                            span=[start, start + length], coordinate=f"第 {line} 行", sources=row["source_ids"])
        else:
            sid = anchor["source"]
            path = f"sources/articles/{sid}.md"
            if path not in registered or "/" in sid or "\\" in sid:
                raise ValueError("unknown source")
            if path not in cache:
                cache[path] = view.read_bytes(path).decode()
            original = cache[path][start:start + length]
            evidence = dict(document_id=sid, source_id=sid, source_path=path, start=start, origin_start=start,
                            line=None, text=original, manual=False, source_sha=registered[path],
                            span=[0, length], coordinate=f"字符 {start}–{start + length}")
        if len(original) != length or digest(original) != anchor["digest"]:
            raise ValueError("changed statement")
        return dict(evidence, id=digest(evidence), original=original, unit="field", left="", right="")

    for pair in pairs:
        try:
            a, b = map(proof, pair)
            if not a["manual"] or a["original"] == b["original"]:
                continue
            key = PREFIX + digest(sorted([a["id"], b["id"]]))
            yield issue(key, "sources", "语义反证待核 · " + a["original"][:100], [a, b], current=HOLD,
                        message="两处措辞可能互相排斥。请核实主体、时间、条件和例外，原文保持不变。")
        except (KeyError, IndexError, TypeError, ValueError):
            continue


def _existing_neighbours(records):
    """Exact occurrences already joined by an open review, never topic matches."""
    edges = {}
    for key, case in records.get("reviews", {}).items():
        if key.startswith(PREFIX) and len(case["evidence"]) == 2:
            a, b = (e["id"] for e in case["evidence"])
            edges.setdefault(a, set()).add(b)
            edges.setdefault(b, set()).add(a)
    return edges


def _confirmed(result):
    pairs = result.get("pairs", [])
    status = result.get("status", {})
    # Pre-checkpoint receipts stored provisional pairs only while checking.
    count = status.get("confirmed_count", len(pairs) if status.get("state") in ("ready", "partial") else 0)
    return pairs[:count]


def _navigation_terms(row, entries):
    """Only retain bounded navigation hints anchored to the current row's bytes."""
    from .semantic_search import MAX_TERM_CHARS
    terms = {}
    for entry in entries if isinstance(entries, list) else ():
        if not isinstance(entry, dict) or entry.get("row") != row["id"]:
            continue
        start, length, words = entry.get("start"), entry.get("length"), entry.get("terms")
        if (type(start) is int and type(length) is int and 0 <= start
                and 8 <= length <= 900 and start + length <= len(row["quote"])
                and isinstance(words, str) and 0 < len(words) <= MAX_TERM_CHARS
                and digest(row["quote"][start:start+length]) == entry.get("digest")):
            terms[start, length] = dict(entry)
    return list(terms.values())


def _navigation_identity(row):
    return row["path"], row["line"], row["quote"], tuple(row.get("source_ids", ()))


def attach(view, records):
    result = read_result(view)
    status = result.get("status", {})
    rows = _rows(view)
    # Retain only current statements' search hints, not a previous review's
    # coverage or verdict. Terms generated before an interrupted checkpoint
    # may guide the current query, but are not inherited into a new revision.
    fresh = status.get("search_terms", [])
    if isinstance(fresh, list):
        fresh = fresh[:status.get("saved_hints", len(fresh) if status.get("state") == "ready" else 0)]
    else:
        fresh = []
    by_row = {}
    for entry in fresh:
        if isinstance(entry, dict) and isinstance(entry.get("row"), str):
            by_row.setdefault(entry["row"], []).append(entry)
    carried = []
    for row in rows:
        hints = _navigation_terms(row, row.get("semantic_search_terms", []) + by_row.get(row["id"], []))
        if hints and row.get("source_ids"):
            carried.append((row, hints))
    if carried:
        records["_semantic_navigation"] = carried
    if pairs := _confirmed(result):
        for case in _cases(view, rows, pairs):
            if case["id"] not in records.get("source_decisions", {}):
                remember(records, case)
    return result.get("status")


def defer_projected_reviews(records):
    """The automatic source is not yet the effective, reader-visible source."""
    if not records.get("pending"):
        return
    deferred = {}
    for group in ("reviews", "source_decisions"):
        entries = records.get(group, {})
        for key, case in list(entries.items()):
            if key.startswith(PREFIX) and any(not e["manual"] for e in case["evidence"]):
                deferred.setdefault(group, {})[key] = entries.pop(key)
    if deferred:
        records["_projected_reviews"] = deferred


def relink_projected_reviews(records, staging, files, overlays, write):
    """Restore only confirmed byte identities after all pending changes have landed."""
    deferred = records.pop("_projected_reviews", None)
    if not deferred or CORRECTIONS not in overlays:
        return
    class EffectiveView:
        _manifest_raw = {"files": files}

        @staticmethod
        def read_bytes(path):
            data = (staging / path).read_bytes()
            if hashlib.sha256(data).hexdigest() != files[path]:
                raise ValueError("INVALID_PROJECTED_SOURCE")
            return data

    data = json.loads(overlays[CORRECTIONS])
    rows = [r for r in data["changes"] if "source_ids" in r]
    relink(deferred, rows, EffectiveView())
    for group, cases in deferred.items():
        records.setdefault(group, {}).update(cases)
    if deferred.get("reviews"):
        write(CORRECTIONS, encoded(data))


def relink(records, rows, view):
    """Revalidate carried cases on an edit or automatic rebase, including decisions."""
    carried = {_navigation_identity(row): hints for row, hints in records.pop("_semantic_navigation", [])}
    for row in rows:
        if hints := carried.get(_navigation_identity(row)):
            # Rebind to the new revision ID only when the whole statement,
            # occurrence and source scope still match.
            row["semantic_search_terms"] = [dict(entry, row=row["id"]) for entry in hints]
    if not any(key.startswith(PREFIX) for group in ("reviews", "source_decisions")
               for key in records.get(group, {})):
        return
    by_position = {(r["path"], r["line"]): r for r in rows}
    by_quote = {}
    for r in rows:
        by_quote.setdefault((r["path"], r["quote"]), []).append(r)
    files = getattr(view, "_manifest_raw", {}).get("files", {})
    for group in ("reviews", "source_decisions"):
        entries = records.get(group, {})
        for key, case in list(entries.items()):
            if not key.startswith(PREFIX):
                continue
            targets, counter, moved = [], None, False
            for e in case["evidence"]:
                if e["manual"]:
                    row = by_position.get((e["source_path"], e["line"]))
                    if group == "reviews" and (not row or row["quote"] != e["text"]):
                        # An insertion above an unchanged quote must not
                        # silently remove a live dispute. Never move a
                        # decision or guess between repeated occurrences.
                        matches = by_quote.get((e["source_path"], e["text"]), ())
                        if len(matches) == 1:
                            row, = matches
                            moved = True
                    if not row or row["quote"] != e["text"] or row["source_ids"] != e["sources"]:
                        break
                    targets.append((row, e["span"]))
                else:
                    if files.get(e["source_path"]) != e["source_sha"]:
                        break
                    counter = dict(source=e["source_id"], start=e["origin_start"], length=len(e["text"]),
                                   digest=digest(e["text"]))
            else:
                if group == "reviews":
                    if moved:
                        anchors = [dict(row=r["id"], start=a, length=b-a, digest=digest(r["quote"][a:b]))
                                   for r, (a, b) in targets]
                        if counter:
                            anchors.append(counter)
                        updated = next(_cases(view, rows, [anchors]), None)
                        entries.pop(key)
                        if not updated or updated["id"] in records.get("source_decisions", {}):
                            continue
                        key = updated["id"]
                        updated["state"] = case["state"]
                        entries[key] = updated
                    for row, span in targets:
                        link = dict(id=key, span=span)
                        if counter:
                            link["counter"] = counter
                        row.setdefault("disputes", []).append(link)
                continue
            entries.pop(key)


def _changed_ranges(changes):
    """Coordinates are in the *result*, never expose a superseded value."""
    from jonex_wiki.domain.engine.compile.effective_material import _SpanOffsets
    if (len(changes) > 8 or any(type(c.get("start")) is not int or not c.get("original")
            or not c.get("value") or any("\n" in c[k] for k in ("original", "value"))
            for c in changes)):
        return {}
    result = {}
    for sid in {c["source_id"] for c in changes}:
        patch = sorted((c for c in changes if c["source_id"] == sid), key=lambda c:c["start"])
        offsets = _SpanOffsets(patch)
        result[sid] = [[offsets.move(c["start"]), len(c["value"]), digest(c["value"])] for c in patch]
    return result


def mark_increment(rows, previous, status, changes):
    """Inherit only exact, checked occurrences from the same source inventory.

    This is only used on human publication. Automatic rebase always marks
    every row pending. A new statement must see all sources and its peers;
    an unchanged one only has to revisit changed or unfinished sources.
    """
    prior = {_navigation_identity(r): r for r in previous if "source_ids" in r}
    prior_position = {(r["path"], r["line"]): r for r in prior.values()}
    status = status or {}
    unfinished = unchecked_rows(status, previous)
    checked = set(status.get("checked_rows", ()))
    documents = {c.get("source_id") for c in changes}
    complete = all(c.get("kind") == "span" and c.get("source_id") for c in changes)
    ranges = _changed_ranges(changes) if complete else {}
    for row in rows:
        row.pop("review_followups", None)
        row.pop("review_blocked", None)
        row.pop("review_after", None)
        row.pop("review_full_row", None)
        row.pop("review_attempts", None)
    if complete:
        followups.carry(rows, prior, status, documents)
    inherited = set().union(*(followups.rows_of(job) for row in rows for job in row.get("review_followups", ())))
    for row in rows:
        if "source_ids" not in row:
            continue
        old = prior.get(_navigation_identity(row))
        row.pop("review_sources", None)
        row.pop("review_ranges", None)
        row["review_pending"] = True
        earlier = prior_position.get((row["path"], row["line"]))
        if earlier and earlier["id"] in unfinished:
            # A later change to one clause cannot retire unfinished siblings.
            if not old or earlier.get("review_full_row"):
                row["review_full_row"] = True
        if not old or not complete:
            continue
        blocked = status.get("blocked_rows", {}).get(old["id"]) or old.get("review_blocked")
        if not documents:
            charges = status.get("scan_claims", {}).get(old["id"]) if "scan_claims" in status else old.get("review_attempts")
            if charges:
                row["review_attempts"] = charges
            offset = status.get("scan_offsets", {}).get(old["id"], old.get("review_after", 0))
            if offset:
                row["review_after"] = offset
        if not documents and blocked:
            row["review_blocked"] = blocked
        if (not documents and (row["id"] in inherited or blocked)
                and (old.get("review_pending") is False or old["id"] in status.get("scanned_rows", ()))):
            row["review_pending"] = False
            continue
        covered = old["id"] not in unfinished and (
            old.get("review_pending") is False or old["id"] in checked or status.get("state") == "ready")
        if not covered and not old.get("review_sources"):
            continue
        remaining = set(documents)
        if not covered:
            remaining.update(old["review_sources"])
        if remaining:
            row["review_sources"] = sorted(remaining)
            if covered and ranges and not any((link.get("counter") or {}).get("source") in remaining
                                                for link in old.get("disputes", ())):
                row["review_ranges"] = ranges
        else:
            # Missing means a legacy publication of unknown coverage.
            row["review_pending"] = False


def unchecked_rows(status, rows):
    """Retain explicitly uncertain rows and pending edits excluded by the budget."""
    status = status or {}
    unchecked = set(status.get("unchecked_rows", ()))
    unchecked.update(r["id"] for r in rows if r.get("review_blocked"))
    if "followups" not in status:
        for row in rows:
            for job in row.get("review_followups", ()):
                unchecked.update(followups.rows_of(job))
    if status.get("state") != "ready":
        checked = set(status.get("checked_rows", ()))
        unchecked.update(r["id"] for r in rows if r.get("review_pending") is not False and r["id"] not in checked and (
            r.get("review_pending") or status.get("all_rows") and "source_ids" in r))
    return unchecked


def query_rows(view, rows):
    """A cached search index must see new results without changing its stored rows."""
    if any(not r.get("id") for r in rows):
        # Search-only peers disambiguate similar sentences. They have no
        # receipt identity or source position, and cannot carry a verdict.
        reviewed, pending = query_rows(view, [r for r in rows if r.get("id")])
        current = iter(reviewed)
        return [next(current) if r.get("id") else r for r in rows], pending
    result = read_result(view)
    status = result.get("status", {})
    state = status.get("state")
    unchecked = unchecked_rows(status, rows)
    waiting = state in ("checking", "unavailable") or (
        not state and _path(view) is not None and any(r.get("review_pending") for r in rows))
    pending = waiting or bool(unchecked)
    pairs = result.get("pairs", [])
    if not pending and not pairs and not status.get("search_terms") and not any(
            row.get("semantic_search_terms") for row in rows):
        return rows, False
    confirmed = _confirmed(result)
    cases = {c["id"]: c for c in _cases(view, rows, confirmed)}
    previews = {c["id"]: c for c in _cases(view, rows, pairs[len(confirmed):]) if c["id"] not in cases}
    touched = any(r.get("review_pending") for r in rows)
    checked = set(status.get("checked_rows", ()))
    # Lexical expansions are merely navigation hints. The enclosing review
    # result is version-bound and the cited sentence must still be identical.
    by_row = {}
    for entry in status.get("search_terms", ()) if isinstance(status.get("search_terms"), list) else ():
        if isinstance(entry, dict) and isinstance(entry.get("row"), str):
            by_row.setdefault(entry["row"], []).append(entry)
    expansions = {}
    active = status.get("active_lookup") if state == "checking" else None
    lookup = {}
    if isinstance(active, dict) and isinstance(active.get("manual"), list) and isinstance(active.get("sources"), list):
        lookup = {entry.get("row"): entry for entry in active["manual"][:6] if isinstance(entry, dict)}
    for row in rows:
        hints = _navigation_terms(row, row.get("semantic_search_terms", []) + by_row.get(row["id"], []))
        if hints:
            expansions[row["id"]] = [(v["start"], v["start"] + v["length"], v["terms"]) for v in hints]
    projected = [dict(r, disputes=list(r.get("disputes", ())),
                      _search_terms=expansions.get(r["id"], ()),
                      _pending=r["id"] in unchecked or waiting and (
                          r["id"] not in checked and r.get("review_pending") is not False
                          and (not touched or bool(r.get("review_pending")))))
                 for r in rows]
    for row in projected:
        lead = lookup.get(row.get("id"))
        if not lead or not row.get("_pending"):
            continue
        start, length = lead.get("start"), lead.get("length")
        if (type(start) is int and type(length) is int and 0 <= start and 0 < length <= 900
                and start+length <= len(row["quote"])
                and digest(row["quote"][start:start+length]) == lead.get("digest")):
            row["_active_sources"] = tuple(active["sources"][:6])
    relink({"reviews": cases}, projected, view)
    if previews:
        relink({"reviews": previews}, projected, view)
        for row in projected:
            for link in row["disputes"]:
                if link["id"] in previews:
                    link["checking"] = True
    return projected, pending


async def stop(app):
    app.__dict__["_semantic_stopping"] = True
    jobs = list(getattr(app, "_semantic_jobs", {}).values())
    for job in jobs:
        job.cancel()
    await asyncio.gather(*jobs, return_exceptions=True)


_MAX_JOBS = 16


def _waiting_dir(app):
    return app.layout.root / ".semantic-review-queue"


def _queue_scope(app, scope):
    # One tiny record per waiting KB. Resolve its current publication at
    # dispatch time so a superseded version never occupies another slot.
    path = _waiting_dir(app) / digest(scope)
    if not path.is_file():
        app.layout.atomic_write(path, encoded(scope))


def _fill_slots(app):
    app.__dict__["_semantic_dispatch_pending"] = False
    if getattr(app, "_semantic_stopping", False):
        return
    jobs = app.__dict__.get("_semantic_jobs", {})
    free = _MAX_JOBS - sum(not job.cancelling() for job in jobs.values())
    if free <= 0:
        return
    try:
        with os.scandir(_waiting_dir(app)) as entries:
            paths = [entry.path for entry in islice(
                (e for e in entries if re.fullmatch(r"[0-9a-f]{64}", e.name)), free)]
    except FileNotFoundError:
        return
    for filename in paths:
        path = Path(filename)
        try:
            scope = json.loads(path.read_bytes())
            if (not isinstance(scope, list) or len(scope) != 2 or digest(scope) != path.name
                    or not all(isinstance(part, str) and part and part not in (".", "..")
                               and "/" not in part and "\\" not in part for part in scope)):
                raise ValueError("INVALID_QUEUED_SCOPE")
            current = app.layout.resolve_published(*scope)
            if current:
                schedule(app, *scope, current.name)
        except FileNotFoundError:
            continue
        except ValueError:
            log.warning("Invalid semantic review queue record %s", path.name)
        path.unlink(missing_ok=True)
    # Some records may already be complete or have no current corrections.
    # Yield between pages instead of scanning the whole queue in one turn.
    if len(paths) == free:
        _dispatch(app)


def _dispatch(app):
    if not getattr(app, "_semantic_dispatch_pending", False) and not getattr(app, "_semantic_stopping", False):
        app.__dict__["_semantic_dispatch_pending"] = True
        asyncio.get_running_loop().call_soon(_fill_slots, app)


def schedule(app, tenant, kb, sha):
    """One task per version in the Wiki process. On restart, review/query recovers missing work."""
    if getattr(app, "gw", None) is None or getattr(app, "_semantic_stopping", False):
        return
    scope = tenant, kb
    root = app.layout.versions_dir(*scope, sha)
    if not (root / CORRECTIONS).is_file():
        return
    jobs = app.__dict__.setdefault("_semantic_jobs", {})
    key = (*scope, sha)
    if key in jobs and not jobs[key].cancelling():
        return
    finished = app.__dict__.setdefault("_semantic_finished", {})
    if key in finished:
        return
    # A burst of versions in one KB must not strand its latest revision.
    if app.layout.resolve_published(*scope) != root:
        return
    for active, job in list(jobs.items()):
        if active[:2] == scope and not job.cancelling():
            job.cancel()
    if sum(not job.cancelling() for job in jobs.values()) >= _MAX_JOBS:
        _queue_scope(app, scope)
        return
    budget = app.__dict__.setdefault("_semantic_limit", asyncio.Semaphore(2))

    async def run():
        try:
            while True:
                async with budget:
                    delay = await _run(app, scope, root)
                if delay is None:
                    break
                await asyncio.sleep(delay)
        except Exception as exc:
            log.warning("Semantic review skipped type=%s bundle=%s", type(exc).__name__, sha)

    def forget(task):
        if jobs.get(key) is task:
            jobs.pop(key)
        _dispatch(app)

    jobs[key] = asyncio.create_task(run())
    jobs[key].add_done_callback(forget)


def _prioritize(rows, records):
    """Don't spend the sentence budget on old prose kept in a merge conflict."""
    from jonex_wiki.adapters.authored_facts import visible_text
    from jonex_wiki.domain.reading.semantic_search import edited_sentence
    articles = records.get("articles", {})
    # Private merge history never enters prompts, receipts or public rows.
    # During a human delta, retained edits are also comparison candidates.
    # Narrow only when revision, position and full after-image all match.
    # Multi-line merges and source rebuilds keep the ordinary sentence scan.
    changes = {}
    for path, article in articles.items():
        for patch in article.get("changes", ()):
            before, after = patch["before"].splitlines(), patch["after"].splitlines()
            if len(before) == len(after) == 1 and patch.get("after_line"):
                key = path, article["id"], patch["after_line"], after[0].strip()
                changes[key] = before[0].strip() if key not in changes else None
    incremental = any(row.get("review_pending") for row in rows)
    for row in rows:
        row.pop("_edited_sentence", None)
        if incremental and not row.get("review_full_row"):
            key = row["path"], row.get("revision_id"), row.get("line"), row["quote"]
            if (old := changes.get(key)) and (focus := edited_sentence(old, row["quote"])):
                row["_edited_sentence"] = focus
    latest = {p for p, entry in articles.items()
              if entry.get("base_bundle_sha") == records.get("previous_bundle_sha")}
    new_rows = set(records.get("new_review_rows", ()))
    carried = {(path, visible_text(line)) for path, entry in articles.items()
               for conflict in entry.get("conflicts", ()) for line in conflict["base"].splitlines()
               if line.strip()}
    rows.sort(key=lambda r: ((r["path"], visible_text(r["quote"])) in carried,
                             r["id"] not in new_rows, not r.get("review_pending"),
                             r["path"] not in latest))


async def _run(app, scope, root):
    # Independent worker objects can share the receipt directory. The OS
    # releases the claim on process exit without a stale lease timeout.
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError:
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        return await _batch(app, scope, root)
    except _ReceiptFull:
        return
    finally:
        os.close(fd)


async def _batch(app, scope, root):
    from jonex_wiki.adapters.bundle_view import DirectoryBundleView
    from jonex_wiki.domain.reading.semantic_search import search
    from jonex_wiki.infra.settings import current_llm_model

    layout = app.layout
    tenant, kb = scope
    async with layout.version_lock(*scope):
        if root != layout.resolve_published(*scope):
            return
        view = await asyncio.to_thread(DirectoryBundleView, tenant_id=tenant, context_id=kb, revision_dir=root)
        if _path(view) is None or (view.tenant_id, view.context_id) != scope:
            return
        view._review_admission = admission(app, scope)
        existing = await asyncio.to_thread(read_result, view)
        previous = existing.get("status", {})
        legacy_pending = previous.get("drained") and previous.get("unchecked_rows") and "followups" not in previous
        if previous.get("state") == "ready" or previous.get("drained") and not legacy_pending:
            return
        retry_in = previous.get("retry_after", 0) - time.time()
        if previous.get("state") == "unavailable" and retry_in > 0:
            return retry_in
        await app._ensure_read_visible(*scope, root)
        layout.pin_publication_read(*scope, root.name)
    try:
        start = time.monotonic()
        confirmed = _confirmed(existing)
        cursor = [0, 0] if legacy_pending else previous.get("cursor", [0, 0])
        jobs = list(previous.get("followups", ()))
        blocked = dict(previous.get("blocked_rows", {}))
        scanned = set(previous.get("scanned_rows", previous.get("checked_rows", ())))
        replay = previous.get("replay_rows", []) or (previous["unchecked_rows"] if legacy_pending else [])
        # Legacy partial receipts have no proof of the sentence cursor; keep
        # their verified evidence but re-evaluate their coverage once.
        checked = set(previous.get("checked_rows", ())) if "cursor" in previous else set()
        uncertain = set(blocked) | {rid for job in jobs for rid in followups.rows_of(job)}
        if not legacy_pending and "followups" not in previous:
            # A pre-upgrade scan can already have passed unfinished rows.
            uncertain.update(previous.get("unchecked_rows", ()))
            blocked.update(dict.fromkeys(uncertain, "legacy_incomplete_coverage"))
        # Only committed navigation hints outlive an interrupted batch.
        hints = previous.get("search_terms", [])[:previous.get("saved_hints", 0)]
        stats = dict(state="checking", attempt=previous.get("attempt", 0) + 1, calls=0,
                     trace_id="review_" + uuid.uuid4().hex, truncated=False, tokens=0)
        progress = dict(cursor=cursor, checked_rows=sorted(checked), unchecked_rows=sorted(uncertain),
                        batches=previous.get("batches", 0), units_done=previous.get("units_done", 0),
                        document_passes=previous.get("document_passes", 0),
                        total_calls=previous.get("total_calls", 0), total_tokens=previous.get("total_tokens", 0),
                        confirmed_count=len(confirmed), saved_hints=len(hints))

        progress.update(followups=jobs, blocked_rows=blocked, scanned_rows=sorted(scanned), replay_rows=replay,
                        scan_offsets=dict(previous.get("scan_offsets", {})), scan_claims=dict(previous.get("scan_claims", {})))
        if previous.get("all_rows"):
            progress["all_rows"] = True

        async def save(preview_pairs=()):
            public = {k: v for k, v in stats.items() if k not in
                      ("batch_rows", "skipped_rows", "finished_rows", "next_cursor", "uncertain_pairs", "batch_units")}
            public.update(progress)
            if public.get("state") != "checking":
                public.pop("active_lookup", None)
            if public.get("drained"):
                public["phase"] = "complete" if public["state"] == "ready" else "needs_review"
            elif public.get("retry_after"):
                public["phase"] = "retry_wait"
            else:
                public["phase"] = "verify_pairs" if public.get("cursor") is None else "scan"
            public["search_terms"] = hints + stats.get("search_terms", [])
            data = await asyncio.to_thread(_receipt, view, public, confirmed + list(preview_pairs))
            full = len(data) > _MAX_RECEIPT_BYTES
            if full:
                # A receipt that cannot be read back would silently replay the
                # first batch. Keep the last committed evidence, report the
                # storage boundary and leave all unfinished rows guarded.
                saved = _confirmed(existing)
                terminal = dict(state="partial", phase="needs_review", drained=True, followups=[], reason="REVIEW_STORAGE_LIMIT",
                                confirmed_count=len(saved), all_rows=progress.get("all_rows", True),
                                checked_rows=previous.get("checked_rows", []),
                                unchecked_rows=previous.get("unchecked_rows", []))
                data = await asyncio.to_thread(_receipt, view, terminal, saved)
            async with layout.version_lock(*scope):
                if root != layout.resolve_published(*scope):
                    raise ValueError("STALE_REVIEW")
                await app._ensure_read_visible(*scope, root)
                layout.atomic_write(_path(view), data)
            if full:
                raise _ReceiptFull

        model = current_llm_model() or getattr(app.settings, "llm_model", None)

        async def complete(prompt, data, limit):
            async with layout.version_lock(*scope):
                if layout.resolve_published(*scope) != root:
                    raise ValueError("STALE_REVIEW")
                await app._ensure_read_visible(*scope, root)
            stats["calls"] += 1
            response = await app.gw.complete(
                [{"role": "system", "content": prompt}, {"role": "user", "content": data}],
                scene="jonex_wiki_query_traversal", tenant_id=tenant, kb_id=kb, trace_id=stats["trace_id"],
                model=model, json_mode=True, max_tokens=limit, max_attempts=1,
                thinking={"type": "disabled"}, request_timeout=12.0)
            stats["model"] = response.get("model") or model
            usage = response.get("usage") or {}
            stats["tokens"] += sum(int(usage.get(k) or 0) for k in ("prompt_tokens", "completion_tokens"))
            return response

        delay = None
        claimed = []
        try:
            rows = await asyncio.to_thread(_rows, view)
            records = await asyncio.to_thread(metadata, view)
            await asyncio.to_thread(_prioritize, rows, records)
            progress["all_rows"] = not any("review_pending" in r for r in rows)
            if "followups" not in previous:
                inherited = {digest(j["pair"]): j for r in rows for j in r.get("review_followups", ())}
                jobs.extend(inherited.values())
            for row in rows:
                if "scan_claims" not in previous and row.get("review_attempts"):
                    progress["scan_claims"][row["id"]] = row["review_attempts"]
                if row.get("review_blocked"):
                    blocked[row["id"]] = row["review_blocked"]
                if replay:
                    row["review_pending"] = row["id"] in replay
            progress["unchecked_rows"] = sorted(uncertain | set(blocked) | {
                rid for job in jobs for rid in followups.rows_of(job)})
            await save()
            resolved = records.get("source_decisions", {})
            known_cases = {case["id"]: case for case in await asyncio.to_thread(
                lambda: list(_cases(view, rows, confirmed)))}
            neighbours = _existing_neighbours({"reviews": {**records.get("reviews", {}), **known_cases}})

            def materialize(found, final=False):
                accepted = []
                cache = {}
                for pair in found:
                    case = next(_cases(view, rows, [pair], cache), None)
                    if case is None:
                        stats["truncated"] = True
                    elif case["id"] not in resolved and case["id"] not in records.get("reviews", {}) and case["id"] not in known_cases:
                        a, b = (e["id"] for e in case["evidence"])
                        # Rechecking an existing group can flip an answer.
                        # Do not publish a third pairwise disagreement when
                        # both already oppose the very same occurrence.
                        if neighbours.get(a, set()) & neighbours.get(b, set()):
                            if final:
                                stats["already_grouped"] = stats.get("already_grouped", 0) + 1
                            continue
                        accepted.append(pair)
                return accepted

            async def preview(found):
                accepted = await asyncio.to_thread(materialize, found)
                await save(accepted)

            if cursor is None:
                # The scan finished. A second opinion reads only the exact
                # pair that lacked a verdict, including original context.
                waiting = [j for j in jobs if j["state"] == "queued"]
                job = next((j for j in waiting if j.get("retry_after", 0) <= time.time()), None)
                if job:
                    vote = "attempts_exhausted"
                    if job["attempts"] < 2:
                        job["attempts"] += 1
                        await save()  # Reserve budget before a crash or cancellation.
                        try:
                            async with asyncio.timeout(35):
                                vote = await followups.second_opinion(view, rows, job["pair"], complete, _cases)
                        except Exception as exc:
                            vote = "gateway_failed"
                            stats["error"] = type(exc).__name__
                    if vote == "incompatible":
                        confirmed.extend(await asyncio.to_thread(materialize, [job["pair"]], True))
                    if vote in ("compatible", "incompatible"):
                        jobs.remove(job)
                    elif vote != "gateway_failed" or job["attempts"] >= 2:
                        job.update(state="needs_review", reason=vote)
                    else:
                        job["retry_after"] = time.time() + 60
                waiting = [j for j in jobs if j["state"] == "queued"]
                if waiting:
                    due = min(j.get("retry_after", 0) for j in waiting)
                    if due > time.time():
                        delay = max(0, due - time.time())
                        stats["retry_after"] = due
                uncertain = set(blocked) | {rid for j in jobs for rid in followups.rows_of(j)}
                active = bool(waiting)
                progress.update(checked_rows=sorted(scanned - uncertain), unchecked_rows=sorted(uncertain),
                                confirmed_count=len(confirmed), drained=not active)
                stats["state"] = "unavailable" if delay else "partial" if uncertain else "ready"
                progress["total_calls"] += stats["calls"]
                progress["total_tokens"] += stats["tokens"]
                stats.update(elapsed_ms=round(1000*(time.monotonic()-start)), matches=len(confirmed))
                await save()
                return (delay or 0) if active else None

            async def reserve(manual, page):
                # The next publication can inherit these charges by exact
                # assertion identity when its source inventory is unchanged.
                page_key = digest(sorted(page))
                selected = []
                for row, offset, text in manual:
                    rid = row["id"]
                    key = digest((offset, text, page_key))
                    attempts = progress["scan_claims"].setdefault(rid, {})
                    claimed.append((rid, key))
                    if attempts.get(key, 0) >= 2:
                        blocked[rid] = "gateway_attempts_exhausted"
                        continue
                    attempts[key] = attempts.get(key, 0) + 1
                    selected.append((row, offset, text))
                await save()
                return selected

            async with asyncio.timeout(35):
                found = await search(view, rows, complete, stats, preview=preview, planned=save,
                                     cursor=cursor, saved_terms=hints, reserve=reserve)
            pairs = await asyncio.to_thread(materialize, found, True)
            seen = {digest(pair) for pair in confirmed}
            confirmed.extend(pair for pair in pairs if digest(pair) not in seen)
            followups.add_jobs(jobs, stats.get("uncertain_pairs", ()))
            if stats["truncated"] and not stats.get("uncertain_verdicts_only"):
                blocked.update(dict.fromkeys(stats.get("batch_rows", ()), "incomplete_source_coverage"))
                uncertain.update(stats.get("batch_rows", ()))
        except _ReceiptFull:
            raise
        except Exception as exc:
            stats.update(state="unavailable", error=type(exc).__name__)
            if isinstance(exc, ValueError) and re.fullmatch(r"INVALID_REVIEW_[A-Z_]+", str(exc)):
                stats["reason"] = str(exc)
            # Retry this cursor once on transient gateway failures. If its
            # selection is known, isolate the failure and finish later units.
            if stats["attempt"] < 2 or "next_cursor" not in stats:
                if stats["attempt"] < 2:
                    delay = 60
                    stats["retry_after"] = time.time() + delay
                else:
                    progress.update(drained=True, reason="REVIEW_ATTEMPTS_EXHAUSTED")
            else:
                blocked.update(dict.fromkeys(stats.get("batch_rows", ()), "gateway_attempts_exhausted"))
                uncertain.update(stats.get("batch_rows", ()))
                stats["truncated"] = True
        if stats["state"] != "unavailable" or (
                stats["attempt"] >= 2 and "next_cursor" in stats):
            for rid, key in claimed:
                attempts = progress["scan_claims"][rid]
                attempts.pop(key, None)
                if not attempts:
                    del progress["scan_claims"][rid]
            uncertain.update(stats.get("skipped_rows", ()))
            uncertain.update(stats.get("unchecked_rows", ()))
            uncertain.update(set(stats.get("batch_rows", ())) - set(stats.get("checked_rows", ())))
            blocked.update(dict.fromkeys(stats.get("skipped_rows", ()), "uncitable_statement"))
            scanned.update(stats["finished_rows"])
            uncertain.update(blocked)
            uncertain.update(rid for job in jobs for rid in followups.rows_of(job))
            if len(stats.get("next_cursor") or ()) != 3:
                for anchor in stats.get("batch_units", ()):
                    rid = anchor["row"]
                    if rid in scanned:
                        progress["scan_offsets"].pop(rid, None)
                    else:
                        progress["scan_offsets"][rid] = anchor["start"] + anchor["length"]
            progress["scanned_rows"] = sorted(scanned)
            checked.update(stats["finished_rows"])
            checked.difference_update(uncertain)
            next_cursor = stats["next_cursor"]
            completed_units = 0 if next_cursor and len(next_cursor) == 3 else stats.get("edits", 0)
            progress.update(cursor=next_cursor, checked_rows=sorted(checked), unchecked_rows=sorted(uncertain),
                            batches=progress["batches"] + 1, units_done=progress["units_done"] + completed_units,
                            document_passes=progress["document_passes"] + stats.get("documents", 0),
                            confirmed_count=len(confirmed), saved_hints=len(hints) + len(stats.get("search_terms", [])),
                            drained=next_cursor is None and not any(j["state"] == "queued" for j in jobs))
            stats.update(state="partial" if uncertain or next_cursor is not None else "ready", attempt=0)
            if not progress["drained"]:
                delay = 0
        progress["total_calls"] += stats["calls"]
        progress["total_tokens"] += stats["tokens"]
        stats.update(elapsed_ms=round(1000*(time.monotonic()-start)), matches=len(confirmed))
        await save()
        if progress.get("drained"):
            finished = app.__dict__.setdefault("_semantic_finished", {})
            finished[(*scope, root.name)] = True
            if len(finished) > 256:
                finished.pop(next(iter(finished)))
        return delay
    finally:
        async with layout.version_lock(*scope):
            layout.release_publication_read(*scope, root.name)
