"""Content-addressed, bounded per-origin cache for the page relation resolver."""
from __future__ import annotations

from collections import OrderedDict, defaultdict
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from types import SimpleNamespace

from jonex_wiki.kernel.telemetry import count_work
from . import relation_increment as rules


class RelationCache:
    """Serialize output so separate compilations never share mutable models."""
    def __init__(self, max_entries=4096, max_bytes=16 * 1024 * 1024):
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self.entries = OrderedDict()
        self.size = 0
        self.lock = Lock()

    def get(self, key):
        with self.lock:
            value = self.entries.get(key)
            if value is not None:
                self.entries.move_to_end(key)
        return rules.LinkIncrement.model_validate_json(value) if value is not None else None

    def put(self, key, increment):
        value = increment.model_dump_json().encode()
        if len(value) > self.max_bytes:
            return
        with self.lock:
            old = self.entries.pop(key, b"")
            self.entries[key] = value
            self.size += len(value) - len(old)
            while self.size > self.max_bytes or len(self.entries) > self.max_entries:
                _, removed = self.entries.popitem(last=False)
                self.size -= len(removed)


PROCESS_CACHE = RelationCache()


class PackedParentLinks:
    """Current-schema parent decisions as exact per-page cache payloads."""

    version = rules.RELATION_RULE_VERSION

    def __init__(self, pages):
        self.pages = pages

    @classmethod
    def load(cls, raw):
        if (not isinstance(raw, dict) or raw.get("version") != cls.version
                or raw.get("schema_version") != rules.RELATIONS_SCHEMA_VERSION):
            return rules.load(raw)
        if not raw.get("digest"):
            raise ValueError("RELATIONS_DIGEST_MISSING")
        from .bundle_codec import _canonical_fragments
        parts = defaultdict(lambda: ([], []))
        related = defaultdict(set)
        digest = hashlib.sha256()
        digest.update(b"{")
        for index, field in enumerate(("downgraded", "links", "pending", "related", "version")):
            if index:
                digest.update(b",")
            digest.update(json.dumps(field).encode() + b":")
            if field not in {"links", "pending"}:
                if field == "related":
                    value = {path: sorted(targets) for path, targets in related.items()}
                    if value != raw.get("related"):
                        raise ValueError("published relations digest mismatch")
                elif field == "downgraded":
                    value = [dict(item) for item in raw.get(field) or ()]
                else:
                    value = cls.version
                for fragment in _canonical_fragments(value):
                    digest.update(fragment.encode())
                continue
            records = raw.pop(field, []) or []
            if not isinstance(records, list):
                raise ValueError("invalid published relations")
            digest.update(b"[")
            for offset in range(0, len(records), 64):
                batch = []
                for n in range(offset, min(offset + 64, len(records))):
                    record = rules.LinkRecord.model_validate(records[n])
                    records[n] = None
                    parts[record.page_path][field == "pending"].append(record.model_dump_json().encode())
                    if field == "links":
                        related[record.page_path].add(record.target_id)
                    batch.append(record.model_dump())
                if offset:
                    digest.update(b",")
                digest.update(json.dumps(batch, ensure_ascii=False, sort_keys=True,
                                         separators=(",", ":"))[1:-1].encode())
            digest.update(b"]")
        digest.update(b"}")
        if raw["digest"] != "sha256:" + digest.hexdigest():
            raise ValueError("published relations digest mismatch")
        return cls({path: cls._page(*values) for path, values in parts.items()})

    @staticmethod
    def _page(links, pending):
        return (b'{"links":[' + b",".join(links) + b'],"pending":[' + b",".join(pending)
                + b'],"version":' + json.dumps(rules.RELATION_RULE_VERSION).encode() + b"}")

    def payload(self, origin):
        return self.pages.get(origin) or self._page((), ())


class ParentDecisions:
    """A bounded proof set for links already present in the verified parent.

    Retaining hashes instead of a second copy of every edge avoids eviction
    during an ordered scan. No cached text can become evidence. A missing
    proof, a different result after pending resolution, or an edited endpoint
    simply costs a fresh decision.
    """

    LIMIT = 131072

    def __init__(self, directory, previous):
        self.path = Path(directory) / "relation-page-proofs-v1"
        self.links = defaultdict(list)
        self.pending = defaultdict(list)
        self.packed = None
        self.proofs = set()
        self.current = bytearray()
        if previous is None or previous.version != rules.RELATION_RULE_VERSION:
            return
        try:
            if self.path.is_symlink() or self.path.parent.is_symlink():
                return
            with self.path.open("rb") as stream:
                checksum = stream.read(32)
                data = stream.read(32 * self.LIMIT + 1)
        except OSError:
            return
        if not data or len(data) % 32 or hashlib.sha256(data).digest() != checksum:
            return
        self.proofs = {data[i:i+32] for i in range(0, len(data), 32)}
        if isinstance(previous, PackedParentLinks):
            self.packed = previous
            return
        for item in previous.links:
            self.links[item.page_path].append(item)
        for item in previous.pending:
            self.pending[item.page_path].append(item)

    @staticmethod
    def proof(key, payload):
        return hashlib.sha256(bytes.fromhex(key) + payload).digest()

    def get(self, key, origin):
        if not self.proofs:
            return None
        if self.packed is not None:
            payload = self.packed.payload(origin)
        else:
            values = rules.LinkIncrement(links=self.links.get(origin, []), pending=self.pending.get(origin, []))
            payload = values.model_dump_json().encode()
        proof = self.proof(key, payload)
        if proof not in self.proofs:
            return None
        self._keep(proof)
        count_work("relation_dependency_parent_reused")
        return rules.LinkIncrement.model_validate_json(payload)

    def _keep(self, proof):
        if len(self.current) < self.LIMIT * 32:
            self.current.extend(proof)

    def put(self, key, increment):
        self._keep(self.proof(key, increment.model_dump_json().encode()))

    def finish(self):
        if self.path.parent.is_symlink():
            return
        temp = None
        try:
            with NamedTemporaryFile(dir=self.path.parent, delete=False) as stream:
                temp = Path(stream.name)
                stream.write(hashlib.sha256(self.current).digest())
                stream.write(self.current)
            os.replace(temp, self.path)
        except OSError:
            count_work("relation_dependency_proof_write_failed")
        finally:
            if temp is not None:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    count_work("relation_dependency_proof_cleanup_failed")


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                    ensure_ascii=False).encode()).hexdigest()


def _ref_key(passage_id, excerpt):
    return passage_id, " ".join(excerpt.split())


def resolve_pages(contributions, proposals, page_index, legacy, scope, versions, cache):
    targets = rules._target_index(page_index)
    memberships = rules._page_sources(page_index, contributions)
    by_ref = defaultdict(set)
    records = contributions.records
    for number, record in enumerate(records):
        if record.support_status != "SUPPORTED":
            continue
        for ref in record.evidence:
            by_ref[_ref_key(ref.passage_id, ref.excerpt)].add(number)
        for span in record.source_spans:
            by_ref[_ref_key(span.passage_id, span.text)].add(number)

    by_origin = defaultdict(list)
    for proposal in proposals:
        by_origin[proposal.page_path].append(proposal)
    links, pending = [], []
    record_digests = {}
    endpoint_digests = {}
    for origin in sorted(by_origin.keys() | legacy.keys()):
        items = by_origin[origin]
        related = list(legacy.get(origin, ()))
        if not items and not related:
            continue
        names = {rules.normalize_name(value) for value in related}
        names.update(rules.normalize_name(item.target_mention) for item in items)
        resolved = {name: targets.get(name, "") for name in names}
        endpoints = sorted({origin} | {path for path in resolved.values() if path})
        needed = set()
        for item in items:
            for ref in item.evidence_refs:
                needed.update(by_ref.get(_ref_key(str(ref.get("passage_id", "")),
                                                  str(ref.get("excerpt", ""))), ()))
        selected = sorted(needed)
        for number in selected:
            if number not in record_digests:
                record = records[number]
                owners = {part.source_id for part in [*record.evidence, *record.source_spans]}
                record_digests[number] = _digest([record.model_dump(mode="json"),
                                                  sorted((s, versions.get(s)) for s in owners)])
        for path in endpoints:
            if path not in endpoint_digests:
                entry = page_index.get(path)
                if hasattr(entry, "model_dump"):
                    entry = entry.model_dump(mode="json")
                owners = memberships.get(path, set())
                endpoint_digests[path] = _digest([entry, sorted((s, versions.get(s)) for s in owners)])
        key = _digest([scope, rules.RELATION_RULE_VERSION, origin,
                       [item.model_dump(mode="json") for item in items], related, resolved,
                       [(path, endpoint_digests[path]) for path in endpoints],
                       [record_digests[number] for number in selected]])
        row = cache.get(key, origin) if isinstance(cache, ParentDecisions) else cache.get(key)
        if row is None:
            count_work("relation_dependency_pages_rebuilt")
            row = rules._decide_links(
                SimpleNamespace(records=[records[n] for n in selected]), proposals=items,
                page_index=page_index, legacy_related={origin: related},
                index=resolved, page_sources=memberships)
            cache.put(key, row)
        else:
            count_work("relation_dependency_pages_reused")
        links.extend(row.links)
        pending.extend(row.pending)
    if isinstance(cache, ParentDecisions):
        cache.finish()
    return rules.LinkIncrement(links=links, pending=pending)
