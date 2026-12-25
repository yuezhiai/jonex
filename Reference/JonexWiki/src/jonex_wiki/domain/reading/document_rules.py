"""Explicit document identity and exact, bounded rule previews.

A preview is a place to read, never a judgement or a substitute for the
background comparison. The registry comes from the pinned, authorized view.
"""
import re
from collections import defaultdict

DOCUMENT_CODE = re.compile(r"(?<![a-z0-9])([a-z]{2,12})[ _-]?(\d{2,9})(?![a-z0-9]|\.\d)", re.I)
_FIELD = re.compile(r"(?<![A-Za-z0-9_-])(?:[A-Z][A-Z0-9_-]{2,31}|\d{3,8})(?![A-Za-z0-9_-])")
_STOP = frozenset("NOT CAN MUST SHOULD SHALL MAY THE AND FOR FROM THIS WHEN WITH ONLY ANY ALL BUT WITHOUT".split())
_RULE = re.compile(r"\b(?:must|shall|may|cannot|should|required|forbidden|optional|permitted)\b"
                   r"|不得|应当|必须|可以|允许|不能|禁止|无需|不应", re.I)
_BREAK = re.compile(r"\r?\n[ \t]*\r?\n")
_INLINE = re.compile(r"(?<![A-Za-z0-9_-])[a-z][a-z0-9_-]{2,30}(?![A-Za-z0-9_-])")
_QUOTED = re.compile(r"""['"\x60‘“]([a-z][a-z0-9_-]{2,30})['"\x60’”]""")
_NUMBER = re.compile(r"^\s*(\d{1,3})[.)]\s+")
PROHIBITION = re.compile(r"\b(?:(?:must|shall|may|should)\s+not|never|cannot|forbidden|prohibited)\b|禁止|不得|不应", re.I)
_TURN = re.compile(r"^[ \t]*[a-zA-Z]:[ \t]+", re.M)


def inline_names(text):
    """Lowercase technical names embedded in a different script."""
    if not re.search(r"[\u3400-\u9fff]", text):
        return set()
    return set(_INLINE.findall(text))


def quoted_names(text):
    return set(_QUOTED.findall(text))


def _contrasting_list(raw, names, requested, fields):
    """A quoted field in adjacent list items may carry opposite requirements.

    Require an additional literal name and an independent shared identifier.
    All qualifying neighbours travel together, regardless of which one
    contains more query words. Never join across a missing item or a heading.
    """
    if len(names) < 2 or not requested:
        return []
    runs, previous = [], None
    left = 0
    for boundary in _breaks(raw):
        part = raw[left:boundary]
        start, end = left + len(part) - len(part.lstrip()), left + len(part.rstrip())
        left = boundary
        number = _NUMBER.match(part)
        if not number or not 20 <= len(part) <= 900 or "|" in part or not _RULE.search(part):
            previous = None
            continue
        quoted = quoted_names(part) & requested
        related = names & set(_INLINE.findall(part)) - quoted
        if len(quoted) != 1 or not related:
            previous = None
            continue
        key = (int(number[1]), quoted, related)
        if previous and previous[0] + 1 == key[0] and previous[1] == quoted and previous[2] & related:
            runs[-1].append((start, end))
        else:
            runs.append([(start, end)])
        previous = key
    possible = []
    for run in runs:
        if not 2 <= len(run) <= 4 or run[-1][1] - run[0][0] > 1800:
            continue
        if (len({bool(PROHIBITION.search(raw[a:b])) for a, b in run}) == 2
                and fields.intersection(_FIELD.findall(raw[run[0][0]:run[-1][1]]))):
            possible.append(run)
    return possible[0] if len(possible) == 1 else []


def registered_codes(names, scope):
    by_code = defaultdict(set)
    if len(scope) <= 4096:
        for sid in scope:
            for code in DOCUMENT_CODE.findall(names.get(sid, "").casefold()):
                by_code[code].add(sid)
    return by_code


def named(text, codes):
    matches = set(DOCUMENT_CODE.findall(text.casefold())).intersection(codes)
    if len(matches) == 1:
        key, = matches
        if len(codes[key]) == 1:
            return key, next(iter(codes[key]))
    return None


def separate_edition(request, quote, source, codes, evidence):
    """Do not route a verified single-version dispute to another named version.

    Both the edit and its actual counter-source must agree. Avoid suppressing
    cross-references, comparative questions and ambiguous registrations.
    """
    if not request or source == request[1]:
        return False
    other = named(quote, codes)
    return bool(other and other[0][0] == request[0][0] and other[1] == source
                and request[0] not in DOCUMENT_CODE.findall(evidence.casefold()))


def outside_named_authority(quote, source, codes, evidence):
    """An explicit assertion about document A needs evidence about A.

    Keep cross-references, multi-document claims, ambiguous labels and
    assertions without a named authority eligible for ordinary comparison.
    """
    mentions = set(DOCUMENT_CODE.findall(quote.casefold())).intersection(codes)
    if len(mentions) != 1:
        return False
    key, = mentions
    if len(codes[key]) != 1 or source in codes[key] or key in DOCUMENT_CODE.findall(evidence.casefold()):
        return False
    identities = [code for code, ids in codes.items() if source in ids]
    return len(identities) == 1 and identities[0][0] == key[0] and codes[identities[0]] == {source}


def rule_keys(question, quote, codes):
    if not codes:
        return None
    target = named(question, codes)
    if not target or target != named(quote, codes):
        return None
    (prefix, number), sid = target
    available = set(_FIELD.findall(quote)) - _STOP
    available -= {prefix.upper(), number, prefix.upper() + number, prefix.upper() + "-" + number,
                  prefix.upper() + "_" + number}
    fields = set(_FIELD.findall(question)) & available
    if 2 <= len(fields) <= 12 and not all(x.isdigit() for x in fields):
        qualifiers = {f for f in available - fields if not f.isdigit()}
        inline = inline_names(quote)
        return sid, fields, qualifiers, inline, inline & set(_INLINE.findall(question))
    return None


def pending_rules(index, keys):
    """Bounded previews. Never pick just one of several equally strong rules."""
    if not keys:
        return []
    sid, fields, qualifiers, inline, requested = keys
    path = f"sources/articles/{sid}.md"
    if path not in index.registered or index.path(path).stat().st_size > 2_000_000:
        return []
    raw = index.raw(sid)
    nearby = _contrasting_list(raw, inline, requested, fields)
    if nearby:
        return [_passage(index, sid, raw, start, end) for start, end in nearby]
    best, spans, signatures = 1, [], set()
    left = 0
    for boundary in _breaks(raw):
        paragraph = raw[left:boundary]
        origin = left
        left = boundary
        if not 20 <= len(paragraph) <= 1024 or "|" in paragraph:
            continue
        if sum(word in paragraph for word in fields) < max(2, best):
            continue
        # Sample dialogue and wire transcripts can include a date or a
        # quoted message containing a modal, but aren't a single instruction.
        if len(_TURN.findall(paragraph)) >= 2:
            continue
        tokens = set(_FIELD.findall(paragraph))
        matched = fields & tokens
        if len(matched) < max(2, best) or not _RULE.search(paragraph) or all(x.isdigit() for x in matched):
            continue
        if len(matched) > best:
            best, spans, signatures = len(matched), [], set()
        if len(spans) < 5:
            start = origin + len(paragraph) - len(paragraph.lstrip())
            spans.append((start, origin + len(paragraph.rstrip()), qualifiers <= tokens))
            signatures.add(frozenset(matched))
    if not spans or len(spans) > 4:
        return []
    if len(spans) > 1:
        if len(signatures) != 1:
            return []
        qualified = [span for span in spans if span[2]]
        if qualifiers and len(qualified) == 1:
            spans = qualified
        elif sum(b-a for a, b, _ in spans) > 1800:
            return []
    return [_passage(index, sid, raw, start, end) for start, end, _ in spans]


def _passage(index, sid, raw, start, end):
    path = f"sources/articles/{sid}.md"
    page = next((p for a, b, p in index.pages[sid] if a <= start < b), None)
    return dict(key=f"{path}#span={start}-{end}", kind="section", source=sid, path=path,
                text=raw[start:end], title=index.names[sid], start=start, end=end,
                page=page, checking=True)


# For an immediate preview require the entire proposition on both sides of
# the modal to match. Changing a condition, actor, or negation elsewhere
# invalidates the match; broader paraphrases go through semantic review.
_PERMISSION = re.compile(r"\b(?:may not|must not|shall not|cannot|may)\b|不得|禁止|不可以|可以", re.I)
_RULE_SENTENCE = re.compile(r"[^。！？.!?；;\n]+[。！？.!?；;]?")
_NEGATED = {"may not", "must not", "shall not", "cannot", "不得", "禁止", "不可以"}


def _permission_frame(text):
    matches = list(_PERMISSION.finditer(text))
    if len(matches) != 1:
        return None
    marker = matches[0]
    def clean(value):
        return " ".join(value.casefold().strip(" 。！？.!?；;\t\n").split())
    actor, action = clean(text[:marker.start()]), clean(text[marker.end():])
    if len(actor) < 2 or len(action) < 4:
        return None
    return actor, action, marker[0].casefold() in _NEGATED


def pending_permission(index, row, question, scope):
    """Find a unique opposite modal in otherwise identical unnumbered prose."""
    frame = _permission_frame(row["quote"])
    if (not frame or len(scope) > 12 or re.search(r"\d", question + row["quote"])
            or not set(row["source_ids"]) <= scope):
        return None
    actor, action, negative = frame
    from jonex_wiki.domain.reading.claims_evidence import terms
    asked = set(terms(question))
    if not (asked.intersection(terms(actor)) and asked.intersection(terms(action))):
        return None
    remaining = 256 * 1024
    match = None
    for sid in sorted(scope):
        path = f"sources/articles/{sid}.md"
        if path not in index.registered:
            continue
        remaining -= index.path(path).stat().st_size
        if remaining < 0:
            return None
        raw = index.raw(sid)
        for sentence in _RULE_SENTENCE.finditer(raw):
            if len(sentence[0]) > 900:
                continue
            if _permission_frame(sentence[0]) == (actor, action, not negative):
                if match:
                    return None
                match = _passage(index, sid, raw, sentence.start(), sentence.end())
    return match


# A named operating condition followed by an action. The value is taken
# from the text itself; similar-looking or translated values require review.
_MODE = re.compile(r"(?:以|采用|使用|按照|按)([\w-]{1,14}?)(?:的)?(?:模式|方式)(?:来|进行)?([\u3400-\u9fff]{2})")
_MODE_ACTION = re.compile(r"(?:模式|方式)(?:来|进行)?([\u3400-\u9fff]{2})")



_CONDITION = re.compile(
    r"\b(?:if|unless|when|provided that|subject to|except|even when|even though)\b"
    r"|如果|假如|只要|除非|仅当|即使|哪怕|即便|纵使|若|当(?=[^前])", re.I)
_CONJUNCTION = re.compile(r"\b(?:and|or|neither|either|except)\b|并且|而且|或者|且|或|以及", re.I)


def complex_condition(statement):
    """Signal that lexical matching cannot settle interacting prerequisites.

    This is only a routing signal. The actual conditions and logical
    relationship are determined from the complete registered statements.
    """
    conditions = list(_CONDITION.finditer(statement))
    return bool(conditions and (len(conditions) > 1 or _CONJUNCTION.search(statement)))

def mode_match(question, statement):
    """Match an explicit mode of the same action. None means insufficient information."""
    edits = list(_MODE.finditer(statement))
    if len(edits) != 1 or re.search(r"无论|不论|不管|任何模式|所有模式|各种方式", statement):
        return None
    setting, operation = edits[0].groups()
    related = [m for m in _MODE_ACTION.finditer(question) if m[1] == operation]
    if len(related) != 1:
        return None
    at = related[0].start()
    if question[:at].rstrip("的").endswith(setting):
        return True
    # A distinct lexical value calls for independent applicability routing;
    # it may still be a synonym or a narrower instance of the same value.
    explicit = [m for m in _MODE.finditer(question) if m[2] == operation]
    if len(explicit) == 1 and not (setting in explicit[0][1] or explicit[0][1] in setting):
        return False
    return None


def pending_phrase_match(question, statement):
    """Require evidence shared outside a matched condition as well as inside it."""
    from .claims_evidence import terms
    matched = mode_match(question, statement)
    if matched is not True:
        return False
    frame = _MODE.search(statement)
    outside = statement[:frame.start()] + statement[frame.end():]
    return len(set(terms(outside)) & set(terms(question))) >= 4


_DEFAULT = re.compile(r"默认|預設|\bdefault\b", re.I)
_BOOLEAN_BRANCH = re.compile(r"\b(?:if|when)\s+[`*]*(true|false)\b", re.I)
_OVERRIDE = re.compile(
    r"(?:显式|明确|手动|主动|特意)(?:地)?(?:关闭|禁用|开启|启用|更改|修改|设置)(?:了)?([^，。；？、的]{2,40})"
    r"|\bexplicitly\s+(?:disabl\w*|enabl\w*|overrid\w*|chang\w*)\s+([^,.;?]{2,48})", re.I)


def default_setting(text):
    return bool(_DEFAULT.search(text))


def explicit_override(question, statement):
    """Limit a default-only claim when the question expressly changes a related setting."""
    if not default_setting(statement):
        return False
    match = _OVERRIDE.search(question)
    if not match or default_setting(question):
        return False
    from .claims_evidence import terms
    subject = match[1] or match[2]
    return bool(set(terms(subject)) & set(terms(statement)))


_OVERLAP_TIME = re.compile(r"\bsimultaneously\b|\bconcurrently\b|at the same time|同时|并发", re.I)
_TRANSFER = re.compile(r"交给|移交|接手|转交|随后|先后|轮流|依次|\b(?:hand(?:ed)? off|handovers?|sequentially|one after another)\b", re.I)
_CONSTRAINED = re.compile(r"provided that|only if|unless|only when|仅当|除非|只要", re.I)


def concurrent_only(statement, passage):
    return (_TRANSFER.search(statement) and not _OVERLAP_TIME.search(statement)
            and _OVERLAP_TIME.search(passage) and _CONSTRAINED.search(passage)
            and not _TRANSFER.search(passage) and not default_setting(passage))


def default_terms(text):
    from .claims_evidence import terms
    return set(terms(text)) - set(terms("true false default if when setting settings mode option "
                                        "use used only can cannot need not may must value enabled disabled"))


def default_branches(raw):
    """Return bounded, contiguous text explaining both values of a boolean setting."""
    for first in _BOOLEAN_BRANCH.finditer(raw):
        candidate = raw[first.start():first.start()+900]
        end = re.search(r"\n[ \t]*\n|\n[ \t]*:(?:param|type)\b", candidate)
        candidate = candidate[:end.start()] if end else candidate
        bounds = list(_BOOLEAN_BRANCH.finditer(candidate))
        if (len(bounds) != 2 or bounds[0][1].lower() == bounds[1][1].lower()
                or not _DEFAULT.search(candidate[:bounds[1].start()]) or not end and len(candidate) == 900):
            continue
        yield first.start(), candidate.rstrip()


def _breaks(raw):
    for match in _BREAK.finditer(raw):
        yield match.end()
    yield len(raw)


def adjacent_case(index, question, evidence):
    """One intact counter-rule and one contrasting instruction for the same field.

    This only proposes a choice to the router. Both offsets and both original
    pieces of evidence must still be verified before excluding a disagreement.
    """
    if not evidence or len(evidence) != 2 or any(e.get("checking") for e in evidence):
        return None
    sections = [e for e in evidence if e["kind"] == "section"]
    corrections = [e for e in evidence if e["kind"] == "correction"]
    if not sections or not corrections or not hasattr(index, "names"):
        return None
    source, edit = sections[0], corrections[0]["text"]
    sid = source["source"]
    registry = registered_codes(index.names, index.names)
    target = named(question, registry)
    if not target or target[1] != sid or named(edit, registry) != target:
        return None
    start, end, anchor = source["start"], source["end"], source["text"]
    raw = index.raw(sid)
    if not 0 <= start < end <= len(raw) or raw[start:end] != anchor or not _RULE.search(anchor):
        return None
    fields = ((set(_FIELD.findall(anchor)) & set(_FIELD.findall(edit))) - _STOP
              - {target[0][0].upper(), target[0][1]})
    fields = {f for f in fields if not f.isdigit()}
    quoted = quoted_names(anchor) & inline_names(edit)
    if not fields and not quoted:
        return None
    left, right = max(0, start-1000), min(len(raw), end+1000)
    boundaries = [left, *(m.end() for m in _BREAK.finditer(raw, left, right)), right]
    p = next((n for n,(a,b) in enumerate(zip(boundaries, boundaries[1:])) if a <= start < b), None)
    if p is None or end > boundaries[p+1]:
        return None
    # Do not treat a window boundary as a paragraph boundary.
    def intact(n):
        return (0 <= n < len(boundaries)-1 and (n > 0 or not left)
                and (n < len(boundaries)-2 or right == len(raw)))

    if not intact(p):
        return None
    a, b = boundaries[p:p+2]
    current = raw[a:b]
    number = _NUMBER.match(current)
    spans = []
    if number:
        for n in (p-1, p+1):
            if intact(n):
                x, y = boundaries[n:n+2]
                peer = _NUMBER.match(raw[x:y])
                if peer and int(peer[1]) - int(number[1]) == n-p:
                    spans.append((x, y))
    else:
        marks = [a, *(m.end() for m in re.compile(r'(?<=[.!?。！？])\s+').finditer(raw, a, b)), b]
        spans.extend(zip(marks, marks[1:]))
    matches = []
    for x,y in spans:
        if x < end and start < y:
            continue
        passage = raw[x:y]
        if not 20 <= len(passage) <= 900 or "|" in passage or not _RULE.search(passage):
            continue
        if bool(PROHIBITION.search(anchor)) == bool(PROHIBITION.search(passage)):
            continue
        if not (fields.intersection(_FIELD.findall(passage)) or quoted & quoted_names(passage)):
            continue
        lo, hi = x+len(passage)-len(passage.lstrip()), x+len(passage.rstrip())
        peer = _passage(index, sid, raw, lo, hi)
        peer["checking"] = False
        matches.append(peer)
    return matches[0] if len(matches) == 1 else None
