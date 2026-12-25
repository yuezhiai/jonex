"""A range plan for the source fact projection, bound to the exact SQLite snapshot.

The private descriptor stores no old factual text. A missing or mismatched
descriptor costs a rebuild. Only an independently verified input can supply
the prefix of the public JSONL or the body of a retained reading page.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import tempfile
from uuid import uuid4

from jonex_wiki.kernel.telemetry import count_work
from . import catalog_snapshot
from .projection_cache import ProjectionCache
from .claim_wire import seal
from .build_identity import implementation_checksum
from .claim_groups import _partition_versions

INDEX = "claims/index.jsonl"
_cache = ProjectionCache("reading_prefix_cache")


def _digest(data):
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, separators=(",", ":"),
                                     sort_keys=True).encode()).hexdigest()


class ReadingProjection:
    def __init__(self, references):
        self.references = references
        self.root = self.token = self.previous = None
        self.pages = {}
        self.retained = {}
        self.ordinal = self.count = 0
        self.base = None

    def bind(self, segments):
        """Only accept whole prior partitions and strictly independent additions."""
        self.root = segments.root
        self.descriptor = self.root / "reading-prefix.json.z"
        rules = [implementation_checksum(compilation=True), *_partition_versions(), segments.version]
        self.token = _digest([rules, uuid4().hex])
        segments.meta["projection_token"] = self.token
        segments.meta["projection_rules"] = _digest(rules)
        old = segments.old
        if (not self.references or not old.get("projection_token")
                or old.get("projection_rules") != segments.meta["projection_rules"]):
            return
        prior = old["sources"].keys()
        if prior & segments.sources or any(
                segments.meta["parts"].get(key, {}).get("signature") != part["signature"]
                for key, part in old["parts"].items()):
            return
        # A joint record can change the group labels of every located span
        # of its sources. Missing owners must not become valid by accident.
        added = segments.meta["sources"].keys() - prior
        if any(not row.get("source_spans") or
               any(loc["source_id"] not in added for loc in row["source_spans"])
               for row in segments.records()):
            return
        saved = _cache.read(self.descriptor, old["projection_token"])
        if saved and saved.get("count"):
            self.previous = saved
            self.old_sources = set(prior)

    def plan(self, sources, units, relations, candidates, key):
        if self.root is None:
            return

        def signature(sids):
            # Units can acquire an original-article identity, and new titles
            # can add same-name candidates to prior relation pages.
            local = {uid: row for uid, row in units.items() if row[1] in sids}
            owners = {row[0] for row in local.values()}
            edges = {owner: list(rows.items()) for owner, rows in relations.items() if owner in owners}
            targets = {key(row[5]) for items in edges.values() for _, row in items}
            return _digest([local, edges, {name: candidates.get(name, []) for name in targets}])

        self.signature = signature(sources)
        saved = self.previous
        if not saved or signature(self.old_sources) != saved["signature"]:
            return
        old_owners = {row[0] for row in units.values() if row[1] in self.old_sources}
        if any(row[0] in old_owners and row[1] not in self.old_sources for row in units.values()):
            return
        index = self.references.get(INDEX)
        if not index or index.sha256 != saved["index"] or not index.verify_file:
            return
        for owner, (path, checksum, _) in saved["pages"].items():
            ref = self.references.get(path)
            if not ref or path != ref.path or ref.sha256 != checksum:
                return
        self.base = index
        self.ordinal = saved["ordinal"]
        self.count = saved["count"]
        self.retained = saved["pages"]
        self.pages.update(self.retained)
        count_work("projection_pages_retained", len(self.retained))
        count_work("projection_facts_retained", self.count)

    def register(self, owner, path, data, display):
        self.pages[owner] = [path, hashlib.sha256(data).hexdigest(), display]

    def write(self, db, lines, count):
        """Stream the changed suffix. No mutable handle points into the parent."""
        with tempfile.TemporaryDirectory(dir=self.root) as work:
            target = Path(work) / "index.jsonl"
            verify = None
            if self.base:
                source = Path(self.base.verify_file())
                before = source.stat()
                if catalog_snapshot._clone(source, target):
                    count_work("projection_prefix_cloned_bytes", before.st_size)
                else:
                    shutil.copyfile(source, target)
                    count_work("projection_prefix_copied_bytes", before.st_size)
                verify = before.st_size, self.base.sha256
            with target.open("ab") as stream:
                start = stream.tell()
                stream.writelines(lines)
                if not stream.tell():
                    stream.write(b"\n")
                count_work("projection_suffix_written_bytes", stream.tell() - start)
            artifact = seal(INDEX, target, verify_prefix=verify)
            if self.token:
                ordinal = db.execute("SELECT COALESCE(MAX(ordinal),0) FROM records").fetchone()[0]
                _cache.write(self.descriptor, self.token, dict(
                    signature=self.signature, index=artifact.sha256, ordinal=ordinal,
                    count=self.count + count, pages=self.pages))
        yield INDEX, artifact
