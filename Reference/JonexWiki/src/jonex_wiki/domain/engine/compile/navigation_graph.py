"""Renderer-owned directory graph; deterministic and rebuildable."""

import json
import re
from pathlib import Path

PATH = "indexes/navigation_graph.json"


def build(pub, *, registered=None):
    root = pub / "wiki"
    adjacency = {}
    broken = []
    indexes = (root.rglob("index.md") if registered is None else
               (pub / name for name in registered if name.startswith("wiki/") and name.endswith("/index.md")))
    for file in sorted(indexes):
        parent = file.relative_to(root).as_posix()
        children = []
        for match in re.finditer(
            r"(?m)^- \[\[([^\]|#]+)(?:\|[^\]]*)?\]\]", file.read_text()
        ):
            target = match.group(1)
            if registered is None:
                path = (root / target).resolve()
                valid = path.is_relative_to(root.resolve()) and path.is_file()
            else:
                # Private stages need not materialize unchanged leaf files.
                # Use exactly the sealed publication set, never arbitrary paths.
                relative = Path(target)
                valid = not relative.is_absolute() and ".." not in relative.parts and (
                    "wiki/" + relative.as_posix() in registered)
            if not valid:
                broken.append({"from": parent, "to": target})
                continue
            children.append(target)
        adjacency[parent] = sorted(set(children))
    parents = {}
    for parent, children in adjacency.items():
        for child in children:
            parents.setdefault(child, []).append(parent)
    result = {
        "schema": "wiki.navigation-graph.v1",
        "adjacency": adjacency,
        "parents": parents,
        "broken": broken,
    }
    path = pub / PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    )
    return result
