"""Lossless candidate selection for many literal edits against reader files."""
import hashlib
import json
import re
from zlib import crc32

_STEP = 6
_WINDOWS = re.compile(r".{6}", re.DOTALL)
_BLOCK = _STEP * 8192


# A whole interior ASCII word and every non-ASCII character in a literal
# must exist in any matching file. Bloom collisions only permit extra reads.
_TOKENS = re.compile(r"[a-zA-Z0-9]+|[^\x00-\x7f]")
FILTER_BYTES = 128


def _mask(tokens):
    bits = 0
    for token in tokens:
        bits |= 1 << (crc32(token.encode()) % (FILTER_BYTES * 8))
    return bits


def token_filter(text):
    return _mask(set(_TOKENS.findall(text)))


def _required_tokens(before):
    return _mask({m[0] for m in _TOKENS.finditer(before)
                  if not m[0].isascii() or (m.start() and m.end() < len(before))})


class Aliases:
    def __init__(self, pairs):
        self.pairs = pairs
        self.signature = hashlib.sha256(
            json.dumps(["literal", pairs], ensure_ascii=False, separators=(",", ":")).encode()
        ).digest()
        self.required_masks = {_required_tokens(before) for before, _ in pairs}
        self.postings = {}
        self.short = []
        if len(pairs) < 64:
            return
        for i, (before, _) in enumerate(pairs):
            if len(before) < 2 * _STEP - 1:
                self.short.append(i)
                continue
            # Any full match contains at least one globally aligned block
            # from this run of six consecutive possible starting offsets.
            start = (len(before) - (2 * _STEP - 1)) // 2
            for gram in {before[j:j + _STEP] for j in range(start, start + _STEP)}:
                self.postings.setdefault(gram, []).append(i)

    def __bool__(self):
        return bool(self.pairs)

    def possible(self, tokens):
        return tokens is None or any(tokens & mask == mask for mask in self.required_masks)

    def candidates(self, text):
        if not self.postings:
            return self.pairs
        hits = set(self.short)
        for i in range(0, len(text), _BLOCK):
            for gram in self.postings.keys() & _WINDOWS.findall(text, i, i + _BLOCK):
                hits.update(self.postings[gram])
            if len(hits) * 2 >= len(self.pairs):
                return self.pairs
        return (self.pairs[index] for index in sorted(hits))
