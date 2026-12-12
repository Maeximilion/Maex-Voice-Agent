"""Wunsch zu einer Position: vom Gericht trennen und einordnen (T-4.10, D8).

"die 23 ohne Karotten" fand vorher nichts - der Wunsch lief mit in die Suche.
Hier wird er abgetrennt und eingeordnet, bevor der Agent etwas zusagt:

- `note`: Weglassen ("ohne Karotten", "keine Zwiebeln"). Ein Hinweis fuer die
  Kueche, ohne Preis.
- `option`: was als Option des Gerichts auf der Karte steht ("mit Nudeln statt
  Reis"). Gruppe, Name, Aufpreis und Begruendung kommen aus `item_options`,
  nie vom Modell (CLAUDE.md §2 Regel 1).
- `allergy`: eine eigene Allergie ist kein Wunsch. Sie geht als Hinweis im
  festen Wortlaut an die Kueche (E14), ohne Zusage, dass das Gericht frei davon
  ist (CLAUDE.md §9). Eine Frage nach den Allergenen eines Gerichts ist keine
  eigene Allergie, sondern der Allergenpfad (`get_item_details`).
- `unknown`: alles andere. Was die Karte nicht kennt, bietet der Agent am
  Telefon nicht an (Entscheidung D8, 24.09.2026).
- `open`: noch nicht entscheidbar - bei mehreren Treffern fuer das Gericht oder
  wenn die Option in mehreren Gruppen steht (`groups`); der Agent fragt.

Weglassen zusammen mit einer Zugabe ("ohne Zwiebeln, dafür mit Nudeln") wird
nie zur freien Notiz: die Zugabe ist Option oder unbekannt, das Weglassen kommt
als `note` mit. Sonst bekaeme die Kueche eine Zugabe ohne Preis (Review PR #139).

Reine Funktionen ohne Datenbank.
"""

import re
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterator
from typing import Literal

from api.domain.menu.numberwords import (
    CardFormat,
    canonical_card,
    fold,
    parse_cardinal,
    sole_item_number,
)
from api.domain.menu.pos_convert import SIZE_GROUP
from api.schemas.menu import OptionGroup, OptionOut, Wish, WishOption
from api.schemas.orders import NOTE_MAX

# Nach fold() (ä -> ae).
_REMOVE = frozenset({"ohne", "kein", "keine", "keinen", "keinem"})
_ADD = frozenset({"mit", "extra"})
_INSTEAD = frozenset({"statt", "anstatt"})
# After a removal, what follows these is wished instead: "ohne Huhn, dafür Tofu".
_SWAP = frozenset({"dafuer", "sondern", "lieber", "stattdessen", "anstattdessen"})
_LEAD_FILLER = frozenset({"bitte", "aber", "und", "dann", "dafuer"})
# Verbindet Teile eines Wunsches, ohne selbst etwas zu wuenschen.
_GLUE = frozenset({"gern", "gerne", "dazu", "noch", "als", "die", "der", "das", "den"})
_ARTICLES = frozenset({"ein", "eine", "einen", "einem", "einer"})
# Words a wish may hold besides its options and groups.
_FILL = _ADD | _LEAD_FILLER | _GLUE
# Womit ein Satzteil zur eigenen Allergie beginnt, auch ohne Komma davor.
# "weil", "wegen", "denn": the reason in front of the allergy belongs to its
# clause, not to the wish before it ("ohne Zwiebeln, weil ich ...", #252).
_CLAUSE_OPENERS = frozenset(
    {"ich", "wir", "mein", "meine", "meinem", "meiner", "weil", "wegen", "denn"}
)

_WORD = re.compile(r"[^\W_]+")
_TOKEN = re.compile(r"[^\W_]+|,")
# The patterns below run on what the caller said and must stay linear in its
# length (CodeQL py/polynomial-redos). None of them begins with a repetition: a
# pattern that may start anywhere and begins with `[\s,]*` reads a long run of
# separators again from every character of it. The separators in front of a
# match are taken off by `_separators_start` instead.
#
# "bitte" at the very end, only as a word of its own: "Abbitte" stays.
_PLEASE_AT_END = re.compile(r"\bbitte[\s.!?]*$", re.IGNORECASE)
# Joining words at the end of a part, one after the other ("mit Salami, aber").
_GLUE_WORD = re.compile(r"aber|und|dafür|dafuer|dann|bitte", re.IGNORECASE)
# Eine Menge gehoert zur Position, nie in den Hinweis ("zweimal", "2 x").
_TIMES = re.compile(r"\b(\w+?)mal\b", re.IGNORECASE)
_COUNTED = re.compile(r"\b\d+\s*(?:x|portionen?|stück|stueck)\b", re.IGNORECASE)


# The kitchen note for an allergy the search reads behind a dish, as the
# model writes one (Maxi, 15.11.2026; E14): read back, never with the promise
# that the dish is free of it. Whose allergy it is the model words itself.
ALLERGY_NOTE = "WICHTIG !!! Allergie: {ingredient}"
# Die Zutaten reichen bis zum naechsten Satzteil: "gegen Erdnuesse und Sesam" sind
# zwei (Codex PR #139, P1), "gegen Sesam und dann noch eine Cola" ist eine.
# Der Rest steht im Lookahead: so findet die Suche auch die naechste Wendung
# ("allergisch gegen X und allergisch gegen Y", Codex PR #139, P1).
_REST = r"(?=(.+)$)"
# "ich bin gegen Nuesse allergisch" is read by `_against_allergic`.
_INGREDIENT = (
    # "allergisch gegen Sesam", "Allergie gegen Sellerie"
    re.compile(
        r"(?:allergisch|allergie|unvertr(?:ä|ae)glichkeit|intoleran\w*)\s+"
        r"(?:gegen|auf)\s+" + _REST,
        re.IGNORECASE,
    ),
    # "ich vertrage keine Erdnuesse"
    re.compile(r"vertr(?:a|ä|ae)g\w*\s+(?:keine[nm]?|kein)\s+" + _REST, re.IGNORECASE),
)
# "Erdnussallergie", "Erdnuss-Allergie" und der Wortanfang in "Nuss- und
# Sesamallergie": jede gilt, nicht nur die erste (Codex PR #139, P1).
#
# Read by `_compound_stems`, one word at a time. As a single pattern,
# `(\w+?)-?(?:allergie|...)|(\w+)-(?=\s*(?:,|und|oder|sowie)\s)`, the search
# began again at every letter of a long word (CodeQL py/polynomial-redos).
_ALLERGY_NOUN = re.compile(
    r"allergie|intoleranz|unvertr(?:ä|ae)glichkeit", re.IGNORECASE
)
_LIST_WORD = re.compile(r"(?:,|und|oder|sowie)\s", re.IGNORECASE)
_WORD_RUN = re.compile(r"\w+")
# Nach einem "und" oder Komma beginnt hier ein neuer Satzteil, keine Zutat mehr.
_CLAUSE_WORDS = (
    frozenset(
        {"dann", "noch", "ich", "wir", "bitte", "aber", "dazu", "auch", "ausserdem"}
        # "gegen Nuesse, deshalb die 5": the reason opens the order, not an
        # ingredient (#207, probe of PR #413).
        | {"deshalb", "deswegen", "daher", "darum"}
    )
    | _ARTICLES
    | frozenset({"die", "der", "das", "den", "einmal"})
)
_PIECE = re.compile(r"[^\W_]+|[,.;!?]")
# Kein Allergen, nur die Art der Allergie: "Nahrungsmittelallergie" - dann bleibt
# "Wogegen?" offen (Review PR #139).
_GENERIC_STEMS = frozenset(
    {"nahrungsmittel", "lebensmittel", "essens", "speise", "kreuz", "kontakt"}
)
# Bestaetigung nach der Zutat ("Sesam, ja genau") beendet die Liste (Review PR #139).
_AFFIRMATIONS = frozenset({"ja", "genau", "richtig", "stimmt", "sicher"})
# Unsicherheit oder Ablehnung ist keine Zutat: "weiss ich nicht", "nein", "keine
# Ahnung" - dann bleibt die Frage offen (Codex PR #139, P1).
_NO_INGREDIENT = frozenset(
    {"nein", "ja", "nicht", "nichts", "weiss", "ahnung", "egal", "vielleicht"}
    | {"unsicher", "sicher", "genau", "irgendwas", "irgendwelche"}
)


def _words(text: str) -> list[str]:
    return [fold(w) for w in _WORD.findall(text)]


def _as_statt(words: list[str]) -> list[str]:
    """Every "anstatt" read as "statt", so an option named with one matches a
    wish said with the other (deep review of chain round 4 item 26)."""
    return ["statt" if word in _INSTEAD else word for word in words]


def _tokens(text: str) -> tuple[list[re.Match[str]], list[str]]:
    """The words and commas of `text`, and the same folded."""
    tokens = list(_TOKEN.finditer(text))
    return tokens, [fold(token.group()) for token in tokens]


def _is_allergy(word: str) -> bool:
    """Eine eigene Allergie. "Allergene" ist die Frage nach dem Gericht und
    gehoert in den Allergenpfad, nicht hierher (Review PR #139)."""
    # "allergiefrei", "allergenfrei": die Frage nach dem Gericht (Codex PR #139).
    if word.startswith("allergen") or word.endswith("frei"):
        return False
    return (
        "allerg" in word
        or "unvertraeglich" in word
        # "Laktoseintoleranz" ist Allergie-Rede wie in docs/17 (Codex PR #139).
        or "intoleran" in word
        or word.startswith(("vertrag", "vertraeg"))
    )


def _mentions_allergy(words: list[str], i: int) -> bool:
    """Ist das Wort an Stelle i eine eigene Allergie? "vertrage" nur mit
    Verneinung danach: "ich vertrage keine Erdnuesse", nicht "ich vertrage
    alles" (Review PR #139)."""
    word = words[i]
    if word.startswith(("vertrag", "vertraeg")):
        # "Sesam vertrage ich auch nicht": the negation behind the subject and
        # its adverbs (#361). Its ingredient stands before the verb and is
        # not read, so the guest is asked "Wogegen?" (`_with_allergy`).
        k = i + 1
        if k < len(words) and words[k] in _PRONOUNS:
            k = _skip(words, k + 1, _ADVERBS | {"leider"})
        if any(
            w in _REMOVE or w in ("nicht", "weder")
            for w in [*words[i + 1 : i + 3], *words[k : k + 1]]
        ):
            return True
        # "ich vertrage Erdnüsse gar nicht", "... Kuhmilch und Sahne nicht":
        # the negation at the end of its clause (#670). Its ingredient stays
        # open, so the guest is asked "Wogegen?".
        # Only across the ingredient: a verb, a pronoun or a word that says
        # the guest tolerates it ends the clause ("ich vertrage Erdnüsse gut
        # und möchte nicht scharf essen", Codex PR #718).
        for w in words[i + 1 : i + 8]:
            if w == "nicht":
                return True
            if w == "," or w in _ORDER_VERBS or w in _PRONOUNS or w in _TOLERATES:
                return False
        return False
    return _is_allergy(word)


_TOLERATES = frozenset(
    {"gut", "gern", "gerne", "super", "prima", "problemlos", "alles", "bestens"}
)


def _ingredient(text: str) -> str | None:
    """Die Zutaten, wie der Gast sie sagt: "Erdnussallergie" -> "Erdnuss",
    "allergisch gegen Sesam" -> "Sesam", mehrere in Reihenfolge ("Milch und
    Nuss"). None: nicht erkennbar, nachfragen."""
    text = _without_second_preposition(text)
    found: list[tuple[int, str]] = []
    for pattern in _INGREDIENT:
        for match in pattern.finditer(text):
            found.append((match.start(1), _until_new_clause(match.group(1))))
    for start, rest in _against_allergic(text):
        found.append((start, _until_new_clause(rest)))
    for start, stem, at_noun in _compound_stems(text):
        if fold(stem) in _GENERIC_STEMS:
            continue
        found.append((start, stem))
        if at_noun:
            found.extend(_stems_before(text[:start]))
    pieces: list[str] = []
    for _, piece in sorted(found):
        if not piece or _NOT_A_PIECE & set(_words(piece)):
            return None
        piece = piece[0].upper() + piece[1:]
        if piece not in pieces:
            pieces.append(piece)
    if not pieces or _left_unread(text, pieces):
        return None
    if len(pieces) == 1:
        return pieces[0]
    return ", ".join(pieces[:-1]) + " und " + pieces[-1]


def _left_unread(text: str, pieces: list[str]) -> bool:
    """Would the note leave out part of what the guest named (issue #207,
    PR #361)? Then nothing is noted and the agent asks "Wogegen?"; the
    words the readers above did not take are never read here.

    - An allergy word that names an allergen no reader takes:
      "laktoseintolerant", "Erdnussallergiker".
    - A "gegen" with one word behind the first allergy word that no piece
      holds: "und meine Frau gegen Sesam", "Erdnussallergie. Und gegen
      Sesam".
    - "aber auch" with an item no piece holds: "allergisch gegen Erdnuesse,
      aber auch gegen Sesam".
    - More behind an allergy word that closes its phrase, in its sentence:
      "gegen Erdnuesse allergisch und gegen Sesam", "Erdnussallergie,
      ausserdem gegen Sesam", "Erdnussallergie und Sesam",
      "Erdnussallergie, leider". A bare word counts only behind a word that
      names an allergen: "mit Allergie und Fruehlingsrollen" names a dish.
    - A filler behind the joiner of a list, before more: "Erdnussallergie
      und dann noch Sesam", "gegen Erdnuesse, und dazu auch Sesam", "vertrage
      keine Erdnuesse und dann auch kein Sesam", "und, aeh, Sesam"."""
    tokens, words = _tokens(text)
    if any(
        _allergy_word(word)
        and not _generic(word)
        and _ALLERGY_NOUN.search(word, 1) is None
        for word in words
    ):
        return True
    first = next((i for i, word in enumerate(words) if _is_allergy(word)), len(words))
    read = {word for piece in pieces for word in _words(piece)}

    def unread(k: int) -> bool:
        return (
            k < len(words)
            and words[k] not in read
            and words[k] not in _GOES_ON
            and not _ends_list(words[k])
        )

    def in_sentence(at: int, k: int) -> bool:
        return _SENTENCE_END.search(text, tokens[at].end(), tokens[k].start()) is None

    for i in range(first + 1, len(words) - 1):
        # "und auf Sesam" after "gegen Erdnüsse" lists one more (#670); asked
        # also for "und auf Diät", one question that loses no allergen.
        if (
            (words[i] == "gegen" or (words[i] == "auf" and words[i - 1] == "und"))
            and unread(i + 1)
            and _item_ends(text, tokens, words, i + 1)
        ):
            return True
        # Another person's allergy behind the caller's ("meine Frau gegen
        # Sesam", "mein Mann Sesam") is never noted as the caller's (#670).
        # One with an allergy word of its own is read on its own.
        names_someone = (
            words[i] in _POSSESSIVES and words[i + 1] in _PERSONS | _CHILDREN
        ) or words[i] in _OTHERS
        if names_someone and not any(_allergy_word(w) for w in words[i + 1 :]):
            return True
        if words[i] == "aber" and words[i + 1] in _LIST_MODIFIERS:
            k = _skip(words, i + 1, _LIST_MODIFIERS)
            k += k < len(words) and words[k] in _PREPOSITIONS
            if unread(k) and in_sentence(i, k):
                return True
        # A filler behind the joiner of a list goes on with the list, not
        # with the call (#207). `i - 2` exists: a comma at `i - 1` is never
        # the allergy word at `first`.
        before = words[i - 1 - (words[i - 1] == ",")]
        if words[i] in _LIST_JOINERS and (before in read or _allergy_word(before)):
            k = _skip(words, i + 1, _LIST_FILLERS | _LIST_MODIFIERS | _LIST_JOINERS)
            if _LIST_FILLERS.intersection(words[i + 1 : k]):
                k += k < len(words) and words[k] in _PREPOSITIONS | _KEIN
                if unread(k) and in_sentence(i, k):
                    return True
    last = -1
    for n, word in enumerate(words):
        if not _allergy_word(word):
            continue
        k = n + 1
        comma = k < len(words) and words[k] == ","
        k += comma
        joined = k < len(words) and words[k] in ("und", "sowie", "oder")
        k += joined
        k = _skip(words, k, _LIST_MODIFIERS)
        prep = k < len(words) and words[k] in _PREPOSITIONS
        k += prep
        # Each "gegen" belongs to the next allergy word after it: read back
        # only to the one before, so a long text is not read again for each.
        lo, last = last, n
        if not (joined or comma) or not unread(k) or not in_sentence(n, k):
            continue
        names = (
            not _generic(word)
            # "Erdnuss-Allergie"
            or (n > 0 and text[tokens[n - 1].end() : tokens[n].start()] == "-")
            or _prep_before(words, n, lo) is not None
        )
        if prep or names:
            return True
    return False


# What follows a "gegen" or "auf" that carries on no list of ingredients: a
# time ("und gegen halb sieben", "gegen Abend"), "auf jeden Fall", "auf
# Wiedersehen".
_NOT_LISTED = frozenset(
    {"halb", "viertel", "abend", "mittag", "jeden", "keinen", "alle"}
    | {"wiedersehen", "wiederhoeren"}
)
_LIST_JOINERS = frozenset({",", "und", "sowie", "oder"})


def _without_second_preposition(text: str) -> str:
    """ "gegen Erdnuesse und gegen Sesam" -> "gegen Erdnuesse und Sesam": a
    "gegen" or "auf" that carries on the list of the one before it, so its
    ingredient is read with the others; before, only the first reached the
    kitchen (review of PR #330). Only behind a list that the rules of
    `_until_new_clause` would read on, never before a time ("und gegen 18
    Uhr"). Also "gegen Erdnuesse gegen Sesam", where the ear wrote no comma.
    The second one names one word, and the list ends or goes on right after
    it: "und auf dem Weg zu euch" or "und auf Antibiotika angewiesen" is a
    clause of its own, not an allergen (Codex PR #338)."""
    tokens, words = _tokens(text)
    kept: list[str] = []
    last = 0
    for i in range(1, len(words) - 1):
        follows = words[i + 1]
        if (
            words[i] not in _PREPOSITIONS
            or follows in _NOT_LISTED
            or follows in _NO_INGREDIENT
            or follows in _NEGATION
            or _ends_list(follows)
            or not _item_ends(text, tokens, words, i + 1)
        ):
            continue
        j = i - 1
        while j > 0 and words[j] in _LIST_MODIFIERS:
            j -= 1
        first = next(
            (p for p in range(j - 1, -1, -1) if words[p] in _PREPOSITIONS), None
        )
        listed = [] if first is None else words[first + 1 : j]
        # Not across a full stop: "gegen Erdnuesse. Gegen Sesam bin ich
        # allergisch" is two phrases, each read on its own. And only the
        # same preposition again, as a list repeats it: "gegen Erdnuesse und
        # auf Diaet" is a clause of its own (Codex PR #338).
        if (
            first is None
            or words[first] != words[i]
            or _SENTENCE_END.search(text, tokens[first].end(), tokens[i].start())
        ):
            continue
        joiner = ""
        if words[j] not in _LIST_JOINERS:
            # No joiner at all: only one word between the two, as said.
            if j != i - 1 or first != j - 1 or _ends_list(words[j]):
                continue
            joiner = "und "
        elif not listed or not all(
            w in _LIST_JOINERS or not _ends_list(w) for w in listed
        ):
            continue
        kept.append(text[last : tokens[i].start()] + joiner)
        last = tokens[i + 1].start()
    kept.append(text[last:])
    return "".join(kept)


def _item_ends(
    text: str, tokens: list[re.Match[str]], words: list[str], k: int
) -> bool:
    """Does the list item of one word at `k` end there: at the end, before a
    joiner, a full stop, a word that ends a list, or "danke"?"""
    k += 1
    return (
        k >= len(words)
        or words[k] in _LIST_JOINERS
        or words[k] in _AFTER_DENIAL
        or _ends_list(words[k])
        or _SENTENCE_END.search(text, tokens[k - 1].end(), tokens[k].start())
        is not None
    )


_GEGEN = re.compile(r"gegen", re.IGNORECASE)
_GEGEN_WORD = re.compile(r"\bgegen\b", re.IGNORECASE)
_ALLERGISCH = re.compile(r"allergisch", re.IGNORECASE)
_SPACES = re.compile(r"\s+")
_SENTENCE_END = re.compile(r"[.;!?]")


def _against_allergic(text: str) -> Iterator[tuple[int, str]]:
    """ "ich bin gegen Nuesse allergisch": where each ingredient between "gegen"
    and "allergisch" begins, and the ingredient. It holds no second "gegen",
    or the first phrase would swallow the second, and ends at ".;!?".

    The same matches, in the same order, as the pattern
    `gegen\\s+((?:(?!\\bgegen\\b)[^.;!?])+?)\\s+allergisch` (IGNORECASE),
    which read a long run of spaces again from every character of it (issue
    #252, CodeQL py/polynomial-redos); test_domain_menu_regex_cost.py compares
    the two. Here each run of spaces is read once: the ingredient may end at
    any space of a run that "allergisch" follows, and must end before the
    first stop after "gegen"."""
    # Runs of spaces that "allergisch" follows: start, end, end of "allergisch".
    runs = [
        (run.start(), run.end(), word.end())
        for run in _SPACES.finditer(text)
        if (word := _ALLERGISCH.match(text, run.end()))
    ]
    ends = [end for _, end, _ in runs]
    stops = sorted(
        [found.start() for found in _GEGEN_WORD.finditer(text)]
        + [found.start() for found in _SENTENCE_END.finditer(text)]
    )
    pos = 0
    while (gegen := _GEGEN.search(text, pos)) is not None:
        pos = gegen.start() + 1
        space = _SPACES.match(text, gegen.end())
        if space is None:
            continue
        first = space.end()
        at = bisect_left(stops, first)
        stop = stops[at] if at < len(stops) else len(text)
        # The ingredient takes at least one character, then ends at the first
        # space of a run that "allergisch" follows, at the latest at the stop.
        run = bisect_right(ends, first + 1)
        end = runs[run][0] if run < len(runs) else stop + 1
        if end <= stop:
            yield first, text[first:end]
            pos = runs[run][2]
        elif first - space.start() >= 3 and (word := _ALLERGISCH.match(text, first)):
            # "gegen   allergisch": the pattern backed off into the spaces and
            # took one of them as the ingredient (it reads as none).
            yield first - 2, text[first - 2 : first - 1]
            pos = word.end()


def _compound_stems(text: str) -> Iterator[tuple[int, str, bool]]:
    """The stems of compound allergy words, in order: where each begins, the
    stem, and whether it stands at the allergy noun itself ("Erdnussallergie",
    "Erdnuss-Allergie") or ends in a hyphen that a list carries on ("Nuss- und
    Sesamallergie"). A word is read once: from its beginning, then on from
    behind each allergy noun found in it."""
    pos = end = 0
    while True:
        if pos >= end:
            run = _WORD_RUN.search(text, pos)
            if run is None:
                return
            pos, end = run.span()
        noun = _ALLERGY_NOUN.search(text, pos + 1, end)
        if noun is not None:
            yield pos, text[pos : noun.start()], True
            pos = noun.end()
            continue
        if text.startswith("-", end):
            noun = _ALLERGY_NOUN.match(text, end + 1)
            if noun is not None:
                yield pos, text[pos:end], True
                pos = noun.end()
                continue
            after = end + 1
            while after < len(text) and text[after].isspace():
                after += 1
            if _LIST_WORD.match(text, after) is not None:
                yield pos, text[pos:end], False
        pos = end


# Kein Wortanfang einer Allergie: was davor steht, gehoert zum Satz.
_NOT_STEM = (
    _ARTICLES
    | _CLAUSE_WORDS
    | _REMOVE
    | _ADD
    | frozenset({"gegen", "auf", "habe", "hab", "hat", "und", "oder"})
)
_WORD_AT = re.compile(r"[^\W_]+|,")


def _stems_before(head: str) -> list[tuple[int, str]]:
    """Die Wortanfaenge vor "...allergie", die die Erkennung ohne Bindestrich
    schreibt: "Erdnuss und Sesamallergie", "Milch, Ei und Nussallergie" (Codex
    PR #139, P1). Rueckwaerts, je ein Wort hinter "und", "oder" oder Komma."""
    tokens = list(_WORD_AT.finditer(head))
    stems: list[tuple[int, str]] = []
    i = len(tokens) - 1
    while i >= 1 and fold(tokens[i].group()) in (",", "und", "oder", "sowie"):
        word = tokens[i - 1]
        folded = fold(word.group())
        if (
            folded in _NOT_STEM
            or _is_allergy(folded)
            or parse_cardinal(folded) is not None
        ):
            break
        stems.append((word.start(), word.group()))
        i -= 2
    return stems


# "und auch Sesam", "und noch Sesam": das Beiwort beendet die Liste nicht, wenn
# eine Zutat folgt (Codex PR #139, P1).
_LIST_MODIFIERS = frozenset({"auch", "noch", "zudem", "ausserdem", "zusaetzlich"})
# Words that end a list or go on with the call, but may also stand between a
# joiner and the next allergen: "und dann noch Sesam", "und noch dazu Sesam",
# "und vielleicht auch Sesam", "und, aeh, Sesam", "und alle anderen Nuesse"
# (`_left_unread`, #207).
_LIST_FILLERS = frozenset(
    {"dann", "dazu", "vielleicht", "sicher", "ja", "alle", "andere", "anderen"}
    | {"aeh", "aehm", "oeh", "oehm", "eh", "ehm", "hm", "hmm"}
)
# A word for many things, no ingredient of its own: "gegen vieles", "gegen
# alles Moegliche" (#207). The ingredient stays open and the agent asks.
_NO_SINGLE = frozenset(
    {"vieles", "alles", "verschiedenes", "einiges", "mehreres", "manches"}
    | {"moegliche", "moeglichen", "verschiedene", "unterschiedliches"}
    | {"diverses", "allerlei", "viel", "zeug"}
)
_NOT_A_PIECE = _NO_INGREDIENT | _NO_SINGLE


def _ends_list(word: str | None) -> bool:
    """Beginnt mit diesem Wort nach "und" oder Komma ein neuer Satzteil?"""
    return (
        word is None
        or word in ",.;!?"
        or word in _CLAUSE_WORDS
        or word in ("gegen", "auf")
        # An addition is no ingredient: "allergisch gegen Erdnuesse, mit
        # Nudeln" must not take the noodles into the note unpriced (#252).
        or word in _ADD
        # A verb begins a clause of its own: "gegen Erdnuesse und habe eine
        # Sesamallergie" keeps no "und" in the note (Codex PR #330).
        or word in _DENIAL_VERBS
        or word in _AFFIRMATIONS
        or _is_allergy(word)
        or word.endswith("mal")
        or parse_cardinal(word) is not None
    )


def _until_new_clause(rest: str) -> str:
    """Die Zutaten bis zum naechsten Satzteil, mit "und" und Komma dazwischen."""
    # Read piece by piece up to the end of the clause, not the whole rest:
    # a long text with many allergy phrases is not tokenised again for each
    # of them (own review, #252).
    found = _PIECE.finditer(rest)
    pieces: list[str] = []

    def word_at(i: int) -> str | None:
        while len(pieces) <= i:
            piece = next(found, None)
            if piece is None:
                return None
            pieces.append(piece.group())
        return fold(pieces[i])

    kept: list[str] = []
    skip: set[int] = set()
    i = -1
    while (word := word_at(i := i + 1)) is not None:
        piece = pieces[i]
        if i in skip:
            continue
        # Eine weitere Allergie-Wendung zaehlt fuer sich, nicht als Zutat.
        # Nor is the verb at the end of a clause ("weil ich allergisch gegen
        # Erdnuesse bin", #252).
        if (
            piece in ".;!?"
            or word == "bitte"
            or _is_allergy(word)
            or word in _DENIAL_VERBS
        ):
            break
        if piece == "," or word in ("und", "sowie", "oder"):
            nxt = word_at(i + 1)
            after = word_at(i + 2)
            if nxt in _LIST_MODIFIERS and not _ends_list(after):
                skip.add(i + 1)
                nxt = after
            if _ends_list(nxt):
                break
            # "und moechte bestellen" goes on with the order; "und moechte
            # (auch) keine Zwiebeln" stays in, so the kitchen still reads it.
            at = i + 3 if i + 1 in skip else i + 2
            follows = [word_at(k) for k in range(at, at + 3)]
            if nxt in _ORDER_VERBS and not any(
                w in _REMOVE or w in _NEGATION for w in follows
            ):
                break
        kept.append(piece)
    text = ""
    for piece in kept:
        text += piece if piece == "," else f" {piece}"
    # No comma left at the end: "gegen Erdnuesse, und moechte ...".
    return text.strip().rstrip(",")


def _adds(words: list[str], i: int) -> bool:
    """Beginnt hier eine Zugabe? "extra" direkt nach "ohne" gehoert zum
    Weglassen: "ohne extra Kaese" ist keine Zugabe (Codex PR #139)."""
    if words[i] not in _ADD:
        return False
    return not (words[i] == "extra" and i > 0 and words[i - 1] in _REMOVE)


def _starts(words: list[str]) -> list[int]:
    """Wo ein Wunsch beginnen kann, in Reihenfolge: an "ohne", "kein", "mit",
    "extra"; bei "statt" ein Wort davor; bei einer Allergie am Anfang ihres
    Satzteils - am Komma oder, ohne Komma, bei "ich", "wir", "mein" (Codex PR
    #139). Nach einer Allergie beginnt kein weiterer Wunsch."""
    starts: list[int] = []
    for i, word in enumerate(words):
        if word in _REMOVE or _adds(words, i):
            starts.append(i)
        elif word in _INSTEAD and i > 0 and words[i - 1] != ",":
            starts.append(i - 1)
        elif _mentions_allergy(words, i):
            starts.append(_clause_start(words, i))
            break
    return sorted(set(starts))


def _clause_start(words: list[str], i: int, nearest: bool = False) -> int:
    """Where the clause of the allergy word at `i` begins (`words` with
    commas): at "ich", "wir", "mein", "weil" after the last comma before it,
    or at the "gegen" before it in "gegen Erdnuesse bin ich allergisch", else
    right after that comma, else where its phrase begins. `nearest`: at the
    last such word, not the first ("ohne Zwiebeln fuer meine Frau, ich habe
    ..." keeps "fuer meine Frau" with the removal)."""
    comma = max((j for j in range(i) if words[j] == ","), default=-1)
    openers = [j for j in range(comma + 1, i) if words[j] in _CLAUSE_OPENERS]
    if not openers:
        return comma + 1 if comma >= 0 else _phrase_start(words, i)
    j = openers[-1] if nearest else openers[0]
    if nearest:
        # Back over the words that open the clause with it: "weil ich".
        while j > comma + 1 and words[j - 1] in _OPENING:
            j -= 1
    # "gegen Erdnuesse bin ich (nicht) allergisch": the clause begins at the
    # "gegen" (Codex PR #330).
    prep = _prep_before(words, i, comma)
    return prep if prep is not None and prep < j else j


# Polarity of an allergy (issue #252). A clause that only denies one ("ich
# habe keine Erdnussallergie") gives no allergy. A negation mixed with more
# ("keine Allergie gegen Erdnuesse, aber gegen Sesam") gives an allergy whose
# ingredient is asked for, never one read from the words: the denied one would
# go to the kitchen and the real one could be missing. Strict on purpose,
# anything the grammar below does not know keeps the allergy.
_KEIN = (_REMOVE - {"ohne"}) | {"keiner", "keinerlei"}
# Every word that may deny an allergy word right behind it.
_NEGATION = _KEIN | {"nicht", "weder"}
# Words between a negation and the allergy noun that change nothing about the
# denial: "keine bekannten Allergien" (Codex PR #330).
# "echte" or "richtige" are none: "keine richtige Allergie gegen Nuesse" is
# a reaction to nuts.
_MODIFIERS = frozenset(
    {"bekannte", "bekannten", "bekannter", "bekanntes", "weitere", "weiteren"}
    | {"sonstige", "sonstigen", "andere", "anderen"}
)
_PREPOSITIONS = frozenset({"gegen", "auf"})
# The verb behind a denial in a clause: "weil ich keine Allergie habe".
_DENIAL_VERBS = frozenset({"habe", "hab", "haben", "bin", "sind"})
# Verbs that go on with the order after an allergy, without "ich": "und
# moechte bestellen", "und haette gern die 13" (Codex PR #338). No allergen is
# called so. Not "kann" or "mag": "und kann keine Milch trinken" names one.
_ORDER_VERBS = frozenset(
    {"moechte", "moechten", "haette", "haetten", "will", "wollen", "wuerde"}
    | {"wuerden", "nehme", "nehmen", "bestelle", "bestellen", "hole", "holen"}
    | {"komme", "kommen"}
)
# "Keine Allergien sind mir bekannt"
_DENIAL_TRAIL = _DENIAL_VERBS | {"ich", "wir", "mir", "uns", "bekannt", "ist"}
# Who has the allergy, in "habe ich nicht".
_PRONOUNS = frozenset({"ich", "wir"})
# Between "habe ich" and its "nicht": "habe ich gar nicht".
_ADVERBS = frozenset({"gar", "auch", "eigentlich", "ueberhaupt", "wirklich", "doch"})
# What may stand in front of a denial or an allergy phrase: "ich habe doch gar
# keine Allergie".
_LEAD_WORDS = _DENIAL_VERBS | (
    {"ich", "wir", "auch", "doch", "gar", "ueberhaupt", "eigentlich", "wirklich"}
    | {"also", "aber", "und", "nein", "weil", "wegen", "denn"}
)
# Before a denial only: "Mir ist keine Allergie bekannt". Not before an
# allergy phrase, where "fuer uns" may end a removal.
_DENIAL_LEAD = _LEAD_WORDS | {"mir", "uns", "ist"}
# Words of an allergy phrase in front of its allergy word, when no comma or
# "ich" marks where the phrase begins: "ohne Zwiebeln hab eine Erdnussallergie".
_PHRASE_LEAD = _ARTICLES | _NEGATION | _LEAD_WORDS | {"hat", "ist", "noch"}
# The words that begin a wish.
_WISHED = _REMOVE | _ADD | _INSTEAD
# What may stand around a denial without saying anything of its own: "Nein,
# ich habe keine Allergie", "Doch, keine Allergie". Anything else may name an
# allergen ("Erdnuesse, eine Sesamallergie habe ich nicht"), so the denial is
# not taken.
_FILLERS = (
    _LEAD_WORDS
    | _LEAD_FILLER
    | _ADVERBS
    | {",", "nein", "ja", "naja", "hm", "aeh", "oh", "gut", "okay", "ok", "danke"}
    | {"mir", "uns", "ist"}
)
# What opens an allergy clause together with "ich": "weil ich", "und ich".
_OPENING = _PHRASE_LEAD | _CLAUSE_OPENERS
# Between a denial and the wish after it: "keine Allergie, danke. Ohne ...".
_AFTER_DENIAL = frozenset(
    {",", "danke", "dankeschoen", "nur", "das", "wars", "ist", "alles", "sonst"}
    | {"nichts", "oder", "so"}
)
# What goes on with the call behind an allergy word, not with its list:
# "und gegen 18 Uhr", "und moechte bestellen", ", danke", ", weitere
# Allergien habe ich keine", "und meine Frau" (`_left_unread`).
_GOES_ON = (
    _CLAUSE_OPENERS
    | _NOT_LISTED
    | _NO_INGREDIENT
    | _NEGATION
    | _REMOVE
    | _ORDER_VERBS
    | _AFTER_DENIAL
    | _MODIFIERS
)
# Words around a denial that may carry an allergen of their own.
_MAY_NAME = _PREPOSITIONS | {"nichts"}
# No ingredient in a denied list: "gegen Erdnuesse und Sesam", not "gegen
# Erdnuesse aber Sesam" or "gegen Erdnuesse, Sesam schon".
_NOT_ITEM = (
    _KEIN
    | _PREPOSITIONS
    | _REMOVE
    | _ADD
    | frozenset(
        {",", "nicht", "nichts", "und", "oder", "sowie", "aber", "sondern", "nur"}
    )
)


def _allergy_word(word: str) -> bool:
    """An allergy noun or adjective: "Erdnussallergie", "allergisch",
    "Allergiker", "laktoseintolerant"; not "vertrage", whose negation names
    the allergy ("ich vertrage keine Erdnuesse")."""
    return _is_allergy(word) and not word.startswith(("vertrag", "vertraeg"))


def _negated(words: list[str]) -> bool:
    """Does a negation touch an allergy anywhere in `words` (with commas):
    "keine Erdnussallergie", "nicht allergisch", "nicht gegen", "gegen
    nichts"? Only the closing "sonst keine (weiteren) Allergien" after a named
    allergy does not count: it denies no ingredient and none follows it."""
    for n, word in enumerate(words[:-1]):
        if word in _NEGATION:
            at = _noun_after(words, n + 1, word)
            denies = at < len(words) and _allergy_word(words[at])
            if denies and not _closing(words, n, at):
                return True
        if _allergy_word(word):
            behind = _negation_behind(words, _after_object(words, n + 1))
            closing = _generic(word) and n and words[n - 1] in _MODIFIERS | {"sonst"}
            if behind is not None and not closing:
                return True
        if word in ("nicht", "weder") and words[n + 1] in _PREPOSITIONS:
            return True
        if word in _PREPOSITIONS and (
            words[n + 1] in ("nichts", "gar") or words[n + 1] in _KEIN
        ):
            return True
    return False


def _skip(words: list[str], i: int, allowed: frozenset[str]) -> int:
    while i < len(words) and words[i] in allowed:
        i += 1
    return i


def _negation_behind(words: list[str], i: int) -> int | None:
    """Behind the negation that follows a noun or a list at `i` with its verb:
    "(eine Erdnussallergie) habe ich (gar) nicht", "(Allergien) habe ich
    keine" (Codex PR #330). None when there is none, also for "habe ich nicht
    nur" and for a removal "habe ich keine Erdnuesse"."""
    if not (
        i + 1 < len(words)
        and words[i] in _DENIAL_VERBS
        and words[i + 1] in _PRONOUNS | {"mir", "uns"}
    ):
        return None
    k = _skip(words, i + 2, _ADVERBS)
    if k >= len(words) or words[k] not in _NEGATION:
        return None
    follows = words[k + 1] if k + 1 < len(words) else ""
    if follows == "nur":
        return None
    if words[k] in _KEIN and follows and follows not in _AFTER_DENIAL | _DENIAL_TRAIL:
        return None
    return k + 1


def _prep_before(words: list[str], i: int, lo: int) -> int | None:
    """The "gegen" after `lo` whose ingredients run up to the "allergisch" at
    `i`, also across its verb: "gegen Nuesse allergisch", "gegen Nuesse bin ich
    (nicht) allergisch". Not the "auf" of "Ente auf Thai Art", whose
    "allergisch" has its own "gegen" behind it."""
    if not words[i].startswith("allergisch"):
        return None
    if i + 1 < len(words) and words[i + 1] in _PREPOSITIONS:
        return None
    prep = next((k for k in range(i - 1, lo, -1) if words[k] in _PREPOSITIONS), None)
    listed = None if prep is None else _object_end(words, prep + 1)
    if listed is None:
        return None
    listed = _skip(words, listed, _DENIAL_VERBS | _PRONOUNS | _ADVERBS | {"nicht"})
    return prep if listed == i else None


def _closing(words: list[str], n: int, at: int) -> bool:
    """Is the negation at `n` of the generic word at `at` the closing "sonst
    keine (weiteren) Allergien (bekannt, danke)"? It denies no ingredient and
    none follows it."""
    back = n
    while back > 0 and words[back - 1] in _DENIAL_LEAD:
        back -= 1
    if back == 0 or words[back - 1] not in ("sonst", "ansonsten"):
        return False
    end = _denial_end(words, back)
    return (
        end is not None
        and all(_generic(w) for w in words[back:end] if _allergy_word(w))
        and all(w in _DENIAL_TRAIL or w in _AFTER_DENIAL for w in words[end:])
    )


def _object_end(words: list[str], i: int) -> int | None:
    """After what follows "gegen" or "auf" at `i`: "nichts", "keine Nuesse",
    or a list of ingredients; None if none of them."""
    if i + 1 < len(words) and words[i] == "gar" and words[i + 1] == "nichts":
        return i + 2
    if i < len(words) and words[i] == "nichts":
        return i + 1
    if i < len(words) and words[i] in _KEIN:
        return _list_end(words, i + 1)
    return _list_end(words, i)


def _list_end(words: list[str], i: int) -> int | None:
    """After the ingredients at `i`, one word each, joined by "und" or "oder";
    None if there is none."""

    def item(k: int) -> bool:
        return (
            k < len(words) and words[k] not in _NOT_ITEM and not _is_allergy(words[k])
        )

    if not item(i):
        return None
    i += 1
    while i + 1 < len(words) and words[i] in ("und", "oder") and item(i + 1):
        i += 2
    return i


def _denial_end(words: list[str], i: int) -> int | None:
    """Where the denial that begins at `i` ends: "ich habe keine
    Erdnussallergie", "keine Allergie gegen Erdnuesse", "nicht allergisch",
    "nicht gegen Erdnuesse allergisch", "gegen nichts allergisch", "gegen
    keine Nuesse allergisch", and after the noun: "eine Erdnussallergie habe
    ich nicht", "gegen Erdnuesse bin ich nicht allergisch". None: no such
    denial."""
    while i < len(words) and words[i] in _DENIAL_LEAD:
        i += 1
    word, after = [*words[i : i + 2], "", ""][:2]
    end: int | None = None
    noun = _noun_after(words, i + 1, word)
    if word in _NEGATION and noun < len(words) and _allergy_word(words[noun]):
        end = noun + 1
        # The last allergy word was reached over a bare "und" by a negation
        # that cannot govern it: "keine" governs a second noun ("keine
        # Allergien und Unvertraeglichkeiten gegen Laktose" denies both),
        # never an adjective ("keine Allergie und allergisch auf
        # Erdnuesse"), and "nicht" no noun ("nicht allergisch und
        # Unvertraeglichkeit gegen Laktose"). Only the last counts: "... und
        # keine Intoleranz" negates its own (Codex PR #338).
        bare_und = False
        governor = word
        # The denial goes on only where the next allergy word is denied too:
        # "oder keine Unvertraeglichkeiten", "weder (eine) Allergie noch
        # (eine) Unvertraeglichkeit" (Codex PR #330), or a bare generic word
        # ("keine Allergien und Unvertraeglichkeiten"). Never "und eine
        # Sesamallergie", "oder eine Allergie gegen Sesam", "und weitere
        # Allergien": those name an allergy, and it is asked about.
        while end < len(words) and words[end] in ("und", "oder", "noch"):
            joiner, nxt = words[end], end + 1
            bare = False
            if nxt < len(words) and words[nxt] in _KEIN:
                joiner, nxt = words[nxt], nxt + 1
                nxt = _noun_after(words, nxt, joiner)
                governor = joiner
            elif joiner == "noch":
                nxt = _noun_after(words, nxt, joiner)
            else:
                nxt = _noun_after(words, nxt, joiner)
                # "keine Nussallergie und Allergien gegen Sesam" names sesame.
                if not (
                    nxt < len(words) and _generic(words[nxt]) and _generic(words[noun])
                ):
                    break
                bare = joiner == "und" and not (
                    governor in _KEIN and _allergy_noun(words[nxt])
                )
            if nxt >= len(words) or not _allergy_word(words[nxt]):
                break
            end, bare_und = nxt + 1, bare
        if end < len(words) and words[end] in _PREPOSITIONS:
            if bare_und:
                # "keine Allergie und allergisch gegen Erdnuesse": an
                # ingredient behind a word the negation may not reach is no
                # denial; it is asked about (review of PR #330).
                return None
            end = _list_end(words, end + 1)
    elif word in ("nicht", "weder") and after in _PREPOSITIONS:
        # "nicht gegen Erdnuesse allergisch", "weder gegen Erdnuesse noch
        # gegen Soja allergisch"
        end = _list_end(words, i + 2)
        while (
            end is not None
            and end + 1 < len(words)
            and words[end] == "noch"
            and words[end + 1] in _PREPOSITIONS
        ):
            end = _list_end(words, end + 2)
        if end is not None and end < len(words) and _allergy_word(words[end]):
            end += 1
        else:
            end = None
    elif word in _PREPOSITIONS:
        # "gegen (gar) nichts (bin ich) allergisch", "gegen keine Nuesse
        # allergisch", "gegen Erdnuesse bin ich nicht allergisch" (Codex PR
        # #330)
        listed = _object_end(words, i + 1)
        k = (
            None
            if listed is None
            else _skip(words, listed, _DENIAL_VERBS | _PRONOUNS | _ADVERBS)
        )
        denied = after in ("nichts", "gar") or after in _KEIN
        if k is not None and not denied and k < len(words) and words[k] == "nicht":
            k += 1
            denied = True
        if denied and k is not None and k < len(words) and _allergy_word(words[k]):
            end = k + 1
    else:
        # "eine Erdnussallergie habe ich nicht", "Allergien habe ich keine",
        # "eine Allergie gegen Erdnuesse habe ich nicht" (Codex PR #330)
        noun = i + 1 if word in _ARTICLES else i
        k = noun + 1
        if noun >= len(words) or not _allergy_word(words[noun]):
            pass
        elif (
            k + 1 < len(words)
            and words[k] in _PREPOSITIONS
            and words[k + 1] in ("nichts", "gar")
        ):
            # "allergisch gegen (gar) nichts" (Codex PR #330); not "Allergie
            # gegen keine ...", which may be "keine Ahnung"
            end = _object_end(words, k + 1)
        else:
            end = _negation_behind(words, _after_object(words, k))
    # "Keine Allergie habe ich"
    while end is not None and end < len(words) and words[end] in _DENIAL_TRAIL:
        end += 1
    return end


def _after_object(words: list[str], i: int) -> int:
    """Past "gegen Erdnuesse" at `i`, if it stands there."""
    if i < len(words) and words[i] in _PREPOSITIONS:
        listed = _list_end(words, i + 1)
        return i if listed is None else listed
    return i


def _noun_after(words: list[str], i: int, joiner: str) -> int:
    """Where the allergy word behind `joiner` ("keine", "weder", "noch")
    would stand, from `i`: past an article after "weder" or "noch" ("weder
    eine Allergie"), and past the modifiers ("keine bekannten Allergien")."""
    if joiner in ("weder", "noch") and i < len(words) and words[i] in _ARTICLES:
        i += 1
    while i < len(words) and words[i] in _MODIFIERS:
        i += 1
    return i


# What stands before an allergy word that names no ingredient.
_GENERIC_PREFIXES = _GENERIC_STEMS | {"", "hoch", "schwer", "stark", "sehr", "extrem"}


def _allergy_noun(word: str) -> bool:
    """An allergy noun ("Allergien", "Unvertraeglichkeit", "Intoleranz",
    "Allergiker"), not an adjective ("allergisch", "intolerant")."""
    return word.endswith(
        ("allergie", "allergien", "allergiker", "keit", "keiten", "intoleranz")
    ) or word.endswith("intoleranzen")


def _generic(word: str) -> bool:
    """An allergy word that names no ingredient: "Allergien", "allergisch",
    "Unvertraeglichkeit", "Lebensmittelallergie"; not "Erdnussallergie" or
    "laktoseintolerant". A word without one of the keys counts as naming one,
    the safe side."""
    found = [
        word.find(key)
        for key in ("allerg", "intoleran", "unvertraeglich")
        if key in word
    ]
    return bool(found) and word[: min(found)] in _GENERIC_PREFIXES


def _denial(words: list[str], named: list[int], start: int) -> int | None:
    """Does the allergy phrase at `start` only deny an allergy? Then where a
    wish after it begins (`len(words)` without one); None when it does not."""
    end = _denial_end(words, start)
    if end is None or named[-1] >= end:
        return None
    after = _wish_after(words, end)
    # What is said around the denial must not name an allergen either: no
    # "gegen", "auf" or "nichts" around it ("gegen Sesam schon, aber keine
    # Allergie gegen Nuesse"; "sonst nichts" is fine), and no "vertrage" too
    # far from its "nicht" to be an allergy word ("Laktose vertrage ich
    # ueberhaupt nicht, ich bin aber nicht allergisch").
    if (
        after is None
        or _MAY_NAME & set(words[:start])
        or _MAY_NAME & _but_sonst_nichts(words[after:])
    ):
        return None
    if any(_is_allergy(word) for word in words[:start] + words[after:]):
        return None
    head = words[:start]
    if head and not _WISHED & set(head) and not set(head) <= _FILLERS:
        return None
    return after


def _but_sonst_nichts(words: list[str]) -> set[str]:
    """The words, without the "nichts" of "sonst nichts"."""
    return {
        word
        for n, word in enumerate(words)
        if not (word == "nichts" and n and words[n - 1] == "sonst")
    }


def mentions_allergy(text: str) -> bool:
    """Does the guest speak of an allergy of their own, in the words
    `classify_wish` reads ("Erdnussallergie", "laktoseintolerant", "ich
    vertrage keine Erdnuesse")? Not "Allergene" or "allergiefrei", the
    question about a dish."""
    return bool(_allergy_words(_tokens(_clean(text))[1]))


# Health data that `mentions_allergy` does not read (review of the repo audit
# fix, 27.10.2026): a note and a card may carry neither (#656).
_COELIAC = re.compile(r"[zc](?:ö|oe)liak", re.IGNORECASE)
# "darf kein" as whole words: "bedarf keiner", "darf keiner wissen" are no
# health (#763).
_HEALTH_WORDS = re.compile(
    rf"{_COELIAC.pattern}|reagier\w{{0,30}}\s+auf|\bdarf\s+kein(?:e[nm]?|erlei)?\b|\bmeiden\b",
    re.IGNORECASE,
)


def names_coeliac(text: str) -> bool:
    """ "Zöliakie" in any spelling: the one health word no allergen list holds
    (#763). The others ("darf kein Gluten") name their allergen anyway."""
    return bool(_COELIAC.search(text))


def speaks_of_health(text: str) -> bool:
    """An allergy word, or another word for the guest's health ("Zöliakie",
    "reagiert auf", "darf kein"): the one reader for what a note or a card
    must not carry without L13's question."""
    return mentions_allergy(text) or bool(_HEALTH_WORDS.search(text))


# A note about the guest's health, as the model writes it ("WICHTIG !!! Kunde
# ist allergisch auf Nüsse", "WICHTIG !!! Zöliakie, glutenfrei") and as the
# team types it ("Nussallergie", "Laktoseintoleranz"). One pattern for the
# safety net that wants such a note (`agent/guards.unnoted_allergy`) and for
# the job that deletes it the night after its order (`jobs/retention.py`, L13):
# a note the net lets pass is a note that is deleted. POSIX and Python alike;
# both cases of the umlaut, since whether ~* folds one depends on the locale.
HEALTH_NOTE = (
    "allergi|unvertr(ä|Ä|ae)glich|intoleran|wichtig *!!!"
    # The health words of `speaks_of_health` too: a note "Zöliakie" the model
    # wrote is deleted with the rest (Codex PR #788, P1).
    # The person forms of "vertragen", also with the negation behind
    # ("verträgt Nüsse nicht", #1130 finding 5); "Verträge" and "Vertrages"
    # stay out.
    "|[zc](ö|Ö|oe)liak|reagier|darf kein|meiden"
    "|vertr(ä|Ä|ae)gt|vertragt|vertrage |vertragen |vertrag kein"
)
HEALTH_NOTE_RE = re.compile(HEALTH_NOTE, re.IGNORECASE)


def denies_allergy(text: str) -> bool:
    """Does the guest only deny an allergy of their own ("ich habe keine
    Allergie", "nicht allergisch")? As `classify_wish` decides without the
    dish's options: the allergy words give no allergy."""
    if not mentions_allergy(text):
        return False
    wish = classify_wish(text, [])
    return wish is None or wish.kind != "allergy"


def _denial_phrase(text: str) -> bool:
    """Is the allergy phrase of `text` a denial, whatever is said around it?"""
    _, words = _tokens(_clean(text))
    named = _allergy_words(words)
    return bool(named) and (
        _denial(words, named, _clause_start(words, named[0], nearest=True)) is not None
    )


def _wish_after(words: list[str], i: int) -> int | None:
    """Where a wish begins after a denial that ends at `i`: "ich habe keine
    Allergie, aber bitte ohne Koriander", also after a full stop the words do
    not show. `len(words)` when nothing follows, None when something else
    does: it may name an allergy after all."""
    while i < len(words) and (words[i] in _AFTER_DENIAL or words[i] in _LEAD_FILLER):
        i += 1
    if i == len(words) or words[i] in _REMOVE or _adds(words, i):
        return i
    return None


def _phrase_start(words: list[str], i: int) -> int:
    """Where the allergy phrase of the word at `i` begins when no comma or
    "ich" marks it: back over "keine", "hab eine", "bin", and to the "gegen"
    of "gegen Nuesse allergisch"."""
    prep = _prep_before(words, i, -1)
    if prep is not None:
        i = prep
    # "keine bekannten Allergien", "weder eine bekannte": the modifiers only
    # after a negation, since "Bekannten" may also be a person ("fuer
    # meinen Bekannten").
    j = i
    while j > 0 and words[j - 1] in _MODIFIERS:
        j -= 1
    k = j - 1 if j > 0 and words[j - 1] in _ARTICLES else j
    if j < i and k > 0 and words[k - 1] in _NEGATION:
        i = j
    while i > 0 and words[i - 1] in _PHRASE_LEAD:
        i -= 1
    return i


# Words that join a removal to the allergy before it: ", aber ohne", "also ohne",
# "aber auch keine" (#331).
_CONNECTORS = frozenset(
    {",", "aber", "und", "also", "deshalb", "daher", "dann", "bitte", "dafuer", "auch"}
)
# What joins a removal to what follows it.
_JOINERS = frozenset({",", "und", "oder", "sowie", "aber"})
# What begins after a removal: a new dish ("und die Sommerrollen", "und zwei
# Pho") or the next allergy ("und eine Sesamallergie", "und gegen Sesam").
_AFTER_REMOVAL = _ARTICLES | _PREPOSITIONS | {"die", "der", "das", "den", "noch"}


def _removal_inside(words: list[str], named: list[int]) -> tuple[int, int, int] | None:
    """A removal said after the first allergy word ("allergisch gegen
    Erdnuesse, aber ohne Zwiebeln", Codex PR #330): where its connectors begin,
    where "ohne" stands, and where it ends, at a new dish or allergy or at the
    end. "ohne", or "keine" that an "aber" or "bitte" leads to ("aber keine
    Zwiebeln", "aber bitte keine", #331); a "keine" alone may still belong to
    the allergy ("ich vertrage keine Erdnuesse, keine Mandeln"), and one that
    denies an allergy word leaves out no food ("aber keine weiteren
    Allergien", Codex PR #361)."""
    at = next(
        (
            j
            for j in range(named[0] + 1, len(words))
            if words[j] == "ohne"
            or (
                words[j] in _KEIN
                and _asked_to_leave_out(words, j, named[0])
                and not _denies_allergy_word(words, j)
            )
        ),
        None,
    )
    if at is None:
        return None
    begin = at
    while begin > named[0] + 1 and words[begin - 1] in _CONNECTORS:
        begin -= 1
    # It ends before the phrase of any later allergy word, whatever joins it
    # ("sowie eine Sesamallergie", ". Ich habe auch eine ...", Codex PR #330).
    limit = next((j for j in range(at + 1, len(words)) if _is_allergy(words[j])), None)
    if limit is not None:
        limit = max(_phrase_start(words, limit), at + 1)
        while limit > at + 1 and words[limit - 1] in _JOINERS:
            limit -= 1
    else:
        limit = len(words)
    end = at + 1
    while end < limit:
        follows = words[end + 1] if end + 1 < len(words) else ""
        if words[end] in _JOINERS and (
            follows in _AFTER_REMOVAL
            or _is_allergy(follows)
            or follows.isdigit()
            or parse_cardinal(follows) is not None
        ):
            break
        end += 1
    return begin, at, end


def _asked_to_leave_out(words: list[str], j: int, lo: int) -> bool:
    """Does an "aber" or "bitte" lead to the "keine" at `j` over the
    connectors after `lo`?"""
    k = j - 1
    while k > lo and words[k] in _CONNECTORS:
        if words[k] in ("aber", "bitte"):
            return True
        k -= 1
    return False


def _denies_allergy_word(words: list[str], j: int) -> bool:
    """Does the negation at `j` deny an allergy word: "keine (weiteren)
    Allergien"?"""
    at = _noun_after(words, j + 1, words[j])
    return at < len(words) and _allergy_word(words[at])


def _allergy_words(words: list[str]) -> list[int]:
    """Where the guest names an allergy of their own, as indices into `words`
    (with commas). Judged on the words alone, as `classify_wish` always did:
    "vertrage" looks past a comma for its negation."""
    at = [i for i, word in enumerate(words) if word != ","]
    plain = [words[i] for i in at]
    return [at[n] for n in range(len(plain)) if _mentions_allergy(plain, n)]


def wish_candidates(text: str) -> list[tuple[str, str, str]]:
    """Jede moegliche Trennung in Gericht, Wunsch und dessen ersten Satzteil, von
    vorn. Die Suche nimmt die erste, deren Satzteil nicht zum Namen gehoert:
    "Sommerrollen mit Garnelen ohne Koriander" - "mit Garnelen" ist Name,
    "ohne Koriander" der Wunsch (Codex PR #139). Eine Menge im Wunsch bleibt
    nicht darin ("ohne Zwiebeln, zweimal"), sie gehoert zur Position."""
    tokens, words = _tokens(text)
    starts = [i for i in _starts(words) if i > 0]
    candidates = []
    for n, start in enumerate(starts):
        at = tokens[start].start()
        dish = text[:at].strip(" ,.;")
        wish = _clean(text[at:])
        end = tokens[starts[n + 1]].start() if n + 1 < len(starts) else len(text)
        # "mit Salami, aber" - das Bindewort vor dem naechsten Wunsch gehoert
        # nicht zum Satzteil, sonst traefe es den Namen nie (Codex PR #139).
        segment = _drop_trailing_glue(_clean(text[at:end]))
        if dish and wish:
            candidates.append((dish, wish, segment))
    return candidates


def _is_separator(char: str) -> bool:
    return char == "," or char.isspace()


def _separators_start(text: str, end: int) -> int:
    """Where the run of whitespace and commas in front of `end` begins."""
    while end and _is_separator(text[end - 1]):
        end -= 1
    return end


def _cut_tail(pattern: re.Pattern[str], text: str) -> str:
    """Without what `pattern` finds at the end and the separators in front of it."""
    found = pattern.search(text)
    return text if found is None else text[: _separators_start(text, found.start())]


def _drop_trailing_glue(text: str) -> str:
    """Without the joining words at the end and the separators around them:
    "mit Salami, aber" -> "mit Salami". A word counts only behind a separator;
    read from the end, word by word."""
    end = _separators_start(text, len(text))
    cut = None
    while True:
        word = end
        while word and not _is_separator(text[word - 1]):
            word -= 1
        if word == 0 or _GLUE_WORD.fullmatch(text, word, end) is None:
            break
        cut = end = _separators_start(text, word)
    return text if cut is None else text[:cut]


def _clean(text: str) -> str:
    # Stripped first, so a comma behind "bitte" does not keep it ("bitte,").
    plain = _drop_quantity(text).rstrip(" ,.;!?")
    return _cut_tail(_PLEASE_AT_END, plain).strip(" ,.;!?")


def _is_quantity(word: str) -> bool:
    """ "ein" and number words in front of "mal": "einmal", "zweimal"."""
    return fold(word) == "ein" or parse_cardinal(fold(word)) is not None


def _without(
    pattern: re.Pattern[str], text: str, drop: Callable[[re.Match[str]], bool]
) -> str:
    """Without the matches `drop` says yes to, each with the separators in front."""
    kept: list[str] = []
    last = 0
    for found in pattern.finditer(text):
        if drop(found):
            kept.append(text[last : _separators_start(text, found.start())])
            last = found.end()
    kept.append(text[last:])
    return "".join(kept)


def _drop_quantity(text: str) -> str:
    """Nur echte Mengen: "zweimal", "einmal", "2 x" - nicht "normal". A count
    right behind "mit" or "extra" is the addition's ("mit 2x Ei") and stays,
    so `has_number` asks about it (#671)."""

    def dish_count(found: re.Match[str]) -> bool:
        before = _words(text[: found.start()])
        return not (before and before[-1] in _ADD)

    text = _without(_COUNTED, text, dish_count)
    return _without(
        _TIMES, text, lambda found: _is_quantity(found.group(1)) and dish_count(found)
    )


def classify_wish(text: str, groups: list[OptionGroup]) -> Wish | None:
    """The wish for one dish, judged against its options. None: nothing to
    note, the guest denied an allergy ("ich habe keine Allergie")."""
    text = _clean(text)
    tokens, words = _tokens(text)
    named = _allergy_words(words)
    if named:
        plain = _clean(_without_fillers(text).strip())
        plain_tokens, plain_words = _tokens(plain)
        plain_named = _allergy_words(plain_words)
        # Kept as said when the filler's "kein" made an allergy word
        # ("Laktose vertrage ich, kein Problem, aber Nuesse nicht"), also next
        # to another one that stays (Codex PR #1228).
        if len(plain_named) == len(named):
            text, tokens, words, named = plain, plain_tokens, plain_words, plain_named
        return _with_allergy(text, tokens, words, named, groups)
    return _classify(text, groups)


# A clause that is only a filler ("Keine Ahnung, ich habe eine
# Erdnussallergie", "..., keinen blassen Schimmer, ...") is no removal and no
# allergen, next to an allergy (docs/24, own review of the #252 follow-up).
# Only a clause of its own: "keine Ahnung ob das geht" and "keine Idee
# Knoblauch" are read as before.
# shortcut: closed list; add a word when the call log shows a filler on a note.
_FILLER = re.compile(
    r"\bkein(?:e|en)?\s+(?:blasse[nr]?\s+)?"
    r"(?:ahnung|plan|schimmer|sorge|sorgen|problem)\b",
    re.IGNORECASE,
)
_MARKS = ",.;!?"


def _without_fillers(text: str) -> str:
    """`text` without each `_FILLER` that stands between marks or the ends of
    the text, and the marks behind it. The bounds are checked here, not in the
    pattern, which would start with a repetition (CodeQL py/polynomial-redos)."""
    kept: list[str] = []
    at = 0
    for found in _FILLER.finditer(text):
        before, after = found.start(), found.end()
        while before and text[before - 1].isspace():
            before -= 1
        while after < len(text) and text[after].isspace():
            after += 1
        if (before and text[before - 1] not in _MARKS) or (
            after < len(text) and text[after] not in _MARKS
        ):
            continue
        while after < len(text) and text[after] in _MARKS:
            after += 1
        kept.append(text[at : found.start()])
        at = after
    kept.append(text[at:])
    return " ".join(kept)


def kitchen_note(removal: str | None, allergy: str) -> str:
    """The kitchen note for an allergy and the removal the guest said with it,
    the allergy first as the kitchen reads it (E14): "WICHTIG !!! Allergie:
    Erdnuss. Ohne Zwiebeln". One too long for an order line keeps the
    allergy alone: the removal is the part to lose."""
    if not removal:
        return allergy
    note = f"{allergy}. {removal[0].upper()}{removal[1:]}"
    return note if len(note) <= NOTE_MAX else allergy


def removal_with(wish: Wish) -> str | None:
    """The removal a wish carries: a note itself, the one next to an addition,
    or the one kept next to an allergy, to repeat it to the guest ("Nummer 13
    Pho Bo, ohne Zwiebeln")."""
    if wish.kind == "note":
        return wish.text
    if wish.kind == "option" and wish.option and names_a_removal(wish.option):
        # The register's "Ohne Fleisch" is a removal to the kitchen as well;
        # next to an allergy it stays in the note (shortcut: its deduction is
        # not taken there; take it when the allergy path keeps options).
        return wish.text
    if wish.kind != "allergy" or wish.note:
        return wish.note
    if wish.ingredient is None:
        return None
    allergy = ALLERGY_NOTE.format(ingredient=wish.ingredient) + ". "
    if not wish.text.startswith(allergy):
        return None
    removal = wish.text[len(allergy) :]
    return removal[0].lower() + removal[1:]


# Persons the guest may speak of, so their allergy is no dish name and no plain
# removal: after "mein", "unser" and the like ("meine Frau"), or on their own
# ("ein Freund", "jemand").
# ponytail: closed lists; add the word when the call log shows it.
_POSSESSIVES = frozenset(
    {"mein", "meine", "meinem", "meinen", "meiner", "meines"}
    | {"unser", "unsere", "unserem", "unseren", "unserer", "unseres"}
    | {"sein", "seine", "seinem", "seinen", "seiner", "seines"}
)
_PERSONS = frozenset(
    {"frau", "mann", "ehefrau", "ehemann", "partner", "partnerin", "verlobte"}
    | {"verlobter", "lebensgefaehrte", "lebensgefaehrtin", "mutter", "vater"}
    | {"mama", "papa", "mutti", "eltern", "oma", "opa", "schwester", "bruder"}
    | {"schwager", "schwaegerin", "schwiegermutter", "schwiegervater", "tante"}
    | {"onkel", "cousin", "cousine", "neffe", "nichte", "enkel", "enkelin"}
    | {"nachbar", "nachbarin", "chef", "chefin", "gast", "gaeste", "besuch"}
)
# Persons that are someone else without a possessive in front.
_CHILDREN = frozenset({"sohn", "tochter", "kind", "kinder", "baby"})
_OTHERS = frozenset(
    {"freund", "freundin", "freunde", "kollege", "kollegin", "kollegen"}
    | {"begleitung", "jemand", "jemanden", "jemandem"}
)


def names_someone_else(text: str) -> bool:
    """Does `text` name a person besides the caller ("Meine Frau hat eine
    Sesamallergie", "Mein Sohn")? Word by word, nothing more."""
    return bool(set(_words(text)) & (_PERSONS | _CHILDREN | _OTHERS))


# Where a part of an answer to "Wogegen?" begins: "gegen" or "auf" at the
# start or after "und", "aber", "sondern" ("Ohne Zwiebeln und auf
# Erdnuesse", "Ohne Zwiebeln, aber gegen Erdnuesse", Codex PR #330),
# "gegen" after a comma. An "auf" after a comma still ends the list
# ("Erdnuesse, auf jeden Fall"), and "auf jeden/keinen Fall" is no "auf".
_AGAINST = re.compile(
    r"^\s*(?:gegen|auf(?!\s+(?:jeden|keinen)\s+fall\b))\b|,\s*gegen\b"
    r"|\b(?:und|aber|sondern)\s+(?:gegen|auf(?!\s+(?:jeden|keinen)\s+fall\b))\b",
    re.IGNORECASE,
)
_BUT = re.compile(r"\baber\b", re.IGNORECASE)
# Before a removal in an answer: "Bitte ohne Zwiebeln", "Und ohne Zwiebeln".
_ANSWER_FILLERS = frozenset({"bitte", "aber", "und", "dann", "dafuer"})
# An answer to "Wogegen?" that names nothing: "Keine.", "Gar keine.", "Gegen
# nichts." ("Nein." stays a question: no to what is unclear).
_NOTHING = frozenset(
    {"kein", "keine", "keinen", "keinem", "keiner", "keinerlei", "nichts"}
)
_NOTHING_FILL = frozenset(
    {"gar", "gegen", "auf", "doch", "ueberhaupt", "nein", "danke"}
)


def _withdraws(text: str) -> bool:
    """ "Keine.", "Gar keine.", "Gegen nichts.": no allergy after all."""
    words = set(_words(text))
    return bool(words & _NOTHING) and words <= _NOTHING | _NOTHING_FILL


def _ingredient_answer(text: str) -> tuple[str, str | None]:
    """An answer to "Wogegen?" in its parts: the ingredient, and a removal
    said with it. "Ohne Zwiebeln und gegen Erdnuesse" -> ("Erdnuesse", "Ohne
    Zwiebeln"); "Erdnuesse und gegen Sesam" -> ("Erdnuesse und Sesam", None);
    "Keine Erdnuesse" -> ("Erdnuesse", None)."""
    parts = [part.strip(" ,.") for part in _AGAINST.split(text)]
    parts = [part for part in parts if part]
    # "Bitte ohne Zwiebeln": the removal behind a polite filler (Codex PR #330).
    removals = [
        p
        for p in parts
        if len(parts) > 1
        and [w for w in _words(p) if w not in _ANSWER_FILLERS][:1] == ["ohne"]
    ]
    bare = " und ".join(p for p in parts if p not in removals)
    # "Keine Erdnuesse", also "Ohne Zwiebeln." alone: the ingredient.
    bare = re.sub(r"^\s*(?:keine[nm]?|kein|ohne)\s+", "", bare, flags=re.IGNORECASE)
    return bare, ", ".join(removals) or None


# The parts of a sentence, with what joins them kept.
_PARTS = re.compile(r"(,|\bund\b)", re.IGNORECASE)
# A denial that goes on with what the guest is allergic to: "keine Allergie
# gegen Erdnüsse, aber gegen Sesam", not "aber gegen 19 Uhr" (`_goes_on`).
# A number alone is a time, one with more to it an ingredient ("5-Gewürze-Pulver").
_CLOCK = re.compile(r"\s*\d{1,2}(?:[:.]\d{2})?(?![\w-])")
_TIME_WORDS = frozenset(
    {"halb", "viertel", "morgen", "vormittag", "mittag", "nachmittag", "abend"}
)
_BUT_AGAINST = re.compile(
    r"\b(?:aber|sondern|nur|allerdings|jedoch|außer|ausser|dafür|dafuer)\b"
    r"(?:\s+(?!(?:nicht|nie|niemals|weder|kein\w*)\b)\w+)?\s+gegen\b",
    re.IGNORECASE,
)


def _goes_on(text: str) -> bool:
    """Does anything but a time stand behind `_BUT_AGAINST`? The safe side:
    "gegen 19 Uhr" and "gegen Abend" are none, all else is an allergy to ask
    about."""
    but = _BUT_AGAINST.search(text)
    if but is None:
        return False
    rest = text[but.end() :]
    after = _words(rest)[:2]
    return (
        bool(after)
        and after[0] not in _TIME_WORDS
        and "uhr" not in after
        and _CLOCK.match(rest) is None
    )


# Behind a denial, what may still name an allergen: "keine Allergie gegen
# Erdnüsse, aber Sesam", "keine Allergie, nur Laktose" (#670). Not a wish
# ("aber bitte ohne Zwiebeln") or a dish ("aber die 13").
_YET = frozenset({"aber", "nur", "sondern", "ausser"})
_YET_SKIP = frozenset({"auch", "gegen", "auf", "noch", "eben"})
_YET_NOT = (
    _REMOVE
    | _ADD
    | _ARTICLES
    | _NOT_LISTED
    | frozenset({"bitte", "die", "der", "das", "den", "dem", "gerne", "gern"})
    | frozenset({"nicht", "weder", "nie", "niemals"})
)


def _names_more_after_denial(words: list[str]) -> bool:
    first = next((i for i, w in enumerate(words) if _is_allergy(w)), len(words))
    for i in range(first + 1, len(words) - 1):
        if words[i] in _YET:
            k = _skip(words, i + 1, _YET_SKIP)
            if (
                k < len(words)
                and words[k] != ","
                and not (
                    words[k] in _YET_NOT
                    or words[k] in _ORDER_VERBS
                    # A time ("gegen acht Uhr") names no allergen either, and another
                    # person ("nur meine Frau gegen Sesam") is not read as the
                    # caller's own allergy here (Codex PR #718): as on main.
                    or parse_cardinal(words[k]) is not None
                    or words[k] in _POSSESSIVES
                    or words[k] in _OTHERS
                )
            ):
                return True
    return False


def only_denies(text: str) -> bool:
    """Does the sentence deny an allergy and name none ("Pho Bo, ich habe
    keine Allergie", "Ich habe keine Allergie und moechte Pho Bo zum
    Abholen")? Read on the wish behind the dish, or on every run of
    neighbouring parts with allergy words, each judged whole: split at its
    "und", "keine Allergien und Unvertraeglichkeiten gegen Laktose" would
    leave a part that reads as an intolerance (Codex PR #330, #338). As the
    stand-in model judges it (`sim/scripted_llm.py`)."""
    if _goes_on(text) or _names_more_after_denial(_tokens(text)[1]):
        return False
    clauses = wish_candidates(text)
    if clauses and denies_allergy(clauses[-1][1]):
        return True
    parts = _PARTS.split(text)
    runs: list[list[int]] = []
    for n in range(0, len(parts), 2):
        if mentions_allergy(parts[n]):
            if runs and runs[-1][1] == n - 2:
                runs[-1][1] = n
            else:
                runs.append([n, n])
    return bool(runs) and all(
        denies_allergy("".join(parts[first : last + 1])) for first, last in runs
    )


# Since 15.11.2026 the core reads no answer to "Wogegen?" (Maxi): `names_an_order`,
# `WITHDRAWN` and `which_answer` serve the stand-in model only
# (`sim/scripted_order.py`), kept here beside the parser they read with.
# What an order starts with, never an ingredient ("eine Cola", "Nummer 12").
_ORDER_LEADS = frozenset({"und", "ein", "eine", "einen", "einmal", "nummer", "noch"})


def names_an_order(text: str, card: CardFormat, numbers: frozenset[str]) -> bool:
    """Is the answer to "Wogegen?" an order instead of an ingredient?

    The active menu decides what a card number is, not the import grammar
    (Codex PR #155, P2): `card` is its format, `numbers` its numbers as
    `canonical_card` writes them. "S12" and "Sushi zwölf" are numbers only
    where the menu has the prefix S, so "B12", "Vitamin B12" and the
    additives "E621" and "E 621" stay the ingredient. An order is

    - a sentence that names a number by rule A in the menu's card format
      ("S12", "S zwölf", "Nummer 12", "die 25g", also one the menu lacks or a
      number next to more: "S13", "12 oder 13", "S12 Lachs"),
    - any word that is a number on the menu ("die 12 mit Reis", "Milch und
      S12"), or
    - a sentence that opens like an order ("Eine Cola bitte").

    A number word or a number the menu does not have, next to another word,
    belongs to the ingredient ("Fünf-Gewürze-Pulver", "Zwei Sachen: Milch",
    "Gegen E 621").
    """
    words = re.findall(r"[^\W_]+", text.lower())
    ref, unclear = sole_item_number(text, card)
    return (
        ref is not None
        or unclear
        or any(canonical_card(w) in numbers for w in words)
        or (bool(words) and words[0] in _ORDER_LEADS)
    )


# Words of an answer to "Wogegen?" that is a sentence of its own, not a list
# of ingredients: someone speaks ("glaube ich", "muss ich ueberlegen"), or
# asks the agent to wait.
# ponytail: closed list as `_NO_INGREDIENT`; such an answer that slips
# through is read back with the draft, where the guest hears it.
_NOT_AN_INGREDIENT = frozenset(
    {"ich", "wir", "du", "er", "sie", "es", "man", "mir", "mich", "uns"}
    | {"moment", "augenblick", "sekunde", "warten", "ueberlegen", "nachschauen"}
    # A time or a day goes with the booking, never with an allergen:
    # "Erdnüsse, um 20:00" (Codex PR #368).
    | {"um", "uhr", "heute", "morgen", "uebermorgen", "abend", "mittag", "erst"}
    | {"montag", "dienstag", "mittwoch", "donnerstag", "freitag", "samstag"}
    | {"sonntag", "personen", "leute", "tisch", "statt", "lieber", "spaeter"}
    # Unsure, or no ingredient at all: "Schwer zu sagen.", "Gute Frage.",
    # "Mal sehen.", "Das kommt drauf an.", "Nee.", "Nix." (#207).
    | {"schwer", "schwierig", "sagen", "sage", "frage", "sehen", "schauen"}
    | {"gucken", "kommt", "drauf", "darauf", "sowas", "irgendwie", "kompliziert"}
    | {"nee", "noe", "nix", "ne", "nope", "jo", "joa", "wie", "nochmal"}
    # A sentence, not an ingredient: "Ist das wichtig", "Stimmt das", "Ist gut",
    # the speech engine drops the mark of a question back (audit of 30.10.2026).
    | {"ist", "stimmt", "passt"}
)
# The sentences of a text, for `words_behind_gegen`.
_SENTENCE_END = re.compile(r"[.;!?]")
# Words around an ingredient that name none ("auch", "bitte", "danke").
_NOT_NAMED = (
    _CLAUSE_WORDS | _NOT_AN_INGREDIENT | _NOTHING_FILL | {"und", "oder", "sowie"}
)
# Where the words behind "gegen" end: a time, "nicht", "kein" ("gegen
# sieben", "Gegen nichts.", "auch aber nicht schlimm").
_NAMED_UNTIL = _TIME_WORDS | _NOTHING | {"nicht", "uhr"}


def words_behind_gegen(text: str) -> frozenset[str]:
    """The guest's words behind "gegen" where a clause without a health word
    goes on with an allergy ("Und gegen Kiwi auch.", "Ja, und gegen Kiwi und
    Mango.", the answer "Gegen Kiwi."), casefolded, each word that names
    something (#1120 (a), run G of #1119), and a list behind it over commas
    ("Und gegen Kiwi, Mango und Ananas."). "gegen" counts where an answer
    puts it (`_AGAINST`: at the start, behind "und", "aber", "sondern"), so
    "Pommes gegen Reis" swaps a side. Read up to a time, a number or
    "nicht"/"kein" (`_named_until`); none where one comes first ("Gegen
    sieben.", "gegen Nachmittag", "Gegen nichts."). No reading of whether
    the guest states or denies it ("Und gegen Kiwi nicht mehr." counts, AGENTS.md
    #798): the note carries the guest's words, the safe side (Maxi,
    11.12.2026).
    shortcut: another person in front ("Und meine Tochter gegen Kiwi.") and
    a word like "Rechnung" behind ("Gegen Rechnung.") read wrong; the model
    and the guest's words on the note carry them (docs/24)."""
    found: set[str] = set()
    for sentence in _SENTENCE_END.split(text):
        going = False
        for clause in sentence.split(","):
            if speaks_of_health(clause):
                going = False
                continue
            against = next(
                (m for m in _AGAINST.finditer(clause) if "gegen" in m.group().lower()),
                None,
            )
            if against is None and not going:
                continue
            rest = clause if against is None else clause[against.end() :]
            named = _named_until([w.casefold() for w in _WORD.findall(rest)])
            going = bool(named)
            found.update(named)
    return frozenset(found)


def _named_until(words: list[str]) -> list[str]:
    """The words of `words` that name something, up to the first time,
    number, "nicht" or "kein"."""
    named: list[str] = []
    for word in words:
        folded = fold(word)
        if (
            folded in _NAMED_UNTIL
            or word.isdigit()
            or (folded not in _NOT_NAMED and parse_cardinal(word) is not None)
        ):
            return named
        # "so" in "passt so" names nothing; "Ei" goes by its letter.
        if len(word) > 2 and folded not in _NOT_NAMED:
            named.append(word)
    return named


# Hesitation in front of an answer to "Wogegen?" ("Äh, Erdnüsse", "Ehm.",
# "Mhm."): left out of the ingredient, and an answer of nothing else names
# none (#207). The alternatives share no prefix that repeats.
_HESITATION = re.compile(
    r"^\s*(?:(?:[aäeöou]*h+m*|m+h+m*|tja|also|naja|na|puh|ach(?: so)?)\b[\s,.!?]*)+",
    re.IGNORECASE,
)
# An additive or vitamin code ("E 621", "B12") is an ingredient with digits;
# any other digit in an answer is a time, a date or a quantity.
_CODE = re.compile(r"\b[a-z] ?\d{1,4}\b", re.IGNORECASE)


def _not_an_ingredient(bare: str) -> bool:
    """Does a bare answer to "Wogegen?" say more than its ingredients: a
    speaker, a pause, a time, a day, digits? A number word alone stays with
    the ingredient ("Fünf-Gewürze-Pulver"); "um acht" has its "um"."""
    return bool(_NOT_AN_INGREDIENT & set(_words(bare))) or any(
        char.isdigit() for char in _CODE.sub(" ", bare)
    )


# The answer to "Wogegen?" names no allergy after all.
WITHDRAWN: Literal["withdrawn"] = "withdrawn"


def which_answer(text: str) -> tuple[Wish | Literal["withdrawn"] | None, list[str]]:
    """The answer to "Wogegen sind Sie allergisch?", and the removals said
    with it ("Erdnuesse, aber ohne Zwiebeln"). Read as the stand-in model has
    read it since PR #139 (`sim/scripted_order.py`), so the core and the
    stand-in agree on it (T-11.1). A whole answer ("ich bin gegen Erdnuesse
    allergisch") carries its ingredient itself; only the bare word
    ("Erdnuesse", "gegen Erdnuesse") gets the sentence opening (Codex PR #139,
    P1). `WITHDRAWN` for "Keine.", "Gegen nichts." or "Ich habe doch keine
    Allergie" (#252); the allergy with its ingredient; None when the answer
    gives none, and the question stays open.

    Whether the answer orders something instead ("Eine Cola bitte") is for
    the caller to judge first: what a card number is depends on the menu."""
    text = _HESITATION.sub("", text)
    if not _words(text) or text.rstrip().endswith("?"):
        # "Hm.", "Wie bitte?", "Was?": nothing said yet, or a question back;
        # never a withdrawal (#207).
        return None, []
    wish = classify_wish(text, [])
    # "Keine, aber ohne Zwiebeln": nothing, and a removal (Codex PR #330).
    but = _BUT.search(text)
    nothing = _withdraws(text[: but.start()] if but else text)
    behind = classify_wish(text[but.end() :], []) if but and nothing else None
    if behind is not None and behind.kind == "allergy":
        # "Keine, aber ich bin gegen Sesam allergisch", "Keine, aber meine
        # Frau ...": whose allergy and for which dish is not clear, so the
        # question is asked again (#207, Codex PR #361).
        return None, []
    said: list[str | None] = []
    if wish is None or nothing or (wish.kind != "allergy" and denies_allergy(text)):
        said = [removal_with(behind) if behind is not None else None]
        if wish is not None and not nothing:
            said.append(removal_with(wish))
        return WITHDRAWN, [removal for removal in said if removal]
    if wish.kind != "allergy":
        # "Keine Erdnuesse" would otherwise give "Keine Keine Erdnuesse". A
        # removal said with it is no ingredient ("Ohne Zwiebeln und gegen
        # Erdnuesse"), nor is the "gegen" in front of one (#252).
        bare, removal = _ingredient_answer(text)
        bare = _HESITATION.sub("", bare)  # "Gegen, äh, Erdnüsse"
        said += [removal, wish.note]
        wish = classify_wish(f"allergisch gegen {bare}", [])
        if not bare or _not_an_ingredient(bare):
            # A bare answer is read up to its end: "Moment, da muss ich kurz
            # ueberlegen" would be an allergy against all of it (T-11.1), and
            # "Erdnüsse, um 20:00" one against the time (Codex PR #368).
            wish = None
    if wish is not None:
        said.append(removal_with(wish))
    removals = list(dict.fromkeys(removal for removal in said if removal))
    if wish is None or wish.kind != "allergy" or not wish.ingredient:
        return None, removals
    return wish, removals


def _with_allergy(
    text: str,
    tokens: list[re.Match[str]],
    words: list[str],
    named: list[int],
    groups: list[OptionGroup],
) -> Wish | None:
    """The guest's own allergy, and the wish said before it (issue #252).

    The phrase of the allergy runs to the end of the text, but for a removal
    with "ohne" said after its first allergy word (`_removal_inside`). What
    comes before the phrase is classified on its own. Only removals stay next
    to an allergy: after the allergy on the kitchen note, or in `note` while
    the agent still asks what the allergy is against. An addition next to an
    allergy is not taken (#1119 item M). The ingredient is read from
    the whole text without the removal after it, so a list that begins before
    the phrase keeps all of it ("Milch, Ei und Nussallergie"); a removal said
    right before it may be listed as an allergy too, the safe side.

    Polarity as at `_KEIN`: a phrase that only denies an allergy gives the
    wishes said around it ("ich habe keine Allergie, aber bitte ohne
    Koriander"), None without one; a negation in the phrase mixed with more
    gives an allergy without an ingredient."""
    theirs = _theirs_behind_a_denial(text, groups)
    if theirs is not None:
        return theirs
    start = _clause_start(words, named[0], nearest=True)
    heard = words  # as said: `named` points into it
    # Whose allergy: read in its clause, as said ("ohne Zwiebeln fuer meine
    # Frau und ich habe eine Erdnussallergie" is the caller's own). A clause
    # that names no subject of its own is read from the comma or full stop
    # before its first word, or "er hat eine Nussallergie" would lose the
    # "er" (Codex PR #368).
    # The clause ends at the first comma or sentence end behind the allergy
    # word: "er hat eine Nussallergie, ich möchte Besteck dazu" stays his
    # allergy, the later "ich" is another request (Codex PR #368).
    word_at, word_end = tokens[named[0]].start(), tokens[named[0]].end()
    ends = [i for i in (text.find(mark, word_end) for mark in ",.;!?") if i != -1]
    clause_end = min(ends, default=len(text))
    clause = text[tokens[start].start() : clause_end]
    if not _CLAUSE_OPENERS & set(_words(clause)):
        before = max(text.rfind(mark, 0, word_at) for mark in ",.;!?")
        clause = text[before + 1 : clause_end]
    head = _clean(_drop_trailing_glue(text[: tokens[start].start()]).strip())
    after = _denial(words, named, start)
    if after is not None:
        tail = text[tokens[after].start() :] if after < len(tokens) else ""

        said = _clean(", ".join(part for part in (head, tail) if part))
        if not _WISHED & set(_words(said)):
            return None
        around = _classify(said, groups)
        # A wish the menu does not know may hide an intolerance ("aber mit
        # Gluten habe ich Probleme"): then it is not a plain denial, but the
        # removal said with it stays.
        if around.kind in ("note", "option", "open"):
            return around
        removal = removal_with(around)
    else:
        removal = removal_with(_classify(head, groups)) if head else None
        # A removal after the allergy ("allergisch gegen Erdnuesse, aber ohne
        # Zwiebeln", Codex PR #330) joins the one before it; the allergy is
        # read without it.
        inside = _removal_inside(words, named)
        if inside is not None:
            begin, at, end = inside
            stop = tokens[end].start() if end < len(tokens) else len(text)
            behind = _clean(text[tokens[at].start() : stop])
            removal = (
                ", ".join(
                    r for r in (removal, removal_with(_classify(behind, groups))) if r
                )
                or None
            )
            text = _clean(f"{text[: tokens[begin].start()]} {text[stop:]}")
            words = words[:begin] + words[end:]
    # A negation in front of the phrase ("die Sosse nicht auf den Reis") may
    # name a denied ingredient: then only the phrase is read. A "vertrage"
    # whose ingredient comes before it ("Sesam vertrage ich nicht") is not
    # read at all, so the whole is asked for, or that allergen would be lost.
    ingredient = None
    unread = any(
        heard[i].startswith(("vertrag", "vertraeg"))
        and not (i + 1 < len(heard) and heard[i + 1] in _KEIN)
        for i in named
    )
    if not unread and not _negated(words[start:]):
        ingredient = _ingredient(
            text[tokens[start].start() :] if _negated(words[:start]) else text
        )
    if ingredient is None:
        # The removal waits for "Wogegen?" and goes on the order line as it is
        # when the allergy is withdrawn: one too long for the line is lost, as
        # in `kitchen_note` (#331).
        if removal is None or len(removal) > NOTE_MAX:
            return Wish(text=text, kind="allergy")
        return Wish(
            text=text[tokens[start].start() :],
            kind="allergy",
            note=removal,
        )
    # A plain "kein X" behind the allergy goes to the kitchen as said, with
    # the allergy, as the "gegen" reader already keeps it ("allergisch gegen
    # Erdnuesse, kein Sesam"; Maxi, 12.12.2026).
    known = set(_words(ingredient))
    keins = [c for c in _kein_behind(text) if not set(_words(c)[1:]) <= known]
    longer = ", ".join([ingredient, *keins])
    # The removal said with it stays on the note too (`kitchen_note`).
    room = NOTE_MAX - (len(removal) + 2 if removal else 0)
    if len(ALLERGY_NOTE.format(ingredient=longer)) <= room:
        ingredient = longer
    return Wish(
        text=kitchen_note(removal, ALLERGY_NOTE.format(ingredient=ingredient)),
        kind="allergy",
        ingredient=ingredient,
    )


# The one clause `_theirs_behind_a_denial` reads, after fold(): "nur meine
# Frau gegen Sesam", "aber mein Mann ist gegen Erdnuss allergisch", "meine
# Tochter hat eine Sesamallergie".
_THEIRS = re.compile(
    r"(?:(?:nur|aber|auch|dafuer)\s+)?"
    r"(?:mein|meine|meinem|meinen|meiner|unser|unsere|unserem|unseren|unserer)\s+"
    r"(?P<person>[a-z]+)\s+(?:aber\s+|nur\s+|auch\s+)?"
    r"(?:(?:ist\s+|hat\s+(?:eine\s+)?)?(?:gegen\s+[a-z]+(?:\s+allergisch)?|[a-z]+allergie))"
)


# Words that carry an allergy on in a later clause ("..., ohne Milch und
# gegen Nüsse", "..., ohne Milch wegen ...", "..., und mein Mann ..."): that
# clause is no plain removal (Codex PR #735).
_MAY_GO_ON = (
    frozenset({"gegen", "auf", "wegen", "ich", "wir"}) | _PERSONS | _CHILDREN | _OTHERS
)


# What a plain "kein X" clause behind an allergy may not hold: another
# person or a new clause ("..., kein Sesam, und mein Mann ..."), an order or
# denial verb, a word that names nothing ("keine Ahnung"). No word tells a
# question from a wish here (AGENTS.md, #798): an ingredient question ends as
# the dish's kitchen note anyway (Maxi, 01.12.2026).
_NOT_PLAIN = _MAY_GO_ON | _POSSESSIVES | _ORDER_VERBS | _DENIAL_VERBS | _NOT_A_PIECE
# What the note guard reads as a promise about the dish ("keine Spuren",
# "erdnussfrei", "garantiert"): such a clause is not put on the note.
# shortcut: the stems of `guards._SAFE` and `_ALWAYS`, which the domain may
# not import; keep them in step when the guard learns a new one.
_PROMISE = re.compile(
    r"frei$|^(?:spuren|kontamination|kreuzkontakt|kontakt|garantier|hundertprozent"
    r"|getrennt|unbedenklich|bedenkenlos|eigene)"
)
# Where a "kein X" clause ends: a closing word ("kein Sesam, danke", "...
# das wars"), "bitte", or an addition or swap, which is no word for the
# allergy note: its price would be lost ("kein Sesam und mit Nudeln", Codex
# PR #1232).
_CLAUSE_STOPS = (_AFTER_DENIAL - {"oder"}) | {"bitte"} | _ADD | _INSTEAD | _SWAP
_AND = frozenset({"und", "oder", "sowie"})


def _kein_behind(text: str) -> list[str]:
    """The plain "kein X" clauses said behind the first allergy word, as
    said: "Erdnussallergie, kein Sesam" -> ["kein Sesam"]. Each "kein" is
    judged on its own. It counts only when it opens its clause: behind a
    comma, a sentence end, an allergy word that is not "vertrage" (whose
    object it is), or a clause taken right before it ("kein Sesam und keine
    Mandeln"). Its clause ends at a comma, a sentence end, a closing word, a
    joiner before something new (an article, a number, an allergy phrase,
    another "kein"), as a removal does (`_removal_inside`). One that names
    a person, an allergy word, a number, a promise or nothing is none."""
    tokens, words = _tokens(text)
    named = _allergy_words(words)
    found: list[str] = []
    taken = -1  # where the clause taken last ends
    j = named[0] + 1 if named else len(words)

    def sentence_between(i: int, k: int) -> bool:
        return (
            _SENTENCE_END.search(text, tokens[i].end(), tokens[k].start()) is not None
        )

    while j < len(words):
        if words[j] not in _KEIN:
            j += 1
            continue
        back = j - 1
        while back > named[0] and words[back] in _CONNECTORS:
            back -= 1
        opens = (
            "," in words[back + 1 : j]
            or sentence_between(back, j)
            or back + 1 == taken
            or (back in named and not words[back].startswith(("vertrag", "vertraeg")))
        )
        end, joined, of_allergy = j + 1, False, False
        while end < len(words) and not (
            words[end] == ","
            or words[end] in _CLAUSE_STOPS
            or sentence_between(end - 1, end)
        ):
            # An allergy word in its own words is what the "kein" speaks of
            # ("keine richtige Allergie"); behind a joiner it is a new phrase
            # ("keine Cashews und auch eine Sesamallergie").
            if _is_allergy(words[end]):
                of_allergy = not joined
                end = max(_phrase_start(words, end), j + 1)
                break
            joined |= words[end] in _AND
            follows = words[end + 1] if end + 1 < len(words) else ""
            if words[end] in _AND and (
                follows in _KEIN
                or follows in _AFTER_REMOVAL
                or follows in _CLAUSE_STOPS
                or follows.isdigit()
                or parse_cardinal(follows) is not None
            ):
                break
            end += 1
        while end > j + 1 and words[end - 1] in _AND | _LIST_MODIFIERS:
            end -= 1
        clause = words[j:end]
        noun = _noun_after(words, j + 1, words[j])
        said = text[tokens[j].start() : tokens[end - 1].end()]
        # A clause whose sentence ends in a question mark is left as before.
        mark = _SENTENCE_END.search(text, tokens[j].start())
        if (
            opens
            and (mark is None or mark.group() != "?")
            and not of_allergy
            and noun < end
            and not _NOT_PLAIN & set(clause)
            and not any(
                _allergy_word(w)
                or _PROMISE.search(w)
                or w.isdigit()
                or parse_cardinal(w) is not None
                for w in clause
            )
            and not _FILLER.match(said)
        ):
            found.append(said[0].lower() + said[1:])
            taken = end
        j = end
    return found


def _unglued(clause: str) -> str:
    """The clause without the joining words in front ("und ohne Zwiebeln")."""
    return _LEADING_GLUE.sub("", _clean(clause))


_LEADING_GLUE = re.compile(r"^(?:(?:und|aber|dann|bitte)\s+)+", re.IGNORECASE)


def _theirs_behind_a_denial(text: str, groups: list[OptionGroup]) -> Wish | None:
    """ "Ich habe keine Allergie, nur meine Frau gegen Sesam": the caller
    denies an own allergy, and the clause behind the comma names another
    adult's. That one goes to the kitchen without its reason, whatever the
    caller consents to (#719, L13); a child's is read as if said directly,
    asked about with the caller's consent. A removal said in another clause
    stays next to it. None for anything else, and for anything doubtful (a
    second person, a second "gegen", a denial in the clause), which the
    caller is then asked about.

    Non-recursive: the denial is judged on the words (`_denial_phrase`), not
    by classifying every part in front of a comma again (Codex PR #735)."""
    # One place to look, so the reading stays linear: the comma right behind
    # the first allergy word, judged on that word's own sentence.
    tokens, words = _tokens(text)
    named = _allergy_words(words)
    comma = next(
        (
            tokens[i].start()
            for i in range(named[0] if named else len(words), len(words))
            if words[i] == ","
        ),
        None,
    )
    if comma is None:
        return None
    clauses = text.split(",")
    n = text[:comma].count(",") + 1
    before, behind = text[:comma], clauses[n]
    sentence = _SENTENCE_END.split(before)[-1]
    if not _denial_phrase(sentence):
        return None
    # A whitelist for what is said in front of the denial's own clause and
    # sentence, too: filler and plain removals only ("Nein, ...", "Ohne
    # Zwiebeln und ich habe keine Allergie", Codex PR #735). Anything else may
    # be the caller's own allergy, also in words no reader knows ("Ich habe
    # eine Nussallergie! Ich habe keine andere Allergie, ...", "ich meide
    # Gluten."), and would be lost behind the other one's allergen, or an
    # option that would be dropped ("mit Nudeln"): asked about, as before this
    # reading (review #207, regression of #735).
    start = _clause_start(words, named[0], nearest=True)
    end = max(tokens[start].start(), len(before) - len(sentence))
    head = _clean(_drop_trailing_glue(text[:end]))
    if not _plain_removals(head, groups):
        return None
    # A whitelist, not guards: the clause is one person and one single-word
    # allergen in one of the shapes below, nothing else. Every other form is
    # asked about, as on main; five review rounds found forms that passed
    # guards (Codex PR #735).
    shape = _THEIRS.fullmatch(fold(_clean(behind)))
    if shape is None:
        return None
    person = shape.group("person")
    if person not in _PERSONS | _CHILDREN:
        return None
    ingredient = _ingredient(behind) or _ingredient(f"{behind} allergisch")
    if ingredient is None or " " in ingredient.strip():
        return None
    # Every later clause is a plain removal, or the allergy may go on there
    # ("..., Nüsse und Milch", "..., und mein Mann gegen Nüsse"): then
    # nothing is read, and the caller is asked (Codex PR #735).
    later = [_classify(_unglued(clause), groups) for clause in clauses[n + 1 :]]
    if any(not _is_removal(wish) for wish in later) or any(
        mentions_allergy(clause) or _MAY_GO_ON & set(_words(clause))
        for clause in clauses[n + 1 :]
    ):
        return None
    removals = [
        removal
        for wish in [*([_classify(head, groups)] if head else []), *later]
        if (removal := removal_with(wish))
    ]
    return Wish(
        text=kitchen_note(
            ", ".join(removals) or None, ALLERGY_NOTE.format(ingredient=ingredient)
        ),
        kind="allergy",
        ingredient=ingredient,
    )


def _plain_removals(head: str, groups: list[OptionGroup]) -> bool:
    """Is every clause of `head` filler or a plain removal ("ohne Zwiebeln"),
    with no health word in it?"""
    for clause in _SENTENCE_END.split(head.replace(",", ".")):
        words = [w for w in _words(clause) if w not in _FILLERS]
        if not words:
            continue
        if words[0] not in _REMOVE or not _is_removal(
            _classify(_clean(clause), groups)
        ):
            return False
    return not speaks_of_health(head)


def says_a_removal(text: str) -> bool:
    """Does any word of the text remove ("ohne", "kein", "keine")?"""
    return any(word in _REMOVE for word in _words(text))


def names_a_removal(option: str) -> bool:
    """Does the option's name begin with a removal word, as the register's
    deductions do ("Ohne Fleisch" -1,00 EUR)? It is read back without "mit"."""
    words = _words(option)
    return bool(words) and words[0] in _REMOVE


def _removal_option(text: str, groups: list[OptionGroup]) -> Wish | None:
    """The wish that names an option called with a removal word ("ohne
    Fleisch" for the register's "Ohne Fleisch"), or None. A plain removal
    next to it stays its note (G0 code review #1130 finding 12). Anything
    else is read as before, the removal a note at the full price: next to
    an addition or another wish, and for a name in two groups (docs/24)."""
    tokens, folded = _tokens(text)
    said = [
        (token, word) for token, word in zip(tokens, folded, strict=True) if word != ","
    ]
    found: list[tuple[int, int, OptionGroup, OptionOut]] = []
    for group in groups:
        for option in group.options:
            name = _words(option.name)
            # One word ("Keine", "Ohne") would match every removal said.
            if len(name) < 2 or name[0] not in _REMOVE:
                continue
            n = len(name)
            # Any removal word in front: "kein Fleisch" is "Ohne Fleisch".
            found += [
                (n, i, group, option)
                for i in range(len(said) - n + 1)
                if said[i][1] in _REMOVE
                and [word for _, word in said[i + 1 : i + n]] == name[1:]
            ]
    if not found:
        return None
    # The longest name said wins ("Ohne Fleisch und Fisch" over "Ohne Fleisch").
    n, i, group, option = max(found, key=lambda match: match[0])
    if sum(1 for match in found if match[:2] == (n, i)) > 1:
        return None
    start, end = said[i][0].start(), said[i + n - 1][0].end()
    rest = [
        part
        for part in (text[:start], text[end:])
        if any(w not in _FILL and w not in _THANKS for w in _words(part))
    ]
    note = None
    if rest:
        left = _classify(_clean(_trimmed(rest[0])), groups) if len(rest) == 1 else None
        if left is None or left.kind != "note":
            return None
        note = left.text
    return Wish(
        text=text,
        kind="option",
        group=group.group,
        option=option.name,
        price_delta_cents=option.price_delta_cents,
        reason=option.reason,
        note=note,
    )


# Thanks said with a wish ("ohne Fleisch, danke") wish nothing.
_THANKS = frozenset({"danke", "dankeschoen", "vielen", "dank"})


def _trimmed(part: str) -> str:
    """`part` without joining words and commas at either end ("und ohne
    Zwiebeln" and "ohne Zwiebeln und" -> "ohne Zwiebeln")."""
    tokens, folded = _tokens(part)
    kept = [
        k
        for k, word in enumerate(folded)
        if word != "," and word not in _LEAD_FILLER and word not in _THANKS
    ]
    if not kept:
        return ""
    return part[tokens[kept[0]].start() : tokens[kept[-1]].end()]


def _is_removal(wish: Wish) -> bool:
    """A plain removal: a note, or the register's "Ohne Fleisch" chosen."""
    return wish.kind == "note" or (
        wish.kind == "option"
        and wish.option is not None
        and names_a_removal(wish.option)
    )


def _classify(text: str, groups: list[OptionGroup]) -> Wish:
    """A wish without an allergy in it, `text` already cleaned."""
    removal_option = _removal_option(text, groups)
    if removal_option is not None:
        return removal_option
    words = _words(text)
    lead = next((w for w in words if w not in _LEAD_FILLER), None)
    if lead in _REMOVE:
        split = _split_addition(text)
        if isinstance(split, str):
            # Not understood, and never a free note; the plain removals in
            # front still reach the kitchen.
            return Wish(text=text, kind="unknown", note=split or None)
        left_out, added = split
        if added is None:
            return Wish(text=text, kind="note")
        wish = _classify(_clean(added), groups)
        # A removal behind the addition stays next to the one before it
        # ("ohne Huhn, dafür Tofu, ohne Zwiebeln", Codex PR #720).
        note = ", ".join(n for n in (left_out, wish.note) if n)
        return wish.model_copy(update={"note": note})
    addition, removal = _split_removal(text)
    if removal is not None:
        # "mit Nudeln ohne Zwiebeln": die Option und der Hinweis, wie umgekehrt
        # (Codex PR #139). Nur eine sichere Option nimmt den Hinweis mit.
        wish = _classify(_clean(addition), groups)
        behind = _classify(_clean(removal), groups)
        if not _is_removal(behind):
            # A second addition behind the removal ("mit Nudeln, ohne
            # Zwiebeln, mit Tofu") is never kept in the note, where its price
            # would be lost (#671). Options on both sides of a removal are
            # not joined here, so ask ("mit Huhn und Nudeln, ohne Zwiebeln"
            # carries both).
            return Wish(
                text=f"{addition}, {behind.text}",
                kind="unknown",
                note=behind.note,
            )
        if wish.kind != "option" or wish.note:
            # Die Zugabe wird abgelehnt, das Weglassen bleibt - wie in "ohne
            # Zwiebeln, dafuer mit Pommes" (Review PR #139).
            return Wish(text=addition, kind="unknown", note=removal)
        return wish.model_copy(update={"text": text, "note": removal})
    head = _without_swapped(text, groups)
    if head is None:
        return Wish(text=text, kind="unknown")
    matches = [
        (group, option, used)
        for group in groups
        for option in group.options
        if (used := _names(option.name, group.group, head))
    ]
    if not matches:
        return Wish(text=text, kind="unknown")
    phrases = _group_phrases(head, groups, matches)
    in_phrase = {i for start, end, _ in phrases for i in range(start, end)}
    outside = {word for i, word in enumerate(head) if i not in in_phrase}
    # A word that names a group here is no option as well: "mit Erdnuss als
    # Sauce" next to an extra called Sauce (deep review of #1076).
    matches = [match for match in matches if match[2] <= outside]
    if not matches:
        return Wish(text=text, kind="unknown")
    # Was die Option nicht erklaert, darf nicht still wegfallen: "mit Nudeln und
    # Pommes" ist kein "mit Nudeln" (Codex PR #139). A group word counts only
    # where it names a group ("mit Huhn und extra Fleisch" stays unknown), and
    # the check comes before an option in two groups is asked about ("mit
    # Reis und Pommes", deep review of #1076).
    # Counted by place, not by word: the Reis of "Nudeln statt Reis" explains
    # no second "extra Reis" (Codex PR #1095).
    covered = in_phrase.union(
        *(_spots(option.name, group.group, head) for group, option, _ in matches)
    )
    if any(i not in covered and w not in _FILL for i, w in enumerate(head)):
        return Wish(text=text, kind="unknown")
    named = _named_groups(head, phrases, in_phrase, matches)
    by_name: dict[str, list[tuple[OptionGroup, OptionOut, set[str]]]] = {}
    for match in matches:
        by_name.setdefault(match[1].name, []).append(match)
    chosen = []
    for name, found in by_name.items():
        # The same option in two groups (Reis als Beilage und als Extra) is
        # never chosen by us: only the group the guest named with it settles
        # it (Review and Codex PR #139). A group it does not stand in ("mit
        # Nudeln als Fleisch") is not understood (Codex PR #1076).
        if name in named:
            if not named[name] <= {group.group for group, _, _ in found}:
                return Wish(text=text, kind="unknown")
            found = [m for m in found if m[0].group in named[name]]
        if len(found) > 1:
            if len(by_name) > 1:
                # Asked as a whole, never with half of the wish kept.
                return Wish(text=text, kind="unknown")
            return Wish(
                text=text,
                kind="open",
                option=found[0][1].name,
                groups=[group.group for group, _, _ in found],
            )
        chosen.append(found[0])
    if any(
        group.required
        and group.group != SIZE_GROUP
        and _adds_a_portion(head, _spots(option.name, group.group, head))
        for group, option, _ in chosen
    ):
        # A required group only swaps one choice for another: "mit extra
        # Huhn" is no extra portion (G0 code review #1130 finding 13). For a
        # size "extra groß" is the size.
        return Wish(text=text, kind="unknown")
    said = set().union(*(used for _, _, used in chosen))
    if len({group.group for group, _, _ in chosen}) < len(chosen) or sum(
        len(used) for _, _, used in chosen
    ) > len(said):
        # Two options of one group ("mit Reis und Nudeln"), or two that name
        # the same words ("gebratener Reis" next to Reis): not definite.
        return Wish(text=text, kind="unknown")
    if len(chosen) > 1:
        # Read back in the order the guest said them, not the card's.
        chosen.sort(key=lambda match: min(head.index(word) for word in match[2]))
        return Wish(
            text=text,
            kind="option",
            option=_read_back([option for _, option, _ in chosen]),
            options=[
                WishOption(
                    group=group.group,
                    option=option.name,
                    price_delta_cents=option.price_delta_cents,
                    reason=option.reason,
                )
                for group, option, _ in chosen
            ],
        )
    group, option, _ = chosen[0]
    return Wish(
        text=text,
        kind="option",
        group=group.group,
        option=option.name,
        price_delta_cents=option.price_delta_cents,
        reason=option.reason,
    )


_Match = tuple[OptionGroup, OptionOut, set[str]]

# What may stand between "statt" and the word it swaps out: "statt mit Reis",
# "statt dem Reis".
_SWAP_LEAD = _ADD | _ARTICLES | {"der", "die", "das", "den", "dem", "des"}


def _without_swapped(text: str, groups: list[OptionGroup]) -> list[str] | None:
    """The wished words of `text` without what each "statt" swaps out, or None
    when that is not clear. A "statt" swaps out the one word after it, and
    what follows that word stands apart behind a comma or an option named with
    "statt": "Nudeln statt Reis, Huhn" -> nudeln, huhn. Anything else is asked
    about, never read one way: "Tofu statt Huhn und Spiegelei" may swap out
    both, and "statt gebratenem Reis" or "statt Reis Nudeln" may hide a wished
    word (deep review of chain round 4 item 26). A "statt" inside an option's
    own name stays, so "Nudeln statt Reis" on the card is matched whole."""
    said = _as_statt(_tokens(text)[1])
    named: set[int] = set()
    if _INSTEAD & set(said):
        for group in groups:
            for option in group.options:
                name = _as_statt(_words(option.name))
                if _INSTEAD & set(name):
                    for i in range(len(said) - len(name) + 1):
                        if said[i : i + len(name)] == name:
                            named.update(range(i, i + len(name)))
    kept = []
    i = 0
    while i < len(said):
        if said[i] not in _INSTEAD or i in named:
            if said[i] != ",":
                kept.append(said[i])
            i += 1
            continue
        i += 1
        while i < len(said) and said[i] in _SWAP_LEAD and i not in named:
            i += 1
        if i == len(said) or said[i] == "," or i in named:
            return None
        i += 1
        if i < len(said) and said[i] != "," and i not in named:
            return None
    return kept


def _group_phrases(
    words: list[str], groups: list[OptionGroup], matches: list[_Match]
) -> list[tuple[int, int, str]]:
    """Where the wish names a group, as (start, end, group): its whole name
    right after "als" ("Reis als Beilage") or right after a word of an option
    ("Erdnuss Sauce"); a name that adds or glues ("Extra", "Dazu") only after
    "als", since "extra Huhn" adds. The longest name wins ("als warme
    Beilage"), and a group without a word is never named (deep review of
    #1076)."""
    names = sorted(
        ((tuple(_words(group.group)), group.group) for group in groups),
        key=lambda name: -len(name[0]),
    )
    phrases = []
    i = 0
    while i < len(words):
        for said, group in names:
            end = i + len(said)
            if not said or tuple(words[i:end]) != said:
                continue
            after_option = i > 0 and any(
                words[i - 1] in used and words[i] not in used for _, _, used in matches
            )
            if (i > 0 and words[i - 1] == "als") or (
                after_option and not set(said) & _FILL
            ):
                phrases.append((i, end, group))
                i = end - 1
                break
        i += 1
    return phrases


def _named_groups(
    words: list[str],
    phrases: list[tuple[int, int, str]],
    in_phrase: set[int],
    matches: list[_Match],
) -> dict[str, set[str]]:
    """The groups each option is named with: a group named belongs to the
    nearest option said before it, else to the one after it. "mit Huhn als
    Beilage und Nudeln als Fleisch" names each option with the other's group
    (Codex PR #1076)."""
    at = sorted(
        (i, option.name)
        for i, word in enumerate(words)
        if i not in in_phrase
        for _, option, used in matches
        if word in used
    )
    named: dict[str, set[str]] = {}
    for start, end, group in phrases:
        before = [name for i, name in at if i < start]
        owner = before[-1] if before else next(name for i, name in at if i >= end)
        named.setdefault(owner, set()).add(group)
    return named


def _read_back(options: list[OptionOut]) -> str:
    """Two or more options as the guest hears them, each with its own delta:
    "Huhn, 1 Euro günstiger, und Nudeln, 3 Euro Aufpreis". A sum would hide a
    surcharge behind a cheaper option (deep review of #1076)."""
    # Import here: ordering imports search, which imports this module.
    from api.domain.ordering.readback import spoken_euro

    parts = []
    for option in options:
        delta = option.price_delta_cents
        if delta > 0:
            parts.append(f"{option.name}, {spoken_euro(delta)} Aufpreis")
        elif delta < 0:
            parts.append(f"{option.name}, {spoken_euro(-delta)} günstiger")
        else:
            parts.append(option.name)
    priced = any(option.price_delta_cents for option in options[:-1])
    return f"{', '.join(parts[:-1])}{', und ' if priced else ' und '}{parts[-1]}"


def _split_addition(text: str) -> tuple[str, str | None] | str:
    """ "ohne Zwiebeln, dafür mit Nudeln" -> ("ohne Zwiebeln", "mit Nudeln").
    When the addition in front of a "statt" has no clear start, only the plain
    removals before it: "ohne Zwiebeln, Tofu und Nudeln statt Reis" -> "ohne
    Zwiebeln"."""
    tokens, words = _tokens(text)
    at = next(
        (
            i
            for i, w in enumerate(words)
            if i > 0 and (_adds(words, i) or w in _INSTEAD or _swaps(words, i))
        ),
        None,
    )
    if at is None:
        return text, None
    begin = at + 1 if words[at] in _SWAP else at
    if words[at] in _INSTEAD:
        at = begin = at - 1
        # A removal word right in front turns the swap down: "keine Nudeln
        # statt Reis".
        end = at - 1 if at and words[at - 1] in _REMOVE else at
        spans = _comma_parts(words[:end])
        # Without a comma the removal runs into the swap, and its removal word
        # may turn the swap down: "keine zusätzlichen Nudeln statt Reis"
        # (Codex PR #1095). That part is asked about whole, never a note.
        runs_in = 0 < at == end and words[at - 1] not in {",", *_LISTING}
        if (
            end < at
            or not spans
            or runs_in
            or words[at - 1] in _LISTING
            or not _removes(words[spans[-1][0] : spans[-1][1] + 1])
        ):
            return ", ".join(
                _without_glue(text[tokens[i].start() : tokens[j].end()])
                for i, j in (spans[:-1] if runs_in else spans)
                if _removes(words[i : j + 1])
            )
    removal = _without_glue(text[: tokens[at].start()])
    return removal, text[tokens[begin].start() :].strip(" ,.;")


# The addition in front of a "statt" is taken to begin one word before it, so
# what stands before that word must be plain removals: "ohne Zwiebeln, Nudeln
# statt Reis". Not when it names nothing to leave out ("ohne statt Reis"), when
# a removal word turns the swap down ("ohne Zwiebeln, keine Nudeln statt
# Reis"), when a list runs into that word ("ohne Zwiebeln, Tofu und Nudeln
# statt Reis") or when its last part has no removal word ("ohne Zwiebeln,
# Tofu, Nudeln statt Reis"); deep review of chain round 4 item 26.
_LISTING = frozenset({"und", "oder", "sowie"})


def _comma_parts(words: list[str]) -> list[tuple[int, int]]:
    """First and last index of each part between commas, empty ones left out."""
    parts = []
    start = 0
    for i, word in enumerate([*words, ","]):
        if word == ",":
            if i > start:
                parts.append((start, i - 1))
            start = i + 1
    return parts


def _removes(part: list[str]) -> bool:
    """A part that leaves something out: a removal word and a word it names."""
    said = set(part)
    return bool(_REMOVE & said and said - _REMOVE - _LEAD_FILLER - _LISTING)


# What may stand at either end of such a part besides whitespace.
_PART_END = " ,.;!?"


def _without_glue(part: str) -> str:
    """The part of a wish in front of the next one, without the joining words
    at its end, each a word of its own: "ohne Zwiebeln, aber bitte" and "ohne
    Zwiebeln und. Aber" -> "ohne Zwiebeln", "ohne Hund" stays (docs/HISTORY.md).
    One end index walks back and the part is cut once, so a long chain of
    joining words costs linear time, not a copy per word (Codex PR #1025)."""
    part = part.lstrip(_PART_END)
    end = len(part)
    while True:
        while end and (part[end - 1] in _PART_END or part[end - 1].isspace()):
            end -= 1
        word = end
        while word and not _is_separator(part[word - 1]):
            word -= 1
        if word == 0 or _GLUE_WORD.fullmatch(part, word, end) is None:
            return part[:end]
        end = word


def _swaps(words: list[str], i: int) -> bool:
    """ "dafür", "sondern" or "lieber" with a word after it (#671)."""
    return words[i] in _SWAP and any(w != "," for w in words[i + 1 :])


def _split_removal(text: str) -> tuple[str, str | None]:
    """ "mit Nudeln, aber ohne Zwiebeln" -> ("mit Nudeln", "ohne Zwiebeln")."""
    tokens, words = _tokens(text)
    at = next((i for i, w in enumerate(words) if i > 0 and w in _REMOVE), None)
    if at is None:
        return text, None
    addition = _without_glue(text[: tokens[at].start()])
    return addition, text[tokens[at].start() :].strip(" ,.;")


def _names(option: str, group: str, said: list[str]) -> set[str]:
    """Die Woerter des Wunsches, die die Option nennen - leer, wenn sie es nicht
    tun. Als eigenes Wort ("mit Erdnuss") oder zusammengesetzt mit dem
    Gruppennamen ("Erdnusssauce" = Erdnuss + Sauce). Kein beliebiger
    Wortanfang: "Reisnudeln" ist nicht die Option Reis. The words of a longer
    name stand together: "mit gebratener Ente und Reis" is no "gebratener
    Reis" (sweep of the #1076 deep review)."""
    words = _as_statt(_words(option))
    if any(said[i : i + len(words)] == words for i in range(len(said))):
        return set(words)
    compound = words[0] + "".join(_words(group)) if len(words) == 1 else None
    return {compound} if compound in said else set()


def _adds_a_portion(said: list[str], spots: set[int]) -> bool:
    """Is the option at `spots` wished on top: "extra Huhn", "noch Huhn
    dazu"? An "extra" inside the option's own name is part of `spots`."""
    if not spots:
        return False
    at = min(spots)
    before = said[at - 1] if at > 0 else None
    return before == "extra" or (before == "noch" and "dazu" in said[at:])


def _spots(option: str, group: str, said: list[str]) -> set[int]:
    """Where in `said` the option is named, as `_names` finds it: every run of
    its words, else every compound with the group name."""
    words = _as_statt(_words(option))
    n = len(words)
    runs = {
        j for i in range(len(said)) if said[i : i + n] == words for j in range(i, i + n)
    }
    if runs or n != 1:
        return runs
    compound = words[0] + "".join(_words(group))
    return {i for i, word in enumerate(said) if word == compound}


def open_wish(text: str) -> Wish | None:
    """With several hits: a removal and an allergy are settled already, an
    option only once the guest has chosen the dish. None: a denied allergy and
    nothing else, no wish."""
    wish = classify_wish(text, [])
    if wish is None or wish.kind == "note":
        return wish
    # A denial next to an addition is decided with the options of the dish
    # ("mit Nudeln, ich habe keine Allergie"): until then it is open.
    if wish.kind == "allergy" and not _denial_phrase(text):
        return wish
    return Wish(text=_clean(text), kind="open")


# Womit ein Satzteil zur eigenen Allergie anfangen kann, bevor das Allergie-Wort
# kommt: "und einer Sesamallergie", "ich bin gegen Sesam allergisch".
_ALLERGY_LEAD = (
    _ARTICLES
    | _CLAUSE_OPENERS
    | frozenset({"und", "auch", "noch", "habe", "hab", "bin"})
)


def opens_with_allergy(text: str) -> bool:
    """Beginnt der Teil mit einer eigenen Allergie statt mit einem Gericht?
    Dann gehoert er zur Position davor (Codex PR #139, P1)."""
    for word in _words(text):
        if word in _ALLERGY_LEAD:
            continue
        return _is_allergy(word) or word == "gegen"
    return False


def is_wish_word(word: str) -> bool:
    """Does the word open or join a wish ("ohne", "mit", "aber")? A count in
    front of a dish skips no such word (#1110)."""
    return fold(word) in _REMOVE | _ADD | _INSTEAD | _SWAP | _LEAD_FILLER


def opens_a_wish(word: str) -> bool:
    """Does the word open what a wish adds, removes or swaps ("mit", "ohne",
    "statt")? After a full stop such a word starts a further wish, not an
    order ("Und ohne Zwiebeln.", #1170)."""
    return fold(word) in _REMOVE | _ADD | _INSTEAD


def has_number(wish: str) -> bool:
    """Steht eine Zahl im Wunsch ("mit 2 Soßen")? Dann gilt Regel A: eine zweite
    Zahl neben der Nummer wird nachgefragt, nie als Wunsch abgetrennt. Artikel
    ("ohne eine Zwiebel") zaehlen nicht; "2x" and "zweimal" do (#671)."""
    if _COUNTED.search(wish) or any(
        _is_quantity(found.group(1)) for found in _TIMES.finditer(wish)
    ):
        return True
    return any(
        w.isdigit() or (w not in _ARTICLES and parse_cardinal(w) is not None)
        for w in _words(wish)
    )


def names_it(name: str, wish: str) -> bool:
    """Gehoert der "Wunsch" zum Namen des Gerichts? "mit Garnelen" in
    "Sommerrollen mit Garnelen" ist kein Wunsch, sondern der Name - auch mit
    Satzzeichen im Namen ("Sommerrollen (mit Garnelen)", Review PR #139)."""
    words = _words(wish)
    # "ohne Garnelen" gehoert nie zum Namen, auch wenn die Garnelen darin stehen:
    # es ist genau der Hinweis fuer die Kueche (Codex PR #139).
    lead = next((w for w in words if w not in _LEAD_FILLER), None)
    if lead in _REMOVE:
        return False
    # Der Satzteil steht so im Namen, samt "mit": "extra Garnelen" nennt die
    # Garnelen aus "Sommerrollen mit Garnelen", ist aber ein Wunsch (Codex PR
    # #139).
    said = [w for w in words if w not in _LEAD_FILLER]
    # The same words dropped from the name: "mit Pommes und Salat" is the name
    # "Schnitzel mit Pommes und Salat" (#1110 deep review).
    named = [w for w in _words(name) if w not in _LEAD_FILLER]
    return bool(said) and any(
        named[i : i + len(said)] == said for i in range(len(named) - len(said) + 1)
    )
