"""Prepare narrowly scoped policy timing evidence from pinned original passages."""

from contextlib import closing
from dataclasses import dataclass
import json
import re
import sqlite3

from jonex_wiki.adapters.agent_find import MAX_PASSAGE_CHARS, _expressions, read_passages


REQUIRED_POLICY_FACETS = (
    "regular_deadline", "recurring_window", "first_cycle", "material_issuance", "effective_start",
    "missed_window_consequence", "exceptions",
)
_TIME_QUESTION = re.compile(r"时点|何时|什么时候|时间|截止|期限|\b(?:when|deadline|timing|due)\b", re.I)
_MISSED_QUESTION = re.compile(r"错过|逾期|过期|超期|\b(?:miss\w*|late|after the (?:deadline|window))\b", re.I)
_OTHER_SCOPE = re.compile(
    r"另外|另一(?:份|地|个)|顺便|相比|比较|分别|同时查|两份|跨地区|排除|不考虑|不要引用|仅依据|"
    r"\b(?:compare|versus|respectively|another|different jurisdictions|in both)\b", re.I,
)
_ENGLISH_PHRASE = re.compile(r"(?<![A-Za-z])(?:[A-Za-z][A-Za-z-]+[ \t]+){2,6}[A-Za-z][A-Za-z-]+(?![A-Za-z0-9_-])")
_FILENAME = re.compile(r"(?:[\w.-]+)\.(?:pdf|md|docx?|txt|xlsx?)\b", re.I)
_MONTH = (r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|"
          r"Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?")
_DAY = r"(?:[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?\b"
_DATE = rf"(?<!\w){_MONTH}\s+{_DAY}"
_MONTH_YEAR = rf"(?<!\w){_MONTH}\s+\d{{4}}\b"
_WINDOW = re.compile(
    rf"{_DATE}\s*(?:,\s*)?(?:through|to|until|and|[-–—])\s*"
    rf"(?:[^.!?;]{{0,36}}\b(?:closes?|ends?|expires?)\s*(?:on\s*)?)?{_DATE}", re.I,
)
_DEADLINE = re.compile(
    rf"\b(?:by|before|due|deadline|no later than)\b[^.!?;]{{0,55}}{_DATE}", re.I,
)
_APPLICATION_YEAR = re.compile(r"\bfor\s+(?:the\s+)?(?:next|following)\s+(?:(?:plan|calendar|fiscal)\s+)?year\b", re.I)
_CYCLE = re.compile(r"\b(?:plan|calendar|fiscal|following|next|preceding|prior|previous|each|annual)\s+year\b", re.I)
_RECURRING = re.compile(r"\b(?:each|every|recurring|annual|regular|subsequent)\b", re.I)
_WINDOW_SCOPE = re.compile(r"\b(?:window|period|apply|applications?|enroll\w*|elect\w*|chang\w*)\b", re.I)
_FIRST_CYCLE = re.compile(r"\b(?:first[- ]year|initial|first election|initial election|transition\w*)\b", re.I)
_YEAR = re.compile(r"\b\d{4}\b")
_ISSUANCE = re.compile(
    r"\b(?:issu(?:e|ed|es|ing)|distribut\w*|releas\w*|publish\w*|provid\w*|suppl\w*|send|sent|available)\b", re.I,
)
_NEGATED_ISSUANCE = re.compile(
    r"\b(?:not|never|without)\b[^.!?;]{0,28}\b(?:issu\w*|distribut\w*|releas\w*|"
    r"publish\w*|provid\w*|suppl\w*|send|sent|available)\b", re.I,
)
_MATERIALS = re.compile(r"\b(?:materials?|packets?|notices?|forms?|documents?)\b", re.I)
_EFFECTIVE_POINT = re.compile(r"\b(?:first|next|earliest)\b.{0,60}\b(?:period|payment|day|cycle)\b", re.I)
_CHOICE = re.compile(r"\b(?:elect\w*|selected|specified|chosen)\b.{0,30}\b(?:start|effective|date)\b", re.I)
_AFTER = re.compile(r"\b(?:after|following|subsequent to)\b", re.I)
_CLOSURE = re.compile(r"\b(?:window|period|deadline|closing|closed|close[sd]?|expir\w*)\b", re.I)
_CONSEQUENCE = re.compile(
    r"\b(?:irrevocabl\w*|cannot|may not|no longer|not (?:permitted|allowed)|ineligible|forfeit\w*)\b", re.I,
)
_EXCEPT = re.compile(r"\b(?:except|unless|subject to)\b", re.I)
_EXCEPTION_PAIR = re.compile(r"\b(?:or|and)\b", re.I)
_MONTH_YEAR_RE = re.compile(_MONTH_YEAR, re.I)
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z])|[;。！？]\s*")
_MAX_SOURCE_BYTES = 256 * 1024
_MAX_PACKET_BYTES = 12 * 1024
_FINDER_SELECTIONS_PER_READ = 3


@dataclass(frozen=True)
class PolicyTimingPassage:
    first_line: int
    last_line: int
    text: str
    facets: tuple[str, ...]


@dataclass(frozen=True)
class PolicyTimingPacket:
    subject: str
    source_path: str | None
    passages: tuple[PolicyTimingPassage, ...]
    missing: tuple[str, ...]
    source_extent: tuple[int, int] | None = None

    def wire(self):
        return {"subject": self.subject, "source_path": self.source_path,
                "passages": [{"lines": [item.first_line, item.last_line], "original": item.text,
                              "facets": list(item.facets)} for item in self.passages],
                "missing": list(self.missing)}


def policy_timing_subject(question):
    if (len(question) > 400 or not _TIME_QUESTION.search(question) or not _MISSED_QUESTION.search(question)
            or _OTHER_SCOPE.search(question) or _FILENAME.search(question)
            or len(re.findall(r"[?？]", question)) > 2):
        return None
    phrases = tuple(dict.fromkeys(match[0] for match in _ENGLISH_PHRASE.finditer(question)))
    if len(phrases) != 1:
        return None
    phrase, = phrases
    words = phrase.split()
    return phrase if len({word.casefold() for word in words}) == len(words) and len(phrase) <= 80 else None


def _clauses(text):
    return [(raw.strip(), " ".join(raw.split())) for raw in _SENTENCE.split(text) if raw.strip()]


def _first_cycle(text):
    compact = " ".join(text.split())
    return bool(_FIRST_CYCLE.search(compact) and len(set(_YEAR.findall(compact))) == 1 and _WINDOW.search(compact)
                and _WINDOW_SCOPE.search(compact))


def policy_issuance_clause(text, *, require_first_cycle=True):
    """Return the unique literal material-issuance clause in this first-cycle paragraph."""
    if require_first_cycle and not _first_cycle(text):
        return None
    matches = {raw for raw, folded in _clauses(text)
               if _MONTH_YEAR_RE.search(folded) and _MATERIALS.search(folded) and _ISSUANCE.search(folded)
               and not _NEGATED_ISSUANCE.search(folded)}
    return next(iter(matches)) if len(matches) == 1 else None


def relative_policy_deadline(packet):
    """Identify a literal deadline where the application and calendar years can be confused."""
    if "regular_deadline" in packet.missing:
        return None
    candidates = []
    for passage in packet.passages:
        if "regular_deadline" not in passage.facets:
            continue
        for quote, clause in _clauses(passage.text):
            deadline = _DEADLINE.search(clause)
            if not deadline or not _APPLICATION_YEAR.search(clause):
                continue
            date = re.search(_DATE, deadline[0], re.I)
            if date:
                line = passage.first_line + passage.text[:passage.text.index(quote)].count("\n")
                candidates.append(({"path": packet.source_path, "locator": f"line {line}", "quote": quote}, date[0]))
    return candidates[0] if len(candidates) == 1 else None


def policy_passage_facets(text, *, subject):
    """Use exact source wording to identify the qualified conditions in one passage."""
    words = subject.split()
    if not words:
        return frozenset()
    topic_word = words[-1]
    if not re.search(r"\b" + re.escape(topic_word) + r"(?:s|es)?\b", text, re.I):
        return frozenset()
    facets = set()
    if _first_cycle(text):
        facets.add("first_cycle")
    if policy_issuance_clause(text):
        facets.add("material_issuance")
    for _, part in _clauses(text):
        if _DEADLINE.search(part) and _CYCLE.search(part):
            facets.add("regular_deadline")
        if _WINDOW.search(part) and _WINDOW_SCOPE.search(part) and _RECURRING.search(part):
            facets.add("recurring_window")
        if _EFFECTIVE_POINT.search(part) and _AFTER.search(part) and _CHOICE.search(part):
            facets.add("effective_start")
        if _CLOSURE.search(part) and _CONSEQUENCE.search(part):
            facets.add("missed_window_consequence")
            exception = _EXCEPT.search(part)
            if exception and _EXCEPTION_PAIR.search(part, exception.end()):
                facets.add("exceptions")
    return frozenset(facets)


def _passage_candidates(text, subject, start, end):
    section = text[start:end]
    first_line = text.count("\n", 0, start) + 1
    if start and text[start-1] != "\n":
        return []
    blocks = re.split(r"(\n[ \t]*\n)", section)
    candidates, offset = [], 0
    for block in blocks:
        first = first_line + section.count("\n", 0, offset)
        offset += len(block)
        paragraph = block.strip("\n")
        if not paragraph.strip() or any(line.lstrip().startswith(("#", "|", "![", "<", "```"))
                                for line in paragraph.splitlines()):
            continue
        first += len(block) - len(block.lstrip("\n"))
        last = first + paragraph.count("\n")
        if facets := policy_passage_facets(paragraph, subject=subject):
            candidates.append(PolicyTimingPassage(first, last, paragraph,
                              tuple(facet for facet in REQUIRED_POLICY_FACETS if facet in facets)))
    return candidates


def _duration_signatures(passages):
    signatures = {name: set() for name in ("regular_deadline", "recurring_window", "first_cycle", "material_issuance")}
    for passage in passages:
        for facet in signatures.keys() & set(passage.facets):
            if facet == "first_cycle":
                values = set(_YEAR.findall(passage.text))
            elif facet == "material_issuance":
                values = {match[0][:3].casefold() + " " + match[0][-4:]
                          for match in _MONTH_YEAR_RE.finditer(policy_issuance_clause(passage.text) or "")}
            else:
                rule = _DEADLINE if facet == "regular_deadline" else _WINDOW
                values = {tuple((date[0][:3].casefold(), int(re.search(r"\d+", date[0])[0]))
                                for date in re.finditer(_DATE, match[0], re.I))
                          for match in rule.finditer(" ".join(passage.text.split()))}
            signatures[facet].update(values)
    return signatures


def _conflicts(passages):
    signatures = _duration_signatures(passages)
    conflicts = {facet for facet, values in signatures.items() if len(values) > 1}
    for facet in ("effective_start", "missed_window_consequence", "exceptions"):
        clauses = {" ".join(item.text.split()) for item in passages if facet in item.facets}
        if len(clauses) > 1:
            conflicts.add(facet)
    return conflicts


def prepare_policy_timing(view, question):
    """Return a source-based first packet, with missing conditions kept explicit."""
    subject = policy_timing_subject(question)
    if subject is None:
        return None

    def insufficient(reason):
        return PolicyTimingPacket(subject, None, (), (reason, *REQUIRED_POLICY_FACETS))

    try:
        view.verify_manifest_identity()
        view.verified_file_path("catalog.sqlite")
        query, _ = _expressions(subject.split(), match_any=False)
        with closing(view.open_sqlite("catalog.sqlite")) as db:
            units = db.execute("""
                SELECT DISTINCT u.source_id,u.source_revision,u.start_char,u.end_char,s.path
                FROM catalog_search JOIN catalog_search_objects i ON i.id=catalog_search.rowid
                JOIN objects o ON o.ordinal=i.object AND o.kind='unit' JOIN units u ON u.id=o.id
                JOIN objects s ON s.id=u.source_id AND s.kind='source'
                WHERE catalog_search MATCH ? ORDER BY u.source_id,u.start_char,u.end_char
                """, (query,)).fetchall()
        owners = {(source, revision, path) for source, revision, _, _, path in units}
        if len(owners) != 1:
            return insufficient("source_scope_unconfirmed")
        (source, revision, path), = owners
        if not isinstance(path, str) or not path.startswith("sources/articles/"):
            return insufficient("source_scope_unconfirmed")
        registry = json.loads(view.file_reference("sources/registry.json").read_bytes())["sources"]
        if sum(item.get("source_id") == source and bool(item.get("document_id")) for item in registry) != 1:
            return insufficient("source_scope_unconfirmed")
        original = view.file_reference(path)
        if original.sha256 != revision or view._dir.joinpath(path).stat().st_size > _MAX_SOURCE_BYTES:
            return insufficient("source_scope_unconfirmed")
        text = original.read_bytes().decode()
        # Avoid merging scope across chapters of this same document.
        results = []
        for _, _, start, end, _ in dict.fromkeys(units):
            if 0 <= start < end <= len(text):
                limit = end
                if end < len(text) and text[end] != "\n" and text[end-1] != "\n":
                    limit = text.rfind("\n", start, end) + 1
                found = _passage_candidates(text, subject, start, limit) if start < limit else []
                if found:
                    extent = (text.count("\n", 0, start)+1, text.count("\n", 0, limit-1)+1)
                    results.append((tuple(found), extent, limit != end))
        if not results:
            return PolicyTimingPacket(subject, path, (), REQUIRED_POLICY_FACETS)
        if len(results) != 1:
            return PolicyTimingPacket(subject, path, (), ("policy_scope_ambiguous", *REQUIRED_POLICY_FACETS))
        (selection, extent, truncated), = results
        passages = tuple({(item.first_line, item.last_line): item for item in selection}.values())
        covered = {facet for item in passages for facet in item.facets}
        conflicts = _conflicts(passages)
        missing = tuple(facet for facet in REQUIRED_POLICY_FACETS if facet not in covered or facet in conflicts)
        if truncated:
            missing = ("policy_scope_truncated", *missing)
        packet = PolicyTimingPacket(subject, path, passages, missing, extent)
        if (any(item.last_line - item.first_line >= 24 or len(item.text) + 1 > MAX_PASSAGE_CHARS for item in passages)
                or len(json.dumps(packet.wire(), ensure_ascii=False, separators=(",", ":")).encode()) > _MAX_PACKET_BYTES):
            return PolicyTimingPacket(subject, path, (), ("packet_transport_limit", *REQUIRED_POLICY_FACETS), extent)
        for offset in range(0, len(passages), _FINDER_SELECTIONS_PER_READ):
            chunk = passages[offset:offset+_FINDER_SELECTIONS_PER_READ]
            output = read_passages(view._dir, [(path, f"{item.first_line}:{item.last_line}") for item in chunk])
            for hit, item in zip(output["hits"], chunk, strict=True):
                expected = list(enumerate(item.text.split("\n"), item.first_line))
                if hit.get("path") != path or hit.get("lines") != expected:
                    return insufficient("source_ranges_unverified")
        return packet
    except (AttributeError, IndexError, KeyError, OSError, TypeError, ValueError, sqlite3.Error):
        return insufficient("source_ranges_unverified")
