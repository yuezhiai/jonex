"""Partition located claims once. Only the source-local group travels with the location."""

from collections import defaultdict
from functools import lru_cache
from hashlib import sha256
from importlib.metadata import version as library_version
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import re
import struct
import unicodedata

from jonex_wiki.kernel.telemetry import count_work

from igraph import Graph
from leidenalg import CPMVertexPartition, find_partition


_NUMBER = re.compile(r"(图|表|fig(?:ure)?\.?|table)\s*(\d+(?:[-.－–]\d+)*)", re.I)
_TERMS = re.compile(r"[a-z0-9]+|(?=([\u3400-\u9fff]{2}))")


def _words(text):
    return {match[1] or match[0] for match in _TERMS.finditer(text)}


def _partition(rows):
    # Use a sparse graph. Even a repeated figure number adds only one edge per occurrence.
    edges = defaultdict(float)
    previous = {}
    words = []
    for i, (loc, claim) in enumerate(rows):
        text = unicodedata.normalize("NFKC", claim["proposition"] or "").casefold()
        words.append(_words(text))
        for distance, weight in ((1, .6), (2, .24)):
            if i < distance:
                continue
            other = rows[i - distance][0]
            same_section = other.get("unit_path") == loc.get("unit_path")
            edges[i - distance, i] += weight if same_section else weight * .2
            if same_section and distance == 1 and loc["start_char"] - other["end_char"] <= 1:
                edges[i - 1, i] += 2.4
        for number in sorted(set(_NUMBER.findall(text))):
            if number in previous:
                edges[previous[number], i] += 2.4
            previous[number] = i
        names = set(claim.get("name_leads", ()))
        for lead in claim.get("relation_leads", ()):
            names.update((lead["subject"], lead["target"]))
        for name in sorted({n.casefold() for n in names if len(n) >= 3}):
            if name not in text:
                continue
            if name in previous:
                j = previous[name]
                overlap = len(words[i] & words[j])
                if overlap:
                    edges[j, i] += overlap / len(words[i] | words[j])
            previous[name] = i
    if not edges:
        return range(len(rows))
    graph = Graph(n=len(rows), edges=list(edges))
    return find_partition(graph, CPMVertexPartition, weights=list(edges.values()),
                          resolution_parameter=.025, seed=42).membership


def group_locations(claims):
    """Group equal spans together and keep separate occurrences in their own source."""
    sources = defaultdict(dict)
    for claim in claims:
        for loc in claim["source_locations"]:
            if loc["status"] == "located":
                key = loc["start_char"], loc["end_char"]
                sources[loc["source_id"]].setdefault(key, []).append((loc, claim))
    for spans in sources.values():
        ordered = [spans[key] for key in sorted(spans)]
        labels = _partition([entries[0] for entries in ordered])
        for entries, label in zip(ordered, labels, strict=True):
            for loc, _ in entries:
                loc["group"] = label


@lru_cache(maxsize=1)
def _partition_versions():
    return library_version("igraph"), library_version("leidenalg")


def partition_spans(source, spans, read_entry, directory, scope, version):
    """Only numeric memberships are persisted; every quote is read from this catalog."""
    keys = sorted(spans)
    cache = None
    if directory and scope and all(scope) and version and len(keys) <= 250_000:
        root = Path(directory)
        slot = sha256(json.dumps([scope, source]).encode()).hexdigest()
        # Bounded slots; a collision replaces a hint, never its signature.
        cache = root / "reading-groups" / (slot[:3] + ".labels")
        if root.is_symlink() or cache.parent.is_symlink() or cache.is_symlink():
            cache = None
    if cache:
        identity = sha256(json.dumps(["groups-v1", scope, source, version,
                                      *_partition_versions()],
                                     sort_keys=True).encode())
        for (start, end) in keys:
            path, fingerprint, _ = spans[start, end]
            identity.update(json.dumps([start, end, path]).encode())
            identity.update(fingerprint)
        try:
            size = 4 * len(keys)
            with cache.open("rb") as stream:
                expected = stream.read(32)
                packed = stream.read(size + 1)
            if len(packed) == size and expected == sha256(identity.digest() + packed).digest():
                count_work("reading_group_sources_reused")
                return dict(zip(keys, (label for label, in struct.iter_unpack("<I", packed)), strict=True))
        except OSError:
            pass
    rows = []
    for start, end in keys:
        path, _, offset = spans[start, end]
        entry = read_entry(offset)
        rows.append((dict(start_char=start, end_char=end, unit_path=path),
                     {k:entry.get(k) for k in ("proposition","name_leads","relation_leads") if k in entry}))
    labels = _partition(rows)
    count_work("reading_group_sources_rebuilt")
    if cache:
        temp = None
        try:
            packed = b"".join(struct.pack("<I", label) for label in labels)
            cache.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=cache.parent, delete=False) as stream:
                temp = Path(stream.name)
                stream.write(sha256(identity.digest() + packed).digest())
                stream.write(packed)
            os.replace(temp, cache)
        except OSError:
            pass
        finally:
            if temp:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    count_work("reading_group_cache_cleanup_failures")
    return dict(zip(keys, labels, strict=True))
