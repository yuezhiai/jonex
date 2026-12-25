"""Private source relation checkpoints. Cross-source identity binding runs after assembly."""
import hashlib
import json
from pathlib import Path
from collections import defaultdict

from jonex_wiki.kernel.telemetry import count_work
from . import source_relations as rules
from .projection_cache import ProjectionCache

# A bounded slot cache for each store. Collisions cost a recomputation only.
SLOTS = 1024
_cache = ProjectionCache("source_relation_cache", max_bytes=512 * 1024)


def _bytes(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def _hash(value):
    return hashlib.sha256(_bytes(value)).hexdigest()


def _text_hash(value):
    # Hash source text without first making an escaped JSON copy of the article.
    return hashlib.sha256(value.encode()).hexdigest()


_read = _cache.read
_write = _cache.write


def record_signature(record, page_index, versions, *, canonical=None):
    """Hash the canonical record and the exact dependent display/version inputs."""
    get = rules._get
    if get(record, "support_status") != "SUPPORTED" or get(record, "unresolved_evidence", []):
        return None
    owners = {get(span, "source_id") for span in get(record, "source_spans", [])}
    displays = [get(d, "page_path") for d in get(record, "displays", []) if get(d, "page_path") in page_index]
    if canonical is None:
        data = record.model_dump(mode="json") if hasattr(record, "model_dump") else record
        canonical = _bytes(data)
    digest = hashlib.sha256(b"[")
    digest.update(canonical)
    digest.update(b",")
    digest.update(_bytes(displays))
    digest.update(b",")
    digest.update(_bytes(sorted((sid, versions.get(sid)) for sid in owners)))
    digest.update(b"]")
    return digest.hexdigest()


def _public_parts(fragment, sid):
    """Record the exact immutable source-owned shard produced by this fragment."""
    group = "doc-" + hashlib.sha256(sid.encode()).hexdigest()[:32]
    parts = {}
    for field, key in (("entities", "entity_id"), ("relations", "relation_id")):
        entries = {row[key]: row for row in fragment[field]}
        if len(entries) != len(fragment[field]):
            raise ValueError("duplicate source relation record")
        if entries:
            path = f"json-shards/query/source_relations/{field}/{group}.json"
            parts[path] = {"count": len(entries), "keys_sha256": _hash(sorted(entries)),
                           "sha256": _hash(entries)}
    return parts


def build_fragments(records, archive, snapshots, page_index, paths, readers, directory, scope, versions,
                    record_signatures=None, public_parts=None):
    get = rules._get
    partition = defaultdict(list)
    signatures = defaultdict(list)
    passages = defaultdict(set)
    for record in records:
        if get(record, "support_status") != "SUPPORTED" or get(record, "unresolved_evidence", []):
            continue
        spans = get(record, "source_spans", [])
        owners = {get(span, "source_id") for span in spans}
        fingerprint = (record_signatures or {}).get(id(record))
        if fingerprint is None:
            fingerprint = record_signature(record, page_index, versions)
        else:
            count_work("source_relation_record_signatures_shared")
        for sid in owners:
            partition[sid].append(record)
            signatures[sid].append(fingerprint)
        for span in spans:
            passages[get(span, "source_id")].add(get(span, "passage_id"))
    result = rules._extract([], archive, snapshots, page_index, paths, readers)
    root = Path(directory) / "source-relation-fragments"
    for sid, group in partition.items():
        if sid not in snapshots:
            continue
        snapshot = snapshots[sid]
        locations = []
        for pid in sorted(passages[sid]):
            passage = archive.get(pid)
            if not passage:
                locations.append([pid, None])
                continue
            meta = get(passage, "source_metadata", {}) or {}
            locations.append([pid, get(passage, "source_id", sid), _text_hash(get(passage, "text", "")),
                              _hash([meta.get(k) for k in ("char_start", "char_end", "snapshot_text")]),
                              snapshot.get("passage_starts", {}).get(pid)])
        signature = _hash(["fragment-v2", rules.RULE, scope, sid, signatures[sid], locations,
                           _text_hash(get(snapshot, "text", "")), readers.get(sid, []),
                           (paths or {}).get(sid, "sources/articles/" + sid + ".md")])
        slot = int(_hash([scope, sid]), 16) % SLOTS
        file = root / f"{slot:04d}.fragment"
        fragment = _read(file, signature)
        if fragment is None:
            count_work("source_relation_sources_rebuilt")
            fragment = rules._extract(group, archive, snapshots, page_index, paths, readers, only_source=sid)
            if public_parts is not None:
                fragment["_public_parts"] = _public_parts(fragment, sid)
            _write(file, signature, fragment)
        else:
            count_work("source_relation_sources_reused")
            if public_parts is not None and not isinstance(fragment.get("_public_parts"), dict):
                # Upgrade old fragment encodings once. The checksum binds both
                # the fragment rows and their corresponding public partitions.
                fragment["_public_parts"] = _public_parts(fragment, sid)
                _write(file, signature, fragment)
        if public_parts is not None:
            public_parts.update(fragment["_public_parts"])
        result["entities"].extend(fragment["entities"])
        result["relations"].extend(fragment["relations"])
        result["unbound_span_count"] += fragment["unbound_span_count"]
    result["entities"].sort(key=lambda entity: entity["entity_id"])
    result["relations"].sort(key=lambda edge: (edge["source_id"], edge["evidence"]["start_char"], edge["relation_id"]))
    return result
