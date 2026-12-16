"""Recover exact local section links from a sealed source, including old short keys."""

from dataclasses import dataclass
import re

from jonex_wiki.domain.engine.compile.source_prep.reading_materials import _heading_scan


_LABEL = r"[a-z]\.\d+(?:\.\d+)*[a-z]?"
_BOUNDARY = r"(?!\w|\.\d|[ \t]*\([a-z0-9]{1,5}\))"
_KIND = r"(?P<kind>section|item)[ \t]+"
_MENTION = re.compile(_KIND + r"(?P<label>" + _LABEL + ")" + _BOUNDARY, re.IGNORECASE)
_STORED_PREFIX = re.compile(_KIND + r"[a-z]", re.IGNORECASE)
_HEADING = re.compile(r"(?:" + _KIND + r")?(?P<label>" + _LABEL + ")" + _BOUNDARY, re.IGNORECASE)
_FOLLOWING_SCOPE = re.compile(r"[ \t]*(?:,[ \t]*)?(?:of|in|under)[ \t]+", re.IGNORECASE)
_LOCAL_SCOPE = re.compile(r"(?:this|the (?:present|current))[ \t]+(?:source|document|text|section)\b", re.IGNORECASE)
_NEGATED = re.compile(r"\b(?:not|never|without|except)\s+(?:see\s+|refer\s+to\s+|under\s+)?$", re.IGNORECASE)
_COMPILED_KIND = r"(?P<kind>section|item|note|chapter|article|appendix|annex)[ \t]+"
_COMPILED_LABEL = r"(?P<label>(?:[a-z]\.)?\d+(?:\.\d+)*[a-z]?|[a-z])(?!\w|\.\d)"
_COMPILED_LITERAL = re.compile(_COMPILED_KIND + _COMPILED_LABEL, re.IGNORECASE)
_COMPILED_PREFIX = re.compile(_COMPILED_KIND + r"[a-z]", re.IGNORECASE)
_NAMED_AUTHORITY = re.compile(
    r"^(?:[ \t]*\([a-zA-Z0-9]{1,8}\))*[ \t]+"
    r"(?i:(?:of|under|pursuant to)[ \t]+(?:the[ \t]+)?)"
    r"(?P<name>(?:[A-Z][A-Za-z-]*[ \t]+){1,7}(?:Act|Code|Statute|Regulations))\b"
)
_OTHER_INDENTURE = re.compile(
    r"^(?:[ \t]*\([a-z0-9]{1,8}\))*[ \t]+(?:of|under|pursuant to)[ \t]+"
    r"(?:a[ \t]+|the[ \t]+)?(?:another|separate|prior|previous)[ \t]+indenture\b", re.IGNORECASE,
)
_HEREOF = re.compile(r"^[ \t]+hereof\b", re.IGNORECASE)


@dataclass(frozen=True)
class SectionReference:
    origin_start: int
    origin_end: int
    target_start: int
    target_end: int


def exact_resolved_heading_range(original, reference, origin_end, target_start, target_end):
    """Narrow a verified chapter-page reference to its unique original heading."""
    from .chapter_pages import _reference_keys, _references

    mention = reference["mention"]
    end = reference["source_start"] + len(mention)
    suffix = original[end:origin_end]
    if re.match(r"\.[a-zA-Z0-9]", suffix):
        return None
    scope = _FOLLOWING_SCOPE.match(suffix)
    if scope and not _LOCAL_SCOPE.match(suffix, scope.end()):
        return None
    keys = [key for start, literal, key in _references(mention)
            if start == 0 and literal == mention]
    if len(keys) != 1:
        return None
    headings = [heading for heading in _heading_scan(original)
                if keys[0] in _reference_keys(heading["title"])]
    if len(headings) != 1:
        return None
    heading, = headings
    if target_start <= heading["start"] < heading["end"] <= target_end:
        return heading["start"], heading["end"]
    return None


def resolve_dotted_section_reference(
    original: str, *, origin_start: int, origin_end: int, mention: str, source_start: int, source_end: int,
) -> SectionReference | None:
    """Find a single same-source heading for an exact literal pointer.

    The caller passes only the registered same-revision original, and bounds
    from the unit that contains the reference. A successful result locates
    text for review and carries no conclusion about the rule it mentions.
    """
    if not (type(origin_start) is int and type(origin_end) is int
            and type(source_start) is int and type(source_end) is int
            and 0 <= source_start <= origin_start < origin_end <= source_end <= len(original)
            and isinstance(mention, str) and original[origin_start:origin_end] == mention):
        return None
    if origin_start and (original[origin_start - 1].isalnum() or original[origin_start - 1] == "_"):
        return None
    literal = _MENTION.match(original, origin_start, source_end)
    if literal is None or (mention != literal[0] and not _STORED_PREFIX.fullmatch(mention)):
        return None
    left = original[max(source_start, origin_start - 48):origin_start]
    if _NEGATED.search(left):
        return None
    scope = _FOLLOWING_SCOPE.match(original, literal.end(), source_end)
    if scope and not _LOCAL_SCOPE.match(original, scope.end(), source_end):
        return None
    label, kind = literal["label"].casefold(), literal["kind"].casefold()
    headings = [heading for heading in _heading_scan(original)
                if (number := _HEADING.match(heading["title"])) and number["label"].casefold() == label
                and (not number["kind"] or number["kind"].casefold() == kind)]
    if len(headings) != 1:
        return None
    target, = headings
    if target["start"] <= origin_start < target["end"]:
        return None
    return SectionReference(origin_start, literal.end(), target["start"], target["end"])


def classify_compiled_reference(original, *, origin_start, mention, source_start, source_end, headings):
    """Classify only exact source declarations, named authorities and strict local pointers."""
    if (type(origin_start) is not int or not isinstance(mention, str) or not mention
            or not source_start <= origin_start < origin_start + len(mention) <= source_end
            or original[origin_start:origin_start + len(mention)] != mention
            or (origin_start and (original[origin_start - 1].isalnum() or original[origin_start - 1] == "_"))):
        return "unresolved", None
    literal = _COMPILED_LITERAL.match(original, origin_start, source_end)
    if literal is None or (mention != literal[0] and not (
            _COMPILED_PREFIX.fullmatch(mention) and literal[0].startswith(mention + "."))):
        return "unresolved", None
    start = original.rfind("\n", 0, origin_start) + 1
    forward = original.find("\n", literal.end())
    end = len(original) if forward < 0 else forward
    if start < source_start or end > source_end:
        return "unresolved", None
    before, after = original[start:origin_start], original[literal.end():end]
    is_heading = any(h["start"] == start and h["title"].startswith(literal[0]) for h in headings)
    is_label_only = not before.strip() and after.strip() in {"", ".", ":", "："}
    if is_heading or is_label_only:
        return "declaration", None
    if authority := _NAMED_AUTHORITY.match(after):
        if not any(authority["name"].casefold() in heading["title"].casefold() for heading in headings):
            return "external_source_unverified", None
    if _OTHER_INDENTURE.match(after):
        return "external_source_unverified", None
    if not _HEREOF.match(after) or _NEGATED.search(before):
        return "unresolved", None
    key = (literal["kind"].casefold(), literal["label"].casefold())
    candidates = [heading for heading in headings
                  if (label := _COMPILED_LITERAL.match(heading["title"]))
                  and (label["kind"].casefold(), label["label"].casefold()) == key]
    if len(candidates) != 1:
        return "unresolved", None
    target, = candidates
    if (not source_start <= target["start"] < target["end"] <= source_end
            or target["start"] <= origin_start < target["end"]):
        return "unresolved", None
    return "local_hereof", SectionReference(origin_start, literal.end(), target["start"], target["end"])
