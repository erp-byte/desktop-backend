"""Cosine similarity over article names, for the Demand page.

The same article is typed differently on each screen: "ALMOND 27-30" in Stock
Take, "Almond 27/30" in a BOM, "Almonds 27/30 (Calif.)" on a PO. Exact names
miss those, so every match on the Demand page goes through `score`:

  * both names are normalised: lower case; letters and digits split apart
    ("W320" -> "w 320", "500g" -> "500 g"); punctuation runs -> one space;
    "and"/"of"/"the"/"with" and "&" dropped; units folded ("gm", "gms",
    "grams" -> "g"; "kgs" -> "kg"); a plural "s" dropped from words over three
    letters ("almonds" -> "almond");
  * each becomes a count vector of its character 3-grams plus its whole words;
  * the score is the cosine of the two vectors, 0 to 1.

One rule sits on top of the cosine: THE NUMBERS MUST AGREE. Two long names that
differ only in a pack size or a grade ("... Pistachio 200g" / "... 250g",
"Cashew W320" / "W240") share almost every 3-gram and score above 0.9, which
would hand one article's stock to another. So when the two names do not carry
the same set of numbers, the score is 0. A name with a number never matches one
without, for the same reason.

A match needs THRESHOLD or more. Anything below is "not found", never a guess;
the page shows every match with its score so a wrong one is visible. 0.86 was
set on sample pairs: "Roasted Cashew" / "Roasted Salted Cashew" (different
articles) score 0.850; "Fig Dried" / "Dried Figs" score 0.909.

Pure Python, no package: names are a few thousand at most, and an inverted
index on 3-grams means each name is only scored against names sharing one.
"""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from typing import Iterable

#: The lowest score that counts as the same article.
THRESHOLD = 0.86

_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_LETTER_DIGIT = re.compile(r"(?<=[a-z])(?=\d)|(?<=\d)(?=[a-z])")
_DIGITS = re.compile(r"\d+")
_STOP = frozenset({"and", "of", "the", "with"})
_UNITS = {"gm": "g", "gms": "g", "gram": "g", "grams": "g", "grm": "g", "grms": "g",
          "kgs": "kg", "kilo": "kg", "kilos": "kg", "kilogram": "kg", "kilograms": "kg",
          "ltr": "l", "ltrs": "l", "litre": "l", "litres": "l", "liter": "l", "liters": "l"}


def normalise(name) -> str:
    """The text a name is compared on (see the module docstring)."""
    text = _LETTER_DIGIT.sub(" ", str(name or "").lower())
    words = []
    for w in _NON_ALNUM.sub(" ", text).split():
        if w in _STOP:
            continue
        w = _UNITS.get(w, w)
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        words.append(w)
    return " ".join(words)


def _numbers(norm: str) -> frozenset[str]:
    return frozenset(str(int(d)) for d in _DIGITS.findall(norm))


def _vector(norm: str) -> Counter:
    if not norm:
        return Counter()
    padded = f" {norm} "
    vec = Counter(padded[i:i + 3] for i in range(len(padded) - 2))
    vec.update("w:" + w for w in norm.split())
    return vec


def _cosine(a: Counter, b: Counter) -> float:
    if not a or not b:
        return 0.0
    if len(a) > len(b):
        a, b = b, a
    dot = sum(n * b.get(k, 0) for k, n in a.items())
    if not dot:
        return 0.0
    norm_a = math.sqrt(sum(n * n for n in a.values()))
    norm_b = math.sqrt(sum(n * n for n in b.values()))
    return dot / (norm_a * norm_b)


class _Name:
    __slots__ = ("text", "norm", "nums", "vec")

    def __init__(self, text: str):
        self.text = text
        self.norm = normalise(text)
        self.nums = _numbers(self.norm)
        self.vec = _vector(self.norm)


def _score(a: _Name, b: _Name) -> float:
    if not a.norm or not b.norm:
        return 0.0
    if a.norm == b.norm:
        return 1.0
    if a.nums != b.nums:
        return 0.0
    return round(_cosine(a.vec, b.vec), 4)


def score(a, b) -> float:
    """How alike two article names are, 0 to 1 (0 when their numbers differ)."""
    return _score(_Name(str(a or "")), _Name(str(b or "")))


class NameIndex:
    """A set of names to match against. Blank names are dropped, and names that
    normalise to the same text are kept once (the first spelling given)."""

    def __init__(self, names: Iterable):
        self._names: list[_Name] = []
        seen: set[str] = set()
        for raw in names:
            if raw is None:
                continue
            n = _Name(str(raw))
            if not n.norm or n.norm in seen:
                continue
            seen.add(n.norm)
            self._names.append(n)
        self._by_gram: dict[str, set[int]] = defaultdict(set)
        for i, n in enumerate(self._names):
            for gram in n.vec:
                if not gram.startswith("w:"):
                    self._by_gram[gram].add(i)

    @property
    def names(self) -> list[str]:
        return [n.text for n in self._names]

    def matches(self, query, threshold: float = THRESHOLD) -> list[tuple[str, float]]:
        """Every name scoring `threshold` or more, best first (ties alphabetical)."""
        q = _Name(str(query or ""))
        if not q.norm:
            return []
        candidates: set[int] = set()
        for gram in q.vec:
            candidates |= self._by_gram.get(gram, set())
        out = []
        for i in candidates:
            s = _score(q, self._names[i])
            if s >= threshold:
                out.append((self._names[i].text, s))
        out.sort(key=lambda t: (-t[1], t[0].lower(), t[0]))
        return out

    def best(self, query, threshold: float = THRESHOLD) -> tuple[str, float] | None:
        """The best name scoring `threshold` or more, or None."""
        hits = self.matches(query, threshold)
        return hits[0] if hits else None
