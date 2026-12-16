"""Partition located claims once. Only the source-local group travels with the location."""

from collections import defaultdict
import re
import unicodedata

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
