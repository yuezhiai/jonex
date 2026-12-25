"""Patch the public contribution map without expanding all historical evidence.

The list order and digest are part of the reader contract. Offsets refer to
canonical UTF-8 bytes inside one checksummed, immutable records partition.
Other maps retain the normal JSON artifact encoding. No sidecar or old path
is required by a published reader.
"""
from __future__ import annotations

from contextlib import ExitStack
from hashlib import sha256
from io import BytesIO
import json
import mmap
import zlib

from jonex_wiki.domain.engine.json_artifacts import MARKER, PartitionedMapping, load_json_artifact
from jonex_wiki.kernel.telemetry import count_work

FILE = "source_contributions.json"


def _bytes(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      default=lambda item: item.model_dump()).encode()


def _table(entries, raw):
    stream = BytesIO()
    stream.write(b"{")
    sizes = []
    for i, key in enumerate(sorted(entries)):
        if i:
            stream.write(b",")
        stream.write(_bytes(key))
        stream.write(b":")
        start = stream.tell()
        if raw:
            content, a, b = entries[key]
            stream.write(memoryview(content)[a:b])
        else:
            stream.write(_bytes(entries[key]))
        sizes.append(stream.tell() - start)
    stream.write(b"}")
    return stream.getvalue(), sizes


def encode_rows(entries):
    return _table(entries, False)


def _wire_records(root, files, part, stack):
    name = part["path"]
    if files.get(name) != part["sha256"]:
        raise ValueError("unregistered contribution shard")
    PartitionedMapping(None, [part])  # verify catalog cardinality, order and member digest
    path = root / name
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("invalid contribution shard")
    with path.open("rb") as stream:
        content = stack.enter_context(mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ))
    if sha256(content).hexdigest() != part["sha256"]:
        raise ValueError("invalid contribution bytes")
    sizes = part["row_bytes"]
    keys = part["keys"]
    if not isinstance(sizes, list) or len(sizes) != len(keys) or content[:1] != b"{":
        raise ValueError("invalid contribution offsets")
    result = {}
    pos = 1
    for i, (key, size) in enumerate(zip(keys, sizes)):
        prefix = (b"," if i else b"") + _bytes(key) + b":"
        start = pos + len(prefix)
        if type(size) is not int or size < 2 or content[pos:start] != prefix:
            raise ValueError("invalid contribution offset")
        pos = start + size
        if pos >= len(content) or content[start:start+1] != b"{" or content[pos-1:pos] != b"}":
            raise ValueError("invalid contribution boundary")
        result[key] = content, start, pos
    if pos + 1 != len(content) or content[pos:] != b"}":
        raise ValueError("trailing contribution bytes")
    return result


def _digest(data):
    from .bundle_codec import _canonical_fragments
    checksum = sha256()
    checksum.update(b"{")
    for i, field in enumerate(sorted(k for k in data if k != "digest")):
        if i:
            checksum.update(b",")
        checksum.update(_bytes(field) + b":")
        if field == "records":
            checksum.update(b"[")
            for j, (content, a, b) in enumerate(data[field]):
                if j:
                    checksum.update(b",")
                checksum.update(memoryview(content)[a:b])
            checksum.update(b"]")
        else:
            for fragment in _canonical_fragments(data[field]):
                checksum.update(fragment.encode())
    checksum.update(b"}")
    return checksum.hexdigest()


def project(root, files, db, revised, write):
    """Return the effective digest, or None for old encodings with no byte map."""
    header = json.loads((root / FILE).read_bytes())
    marker = header.get(MARKER, {})
    specs = marker.get("fields", {})
    if marker.get("version") != 2 or not {"records", "fact_index"} <= specs.keys():
        return None
    parts = specs["records"]["parts"]
    if not parts or len(parts) > 512 or any("row_bytes" not in part for part in parts):
        return None

    with ExitStack() as stack:
        records = {}
        def restore(field, part):
            if field != "records":
                return None
            rows = _wire_records(root, files, part, stack)
            records.update(rows)
            return rows

        data = load_json_artifact(lambda name: (root / name).read_bytes(), FILE, restore_partition=restore)
        reverse = data["fact_index"]
        owners = {k: p["path"] for p in specs["fact_index"]["parts"] for k in p["keys"]}
        touched = set()
        updates = {}
        for rid in revised:
            if rid not in records:
                continue
            content, a, b = records[rid]
            record = json.loads(content[a:b])
            row = db.execute("SELECT payload FROM records WHERE id=?", (rid,)).fetchone()
            if not row or record["record_id"] != rid:
                raise ValueError("invalid revised contribution")
            updated = json.loads(zlib.decompress(row[0]))
            old = record["normalized_proposition"]
            record.update({k: updated[k] for k in record if k in updated})
            new = record["normalized_proposition"]
            if record["record_id"] != rid:
                raise ValueError("revised contribution changed identity")
            if new != old:
                reverse[old].remove(rid)
                if not reverse[old]:
                    del reverse[old]
                reverse.setdefault(new, []).append(rid)
                reverse[new].sort()
                touched.add(owners[old])
                # A new key may hash into a bucket that did not exist before.
                # Reuse its predecessor's slot. Shard membership is explicit.
                touched.add(owners.setdefault(new, owners[old]))
            raw = _bytes(record)
            if raw != content[a:b]:
                updates[rid] = raw, 0, len(raw)
        records.update(updates)
        data["records"] = [records[rid] for rid in specs["records"]["order"]]
        header["digest"] = _digest(data)
        for part in parts:
            if not updates.keys().isdisjoint(part["keys"]):
                rows = {rid: records[rid] for rid in part["keys"]}
                raw, part["row_bytes"] = _table(rows, True)
                write(part["path"], raw)
                part["sha256"] = sha256(raw).hexdigest()
                count_work("projection_record_parts_written")
            else:
                count_work("projection_record_parts_shared")
        groups = {name: {} for name in touched}
        for key, values in reverse.items():
            if owners[key] in groups:
                groups[owners[key]][key] = values
        for part in specs["fact_index"]["parts"]:
            if part["path"] not in groups:
                continue
            entries = groups[part["path"]]
            keys = sorted(entries)
            raw = _bytes(entries)
            write(part["path"], raw)
            part.update(keys=keys, count=len(keys), keys_sha256=sha256(_bytes(keys)).hexdigest(),
                        sha256=sha256(raw).hexdigest())
            count_work("projection_reverse_parts_written")
        write(FILE, _bytes(header))
        count_work("projection_record_rows_patched", len(updates))
        count_work("projection_record_rows_shared", len(records) - len(updates))
        return header["digest"]
