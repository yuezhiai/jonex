"""Resolve authored links from their published location and check draft paths."""

from __future__ import annotations

import json
from pathlib import Path
import posixpath
import re
import sys
from urllib.parse import quote, unquote, urlsplit


MARKDOWN_LINK = re.compile(r'(?<!!)\[([^\]\n]*)\]\(([^\s)]+)(?:\s+"[^"]*")?\)')


def _relative_target(owner: str, value: str) -> str | None:
    try:
        parsed = urlsplit(value.strip().strip("<>"))
    except ValueError:
        return None
    if parsed.scheme or parsed.netloc or not parsed.path or parsed.path.startswith("/"):
        return None
    path = unquote(parsed.path)
    if "\\" in path or "\x00" in path:
        return None
    return posixpath.normpath(posixpath.join(posixpath.dirname(owner), path))


def _outside_publication(target):
    return target == ".." or bool(target and target.startswith("../"))


def resolve_link(owner: str, value: str) -> str | None:
    """Resolve a relative Markdown link within the publication namespace."""
    target = _relative_target(owner, value)
    return None if _outside_publication(target) else target


def has_escaping_relative_link(owner, body):
    return any(_outside_publication(_relative_target(owner, match.group(2)))
               for match in MARKDOWN_LINK.finditer(body))


def authored_link_targets(path, body):
    # Long articles cite successive spans of the same source. The fragment
    # never changes its owner. Keep only the last resolution in this call,
    # preserving duplicates, order, escaping and the original URL parser.
    previous = target = None
    for link in MARKDOWN_LINK.finditer(body):
        raw = link.group(2)
        key = raw.partition("#")[0] if "<" not in raw and ">" not in raw else raw
        if previous != key:
            previous, target = key, resolve_link(path, raw)
        if target:
            yield target


def repair_overlong_registered_links(owner, body, registered):
    """Repair extra parent steps only when the remaining path is registered."""
    directory = posixpath.dirname(owner)
    depth = len(directory.split("/"))

    def repair(match):
        value = match.group(2)
        try:
            parsed = urlsplit(value)
        except ValueError:
            return match.group()
        parts = unquote(parsed.path).split("/")
        parents = 0
        while parents < len(parts) and parts[parents] == "..":
            parents += 1
        target = "/".join(parts[parents:])
        if (parsed.scheme or parsed.netloc or parents <= depth or target not in registered
                or not target.startswith(("sources/", "wiki/source-articles/", "wiki/sources/",
                                          "articles/linked/", "full-tables/", "wiki/raw-tables/"))
                or any(part in {"", ".", ".."} for part in parts[parents:])):
            return match.group()
        fixed = parsed._replace(path=quote(posixpath.relpath(target, directory))).geturl()
        left, right = match.start(2) - match.start(), match.end(2) - match.start()
        return match.group()[:left] + fixed + match.group()[right:]

    return MARKDOWN_LINK.sub(repair, body)


def check_draft_links(bundle: Path, output: Path, destination: str) -> dict:
    """Check relative links against registered files and drafts in this batch."""
    bundle = bundle.resolve()
    entries = json.loads((bundle / "indexes/manifest.json").read_text())["files"]
    drafts = {
        destination + path.relative_to(output).as_posix(): path
        for path in output.rglob("*.md")
        if path.is_file() and not path.is_symlink()
    }
    checked = 0
    unresolved = []
    unresolved_total = 0
    for owner, draft in sorted(drafts.items()):
        for link in MARKDOWN_LINK.finditer(draft.read_text()):
            target = _relative_target(owner, link.group(2))
            if target is None:
                continue
            checked += 1
            if target in drafts or target == destination + "index.md":
                continue
            if not _outside_publication(target) and target in entries:
                path = (bundle / target).resolve()
                if path.is_relative_to(bundle) and path.is_file():
                    continue
            unresolved_total += 1
            if len(unresolved) < 30:
                unresolved.append({
                    "article": draft.relative_to(output).as_posix(),
                    "label": link.group(1), "target": target,
                })
    return {
        "checked": checked, "unresolved": unresolved,
        "unresolved_total": unresolved_total,
    }


if __name__ == "__main__":
    publication, output, destination = sys.argv[1:]
    result = check_draft_links(Path(publication), Path(output), destination)
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
