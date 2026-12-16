"""Point the Agent to a missing policy qualification without supplying an answer."""

from pathlib import Path
import re
import shlex

from jonex_wiki.adapters.agent_find import read_passages


_MATERIAL_ISSUANCE = "material_issuance"


def _is_same_excerpt(item, original):
    first, last, text = item.first_line, item.last_line, item.text
    if (type(first) is not int or type(last) is not int or not 1 <= first <= last <= len(original)
            or not isinstance(text, str) or not text.strip()):
        return False
    selected = "\n".join(original[first - 1:last])
    # A selected excerpt can be a clipped portion of this original range.
    # Its presence says nothing about a qualifying sentence omitted from it.
    return text.strip() in selected


def _same_extent(packet, original):
    extent = getattr(packet, "source_extent", None)
    if (not isinstance(extent, tuple) or len(extent) != 2 or any(type(n) is not int for n in extent)
            or not 1 <= extent[0] <= extent[1] <= len(original)
            or any(not extent[0] <= item.first_line <= item.last_line <= extent[1] for item in packet.passages)):
        return None
    first, last = extent
    return (sum(len(line) + 1 for line in original[:first - 1]),
            sum(len(line) + 1 for line in original[:last]) - 1)


def _explicit_subject(text, subject):
    words = re.findall(r"[A-Za-z]+", subject.casefold())
    if not words:
        return False
    final = words[-1]
    variants = {final}
    if final.endswith("s") and len(final) > 4 and not final.endswith("ss"):
        variants.add(final[:-1])
    prose = " " + " ".join(re.findall(r"[A-Za-z]+", text.casefold())) + " "
    return any(" " + " ".join([*words[:-1], word]) + " " in prose for word in variants)


def _issuance_lines(passage, clause):
    first = passage.text.find(clause)
    if first < 0 or passage.text.find(clause, first + 1) >= 0:
        return None
    last = first + len(clause) - 1
    return (passage.first_line + passage.text.count("\n", 0, first),
            passage.first_line + passage.text.count("\n", 0, last))


def policy_gap_hint(packet, ledger, finder):
    """Return a single, verified read instruction for a missing issuance condition."""
    if packet is None or not finder or _MATERIAL_ISSUANCE not in packet.missing or not packet.passages:
        return None
    path, subject = packet.source_path, packet.subject
    if (not isinstance(path, str) or not path.startswith("sources/articles/")
            or path not in ledger.source_paths or not isinstance(subject, str) or not subject.strip()
            or not Path(finder).is_absolute()):
        return None

    from jonex_wiki.domain.reading.policy_timing import (
        _MAX_SOURCE_BYTES, _passage_candidates, _YEAR, policy_issuance_clause, policy_passage_facets,
    )

    try:
        text = ledger.access.read_text(path, max_bytes=_MAX_SOURCE_BYTES)
        original = text.removesuffix("\n").split("\n")
        if not all(_is_same_excerpt(item, original) for item in packet.passages):
            return None
        scope = _same_extent(packet, original)
        if scope is None:
            return None
        first_cycle_years = set()
        anchors = []
        complete_rows = set()
        for item in packet.passages:
            facets = policy_passage_facets(item.text, subject=subject)
            if _MATERIAL_ISSUANCE in facets:
                return None
            if facets:
                anchors.append(item)
            if "first_cycle" in facets:
                first_cycle_years.update(_YEAR.findall(item.text))
            for row, line in enumerate(item.text.split("\n"), item.first_line):
                if row <= item.last_line and line == original[row - 1]:
                    complete_rows.add(row)
        if len(first_cycle_years) > 1:
            return None
        candidates = [part for part in _passage_candidates(text, subject, *scope)
                      if {_MATERIAL_ISSUANCE, "first_cycle"} <= set(part.facets)
                      and (_explicit_subject(part.text, subject) or any(
                          part.first_line <= anchor.first_line <= anchor.last_line <= part.last_line
                          for anchor in anchors
                      )) and (not first_cycle_years or set(_YEAR.findall(part.text)) == first_cycle_years)]
        if len(candidates) != 1:
            return None
        clause = policy_issuance_clause(candidates[0].text)
        lines = _issuance_lines(candidates[0], clause) if clause else None
        if lines is None:
            return None
        first, last = lines
        issuing_rows = [row for row in range(first, last + 1)
                        if policy_issuance_clause(original[row - 1], require_first_cycle=False)]
        if len(issuing_rows) == 1:
            row = issuing_rows[0]
            if all(other == row or other in complete_rows or not original[other - 1].strip()
                   for other in range(first, last + 1)):
                first = last = row
        locator = f"{first}:{last}"
        hit, = read_passages(ledger.access.root, [(path, locator)])["hits"]
        actual = list(enumerate(original[first - 1:last], first))
        if hit.get("path") != path or hit.get("lines") != actual:
            return None
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return None

    command = shlex.join([str(finder), "--read", path, locator])
    return (
        "The supplied passage packet identifies an unresolved first-year materials issuance condition. "
        f"Read the same publication's verified original range with `{command}`. "
        "Check that the wording applies to the first-year procedure asked about, and cite it if it does. "
        "Continue with the normal evidence search for any other unresolved conditions."
    )
