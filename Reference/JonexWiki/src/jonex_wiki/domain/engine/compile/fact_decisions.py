"""Evidence-scoped, version checked decisions. Private data never enters reader metadata."""

from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy

from jonex_wiki.kernel.errors import ConflictError, ValidationError

HOLD = "〔待核对〕"


def digest(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def issue(key, kind, title, evidence, **fields):
    evidence = sorted(
        evidence,
        key=lambda row: (
            str(row.get("document_id")),
            row.get("start", 0),
            str(row.get("coordinate")),
            digest(row),
        ),
    )
    return {
        "id": key,
        "kind": kind,
        "title": title,
        "state": "open",
        "evidence": evidence,
        "digest": digest([key, kind, evidence, fields]),
        **fields,
    }


def remember(records, case):
    reviews = records.setdefault("reviews", {})
    prior = reviews.get(case["id"])
    if prior and prior["digest"] == case["digest"]:
        case["state"] = prior["state"]
    reviews[case["id"]] = case


def record_action(records, case, actor, action, value="", reason=""):
    from datetime import datetime, timezone

    records.setdefault("history", []).append(
        {
            "id": case["id"],
            "actor": actor,
            "action": action,
            "reason": reason,
            "value": value,
            "digest": case.get("digest"),
            "title": case.get("title", ""),
            "document_ids": sorted(
                {e["document_id"] for e in case.get("evidence", []) if e.get("document_id")}
            ),
            "time": datetime.now(timezone.utc).isoformat(),
        }
    )


def _items(value):
    return re.split(r"([、,，;；\n])", value)


def _merge_item(basis, chosen, incoming):
    """An independent new list item must survive replay of a one-item correction."""
    a, b, c = map(_items, (basis, chosen, incoming))
    if not basis or len(a) != len(b) or not chosen or len(c) < 3:
        return None
    changed = [(x, y) for x, y in zip(a[::2], b[::2]) if x != y]
    if len(changed) != 1 or c[::2].count(changed[0][0]) != 1:
        return None
    old, new = changed[0]
    if not old or not new or new in c[::2]:
        return None
    c[2 * c[::2].index(old)] = new
    return "".join(c)


def _title(fact):
    if fact["kind"] == "cell":
        label = (fact.get("row_key") or ["", ""])[1]
        return f"{fact['sheet_name']} · {label} · {fact['coordinate']}"
    return (fact["left"][-28:] + "…" + fact["right"][:28]).strip()


def reconcile_bindings(view, facts, records, locate):
    """Keep an immutable decision basis, separate from the latest source value."""
    if not facts:
        return []
    from .effective_material import _tables

    sources = _tables(view)
    owners = {s["document_id"] for s in sources.values()}
    result = []
    for key, prior in list(facts.items()):
        located = deepcopy(prior)
        located["fact_id"] = key
        key_case = "edit_" + key
        if prior["document_id"] not in owners:
            if records is not None:
                facts.pop(key)
                records.setdefault("reviews", {}).pop(key_case, None)
            continue
        basis = prior.get("basis", prior["original"])
        chosen = prior.get("chosen", prior["value"])
        try:
            changes = locate(view, {key: located})
            shifted = prior.get("conditions", {}) != located.get("conditions", {}) or digest(
                prior.get("dates", [])
            ) != digest(located.get("dates", []))
            if shifted:
                raise ConflictError("适用范围、日期或单位已变化")
        except (ConflictError, ValidationError) as exc:
            if records is None:
                raise
            # Never replay onto an ambiguous or differently scoped target.
            remember(
                records,
                issue(
                    key_case,
                    "location",
                    _title(prior),
                    [prior],
                    fact_id=key,
                    basis=basis,
                    current=chosen,
                    incoming=None,
                    message=str(exc),
                    path=prior["path"],
                ),
            )
            prior["suspended"] = True
            continue
        latest = changes[0]["original"] if changes else chosen
        rule = prior.get("intent") == "rule"
        edited = chosen
        if latest == chosen and not rule:
            if records is not None:
                from .fact_comparison import follow_source

                follow_source(records, prior)
                facts.pop(key)
                records.setdefault("reviews", {}).pop(key_case, None)
                record_action(
                    records, issue(key_case, "edit", _title(prior), [prior]), "system", "converged", chosen
                )
            continue
        if latest not in (basis, chosen):
            merged = _merge_item(basis, chosen, latest) if prior["kind"] == "cell" else None
            if merged is not None:
                edited = merged
            elif records is not None:
                proof = {
                    k: v
                    for k, v in located.items()
                    if k not in ("basis", "chosen", "suspended", "value", "original")
                }
                proof["original"] = latest
                remember(
                    records,
                    issue(
                        key_case,
                        "edit",
                        _title(located),
                        [proof],
                        fact_id=key,
                        basis=basis,
                        current=chosen,
                        incoming=latest,
                        path=prior["path"],
                    ),
                )
        elif records is not None:
            records.setdefault("reviews", {}).pop(key_case, None)
        located.pop("suspended", None)
        located.update(original=latest, value=edited, basis=basis, chosen=chosen)
        if changes and latest != edited:
            result.append(located)
        if records is not None:
            facts[key] = located
    return result


def plain_value(value):
    return not (
        HOLD in value or re.search(r"\]\s*\(|\]\s*\[|<[^>]*>|#wiki-authored-asset/|[\x00-\x08]", value)
    )


def decide(records, command, *, actor):
    """Return patches relative to the active reader snapshot. No writes before validation."""
    key = command.get("id")
    case = records.get("reviews", {}).get(key)
    if case is None and command.get("action") == "follow":
        case = next((item for item in active_cases(records) if item["id"] == key), None)
    if not case or case["digest"] != command.get("digest") or not actor:
        raise ConflictError("依据或决定已经变化，请刷新后重新核对")
    action = command.get("action")
    if not isinstance(action, str) or action not in {
        "source",
        "human",
        "replace",
        "defer",
        "follow",
        "coexist",
        "independent",
        "rule",
    }:
        raise ValidationError("无效的核对操作")
    manual = str(command.get("value") or "").strip()
    reason = str(command.get("reason") or "").strip()
    if (
        not plain_value(manual)
        or len(manual) > 32768
        or len(reason) > 1000
        or (action in ("replace", "rule") and not manual)
    ):
        raise ValidationError("请填写有效内容")
    if action == "defer":
        case["state"] = "deferred"
        record_action(records, case, actor, action, reason=reason)
        return []
    if case["kind"] == "location" and action not in ("source", "follow"):
        raise ConflictError("重新定位前只允许恢复跟随来源或暂缓")
    if case["kind"] == "sources":
        from .fact_comparison import choose_sources

        return choose_sources(records, case, command, actor)
    if action in ("coexist", "independent"):
        raise ValidationError("请在多来源事项中设置适用范围")
    fact = records["facts"][case["fact_id"]]
    if manual and fact["kind"] == "span" and re.fullmatch(r"[-+]?\d+(?:\.\d+)?", fact["value"]):
        from .fact_comparison import _AMOUNT

        amount = _AMOUNT.fullmatch(manual)
        if amount and fact["right"].startswith(amount[2] + amount[3]):
            manual = amount[1]
        elif amount and _AMOUNT.match(fact["value"] + fact["right"]):
            raise ValidationError("单位发生变化，请在正文中一并修改完整数值与单位")
    source = case.get("incoming")
    value = source if action in ("source", "follow") else case["current"] if action == "human" else manual
    patches = []
    if not fact.get("suspended") and value != fact["value"]:
        patches.append({**fact, "original": fact["value"], "value": value})
    if action in ("source", "follow") or (value == source and action != "rule"):
        from .fact_comparison import follow_source

        follow_source(records, fact)
        records["facts"].pop(case["fact_id"])
    else:
        fact.update(
            value=value,
            basis=source,
            chosen=value,
            actor=actor,
            intent="rule" if action == "rule" else "correct",
        )
    record_action(records, case, actor, action, value, reason)
    records.setdefault("reviews", {}).pop(key, None)
    return patches


def active_cases(records):
    linked = {
        r["linked"]
        for group in ("reviews", "source_decisions")
        for c in records.get(group, {}).values()
        for r in c.get("evidence", ())
        if "linked" in r
    }
    for key, fact in records.get("facts", {}).items():
        if key in linked:
            continue
        if "edit_" + key not in records.get("reviews", {}):
            yield issue(
                "edit_" + key,
                "edit",
                _title(fact),
                [fact],
                fact_id=key,
                current=fact["value"],
                incoming=fact["original"],
                basis=fact.get("basis", fact["original"]),
                path=fact["path"],
                actor=fact.get("actor", ""),
                state="active",
            )
    yield from records.get("source_decisions", {}).values()


def review_page(view, *, state="open", offset=0, limit=30, detail=""):
    from jonex_wiki.domain.reading.authored_edits import metadata

    data = metadata(view)
    from jonex_wiki.domain.reading.semantic_review import attach
    semantic_status = attach(view, data)
    if (
        state not in ("open", "deferred", "active", "history", "article")
        or offset < 0
        or not 1 <= limit <= 100
    ):
        raise ValidationError("核对列表分页参数无效")
    groups = {
        "open": [],
        "deferred": [],
        "active": list(active_cases(data)),
        "history": list(reversed(data.get("history", []))),
        "article": [],
    }
    for case in data.get("reviews", {}).values():
        groups[case["state"]].append(case)
    for path, row in data["articles"].items():
        if row.get("orphaned"):
            continue
        for item in row.get("conflicts", []):
            groups["article"].append(
                dict(
                    id=item["id"],
                    path=path,
                    title=path,
                    kind="article",
                    current=item["human"],
                    incoming=item["incoming"],
                    basis=item["base"],
                    evidence=[],
                )
            )
    rows = groups[state]
    if detail:
        rows = [r for r in rows if r["id"] == detail]
    items = []
    names = {}
    if "query/resources.json" in view.list_entries("query/resources.json"):
        resources = json.loads(view.read_bytes("query/resources.json"))
        names = {
            r["document_id"]: r.get("label")
            for r in resources.get("objects", [])
            if r.get("kind") == "document" and r.get("document_id")
        }
    for row in rows[offset : offset + limit]:
        visible = {
            k: v for k, v in row.items() if k not in ("values", "evidence", "fact_id", "document_ids")
        }
        visible["evidence"] = [
            {
                k: v
                for k, v in e.items()
                if k
                in (
                    "id",
                    "document_id",
                    "source_id",
                    "source_path",
                    "table_path",
                    "sheet_name",
                    "coordinate",
                    "original",
                    "left",
                    "right",
                    "row_key",
                    "conditions",
                    "line",
                    "start",
                    "bound",
                    "title",
                    "historical",
                    "manual",
                )
            }
            for e in row.get("evidence", [])
        ]
        for proof in visible["evidence"]:
            proof["source_name"] = names.get(proof["document_id"]) or proof["document_id"]
        items.append(visible)
    return {
        "bundle_sha": view.manifest_hash,
        **({"semantic_review": semantic_status} if semantic_status else {}),
        "items": items,
        "total": len(rows),
        "counts": {k: len(v) for k, v in groups.items()},
    }
