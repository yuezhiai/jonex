"""Bounded independent second opinions on exact, version-bound evidence."""
import json

from jonex_wiki.domain.engine.compile.fact_decisions import digest
from jonex_wiki.infra.gateway import parse_json_content


def rows_of(job):
    return {a["row"] for a in job["pair"] if "row" in a}


def add_jobs(jobs, pairs):
    known = {digest(job["pair"]) for job in jobs}
    for pair in pairs:
        key = digest(pair)
        if key not in known:
            jobs.append(dict(pair=pair, attempts=0, state="queued"))
            known.add(key)


def carry(rows, previous, status, documents):
    """Rebind only unchanged occurrences. Never reuse a vote on modified material."""
    by_id = {r["id"]:r for r in rows}
    remap = {old["id"]:row["id"] for row in rows if (old := previous.get(
        (row["path"], row["line"], row["quote"], tuple(row.get("source_ids", ())))))}
    jobs = status.get("followups", [])
    inherited = {digest(j["pair"]):j for r in previous.values() for j in r.get("review_followups", ())}
    # A worker may already have resolved tasks inherited by this revision.
    if "followups" not in status:
        jobs = list(inherited.values())
    for job in jobs:
        if any(a.get("source") in documents or "row" in a and a["row"] not in remap for a in job["pair"]):
            continue
        pair = [dict(a, row=remap[a["row"]]) if "row" in a else a for a in job["pair"]]
        owner = by_id[pair[0]["row"]]
        owner.setdefault("review_followups", []).append(dict(job, pair=pair))


async def second_opinion(view, rows, pair, complete, cases):
    from jonex_wiki.domain.reading.semantic_search import _PAIR_CHECK, _assertion_end, _source_context
    cache = {}
    case = next(cases(view, rows, [pair], cache), None)
    if case is None:
        return "invalid_anchor"
    evidence = []
    for e in case["evidence"]:
        body = e["text"] if e["manual"] else cache[e["source_path"]]
        start = e["span"][0] if e["manual"] else e["start"]
        end = start + len(e["original"])
        stop = _assertion_end(body) if e["manual"] else len(body)
        context = (dict(before=body[max(0,start-360):start], after=body[end:min(stop,end+360)])
                   if e["manual"] else _source_context(body, start, end))
        evidence.append(dict(statement=e["original"], **context))
    data = dict(evidence={"0":evidence}, response_template={"checks":{"0":""}})
    response = await complete(_PAIR_CHECK, json.dumps(data, ensure_ascii=False), 300)
    result = parse_json_content(response["content"])
    votes = result.get("checks") if isinstance(result, dict) else None
    if not isinstance(votes, dict) or set(votes) != {"0"} or votes["0"] not in (
            "compatible", "incompatible", "uncertain"):
        raise ValueError("INVALID_REVIEW_CHECKS")
    return votes["0"]
