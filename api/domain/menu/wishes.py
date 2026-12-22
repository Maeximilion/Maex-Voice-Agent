"""Wish for an item: separate it from the dish and classify it (T-4.10, D8).

"die 23 ohne Karotten" used to find nothing - the wish ran into the search
along with the dish. Here it is cut off and classified before the agent
promises anything:

- `note`: leaving something out ("ohne Karotten", "keine Zwiebeln"). A note
  for the kitchen, without a price.
- `option`: what is on the menu as an option of the dish ("mit Nudeln statt
  Reis"). Group, name, surcharge and reason come from `item_options`,
  never from the model (CLAUDE.md §2 rule 1).
- `allergy`: an allergy of the guest's own is not a wish. It goes to the
  kitchen as a note in fixed wording (E14), without a promise that the dish is
  free of it (CLAUDE.md §9). A question about the allergens of a dish is not
  an own allergy but the allergen path (`get_item_details`).
- `unknown`: everything else. What the menu does not know, the agent does not
  offer on the phone (decision D8, 24.09.2026).
- `open`: not decidable yet - with several hits for the dish or when the
  option is in several groups (`groups`); the agent asks.

An omission together with an addition ("ohne Zwiebeln, dafür mit Nudeln")
never becomes a free note: the addition is an option or unknown, the omission
comes along as `note`. Otherwise the kitchen would get an addition without a
price (review PR #139).

Pure functions without a database.
"""

import re

from api.domain.menu.numberwords import fold, parse_cardinal
from api.schemas.menu import OptionGroup, Wish

# After fold() (ä -> ae).
_REMOVE = frozenset({"ohne", "kein", "keine", "keinen", "keinem"})
_ADD = frozenset({"mit", "extra"})
_INSTEAD = frozenset({"statt", "anstatt"})
_LEAD_FILLER = frozenset({"bitte", "aber", "und", "dann", "dafuer"})
# Connects parts of a wish without wishing for anything itself.
_GLUE = frozenset({"gern", "gerne", "dazu", "noch", "als", "die", "der", "das", "den"})
_ARTICLES = frozenset({"ein", "eine", "einen", "einem", "einer"})
# What a clause about an own allergy begins with, even without a comma before it.
_CLAUSE_OPENERS = frozenset({"ich", "wir", "mein", "meine", "meinem", "meiner"})

_WORD = re.compile(r"[^\W_]+")
_TOKEN = re.compile(r"[^\W_]+|,")
_TRAILING_GLUE = re.compile(
    r"(?:[\s,]+(?:aber|und|dafür|dafuer|dann|bitte))+[\s,]*$", re.IGNORECASE
)
_TRAILING_PLEASE = re.compile(r"[\s,]*bitte[\s.!?]*$", re.IGNORECASE)
# A quantity belongs to the item, never in the note ("zweimal", "2 x").
_TIMES = re.compile(r"[\s,]*\b(\w+?)mal\b", re.IGNORECASE)
_COUNTED = re.compile(r"[\s,]*\b\d+\s*(?:x|portionen?|stück|stueck)\b", re.IGNORECASE)


# Fixed wording of the kitchen note (E14, Maxi 24.09.2026): it is repeated in
# the read-back, never with the promise that the dish is free of it.
ALLERGY_NOTE = "WICHTIG: Keine {ingredient}. Grund: Allergie"
# The ingredients reach up to the next clause: "gegen Erdnuesse und Sesam" are
# two (Codex PR #139, P1), "gegen Sesam und dann noch eine Cola" is one.
# The rest is in the lookahead: this way the search also finds the next phrase
# ("allergisch gegen X und allergisch gegen Y", Codex PR #139, P1).
_REST = r"(?=(.+)$)"
_INGREDIENT = (
    # "ich bin gegen Nuesse allergisch" - without a second "gegen" inside it,
    # otherwise the first phrase would swallow the second.
    re.compile(r"gegen\s+((?:(?!\bgegen\b)[^.;!?])+?)\s+allergisch", re.IGNORECASE),
    # "allergisch gegen Sesam", "Allergie gegen Sellerie"
    re.compile(
        r"(?:allergisch|allergie|unvertr(?:ä|ae)glichkeit|intoleran\w*)\s+"
        r"(?:gegen|auf)\s+" + _REST,
        re.IGNORECASE,
    ),
    # "ich vertrage keine Erdnuesse"
    re.compile(r"vertr(?:a|ä|ae)g\w*\s+(?:keine[nm]?|kein)\s+" + _REST, re.IGNORECASE),
)
# "Erdnussallergie", "Erdnuss-Allergie" and the word stem in "Nuss- und
# Sesamallergie": each one counts, not only the first (Codex PR #139, P1).
_COMPOUND = re.compile(
    r"(\w+?)-?(?:allergie|intoleranz|unvertr(?:ä|ae)glichkeit)"
    r"|(\w+)-(?=\s*(?:,|und|oder|sowie)\s)",
    re.IGNORECASE,
)
# After an "und" or a comma a new clause begins here, no longer an ingredient.
_CLAUSE_WORDS = (
    frozenset(
        {"dann", "noch", "ich", "wir", "bitte", "aber", "dazu", "auch", "ausserdem"}
    )
    | _ARTICLES
    | frozenset({"die", "der", "das", "den", "einmal"})
)
_PIECE = re.compile(r"[^\W_]+|[,.;!?]")
# Not an allergen, only the kind of allergy: "Nahrungsmittelallergie" - then
# "Wogegen?" stays open (review PR #139).
_GENERIC_STEMS = frozenset(
    {"nahrungsmittel", "lebensmittel", "essens", "speise", "kreuz", "kontakt"}
)
# A confirmation after the ingredient ("Sesam, ja genau") ends the list (PR #139).
_AFFIRMATIONS = frozenset({"ja", "genau", "richtig", "stimmt", "sicher"})
# Uncertainty or refusal is not an ingredient: "weiss ich nicht", "nein", "keine
# Ahnung" - then the question stays open (Codex PR #139, P1).
_NO_INGREDIENT = frozenset(
    {"nein", "ja", "nicht", "nichts", "weiss", "ahnung", "egal", "vielleicht"}
    | {"unsicher", "sicher", "genau", "irgendwas", "irgendwelche"}
)


def _words(text: str) -> list[str]:
    return [fold(w) for w in _WORD.findall(text)]


def _is_allergy(word: str) -> bool:
    """An allergy of the guest's own. "Allergene" is the question about the dish
    and belongs in the allergen path, not here (review PR #139)."""
    # "allergiefrei", "allergenfrei": the question about the dish (Codex PR #139).
    if word.startswith("allergen") or word.endswith("frei"):
        return False
    return (
        "allerg" in word
        or "unvertraeglich" in word
        # "Laktoseintoleranz" is allergy talk as in docs/17 (Codex PR #139).
        or "intoleran" in word
        or word.startswith(("vertrag", "vertraeg"))
    )


def _mentions_allergy(words: list[str], i: int) -> bool:
    """Is the word at position i an own allergy? "vertrage" only with a
    negation after it: "ich vertrage keine Erdnuesse", not "ich vertrage
    alles" (review PR #139)."""
    word = words[i]
    if word.startswith(("vertrag", "vertraeg")):
        return any(w in _REMOVE or w == "nicht" for w in words[i + 1 : i + 3])
    return _is_allergy(word)


def _ingredient(text: str) -> str | None:
    """The ingredients as the guest says them: "Erdnussallergie" -> "Erdnuss",
    "allergisch gegen Sesam" -> "Sesam", several in order ("Milch und
    Nuss"). None: not recognizable, ask back."""
    found: list[tuple[int, str]] = []
    for pattern in _INGREDIENT:
        for match in pattern.finditer(text):
            found.append((match.start(1), _until_new_clause(match.group(1))))
    for match in _COMPOUND.finditer(text):
        stem = match.group(1) or match.group(2)
        if fold(stem) in _GENERIC_STEMS:
            continue
        found.append((match.start(), stem))
        if match.group(1):
            found.extend(_stems_before(text[: match.start()]))
    pieces: list[str] = []
    for _, piece in sorted(found):
        if not piece or _NO_INGREDIENT & set(_words(piece)):
            return None
        piece = piece[0].upper() + piece[1:]
        if piece not in pieces:
            pieces.append(piece)
    if not pieces:
        return None
    if len(pieces) == 1:
        return pieces[0]
    return ", ".join(pieces[:-1]) + " und " + pieces[-1]


# Not a word stem of an allergy: what precedes it belongs to the sentence.
_NOT_STEM = (
    _ARTICLES
    | _CLAUSE_WORDS
    | _REMOVE
    | _ADD
    | frozenset({"gegen", "auf", "habe", "hab", "hat", "und", "oder"})
)
_WORD_AT = re.compile(r"[^\W_]+|,")


def _stems_before(head: str) -> list[tuple[int, str]]:
    """The word stems before "...allergie" that the recognition writes without a
    hyphen: "Erdnuss und Sesamallergie", "Milch, Ei und Nussallergie" (Codex
    PR #139, P1). Backwards, one word each behind "und", "oder" or a comma."""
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


# "und auch Sesam", "und noch Sesam": the adverb does not end the list if
# an ingredient follows (Codex PR #139, P1).
_LIST_MODIFIERS = frozenset({"auch", "noch", "zudem", "ausserdem", "zusaetzlich"})


def _ends_list(word: str | None) -> bool:
    """Does a new clause begin with this word after "und" or a comma?"""
    return (
        word is None
        or word in ",.;!?"
        or word in _CLAUSE_WORDS
        or word in ("gegen", "auf")
        or word in _AFFIRMATIONS
        or _is_allergy(word)
        or word.endswith("mal")
        or parse_cardinal(word) is not None
    )


def _until_new_clause(rest: str) -> str:
    """The ingredients up to the next clause, with "und" and commas in between."""
    pieces = _PIECE.findall(rest)
    words = [fold(p) for p in pieces]
    kept: list[str] = []
    skip: set[int] = set()
    for i, piece in enumerate(pieces):
        if i in skip:
            continue
        word = words[i]
        # A further allergy phrase counts on its own, not as an ingredient.
        if piece in ".;!?" or word == "bitte" or _is_allergy(word):
            break
        if piece == "," or word in ("und", "sowie", "oder"):
            nxt = words[i + 1] if i + 1 < len(words) else None
            after = words[i + 2] if i + 2 < len(words) else None
            if nxt in _LIST_MODIFIERS and not _ends_list(after):
                skip.add(i + 1)
                nxt = after
            if _ends_list(nxt):
                break
        kept.append(piece)
    text = ""
    for piece in kept:
        text += piece if piece == "," else f" {piece}"
    return text.strip()


def _adds(words: list[str], i: int) -> bool:
    """Does an addition begin here? "extra" directly after "ohne" belongs to the
    omission: "ohne extra Kaese" is not an addition (Codex PR #139)."""
    if words[i] not in _ADD:
        return False
    return not (words[i] == "extra" and i > 0 and words[i - 1] in _REMOVE)


def _starts(words: list[str]) -> list[int]:
    """Where a wish can begin, in order: at "ohne", "kein", "mit", "extra"; for
    "statt" one word before it; for an allergy at the start of its clause - at
    the comma or, without a comma, at "ich", "wir", "mein" (Codex PR #139).
    After an allergy no further wish begins."""
    starts: list[int] = []
    for i, word in enumerate(words):
        if word in _REMOVE or _adds(words, i):
            starts.append(i)
        elif word in _INSTEAD and i > 0 and words[i - 1] != ",":
            starts.append(i - 1)
        elif _mentions_allergy(words, i):
            comma = max((j for j in range(i) if words[j] == ","), default=-1)
            opener = next(
                (j for j in range(comma + 1, i) if words[j] in _CLAUSE_OPENERS), None
            )
            starts.append(
                opener if opener is not None else comma + 1 if comma >= 0 else i
            )
            break
    return sorted(set(starts))


def wish_candidates(text: str) -> list[tuple[str, str, str]]:
    """Every possible split into dish, wish and its first clause, from the
    front. The search takes the first one whose clause does not belong to the
    name: "Sommerrollen mit Garnelen ohne Koriander" - "mit Garnelen" is the
    name, "ohne Koriander" the wish (Codex PR #139). A quantity in the wish does
    not stay in it ("ohne Zwiebeln, zweimal"), it belongs to the item."""
    tokens = list(_TOKEN.finditer(text))
    words = [fold(t.group()) for t in tokens]
    starts = [i for i in _starts(words) if i > 0]
    candidates = []
    for n, start in enumerate(starts):
        at = tokens[start].start()
        dish = text[:at].strip(" ,.;")
        wish = _clean(text[at:])
        end = tokens[starts[n + 1]].start() if n + 1 < len(starts) else len(text)
        # "mit Salami, aber" - the conjunction before the next wish does not
        # belong to the clause, otherwise it would never hit the name (Codex PR #139).
        segment = _TRAILING_GLUE.sub("", _clean(text[at:end]))
        if dish and wish:
            candidates.append((dish, wish, segment))
    return candidates


def _clean(text: str) -> str:
    return _TRAILING_PLEASE.sub("", _drop_quantity(text)).strip(" ,.;!?")


def _drop_quantity(text: str) -> str:
    """Real quantities only: "zweimal", "einmal", "2 x" - not "normal"."""
    text = _COUNTED.sub("", text)
    return _TIMES.sub(
        lambda m: (
            ""
            if fold(m.group(1)) == "ein" or parse_cardinal(fold(m.group(1))) is not None
            else m.group(0)
        ),
        text,
    )


def classify_wish(text: str, groups: list[OptionGroup]) -> Wish:
    """The wish for a settled dish, against its options."""
    text = _clean(text)
    words = _words(text)
    if any(_mentions_allergy(words, i) for i in range(len(words))):
        ingredient = _ingredient(text)
        if ingredient is None:
            return Wish(text=text, kind="allergy")
        return Wish(
            text=ALLERGY_NOTE.format(ingredient=ingredient),
            kind="allergy",
            ingredient=ingredient,
        )
    lead = next((w for w in words if w not in _LEAD_FILLER), None)
    if lead in _REMOVE:
        removal, addition = _split_addition(text)
        if addition is None:
            return Wish(text=text, kind="note")
        return classify_wish(addition, groups).model_copy(update={"note": removal})
    addition, removal = _split_removal(text)
    if removal is not None:
        # "mit Nudeln ohne Zwiebeln": the option and the note, as the other way
        # round (Codex PR #139). Only a safe option takes the note along.
        wish = classify_wish(addition, groups)
        if wish.kind != "option" or wish.note:
            # The addition is rejected, the omission stays - as in "ohne
            # Zwiebeln, dafuer mit Pommes" (review PR #139).
            return Wish(text=addition, kind="unknown", note=removal)
        return wish.model_copy(update={"text": text, "note": removal})
    # For "Nudeln statt Reis" what precedes "statt" counts.
    cut = next((i for i, w in enumerate(words) if w in _INSTEAD), len(words))
    wanted = set(words[:cut])
    matches = [
        (group, option, used)
        for group in groups
        for option in group.options
        if (used := _names(option.name, group.group, wanted))
    ]
    if not matches:
        return Wish(text=text, kind="unknown")
    if len({option.name for _, option, _ in matches}) == 1 and len(matches) > 1:
        # The same option in two groups (rice as a side and as an extra): never
        # choose ourselves, ask back (review PR #139).
        return Wish(
            text=text,
            kind="open",
            option=matches[0][1].name,
            groups=[group.group for group, _, _ in matches],
        )
    if len(matches) != 1:
        return Wish(text=text, kind="unknown")
    group, option, used = matches[0]
    # What the option does not explain must not silently drop out: "mit Nudeln und
    # Pommes" is not "mit Nudeln" (Codex PR #139).
    if wanted - used - _ADD - _LEAD_FILLER - _GLUE:
        return Wish(text=text, kind="unknown")
    return Wish(
        text=text,
        kind="option",
        group=group.group,
        option=option.name,
        price_delta_cents=option.price_delta_cents,
        reason=option.reason,
    )


def _split_addition(text: str) -> tuple[str, str | None]:
    """ "ohne Zwiebeln, dafür mit Nudeln" -> ("ohne Zwiebeln", "mit Nudeln")."""
    tokens = list(_TOKEN.finditer(text))
    words = [fold(t.group()) for t in tokens]
    at = next(
        (
            i
            for i, w in enumerate(words)
            if i > 0 and (_adds(words, i) or w in _INSTEAD)
        ),
        None,
    )
    if at is None:
        return text, None
    if words[at] in _INSTEAD:
        at -= 1
    removal = text[: tokens[at].start()]
    removal = re.sub(r"[\s,]*(?:dafür|dafuer|aber|und)[\s,]*$", "", removal)
    return removal.strip(" ,.;"), text[tokens[at].start() :].strip(" ,.;")


def _split_removal(text: str) -> tuple[str, str | None]:
    """ "mit Nudeln, aber ohne Zwiebeln" -> ("mit Nudeln", "ohne Zwiebeln")."""
    tokens = list(_TOKEN.finditer(text))
    words = [fold(t.group()) for t in tokens]
    at = next((i for i, w in enumerate(words) if i > 0 and w in _REMOVE), None)
    if at is None:
        return text, None
    addition = text[: tokens[at].start()]
    addition = re.sub(r"[\s,]*(?:dafür|dafuer|aber|und)[\s,]*$", "", addition)
    return addition.strip(" ,.;"), text[tokens[at].start() :].strip(" ,.;")


def _names(option: str, group: str, wanted: set[str]) -> set[str]:
    """The words of the wish that name the option - empty if they do not. As a
    word of its own ("mit Erdnuss") or compounded with the group name
    ("Erdnusssauce" = Erdnuss + Sauce). Not an arbitrary word stem:
    "Reisnudeln" is not the option Reis."""
    words = _words(option)
    if set(words) <= wanted:
        return set(words)
    compound = words[0] + "".join(_words(group)) if len(words) == 1 else None
    return {compound} if compound in wanted else set()


def open_wish(text: str) -> Wish:
    """With several hits: omission and allergy are already settled, an option
    only once the guest has chosen the dish."""
    wish = classify_wish(text, [])
    if wish.kind in ("note", "allergy"):
        return wish
    return Wish(text=_clean(text), kind="open")


# What a clause about an own allergy can start with before the allergy word
# comes: "und einer Sesamallergie", "ich bin gegen Sesam allergisch".
_ALLERGY_LEAD = (
    _ARTICLES
    | _CLAUSE_OPENERS
    | frozenset({"und", "auch", "noch", "habe", "hab", "bin"})
)


def opens_with_allergy(text: str) -> bool:
    """Does the part begin with an own allergy instead of a dish? Then it
    belongs to the item before it (Codex PR #139, P1)."""
    for word in _words(text):
        if word in _ALLERGY_LEAD:
            continue
        return _is_allergy(word) or word == "gegen"
    return False


def has_number(wish: str) -> bool:
    """Is there a number in the wish ("mit 2 Soßen")? Then rule A applies: a
    second number next to the card number is asked about, never cut off as a
    wish. Articles ("ohne eine Zwiebel") do not count."""
    return any(
        w.isdigit() or (w not in _ARTICLES and parse_cardinal(w) is not None)
        for w in _words(wish)
    )


def names_it(name: str, wish: str) -> bool:
    """Does the "wish" belong to the name of the dish? "mit Garnelen" in
    "Sommerrollen mit Garnelen" is not a wish but the name - even with
    punctuation in the name ("Sommerrollen (mit Garnelen)", review PR #139)."""
    words = _words(wish)
    # "ohne Garnelen" never belongs to the name, even if the prawns are in it:
    # it is exactly the note for the kitchen (Codex PR #139).
    lead = next((w for w in words if w not in _LEAD_FILLER), None)
    if lead in _REMOVE:
        return False
    # The clause is in the name like this, including "mit": "extra Garnelen"
    # names the prawns from "Sommerrollen mit Garnelen" but is a wish (Codex PR
    # #139).
    said = [w for w in words if w not in _LEAD_FILLER]
    named = _words(name)
    return bool(said) and any(
        named[i : i + len(said)] == said for i in range(len(named) - len(said) + 1)
    )
