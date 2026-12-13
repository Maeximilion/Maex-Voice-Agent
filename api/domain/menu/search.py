"""search_menu: from what was said to the menu_item_id (docs/04 §search_menu, T-4.3).

The resolution order from docs/04, strictly in this order:

1. Number -> exact hit on the card number (`exact_number`), but only if the
   whole sentence is exactly one number (rule A, numberwords.
   sole_item_number). If there is more next to it - a second number, a name,
   "oder" - that is `ambiguous`, asking for the one number. If the guest names
   a number that does not exist, that is `not_found`; the search then does not
   fall back to similar names (CLAUDE.md §2 rule 2).
2. Exact alias (`alias`). If the same alias is attached to several dishes,
   that is `ambiguous` - the importer warned about it, the search asks back.
3. Fuzzy over name and aliases (pg_trgm): exactly one hit above the high
   threshold -> `fuzzy_single`; otherwise all above the low one -> `ambiguous`
   with at most three suggestions; none -> `not_found`.

Only active dishes are searched. Sold-out ones come back with `sold_out: true`
and a sentence: the agent should say it is out today instead of acting as if
the dish did not exist.

The fuzzy search runs in two steps: first a prefilter with the operators `%`
and `<%`, which uses the GIN indexes on `menu_items.name` and
`item_aliases.alias`, then the exact scores only on the hits. The prefilter
compares against the session thresholds, which are set to the same low
threshold for this - so it matches the condition and cuts nothing off. With a
few hundred rows the difference is small; as the menu grows, the index carries
the search.
"""

import re
import unicodedata
import uuid
import zlib
from collections.abc import Callable, Sequence
from datetime import datetime
from functools import partial
from itertools import pairwise

from sqlalchemy import ColumnElement, func, literal, or_, select
from sqlalchemy.orm import InstrumentedAttribute, Session

from api.config import settings
from api.core.errors import Ambiguous, NotFound
from api.core.time import utcnow
from api.domain.menu.items import card_format, option_groups
from api.domain.menu.items import is_sold_out as _sold_out
from api.domain.menu.normalize import normalize_alias, normalize_query
from api.domain.menu.numberwords import (
    CARD_SUFFIXES,
    CardFormat,
    canonical_card,
    could_hold_item_number,
    find_numbers,
    fold,
    sole_item_number,
    spoken_card,
)
from api.domain.menu.sold_out import alternatives
from api.domain.menu.split import (
    cut_at_separators,
    raw_pieces,
    separator_pieces,
    split_positions,
)
from api.domain.menu.wishes import (
    classify_wish,
    has_number,
    is_wish_word,
    mentions_allergy,
    names_a_removal,
    names_it,
    open_wish,
    opens_a_wish,
    opens_with_allergy,
    removal_with,
    says_a_removal,
    wish_candidates,
)
from api.models import ItemAlias, MenuItem
from api.schemas.menu import MatchType, MenuHit, SearchResult, Wish

SAY_NOT_FOUND = (
    "Das habe ich auf der Karte nicht gefunden. Können Sie mir die Nummer sagen?"
)
SAY_NO_SUCH_NUMBER = (
    "Die Nummer {number} habe ich nicht auf der Karte. Können Sie das noch "
    "einmal sagen?"
)
SAY_WHICH_NUMBER = "Welche Nummer meinen Sie? Bitte sagen Sie mir nur die eine Nummer."
SAY_SOLD_OUT = "{name} ist heute leider aus."
# Alternative from the same category, only what is available today (T-4.8, D8).
SAY_ALTERNATIVES = "Stattdessen hätte ich {items}."
# Several positions in one sentence: the guest may do that and does not have to
# repeat anything (Maxi, PR #127). Over HTTP the caller then asks per part.
SAY_IN_TURN = "Einen Moment, ich nehme das der Reihe nach auf."
# Wishes (T-4.10, D8). What the menu does not know is not offered; the allergy
# goes to the kitchen without a promise. The wording about the allergy is a
# draft and is agreed with the legal check before live operation (docs/09).
SAY_WISH_UNKNOWN = (
    "Den Wunsch „{wish}“ kann ich leider nicht anbieten. {name} nehme ich so auf, "
    "wie es auf der Karte steht."
)
SAY_WISH_WHICH_GROUP = "Meinen Sie {option} bei {groups}?"
# No promise about the dish: the model notes the allergy for the kitchen, and
# asks itself what an allergy without its ingredient is against (Maxi,
# 15.11.2026).
SAY_ALLERGY_NOTE = (
    "Ob {name} frei davon ist, kann ich Ihnen nur sagen, wenn es bei uns "
    "hinterlegt ist."
)
# The same place when the agent states no allergens (`settings.allergen_answers`
# off, Maxi 01.12.2026): the allergy is on the kitchen note, nothing more.
SAY_ALLERGY_NOTED = "Ihren Hinweis gebe ich an die Küche weiter."


def say_allergy_note(name: str) -> str:
    """The sentence after an allergy went onto a dish's note."""
    if settings.allergen_answers:
        return SAY_ALLERGY_NOTE.format(name=name)
    return SAY_ALLERGY_NOTED


SAY_UNDERSTOOD = (
    "Gern, {items}.",
    "Alles klar, {items}.",
    "Okay, {items}.",
    "Klar, {items}.",
)
AMBIGUOUS_LIMIT = 3
# Distance of the session threshold from the actual threshold, so the prefilter
# safely stays a superset. Small enough not to fetch a real extra row, large
# enough for the comparison in float4.
PREFILTER_EPSILON = 1e-4


def _active(tenant_id: uuid.UUID) -> tuple[ColumnElement[bool], ...]:
    return (MenuItem.tenant_id == tenant_id, MenuItem.active.is_(True))


def _by_number(
    session: Session, tenant_id: uuid.UUID, spoken: tuple[str, ...] | list[str]
) -> list[MenuItem]:
    """Active dishes for the card numbers that were said.

    The text is compared without leading zeros of the number: "07" finds 7,
    "acht" finds 08, "S7" finds S07 (numberwords.canonical_card, here in SQL).
    The card number is text (docs/14); converting via int would lose "23a"
    (Codex PR #116). Number, letter and marker come from the same place in the
    sentence (Codex PR #117). Several numbers come from a category word
    ("Sushi zwölf" is S12 or SM12, T-4.12).
    """
    if isinstance(spoken, str):
        # A str would be looked up character by character (review PR #155).
        raise TypeError("pass card numbers as a sequence, not as a str")
    stored = func.regexp_replace(
        func.lower(func.btrim(MenuItem.number)), "^([a-z]*)0*([0-9])", "\\1\\2"
    )
    return list(
        session.scalars(
            select(MenuItem)
            .where(
                *_active(tenant_id),
                stored.in_(sorted({canonical_card(n) for n in spoken})),
            )
            .order_by(MenuItem.number)
        )
    )


def _hits(session: Session, items: list[MenuItem], now: datetime) -> list[MenuHit]:
    groups = option_groups(session, [i.id for i in items])
    return [
        MenuHit(
            menu_item_id=item.id,
            number=item.number,
            name=item.name,
            price_cents=item.price_cents,
            sold_out=_sold_out(item, now),
            option_groups=groups.get(item.id, []),
        )
        for item in items
    ]


def _single(
    session: Session, match_type: MatchType, item: MenuItem, now: datetime
) -> SearchResult:
    say = _sold_out_say(session, item, now) if _sold_out(item, now) else None
    return SearchResult(
        match_type=match_type, results=_hits(session, [item], now), say=say
    )


def _sold_out_say(session: Session, item: MenuItem, now: datetime) -> str:
    """ "Heute aus" plus up to two dishes of the same category (docs/06 §3: the
    agent names an alternative). Without an alternative only the first sentence."""
    others = alternatives(session, item, now)
    if not others:
        return SAY_SOLD_OUT.format(name=item.name)
    items = " oder ".join(f"Nummer {spoken_card(o.number)} {o.name}" for o in others)
    return (
        f"{SAY_SOLD_OUT.format(name=item.name)} {SAY_ALTERNATIVES.format(items=items)}"
    )


def _ambiguous(session: Session, items: list[MenuItem], now: datetime) -> SearchResult:
    names = [f"Nummer {spoken_card(i.number)}, {i.name}" for i in items]
    if len(names) == 1:
        question = f"Meinen Sie {names[0]}?"
    else:
        question = f"Meinen Sie {', '.join(names[:-1])} oder {names[-1]}?"
    return SearchResult(
        match_type="ambiguous", results=_hits(session, items, now), say=question
    )


CLEAR_MATCHES = ("exact_number", "alias", "fuzzy_single")


def say_understood(
    understood: list[tuple[MatchType, MenuHit, Wish | None]], said: str
) -> str | None:
    """Repeats at once what was clearly understood - the way a person on the
    phone does (Maxi, PR #127).

    The number comes back with the menu's name of the dish, however the guest
    named it ("die 20, Pho Ga", "die 25a, Ente süß-sauer" for "Süß Sauer mit
    Ente"): not what was said, but what the system made of it. A 14 heard as
    40 is noticed by the guest at once that way (#1131, Maxi 01.12.2026). The
    form of the core's price sentence (`guards._price_say`). Without the
    quantity; that comes with the readback from draft_order.

    The opening varies so it does not sound like an announcement. It is chosen
    from what was said, not at random: a replay says the same (docs/08).
    `understood` holds match_type, hit and wish; empty means no sentence.

    A wish is repeated as well, so the guest hears that it was noted: "Nummer
    23, ohne Karotten", "Nummer 47 Ente knusprig mit Nudeln, 3 Euro Aufpreis" -
    the surcharge from the menu, never from the model (T-4.10).
    """
    names = [
        _with_wish(f"die {spoken_card(hit.number)}, {hit.name}", wish)
        for _, hit, wish in understood
    ]
    if not names:
        return None
    items = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} und {names[-1]}"
    lead = SAY_UNDERSTOOD[zlib.crc32(said.casefold().encode()) % len(SAY_UNDERSTOOD)]
    return lead.format(items=items)


def _with_wish(item: str, wish: Wish | None) -> str:
    # Unknown has its own sentence, open is not decided yet, and the allergy is
    # in the sentence after it (SAY_ALLERGY_NOTE) - here only the dish.
    if wish is not None and wish.kind == "allergy":
        # A removal said with the allergy is repeated, the allergy follows.
        removal = removal_with(wish)
        return f"{item}, {removal}" if removal else item
    if wish is None or wish.kind in ("unknown", "open"):
        return item
    if wish.kind != "option":
        return f"{item}, {wish.text}"
    # Import here: ordering imports search (validation); at the top it would be circular.
    from api.domain.ordering.readback import spoken_euro

    delta = wish.price_delta_cents or 0
    # The register's "Ohne Fleisch" is read back as it is, never "mit Ohne".
    deducts = wish.option is not None and names_a_removal(wish.option)
    option = wish.option if deducts else f"mit {wish.option}"
    head = f"{item}, {wish.note}," if wish.note else f"{item}," if deducts else item
    text = f"{head} {option}"
    if delta > 0:
        return f"{text}, {spoken_euro(delta)} Aufpreis"
    if delta < 0:
        return f"{text}, {spoken_euro(-delta)} günstiger"
    return text


def position_parts(
    session: Session,
    tenant_id: uuid.UUID,
    query: str,
    now: datetime | None = None,
    high: float | None = None,
    low: float | None = None,
    card: CardFormat | None = None,
) -> list[str]:
    """The positions of a sentence (`_position_parts`). A part that starts with
    an allergy of its own ("und einer Sesamallergie") is not a new position; it
    belongs to the one before (Codex PR #139, P1)."""
    parts = _position_parts(session, tenant_id, query, now, high, low, card)
    return _keep_allergy_clauses(query, parts)


def _keep_allergy_clauses(query: str, parts: list[str]) -> list[str]:
    opens = [opens_with_allergy(p) for p in parts]
    if len(parts) <= 1 or not any(opens):
        return parts
    # At the start of the sentence the allergy parts belong to the first dish
    # after them, as wishes behind the dish, the nearest first (review PR #139).
    lead = next((k for k, allergy in enumerate(opens) if not allergy), len(parts))
    if lead == 0:
        return _allergy_spans(query, parts, opens)
    if lead == len(parts):
        return parts
    rest = (
        _allergy_spans(query, parts[lead:], opens[lead:])
        if len(parts) - lead > 1 and any(opens[lead:])
        else parts[lead:]
    )
    if opens_with_allergy(rest[0]):
        return parts
    head = f"{rest[0]}, {parts[lead - 1]}"
    # `opens_with_allergy` reads up to the first word that is no lead word.
    # With the dish in front that word no longer moves once one allergy part
    # stands behind it, so only this first join is checked (the old recursion
    # checked each, with the same result).
    if lead > 1 and opens_with_allergy(head):
        return parts
    return [", ".join([head, *reversed(parts[: lead - 1])]), *rest[1:]]


def _allergy_spans(query: str, parts: list[str], opens: list[bool]) -> list[str]:
    """An allergy part behind a dish joins it, cut from the sentence as said."""
    spans: list[list[int]] = []
    at = 0
    for part in parts:
        start = query.find(part, at)
        if start < 0:
            return parts
        spans.append([start, start + len(part)])
        at = start + len(part)
    merged = [spans[0]]
    for span, allergy in zip(spans[1:], opens[1:], strict=True):
        if allergy:
            merged[-1][1] = span[1]
        else:
            merged.append(span)
    return [query[start:end] for start, end in merged]


def _position_parts(
    session: Session,
    tenant_id: uuid.UUID,
    query: str,
    now: datetime | None,
    high: float | None,
    low: float | None,
    card: CardFormat | None = None,
    *,
    inner: bool = False,
) -> list[str]:
    """The positions of a sentence: first by the sentence (`split_positions`),
    then with the menu.

    "die 23 und Pho Bo": without a quantity "Pho Bo" does not open a position,
    the sentence alone would stay whole, and the name search over the whole
    sentence would find only Pho Bo - the 23 would silently drop out (Codex PR
    #127, P1). If every piece at the separators clearly hits a **different**
    dish on its own, these are several positions. If one hits nothing or the
    same dish, the "und" was part of a name ("Ente süß und sauer"), and the
    sentence stays whole.

    Connected pieces come first: if the whole sentence or a part of it is on
    the menu as such ("Fisch und Chips" as an alias or as a name), it is one
    dish, even if "Fisch" and "Chips" are dishes on their own too - also in
    the middle of a list ("Fisch und Chips und Pho Bo", Codex PR #127, P1).
    The search goes from the left, longest piece first.

    A part the sentence cut off gets the same check with the menu: in "die 25,
    zweimal die 12 und die S12" the last dish opens no position by the sentence
    alone and stayed in the part before it, which then was a question about two
    numbers; with a name there ("zweimal die 24 und Pho Bo") the part answered
    that it takes the dishes in turn, and took neither (eval abholung_0081).
    """
    pieces = raw_pieces(query, inner=inner)
    if len(pieces) > 1:
        # Read the menu once for all parts, pieces and spans (review PR #155).
        card = card if card is not None else card_format(session, tenant_id)
        if _takes_a_number_back(
            _piece_search(session, tenant_id, now, high, low, card),
            pieces,
            card,
            numbered=[_card_number_in(session, tenant_id, p, card) for p in pieces],
        ):
            return [query]
    parts = split_positions(query, inner=inner)
    if len(parts) > 1:
        card = card if card is not None else card_format(session, tenant_id)
        cut: list[str] = []
        for part in parts:
            try:
                cut += _position_parts(
                    session, tenant_id, part, now, high, low, card, inner=True
                )
            except Ambiguous:
                # "die 13 und die 24, und 30": only this part asks for its
                # number, the 13 is still taken (Codex PR #147). A part that
                # would not ask on its own ("Pho Bo, und zwanzig" reads as a
                # name with a quantity) makes the whole sentence ask instead.
                if not sole_item_number(part, card)[1]:
                    raise
                cut.append(part)
        return cut
    if len(pieces) <= 1 or card is None:
        return [query]
    search = _piece_search(session, tenant_id, now, high, low, card)
    spans = _spans(query, pieces)
    # No span can be a dish if it is longer than the longest name or alias on
    # the menu. Without a limit, a list of 20 dishes checked about 190 spans
    # (Codex PR #127, P2); this way it is at most one per piece if the menu has
    # names with an "und", and none if it does not.
    longest = _longest_dish(session, tenant_id)
    positions: list[str] = []
    # Per dish, the words it was named with. "Pho Bo und Pho Bo" are two
    # portions (Codex PR #127, P1); "Pho und Pho Bo" hits the same dish with
    # other words - that can be a clarification, and the sentence stays whole.
    # The same holds for compound dishes: "Fisch und Chips und Backfisch mit
    # Pommes" names the same dish with other words (Codex PR #127, P1).
    said: dict[uuid.UUID, set[str]] = {}

    def whole(rest: list[str]) -> list[str]:
        """The sentence kept whole. The name search strips every number, so a
        piece with an unclear number further on ("einmal Suppe, und 30", where
        "Suppe" hits two dishes) makes the sentence ask for it instead (#328).
        For the same reason a piece that is one card number stays a position
        of its own, and only the pieces between them are kept together: "die
        23 und Ente" is the 23 and the Ente to ask about (#676), unless the
        sentence carries a wish."""
        if any(sole_item_number(piece, card)[1] for piece in rest):
            raise Ambiguous("Nummer nicht eindeutig", say=SAY_WHICH_NUMBER)
        numbers = [sole_item_number(p, card)[0] is not None for p in pieces]
        # A wish or an allergy behind the number belongs to its dish ("Die 13,
        # meine Frau hat eine Erdnussallergie"): kept whole, the search reads
        # it as dish and wish, and asks if a number is lost there.
        # The same dish named twice in other words ("die 13 und Pho Bo") may
        # be one portion: whole, so the search asks (Codex PR #721).
        # A lone letter after a pause ("Die 30, A.") is the number's letter,
        # not a piece of its own: whole, the 30 is not taken for a 30a.
        if (
            not any(numbers)
            or wish_candidates(query)
            or any(len(words) > 1 for words in said.values())
            or any(fold(p).strip(" .!?") in _LETTER_PIECES for p in pieces)
        ):
            return [query]
        cut: list[str] = []
        run: int | None = None  # first piece of the run of names being kept
        for k, number in enumerate([*numbers, True]):
            if not number:
                run = k if run is None else run
                continue
            if run is not None:
                cut.append(query[spans[run][0] : spans[k - 1][1]])
                run = None
            if k < len(pieces):
                cut.append(pieces[k])
        return cut

    starts: list[int] = []  # where each position starts in the query
    # Does the last position carry a wish its search found? Its own name with
    # a "mit" ("Pizza mit Salami") is none (#1170).
    wished = False
    last: uuid.UUID | None = None  # the dish of the last position, if one

    i = 0
    while i < len(pieces):
        for j in range(min(len(pieces), i + longest) - 1, i, -1):
            text = query[spans[i][0] : spans[j][1]]
            ids = _whole_dish(session, tenant_id, search, text, pieces[i : j + 1])
            if ids:
                if len(ids) == 1:
                    said.setdefault(next(iter(ids)), set()).add(normalize_query(text))
                positions.append(text)
                starts.append(spans[i][0])
                wished, last = False, next(iter(ids)) if len(ids) == 1 else None
                i = j + 1
                break
        else:
            piece = pieces[i]
            # A piece with an unclear number ("einmal Pho Bo, und 30") raises
            # Ambiguous, and the whole sentence asks for the number. Kept
            # whole, the name search strips the numbers and takes Pho Bo alone;
            # as a position of its own, the half before a cut ("die drei, und
            # zwanzig") would be taken as a dish (Codex PR #147, ultra review).
            try:
                found = search(piece)
            except _DishInWish as asked:
                # "Pho Bo und Pad Thai ohne Erdnüsse plus Gyoza": only this
                # piece asks about its hidden dish; Pho Bo stays (#1110). Its
                # dish counts as said, so "die 13, Pho Bo ohne Koriander plus
                # Gyoza" still names one dish twice (#1170).
                for item in asked.items:
                    said.setdefault(item, set()).add(normalize_query(asked.dish))
                positions.append(piece)
                starts.append(spans[i][0])
                wished, last = True, None
                i += 1
                continue
            except (NotFound, _NumberBesideMore):
                # "Zweimal die 99 und Pho Bo": a piece that is one card number
                # is a position whether the menu has it or not, and its search
                # says that it does not exist. Kept whole, the name search
                # found Pho Bo alone and took it twice (eval abholung_0082).
                # Any other piece that hits nothing is part of a name.
                if sole_item_number(piece, card)[0] is None:
                    return whole(pieces[i + 1 :])
                positions.append(piece)
                starts.append(spans[i][0])
                wished, last = False, None
                i += 1
                continue
            if found.match_type not in CLEAR_MATCHES or not found.results:
                # "Ist zwölf und Pho Bo": the number that went through a heard
                # letter needs a question and is a position of its own, as the
                # S12 said clearly would be. Kept whole, the sentence would find
                # Pho Bo alone and drop the first dish (Codex PR #257). So is an
                # exact alias that asks which dish ("Menü zwei und Pho Bo", #1272).
                ref, _ = sole_item_number(piece, card)
                if not found.results or not (
                    (ref is not None and ref.heard)
                    or _alias_items(session, tenant_id, piece)
                ):
                    return whole(pieces[i + 1 :])
            elif i and _part_of_a_wish(
                session,
                tenant_id,
                query[starts[-1] : spans[i - 1][1]],
                wished,
                piece,
                card,
                (last, found.results[0].menu_item_id),
            ):
                # "die 13 ohne Koriander und Zwiebeln": the Zwiebeln of "Rind
                # mit Zwiebeln" join the wish, which asks about them behind a
                # removal (#1182 E); "die 13, gerne mit Garnelen" is a wish of
                # the 13, not the 24 (#1110). The piece joins the position
                # before it; those in front stay, and the next ingredient
                # joins the same wish (#1170).
                positions[-1] = query[starts[-1] : spans[i][1]]
                wished = True
                i += 1
                continue
            else:
                said.setdefault(found.results[0].menu_item_id, set()).add(
                    normalize_query(piece)
                )
            positions.append(piece)
            starts.append(spans[i][0])
            wished = found.wish is not None
            last = found.results[0].menu_item_id if found.results else None
            i += 1
    if len(positions) == 1 or any(len(words) > 1 for words in said.values()):
        return [query]
    return positions


def _piece_search(
    session: Session,
    tenant_id: uuid.UUID,
    now: datetime | None,
    high: float | None,
    low: float | None,
    card: CardFormat,
) -> Callable[[str], SearchResult]:
    """The search for one piece of a sentence, without the split check."""
    return partial(
        search_menu,
        session,
        tenant_id,
        now=now,
        high=high,
        low=low,
        split_check=False,
        card=card,
    )


def _takes_a_number_back(
    search: Callable[[str], SearchResult],
    pieces: list[str],
    card: CardFormat,
    numbered: Sequence[str | None] = (),
) -> bool:
    """A piece that hits no dish, behind a number and before a card number or
    ending in one, may take the first number back ("die 23, ne, die 24", "die
    23 ohne Zwiebeln, quatsch, die 24", "die 23, doch die 24"); in a piece that
    ends in a card number only the words in front of it are searched ("ich
    meine die 47", "ich meine die 13 mit Allergie"). No closed list
    holds every spoken correction, so such a sentence stays whole and asks;
    cut, the corrected 23 was booked beside the 24 (review #207, regression of
    #721). With no card number after it ("Die 13, danke.", "Die 13 bitte, ich
    habe Zöliakie.", "die 13, zwei Cola") the piece takes nothing back, and the
    cut stays as before. Neither does a piece that hits a dish unclearly
    ("Ente" between two numbers is a dish to ask about), filler or a quantity
    alone ("zweimal", "bitte"), nor a piece with a quantity, a price or a time
    of its own ("zwei Cola", "für 8,50", "um 19 Uhr"): a correction carries
    none.

    Chain round 4 item 31 (docs/24), each only behind a number: "ich meine"
    or "meine ich" takes back wherever it stands in the piece, read as words,
    not by the search, which finds "Chow Mein" in "ich mein" ("die 23, ich
    mein die 24", "die 23, die 24 meine ich", "die 23, die 24, meine ich");
    and a card number behind words of its own counts as one after the piece
    ("die 23, sorry, Pho Bo die 13"). "also" takes nothing back: "die 13,
    also die 24" is as often "and also" as a correction (Codex PR #1098)."""
    leads = [_leads_with_card_number(piece, card) for piece in pieces]
    heads = [_words_before_card_number(piece, card) for piece in pieces]
    # Read once from each end instead of again for each piece (docs/24): is
    # there a card number in a piece after this one, and a number before it.
    after = [False] * len(pieces)
    for k in range(len(pieces) - 2, -1, -1):
        after[k] = (
            after[k + 1]
            or leads[k + 1]
            or heads[k + 1] is not None
            # A card number with more behind it ("die 3 und mit Reis", #1110).
            or (k + 1 < len(numbered) and numbered[k + 1] is not None)
        )
    before = False
    for k, piece in enumerate(pieces):
        number_before = before
        before = before or leads[k] or has_number(piece)
        if not number_before:
            continue
        if _says_i_mean(_folded_words(piece)):
            return True
        # "ich meine die 47": the number reading skips the words in front and
        # the piece hits the 47, so only those words are searched: hitting no
        # dish, they may take the number before them back (docs/24).
        head = heads[k]
        if head is None and (leads[k] or not after[k]):
            continue
        text = piece if head is None else head
        # A quantity in front goes with the number ("doch zweimal die 24"), so
        # only a head of filler alone takes nothing back ("zweimal", "bitte").
        if not normalize_query(text) or (head is None and has_number(text)):
            continue
        try:
            search(text)
        except (NotFound, _NumberBesideMore):
            return True
        except Ambiguous:
            continue
    return False


# The forms of "meinen" that make a number a correction next to "ich", after
# fold() ("ich meine", "ich meinte", the clipped "ich mein", "meine ich").
# Read as words: the menu search would find "Chow Mein" in them and take them
# for a dish; without the "ich" they are a possessive ("für meine Frau").
_MEANT = frozenset({"mein", "meine", "meinte"})


def _folded_words(text: str) -> list[str]:
    return [fold(word).strip(".,;:!?") for word in text.split()]


def _says_i_mean(words: list[str]) -> bool:
    return any(
        (a == "ich" and b in _MEANT) or (a in _MEANT and b == "ich")
        for a, b in pairwise(words)
    )


def _leads_with_card_number(piece: str, card: CardFormat) -> bool:
    """Is the piece a card number, alone ("die 24") or with a wish of its own
    behind it ("die 24 mit Reis")? The second is a position of its own since
    docs/24 (own test PR #139), so "die 23, quatsch, die 24 mit Reis" still
    takes the 23 back and asks."""
    ref, more = sole_item_number(piece, card)
    if ref is not None or more:
        return True
    # Only the first cut: the dish in front of the earliest wish word.
    candidates = wish_candidates(piece)
    return bool(candidates) and sole_item_number(candidates[0][0], card)[0] is not None


# What stands in front of a card number said with its own word: "die 24",
# "Nummer 24".
_CARD_NUMBER_LEADS = frozenset({"die", "nummer", "nr"})


def _words_before_card_number(piece: str, card: CardFormat) -> str | None:
    """ "doch die 24", "ich meine die 13 mit Allergie", "ich meine 24": the words
    in front of a card number, alone or with a wish of its own behind it; None
    when the piece holds no such number behind words of its own."""
    words = piece.split()
    # Without a number behind it a lead is never a card number
    # (`could_hold_item_number`), so the rest of the piece is read only behind
    # leads that have one: a piece of many "die" no longer reads its rest again
    # for each (docs/24).
    number_after = [False] * (len(words) + 1)
    for i in range(len(words) - 1, -1, -1):
        number_after[i] = number_after[i + 1] or could_hold_item_number(words[i])
    for i, word in enumerate(words):
        if (
            i
            and number_after[i]
            and fold(word).strip(".") in _CARD_NUMBER_LEADS
            and _leads_with_card_number(" ".join(words[i:]), card)
        ):
            return " ".join(words[:i])
    # Without its article only when the number reading takes the whole piece
    # for this very number ("ich meine 24"): in "ist zwölf" the word in front is
    # a heard letter of it (S12), in "Schärfe 2" a wish.
    said = sole_item_number(piece, card)[0] if any(number_after[1:]) else None
    if said is None:
        return None
    for j in range(1, len(words)):
        if could_hold_item_number(words[j]):
            ref = sole_item_number(" ".join(words[j:]), card)[0]
            if ref is not None and ref.text == said.text:
                return " ".join(words[:j])
    return None


def _same_word(said: str, named: str) -> bool:
    """One word of a dish name, also in another ending ("Frühlingsrolle",
    "Gebratenen" for "Gebratener"): the words share all but the last two
    letters, and at least four."""
    a, b = fold(said), fold(named)
    if a == b:
        return True
    common = next(
        (k for k, (x, y) in enumerate(zip(a, b, strict=False)) if x != y),
        min(len(a), len(b)),
    )
    return common >= 4 and common >= max(len(a), len(b)) - 2


def _name_words(text: str) -> list[str]:
    """The words as the search reads them, a hyphen as a space: "Wan Tan
    Suppe" and "Miso Suppe" are the "Wan-Tan-Suppe" and the "Miso-Suppe"
    (#1110 deep review)."""
    return normalize_query(text).replace("-", " ").split()


def _said_dish_words(text: str) -> list[str]:
    """The words of a dish as said, without the joining words, articles and
    counts in front of it."""
    words = _name_words(text)
    while words and (fold(words[0]) in _DISH_LEADS or has_number(words[0])):
        words = words[1:]
    return words


def _dish_heads(
    session: Session, tenant_id: uuid.UUID
) -> list[tuple[uuid.UUID, list[str]]]:
    """The words of every active name and alias with its dish, as the search
    reads them; once per session like `_named_dishes` (#1110)."""
    heads = session.info.setdefault("menu_heads", {})
    if tenant_id not in heads:
        names = session.execute(
            select(MenuItem.id, MenuItem.name).where(*_active(tenant_id))
        )
        aliases = session.execute(
            select(ItemAlias.menu_item_id, ItemAlias.alias)
            .join(MenuItem, ItemAlias.menu_item_id == MenuItem.id)
            .where(*_active(tenant_id))
        )
        rows = ((item, _name_words(text)) for item, text in [*names, *aliases])
        heads[tenant_id] = [(item, words) for item, words in rows if words]
    return list(heads[tenant_id])


def _card_words(session: Session, tenant_id: uuid.UUID) -> frozenset[str]:
    """Every folded word of the active names and aliases; once per session,
    not again for every word that looks like a card code (#1170)."""
    cache = session.info.setdefault("menu_words", {})
    if tenant_id not in cache:
        heads = _dish_heads(session, tenant_id)
        cache[tenant_id] = frozenset(fold(w) for _, words in heads for w in words)
    named: frozenset[str] = cache[tenant_id]
    return named


def _starts_like_a_dish(session: Session, tenant_id: uuid.UUID, text: str) -> bool:
    """Do the words start the way a name or alias of the card starts ("Ente"
    for "Ente knusprig", "Pho Bo aber" for "Pho Bo")? An ingredient that only
    stands inside a name ("Zwiebeln" in "Rind mit Zwiebeln") does not (#1110):
    the first draft took any clear hit for a dish and asked on plain removal
    lists, while "Ente", which hits three dishes, was still lost."""
    said = _said_dish_words(text)
    return bool(said) and any(
        all(_same_word(a, b) for a, b in zip(said, words, strict=False))
        for _, words in _dish_heads(session, tenant_id)
    )


# Words that stand in dish names without naming a dish: prepositions,
# possessives and articles ("Hähnchen in Kokosmilch", "Chow Mein", "Menü für
# 2 Personen", "Pollo a la Plancha"). Said behind a removal they ask nothing
# ("..., in einer Box", "..., für meine Frau"; deep review of #1182 E).
_NO_DISH_WORDS = frozenset(
    {"in", "im", "an", "am", "auf", "aus", "bei", "nach", "zu", "zum", "zur"}
    | {"fuer", "ueber", "unter", "vor", "mein", "meine", "meinen", "meinem"}
    | {"meiner", "dein", "deine", "sein", "seine", "ihr", "ihre", "unser"}
    | {"unsere", "a", "al", "alla", "la", "le", "les", "e", "con", "di", "de"}
    | {"du", "et"}
)


def _has_a_dish_word(
    session: Session, tenant_id: uuid.UUID, text: str, own: frozenset[str]
) -> bool:
    """Does any word stand in a name or alias of another dish of the card,
    not only at its start ("Nigiri" of "Lachs Nigiri", "Reis" of "Gebratener
    Reis")? Behind a removal such a word asks (Maxi, 12.12.2026, #1182 E): the
    start-only rule of #1110 left the dish in the kitchen note in run E of
    #1119. A plain removal of such a word ("ohne Koriander und Nudeln") asks
    too, a cost Maxi accepted. A piece that is a wish itself ("und ohne
    Zwiebeln", "Nudeln statt Reis") names no dish, and neither does a word of
    the ordered dish's own name, aliases or options (`own`: "Ente süß-sauer
    ohne Ananas, aber nicht zu süß", "die 32 ohne Huhn, aber dafür Tofu")."""
    said = [fold(w) for w in _said_dish_words(text)]
    if any(opens_a_wish(w) for w in said):
        return False
    words = [
        w
        for w in said
        if w not in _NO_DISH_WORDS and not any(_same_word(w, o) for o in own)
    ]
    # `_same_word` needs the first four letters alike, or the whole word.
    return any(
        _same_word(w, n)
        for w in words
        for n in _card_words(session, tenant_id)
        if n[:4] == w[:4]
    )


def _own_words(
    session: Session, tenant_id: uuid.UUID, hits: list[MenuHit]
) -> frozenset[str]:
    """The folded words of the names, aliases and options of the dishes the
    wish belongs to: behind a removal they speak of that dish, not another."""
    ids = {hit.menu_item_id for hit in hits}
    named = [
        w for item, ws in _dish_heads(session, tenant_id) if item in ids for w in ws
    ]
    options = [
        w
        for hit in hits
        for group in hit.option_groups
        for option in group.options
        for w in _name_words(option.name)
    ]
    return frozenset(fold(w) for w in named + options)


def _starts_like_one_of(
    session: Session, tenant_id: uuid.UUID, text: str, items: set[uuid.UUID]
) -> bool:
    """Do the words start a name or alias of one of these dishes? (#1170)"""
    said = _said_dish_words(text)
    return bool(said) and any(
        item in items
        and all(_same_word(a, b) for a, b in zip(said, words, strict=False))
        for item, words in _dish_heads(session, tenant_id)
    )


def _dishes_named_in_full(
    session: Session, tenant_id: uuid.UUID, text: str
) -> set[uuid.UUID]:
    """The dishes whose whole name or alias the words are ("Pho Bo", "Rind mit
    Zwiebeln", "auch Frühlingsrollen"), not only its start ("Soße" of "Soße
    Chop Suey")."""
    return _dishes_named(session, tenant_id, _said_dish_words(text))


def _dishes_named(
    session: Session, tenant_id: uuid.UUID, said: list[str]
) -> set[uuid.UUID]:
    return {
        item
        for item, words in _dish_heads(session, tenant_id)
        if len(words) == len(said) and all(map(_same_word, said, words))
    }


class _NumberBesideMore(Ambiguous):
    """The card number the name search would strip (`_card_number_in`): the
    piece found no dish of its own, as the NotFound it raised before #1110."""


class _DishInWish(Ambiguous):
    """A dish heard inside the wish of another (`_dish_in_wish`): only the
    piece that carries it asks, the positions before it stay (#1110). It
    carries the dish whose wish it is, as said, so that the same dish named
    twice in other words still keeps the sentence whole (#1170)."""

    def __init__(
        self,
        message: str,
        say: str | None = None,
        items: frozenset[uuid.UUID] = frozenset(),
        dish: str = "",
    ):
        super().__init__(message, say=say)
        self.items = items
        self.dish = dish


# A card code said as one word: "S12", "SM1", "35a" (#1110), also on a card
# without such numbers (the guest named no dish), but never as a word of a
# name ("Rumpsteak 200g") and never as a count ("x2").
_CODE = re.compile(r"([a-zäöü]{0,3})(\d{1,4})([a-z]?)", re.IGNORECASE)
# A pause or a dash as the speech engine writes it ends a word too (#1170).
_EDGE = " ,.;:!?-\u2026\u2013\u2014"


def _is_code(
    session: Session, tenant_id: uuid.UUID, word: str, card: CardFormat
) -> bool:
    found = _CODE.fullmatch(word)
    if found is None or not (found.group(1) or found.group(3)):
        return False
    prefix, _, letter = (fold(g) for g in found.groups())
    # "x2" and "2x" are counts; a letter behind the number is one of a card's
    # (a to f) or one this card has: "300g" is a weight (#1170).
    if "x" in (prefix, letter):
        return False
    if letter > "f" and canonical_card(word) not in card.lettered:
        return False
    return fold(word) not in _card_words(session, tenant_id)


def _counts_a_dish(
    session: Session,
    tenant_id: uuid.UUID,
    raw: list[str],
    words: list[str],
    end: int,
    card: CardFormat,
) -> bool:
    """Is the number in front of `end` the count of a dish named behind it
    ("die 2 Frühlingsrollen", "die 2 Stück Frühlingsrollen", "die 2 großen
    Frühlingsrollen")? Not behind a pause or a joining word
    ("die 23, aber ...", "die 23 und Gyoza"), not across a word of a wish, and
    never a number with a card letter or prefix ("die 35a Bun Cha", #1170)."""
    if end >= len(words) or raw[end - 1][-1] in _EDGE:
        return False
    if _is_code(session, tenant_id, words[end - 1], card):
        return False
    for skip in range(3):
        if skip and is_wish_word(words[end + skip - 1]):
            return False
        if end + skip >= len(words) or fold(words[end + skip]) in _PIECE_JOINERS:
            return False
        # A dash said on its own is a pause: "die 23 - Pho Bo" (#1170).
        if not words[end + skip]:
            return False
        if _starts_like_a_dish(session, tenant_id, " ".join(words[end + skip :])):
            return True
    return False


def _card_number_at(
    session: Session, tenant_id: uuid.UUID, text: str, card: CardFormat
) -> tuple[str, str] | None:
    """The card number in the text the name search would strip ("die 13" in
    "die 13, aber mit Garnelen", "S12" in "S12 und mit 2 Garnelen"), said with
    "die"/"Nummer" or as a code, and the words around it. A number that a dish
    name follows is its count (`_counts_a_dish`) and stays with the name
    search."""
    raw = text.split()
    words = [w.strip(_EDGE) for w in raw]
    for i, word in enumerate(words):
        end = None
        if _is_code(session, tenant_id, word, card):
            end = i + 1
        elif fold(word) in _CARD_NUMBER_LEADS and i + 1 < len(words):
            after = words[i + 1]
            if after.isdigit() or _CODE.fullmatch(after):
                end = i + 2
            # The whole spoken number ("die drei und zwanzig"), not its first
            # word (Codex, PR #1178).
            for n in range(min(len(words), i + 6), i + 1, -1):
                # Only number words and a card letter said apart ("die 35
                # b"): "die 13 bitte Pad Thai" ends at the 13, the "bitte"
                # does not carry it to the Pad Thai (#1170).
                last = words[n - 1]
                if not (has_number(last) or (len(last) == 1 and last.isalpha())):
                    continue
                ref, unclear = sole_item_number(" ".join(words[i:n]), card)
                if ref is not None and not unclear:
                    end = max(end or 0, n)
                    break
        if end is not None and not _counts_a_dish(
            session, tenant_id, raw, words, end, card
        ):
            return " ".join(words[i:end]), " ".join(words[:i] + words[end:])
    return None


def _card_number_in(
    session: Session, tenant_id: uuid.UUID, text: str, card: CardFormat
) -> str | None:
    found = _card_number_at(session, tenant_id, text, card)
    return found[0] if found else None


# What ends one piece of a wish and may start a dish behind it (#1110); the
# group holds the separator. No whitespace run around it: on a long run of
# spaces that made the split quadratic (deep review, finding 8).
_WISH_PIECES = re.compile(
    "([,;.!?\u2026]|\\s[-\u2013\u2014]\\s|\\b(?:und|oder|sowie|plus|dazu)\\b)",
    re.IGNORECASE,
)
_SENTENCE_END = frozenset(".!?;\u2026")
_PIECE_JOINERS = frozenset({"und", "oder", "sowie", "plus", "dazu", "noch", "dann"})
_PIECE_ARTICLES = frozenset({"ein", "eine", "einen", "einem", "einer", "einmal"})
# What adds a dish without being a joiner ("und zusätzlich Ente", #1170).
_PIECE_ADDERS = frozenset({"auch", "zusaetzlich", "ausserdem", "zudem"})
# What may stand in front of a dish without being part of its name ("und auch
# eine Pad Thai", "noch zwei Frühlingsrollen", "und ne Pad Thai"). "ne" is no
# article of `_orders_more`: "..., ne Zwiebeln auch nicht" orders nothing.
_DISH_LEADS = _PIECE_JOINERS | _PIECE_ARTICLES | _PIECE_ADDERS | {"ne", "nen"}
# A closing word after a full stop ("Und danke.", "Und das war's.", "Und das
# ist alles.") orders nothing.
_CLOSING = frozenset(
    {"danke", "dankeschoen", "vielen", "dank", "bitte", "schoen", "das", "wars"}
    | {"war", "es", "alles", "tschuess", "tschues", "gerne", "gern", "ist"}
    | {"waere", "waers", "sonst", "nichts", "sehr", "ok", "okay", "dann"}
)


_APOSTROPHES = str.maketrans(dict.fromkeys("'\u2019\u00b4`", None))


def _orders_more(head: str, after_sentence_end: bool) -> bool:
    """Does a piece the card does not know still read as an order: an article
    or a count in front ("und eine Pad Thai", "zwei Schnitzel"), or a joiner
    at the start of a new sentence ("Und Schnitzel")? Maxi, 08.12.2026
    (#1110): such a piece is asked about, not left in the kitchen note. A
    further wish ("Und ohne Zwiebeln.") orders nothing (#1170)."""
    # The apostrophe of "war's" is no part of the word, in any spelling.
    words = [fold(w).strip(_EDGE).translate(_APOSTROPHES) for w in head.split()]
    joined = bool(words) and words[0] in _PIECE_JOINERS
    # Joiners in front are skipped, and after a full stop fillers too ("Und
    # bitte ein Schnitzel."); inside a sentence a filler keeps the piece a
    # wish (", aber bitte eine große Portion"). A word that opens a wish
    # ("Und ohne Zwiebeln.") orders nothing.
    while words and (
        words[0] in _PIECE_JOINERS | _PIECE_ADDERS
        or (
            after_sentence_end and is_wish_word(words[0]) and not opens_a_wish(words[0])
        )
    ):
        words = words[1:]
    if not words or not normalize_query(" ".join(words)):
        return False
    if all(w in _CLOSING for w in words) or opens_a_wish(words[0]):
        return False
    first = words[0]
    if first in _PIECE_ARTICLES or has_number(first):
        return True
    return after_sentence_end and joined


def _dish_in_wish(
    session: Session,
    tenant_id: uuid.UUID,
    wish: str,
    card: CardFormat,
    own: frozenset[str],
) -> str | None:
    """The dish hidden in a wish that runs to the end of the sentence: a card
    number anywhere in it, or a piece behind "und", a comma or a full stop
    that starts like a dish ("die 13, keine Zwiebeln und Ente", "..., und eine
    Pad Thai"), behind a removal one with any word of another dish's name
    ("die 13 ohne Koriander und Nigiri"; `own`: the words of the dish the
    wish belongs to, `_own_words`). The words alone do not tell a dish from a
    further ingredient, so the search asks instead of hiding the dish in the
    kitchen note (#1110, hard rule 2). A piece that starts like a dish or
    orders wins over an earlier one that only holds a later word of a name
    ("die 13 ohne Koriander, Zwiebeln und Ente" asks about the Ente)."""
    number = _card_number_in(session, tenant_id, wish, card)
    if number is not None:
        return number
    split = _WISH_PIECES.split(wish)
    ends = False  # a sentence ended since the last piece
    # Behind a removal any word of a name asks, elsewhere only the start of
    # one ("Rind mit Zwiebeln und Garnelen" stays a wish, #1182 E). A wish
    # that speaks of an allergy keeps the start rule: the allergy's list and
    # its negation may stand on either side of the allergy word and across
    # "und" or a full stop ("ich vertrage Erdnüsse und Garnelen nicht",
    # "gegen Garnelen und Erdnüsse bin ich allergisch"), and its denial
    # removes nothing ("keine Allergien"; Codex PR #1242).
    allergic = mentions_allergy(wish)
    removed = not allergic and says_a_removal(split[0])
    weak = None  # the first piece that only holds a later word of a name
    for separator, piece in zip(split[1::2], split[2::2], strict=True):
        ends = ends or bool(set(separator) & _SENTENCE_END)
        piece = piece.strip()
        if not piece:
            continue
        # Only the words in front of a wish of its own ("Pho Bo aber ich habe
        # eine Erdnussallergie"); a piece that is a wish ("kein Koriander")
        # names no dish.
        candidates = wish_candidates(piece)
        head = candidates[0][0] if candidates else piece
        # The joining word belongs to the piece ("und eine Pad Thai", "Und
        # Schnitzel"); a comma does not.
        joiner = separator.strip() if separator.strip().isalpha() else ""
        # An allergy with its article ("und eine Sesamallergie") is no order.
        orders = not mentions_allergy(piece) and _orders_more(f"{joiner} {head}", ends)
        if _starts_like_a_dish(session, tenant_id, head) or orders:
            return head.strip(_EDGE)
        # The piece's own removal counts too ("Nigiri ohne Wasabi").
        removed = removed or (not allergic and says_a_removal(piece))
        if weak is None and removed and _has_a_dish_word(session, tenant_id, head, own):
            weak = head.strip(_EDGE)
        ends = False
    return weak


def _part_of_a_wish(
    session: Session,
    tenant_id: uuid.UUID,
    before: str,
    wished: bool,
    piece: str,
    card: CardFormat,
    hits: tuple[uuid.UUID | None, uuid.UUID],
) -> bool:
    """Is a piece that hit a dish only the wish of the position before it?
    So when it or the position before carries a wish, and it neither names a
    card number nor a whole dish (`_dishes_named_in_full`), on its own ("Rind
    mit Zwiebeln") or in front of its wish; the start of a name ("Soße" of
    "Soße Chop Suey") joins and is asked about by the wish (Maxi, 08.12.2026,
    #1110), behind a removal any word of a name (Maxi, 12.12.2026, #1182 E).

    `before` is the position as joined so far, so every ingredient of a list
    joins ("die 13 ohne Koriander, Zwiebeln und Garnelen"). `wished`: the
    position's search found a wish; a "mit" of the dish's own name is none, so
    behind it a piece that makes the dish it hit with that dish part and wish
    word stays a dish ("Pizza mit Salami und Pilzen" is the 60 and the 61,
    "Ente mit Mango und süß-sauer" still asks, #1170). `hits`: the dishes of
    the position before and of the piece."""
    if _card_number_in(session, tenant_id, piece, card) is not None:
        return False
    candidates = wish_candidates(piece)
    head = candidates[0][0] if candidates else piece
    if not wished:
        if not wish_candidates(before) and (
            # "Pho Bo und Rind ohne Zwiebeln": a dish with a wish of its own
            # behind one without (Codex, PR #1178); "die 13, gerne mit
            # Garnelen" has no dish in front of its wish.
            not candidates or _starts_like_a_dish(session, tenant_id, head)
        ):
            return False
        before_wish = wish_candidates(before)
        if not candidates and before_wish:
            # The piece makes another dish of the card with the dish part
            # and wish word before it: "Pizza" + "mit" + "Pilzen".
            dish, wish, _ = before_wish[0]
            other = f"{dish} {wish.split()[0]} {piece}"
            if hits[1] in _dishes_named_in_full(session, tenant_id, other):
                return False
    return not _dishes_named_in_full(
        session, tenant_id, head
    ) and not _dishes_named_in_full(session, tenant_id, piece)


SAY_DISH_IN_WISH = (
    "Gehört „{piece}“ zu Ihrem Wunsch bei {name}, oder möchten Sie das "
    "zusätzlich bestellen?"
)


# A card letter said on its own, as the ear writes it ("A", "ah").
_LETTER_PIECES = frozenset({"ah", *CARD_SUFFIXES})


def _longest_dish(session: Session, tenant_id: uuid.UUID) -> int:
    """Die meisten Stuecke an den Trennern, die ein aktiver Name oder Alias hat."""
    names = session.scalars(select(MenuItem.name).where(*_active(tenant_id)))
    aliases = session.scalars(
        select(ItemAlias.alias)
        .join(MenuItem, ItemAlias.menu_item_id == MenuItem.id)
        .where(*_active(tenant_id))
    )
    return max(
        (separator_pieces(text) for text in [*names, *aliases]),
        default=1,
    )


def _spans(query: str, pieces: list[str]) -> list[tuple[int, int]]:
    """Where each piece is in the sentence, so neighbouring pieces can be put
    back together with their separator, the way the guest said them."""
    spans = []
    start = 0
    for piece in pieces:
        begin = query.index(piece, start)
        start = begin + len(piece)
        spans.append((begin, start))
    return spans


def _whole_dish(
    session: Session,
    tenant_id: uuid.UUID,
    search: Callable[[str], SearchResult],
    query: str,
    pieces: list[str],
) -> set[uuid.UUID]:
    """Is the whole sentence exactly one dish on the menu: an alias or the same
    name? Returns the dishes it hits that way - several for a duplicate alias,
    none if it is not a whole dish.
    Fuzzy does not count - "die 23 und Pho Bo" would fuzzily hit Pho Bo.

    The comparison uses the form of the search (normalize_query): "einmal Fisch
    und Chips, bitte" is the name with a quantity and filler word (Codex PR
    #127, P1). That form also drops numbers; "Pho Bo und die 23" would become
    "pho bo". So every piece must keep content: "die 23" alone is a dish of its
    own, not part of the name. The same holds for the alias: "die 23 und Pho"
    would otherwise hit the alias "Pho" (Codex PR #127, P1).

    An alias also counts if it is attached to several dishes: then the search
    asks over the whole sentence which one is meant, instead of taking the
    pieces as positions (Codex PR #127, P2)."""
    if not all(normalize_query(p) for p in pieces):
        return set()
    by_alias = _alias_items(session, tenant_id, query)
    if by_alias:
        return {item.id for item in by_alias}
    try:
        found = search(query)
    except (Ambiguous, NotFound):
        return set()
    said = normalize_query(query)
    return {
        hit.menu_item_id for hit in found.results if normalize_query(hit.name) == said
    }


def _digits(text: str) -> set[str]:
    """The numbers written as digits, without leading zeros: "02" is "2", and
    a full-width two (U+FF12) is "2" as `find_numbers` reads it."""
    return {
        "".join(str(unicodedata.decimal(c)) for c in d).lstrip("0") or "0"
        for d in re.findall(r"\d+", text)
    }


def _said_numbers(text: str) -> set[str]:
    """Every number the guest may mean, as digits or words, read over the
    whole sentence and word by word: `find_numbers` joins neighbours ("zwei
    Hundert-Blumen-Tee" is 200, the tea's 100 is said as well). A number more
    only lets another dish join the question (#1272)."""
    text = unicodedata.normalize("NFC", text)  # as the alias match reads it
    readings = (text, *text.split())
    return _digits(text) | {str(n) for part in readings for n in find_numbers(part)}


def _alias_items(session: Session, tenant_id: uuid.UUID, query: str) -> list[MenuItem]:
    """Aktive Gerichte, deren Alias genau das Gesagte ist (Schritt 2 der Suche)."""
    text = normalize_query(query)
    said = {normalize_alias(query), text}
    exact: set[uuid.UUID] = set()
    loose: set[uuid.UUID] = set()
    for item_id, alias in session.execute(
        select(ItemAlias.menu_item_id, ItemAlias.alias)
        .join(MenuItem, ItemAlias.menu_item_id == MenuItem.id)
        .where(*_active(tenant_id))
    ):
        if alias in said:
            exact.add(item_id)
        elif normalize_query(alias) == text:
            loose.add(item_id)
    matched_ids = exact | loose
    if not matched_ids:
        return []
    # A dish named so once normalised is just as meant as the alias's dish, so
    # the search asks instead of taking the alias's dish: loose ("Sake 200 ml"
    # is "sake ml" like the alias "der Sake 100 ml", #676) and exact (the alias
    # "Ente" of one dish beside a dish named "Ente", audit menu-1). After an
    # exact hit the name must keep its numbers: "der Sake 100 ml" is not the
    # "Sake 200 ml". The guest's numbers count as words too, so "Menü zwei"
    # and "Menü 02" ask like "Menü 2" (#1272).
    # shortcut: a dish name counts its digits only, a number word in a name
    # ("Acht Schätze") lets the dish join the question; upgrade when a menu
    # names dishes apart by number words.
    loose_hit = bool(loose - exact)
    numbers = _said_numbers(query)
    matched_ids |= {
        item_id
        for item_id, name in session.execute(
            select(MenuItem.id, MenuItem.name).where(*_active(tenant_id))
        )
        if normalize_query(name) == text and (loose_hit or _digits(name) <= numbers)
    }
    return list(
        session.scalars(
            select(MenuItem)
            .where(MenuItem.id.in_(matched_ids))
            .order_by(MenuItem.number)
        )
    )


def say_for_wish(hit: MenuHit, wish: Wish) -> str | None:
    """The sentence a wish needs: not offered (D8), the question for the group
    of an option that is in two of them, or the note about the allergy without
    a promise (E14). Leaving out and options need none; they are repeated as
    well (`say_understood`)."""
    if wish.kind == "unknown":
        sentence = SAY_WISH_UNKNOWN.format(wish=wish.text, name=hit.name)
        # The leaving-out that comes with it still applies ("ohne Zwiebeln, dafür mit Pommes").
        return f"{sentence} Notiert: {wish.note}." if wish.note else sentence
    if wish.kind == "open" and wish.groups:
        return SAY_WISH_WHICH_GROUP.format(
            option=wish.option, groups=" oder bei ".join(wish.groups)
        )
    if wish.kind == "allergy" and wish.ingredient:
        return say_allergy_note(hit.name)
    return None


def _named_dishes(session: Session, tenant_id: uuid.UUID, text: str) -> list[MenuItem]:
    """The active dishes named exactly so or carrying this alias."""
    by_alias = _alias_items(session, tenant_id, text)
    if by_alias:
        return by_alias
    said = normalize_query(text)
    # The menu's names once per session, not again for every search with a wish
    # (review PR #139); active is checked on the hit.
    names = session.info.setdefault("menu_names", {})
    if tenant_id not in names:
        names[tenant_id] = [
            (normalize_query(name), item_id)
            for item_id, name in session.execute(
                select(MenuItem.id, MenuItem.name).where(
                    MenuItem.tenant_id == tenant_id
                )
            )
        ]
    items = [session.get(MenuItem, i) for n, i in names[tenant_id] if n == said]
    return [item for item in items if item is not None and item.active]


def _search_with_wish(
    session: Session,
    tenant_id: uuid.UUID,
    candidates: list[tuple[str, str, str]],
    max_results: int,
    now: datetime,
    high: float,
    low: float,
    card: CardFormat,
) -> SearchResult | None:
    """Search the dish without the wish, then classify the wish for it (T-4.10).

    None means: the normal search over the whole sentence decides, because the
    dish without the wish finds nothing. The search runs once, with the dish of
    the first split. If that part of the sentence belongs to the name
    ("Sommerrollen mit Garnelen"), the next wish applies to the same dish
    ("... ohne Koriander") - without a second search that could fail (Codex and
    review PR #139).
    """
    dish = candidates[0][0]
    # An unclear number in the dish part ("und 30 mit Reis") raises Ambiguous
    # and the sentence asks. Handed to the search over the whole sentence, the
    # wish words were a name, and "mit Reis" found another dish (Codex PR
    # #147, ultra review).
    try:
        found = search_menu(
            session,
            tenant_id,
            dish,
            max_results,
            now,
            high,
            low,
            split_check=False,
            card=card,
        )
    except NotFound:
        return None
    if not found.results:
        return None
    hit = found.results[0]
    first = 0
    # If "dish + first part of the sentence" is a dish itself ("Pizza mit
    # Salami" next to "Pizza" or "Pizza mit Pilzen"), that one applies, and only
    # the next part of the sentence is the wish (Codex PR #139).
    named = _named_dishes(session, tenant_id, f"{dish} {candidates[0][2]}")
    if len(named) > 1:
        # The whole phrase names several dishes: the search over the whole
        # sentence asks, the dish before it takes no wish (Codex PR #1261).
        return None
    clear = found.match_type in CLEAR_MATCHES
    if named and (not clear or named[0].id != hit.menu_item_id):
        found = _single(session, "alias", named[0], now)
        hit, first = found.results[0], 1
    elif not clear:
        # If the part of the sentence belongs to the name of one of the hits,
        # the whole sentence decides (Codex PR #139).
        if any(names_it(h.name, candidates[0][2]) for h in found.results):
            return None
        # "Pho ohne Koriander und Gyoza": the dish in the wish is asked about
        # as for a clear dish, naming the hits (#1170). A piece that starts one
        # of the hits ("Pho Bo, aber ohne Koriander und Pho Bo") is left to
        # this result's question of which dish is meant.
        words = _own_words(session, tenant_id, found.results)
        hidden = _dish_in_wish(session, tenant_id, candidates[0][1], card, words)
        hits = frozenset(h.menu_item_id for h in found.results)
        if hidden is not None and not _starts_like_one_of(
            session, tenant_id, hidden, set(hits)
        ):
            names = " oder ".join(h.name for h in found.results)
            raise _DishInWish(
                "dish in a wish: " + hidden,
                say=SAY_DISH_IN_WISH.format(piece=hidden, name=names),
                items=hits,
                dish=dish,
            )
        return found.model_copy(update={"wish": open_wish(candidates[0][1])})
    # The wish runs to the end of the sentence; a dish in it is asked about
    # (#1110). Behind a named dish ("Pizza mit Salami") only what follows it.
    # A wish that is all of the dish's own name ("mit Pommes und Salat" of
    # "Schnitzel mit Pommes und Salat") hides none.
    tail = candidates[0][1][len(candidates[0][2]) :] if first else candidates[0][1]
    # Segments that are the dish's own name ("mit Pommes und Salat" of
    # "Schnitzel mit Pommes und Salat") hide none, also with a wish behind
    # them (Codex, PR #1178).
    own = first
    while own < len(candidates) and names_it(hit.name, candidates[own][2]):
        own += 1
    if own > first:
        tail = candidates[own][1] if own < len(candidates) else ""
    words = _own_words(session, tenant_id, [hit])
    hidden = _dish_in_wish(session, tenant_id, tail, card, words) if tail else None
    if hidden is not None:
        raise _DishInWish(
            "dish in a wish: " + hidden,
            say=SAY_DISH_IN_WISH.format(piece=hidden, name=hit.name),
            items=frozenset({hit.menu_item_id}),
            dish=dish,
        )
    for _, wish, segment in candidates[first:]:
        if names_it(hit.name, segment):
            continue
        classified = classify_wish(wish, hit.option_groups)
        if classified is None:
            # A denied allergy and nothing else ("ich habe keine Allergie").
            return found
        say = found.say or say_for_wish(hit, classified)
        return found.model_copy(update={"wish": classified, "say": say})
    return found


def search_menu(
    session: Session,
    tenant_id: uuid.UUID,
    query: str,
    max_results: int = AMBIGUOUS_LIMIT,
    now: datetime | None = None,
    high: float | None = None,
    low: float | None = None,
    *,
    split_check: bool = True,
    card: CardFormat | None = None,
) -> SearchResult:
    """`split_check=False` only for `position_parts`: the search per piece and
    over the whole sentence must not run the check for several positions again.
    `card`: the card format, if the caller has already read it."""
    now = now or utcnow()
    # Which prefixes a number can carry ("S12") is decided by the menu
    # (T-4.12); read once per search, including the recursive calls.
    card = card if card is not None else card_format(session, tenant_id)
    high = settings.menu_fuzzy_threshold_high if high is None else high
    low = settings.menu_fuzzy_threshold_low if low is None else low

    # The positions of the sentence are determined at most once, even if there
    # is a wish in it (review PR #139).
    parts: list[str] | None = None
    candidates = wish_candidates(query)
    if candidates and not has_number(candidates[0][1]):
        if split_check:
            parts = position_parts(
                session, tenant_id, query, now=now, high=high, low=low, card=card
            )
        if parts is None or len(parts) <= 1:
            found = _search_with_wish(
                session, tenant_id, candidates, max_results, now, high, low, card
            )
            if found is not None:
                return found
    limit = min(max_results, AMBIGUOUS_LIMIT)

    text = normalize_query(query)

    # 1. Number - rule A: directly only if the whole sentence is exactly one
    # number ("Nummer 23", "die 23", "zweimal die 23"). If there is more next
    # to it (a second number, a name, "oder"), the search asks back instead of
    # choosing a number. Without "Nummer", a number next to a name is a
    # quantity ("zwei Frühlingsrollen") and the name search decides.
    ref, unclear = sole_item_number(query, card)
    if unclear:
        raise Ambiguous("Nummer nicht eindeutig", say=SAY_WHICH_NUMBER)
    if ref is not None:
        # "23h": a suffix that no menu has is not the 23.
        items = _by_number(session, tenant_id, ref.cards) if ref.valid else []
        if not items:
            raise NotFound(
                f"Nummer {ref.text} nicht auf der Karte",
                say=SAY_NO_SUCH_NUMBER.format(
                    number=spoken_card(ref.text, card.prefixes)
                ),
            )
        if len(items) > 1 or ref.heard:
            # "7" and "07" on the same menu, "Sushi eins" with S1 and SM1:
            # ask back instead of choosing. Also with one dish, when the number
            # went through a heard letter ("ist sieben" is 7 or S7): the dish
            # that is on the menu may not be the one that was said, so it is
            # offered ("Meinen Sie Nummer S7, ...?") and never taken (Codex PR
            # #257).
            return _ambiguous(session, items[:limit], now)
        return _single(session, "exact_number", items[0], now)

    if not text:
        raise NotFound("Anfrage ohne Inhalt", say=SAY_NOT_FOUND)

    # One sentence, one position: if the sentence names several, the search
    # asks back instead of running the name search over the whole sentence -
    # that would find one and silently swallow the other (Codex PR #124, P1).
    # Nothing is split here; the parts are in the message, the caller asks per
    # part.
    if parts is None:
        parts = (
            position_parts(
                session, tenant_id, query, now=now, high=high, low=low, card=card
            )
            if split_check
            else [query]
        )
    if len(parts) > 1:
        raise Ambiguous("mehrere Positionen: " + " | ".join(parts), say=SAY_IN_TURN)
    # A card number kept whole beside more ("Pho Bo, äh, die 23", "die 23 und
    # Pho Bo statt Wan-Tan-Suppe"): the name search below strips it and would
    # take the name alone, so the number is asked for (#676).
    # The same for a card number with a wish of its own ("die 23 mit Garnelen,
    # ich meine die 13 mit Garnelen"): the name search over the wishes found a
    # third dish (deep review of chain round 4 item 25).
    pieces = cut_at_separators(query)
    if len(pieces) > 1 and any(_leads_with_card_number(p, card) for p in pieces):
        raise Ambiguous("Nummer neben mehr im Satz", say=SAY_WHICH_NUMBER)
    # The same for a card number anywhere else in it: "die 13, aber mit
    # Garnelen" found the 24 by "Garnelen", "Frühlingsrollen, doch die 24" the
    # 23 (#1110).
    # A number not on the card says so, as for the number alone; a dish said
    # with its own number ("Pho Bo die 13") is that dish (deep review).
    beside = _card_number_at(session, tenant_id, query, card)
    if beside is not None:
        number, rest = beside
        ref, _ = sole_item_number(number, card)
        if ref is not None:
            items = _by_number(session, tenant_id, ref.cards) if ref.valid else []
            if not items:
                raise NotFound(
                    f"number {ref.text} not on the card",
                    say=SAY_NO_SUCH_NUMBER.format(
                        number=spoken_card(ref.text, card.prefixes)
                    ),
                )
            if (
                len(items) == 1
                and not ref.heard
                and items[0].id in _dishes_named_in_full(session, tenant_id, rest)
            ):
                return _single(session, "exact_number", items[0], now)
        raise _NumberBesideMore(
            "card number beside more in the sentence", say=SAY_WHICH_NUMBER
        )

    # 2. Exact alias. Aliases are stored as on the menu, often with an article
    # ("die knusprigen rollen"); the guest says "die knusprigen Rollen, bitte".
    # So both sides are compared without filler words. In Python instead of
    # SQL: normalize_query exists only here, and a menu has a few hundred
    # aliases - that is one index scan and a loop, not a load.
    by_alias = _alias_items(session, tenant_id, query)
    if len(by_alias) == 1:
        return _single(session, "alias", by_alias[0], now)
    if by_alias:
        return _ambiguous(session, list(by_alias)[:limit], now)

    # 3. Fuzzy: the better of name and best alias, per dish.
    #
    # Two steps, because only the first can use the GIN index: the operators %
    # and <% look up in the index, a greatest(similarity(...)) in the WHERE has
    # to touch every active row (Codex PR #117, P2).
    #
    # The prefilter is a superset on purpose, not the exact condition: the
    # session threshold is a tiny bit below `low`. Whether the operators check
    # with ">" or ">=" against their threshold depends on the version; a hit
    # exactly on the threshold would otherwise be gone here already, although
    # `total >= low` would keep it (Codex PR #117, P2). The decision is made
    # in the query below anyway; the prefilter only saves rows.
    #
    # `SET LOCAL` via set_config(..., true): the values apply only to this
    # transaction and do not stick to the connection from the pool.
    grenze = max(0.0, low - PREFILTER_EPSILON)
    session.execute(
        select(
            func.set_config("pg_trgm.similarity_threshold", str(grenze), True),
            func.set_config("pg_trgm.word_similarity_threshold", str(grenze), True),
        )
    )

    def score(column: InstrumentedAttribute[str]) -> ColumnElement[float]:
        return func.greatest(
            func.similarity(column, text), func.word_similarity(text, column)
        )

    def candidate(column: InstrumentedAttribute[str]) -> ColumnElement[bool]:
        # Superset of score(column) >= low, backed by the index.
        return or_(column.op("%")(text), literal(text).op("<%")(column))

    # Without lower(): pg_trgm builds its trigrams in lower case itself, and a
    # lower(name) in the expression no longer matches the index on name.
    alias_score = (
        select(func.max(score(ItemAlias.alias)))
        .where(ItemAlias.menu_item_id == MenuItem.id)
        .correlate(MenuItem)
        .scalar_subquery()
    )
    alias_candidate = (
        select(1)
        .where(ItemAlias.menu_item_id == MenuItem.id, candidate(ItemAlias.alias))
        .correlate(MenuItem)
        .exists()
    )
    total = func.greatest(score(MenuItem.name), func.coalesce(alias_score, 0))
    rows = session.execute(
        select(MenuItem, total.label("score"))
        .where(
            *_active(tenant_id),
            # With `low <= 0` the prefilter is dropped: it could then only lose
            # rows with a score of exactly 0, which `total >= low` keeps.
            *((or_(candidate(MenuItem.name), alias_candidate),) if grenze > 0 else ()),
            # The threshold decides here, not the session variable.
            total >= low,
        )
        .order_by(total.desc(), MenuItem.number)
        .limit(AMBIGUOUS_LIMIT + 1)
    ).all()
    if not rows:
        raise NotFound(f"Kein Treffer für „{text}“", say=SAY_NOT_FOUND)
    strong = [item for item, value in rows if value >= high]
    if len(strong) == 1:
        return _single(session, "fuzzy_single", strong[0], now)
    return _ambiguous(session, [item for item, _ in rows][:limit], now)
