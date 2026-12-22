"""One sentence, several items: split before `search_menu` (T-4.5, docs/04 §search_menu).

`search_menu` takes exactly one item per call (rule A). A sentence like "die
23 und einmal Pho Bo" silently loses the 23 there: without a number marker it
is not a number sentence, and the name search only finds Pho Bo. That is why
the order flow splits the sentence beforehand and asks for each part separately.

The split happens at "und", "sowie" and a comma - but only if the result is
safe. When in doubt the sentence stays whole, and `search_menu` answers loudly
with `ambiguous` instead of swallowing an item (CLAUDE.md §2 rule 2):

- Corrections and alternatives ("23, nein 24", "23 oder 24") stay whole:
  one item is meant, not two.
- A part consisting only of hesitation sounds or filler words ("23, äh, 24")
  means self-correction, not enumeration - the sentence stays whole.
- "drei und zwanzig" is one number, not "drei" and "zwanzig".
- Every part must itself open an item and **begin** with it: with a number, a
  quantity ("einmal", "zwei") or "ein/eine". "Schärfe 2" opens none.
  Otherwise it is part of a name or a note -
  "Ente süß und sauer", "Nummer 23, ohne Zwiebeln" - and the sentence stays
  whole (Codex PR #124). If a part begins, after the quantity, with "ohne",
  "mit" or "extra", it is a note on the item before it, not a new one.

This does not separate options ("Nummer 23 mit Erdnusssauce"): "mit" hangs on
the item, the sauce is an option and not a second dish.
"""

import re

from api.domain.menu.numberwords import (
    find_quantity,
    fold,
    parse_cardinal,
)

_SEPARATOR = re.compile(r"\s*,\s*|\s+(?:und|sowie)\s+", re.IGNORECASE)
_WORD = re.compile(r"\d+|[a-z]+")
# After fold() (ä -> ae). Congruent with numberwords._ALTERNATIVE_WORDS.
_CORRECTION_WORDS = frozenset(
    {"oder", "nein", "bzw", "beziehungsweise", "sondern", "lieber", "statt", "anstatt"}
)
_ARTICLES = frozenset({"ein", "eine", "einen", "einem", "einer"})
_DETERMINERS = frozenset({"die", "der", "das", "den"})
_NUMBER_MARKERS = frozenset({"nummer", "nr", "no"})
# After fold(). Congruent with numberwords._QUANTITY_NOUNS.
_QUANTITY_NOUNS = frozenset({"mal", "x", "portion", "portionen", "stueck", "stk", "st"})
_MODIFIERS = frozenset({"ohne", "mit", "extra", "aber"})
_EMPTY_WORDS = frozenset(
    {
        "aeh",
        "aehm",
        "aehh",
        "hm",
        "hmm",
        "ehm",
        "oehm",
        "bitte",
        "dann",
        "noch",
        "auch",
        # Introductory before a new item: "und dazu eine Cola" (Codex PR #124)
        "dazu",
        "ausserdem",
        "zusaetzlich",
    }
)


def split_positions(text: str) -> list[str]:
    """Parts per item, in the spoken order. Not safely separable → [text]."""
    stripped = text.strip()
    if not _separable(stripped):
        return [stripped] if stripped else []
    return [p.strip(" .!?;:") for p in _split(stripped)]


def raw_pieces(text: str) -> list[str]:
    """Only cut at the separators, without checking whether a part opens an
    item. For the cross-check with the menu (search.position_parts): whether
    "die 23 und Pho Bo" are two dishes is not decided by the sentence but by
    whether each piece on its own hits a different dish. The same locks as above:
    correction and hesitation sound ("23, aeh, 24") stay whole, and a piece with
    "mit", "ohne", "extra" in front hangs on the one before it ("die 23, mit
    Reis"), even if it would hit a dish itself (Codex PR #127, P1)."""
    stripped = text.strip()
    if not _separable(stripped):
        return [stripped] if stripped else []
    return [p.strip(" .!?;:") for p in _split(stripped, by_position=False)]


def separator_pieces(text: str) -> int:
    """How many pieces a text has at the separators, without any check. For the
    limit of the spans in search.position_parts: "Fisch und Chips" has two."""
    return len(_SEPARATOR.split(text.strip()))


def _separable(text: str) -> bool:
    words = _WORD.findall(fold(text))
    if not words or _CORRECTION_WORDS.intersection(words):
        return False
    return all(_content(p) for p in _SEPARATOR.split(text))


def _split(text: str, *, by_position: bool = True) -> list[str]:
    """Split at the separator. A part that does not open an item of its own is
    attached to the one before it again: "eine Ente süß und sauer" stays one
    name, the boundary before "die 23" still stands (Codex PR #124).

    Numbers with "und" stay together as well.

    "drei und zwanzig" is 23. After "hundert" an "und" is always part of the
    number ("hundert und eins", "zweihundert und drei"): parse_cardinal does not
    know this form, split it would become 100 and 1 (Codex PR #124). When in
    doubt the sentence stays whole this way and search_menu asks back.
    """
    pieces = _SEPARATOR.split(text)
    separators = _SEPARATOR.findall(text)
    parts = [pieces[0]]
    for sep, piece in zip(separators, pieces[1:], strict=True):
        left = _WORD.findall(fold(parts[-1]))
        right = _WORD.findall(fold(piece))
        number_joined = (
            sep.strip().casefold() == "und"
            and left
            and right
            and (
                # "hundert und eins": only a number attaches, not a new
                # item ("die hundert und eine Cola", Codex PR #124).
                (left[-1].endswith("hundert") and _only_number(piece))
                or parse_cardinal(f"{left[-1]} und {right[0]}") is not None
            )
        )
        attached = not _opens_position(piece) if by_position else _modifies(piece)
        if number_joined or attached:
            parts[-1] += sep + piece
        else:
            parts.append(piece)
    return parts


def _opens_position(part: str) -> bool:
    """Does the part itself open an item? Only if it **begins** with one.

    In front there is a prefix of article ("eine"), quantity ("zweimal", "2 x",
    "zwei Portionen"), number ("23", "Nummer 23") and "die/der/das/den". A number
    further back ("Schärfe 2", "für 2 Personen") opens no item. Directly after
    the whole prefix there must be no note: "2 x ohne Koriander" belongs to the
    item before it (Codex PR #124). If the part consists only of the prefix,
    there must be a number in it ("die 13"), otherwise it is empty.
    """
    words = [w for w in _WORD.findall(fold(part)) if w not in _EMPTY_WORDS]
    prefix = 0
    while prefix < len(words) and _is_prefix_word(words[prefix]):
        prefix += 1
    rest = words[prefix:]
    # Only "die" or "Nummer" in front opens nothing: it needs an article, a
    # quantity or a number ("Nummer weiß ich nicht" is not an item).
    if not any(_opens(w) for w in words[:prefix]):
        return False
    if rest:
        return rest[0] not in _MODIFIERS
    return any(_is_number(w) for w in words)


def _modifies(part: str) -> bool:
    """A note on the item before it: after article and quantity, "mit", "ohne",
    "extra" or "aber" comes first ("mit Reis", "2 x ohne Koriander")."""
    words = [w for w in _WORD.findall(fold(part)) if w not in _EMPTY_WORDS]
    rest = words[next((i for i, w in enumerate(words) if not _is_prefix_word(w)), 0) :]
    return bool(rest) and rest[0] in _MODIFIERS


def _is_prefix_word(word: str) -> bool:
    return (
        word in _DETERMINERS
        or word in _ARTICLES
        or word in _NUMBER_MARKERS
        or word in _QUANTITY_NOUNS
        or _is_number(word)
        or find_quantity(word) is not None
    )


def _opens(word: str) -> bool:
    return word in _ARTICLES or _is_number(word) or find_quantity(word) is not None


def _is_number(word: str) -> bool:
    return word.isdigit() or parse_cardinal(word) is not None


def _content(part: str) -> bool:
    return any(w not in _EMPTY_WORDS for w in _WORD.findall(fold(part)))


def _only_number(part: str) -> bool:
    words = [w for w in _WORD.findall(fold(part)) if w not in _EMPTY_WORDS]
    return len(words) == 1 and _is_number(words[0])
