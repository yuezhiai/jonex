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


def verified_corrections(registry, read, paths, *, include_editorial=False):
    """Compute precise area/line identities where source wording was replaced."""
    results = []
    for path, article in registry["articles"].items():
        if path not in paths or article.get("orphaned") or (not include_editorial and article.get("intent")=="editorial"):
            continue
        lines = read(path).splitlines()
        positions = {}
        for index, line in enumerate(lines, 1):
            line = line.strip()
            if line:
                positions.setdefault(line, []).append(index)
        for patch in article.get("changes", []):
            before = patch["before"].strip()
            after = patch["after"]
            if not after.strip():
                continue
            offset = next(i for i, line in enumerate(after.splitlines()) if line.strip())
            after = after.strip()
            pairs = (zip(before.splitlines(), after.splitlines())
                     if before and len(before.splitlines()) == len(after.splitlines())
                     else (("", line) for line in after.splitlines()))
            for index, (old_line, new_line) in enumerate(pairs, offset):
                new_line = new_line.strip()
                if not new_line or _NON_FACT.match(new_line):
                    continue
                old = fact_key(old_line)
                new = fact_key(new_line)
                located = positions.get(new_line, [])
                if not located or old == new:
                    continue
                line = located[0]
                if len(located) > 1:
                    # Identical statements can legitimately survive a decision.
                    # Only trust a post-edit coordinate verified against the text.
                    if "after_line" not in patch:
                        continue
                    line = patch["after_line"] + index
                    if not 1 <= line <= len(lines) or lines[line - 1].strip() != new_line:
                        continue
                if _NON_FACT.match(old_line):
                    old = ""
                ident = hashlib.sha256((article["id"] + "\0" + old + "\0" + new + "\0" + str(line)).encode()).hexdigest()
                results.append({"id": ident, "source_ids": article.get("source_document_ids", []), "revision_id": article["id"], "path": path,
                                "line": line, "original": visible_text(old_line) if old else "",
                                "quote": new_line, "original_key": old, "current_key": new})
                adopted = article.get("adopted_sources", {}).get(str(line))
                if adopted:
                    from jonex_wiki.domain.engine.compile.fact_decisions import digest
                    if adopted["line_digest"] == digest(new_line):
                        results[-1]["adopted_source"] = adopted
    return results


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
