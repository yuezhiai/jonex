"""Flat, immutable article partitions. No article has postings in two groups.

This module also runs in wiki-find's isolated package (stdlib only). The
main catalogue contains sources, never the superseded article postings.
"""
from __future__ import annotations

from contextlib import closing
import json
import sqlite3

# Reserve two of SQLite's default ten attachments for other read adapters.
NAMES = ("authored.sqlite", *(f"authored-{i}.sqlite" for i in range(1, 8)))
TABLES = ("prose_blocks", "block_placements", "dependencies", "collection_predicates")


def members(files):
    names = tuple(n for n in NAMES if n in files)
    if not names or names != NAMES[:len(names)]:
        raise ValueError("INCOMPLETE_ARTICLE_INDEX")
    return names


def base_filter(schema, ordinal):
    if schema != "immutable_articles":
        return ""
    return f" AND {ordinal} NOT IN (SELECT ordinal FROM edited.authored_articles)"


def attach(db, paths, *, relations=True, view=None):
    schemas = []
    for i, path in enumerate(paths):
        schema = "edited" if not i else f"edited{i}"
        uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
        db.execute(f"ATTACH DATABASE ? AS {schema}", (uri,))
        schemas.append(schema)
    if not schemas:
        raise ValueError("MISSING_ARTICLE_INDEX")
    if __package__ and len(paths) == 1:
        from .article_transaction import base_index
        original = base_index(paths[0].parent, view=view)
        if original:
            db.execute("ATTACH DATABASE ? AS immutable_articles",
                       (original.resolve().as_uri() + "?mode=ro&immutable=1",))
            schemas.append("immutable_articles")
    union = " UNION ALL ".join(f"SELECT * FROM {s}.authored_articles WHERE 1"
                               + base_filter(s, "ordinal") for s in schemas)
    db.execute("CREATE TEMP VIEW authored_articles AS " + union)
    if len(schemas) > 1 and relations:
        # SQLite cannot push MATCH through aggregate queries over UNION
        # ALL. For the read-only SQL adapter expose the stable article id
        # and look up each expression in the actual FTS indexes once.
        # Ranked discovery queries the concrete tables directly.
        # As in the contentless FTS tables, unranked columns are NULL.
        union = ("SELECT ordinal AS rowid,NULL AS title,NULL AS body,"
                 "ordinal AS authored_search,NULL AS rank FROM temp.authored_articles")
        db.execute("CREATE TEMP VIEW authored_search AS " + union)
        from functools import lru_cache

        @lru_cache(maxsize=2)
        def matching(expression):
            sql = " UNION ALL ".join(
                f"SELECT rowid FROM {s}.authored_search WHERE authored_search MATCH ?"
                + base_filter(s, "rowid") for s in schemas)
            return frozenset(r[0] for r in db.execute(sql, (expression,) * len(schemas)))

        db.create_function("match", 2, lambda query, ordinal: ordinal in matching(query), deterministic=True)
    if relations:
        sharing = "immutable_articles" in schemas and db.execute(
            "SELECT 1 FROM edited.sqlite_master WHERE type='table' AND name='tx_shared'").fetchone()
        for name in TABLES:
            where = " WHERE consumer_kind='authored'" if name == "dependencies" else ""
            union = " UNION ALL ".join(f"SELECT * FROM {s}.{name}{where}" for s in schemas
                                       if s != "immutable_articles")
            if "immutable_articles" in schemas:
                masked = " NOT IN (SELECT path FROM edited.authored_articles)"
                article = "article LIKE 'articles/authored/%' AND article" + masked
                # Mirror the exact partition rule used by editor_reserve._strip.
                condition = {
                    "dependencies": "consumer_kind='authored' AND consumer" + masked,
                    "block_placements": article,
                    "collection_predicates": article,
                    "prose_blocks": ("id IN (SELECT block FROM immutable_articles.block_placements "
                                     "WHERE " + article + ")"),
                }[name]
                union += f" UNION ALL SELECT * FROM immutable_articles.{name} WHERE {condition}"
                if sharing and name in ("dependencies", "block_placements"):
                    # Disjoint with both the untouched base and the local
                    # source/table links. Decision edges always come from the delta.
                    shared = ("consumer_kind='authored' AND input_kind IN ('record','material') AND consumer"
                              if name == "dependencies" else "kind='fact' AND article")
                    union += (f" UNION ALL SELECT * FROM immutable_articles.{name} WHERE {shared}"
                              " IN (SELECT article FROM edited.tx_shared)")
            db.execute(f"CREATE TEMP VIEW {name} AS SELECT * FROM main.{name} UNION ALL " + union)
    return schemas


def build(source, seed, work):
    """Choose stable groups once per automatic generation. Balance by token bytes."""
    with closing(sqlite3.connect(seed)) as db:
        sizes = db.execute("SELECT path,length(cast(body AS blob)) FROM tokens ORDER BY 2 DESC,path").fetchall()
        if not sizes:
            raise ValueError("MISSING_ARTICLE_INDEX")
        bins = [0] * min(len(sizes), len(NAMES))
        groups = {}
        for path, size in sizes:
            group = min(range(len(bins)), key=bins.__getitem__)
            groups[path] = group
            bins[group] += max(1, size)
    with closing(sqlite3.connect(source)) as db:
        schema = [db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                             (name,)).fetchone()[0] for name in (*TABLES, "authored_articles")]
    for group in range(len(bins)):
        with closing(sqlite3.connect(work / NAMES[group], uri=True)) as db, db:
            db.execute("ATTACH DATABASE ? AS seed", (seed.absolute().as_uri()+"?mode=ro&immutable=1",))
            for statement in schema:
                db.execute(statement)
            db.execute("CREATE TEMP TABLE chosen(path TEXT PRIMARY KEY) WITHOUT ROWID")
            db.executemany("INSERT INTO chosen VALUES(?)", [(p,) for p, g in groups.items() if g == group])
            for table, key in (("authored_articles", "path"), ("dependencies", "consumer"),
                               ("block_placements", "article"), ("collection_predicates", "article")):
                db.execute(f"INSERT INTO main.{table} SELECT * FROM seed.{table} WHERE {key} IN chosen")
            db.execute("INSERT INTO main.prose_blocks SELECT * FROM seed.prose_blocks "
                       "WHERE id IN (SELECT block FROM main.block_placements)")
            db.execute("CREATE INDEX dependency_input ON dependencies(input_kind,input_id)")
            db.execute("CREATE INDEX placement_material ON block_placements(kind,material)")
            db.execute("CREATE VIRTUAL TABLE authored_search USING "
                       "fts5(title,body,content='',tokenize='unicode61 remove_diacritics 2')")
            db.execute("INSERT INTO main.authored_search(rowid,title,body) "
                       "SELECT a.ordinal,t.title,t.body FROM main.authored_articles a "
                       "JOIN seed.tokens t ON t.path=a.path ORDER BY a.ordinal")
            if db.execute("SELECT count(*) FROM authored_articles").fetchone()[0] != sum(
                    g == group for g in groups.values()):
                raise ValueError("INCOMPLETE_ARTICLE_INDEX")
    return groups


def targets(path, body):
    from jonex_wiki.domain.reading.article_links import authored_link_targets
    return sorted(set(authored_link_targets(path, body)))


def projection(view, groups):
    return {p: targets(p, view.read_text(p)) for p in groups}


def affected(links, changes):
    keys = {item.get("table_path", item.get("source_path")) for item in changes}
    return {path for path, values in links.items() if not keys.isdisjoint(values)}


def projection_for(view):
    """The immutable source index owns the initial paths. Later revisions
    include the current resolved destinations for security and propagation.
    """
    from . import editor_layer
    import hashlib
    if editor_layer.MARKER in view._manifest_raw["files"]:
        return json.loads(view.read_bytes(editor_layer.MARKER)).get("article_targets")
    root = editor_layer.location(view)
    if not (root / "layer.json").is_file() or root.is_symlink() or root.parent.is_symlink():
        return None
    data = (root / "layer.json").read_bytes()
    if hashlib.sha256(data).hexdigest() != (root / "layer.sha256").read_text():
        return None
    seal = json.loads(data)
    from .editor_reserve import _identity
    if seal.get("identity") != _identity(view):
        return None
    return seal.get("article_targets")
