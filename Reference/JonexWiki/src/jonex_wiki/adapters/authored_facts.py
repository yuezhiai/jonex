"""Path-scoped projections for deterministic changes to published facts.

The standalone wiki-find command imports this module too. Keep its dependencies
in the standard library, and preserve source bytes when a correction applies.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata

CORRECTIONS = "indexes/authored_corrections.json"
_LINK = re.compile(r"(?<!!)\[([^]\n]+)\]\((?:<[^>\n]+>|[^)\n]+)\)")
_NUMBER = re.compile(r"[0-9]+(?:[,.][0-9]+)*")
_NON_FACT = re.compile(r"^\s*(?:#+\s|[!<`]|\|?\s*[:-]+\s*\|)")


def visible_text(line):
    return _LINK.sub(r"\1", line.strip())


def fact_key(line):
    line = unicodedata.normalize("NFKC", visible_text(line)).casefold()
    # Punctuation and these discourse particles are common differences between
    # an otherwise identical sentence and the subject/field/value table row.
    line = re.sub(r"(?<=[\u3400-\u9fff])[的为是](?=\s*[\u3400-\u9fff0-9])", "", line)
    return "".join(char for char in line if char.isalnum() or char in ".%+-").strip(".")


def verified_corrections(registry, read, paths):
    """Compute precise area/line identities where source wording was replaced."""
    results = []
    for path, article in registry["articles"].items():
        if path not in paths or article.get("orphaned"):
            continue
        lines = read(path).splitlines()
        positions = {}
        for index, line in enumerate(lines, 1):
            line = line.strip()
            if line:
                positions.setdefault(line, []).append(index)
        for patch in article.get("changes", []):
            before = patch["before"].strip()
            after = patch["after"].strip()
            if not after:
                continue
            pairs = (zip(before.splitlines(), after.splitlines())
                     if before and len(before.splitlines()) == len(after.splitlines())
                     else (("", line) for line in after.splitlines()))
            for old_line, new_line in pairs:
                new_line = new_line.strip()
                if not new_line or _NON_FACT.match(new_line):
                    continue
                old = fact_key(old_line)
                new = fact_key(new_line)
                located = positions.get(new_line, [])
                if len(located) != 1 or old == new or len(new) < 8:
                    continue
                if len(old) < 8 or _NON_FACT.match(old_line):
                    old = ""
                ident = hashlib.sha256((article["id"] + "\0" + old + "\0" + new).encode()).hexdigest()
                results.append({"id": ident, "revision_id": article["id"], "path": path,
                                "line": located[0], "original": visible_text(old_line) if old else "",
                                "quote": new_line, "original_key": old, "current_key": new})
    return results


def replace_duplicate_facts(text, corrections):
    """Update equivalent authored rows while preserving the surrounding format."""
    pairs = {}
    for correction in corrections:
        old = correction["original_key"]
        new = correction["current_key"]
        old_values = _NUMBER.findall(old)
        new_values = _NUMBER.findall(new)
        if (len(old_values) != 1 or len(new_values) != 1
                or _NUMBER.sub("@", old) != _NUMBER.sub("@", new)):
            continue
        pairs.setdefault(old, set()).add((old_values[0], new_values[0]))

    result = []
    for line in text.splitlines(keepends=True):
        alternatives = pairs.get(fact_key(line))
        # Never select between competing author revisions or update a shared
        # numeral independently of the exact subject, measure and conditions.
        if alternatives and len(alternatives) == 1 and not _NON_FACT.match(line):
            numerals = list(_NUMBER.finditer(line))
            old, new = next(iter(alternatives))
            if len(numerals) == 1 and numerals[0][0] == old:
                span = numerals[0]
                line = line[:span.start()] + new + line[span.end():]
        result.append(line)
    return "".join(result)


def correction_data(root, entries):
    if CORRECTIONS not in entries:
        return {}
    target = (root / CORRECTIONS).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        return {}
    data = target.read_bytes()
    if hashlib.sha256(data).hexdigest() != entries[CORRECTIONS]:
        raise ValueError("AUTHORED_CORRECTIONS_CONTENT_CHANGED")
    return json.loads(data)


def correction_rows(root, entries):
    return correction_data(root, entries).get("changes", [])


def project_corrected_hits(hits, corrections, native=()):
    by_original = {}
    for row in corrections:
        if row["original_key"]:
            by_original.setdefault(row["original_key"], []).append(row)
    result = []
    for hit in hits:
        snippets = (hit.get("lead") or hit.get("preview") or "").splitlines()
        matching = {row["id"]: row for snippet in snippets
                    for row in by_original.get(fact_key(snippet), [])}
        if not matching:
            table = hit.get("table_id")
            cells = [cell for cell in native if table and cell["table_id"] == table]
            result.append({**hit, "current_authored_cells": cells[:3]} if cells else hit)
            continue
        for correction in matching.values():
            result.append({"path": correction["path"], "line": correction["line"],
                           "matched_in": "authored_correction", "preview": correction["quote"],
                           "authored_revision_id": correction["revision_id"],
                           "historical_source": hit.get("path")})
    return list({(hit.get("path"), hit.get("line"), hit.get("matched_in"), hit.get("lead")):
                hit for hit in result}.values())


def correction_leads(query, corrections, limit=4):
    """Find relevant authored locations before the original-source fallback."""
    def keywords(value):
        normalized = unicodedata.normalize("NFKC", value).casefold()
        ordinary = set(re.findall(r"[a-z]{3,}", normalized))
        for region in re.findall(r"[\u3400-\u9fff]{2,}", normalized):
            ordinary.update(region[index:index + 2] for index in range(len(region) - 1))
        return ordinary

    requested = keywords(query)
    scored = []
    for correction in corrections:
        shared = requested & keywords(correction["quote"])
        if len(shared) >= 2 or (len(shared) == 1 and len(requested) == 1):
            scored.append((len(shared), correction["path"], correction["line"]))
    leads = sorted(set(scored), key=lambda row: (-row[0], row[1], row[2]))
    return [{"path": path, "line": line} for _, path, line in leads[:limit]]
