"""Verify the full two-original scope for a short latest-value query."""

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re

from jonex_wiki.domain.reading.article_links import authored_link_targets
from jonex_wiki.domain.reading.direct_file_evidence import _CLAUSE, _period_paragraph, source_period_quantities


_ANSWER_NUMBER = re.compile(r"[0-9][0-9,]*(?:\.[0-9]+)?")
_UNAUDITED = re.compile(
    r"未(?:经(?:过)?|接受|完成|通过)?(?:外部|第三方|独立)?审计|"
    r"\b(?:unaudited|not\s+(?:been\s+)?(?:(?:externally|independently)\s+)?audited)\b", re.IGNORECASE,
)
_AUDITED = re.compile(
    r"(?:已|经(?:过)?|接受|通过)(?:外部|第三方|独立)?审计|"
    r"\b(?:was|were|is|are|been|externally|independently)\s+audited\b", re.IGNORECASE,
)
_TOTAL_SCOPE = re.compile(
    r"全(?:实验室|站点|机构|公司|工厂|区域|门店)|总体|整体|"
    r"\b(?:whole|entire|overall)\s+(?:site|facility|lab(?:oratory)?|organization|company|total)\b", re.IGNORECASE,
)
_PARTIAL_SCOPE = re.compile(
    r"(?:仅|只)(?:覆盖|统计|包含)[^。；\n]{0,20}(?:区|部门|单元)|"
    r"\b(?:one|a single|only one)\s+(?:[\w-]+\s+){0,2}(?:region|area|district|department|branch)\b|"
    r"\b(?:region|area|district|department|branch)\s+only\b", re.IGNORECASE,
)
_SUBDIVISION = re.compile(
    r"分区|分地区|各区|两区|两个区域|单区|某区|[东西南北]区|区域(?:明细|数据|用量|用电|拆分)|"
    r"\b(?:regions?|areas?|districts?|departments?|branches|breakdown)\b", re.IGNORECASE,
)
_MISSING_SUBDIVISION_DATA = re.compile(
    r"(?:草稿|报告|来源|文件|材料|原件)(?:没有|未|不)(?:提供|披露|列出|给出)"
    r"(?:[^,，。！？;；]{1,48}的)?分区(?:数据|估算|明细)",
)


def _whole_value_scope(text, year):
    clauses = [clause for clause in _CLAUSE.split(text) if source_period_quantities(clause, year)]
    return (len(clauses) == 1 and bool(_TOTAL_SCOPE.search(clauses[0]))
            and not _SUBDIVISION.search(clauses[0]) and not _PARTIAL_SCOPE.search(clauses[0]))


def _audit_status(text):
    negative = bool(_UNAUDITED.search(text))
    affirmative = bool(_AUDITED.search(_UNAUDITED.sub("", text)))
    return "unaudited" if negative and not affirmative else "audited" if affirmative and not negative else None


def _without_reported_missing_breakdown(answer, original):
    """Separate an exact, source-stated absence from the scope of the numeric claim."""
    for clause in _CLAUSE.split(original):
        qualifier = clause.strip()
        if _MISSING_SUBDIVISION_DATA.fullmatch(qualifier):
            answer = re.sub(r"[,，]\s*(?:且\s*)?" + re.escape(qualifier) + r"(?=[。.!?！？]|$)", "", answer)
    return answer


@dataclass(frozen=True)
class SourceRecency:
    year: str
    unit: str
    amount: str
    audit_status: str
    originals: tuple[dict, dict]

    @property
    def latest(self):
        return self.originals[-1]

    def wire(self):
        return {"year": self.year, "unit": self.unit, "oldest_to_newest": self.originals,
                "latest_uploaded_value_candidate": self.amount, "latest_source_path": self.latest["path"]}

    def accepts(self, answer, evidence):
        """Keep the original year and value with their verified newest statement."""
        if (len(evidence) != 1 or evidence[0]["path"] != self.latest["path"]
                or evidence[0]["quote"] != self.latest["exact_original"]
                or not _whole_value_scope(
                    _without_reported_missing_breakdown(answer, self.latest["exact_original"]), self.year,
                )
                or _audit_status(answer) != self.audit_status):
            return False
        numbers = {number.rstrip(",").replace(",", "") for number in _ANSWER_NUMBER.findall(answer)}
        wanted = self.amount.replace(",", "")
        if not {self.year, wanted} <= numbers or not numbers <= {self.year, wanted}:
            return False
        amount = re.escape(self.amount) + "|" + re.escape(wanted)
        return bool(re.search(r"(?<![\d.,])(?:" + amount + r")\s*" + re.escape(self.unit) + r"(?![A-Za-z])", answer))


def _authored_scope(ledger, originals):
    """A manifest-bound article dependency is necessary but not sufficient."""
    from jonex_wiki.domain.engine.compile.authoring_evidence import prepare_authoring_evidence

    access = ledger.access
    records = json.loads(access.read_text("compile_agent.json", max_bytes=128 * 1024))["authoring_dependencies"]
    if not isinstance(records, dict) or len(records) > 24:
        return False
    paths = set(originals)
    possible = []
    for batch in records.values():
        for article, detail in batch.get("articles", {}).items():
            if (not article.startswith("articles/authored/") or not article.endswith(".md")
                    or detail.get("article_files") != [article] or batch.get("article_files") != [article]):
                continue
            dependencies = detail.get("file_dependencies", {})
            if {path for path in dependencies if path.startswith("sources/articles/")} == paths:
                possible.append((article, detail))
    if len(possible) != 1:
        return False
    article, detail = possible[0]
    dependencies, subjects = detail["file_dependencies"], detail["subjects"]
    digests = {f"sources/digests/{Path(path).stem}.json" for path in paths}
    if (len(dependencies) > 32 or "catalog.sqlite" in dependencies or len(subjects) != 2
            or len(set(subjects)) != 2 or not digests <= dependencies.keys()
            or any(not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                   or access.files.get(path) != digest for path, digest in dependencies.items())):
        return False
    authored = access.read_text(article, max_bytes=16 * 1024)
    if set(authored_link_targets(article, authored)) & paths != paths:
        return False

    linked = set()
    for subject in subjects:
        _, _, seed = subject.rpartition(" — ")
        if not seed.startswith("articles/linked/"):
            return False
        seed_text = access.read_text(seed, max_bytes=24 * 1024)
        owners = set(authored_link_targets(seed, seed_text)) & paths
        if len(owners) != 1 or owners & linked:
            return False
        linked.update(owners)
    access.path("catalog.sqlite", max_bytes=8 * 1024 * 1024)
    packet, complete = prepare_authoring_evidence(access.root, subjects)
    if not complete or hashlib.sha256(packet.encode()).hexdigest() != detail["handoff_sha256"]:
        return False
    excerpts = [(part["source_path"], part["excerpt"]) for subject in json.loads(packet) for part in subject["passages"]]
    return len(excerpts) == len(originals) and dict(excerpts) == originals


def prepare_source_recency(ledger, originals, question):
    """Pair the only two complete originals from one proven authored scope."""
    if (not ledger.comparison_year or len(originals) != 2
            or not _TOTAL_SCOPE.search(question) or _SUBDIVISION.search(question)):
        return None
    roster = json.loads(ledger.publication_source_scope())
    sources = roster.get("sources", [])
    if (not roster.get("complete_roster") or len(sources) != 2
            or {source.get("path") for source in sources} != originals.keys()
            or any(type(source.get("upload_seq")) is not int or source["upload_seq"] <= 0 for source in sources)
            or sources[0]["upload_seq"] == sources[1]["upload_seq"]):
        return None
    rows, amounts = [], []
    for source in sorted(sources, key=lambda item: item["upload_seq"]):
        path = source["path"]
        line = _period_paragraph(originals[path], ledger.comparison_year)
        if line is None:
            return None
        number, exact, unit = line
        quantities = source_period_quantities(exact, ledger.comparison_year)
        if len(quantities) != 1:
            return None
        rows.append({"path": path, "line": number, "exact_original": exact, "upload_seq": source["upload_seq"], "unit": unit})
        amounts.append(quantities[0][0])
    if rows[0]["unit"] != rows[1]["unit"]:
        return None
    qualified_status = _audit_status(rows[-1]["exact_original"])
    if qualified_status is None or not _whole_value_scope(rows[-1]["exact_original"], ledger.comparison_year):
        return None
    try:
        if not _authored_scope(ledger, originals):
            return None
    except (OSError, AttributeError, KeyError, TypeError, ValueError):
        return None
    return SourceRecency(ledger.comparison_year, rows[1]["unit"], amounts[-1], qualified_status, (rows[0], rows[1]))
