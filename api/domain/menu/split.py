"""Ein Satz, mehrere Positionen: vor `search_menu` zerlegen (T-4.5, docs/04 §search_menu).

`search_menu` nimmt je Aufruf genau eine Position (Regel A). Ein Satz wie "die
23 und einmal Pho Bo" verliert dort die 23 still: ohne Nummer-Marker ist er
kein Nummernsatz, und die Namenssuche findet nur Pho Bo. Deshalb zerlegt der
Bestellfluss den Satz vorher und fragt je Teil einzeln.

Getrennt wird an "und", "sowie" und Komma - aber nur, wenn das Ergebnis sicher
ist. Im Zweifel bleibt der Satz ganz, und `search_menu` antwortet laut mit
`ambiguous` statt eine Position zu verschlucken (CLAUDE.md §2 Regel 2):

- Korrekturen und Alternativen ("23, nein 24", "23 oder 24") bleiben ganz:
  gemeint ist eine Position, nicht zwei.
- Ein Teil nur aus Zögerlauten oder Füllwörtern ("23, äh, 24") heißt
  Selbstkorrektur, nicht Aufzählung - der Satz bleibt ganz.
- "drei und zwanzig" ist eine Zahl, kein "drei" und "zwanzig".
- Jeder Teil muss selbst eine Position eröffnen und damit **beginnen**: mit
  Nummer, Menge ("einmal", "zwei") oder "ein/eine". "Schärfe 2" eröffnet
  keine. Sonst ist er Teil eines Namens oder ein Hinweis -
  "Ente süß und sauer", "Nummer 23, ohne Zwiebeln" - und der Satz bleibt ganz
  (Codex PR #124). Beginnt ein Teil nach der Menge mit "ohne", "mit" oder
  "extra", ist er ein Hinweis zur Position davor, keine neue. A card number
  with its own word ("die 13", "Nummer 13", `_names_card_number`) is the
  exception: "die 13 mit Allergie" opens a position of its own, its wish
  stays with it (docs/24).

Optionen ("Nummer 23 mit Erdnusssauce") trennt das nicht: "mit" hängt an der
Position, die Sauce ist Option und kein zweites Gericht.
"""

import re
from typing import NamedTuple

from api.domain.menu.numberwords import (
    ALTERNATIVE_WORDS,
    find_quantity,
    fold,
    hesitation,
    inside_split,
    parse_cardinal,
    pause_before_und,
    tens_half,
)

# A separator takes the whitespace behind it, not the whitespace in front: a
# pattern that begins with `\s*` or `\s+` reads a long run of spaces again from
# every character of it (CodeQL py/polynomial-redos). The whitespace in front
# stays at the end of the piece before; `_strip` takes it off.
# A comma between two digits is a decimal comma ("eine Cola 0,5"), no
# separator: cut there, the "5" became a dish of its own (#676).
_SEPARATOR = re.compile(r"(?<!\d),\s*|,(?!\d)\s*|\s(?:und|sowie)\s+", re.IGNORECASE)
_WORD = re.compile(r"\d+|[a-z]+")
_CORRECTION_WORDS = ALTERNATIVE_WORDS
_ARTICLES = frozenset({"ein", "eine", "einen", "einem", "einer"})
_DETERMINERS = frozenset({"die", "der", "das", "den"})
_NUMBER_MARKERS = frozenset({"nummer", "nr", "no"})
# Nach fold(). Deckungsgleich mit numberwords._QUANTITY_NOUNS.
_QUANTITY_NOUNS = frozenset({"mal", "x", "portion", "portionen", "stueck", "stk", "st"})
_MODIFIERS = frozenset({"ohne", "mit", "extra", "aber"})
# The first half of "drei und zwanzig".
_UNITS = range(1, 10)
# Next to every hesitation (`_full_words`, numberwords.hesitation).
_EMPTY_WORDS = frozenset(
    {
        "bitte",
        "dann",
        "noch",
        "auch",
        # Einleitend vor einer neuen Position: "und dazu eine Cola" (Codex PR #124)
        "dazu",
        "ausserdem",
        "zusaetzlich",
    }
)


def split_positions(text: str, *, inner: bool = False) -> list[str]:
    """Teile je Position, in der gesprochenen Reihenfolge. Nicht sicher trennbar → [text].
    `inner`: the text is a part the whole sentence was already split into; its
    numbered wishes were decided there, with what was said before the part, so
    they are not cut again (Codex PR #1082)."""
    stripped = text.strip()
    if not _separable(stripped):
        return [stripped] if stripped else []
    return [_strip(p) for p in _split(stripped, inner=inner)]


def raw_pieces(text: str, *, inner: bool = False) -> list[str]:
    """Nur an den Trennern geschnitten, ohne die Pruefung, ob ein Teil eine
    Position eroeffnet. Fuer den Gegencheck mit der Karte (search.position_parts):
    ob "die 23 und Pho Bo" zwei Gerichte sind, entscheidet nicht der Satz,
    sondern ob jedes Stueck fuer sich ein anderes Gericht trifft. Dieselben
    Sperren wie oben: Korrektur und Zoegerlaut ("23, aeh, 24") bleiben ganz, und
    ein Stueck mit "mit", "ohne", "extra" vorn haengt an dem davor ("die 23, mit
    Reis"), auch wenn es selbst ein Gericht traefe (Codex PR #127, P1)."""
    stripped = text.strip()
    if not _separable(stripped):
        return [stripped] if stripped else []
    return [_strip(p) for p in _split(stripped, by_position=False, inner=inner)]


def _strip(part: str) -> str:
    return part.strip().strip(" .!?;:")


def separator_pieces(text: str) -> int:
    """Wie viele Stuecke ein Text an den Trennern hat, ohne jede Pruefung. Fuer
    die Grenze der Spannen in search.position_parts: "Fisch und Chips" hat zwei."""
    return len(_SEPARATOR.split(text.strip()))


def cut_at_separators(text: str) -> list[str]:
    """The pieces of a text at the separators, without the check whether it
    may be split at all, but with a joined number kept whole ("drei und
    zwanzig Portionen", Codex PR #721) and a wish kept at its piece."""
    return [_strip(p) for p in _split(text.strip(), by_position=False)]


def _separable(text: str) -> bool:
    words = _WORD.findall(fold(text))
    if not words or _CORRECTION_WORDS.intersection(words):
        return False
    return all(_content(p) for p in _SEPARATOR.split(text))


def _split(text: str, *, by_position: bool = True, inner: bool = False) -> list[str]:
    """Am Trenner zerlegen. Ein Teil, der keine eigene Position eröffnet, hängt
    wieder an dem davor: "eine Ente süß und sauer" bleibt ein Name, die Grenze
    vor "die 23" bleibt trotzdem stehen (Codex PR #124).

    Zahlen mit "und" bleiben ebenso zusammen.

    "drei und zwanzig" ist 23. Nach "hundert" ist ein "und" immer Teil der Zahl
    ("hundert und eins", "zweihundert und drei"): parse_cardinal kennt diese
    Form nicht, getrennt würde daraus 100 und 1 (Codex PR #124). Im Zweifel
    bleibt der Satz so ganz und search_menu fragt nach.
    """
    pieces = _SEPARATOR.split(text)
    separators = _SEPARATOR.findall(text)
    # The last part grows with every piece that attaches; folding it whole
    # again at each separator cost quadratic time. A separator always ends a
    # word on both sides and `fold` works per character, so the words of the
    # joined part are the words of its pieces and separators in a row.
    parts = [[pieces[0]]]
    left = _WORD.findall(fold(pieces[0]))
    # Inside a part a numbered wish never opens a position: as if a name was said.
    before = _read(_Said(set(), not inner), _full_words(pieces[0]))
    for sep, piece in zip(separators, pieces[1:], strict=True):
        right = _WORD.findall(fold(piece))
        # A pause at the "und" ("drei und äh zwanzig", "drei äh und zwanzig")
        # does not split the number into the 3 and the 20: the sentence stays
        # whole and `sole_item_number` asks, also next to a prefix, a letter
        # or a name (Codex PR #147). The words here carry no punctuation; a
        # comma is a separator of its own (#328).
        a = len(left)
        while a and pause_before_und(left[a - 1]):
            a -= 1
        b = 0
        while b < len(right) and inside_split(right[b]):
            b += 1
        und = sep.strip().casefold() == "und"
        # A comma next to the "und" is the same pause: "die drei, und
        # zwanzig", "die drei und, zwanzig". A sentence that starts with the
        # second ("und äh, zwanzig") is the same cut-off half. Kept whole,
        # each asks instead of taking item 20 for a spoken 23 (#328).
        cut_off = False
        if not und and b < len(right) and right[b] == "und":
            und = True
            b += 1
            while b < len(right) and inside_split(right[b]):
                b += 1
        elif not und and a and left[a - 1] == "und":
            und = True
            a -= 1
            while a and pause_before_und(left[a - 1]):
                a -= 1
            cut_off = not a
        number_joined = (
            und
            and b < len(right)
            and (
                (cut_off and tens_half(right[b]))
                # "hundert und eins": nur eine Zahl hängt an, keine neue
                # Position ("die hundert und eine Cola", Codex PR #124).
                or (a > 0 and left[a - 1].endswith("hundert") and _only_number(piece))
                # "drei und zwanzig" is 23, "zwei und zwanzigmal" one number too.
                or (
                    a > 0
                    and parse_cardinal(left[a - 1]) in _UNITS
                    and tens_half(right[b])
                )
            )
        )
        attached = (
            not _opens_position(piece, before)
            if by_position
            else _modifies(piece, before)
        )
        before = _read(before, _full_words(piece))
        if number_joined or attached:
            parts[-1] += (sep, piece)
            left += _WORD.findall(fold(sep))
            left += right
        else:
            parts.append([piece])
            left = right
    return ["".join(part) for part in parts]


class _Said(NamedTuple):
    """What the sentence said before a piece, for `_names_card_number`."""

    numbers: set[str]  # the card numbers said, digits without leading zeros
    plain: bool  # every piece so far named one card number in digits, nothing else


def _nothing_said() -> _Said:
    return _Said(set(), True)


def _read(before: _Said, words: list[str]) -> _Said:
    """`before` with the words of the next piece read. A plain piece is one card
    number in digits behind its own word ("die 23", "die Nummer 23"), maybe with
    its dish's name and a wish ("die 23 Frühlingsrollen ohne Karotten"). Any
    other number, a quantity or a name without a number makes the sentence
    unplain for good: there, a later number may point back at what was said.
    Codex PR #1082 found one spoken form after the other (a number word, "drei
    und zwanzig", "vierzig sieben", a quantity behind it); reading their
    values here would copy `numberwords`. The set of numbers grows in place,
    one per sentence, so a long sentence is still read once."""
    if not before.plain:
        return before
    prefix = next(
        (i for i, w in enumerate(words) if not _is_prefix_word(w)), len(words)
    )
    numbered = [
        i for i, w in enumerate(words) if _is_number(w) or find_quantity(w) is not None
    ]
    plain = (
        prefix > 1
        and words[prefix - 1].isdigit()
        and all(_is_lead(w) for w in words[: prefix - 1])
        and numbered == [prefix - 1]
    )
    if plain:
        before.numbers.add(_digits(words[prefix - 1]))
    return _Said(before.numbers, plain)


def _digits(word: str) -> str:
    """The number as text: int() would refuse a run of 4300+ digits."""
    return word.lstrip("0") or "0"


def _is_lead(word: str) -> bool:
    return word in _DETERMINERS or word in _NUMBER_MARKERS


def _opens_position(part: str, before: _Said | None = None) -> bool:
    """Eröffnet der Teil selbst eine Position? Nur, wenn er damit **beginnt**.

    Vorn steht ein Präfix aus Artikel ("eine"), Menge ("zweimal", "2 x", "zwei
    Portionen"), Nummer ("23", "Nummer 23") und "die/der/das/den". Eine Zahl
    weiter hinten ("Schärfe 2", "für 2 Personen") eröffnet keine Position.
    Direkt nach dem ganzen Präfix darf kein Hinweis stehen: "2 x ohne
    Koriander" gehört zur Position davor (Codex PR #124). Besteht der Teil nur
    aus dem Präfix, muss eine Nummer darin sein ("die 13"), sonst ist er leer.
    """
    words = _full_words(part)
    prefix = 0
    while prefix < len(words) and _is_prefix_word(words[prefix]):
        prefix += 1
    rest = words[prefix:]
    # Nur "die" oder "Nummer" davor eröffnet nichts: es braucht Artikel, Menge
    # oder Zahl ("Nummer weiß ich nicht" ist keine Position).
    if not any(_opens(w) for w in words[:prefix]):
        return False
    if rest:
        return rest[0] not in _MODIFIERS or _names_card_number(words[:prefix], before)
    return any(_is_number(w) for w in words)


def _modifies(part: str, before: _Said | None = None) -> bool:
    """Ein Hinweis zur Position davor: nach Artikel und Menge steht vorn "mit",
    "ohne", "extra" oder "aber" ("mit Reis", "2 x ohne Koriander")."""
    words = _full_words(part)
    start = next((i for i, w in enumerate(words) if not _is_prefix_word(w)), 0)
    rest = words[start:]
    return (
        bool(rest)
        and rest[0] in _MODIFIERS
        and not _names_card_number(words[:start], before)
    )


def _names_card_number(prefix: list[str], before: _Said | None) -> bool:
    """Does the prefix end in a card number with its own word ("die 13",
    "Nummer 13", "zweimal die 13")? Then the wish behind it is that dish's own:
    "die 23 ohne Karotten und die 13 mit Allergie" is two positions, each with
    its own wish (docs/24, own test PR #139).

    The same words also point back at portions just named: "zweimal die 13,
    die eine mit Erdnussallergie", "zwei Pho Bo, die zwei ohne Koriander". Such
    a word is an article, a number word or a small number, so only digits
    count, behind die/der/das/den only two or more; a single digit counts
    behind "Nummer" alone. Everything else keeps the old rule and stays
    with the position before, as does a quantity ("die 2 x ohne Koriander").

    The number may point back as well, at what the sentence said before it: a
    dish named by its name ("zwei Pho Bo, die 13 ohne Koriander"), the same
    number ("zweimal die 13, die 13 mit Erdnussallergie") or a count ("zwanzig
    Pho Bo, die 12 ohne Koriander"). So only a sentence that said nothing but
    plain card numbers before (`_read`) opens a position here, and only for a
    number not said yet; anywhere else the part stays with the position
    before, and the sentence asks as it did."""
    if len(prefix) < 2:
        return False
    lead, number = prefix[-2], prefix[-1]
    before = before or _nothing_said()
    if not before.plain:
        return False
    if not number.isdigit() or _digits(number) in before.numbers:
        return False
    return lead in _NUMBER_MARKERS or (lead in _DETERMINERS and len(number) > 1)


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
    return bool(_full_words(part))


def _only_number(part: str) -> bool:
    words = _full_words(part)
    return len(words) == 1 and _is_number(words[0])


def _full_words(part: str) -> list[str]:
    """The words of the part without hesitations and empty words."""
    return [
        w
        for w in _WORD.findall(fold(part))
        if w not in _EMPTY_WORDS and not hesitation(w)
    ]
