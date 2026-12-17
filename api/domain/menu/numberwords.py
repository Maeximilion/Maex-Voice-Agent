"""German number words and quantities as numbers (docs/11 §menu).

Pure functions: no DB, no HTTP, no configuration. Everything decided here is
decided from the text the speech recognition delivers, nothing else.

Three jobs that differ on the phone:

- `parse_cardinal("dreiundzwanzig")` — the whole text **is** the number
- `find_item_number("Nummer vierzig sieben")` — the number is **inside** the sentence
- `find_quantity("zweimal die Frühlingsrollen")` — how many, not what

The speech recognition delivers the same number in several shapes: as digits
("23"), as one word ("dreiundzwanzig"), written apart ("drei und zwanzig") or
spoken digit by digit ("vierzig sieben"). All four give the same number here.

Card numbers also carry letters: a suffix a to g ("23a", "25g") and, if the
menu has it, a prefix in front ("S12", "SM1"). Which prefixes apply is not
written here; it comes as a `CardFormat` from the numbers on the menu
(CLAUDE.md §2 rule 1, T-4.12). Without a `CardFormat` this module knows no
prefixes.

**No match gives `None`, never a guess** (CLAUDE.md §2 rule 2). Whether that
becomes a follow-up question, a step on the understanding ladder or an abort
is up to the caller, not this module.
"""

import re
from bisect import bisect_left, bisect_right
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cached_property
from itertools import accumulate, pairwise, product

# Upper limit: menu numbers and quantities stay at three digits. Anything above
# is no longer a number word on the phone but a string of digits.
MAX_VALUE = 999

_UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})

UNITS = {
    "null": 0,
    "eins": 1,
    "ein": 1,
    "eine": 1,
    "einen": 1,
    "einem": 1,
    "einer": 1,
    "zwei": 2,
    "zwo": 2,  # common on the phone, to tell zwei and drei apart
    "drei": 3,
    "vier": 4,
    "fuenf": 5,
    "sechs": 6,
    "sieben": 7,
    "acht": 8,
    "neun": 9,
}
TEENS = {
    "zehn": 10,
    "elf": 11,
    "zwoelf": 12,
    "dreizehn": 13,
    "vierzehn": 14,
    "fuenfzehn": 15,
    "sechzehn": 16,
    "siebzehn": 17,
    "achtzehn": 18,
    "neunzehn": 19,
    # Forms the speech recognition regularly emits like this
    "sechszehn": 16,
    "siebenzehn": 17,
}
TENS = {
    "zwanzig": 20,
    "dreissig": 30,
    "vierzig": 40,
    "fuenfzig": 50,
    "sechzig": 60,
    "siebzig": 70,
    "achtzig": 80,
    "neunzig": 90,
    "sechszig": 60,
    "siebenzig": 70,
}
HUNDRED = "hundert"

# Bare articles. "ein Tisch" is not a one, "einmal" is. Without this exception
# `find_item_number` would find a one in almost every sentence.
ARTICLES = frozenset({"ein", "eine", "einen", "einem", "einer"})

# Quantity markers: without one of them there is no quantity, only a number.
_QUANTITY_SUFFIX = re.compile(r"^(.+?)mal$")
_QUANTITY_NOUNS = frozenset({"mal", "x", "portion", "portionen", "stueck", "stk", "st"})
_ITEM_NUMBER_MARKERS = frozenset({"nummer", "nr", "no", "position", "pos"})
# Number words above MAX_VALUE. _scan does not know them, but they are clearly
# meant as a number: "Nummer tausend" is a number that does not exist and must
# not end up in the search as the name "tausend" (Codex PR #117).
_TOO_LARGE = frozenset({"tausend", "million", "millionen", "milliarde", "milliarden"})
# Allowed between marker and number: "die Nummer ist 23", "Nummer die 23".
_MARKER_FILLER = frozenset({"ist", "war", "waere", "die", "der", "das", "den"})

# Punctuation separates two statements: "Nummer 20, eine Portion" is the 20
# with one portion, not the 21 (Codex review PR #105, P1). The hyphen is left
# out on purpose; it connects.
PUNCTUATION = frozenset(".,;:!?")

_TOKEN = re.compile(r"\d+|[a-z]+|[.,;:!?]")


@dataclass(frozen=True)
class _Span:
    """A number found in the sentence, with its position. The position is
    needed to tell whether this number is already taken as a quantity.

    With a card prefix ("S zwölf") the span starts at the prefix: the `lead`
    tokens in front belong to the number, and `prefixes` are the prefixes they
    can mean - one for "S", several for a category word ("Sushi")."""

    start: int
    end: int
    value: int
    lead: int = 0
    prefixes: tuple[str, ...] = ()

    @property
    def digits_at(self) -> int:
        """Where the number itself starts, after a prefix."""
        return self.start + self.lead

    def overlaps(self, other: "_Span") -> bool:
        return self.start < other.end and other.start < self.end


def fold(text: str) -> str:
    """Lower case plus the umlaut replacement spelling. On the phone "fünf"
    sounds like "fuenf"; which spelling the recognition delivers is chance."""
    return text.lower().translate(_UMLAUTS)


# A card number in its parts: prefix, digits, suffix. Which forms are allowed
# is checked by the import (importer.is_card_number); this only splits.
CARD_PARTS = re.compile(r"([a-z]*)(\d+)([a-z]*)")

# Letters as the speech recognition writes them out when the guest spells:
# "Es zwölf" is S12, "Es Em eins" is SM1. German alphabet, not menu data:
# which letter counts as a prefix is decided by the menu alone (`CardFormat`).
_LETTER_NAMES = {
    "a": "a", "be": "b", "ce": "c", "ze": "c", "zeh": "c", "de": "d", "e": "e",
    "ef": "f", "ge": "g", "ha": "h", "i": "i", "jot": "j", "ka": "k", "el": "l",
    "em": "m", "en": "n", "o": "o", "pe": "p", "ku": "q", "er": "r", "es": "s",
    "ess": "s", "te": "t", "u": "u", "vau": "v", "we": "w", "ix": "x",
    "ypsilon": "y", "zett": "z",
}  # fmt: skip
# At most this many tokens form a prefix ("Es Em" -> sm, "S M" -> sm).
_MAX_PREFIX_TOKENS = 3
# A word the speech recognition writes when the guest says a letter in front of
# a number: "S zwölf" arrived as "ist zwölf" from every engine measured (T-10.3,
# docs/20 §11). Not a letter name: the word is as likely just the word ("die
# Nummer ist 23"), so it adds a candidate and never replaces the plain number,
# and the search asks before it takes either (`ItemNumber.heard`).
_HEARD_LETTERS = {"ist": "s"}
# The same behind the number: words the ear wrote for a trailing letter, with
# the letters they stood for ("26d" arrived as "sechsundzwanzig der", "30a" as
# "dreißig ja"; run on the pilot's menu, docs/20 §12). Each of them is a filler
# word in a number sentence, so the rule dropped it and took the plain number.
# They add candidates in the same way, and only for a card number the menu has
# (`CardFormat.lettered`).
_HEARD_SUFFIXES = {
    "ja": "a", "war": "b", "der": "d", "dann": "d", "die": "eg", "aeh": "e",
    "eine": "e", "einen": "e", "ist": "f", "ah": "a",
    # The letter itself behind a pause: "Die 30, A." (#677).
    "a": "a", "b": "b", "c": "c", "d": "d", "e": "e", "f": "f", "g": "g",
}  # fmt: skip
# Of those, the ones that are no filler: behind a number they are its letter,
# never a dish name for the name search ("die 30, ah", #677).
_LETTER_WORDS = frozenset({"ah", "a", "b", "c", "d", "e", "f", "g"})
# Between the number and such a word the ear sets a pause ("siebenundzwanzig,
# die?"). A full stop ends the order: what follows it is an answer ("Die 26. Ja,
# gerne."), not a letter (Codex PR #282).
_PAUSES = frozenset(",;:")


@dataclass(frozen=True)
class CardFormat:
    """What a card number of this menu can carry in front of the number (T-4.12).

    `prefixes`: letters in front of the number that occur on the menu ("s",
    "sm"). `words`: a category word the guest says instead of the prefix
    ("Sushi zwölf"), with every prefix it can mean - only for categories in
    which every number carries a prefix. `lettered`: the card numbers that
    carry a letter behind the number ("25g"), as `canonical_card` writes them.
    Comes from the database (`items.card_format`), never from the code
    (CLAUDE.md §2 rule 1).
    """

    prefixes: frozenset[str] = frozenset()
    # Pairs (word, prefixes) instead of a dict: the value stays hashable and
    # immutable, and NO_PREFIXES shares no mutable state.
    words: tuple[tuple[str, tuple[str, ...]], ...] = ()
    lettered: frozenset[str] = frozenset()

    @classmethod
    def from_items(cls, items: Iterable[tuple[str, str]]) -> "CardFormat":
        """From (number, category) of the active dishes.

        A category word only counts if the category is one word and each of
        its prefixes occurs only in it: the group "Sushi" holds S1 to S53 and
        SM1 to SM6, so "Sushi zwölf" means S12 or SM12, and which of them
        exists is decided by the search against the menu.
        """
        prefixes: set[str] = set()
        lettered: set[str] = set()
        in_category: dict[str, set[str]] = {}
        categories_of: dict[str, set[str]] = {}
        for number, category in items:
            parts = CARD_PARTS.fullmatch(fold(number.strip()))
            if parts is None:
                continue
            prefix = parts.group(1)
            if parts.group(3):
                lettered.add(canonical_card(parts.group()))
            name = fold(category.strip())
            if prefix:
                prefixes.add(prefix)
                categories_of.setdefault(prefix, set()).add(name)
            in_category.setdefault(name, set()).add(prefix)
        words: dict[str, tuple[str, ...]] = {}
        for name, found in in_category.items():
            carried = found - {""}
            # Only categories whose numbers all carry a prefix: the empty
            # candidate would have no tie to the category, and "Sushi zwölf"
            # would find the soups' 12 (Codex PR #155).
            if (
                carried
                and "" not in found
                and name.isalpha()
                and all(categories_of[p] == {name} for p in carried)
            ):
                words[name] = tuple(sorted(found))
        return cls(
            frozenset(prefixes), tuple(sorted(words.items())), frozenset(lettered)
        )

    @cached_property
    def _word_map(self) -> dict[str, tuple[str, ...]]:
        """`words` as a dict, built once per card format."""
        return dict(self.words)

    def prefixes_of(
        self, run: list[str], spelled: bool = True, heard: bool | None = None
    ) -> tuple[str, ...]:
        """The prefixes these tokens can mean directly in front of a number.

        `spelled=False`: letter names ("es", "em") do not count. They are also
        German words - "Dann nehme ich es zwei" is not S2 (review PR #155).

        `heard`: whether a word the ear writes for a letter counts
        (`_HEARD_LETTERS`); without it, like `spelled`. It only adds a candidate
        and its result starts with "", the number without a prefix, so it needs
        no clean sentence start: "Ich nehme ist zwölf" is 12 or S12 as well
        (Codex PR #257). Glued to the digits it is no heard word.
        """
        if not self.prefixes or not run or any(t in PUNCTUATION for t in run):
            return ()
        if len(run) == 1 and run[0] in self._word_map:
            return self._word_map[run[0]]
        if heard is None:
            heard = spelled
        if heard and len(run) == 1 and _HEARD_LETTERS.get(run[0]) in self.prefixes:
            # "ist zwölf" is 12 or S12: both are looked up, and the search asks
            # instead of taking the 12 (rule 2).
            return ("", _HEARD_LETTERS[run[0]])
        spellings = {
            "".join(parts)
            for parts in product(
                *(
                    {t, _LETTER_NAMES[t]} if spelled and t in _LETTER_NAMES else {t}
                    for t in run
                )
            )
        }
        return tuple(sorted(spellings & self.prefixes))


# Short words that are said in front of a number on the phone ("ja 12", "so
# 12", "es zwei") or that the recognition emits as a hesitation. As a prefix
# they would silently become part of the number (code review PR #155). "s" and
# "n" stay allowed: S is the register's Sushi prefix, N an obvious one for
# noodles.
_SPOKEN_PREFIXES = frozenset({"ja", "es", "so", "um", "zu", "da", "du", "er", "ob"})


def reserved_prefix(prefix: str) -> bool:
    """Does numberwords already read these letters as something else - a
    quantity ("2 x 12", "3 st"), a marker ("Nr 5"), a hesitation ("hm") or a
    spoken word ("ja 12")? Then a menu cannot use them as a prefix, or "2 x 12"
    would become x12 (review PR #155)."""
    return (
        prefix in _QUANTITY_NOUNS
        or prefix in _ITEM_NUMBER_MARKERS
        or hesitation(prefix)
        or prefix in _SPOKEN_PREFIXES
    )


NO_PREFIXES = CardFormat()


def _below_hundred(word: str) -> int | None:
    """Ein einzelnes Wort unter hundert, auch zusammengesetzt ("dreiundzwanzig")."""
    if word in TEENS:
        return TEENS[word]
    if word in TENS:
        return TENS[word]
    if word in UNITS:
        return UNITS[word]
    unit, sep, ten = word.partition("und")
    if sep and unit in UNITS and ten in TENS and UNITS[unit] < 10:
        return UNITS[unit] + TENS[ten]
    return None


def _word_value(word: str) -> int | None:
    """Ein Wort als Zahl, inklusive Hunderter ("zweihundertdreiundzwanzig")."""
    if word.isdigit():
        # The length before `int`, which refuses a run of thousands of digits
        # (an alias of the import, a dish name the search normalises).
        digits = word.lstrip("0")
        return int(digits or "0") if len(digits) <= len(str(MAX_VALUE)) else None
    if word == HUNDRED:
        return 100
    before, sep, after = word.partition(HUNDRED)
    if not sep:
        return _below_hundred(word)
    hundreds = 1 if before in ("", "ein") else _below_hundred(before)
    if hundreds is None or not 1 <= hundreds <= 9:
        return None
    # "hundertundfünfzehn" written as one word is 115, as spoken (#677).
    if after.startswith("und"):
        after = after.removeprefix("und")
        if not after:
            return None
    rest = 0 if not after else _below_hundred(after)
    return None if rest is None else hundreds * 100 + rest


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(fold(text))


def _scan(tokens: list[str], start: int) -> _Span | None:
    """The longest number from position `start`.

    Only what also sounds joined on the phone is joined: "vierzig sieben"
    (tens plus units), "drei und zwanzig", "zwei hundert". "zwei drei" stays
    two and three -- turning that into 23 would be a guess. So does "drei
    zwanzig": a unit joins a tens word only across a spoken "und", and
    `sole_item_number` asks about the two (#325).

    Two hard limits: punctuation and an article. Without them "Nummer 20, eine
    Portion" grew into the 21, because the rule for numbers spoken digit by
    digit reached across the comma and across the "eine" of the quantity
    (Codex review PR #105, P1).
    """
    i = start
    total: int | None = None
    joined = False  # an "und" stood between unit and tens
    while i < len(tokens):
        token = tokens[i]
        if token in PUNCTUATION:
            break
        if token == "und" and total is not None and total < 10:
            # "ein und zwanzig": the tens must follow, otherwise it was a normal "und"
            if i + 1 < len(tokens) and _word_value(tokens[i + 1]) in TENS.values():
                joined = True
                i += 1
                continue
            break
        if total is not None and token in ARTICLES:
            break

        value = _word_value(token)
        if value is None:
            break
        if (
            total is not None
            and total % 10 == 0
            and 1 <= value <= 9
            and _counts(tokens, i + 1)
            # Only a number named as a dish ("Nummer 40", "die 40"): "vierzig
            # sieben Portionen" alone stays 47 portions (Codex PR #722).
            and start > 0
            and tokens[start - 1] in _ITEM_NUMBER_MARKERS | _LINK_ARTICLES
        ):
            # "Nummer 40 zwei Portionen": the unit is the quantity, never a
            # part of the number (42) (#677).
            break
        if total is None:
            total = value
        elif value == 100 and total <= 9:
            total *= 100
        elif total % 10 == 0 and total >= 20 and 1 <= value <= 9:
            total += value  # "vierzig sieben"
        elif joined and total < 10 and value % 10 == 0 and 20 <= value <= 90:
            total += value  # "drei und zwanzig", the "und" was skipped
        elif total % 100 == 0 and total >= 100 and value < 100:
            total += value  # "zweihundert dreiundzwanzig"
        else:
            break
        i += 1
    if total is None or total > MAX_VALUE:
        return None
    return _Span(start, i, total)


def _bare_number_at(tokens: list[str], at: int) -> bool:
    """Is the rest of the sentence from `at` one number and filler only?"""
    span = _scan(tokens, at)
    # By index, not a slice: the first word that is no filler ends the loop,
    # and a copy of the rest per call made a sentence of many such numbers
    # quadratic (docs/24).
    return span is not None and all(
        t in PUNCTUATION or t in _SENTENCE_FILLER or t in _LEAD_FILLER or hesitation(t)
        for t in (tokens[k] for k in range(span.end, len(tokens)))
    )


def _counts(tokens: list[str], at: int) -> bool:
    """Does a quantity word stand at `at` ("Portionen", "mal", "x")?"""
    return at < len(tokens) and tokens[at] in _QUANTITY_NOUNS


def _scan_ending_at(tokens: list[str], end: int, floor: int = 0) -> _Span | None:
    """A number that ends directly **before** `end` ("drei Portionen", "zwei mal"),
    starting at `floor` or later."""
    for start in range(max(floor, end - 3), end + 1):
        span = _scan(tokens, start)
        if span is not None and span.end == end + 1:
            return span
    return None


# What may stand in front of a spelled prefix ("Es zwölf"). After any other
# word ("nehme ich es zwei") "es" is a pronoun (review PR #155). Allowed as
# well: the wish at the start of the sentence ("Ich haette gern Es zwoelf") and
# the greeting ("Hallo, Es zwoelf", code review PR #155) - but no verb such as
# "nehme" or "hole": after those, "es" is the object.
_SPELLED_LEAD = frozenset(
    {
        "und", "noch", "die", "der", "das", "den", "nummer", "nr", "no", "bitte",
        "ich", "wir", "haette", "haetten", "moechte", "moechten", "gern", "gerne",
    }
)  # fmt: skip


def _clean_until(tokens: list[str]) -> int:
    """How many tokens from the start are only punctuation, a hesitation, an
    article, a marker or a quantity: a letter name may be a prefix at a
    position up to there (a clean lead), not after it. Read once per sentence:
    asked again at every position, the check made a long sentence quadratic
    (docs/24)."""
    for k, t in enumerate(tokens):
        if not (
            t in PUNCTUATION
            or t in _SPELLED_LEAD
            or t in _LEAD_FILLER
            or hesitation(t)
            or t in _QUANTITY_NOUNS
            or _word_value(t) is not None
            or (
                _QUANTITY_SUFFIX.match(t) is not None
                and _word_value(t[:-3]) is not None
            )
        ):
            return k
    return len(tokens)


def _number_spans(
    tokens: list[str],
    card: CardFormat = NO_PREFIXES,
    prefixed: set[int] | frozenset[int] = frozenset(),
) -> list[_Span]:
    """All numbers said, with their positions.

    A bare article does not count ("ein Tisch"), but a number that **starts**
    with an article does: "die ein und zwanzig" is 21 and used to be 20,
    because the "ein" was dropped before anyone checked whether it opens a
    number (Codex review PR #105, P1).

    A prefix of the menu directly in front ("S zwölf", "Sushi zwölf") belongs
    to the span (`_with_prefix`).
    """
    spans: list[_Span] = []
    clean = _clean_until(tokens)
    i = 0
    while i < len(tokens):
        if tokens[i] in PUNCTUATION:
            i += 1
            continue
        span = _scan(tokens, i)
        if span is None or (tokens[i] in ARTICLES and span.end == i + 1):
            i += 1
            continue
        floor = spans[-1].end if spans else 0
        spans.append(_with_prefix(tokens, span, card, floor, clean, prefixed))
        i = max(span.end, i + 1)
    return spans


def _with_prefix(
    tokens: list[str],
    span: _Span,
    card: CardFormat,
    floor: int,
    clean: int,
    prefixed: set[int] | frozenset[int] = frozenset(),
) -> _Span:
    """The span extended by a card prefix directly in front, longest first.

    Only tokens from `floor` on: what belongs to the previous number is not a
    prefix. Letter names only after a clean sentence start (up to `clean`,
    `_clean_until`) and never glued to the digits: "ES12" is the prefix ES,
    not "Es zwölf" (Codex PR #155).
    """
    for n in range(_MAX_PREFIX_TOKENS, 0, -1):
        start = span.start - n
        if start < floor:
            continue
        apart = span.start - 1 not in prefixed
        spelled = apart and start <= clean
        found = card.prefixes_of(tokens[start : span.start], spelled, heard=apart)
        if found:
            return _Span(start, span.end, span.value, n, found)
    return span


def _quantity_spans(tokens: list[str]) -> list[_Span]:
    """Numbers attached to a quantity marker: "zweimal", "2 x", "drei Portionen".
    Not the tens half of a number the ear may have cut: "drei und äh zwanzig
    Portionen" is no 20 portions (`_second_half`, #328)."""
    spans: list[_Span] = []
    # Where a number named as a dish ends ("Nummer zwei hundert"): a quantity
    # behind it starts there, never inside it (Codex PR #722).
    # Sorted, so the last end before a quantity is a binary search, not a
    # loop over all of them per quantity (docs/24).
    dish_ends = sorted(
        span.end
        for k in range(1, len(tokens))
        if tokens[k - 1] in _ITEM_NUMBER_MARKERS | _LINK_ARTICLES
        and (span := _scan(tokens, k)) is not None
    )
    for i, token in enumerate(tokens):
        suffix = _QUANTITY_SUFFIX.match(token)
        if suffix:
            value = _word_value(suffix.group(1))
            if value is not None:
                spans.append(_Span(i, i + 1, value))
                continue
        if token in _QUANTITY_NOUNS and i > 0:
            before = bisect_right(dish_ends, i - 1)
            floor = dish_ends[before - 1] if before else 0
            span = _scan_ending_at(tokens, i - 1, floor)
            if span is not None:
                spans.append(span)
    return [s for s in spans if not _second_half(tokens, s.start)]


def parse_cardinal(text: str) -> int | None:
    """The whole text as one number, else `None`.

    Unlike `find_item_number`, a standalone "eine" counts here too: whoever
    calls this function has already decided that there is a number at this
    place. Punctuation at the edge does not matter.
    """
    tokens = _tokens(text)
    while tokens and tokens[0] in PUNCTUATION:
        tokens.pop(0)
    while tokens and tokens[-1] in PUNCTUATION:
        tokens.pop()
    if not tokens:
        return None
    span = _scan(tokens, 0)
    if span is None:
        return None
    return span.value if span.end == len(tokens) else None


def find_numbers(text: str) -> list[int]:
    """All numbers said in the sentence, in the order they were said.

    Not counted: bare articles ("ein Tisch", see `ARTICLES`) and quantity
    adverbs ("zweimal"): the first is not a number, the second is a quantity
    and therefore a matter for `find_quantity`.
    """
    return [span.value for span in _number_spans(_tokens(text))]


# How many come together: "zu viert" is four. A closed set (Maxi, 2026-12-11,
# #1183), nothing beyond it: "zu zweit" to "zu zwölft", and for one "eine
# Person", "einer Person" and "allein", which the article rule never reads.
_TOGETHER = {
    "zweit": 2,
    "dritt": 3,
    "viert": 4,
    "fuenft": 5,
    "sechst": 6,
    "siebt": 7,
    "acht": 8,
    "neunt": 9,
    "zehnt": 10,
    "elft": 11,
    "zwoelft": 12,
}
_TOGETHER_SAID = re.compile(rf"\bzu\s+({'|'.join(_TOGETHER)})\b")
_ONE_SAID = re.compile(r"\b(?:einer?\s+person|allein)\b")


def find_together(text: str) -> set[int]:
    """How many people "zu viert" and its siblings say: {4}. Kept apart from
    `find_numbers`, which also reads dish numbers: "zu viert" names no dish."""
    folded = fold(text)
    together = {_TOGETHER[word] for word in _TOGETHER_SAID.findall(folded)}
    return together | ({1} if _ONE_SAID.search(folded) else set())


def find_item_number(text: str, card: CardFormat = NO_PREFIXES) -> int | None:
    """The dish number in the sentence. An explicit "Nummer …" beats everything else.

    A number attached to a quantity marker is not a dish number: "2 x die 23"
    is unambiguous even though two numbers are said (Codex review PR #105,
    P2). If several numbers remain after that, it cannot be decided which one
    was meant -- then `None` instead of the first (CLAUDE.md §2 rule 2).

    A named number that has no card form ("Nummer 23h", "Nummer A12", "Nummer
    tausend") gives `None` as well: it carries no number to work with. Whoever
    needs the spelling to ask about it uses `find_item_number_ref` (Codex PR
    #117, P2).
    """
    ref = find_item_number_ref(text, card)
    # A number with a prefix ("S12") has no bare number to work with: 12 would
    # be a different dish (review PR #155).
    plain = ref is not None and ref.valid and not ref.choices and ref.text[:1].isdigit()
    return ref.value if plain and ref is not None else None


@dataclass(frozen=True)
class ItemNumber:
    """A dish number with everything that comes from the same place in the sentence.

    `text` is the spelling as it can be on the menu: digits keep leading zeros
    ("07"), a directly following letter a to g belongs to it ("23a", also "23
    a"). For a number word it is the number. `marked` means: directly after
    "Nummer"/"Nr." - not anywhere in the sentence. Everything comes from one
    place, otherwise "23a, nein, Nummer 23" mixes the letter of the first
    statement with the number of the second (Codex PR #117, P1).
    """

    value: int
    text: str
    marked: bool
    # False if a suffix is attached that no menu has ("23h", "23ab"): the
    # number then counts as not existing, instead of being silently cut down
    # to 23 (Codex PR #117, P1).
    valid: bool = True
    # Several possible card numbers from one place: "Sushi zwölf" is S12 or
    # SM12. `text` then names all of them ("s12 oder sm12"). Which one exists
    # is decided by the search against the menu (T-4.12).
    choices: tuple[str, ...] = ()
    # Of `choices`, the card numbers that rest on a word the ear may have
    # written for a letter ("ist zwölf" as s12, `_HEARD_LETTERS`; "26 der" as
    # 26d, `_HEARD_SUFFIXES`). The word may as well be the word, and the guest
    # may have said the letter: with anything in here the search takes neither
    # candidate without a question, whichever of them the menu has (Codex PR
    # #257).
    heard: tuple[str, ...] = ()

    @property
    def cards(self) -> tuple[str, ...]:
        """The card numbers to look up."""
        return self.choices or (self.text,)


# Card suffixes: a to f for variants, g for the register's sauces (25G to 60G,
# T-4.12). The register has no combined suffixes ("35AE").
CARD_SUFFIXES = frozenset("abcdefg")
_SUFFIXES = CARD_SUFFIXES
# Letters directly on digits ("23g", "23ab", "2x") can no longer be told apart
# from the case with a space ("23 bitte") in the token stream. So remember per
# token whether the next one follows without a gap - by position, not by the
# digits, otherwise "23a, nein, Nummer 23" borrows the a of the first 23.


def _glued(text: str) -> set[int]:
    """Indizes der Ziffern-Tokens, an denen ohne Lücke Buchstaben hängen."""
    matches = list(_TOKEN.finditer(fold(text)))
    return {
        i
        for i, (m, nxt) in enumerate(pairwise(matches))
        if m.group().isdigit() and nxt.group().isalpha() and m.end() == nxt.start()
    }


def _prefixed(text: str) -> set[int]:
    """Indices of the letter tokens that have digits attached without a gap.

    Counterpart to `_glued`: there the letter follows the digits ("23a"), here
    it comes first ("A12"). If the letter is not a prefix of the menu
    (`CardFormat`), "Nummer A12" is a number that does not exist - and not a
    dish name (Codex PR #117).
    """
    matches = list(_TOKEN.finditer(fold(text)))
    return {
        i
        for i, (m, nxt) in enumerate(pairwise(matches))
        if m.group().isalpha() and nxt.group().isdigit() and m.end() == nxt.start()
    }


# The maximum length of a letter part of a card number. The menu has digits
# with one letter a to g (docs/14); two is already generous. Anything longer is
# a word: "Ente", "Pho", "Beef", "Cafe" are dish names, not card parts (Codex
# PR #117, P2).
_MAX_CARD_LETTERS = 2


def _card_letters(token: str) -> bool:
    """Letters that could belong to a card number.

    Only a to g (docs/14) and at most two of them. Length alone is not enough:
    "so" and "ab" both have two characters, but only one of them can be part
    of a card number. Otherwise "Nummer so 23" would become the non-existent
    number "so23" instead of a follow-up question under rule A (Codex PR #117).
    """
    return (
        token.isalpha()
        and len(token) <= _MAX_CARD_LETTERS
        and all(c in _SUFFIXES for c in token)
    )


# Single letters the recognition emits for swallowed syllables: 'n (einen),
# 's (es, das). Set apart after "Nummer" they are a word, not the prefix of a
# non-existent number (review PR #155); glued to the digits ("Nummer N12")
# they are a prefix (`_glued_card`).
_CLITICS = frozenset({"n", "s"})


def _prefix_letters(token: str) -> bool:
    """Letters set apart that can be a card prefix between "Nummer" and the
    number. Glued ones ("Nummer ZZ12") are read as a whole by `_glued_card`.

    Any single letter: the import allows every prefix (T-4.12), so "Nummer
    Z 12" is a named number that does not exist - `not_found` instead of a
    follow-up question (Codex PR #155, P2). Two letters only from a to g
    (`_card_letters`): "Nummer so 23" stays a word next to the number and
    therefore a follow-up question (Codex PR #117). A prefix the menu knows has
    already been read by `CardFormat`.
    """
    single = len(token) == 1 and token.isalpha() and token not in _CLITICS
    return single or _card_letters(token)


def _long_suffix(token: str) -> bool:
    """Several letters that together want to be a card suffix ("ab").

    Limited to a to g, the only letters a card number can carry (docs/14).
    That keeps "Nummer 23 mit Reis" the 23 with a word next to it, while
    "Nummer 23 ab" is invalid like "Nummer 23ab" - the recognition sets the
    space, not the guest (Codex PR #117, P2).
    """
    return len(token) == _MAX_CARD_LETTERS and _card_letters(token)


def _ref(
    tokens: list[str],
    span: _Span,
    marked: bool,
    glued: set[int],
    card: CardFormat = NO_PREFIXES,
) -> ItemNumber:
    ref = _plain_ref(tokens, span, marked, glued)
    cards = tuple(prefix + ref.text for prefix in span.prefixes or ("",))
    heard = cards[1:] if span.prefixes[:1] == ("",) else ()
    # "26 der" is 26 or 26d, "S sieben ja" S7 or S7a: behind every candidate,
    # with or without a prefix (Codex PR #282).
    lettered = tuple(
        found
        for number in cards
        for found in _heard_suffixes(tokens, span.end, number, card)
    )
    cards += lettered
    heard += lettered
    if len(cards) == 1:
        return ItemNumber(ref.value, cards[0], marked, ref.valid)
    # What is said is what is looked up: "s12 oder sm12" (review PR #155).
    return ItemNumber(ref.value, " oder ".join(cards), marked, ref.valid, cards, heard)


def _heard_suffixes(
    tokens: list[str], end: int, number: str, card: CardFormat
) -> tuple[str, ...]:
    """The lettered card numbers of the menu that a word behind `number` may
    have been (`_HEARD_SUFFIXES`), else nothing. `number` is a card number
    without a letter behind it, with or without a prefix ("26", "s7").

    The word stands directly behind the number, at most a pause or a
    hesitation in between ("die 26, ähm, der"; "äh" may itself have been the
    e), and only filler or the quantity follows it, as in every pure number
    sentence: "die 26 der noch", "die 26 der zweimal", "Nummer 35 ja genau"
    keep the candidate (Codex PR #282), "Nummer 26 der Ente" does not. Without
    such a card number on the menu the word stays the filler it was, and a
    plain order costs no question.
    """
    at = end
    letters = ""
    while at < len(tokens) and (tokens[at] in _PAUSES or hesitation(tokens[at])):
        letters += _heard_letters(tokens[at])
        at += 1
    word = tokens[at] if at < len(tokens) else ""
    rest = [t for t in tokens[at + 1 :] if t not in PUNCTUATION]
    if not number[-1:].isdigit() or not all(_trails(t) for t in rest):
        return ()
    if not (_word_value(word) is not None and rest[:1] and rest[0] in _QUANTITY_NOUNS):
        # Else "die 26 eine Portion": the word is the quantity, not an e.
        letters += _heard_letters(word)
    return tuple(
        number + letter
        for letter in dict.fromkeys(letters)
        if canonical_card(number + letter) in card.lettered
    )


def _heard_letters(token: str) -> str:
    """The letters a word behind the number may have stood for. Every "äh"
    that sounds like an e counts as "aeh", however it was spelt (#327)."""
    return _HEARD_SUFFIXES.get("aeh" if _E_HESITATION.fullmatch(token) else token, "")


def _trails(token: str) -> bool:
    """May this word stand behind the number of a pure number sentence? Filler,
    a hesitation or a piece of the quantity, as `sole_item_number` reads them."""
    return (
        token in _SENTENCE_FILLER
        or token in _LEAD_FILLER
        or hesitation(token)
        or token in _QUANTITY_NOUNS
        or _word_value(token) is not None
        or _QUANTITY_SUFFIX.match(token) is not None
    )


def _plain_ref(
    tokens: list[str], span: _Span, marked: bool, glued: set[int]
) -> ItemNumber:
    """The number without a prefix: digits or a number word, plus the suffix."""
    at = span.digits_at
    digits = span.end - at == 1 and tokens[at].isdigit()
    card = tokens[at] if digits else str(span.value)
    nxt = tokens[span.end] if span.end < len(tokens) else ""
    if digits and at in glued:
        suffix = nxt
        # "23x" is not a card number and not a suffix either: invalid, not the
        # 23 (Codex PR #117). Real quantities ("2x Pho") have already been
        # sorted out by _quantity_spans and do not get here.
        valid = suffix in _SUFFIXES
        return ItemNumber(span.value, card + suffix, marked, valid)
    # "Nummer 23 ab": a suffix of several letters, set apart. Written together
    # ("23ab") this was invalid all along; apart it used to give the bare 23 -
    # and only via find_item_number_ref, while the search asked back. Limited
    # to letters a card suffix can carry at all (a to g): "Nummer 23 mit Reis"
    # stays the 23 with a word next to it (Codex PR #117, P2).
    if marked and _long_suffix(nxt):
        return ItemNumber(span.value, card + nxt, marked, valid=False)
    if nxt in _SUFFIXES:
        return ItemNumber(span.value, card + nxt, marked)
    if len(nxt) == 1 and nxt.isalpha() and (nxt != "x" or marked):
        # "Nummer 23 h", "Nummer 23 x": a single letter no menu has - invalid,
        # not 23 (Codex PR #117). Without a marker "23 x" is a quantity and
        # does not get here at all.
        return ItemNumber(span.value, card + nxt, marked, valid=False)
    return ItemNumber(value=span.value, text=card, marked=marked)


_LEADING_ZEROS = re.compile(r"^([a-z]*)0*(\d)")


def canonical_card(card: str) -> str:
    """The card number as search_menu compares it: lower case, without leading
    zeros of the number, also after a prefix ("S07" like "s7"). One place for
    import, number words and the text phone; search._by_number computes the
    same in SQL."""
    return _LEADING_ZEROS.sub(r"\1\2", card.strip().lower()) or "0"


# Letters right before the digits; also in "s99 oder sm99", the text of a
# category word with two candidates.
_PREFIX = re.compile(r"\b[a-z]+(?=\d)")


def spoken_card(card: str, prefixes: frozenset[str] | None = None) -> str:
    """A card number as the agent says it: the prefix in capitals ("S12",
    "SM1"), the rest as stored ("35b", "25g", "S07"). The menu stores numbers
    lower case (docs/14); this is the form of the eval menu and of the voice
    runs of T-10.3, where the voice read "23g" as a letter (#987).

    A stored number needs no `prefixes`: its prefix is on the menu. Text from
    the guest's words passes the menu's (`CardFormat.prefixes`), so letters
    that are none ("da12" from "Nummer da 12") stay as heard."""
    return _PREFIX.sub(
        lambda m: m[0].upper() if prefixes is None or m[0] in prefixes else m[0],
        card,
    )


_LINK_ARTICLES = frozenset({"die", "der", "das", "den"})
# Hesitations from the speech recognition, after fold() (ä -> ae). The ear
# spells the same sound in many ways ("äh", "ähh", "äääh", "ähm", "öh", "hmm",
# and "eh", Parakeet's "äh" in T-10.3), so a pattern, not a list (#327). Not
# "ah" and "oh": the ear writes them for the letters a and o ("23, ah" for 23a,
# T-10.3). Not "em": the name of the letter m.
_HESITATION = re.compile(r"(?:ae|oe|e)+h+m*|h+m+")
# The ones that sound like an e: "27 äh" may have been 27e (`_heard_suffixes`).
_E_HESITATION = re.compile(r"(?:ae|e)+h+")


def hesitation(token: str) -> bool:
    """Is the token, after fold(), a hesitation however the ear spelt it? One
    rule for this module, `split` and `normalize` (#327)."""
    return _HESITATION.fullmatch(token) is not None


# Words that turn a second number into an alternative or a correction, after
# fold(); split.py keeps a sentence with one of them whole. "nee" as the ear
# writes a spoken "nein" (#676).
ALTERNATIVE_WORDS = frozenset(
    {
        "oder",
        "nein",
        "nee",
        "bzw",
        "beziehungsweise",
        "sondern",
        "lieber",
        "statt",
        "anstatt",
    }
)
# Words that can connect two numbers. They are only transparent if there
# really is a number on the left and on the right - "Nummer 23, nein" is an
# order taken back, not a 23 (Codex PR #117, P1).
_CONNECTORS = ALTERNATIVE_WORDS | {"und"}


def _connected(tokens: list[str], after: int, before: int) -> bool:
    """Does what stands between two numbers connect them into candidates?

    Yes for a word for alternative, correction or enumeration ("oder", "nein",
    "und") and for bare punctuation ("Nummer 23, 24"): a second number that was
    said is never swallowed (Codex PR #117). "drei und zwanzig" is not
    affected; _scan joins that into one number before.
    """
    between = [t for t in tokens[after:before] if t not in PUNCTUATION]
    # Hesitations and articles are transparent ("Nummer 23, äh, 24", "Nummer 23
    # oder die 24"). Everything else must be a connecting word - an "oder"
    # between rice and noodles does not connect a later time (Codex PR #117).
    words = [t for t in between if not hesitation(t) and t not in _LINK_ARTICLES]
    return all(t in ALTERNATIVE_WORDS or t == "und" for t in words)


def _suffix_at(tokens: list[str], at: int) -> str:
    """A suffix at position `at`, valid or not ("g", "h", "ab"), else "".

    It belongs to a named number that does not exist ("Nummer 1000g", "Nummer
    Z 12 h"); otherwise it would be left over and the sentence would be unclear
    (Codex PR #155).
    """
    token = tokens[at] if at < len(tokens) else ""
    return token if token.isalpha() and (len(token) == 1 or _long_suffix(token)) else ""


def _said(prefix: str, number: str, suffix: str) -> str:
    """A named number that does not exist, the way it is read back: digits
    joined ("s1000g"), a number word set apart ("s tausend g") - otherwise it
    would read "stausend" (code review PR #155)."""
    if number.isdigit():
        return prefix + number + suffix
    return " ".join(part for part in (prefix, number, suffix) if part)


def _oversized_after_prefix(
    tokens: list[str],
    start: int,
    n: int,
    card: CardFormat,
    spelled: bool,
    marked: bool,
) -> tuple[int, ItemNumber] | None:
    """A prefix of the menu in `tokens[start:start+n]`, followed by a number
    above the card range ("S 1000", "S tausend", "Sushi 1000g"): named, but
    not existing. Returns the end of the number and the invalid number.

    One place for sentences with and without a marker (Codex PR #155).
    """
    at = start + n
    after = tokens[at] if at < len(tokens) else ""
    if not (after.isdigit() or _too_large(after)) or _scan(tokens, at) is not None:
        return None
    found = card.prefixes_of(tokens[start:at], spelled)
    if not found:
        return None
    suffix = _suffix_at(tokens, at + 1)
    text = " oder ".join(_said(p, after, suffix) for p in found)
    return at + 1 + bool(suffix), ItemNumber(0, text, marked, valid=False)


def _glued_card(
    tokens: list[str], j: int, glued: set[int] | frozenset[int], card: CardFormat
) -> tuple[int, int, _Span | None, ItemNumber | None]:
    """After "Nummer", a card number written in one piece: prefix, digits and
    suffix without a gap ("S12", "S12a", "Z12h", "ZZ1000zz", "JA12").

    One piece, as written, instead of putting every combination of known or
    unknown prefix, card range and suffix back together case by case (code
    review PR #155). If the menu knows the prefix and the number is in range,
    it is a number - `_ref` checks the suffix as for any number. Otherwise the
    whole piece is a named number that does not exist. Returns the same shape
    as `_marker_target`.
    """
    prefix, digits = tokens[j], tokens[j + 1]
    value = _word_value(digits)
    if prefix in card.prefixes and value is not None:
        return j, j, _Span(j, j + 2, value, 1, (prefix,)), None
    suffix = tokens[j + 2] if j + 1 in glued else ""
    bad = ItemNumber(0, prefix + digits + suffix, True, valid=False)
    return j, j + 2 + bool(suffix), None, bad


def _marker_target(
    tokens: list[str],
    i: int,
    prefixed: set[int],
    card: CardFormat = NO_PREFIXES,
    glued: set[int] | frozenset[int] = frozenset(),
) -> tuple[int, int, _Span | None, ItemNumber | None]:
    """What follows the marker at position `i`.

    Returns `(start, end, span, bad)`: `span` is a number that was read, `bad`
    a named one that cannot be a card number. `start` to `end` are the tokens
    that belong to `bad`. At most one of the two is set.

    One place for both callers - `_marked` for the understanding ladder and
    `sole_item_number` for the search. The logic used to exist twice, and the
    prefix case became invalid in only one copy: "Nummer A12" was `not_found`
    in the search but dish 12 via `find_item_number` (Codex PR #117, P2).

    Scan first, then skip: "Nummer ein und zwanzig" is 21; the "ein" opens the
    number and is not a filler word at this position.
    """
    j = i + 1
    while j < len(tokens):
        span = _scan(tokens, j)
        if span is not None:
            return j, j, span, None
        if j in prefixed and len(tokens[j]) <= _MAX_CARD_LETTERS:
            return _glued_card(tokens, j, glued, card)
        # "Nummer S 12", "Nummer Es zwölf": a prefix of the menu before the number.
        for n in range(_MAX_PREFIX_TOKENS, 0, -1):
            following = _scan(tokens, j + n) if j + n < len(tokens) else None
            # Glued ("Nummer ES12"), the letter name does not count (Codex
            # PR #155).
            spelled = j + n - 1 not in prefixed
            found = card.prefixes_of(tokens[j : j + n], spelled) if following else ()
            if following is not None and found:
                return j, j, _Span(j, following.end, following.value, n, found), None
            # "Nummer S 1000", "Nummer S tausend": known prefix, but the number
            # is above the card range - named, not existing (Codex PR #155).
            oversized = _oversized_after_prefix(tokens, j, n, card, spelled, True)
            if oversized is not None:
                return j, oversized[0], None, oversized[1]
        # Glued to the digits ("Nummer JA12", "Nummer HM12"), a word is not a
        # filler but a prefix - never silently the 12 (Codex PR #155).
        if j not in prefixed and (
            tokens[j] in PUNCTUATION
            or tokens[j] in _MARKER_FILLER
            or tokens[j] in _SENTENCE_FILLER
            or hesitation(tokens[j])
        ):
            j += 1
            continue
        break
    if j >= len(tokens):
        return j, j, None, None
    word = tokens[j]
    # Digits outside the card range ("Nummer 1000") carry their value; a number
    # word above it ("tausend", "eintausend") has none in the allowed range, so
    # `value` stays 0 and is never read, because `valid=False` makes the caller
    # turn off before that.
    if word.isdigit() or _too_large(word):
        # Glued ("Nummer 1000zz"), any suffix belongs to it; set apart, only
        # one that looks like a suffix (Codex PR #155).
        suffix = tokens[j + 1] if j in glued else _suffix_at(tokens, j + 1)
        # `int` refuses thousands of digits; a value this long is never read.
        value = int(word) if word.isdigit() and len(word) <= 18 else 0
        bad = ItemNumber(value, _said("", word, suffix), True, valid=False)
        return j, j + 1 + bool(suffix), None, bad
    # "Nummer A 12", "Nummer AB 12", "Nummer A zwölf": letters before the
    # number that the menu does not know as a prefix. The number may also come
    # as a word; the recognition delivers both (Codex PR #117, P1). Only card
    # letters count: "Nummer so 23" is a number next to a word and therefore a
    # follow-up question, not a non-existent number "so23" (Codex PR #117, P2).
    if _prefix_letters(word):
        following = _scan(tokens, j + 1)
        if following is not None:
            # A suffix belongs to the named number ("Nummer Z 12 g"), valid or
            # not ("Nummer Z 12 h"), as for numbers without a prefix; otherwise
            # it would be left over and the sentence unclear (Codex PR #155).
            end = following.end
            suffix = _suffix_at(tokens, end)
            end += bool(suffix)
            return (
                j,
                end,
                None,
                ItemNumber(0, word + str(following.value) + suffix, True, valid=False),
            )
        # "Nummer Z 1000", "Nummer Z tausend": a number above the card range
        # after an unknown prefix - named, not existing, no name search for
        # "z" (Codex PR #155).
        after = tokens[j + 1] if j + 1 < len(tokens) else ""
        if after.isdigit() or _too_large(after):
            suffix = _suffix_at(tokens, j + 2)
            bad = ItemNumber(0, _said(word, after, suffix), True, valid=False)
            return j, j + 2 + bool(suffix), None, bad
    return j, j, None, None


def _marked(
    tokens: list[str],
    glued: set[int],
    prefixed: set[int],
    card: CardFormat = NO_PREFIXES,
) -> list[ItemNumber]:
    spans: list[_Span] = []
    # Digits after the marker that are outside the number range ("Nummer
    # 1000"): invalid, and no later number may move up ("Nummer 1000 und 23"
    # is not the 23, Codex PR #117).
    invalid: list[ItemNumber] = []
    for i, token in enumerate(tokens):
        if token not in _ITEM_NUMBER_MARKERS:
            continue
        _, _, span, bad = _marker_target(tokens, i, prefixed, card, glued)
        if span is not None:
            spans.append(span)
        elif bad is not None:
            invalid.append(bad)
    if not spans:
        return invalid
    # Further numbers after the first marked number are an alternative or a
    # correction, but only with a word that says so: "Nummer 23 oder 24",
    # "Nummer 23, nein 24" (Codex PR #117, P1). "Nummer 23 mit 2 Soßen" or "um
    # 12 Uhr" is a detail, not a second number (P2). Numbers before the marker
    # stay quantities: "zwei Nummer 23".
    # Chain: a later number is an alternative if its direct predecessor is
    # already a candidate and it either follows immediately ("Nummer zwei
    # drei", "Nummer 23 24") or a correction word stands in between - without
    # another number in between. "Nummer 23 mit 2 oder 3 Soßen": the "oder"
    # connects the sauces, not the 23 (Codex PR #117, P1, P2). Quantities are
    # never a candidate and break the chain.
    mengen = _quantity_spans(tokens)
    later = sorted(
        (
            span
            for span in _number_spans(tokens, card, prefixed)
            if span.start > spans[0].start and not any(span.overlaps(s) for s in spans)
        ),
        key=lambda s: s.start,
    )
    chain = sorted(
        [(s, True) for s in spans] + [(s, False) for s in later],
        key=lambda e: e[0].start,
    )
    prev: tuple[_Span, bool] | None = None
    for span, is_marked in chain:
        if span.start < spans[0].start:
            continue
        if not is_marked:
            candidate = (
                prev is not None
                and prev[1]
                and not any(span.overlaps(m) for m in mengen)
                and (
                    span.start == prev[0].end
                    or _connected(tokens, prev[0].end, span.start)
                )
            )
            if candidate:
                spans.append(span)
            prev = (span, candidate)
        else:
            prev = (span, True)
    spans.sort(key=lambda s: s.start)
    found: list[ItemNumber] = list(invalid)
    for span in spans:
        ref = _ref(tokens, span, marked=True, glued=glued, card=card)
        # The same card number in two spellings ("07", "7") is one.
        if all(_same_cards(r) != _same_cards(ref) for r in found):
            found.append(ref)
    return found


def _same_cards(ref: ItemNumber) -> frozenset[str]:
    return frozenset(canonical_card(c) for c in ref.cards)


def find_marked_item_numbers(
    text: str, card: CardFormat = NO_PREFIXES
) -> list[ItemNumber]:
    """All different numbers after "Nummer"/"Nr.", in sentence order - also a
    second number without a marker of its own ("Nummer 23 oder 24").

    More than one means: the guest corrects themselves ("Nummer 23, nein,
    Nummer 24") or offers a choice ("Nummer 23 oder Nummer 24"). Which one
    applies cannot be decided - the caller asks back (Codex PR #117, P1).
    """
    return _marked(_tokens(text), _glued(text), _prefixed(text), card)


def find_item_number_ref(
    text: str, card: CardFormat = NO_PREFIXES
) -> ItemNumber | None:
    """Like `find_item_number`, but with the card spelling and the marker.

    Two different explicitly named numbers give `None`: taking the first would
    be a guess (CLAUDE.md §2 rule 2).
    """
    tokens = _tokens(text)
    glued = _glued(text)
    prefixed = _prefixed(text)
    marked = _marked(tokens, glued, prefixed, card)
    if marked:
        return marked[0] if len(marked) == 1 else None

    mengen = _quantity_spans(tokens)
    uebrig = [
        span
        for span in _number_spans(tokens, card, prefixed)
        if not any(span.overlaps(menge) for menge in mengen)
    ]
    if len(uebrig) != 1:
        return None
    if not uebrig[0].prefixes and uebrig[0].start - 1 in prefixed:
        # "JA12", "A12" without a marker: letters glued to the number, so this
        # is not the bare 12 (Codex PR #155).
        return None
    ref = _ref(tokens, uebrig[0], marked=False, glued=glued, card=card)
    # "das ist 5g Zucker": g followed by a word is the unit, not a card suffix
    # - otherwise the ladder would report "Nummer 5g" (review PR #155).
    word_at = uebrig[0].end + 1
    unit = (
        ref.text.endswith("g")
        and word_at < len(tokens)
        and tokens[word_at].isalpha()
        and tokens[word_at] not in _SENTENCE_FILLER
        and tokens[word_at] not in _LEAD_FILLER
    )
    if unit:
        return None
    # Without "Nummer", a number that does not give a clean card form is not a
    # named number but text: "einmal 7up bitte", "das ist 5mg Zucker". Otherwise
    # the ladder would report "die Nummer 7up gibt es nicht" while search_menu
    # finds the alias (review PR #117).
    return ref if ref.valid else None


# Words that may stand in a pure number sentence, after fold(). Anything else
# next to it makes the sentence unclear (rule A, docs/01_STATUS.md).
_SENTENCE_FILLER = frozenset(
    {
        "ich", "wir", "haette", "haetten", "moechte", "moechten", "nehme", "nehmen",
        "meine", "meinte", "gern", "gerne", "bitte", "dann", "noch", "und", "also",
        "ja", "genau", "mal", "die", "der", "das", "den", "dem", "des", "ein",
        "eine", "einen", "einem", "einer", "von", "vom", "ist", "war", "waere",
    }
)  # fmt: skip
# Only in the sentence, not between marker and number: "ich wuerde die 13",
# "Guten Tag, die 13", "dazu die 24" fell into the name search as leftovers
# without these words (T-5.2). Between "Nummer" and the number they still make
# the sentence unclear - "Nummer dazu 23" is not a 23 (review PR #147). The
# same words are in normalize.FILLER, otherwise the name search would look for
# "wuerde pho".
_LEAD_FILLER = frozenset(
    {
        "wuerde", "wuerden", "wuerd", "hallo", "guten", "tag", "abend", "dazu",
        "bestellen", "bestelle",
    }
)  # fmt: skip
# How a sentence continues the order from the previous one: "Und noch die 24",
# "Und dann dazu die 24".
_OPENING = frozenset({"und", "dann", "noch", "dazu", "also", "ja"})


# What can sit inside a number split by a pause: "drei und, äh, zwanzig",
# "drei und bitte zwanzig" (Codex PR #147). All punctuation, also a full stop:
# the ear writes a pause as "..." or a stray full stop ("und... zwanzig"), and
# asking back is the safe answer (unlike `_PAUSES`, where a full stop only
# keeps a word from being read as a letter). An article, opening word,
# marker, quantity or card prefix cannot sit there, so after "und" they mark
# a continuation, not the second half of a number. Also read by `split`.
def inside_split(token: str) -> bool:
    return token == "bitte" or pause_before_und(token)


def pause_before_und(token: str) -> bool:
    """Before the "und" a "bitte" closes the position: "die 4 bitte und 20" is two."""
    return token in PUNCTUATION or hesitation(token)


def tens_half(token: str) -> bool:
    """Can the token be the second half of "drei und zwanzig"? A tens word or
    number, also as a quantity: "und zwanzigmal die 13" is the same half as
    "und zwanzig mal die 13"."""
    times = _QUANTITY_SUFFIX.match(token)
    return _word_value(times.group(1) if times else token) in TENS.values()


def _split_by_pause(tokens: list[str], k: int) -> bool:
    """ "drei und äh zwanzig", "drei äh und zwanzig": a unit, a pause at the
    "und" and a tens half. It can be 23 or the 3 and the 20; the sentence asks,
    also next to a name (Codex PR #147). Without the pause `_scan` reads 23."""
    i, j = k - 1, k + 1
    while i >= 0 and pause_before_und(tokens[i]):
        i -= 1
    while j < len(tokens) and inside_split(tokens[j]):
        j += 1
    if i < 0 or j >= len(tokens) or (i, j) == (k - 1, k + 1):
        return False
    return _first_half(tokens[i]) and tens_half(tokens[j])


def _first_half(token: str) -> bool:
    """Can the token be the first half of "drei und zwanzig"? A unit. "eine äh
    und zwanzig" and "die eine zwanzig" start with an article, not with the
    first half; "ein" opens 21."""
    unit = _word_value(token)
    return token not in ARTICLES - {"ein"} and unit is not None and 1 <= unit <= 9


def _joined_without_und(tokens: list[str], k: int) -> bool:
    """ "drei zwanzig", "die 3 20": a unit before a tens half, no "und"
    between. Two numbers, or a 23 whose "und" the ear lost; `_scan` joins
    neither, and the sentence asks, also next to a name (#325). A hesitation
    between them changes nothing ("Nummer drei äh zwanzig Portionen"); a bare
    comma separates ("die 3, zwanzig Portionen" is 20 of the 3). "eine" counts
    only before a tens quantity: it cannot be the article of "zwanzig
    Portionen" (Codex PR #362)."""
    if not _first_half(tokens[k]) and tokens[k] not in ARTICLES:
        # Nothing else can open one, see the last line; returning here keeps a
        # run of pauses from being walked again from each of them (docs/24).
        return False
    j = k + 1
    paused = False
    while j < len(tokens) and pause_before_und(tokens[j]):
        paused = paused or hesitation(tokens[j])
        j += 1
    if j >= len(tokens) or not tens_half(tokens[j]) or (j > k + 1 and not paused):
        return False
    after = j + 1
    while after < len(tokens) and pause_before_und(tokens[after]):
        after += 1  # "eine zwanzig äh Portionen"
    quantity = bool(_QUANTITY_SUFFIX.match(tokens[j])) or (
        after < len(tokens) and tokens[after] in _QUANTITY_NOUNS
    )
    return _first_half(tokens[k]) or (quantity and tokens[k] in ARTICLES)


def _second_half(tokens: list[str], at: int) -> bool:
    """Is the number at `at` maybe only the tens half of a number the ear cut,
    by a pause at the "und" or without one ("drei und äh zwanzig Portionen",
    "drei zwanzig mal die 13")? Then it is no quantity of its own (#328)."""
    k = at - 1
    while k >= 0 and inside_split(tokens[k]):
        k -= 1
    if k >= 0 and tokens[k] == "und":
        return _split_by_pause(tokens, k)
    return k >= 0 and _joined_without_und(tokens, k)


def _too_large(token: str) -> bool:
    """A number word above MAX_VALUE, also a compound one.

    "tausend", "eintausend", "zweitausend", "dreitausendzwei", "Million":
    meant as a number, but not a card number. The caller turns it into
    `valid=False`, not `None` - otherwise a named number would become a name
    search (CLAUDE.md §2 rule 2).

    The search looks at every position in the word, not only the start: in
    German the factor comes first ("zweitausend"), and "tausend" can sit in
    the middle ("dreitausendzwei"). No dish name carries any of these words,
    and the check only runs directly next to a number anyway (Codex PR #117).
    """
    return any(word in token for word in _TOO_LARGE)


def _prefixed_too_large(
    tokens: list[str], card: CardFormat, prefixed: set[int], taken: set[int]
) -> list[tuple[int, int, ItemNumber]]:
    """ "S1000", "S tausend", "Sushi 1000" without a marker: a prefix of the
    menu before a number above the card range. Named, not existing - no name
    search that would find a dish via "sushi" (Codex PR #155).

    Returns `(start, end, bad)` per occurrence. Tokens in `taken` already
    belong to a number after a marker.
    """
    found_all: list[tuple[int, int, ItemNumber]] = []
    clean = _clean_until(tokens)
    i = 0
    while i < len(tokens):
        hit = None
        for n in range(_MAX_PREFIX_TOKENS, 0, -1):
            at = i + n
            if at >= len(tokens) or any(k in taken for k in range(i, at + 1)):
                continue
            spelled = i <= clean and at - 1 not in prefixed
            oversized = _oversized_after_prefix(tokens, i, n, card, spelled, False)
            if oversized is not None:
                hit = (i, *oversized)
                break
        if hit is None:
            i += 1
            continue
        found_all.append(hit)
        i = hit[1]
    return found_all


def sole_item_number(
    text: str, card: CardFormat = NO_PREFIXES
) -> tuple[ItemNumber | None, bool]:
    """Rule A: a card number only if the whole sentence is exactly one number.

    Allowed next to the number: "Nummer"/"Nr.", filler words, hesitations,
    punctuation and one quantity ("zweimal", "2x", "drei Portionen", "zwei
    Nummer 23"). Result:

    - `(ref, False)`: exactly one number and nothing else - the caller takes
      it (invalid ones such as "23h" or "Nummer 1000" as `valid=False`).
    - `(None, True)`: a number plus more (second number, text) - ask back.
    - `(None, False)`: not a number sentence. Without "Nummer", a number next
      to a name is a quantity ("zwei Frühlingsrollen") and the name search
      decides.

    One rule instead of many special cases: every sentence form that is not
    clearly one number becomes a follow-up question instead of a silent wrong
    pick (Codex reviews PR #117, 15 rounds).

    A number with a prefix of the menu ("S12", "Sushi zwölf") is never a
    quantity: directly next to a name ("S12 Lachs") the sentence asks back as
    with a marker. Separated from it by "und" or punctuation ("S12 und Pho
    Bo") it is two positions as with a plain number, and the name search and
    `position_parts` decide (T-4.12, code review PR #155). Only a number word
    without an article in front is the quantity ("zwei S zwölf").
    """
    tokens = _tokens(text)
    if any(
        (t == "und" and _split_by_pause(tokens, k)) or _joined_without_und(tokens, k)
        for k, t in enumerate(tokens)
    ):
        return None, True
    glued = _glued(text)
    prefixed = _prefixed(text)
    mengen = _quantity_spans(tokens)
    # Every position below is read against what the sentence holds as a whole,
    # read once (first number word, number ends, cuts), never by going over
    # all the numbers or the rest of the sentence again for each token: that
    # made a long sentence quadratic (docs/24).
    first_number = next(
        (k for k, t in enumerate(tokens) if _word_value(t) is not None), len(tokens)
    )
    # "die dreizehn mal zwei", "13 x 2": with an article in front or as the
    # first number, either number may be the dish and the other the quantity.
    # Asked, never swapped (#677).
    for q in mengen:
        if (
            q.end + 1 < len(tokens)
            and tokens[q.end] in ("mal", "x")
            and _word_value(tokens[q.end + 1]) is not None
            # Only a bare second number: anything but filler behind it names
            # a dish ("2 x 7up", "2 x 30 a", "zwei mal Acht Schätze"), and the
            # search reads it (Codex PR #722).
            and _bare_number_at(tokens, q.end + 1)
            and (
                (q.start > 0 and tokens[q.start - 1] in _LINK_ARTICLES)
                or q.start <= first_number
            )
        ):
            return None, True
    consumed: set[int] = set()
    marked: list[_Span] = []
    invalid: list[ItemNumber] = []
    # Tokens that already belong to an invalid number. The digits from "Nummer
    # A12" must not count again as a number of their own, otherwise the
    # sentence would be "unclear" instead of a number that does not exist.
    invalid_at: set[int] = set()
    marker_at: set[int] = set()
    for i, token in enumerate(tokens):
        if token not in _ITEM_NUMBER_MARKERS:
            continue
        start, end, span, bad = _marker_target(tokens, i, prefixed, card, glued)
        if span is not None:
            marked.append(span)
            marker_at.add(i)
        elif bad is not None:
            invalid.append(bad)
            marker_at.add(i)
            consumed.update(range(start, end))
            invalid_at.update(range(start, end))
    taken = invalid_at | {k for s in marked for k in range(s.start, s.end)}
    for start, end, bad in _prefixed_too_large(tokens, card, prefixed, taken):
        invalid.append(bad)
        consumed.update(range(start, end))
        invalid_at.update(range(start, end))
    numbers = list(marked)
    spans = _number_spans(tokens, card, prefixed)
    prefix_at = {s.start for s in [*spans, *marked] if s.prefixes}

    def _quantity_before_prefix(span: _Span) -> bool:
        """ "zwei S zwölf": a number word without an article before the prefix
        is the quantity. Digits or an article in front ("die 23 S12") are a
        number of their own, and the sentence asks back (review PR #155)."""
        return (
            span.end in prefix_at
            and not any(tokens[k].isdigit() for k in range(span.start, span.end))
            and not (span.start > 0 and tokens[span.start - 1] in _LINK_ARTICLES)
        )

    # The tokens of the marked numbers and the quantities: a span overlaps one
    # of them exactly when it holds one of these tokens (no span is empty).
    held = {k for s in [*marked, *mengen] for k in range(s.start, s.end)}
    for span in spans:
        if any(k in held for k in range(span.start, span.end)):
            continue
        if any(k in invalid_at for k in range(span.start, span.end)):
            continue
        definite = bool(span.prefixes) and "" not in span.prefixes
        if (span.end in marker_at and not definite) or _quantity_before_prefix(span):
            # "zwei Nummer 23", "zwei S zwölf": quantity before marker or prefix.
            # A prefixed number is a dish of its own ("S12 Nummer 13" asks
            # back, G0 code review #1130 finding 14).
            consumed.update(range(span.start, span.end))
            continue
        numbers.append(span)
    if not numbers and not invalid:
        return None, False

    marked_set, number_set = set(marked), set(numbers)
    # From each position on: only words that may trail a number (`_trails`).
    trails_from = [True] * (len(tokens) + 1)
    if card.lettered:
        for k in range(len(tokens) - 1, -1, -1):
            trails_from[k] = trails_from[k + 1] and (
                tokens[k] in PUNCTUATION or _trails(tokens[k])
            )
    for span in [*numbers, *mengen]:
        consumed.update(range(span.start, span.end))
        nxt = span.end
        if nxt >= len(tokens):
            continue
        after = tokens[nxt]
        # Belonging to the number: a quantity word ("2 x", "drei Portionen"), a
        # card suffix a to g ("23a", "23 a") and - only after "Nummer" - any
        # other suffix, which then makes the number invalid ("Nummer 23h").
        # Without a marker "7up" or "23h" stays text for the name search.
        if (
            after in _QUANTITY_NOUNS
            or after in _SUFFIXES
            or (span in marked_set and _long_suffix(after))
            or (
                span in marked_set
                and after.isalpha()
                and (span.digits_at in glued or len(after) == 1)
            )
        ):
            consumed.add(nxt)
        # "die 30, ah", "Die 30, A.": a letter behind a pause is the number's,
        # a candidate `_heard_suffixes` offers and the search asks (#677).
        at = nxt
        while at < len(tokens) and (tokens[at] in _PAUSES or hesitation(tokens[at])):
            at += 1
        # Only where the menu has that lettered dish: else the letter stays
        # unread, and the plain number is not taken unasked.
        if (
            span in number_set
            and at < len(tokens)
            and tokens[at] in _LETTER_WORDS
            and any(
                canonical_card(f"{prefix}{span.value}{_HEARD_SUFFIXES[tokens[at]]}")
                in card.lettered
                for prefix in span.prefixes or ("",)
            )
            and trails_from[at + 1]
        ):
            consumed.add(at)
    consumed |= marker_at
    # Tokens that belong to a number - valid or not.
    number_at = {k for s in numbers for k in range(s.start, s.end)} | invalid_at
    lowest, highest = (min(number_at), max(number_at)) if number_at else (0, 0)

    def _connects(k: int) -> bool:
        """Is there a number left and right of position k?"""
        return lowest < k < highest

    # A connecting word between two numbers is transparent: "23 oder 24" is a
    # follow-up question about the number, not a sentence about a dish called
    # "oder". If it hangs loose instead ("Nummer 23, nein", "Nummer 23 oder"),
    # the guest took something back or did not finish. It is then not a dish
    # name - so it does not belong in the leftovers but makes the sentence
    # unclear by itself (Codex PR #117, P1).
    #
    # Exception: an "und" that opens the sentence. "Und noch die 24" continues
    # the order from the previous sentence and does not connect a second number
    # in this one (T-5.2). Only at the very start: if a quantity ("zweimal und
    # die 24") or a marker ("Nummer und 24") comes before it, it connects
    # something in this sentence that is missing. And never before a tens
    # word: "und zwanzig" is the second half of "drei und zwanzig", the
    # recognition only cut it off (review PR #147), also in digits ("und 20",
    # the ear wrote "Nummer 3 und 20" for a 23, docs/20) and with a pause
    # between the two: "und äh zwanzig", "und bitte zwanzig" (`inside_split`,
    # Codex PR #147). "und die zwanzig", "und S zwanzig", "und Nummer zwanzig"
    # and "und ein und zwanzig" stay continuations. Only "und": an "oder" or
    # "nein" up front refers to something this sentence does not name and
    # stays a follow-up question.
    opening = next(
        (
            k
            for k, t in enumerate(tokens)
            if not (t in PUNCTUATION or hesitation(t) or t in _OPENING)
        ),
        len(tokens),
    )

    def _opens(k: int) -> bool:
        if tokens[k] != "und":
            return False
        j = k + 1
        while j < len(tokens) and inside_split(tokens[j]):
            j += 1
        if j < len(tokens) and tens_half(tokens[j]):
            return False
        return k <= opening

    loose = any(
        t in _CONNECTORS and not _connects(k) and not _opens(k)
        for k, t in enumerate(tokens)
        if k not in consumed
    )
    # Tokens between a marker and the next number: _LEAD_FILLER does not apply
    # there, "Nummer dazu 23" stays unclear (review PR #147). The next number
    # after a later marker never comes before the one after an earlier marker,
    # so the last marker before a token decides; with no number after it,
    # none after an earlier marker reaches the token either.
    starts = sorted(n.start for n in numbers)
    after_marker: set[int] = set()
    next_number = 0
    for k, tok in enumerate(tokens):
        if k < next_number:
            after_marker.add(k)
        if tok in _ITEM_NUMBER_MARKERS:
            later = bisect_right(starts, k)
            next_number = starts[later] if later < len(starts) else 0
    # What is left over and could be a dish name. A word glued to the digits
    # ("JA12") is never a filler word (Codex PR #155).
    residue_at = [
        k
        for k, t in enumerate(tokens)
        if k not in consumed
        and (
            k in prefixed
            or (
                t not in PUNCTUATION
                and t not in _CONNECTORS
                and t not in _SENTENCE_FILLER
                and (t not in _LEAD_FILLER or k in after_marker)
                and not hesitation(t)
                and t not in _ITEM_NUMBER_MARKERS
                and not _QUANTITY_SUFFIX.match(t)
            )
        )
    ]
    residue = [tokens[k] for k in residue_at]
    has_marker = bool(marked or invalid)
    # How many cuts ("und", punctuation) stand before each position.
    cuts = [0, *accumulate(t in PUNCTUATION or t == "und" for t in tokens)]

    def _apart(span: _Span) -> bool:
        """Is there an "und" or punctuation between the prefixed number and
        every leftover word? Then the rest is a position of its own (code
        review PR #155). The nearest leftover word on each side decides: a
        cut before it also stands before every word further away."""
        behind = bisect_left(residue_at, span.end)
        return (
            behind == len(residue_at) or cuts[residue_at[behind]] > cuts[span.end]
        ) and (behind == 0 or cuts[span.start] > cuts[residue_at[behind - 1] + 1])

    # A marker that caught no number itself still counts - but only for a
    # number that comes after it: "Nummer Ente 23" is a number next to a name,
    # so a follow-up question instead of a name search for "ente" (Codex PR
    # #117, P2). If the number comes first, it does not belong to the marker:
    # in "zwei Fruehlingsrollen, Nummer weiss ich nicht" the two is a quantity
    # and the guest is saying they do not know the number - then the name
    # search decides.
    # A number with a prefix is never a quantity ("S12 Lachs"): directly next
    # to a name the sentence asks back, as with a marker (review PR #155). A
    # prefix that was only heard (`_HEARD_LETTERS`) leaves the plain number
    # possible, so next to a name it is what it was without it: "das ist 5g
    # Zucker" stays a sentence for the name search.
    first_marker = next(
        (i for i, tok in enumerate(tokens) if tok in _ITEM_NUMBER_MARKERS), None
    )
    nummer_gemeint = (
        has_marker
        or any(s.prefixes and "" not in s.prefixes and not _apart(s) for s in numbers)
        or (
            first_marker is not None
            and any(span.start > first_marker for span in numbers)
        )
    )
    # A loose connecting word is only a number taken back if a number was being
    # talked about at all: with a marker, or if there is no dish name next to
    # it. Otherwise the "oder" belongs to the name - "zwei Cola oder Fanta" is
    # a quantity next to a name, and the alias "cola oder fanta" must stay
    # reachable (Codex PR #117, P2).
    dangling = loose and (has_marker or not residue)
    if len(numbers) + len(invalid) == 1 and not residue and not dangling:
        if invalid:
            return invalid[0], False
        return _ref(tokens, numbers[0], has_marker, glued, card), False
    if nummer_gemeint or dangling or not residue:
        return None, True
    return None, False


def could_hold_item_number(text: str) -> bool:
    """Could `sole_item_number` read any number, valid or not, from the text: does
    it hold digits, a number word or a word above the card range? Without one it
    reads no number and no named number, whatever the card: `_scan`,
    `_marker_target` and `_prefixed_too_large` all start at such a token. Not a
    quantity check: "zweimal" holds none, "eine" holds one (`wishes.has_number`
    answers the other question)."""
    return any(
        t.isdigit() or _too_large(t) or _word_value(t) is not None
        for t in _tokens(text)
    )


def has_item_number_marker(text: str) -> bool:
    """Is there an explicit "Nummer"/"Nr." in the sentence?

    Without a marker, a bare number next to a dish name is more likely a
    quantity: "zwei Frühlingsrollen" does not mean dish 2 (search_menu, T-4.3).
    """
    return any(token in _ITEM_NUMBER_MARKERS for token in _tokens(text))


def find_quantity(text: str) -> int | None:
    """The quantity, but only with a marker: "zweimal", "2 x", "drei Portionen".

    A bare number is not a quantity -- "die dreiundzwanzig" is a dish, not
    twenty-three pieces. Without a marker `None`; the caller sets the default.
    """
    spans = _quantity_spans(_tokens(text))
    return spans[0].value if spans else None
