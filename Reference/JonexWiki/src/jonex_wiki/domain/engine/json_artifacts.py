"""Lossless, checksummed JSON partitions inside one immutable publication.

Readers restore the original dictionaries/lists; only the physical layout
changes. References are always relative to the pinned version, never another
version or the live published pointer.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import PurePosixPath
from collections import OrderedDict
from collections.abc import Mapping
from threading import RLock

from jonex_wiki.kernel.telemetry import count_work

MARKER = "_jonex_json_shards"


# Only proof identities live in this cache. The directory reader must still
# check the actual immutable file against its separately registered checksum.
_CATALOG_PROOFS = OrderedDict()
_CATALOG_LOCK = RLock()
_CATALOG_LIMIT = 8192


def _catalog_proof(scope, path, checksum, count, keys_digest, *, remember=False):
    if not scope or not all(scope):
        return False
    key = (*scope, path, checksum, count, keys_digest)
    with _CATALOG_LOCK:
        if key in _CATALOG_PROOFS:
            _CATALOG_PROOFS.move_to_end(key)
            return True
        if remember:
            _CATALOG_PROOFS[key] = None
            if len(_CATALOG_PROOFS) > _CATALOG_LIMIT:
                _CATALOG_PROOFS.popitem(last=False)
    return False


def _list_entries(value, id_field):
    occurrences = {}
    for item in value:
        if callable(id_field):
            key = id_field(item)
            occurrence = occurrences.get(key,0);occurrences[key]=occurrence+1
            key = key+':'+str(occurrence)
        else:
            key = item[id_field] if isinstance(item,dict) else getattr(item,id_field)
        yield key,item


def _groups(value, id_field=None, owners=None, bucket_count=256, order=None):
    if id_field is None:
        entries = value.items()
    else:
        entries = _list_entries(value,id_field)
    result = {}
    for key, item in entries:
        if not isinstance(key, str):
            raise ValueError("JSON partition keys must be strings")
        owner = owners(item) if callable(owners) else (owners or {}).get(key)
        group = ("doc-" + hashlib.sha256(owner.encode()).hexdigest()[:32] if owner
                 else "bucket-" + format(int(hashlib.sha256(key.encode()).hexdigest()[:2],16) % bucket_count,'02x'))
        part = result.setdefault(group, {})
        if key in part:
            raise ValueError("duplicate JSON partition record: " + key)
        part[key] = item
        if order is not None:
            order.append(key)
    return result


def _equal(current, previous):
    for key, value in current.items():
        if key not in previous:
            return False
        old = previous[key]
        if value is old:
            continue
        if hasattr(value, "model_dump") and not hasattr(old, "model_dump"):
            value = value.model_dump()
        elif hasattr(old, "model_dump") and not hasattr(value, "model_dump"):
            old = old.model_dump()
        if value != old:
            return False
    return True


def iter_json_artifact(path, data, *, fields, encode, previous=None,
                       previous_specs=None, file_references=None, owners=None, bucket_count=256,
                       verified_content_fields=(), proof_scope=None, known_checksums=None, unchanged_keys=None):
    """Yield changed partitions and early references, then their small manifest.

    ``fields`` maps a dictionary field to None, or a list field to its unique
    record-id attribute/callable. Callable identities retain duplicate entries
    using an occurrence suffix. List order is retained in the manifest.
    ``unchanged_keys`` identifies exact retained values reported by the
    revision-pinned streaming reader; the old partition and reference still
    have to agree on complete membership and checksum.
    """
    if MARKER in data:
        raise ValueError("reserved JSON partition marker")
    header = {key: value for key, value in data.items() if key not in fields}
    specs = {}
    for field, id_field in fields.items():
        value = data[field]
        order = [] if id_field else None
        groups = _groups(value, id_field, (owners or {}).get(field), bucket_count, order)
        old_entries = (previous or {}).get(field, [] if id_field else {})
        if id_field:
            old_entries = dict(_list_entries(old_entries,id_field))
        old_spec = (previous_specs or {}).get(field, {})
        old_parts = {part["path"]: part for part in old_spec.get("parts", [])}
        parts = []
        for group, entries in sorted(groups.items()):
            part_path = f"json-shards/{path.removesuffix('.json')}/{field}/{group}.json"
            keys = sorted(entries)
            keys_sha256 = hashlib.sha256(encode(keys)).hexdigest()
            old_part = old_parts.get(part_path)
            reference = (file_references or {}).get(part_path)
            sizes = None
            contribution_rows = path == "source_contributions.json" and field == "records"
            known = (known_checksums or {}).get(part_path)
            if (isinstance(known, dict) and reference is not None and not contribution_rows
                    and known.get("sha256") == reference.sha256 and reference.path == part_path
                    and known.get("count") == len(entries) and known.get("keys_sha256") == keys_sha256):
                checksum = reference.sha256
                content = reference
                count_work("json_shards_reused_from_projection")
            elif (old_part is not None and reference is not None and reference.path == part_path
                    and (not contribution_rows or "row_bytes" in old_part)
                    and reference.sha256 == old_part["sha256"]
                    and old_part.get("count") == len(entries)
                    and old_part.get("keys_sha256") == keys_sha256
                    # The stored member digest/count above bind this exact
                    # subset; no second grouping of the old full map is needed.
                    and (field in verified_content_fields
                         or (unchanged_keys is not None and entries.keys() <= unchanged_keys.get(field, set()))
                         or (not isinstance(old_entries, (DeferredPartitionField, SpooledModelMapping)) and _equal(entries, old_entries)))):
                checksum = reference.sha256
                content = reference
                if contribution_rows:
                    sizes = old_part.get("row_bytes")
                count_work("json_shards_reused_early")
            else:
                if contribution_rows:
                    from .compile.contribution_delta import encode_rows
                    content, sizes = encode_rows(entries)
                else:
                    content = encode(entries)
                checksum = hashlib.sha256(content).hexdigest()
                if contribution_rows or (path in {"query/navigation.json", "indexes/links.json"} and id_field is None):
                    _catalog_proof(proof_scope, part_path, checksum, len(entries), keys_sha256, remember=True)
                count_work("json_shards_encoded")
                count_work("json_shard_bytes_encoded", len(content))
                count_work("json_shard_bytes_encoded_" + path + "/" + field, len(content))
                if reference is not None and reference.path == part_path and reference.sha256 == checksum:
                    content = reference
                    count_work("json_shards_reused_after_encoding")
            parts.append({"path": part_path, "sha256": checksum,
                          "count": len(entries), "keys_sha256": keys_sha256, 'keys':keys})
            if sizes is not None:
                parts[-1]["row_bytes"] = sizes
            yield part_path, content
        spec = {"kind": "list" if id_field else "dict", "parts": parts}
        if id_field:
            spec["order"] = order
        specs[field] = spec
    header[MARKER] = {"version": 2, "fields": specs}
    yield path, encode(header)


def _part_values(read_bytes, part, content=None):
    content = read_bytes(part['path']) if content is None else content
    if hashlib.sha256(content).hexdigest() != part.get('sha256'):
        raise ValueError('JSON partition checksum mismatch: '+part['path'])
    entries = json.loads(content)
    if not isinstance(entries,dict) or len(entries) != part['count']:
        raise ValueError('JSON partition count mismatch')
    keys = sorted(entries)
    encoded = json.dumps(keys,ensure_ascii=False,separators=(',',':')).encode()
    if hashlib.sha256(encoded).hexdigest() != part.get('keys_sha256'):
        raise ValueError('JSON partition member mismatch')
    if 'keys' in part and keys != part['keys']:
        raise ValueError('JSON partition key catalog mismatch')
    return entries


def _read_sized_records(read_bytes, part, transform, *, wire_transform=None):
    """Decode individually framed contribution rows without a whole-shard JSON tree."""
    content = read_bytes(part["path"])
    if hashlib.sha256(content).hexdigest() != part["sha256"]:
        raise ValueError("JSON partition checksum mismatch: " + part["path"])
    keys = part["keys"]
    sizes = part["row_bytes"]
    if (not isinstance(keys, list) or not all(isinstance(key, str) for key in keys)
            or keys != sorted(set(keys)) or len(keys) != part["count"]
            or not isinstance(sizes, list) or len(keys) != len(sizes)):
        raise ValueError("invalid JSON partition row catalog")
    key_wire = json.dumps(keys, ensure_ascii=False, separators=(",", ":")).encode()
    if hashlib.sha256(key_wire).hexdigest() != part["keys_sha256"]:
        raise ValueError("JSON partition member mismatch")
    pos = 1
    result = {}
    if content[:1] != b"{":
        raise ValueError("invalid JSON partition rows")
    for index, (key, size) in enumerate(zip(keys, sizes)):
        prefix = (b"," if index else b"") + json.dumps(key, ensure_ascii=False).encode() + b":"
        if type(size) is not int or size < 2 or not content.startswith(prefix, pos):
            raise ValueError("invalid JSON partition row boundary")
        start = pos + len(prefix)
        pos = start + size
        if pos >= len(content):
            raise ValueError("invalid JSON partition row size")
        raw = content[start:pos]
        result[key] = wire_transform(raw) if wire_transform else transform(json.loads(raw))
    if content[pos:] != b"}":
        raise ValueError("invalid JSON partition row boundary")
    return result


class PartitionedMapping(Mapping):
    """One revision-pinned field, with bounded selected-part caching."""
    def __init__(self, read_bytes, parts):
        self.read_bytes=read_bytes;self.parts=parts;self.keys_to_part={}
        self.cache=OrderedDict();self.lock=RLock()
        self.cache_budget=8*1024*1024;self.cache_bytes=0
        for index,part in enumerate(parts):
            keys=part.get('keys')
            if (not isinstance(keys,list) or not all(isinstance(k,str) for k in keys)
                    or keys != sorted(set(keys)) or len(keys) != part['count']):
                raise ValueError('invalid JSON partition key catalog')
            encoded=json.dumps(keys,ensure_ascii=False,separators=(',',':')).encode()
            if hashlib.sha256(encoded).hexdigest()!=part['keys_sha256']:
                raise ValueError('JSON partition member mismatch')
            for key in keys:
                if key in self.keys_to_part:raise ValueError('duplicate JSON partition record')
                self.keys_to_part[key]=index

    def __iter__(self):return iter(self.keys_to_part)
    def __len__(self):return len(self.keys_to_part)
    def __contains__(self,key):return key in self.keys_to_part
    def __getitem__(self,key):
        index=self.keys_to_part[key]
        with self.lock:
            if index not in self.cache:
                content=self.read_bytes(self.parts[index]['path'])
                values=_part_values(self.read_bytes,self.parts[index],content)
                if len(content)>self.cache_budget:
                    count_work('json_shards_loaded_on_demand')
                    return values[key]
                self.cache[index]=(values,len(content));self.cache_bytes+=len(content)
                count_work('json_shards_loaded_on_demand')
                while len(self.cache)>1 and (len(self.cache)>32 or self.cache_bytes>self.cache_budget):
                    old,size=self.cache.popitem(last=False)[1];self.cache_bytes-=size
            self.cache.move_to_end(index)
            return self.cache[index][0][key]


def _close_spooled_models(stream, files):
    stream.close()
    for file in files.values():
        file.close()
    files.clear()


class SpooledModelMapping(Mapping):
    """Validated model rows with bounded storage during one parent decode.

    Canonical loose shards can be read directly at their verified row offsets.
    Packed or noncanonical historical shards spill individual rows to a private
    file. A selected-row lookup never rebuilds a whole document partition.
    """
    def __init__(self, model, project=None):
        from tempfile import TemporaryFile
        from weakref import finalize

        self.model = model
        self.project = project
        self.projections = {}
        self.offsets = {}
        self.stream = TemporaryFile()
        self.lock = RLock()
        self.files = OrderedDict()
        self._cleanup = finalize(self, _close_spooled_models, self.stream, self.files)

    def close(self):
        self._cleanup()

    def add_partition(self, read_bytes, part, ref=None):
        content = read_bytes(part["path"])
        if hashlib.sha256(content).hexdigest() != part["sha256"]:
            raise ValueError("JSON partition checksum mismatch: " + part["path"])
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        if text is None or text.startswith("\ufeff") or "\x00" in text:
            # Preserve json.loads' accepted historical UTF-16/32 and BOM shapes.
            entries = _part_values(read_bytes, part, content)
            for key, value in entries.items():
                raw = json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
                self._add(key, value, raw, None, 0)
            return

        # JSONDecoder parses one raw value at a time. Track the corresponding
        # UTF-8 byte offsets so validation doesn't require re-encoding the model
        # or retaining the decoded dictionary of a whole source partition.
        decoder = json.JSONDecoder()
        whitespace = " \t\r\n"

        def advance(pos):
            while pos < len(text) and text[pos] in whitespace:
                pos += 1
            return pos

        pos = advance(0)
        if text[pos:pos + 1] != "{":
            raise ValueError("invalid JSON partition rows")
        pos = advance(pos + 1)
        keys = []
        last_char = last_byte = 0
        direct_path = ref.file_path if ref is not None else None
        base_offset = 0
        if extent := getattr(ref, "extent", None):
            direct_path, base_offset, length = extent
            if base_offset < 0 or length != len(content):
                raise ValueError("invalid JSON partition extent")
            count_work("previous_pinned_pack_bytes", length)
        while text[pos:pos + 1] != "}":
            key, pos = decoder.raw_decode(text, pos)
            if not isinstance(key, str) or key in self.offsets:
                raise ValueError("duplicate or invalid JSON partition record")
            pos = advance(pos)
            if text[pos:pos + 1] != ":":
                raise ValueError("invalid JSON partition row separator")
            start = advance(pos + 1)
            value, end = decoder.raw_decode(text, start)
            byte_start = last_byte + len(text[last_char:start].encode("utf-8"))
            byte_end = byte_start + len(text[start:end].encode("utf-8"))
            self._add(key, value, content[byte_start:byte_end], direct_path, base_offset + byte_start)
            last_char, last_byte = end, byte_end
            keys.append(key)
            pos = advance(end)
            if text[pos:pos + 1] == "}":
                break
            if text[pos:pos + 1] != ",":
                raise ValueError("invalid JSON partition row separator")
            pos = advance(pos + 1)
            if text[pos:pos + 1] == "}":
                raise ValueError("invalid JSON partition trailing comma")
        if text[pos:pos + 1] != "}" or advance(pos + 1) != len(text):
            raise ValueError("invalid JSON partition boundary")
        if len(keys) != part["count"]:
            raise ValueError("JSON partition count mismatch")
        keys.sort()
        if hashlib.sha256(json.dumps(keys, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest() != part["keys_sha256"]:
            raise ValueError("JSON partition member mismatch")
        if "keys" in part and keys != part["keys"]:
            raise ValueError("JSON partition key catalog mismatch")

    def _add(self, key, value, raw, direct_path, start):
        if key in self.offsets:
            raise ValueError("duplicate JSON partition record")
        row = self.model.model_validate(value)
        if self.project is not None:
            self.projections[key] = self.project(row)
        if direct_path:
            self.offsets[key] = (direct_path, start, len(raw), hashlib.sha256(raw).digest())
            count_work("previous_pinned_model_rows")
        else:
            self.offsets[key] = (None, self.stream.tell(), len(raw), None)
            self.stream.write(raw)
            count_work("previous_spooled_model_rows")
            count_work("previous_spooled_model_bytes", len(raw))

    def __iter__(self):
        return iter(self.offsets)

    def __len__(self):
        return len(self.offsets)

    def __contains__(self, key):
        return key in self.offsets

    def __getitem__(self, key):
        path, start, size, checksum = self.offsets[key]
        with self.lock:
            stream = self.stream
            if path is not None:
                if path not in self.files:
                    self.files[path] = open(path, "rb")
                    if len(self.files) > 16:
                        self.files.popitem(last=False)[1].close()
                self.files.move_to_end(path)
                stream = self.files[path]
            stream.seek(start)
            raw = stream.read(size)
        if checksum is not None and hashlib.sha256(raw).digest() != checksum:
            raise ValueError("previous compiler row checksum mismatch: " + key)
        count_work("previous_spooled_model_rows_read")
        return self.model.model_validate(json.loads(raw))


class DeferredPartitionField:
    """Previously validated, revision-pinned dictionaries used only at publication."""
    def __init__(self, read_bytes, parts):
        self.read_bytes = read_bytes
        self.parts = parts

    def iter_items(self):
        for part in self.parts:
            count_work("previous_deferred_parts_streamed")
            yield from _part_values(self.read_bytes, part).items()

    def member_keys(self):
        for part in self.parts:
            yield from part["keys"]

    def materialize(self):
        return dict(self.iter_items())


def load_json_artifact(read_bytes, path, *, manifests=None, lazy_fields=(), restore_partition=None, transform_rows=None,
                       content_key=None, verified_content_fields=None, transform_wire_rows=None,
                       discard_fields=(), deferred_fields=(), proof_scope=None, registered=None, spooled_fields=None, file_reference=None, spool_scope=None):
    """Restore old monolithic or new partitioned JSON, rejecting broken refs."""
    data = json.loads(read_bytes(path))
    if not isinstance(data, dict) or MARKER not in data:
        return data
    marker = data.pop(MARKER)
    if (not isinstance(marker, dict) or type(marker.get("version")) is not int or marker.get("version") not in (1,2)
            or not isinstance(marker.get("fields"), dict)):
        raise ValueError("unsupported JSON partition manifest")
    prefix = f"json-shards/{path.removesuffix('.json')}/"
    seen_paths = set()
    for field, spec in marker["fields"].items():
        if (not isinstance(field, str) or field in data or not isinstance(spec, dict)
                or spec.get("kind") not in ("dict", "list")):
            raise ValueError("invalid JSON partition field")
        values = {}
        if not isinstance(spec.get("parts"), list):
            raise ValueError("invalid JSON partition list")
        for part in spec["parts"]:
            if not isinstance(part, dict) or type(part.get("count")) is not int or part["count"] < 0:
                raise ValueError("invalid JSON partition descriptor")
            if marker['version']==2 and 'keys' not in part:
                raise ValueError('missing JSON partition key catalog')
            relative = part.get("path", "")
            if not isinstance(relative, str):
                raise ValueError("invalid JSON partition path")
            pure = PurePosixPath(relative)
            if (not relative.startswith(prefix + field + "/") or pure.is_absolute()
                    or any(segment in ("", ".", "..") for segment in relative.split("/"))
                    or "\\" in relative or relative in seen_paths):
                raise ValueError("invalid JSON partition path")
            seen_paths.add(relative)
        if (marker['version']==2 and spec['kind']=='dict' and field in lazy_fields):
            data[field]=PartitionedMapping(read_bytes,spec['parts'])
            continue
        if (marker["version"] == 2 and spec["kind"] == "dict"
                and (field in discard_fields or field in deferred_fields)):
            # Check member lists and cross-shard uniqueness even on a proof
            # hit. A physically changed file is caught by view.verify_integrity.
            PartitionedMapping(read_bytes, spec["parts"])
            for part in spec["parts"]:
                args = (proof_scope, part["path"], part["sha256"], part["count"], part["keys_sha256"])
                if (registered is not None and registered.get(part["path"]) == part["sha256"]
                        and _catalog_proof(*args)):
                    count_work("previous_verified_catalog_parts_reused")
                else:
                    _part_values(read_bytes, part)
                    _catalog_proof(*args, remember=True)
            if field in deferred_fields:
                data[field] = DeferredPartitionField(read_bytes, spec["parts"])
            continue
        spool_spec = (spooled_fields or {}).get(field)
        spool = None
        if spool_spec is not None and spec["kind"] == "dict":
            model, project = spool_spec if isinstance(spool_spec, tuple) else (spool_spec, None)
            spool = SpooledModelMapping(model, project)
            if spool_scope is not None:
                spool_scope.callback(spool.close)
            values = spool
        check_keys = spec["kind"] == "list" and content_key is not None
        for part in spec['parts']:
            if spool is not None:
                ref = file_reference(part["path"]) if file_reference else None
                if ref is not None and getattr(ref, "sha256", None) != part["sha256"]:
                    ref = None
                spool.add_partition(read_bytes, part, ref=ref)
                continue
            # A caller can supply exact, content-addressed values it already
            # owns (e.g. validated current archive passages). The source must
            # still verify its complete directory before releasing the result.
            entries = restore_partition(field, part) if restore_partition else None
            transform = (transform_rows or {}).get(field)
            if entries is None and transform and "row_bytes" in part and "keys" in part:
                wire_transform = (transform_wire_rows or {}).get(field)
                if (wire_transform and registered is not None and registered.get(part["path"]) == part["sha256"]
                        and _catalog_proof(proof_scope, part["path"], part["sha256"], part["count"], part["keys_sha256"])):
                    count_work("previous_canonical_contribution_parts_reused")
                    entries = _read_sized_records(read_bytes, part, transform, wire_transform=wire_transform)
                else:
                    entries = _read_sized_records(read_bytes, part, transform)
            else:
                if entries is None:
                    entries = _part_values(read_bytes, part)
                if transform:
                    for key in entries:
                        entries[key] = transform(entries[key])
            if check_keys:
                # Callable list IDs are hashes of the raw rows plus an occurrence
                # suffix. Validate the identity before reusing a part by key alone.
                check_keys = all(key.rpartition(":")[0] == content_key(row)
                                 for key, row in entries.items())
            if values.keys() & entries.keys():
                raise ValueError("JSON partition count or duplicate record mismatch")
            values.update(entries)
        if spec["kind"] == "list":
            order = spec.get("order")
            if (not isinstance(order, list) or not all(isinstance(key, str) for key in order)
                    or len(order) != len(values)
                    or len(set(order)) != len(order) or set(order) != set(values)):
                raise ValueError("JSON partition list order mismatch")
            data[field] = [values[key] for key in order]
            if check_keys and verified_content_fields is not None:
                verified_content_fields.add(field)
        else:
            data[field] = values
    if manifests is not None:
        manifests[path] = marker["fields"]
    return data
