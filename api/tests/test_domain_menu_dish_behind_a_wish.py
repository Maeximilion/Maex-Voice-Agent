"""A dish behind a wish is never lost in the kitchen note or taken for
another dish (#1110, hard rules 1 and 2).

What follows a wish behind "und", a comma or a full stop is a further
ingredient or a dish, and the words alone do not always tell. The search reads
it as a dish when it starts like a dish of the card (a name, an alias or a card
number), behind a removal when it holds any word of a name (#1182 E), and then
asks; behind a wish that removes nothing an ingredient word that only stands
inside a name ("Garnelen" in "Sommerrollen mit Garnelen") stays part of the
wish. A card number the name search would strip makes the
sentence ask for it instead of taking another dish by name.

Each sentence runs on the test menu of `test_domain_menu_wishes.py` and on the
eval menu, part by part as `agent.dispatch._search_menu` runs it.
"""

import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from api.core.errors import Ambiguous, NotFound
from api.domain.menu.importer import MENU_FILE, apply, parse
from api.domain.menu.search import CLEAR_MATCHES, position_parts, search_menu
from api.tests.test_domain_menu_wishes import KARTE_WUENSCHE, NOW
from evals import runner
from scripts.seed import seed

ASKS = "asks"


# Dishes whose names hold what the search reads as a wish or a card code.
KARTE_NAMEN = {
    **KARTE_WUENSCHE,
    MENU_FILE: KARTE_WUENSCHE[MENU_FILE]
    + "70;Schnitzel mit Pommes und Salat;Hauptgerichte;12,90;;ja\n"
    + "71;Salat;Vorspeisen;4,50;;ja\n"
    + "72;Rumpsteak 200g;Hauptgerichte;19,90;;ja\n"
    # Names that start with a wish word or hold words that name no dish.
    + "73;Extra Reis;Beilagen;2,50;;ja\n"
    + "74;Hähnchen in Kokosmilch;Hauptgerichte;12,90;;ja\n"
    + "75;Chow Mein;Hauptgerichte;11,90;;ja\n"
    + "76;Menü für 2 Personen;Menüs;29,90;;ja\n",
}

PLANS = {
    "test": lambda: parse(KARTE_WUENSCHE),
    "eval": runner.menu_plan,
    "names": lambda: parse(KARTE_NAMEN),
}


@pytest.fixture
def menus(migrated_db_url):
    """The session and a lazily seeded tenant per menu."""
    engine = create_engine(migrated_db_url)
    with Session(engine) as session:
        tenants: dict[str, uuid.UUID] = {}

        def tenant(name: str) -> uuid.UUID:
            if name not in tenants:
                plan = PLANS[name]()
                assert plan.ok, plan.errors
                tid = uuid.UUID(
                    seed(
                        session, tenant_name=f"1110 {name}", timezone="Europe/Berlin"
                    ).tenant_id
                )
                apply(session, tid, plan, now=NOW)
                tenants[name] = tid
            return tenants[name]

        yield session, tenant
    engine.dispose()


def reading(menus, menu: str, text: str) -> list[object]:
    """What the dispatcher books per part: (number, wish text) for a clear hit,
    ASKS for a question, a wrong number or several hits."""
    session, tenant = menus
    tid = tenant(menu)
    out: list[object] = []
    try:
        parts = position_parts(session, tid, text, now=NOW)
    except (Ambiguous, NotFound):
        # The dispatcher answers the whole sentence with the question.
        return [ASKS]
    for part in parts:
        try:
            found = search_menu(session, tid, part, now=NOW)
        except (Ambiguous, NotFound):
            out.append(ASKS)
            continue
        if found.match_type not in CLEAR_MATCHES or len(found.results) != 1:
            out.append(ASKS)
            continue
        wish = found.wish.text if found.wish else None
        out.append((found.results[0].number, wish))
    return out


def booked(parts: list[object]) -> list[str]:
    return [p[0] for p in parts if isinstance(p, tuple)]


def notes(parts: list[object]) -> str:
    return " ".join(p[1] or "" for p in parts if isinstance(p, tuple)).lower()


BOTH = ("test", "eval")


@pytest.mark.parametrize("menu", BOTH)
@pytest.mark.parametrize(
    ("said", "hidden"),
    [
        # The dish behind a removal list ("und", comma, filler, closing piece).
        ("die 13, keine Zwiebeln und Ente", "ente"),
        ("die 13, keine Zwiebeln, Ente", "ente"),
        ("die 13, genau, keine Zwiebeln und Ente", "ente"),
        ("die 13 ohne Koriander und Ente, danke", "ente"),
        ("die 13 ohne Koriander, Pho Bo und Ente", "ente"),
        ("Die 13 ohne Koriander und eine Ente, bitte.", "ente"),
        # A full stop between them.
        ("die 13, keine Zwiebeln. Ente.", "ente"),
        # A card number behind the wish, also with a letter.
        ("die 13, kein Koriander und die S12", "s12"),
        ("die 13, kein Koriander und Nummer 35a", "35a"),
        ("die 13 ohne Wasabi die S12", "s12"),
        # Behind an allergy.
        (
            "Pho Bo mit Nudeln, die Frühlingsrollen - dafuer meine Frau hat "
            "eine Nussallergie",
            "frühlingsrollen",
        ),
    ],
)
def test_a_dish_behind_a_wish_is_asked_about(menus, menu, said, hidden):
    parts = reading(menus, menu, said)
    assert ASKS in parts, parts
    assert hidden not in notes(parts), parts


@pytest.mark.parametrize("menu", BOTH)
@pytest.mark.parametrize(
    ("said", "allowed"),
    [
        # The name search strips numbers: a card number in the sentence must
        # not end as another dish named by a wish word ("Garnelen" in
        # "Sommerrollen mit Garnelen").
        ("die 13, aber mit Garnelen", {"13"}),
        ("die 13, dann aber mit Garnelen", {"13"}),
        ("die 99 mit Garnelen", set()),
        ("die 99, aber mit Garnelen", set()),
        ("die 99, und mit Salami", set()),
        ("S12 und mit 2 Garnelen", {"S12"}),
        ("Frühlingsrollen, doch die 24", {"24"}),
        ("Frühlingsrollen, doch die 24, ohne Koriander", {"24"}),
        ("Ente knusprig und die 13 aber", {"13"}),
        # A number taken back before a card number with a wish behind it.
        ("die 23, quatsch, die 3 und mit Reis", set()),
        ("Ente knusprig und die 13 aber mit Reis", {"13"}),
        ("die Frühlingsrollen und die 24 aber ich habe eine Erdnussallergie", {"24"}),
        ("Frühlingsrollen und die 24 - aber ich vertrage keine Milch", {"24"}),
        (
            "die 23 ohne Zwiebeln, also Pho Bo aber ich habe eine Erdnussallergie",
            {"23", "13"},
        ),
        (
            "Pizza mit Salami und die S12, aber bitte ohne Koriander bitte die Ente",
            {"60", "S12"},
        ),
    ],
)
def test_a_number_beside_a_wish_is_never_lost(menus, menu, said, allowed):
    parts = reading(menus, menu, said)
    assert ASKS in parts, parts
    assert set(booked(parts)) <= allowed, parts


@pytest.mark.parametrize(
    ("menu", "said", "expected"),
    [
        # An ingredient that only stands inside a name stays in the note.
        # "Zwiebeln" stands in "Rind mit Zwiebeln" of the eval menu and asks
        # there (#1182 E); "Sellerie" stands in no name.
        (
            "eval",
            "die 13 ohne Koriander und Sellerie",
            [("13", "ohne Koriander und Sellerie")],
        ),
        (
            "test",
            "die 13 ohne Koriander und Zwiebeln",
            [("13", "ohne Koriander und Zwiebeln")],
        ),
        (
            "eval",
            "die 13 ohne Zwiebeln und Koriander",
            [("13", "ohne Zwiebeln und Koriander")],
        ),
        (
            "eval",
            "die 13 ohne Koriander, Sellerie und Knoblauch",
            [("13", "ohne Koriander, Sellerie und Knoblauch")],
        ),
        (
            "eval",
            "die 13 keine Zwiebeln und kein Koriander",
            [("13", "keine Zwiebeln und kein Koriander")],
        ),
        (
            "eval",
            "die 13 ohne Koriander und ohne Zwiebeln",
            [("13", "ohne Koriander und ohne Zwiebeln")],
        ),
        # A dish named in full behind a removal stays a position of its own.
        (
            "eval",
            "die 23 ohne Karotten und Pho Bo",
            [("23", "ohne Karotten"), ("13", None)],
        ),
        (
            "test",
            "die 23 ohne Karotten und Pho Bo",
            [("23", "ohne Karotten"), ("13", None)],
        ),
        ("eval", "die 13 ohne Koriander", [("13", "ohne Koriander")]),
    ],
)
def test_a_plain_removal_list_is_still_read(menus, menu, said, expected):
    assert reading(menus, menu, said) == expected


@pytest.mark.parametrize("menu", BOTH)
@pytest.mark.parametrize(
    "said", ["die 13, gerne mit Garnelen", "die 13, gar keine Zwiebeln"]
)
def test_a_wish_after_a_filler_is_no_dish_of_its_own(menus, menu, said):
    """A filler the readers do not know in front of a wish: the wish stays on
    the 13 or the sentence asks, never the 24 or the 40 by a wish word."""
    parts = reading(menus, menu, said)
    assert booked(parts) in (["13"], []), parts
    assert booked(parts) or ASKS in parts, parts


def test_a_dish_of_the_card_behind_an_allergy_is_asked_about(menus):
    """The Pad Thai behind the allergy is not lost (eval menu, which has it).
    On a card without it the piece is an unknown word in the note: see the
    open decision on #1110 about an article in front of a piece."""
    parts = reading(
        menus, "eval", "die 13, ich habe eine Erdnussallergie, und eine Pad Thai"
    )
    assert parts == [ASKS], parts


def test_anstattdessen_swaps_like_stattdessen(menus):
    """ "anstattdessen Nudeln" is the priced option, not an unpriced note."""
    session, tenant = menus
    found = search_menu(
        session, tenant("test"), "die 47 ohne Reis, anstattdessen Nudeln", now=NOW
    )
    assert [h.number for h in found.results] == ["47"]
    assert found.wish is not None
    assert found.wish.option == "Nudeln"
    assert found.wish.price_delta_cents == 300


@pytest.mark.parametrize(
    "said",
    [
        # The start of a dish name: "Soße" begins "Soße Chop Suey".
        "die 13 ohne Koriander und Soße",
        "die 13 ohne Koriander, Soße",
        # Any later word of a name (Maxi, 12.12.2026, #1182 E, replacing
        # decision 1 on #1110): run E of #1119 put these into the note.
        "Die 13 ohne Koriander und Nigiri.",
        "Die 13 ohne Koriander und Reis mit Huhn.",
        "Die 13 ohne Koriander und die großen Frühlingsrollen.",
        "die 13 ohne Koriander, Maki",
        # A plain removal of a word that stands in a name asks too: Maxi
        # accepted that cost ("Nudeln" of "Gebratene Nudeln").
        "die 13 ohne Koriander und Nudeln",
        "die 13 ohne Koriander, Zwiebeln und Knoblauch",
        "die 13 ohne Koriander und Zwiebeln",
        # Further in the list, and behind a removal said after an addition.
        "die 13 ohne Koriander, ohne Sellerie und Nigiri",
        "die 13 mit Garnelen, ohne Koriander und Nigiri",
        "die 13 ohne Koriander, Karotten und Garnelen",
        # A swap word in front of a dish (deep review of #1182 E).
        "die 13 ohne Koriander, dafür die Nigiri",
        "die 13 ohne Koriander, lieber Nigiri",
        "Die 13 ohne Koriander und lieber noch eine Pad Thai",
        # Tofu is no option of the Pho Bo, so it may be the Gemüse mit Tofu.
        "Pho Bo ohne Huhn, dafür Tofu",
        # A dish with a removal of its own behind an addition.
        "Pho Bo mit Garnelen und Nigiri ohne Wasabi",
    ],
)
def test_any_word_of_a_dish_name_behind_a_removal_asks(menus, said):
    parts = reading(menus, "eval", said)
    assert parts == [ASKS], parts


NOT_ON_THE_CARD = [
    (menu, said)
    for said in [
        # A piece with an article or a count that the card does not have
        # (Maxi, 08.12.2026, decision 2 on #1110).
        "die 13, ich habe eine Erdnussallergie, und eine Pad Thai",
        "die 13 ohne Koriander und ein Schnitzel",
        "die 13 ohne Koriander und zwei Schnitzel",
        "die 13 ohne Koriander, einmal Schnitzel",
        # A new sentence behind the wish.
        "die 13 ohne Zwiebeln. Und Schnitzel",
        "die 13 mit Erdnusssauce. Und Schnitzel",
    ]
    for menu in BOTH
    # The eval menu has the Pad Thai: that sentence is covered above.
    if not (menu == "eval" and "Pad Thai" in said)
]


@pytest.mark.parametrize(("menu", "said"), NOT_ON_THE_CARD)
def test_a_piece_the_card_does_not_have_is_asked_about(menus, menu, said):
    parts = reading(menus, menu, said)
    # Asked as the whole sentence, or as a position of its own that says the
    # card does not have it; never hidden in the note.
    assert ASKS in parts, parts
    assert "schnitzel" not in notes(parts) and "pad thai" not in notes(parts), parts


@pytest.mark.parametrize("menu", BOTH)
@pytest.mark.parametrize(
    ("said", "note"),
    [
        # A full dish name behind a removal stays a position of its own.
        ("die 23 ohne Karotten und Pho Bo", None),
        # Ingredient lists, a closing word and a second removal stay notes.
        (
            "die 13 ohne Koriander, Sellerie und Knoblauch",
            "ohne Koriander, Sellerie und Knoblauch",
        ),
        (
            "die 13 ohne Zwiebeln und ohne eine Karotte",
            "ohne Zwiebeln und ohne eine Karotte",
        ),
        ("die 13 ohne Zwiebeln. Danke.", None),
        # A thank-you after a full stop is no order (deep review 08.12.2026).
        ("die 13 ohne Zwiebeln. Und danke.", None),
        # A closing phrase or a further removal after a full stop is no order
        # (deep review of #1178, #1170).
        ("die 13 ohne Zwiebeln. Und das war's.", None),
        ("die 13 ohne Zwiebeln. Und das ist alles.", None),
        ("die 13 ohne Koriander. Und ohne Zwiebeln.", None),
        ("die 13 ohne Zwiebeln und eine Erdnussallergie", None),
    ],
)
def test_what_is_no_dish_stays_read(menus, menu, said, note):
    parts = reading(menus, menu, said)
    assert ASKS not in parts, parts
    assert booked(parts)[0] in ("13", "23"), parts
    if note is not None:
        assert parts[0] == (booked(parts)[0], note), parts


def test_a_whole_name_behind_a_removal_stays_a_position(menus):
    """ "Pizza" is a whole name on the test menu: booked as decision 1 keeps it."""
    assert reading(menus, "test", "die 23 ohne Karotten und Pizza") == [
        ("23", "ohne Karotten"),
        ("62", None),
    ]


# Deep review of 08.12.2026 on #1110: what the first draft read worse than
# `main`. Each sentence names every dish it books; none may be lost or merged.
@pytest.mark.parametrize(
    ("menu", "said", "expected"),
    [
        # 1. A second dish whose name holds "mit" is a dish, not a wish.
        (
            "eval",
            "die 13 ohne Koriander und Rind mit Zwiebeln",
            [("13", "ohne Koriander"), ("40", None)],
        ),
        (
            "eval",
            "Pho Bo ohne Koriander und Chop Suey mit Huhn",
            [("13", "ohne Koriander"), ("45", None)],
        ),
        # 2. Another spelling or a lead word in front of the dish.
        (
            "eval",
            "die 13 ohne Koriander und Wan Tan Suppe",
            [("13", "ohne Koriander"), ("12", None)],
        ),
        (
            "eval",
            "die 13 ohne Koriander und Miso Suppe",
            [("13", "ohne Koriander"), ("10", None)],
        ),
        (
            "eval",
            "die 13 ohne Koriander und auch Frühlingsrollen",
            [("13", "ohne Koriander"), ("23", None)],
        ),
        (
            "eval",
            "die 13 ohne Koriander und Gebratenen Reis",
            [("13", "ohne Koriander"), ("31", None)],
        ),
        # 3. A dish said with its own number.
        ("eval", "Pho Bo die 13", [("13", None)]),
        ("eval", "Frühlingsrollen die drei und zwanzig", [("23", None)]),
        ("eval", "Frühlingsrollen die 23 und Gyoza", [("23", None), ("22", None)]),
        # 4. A wish piece that only extends the dish before it keeps the
        # positions in front of it.
        # A word of another name in that wish asks (#1182 E).
        (
            "eval",
            "Gyoza und Pho Bo ohne Koriander und Zwiebeln",
            [("22", None), ASKS],
        ),
        # A shortened second dish with a wish of its own, behind a dish
        # without one (Codex, PR #1178).
        (
            "eval",
            "Pho Bo und Rind ohne Zwiebeln",
            [("13", None), ("40", "ohne Zwiebeln")],
        ),
        # 5. "und Salat" inside the dish's own name.
        ("names", "Schnitzel mit Pommes und Salat", [("70", None)]),
        # 6. A word of a name that looks like a card code.
        (
            "names",
            "Schnitzel mit Pommes und Salat ohne Zwiebeln",
            [("70", "ohne Zwiebeln")],
        ),
        ("names", "Rumpsteak 200g", [("72", None)]),
        ("names", "einmal Rumpsteak 200g ohne Pfeffer", [("72", "ohne Pfeffer")]),
        # 7. "die 2" in front of a dish is its count.
        ("eval", "die 2 Stück Frühlingsrollen", [("23", None)]),
        ("eval", "die 2 großen Frühlingsrollen", [("23", None)]),
    ],
)
def test_what_main_read_right_stays_read(menus, menu, said, expected):
    assert reading(menus, menu, said) == expected


@pytest.mark.parametrize("menu", BOTH)
def test_a_dish_in_the_wish_of_a_later_piece_keeps_the_first(menus, menu):
    """4. Only the piece with the hidden dish asks; Pho Bo stays booked."""
    parts = reading(
        menus, menu, "Ente knusprig und Pho Bo ohne Koriander plus Frühlingsrollen"
    )
    assert parts == [("47", None), ASKS], parts


@pytest.mark.parametrize("menu", BOTH)
def test_a_number_not_on_the_card_beside_a_wish_says_so(menus, menu):
    """Nit: "die 99" is not on the card; the search says that instead of asking
    which number was meant (`main` answered not_found)."""
    session, tenant = menus
    with pytest.raises(NotFound):
        search_menu(session, tenant(menu), "die 99, aber mit Garnelen", now=NOW)


# Deep review of #1178 (#1170): what the merged code read worse than the code
# before it, or still lost. Each sentence names every dish it books.
@pytest.mark.parametrize(
    ("menu", "said", "expected"),
    [
        # A dish whose own name holds "mit" carries no wish: the next dish is
        # a position of its own, not a wish of a shorter name.
        ("test", "Pizza mit Salami und Pilzen", [("60", None), ("61", None)]),
        # A whole name behind a spoken "ne".
        (
            "eval",
            "Pho Bo ohne Koriander und ne Pad Thai",
            [("13", "ohne Koriander"), ("34", None)],
        ),
    ],
)
def test_what_the_code_before_1178_read_right_stays_read(menus, menu, said, expected):
    assert reading(menus, menu, said) == expected


@pytest.mark.parametrize(
    ("menu", "said", "number"),
    [
        # The third ingredient of a removal list is judged against the
        # position it would join, not the bare piece before it.
        ("eval", "die 13 ohne Koriander, Sellerie und Knoblauch", "13"),
        ("test", "Pizza ohne Oliven, Sardellen und Kapern", "62"),
    ],
)
def test_every_ingredient_of_a_removal_list_stays_in_the_note(
    menus, menu, said, number
):
    assert booked(reading(menus, menu, said)) == [number]


@pytest.mark.parametrize(
    ("menu", "said"),
    [
        # An ingredient deep in a removal list that is a word of a name
        # ("Garnelen" of "Sommerrollen mit Garnelen", "Salami" of "Pizza mit
        # Salami") asks and books nothing on its own (#1182 E).
        ("eval", "die 13 ohne Koriander, Zwiebeln und Garnelen"),
        ("test", "Pizza ohne Oliven, Salami und Pilze"),
        ("test", "die 13 ohne Koriander und Garnelen"),
    ],
)
def test_a_name_word_in_a_removal_list_asks(menus, menu, said):
    assert reading(menus, menu, said) == [ASKS]


@pytest.mark.parametrize(
    ("said", "hidden"),
    [
        # A lead word the other readers know ("zusätzlich", "außerdem").
        ("die 13 ohne Zwiebeln und zusätzlich Ente", "ente"),
        ("die 13 ohne Zwiebeln und außerdem Gyoza", "gyoza"),
        # A pause or a dash as the speech engine writes it.
        ("die 13 ohne Zwiebeln… Pad Thai", "pad thai"),
        ("die 13 ohne Zwiebeln \u2013 Pad Thai", "pad thai"),
    ],
)
def test_a_dish_behind_more_lead_words_and_marks_is_not_hidden(menus, said, hidden):
    parts = reading(menus, "eval", said)
    assert hidden not in notes(parts), parts


@pytest.mark.parametrize(
    "said",
    [
        # A card letter or a card number in front of a dish named otherwise.
        "die 35a Bun Cha",
        # The same dish named twice, once with a dish in its wish.
        "die 13, Pho Bo ohne Koriander plus Gyoza",
    ],
)
def test_a_number_beside_another_name_is_never_dropped(menus, said):
    parts = reading(menus, "eval", said)
    assert ASKS in parts, parts
    assert booked(parts) == [], parts


def test_a_weight_is_no_card_letter(menus):
    """ "300g" is a weight, not the card number 300 with the letter g."""
    session, tenant = menus
    found = search_menu(session, tenant("names"), "Rumpsteak 300g", now=NOW)
    assert [h.number for h in found.results] == ["72"]


def test_a_dish_in_the_wish_of_an_unclear_dish_is_asked_about(menus):
    """ "Pho" is the 13 or the 14; the Gyoza behind its wish is asked about
    instead of riding along in the open wish."""
    session, tenant = menus
    with pytest.raises(Ambiguous) as asked:
        search_menu(session, tenant("eval"), "Pho ohne Koriander und Gyoza", now=NOW)
    assert "Gyoza" in (asked.value.say or ""), asked.value.say


@pytest.mark.parametrize(
    ("menu", "said", "expected"),
    [
        # An ingredient behind a dish whose own name holds "mit" stays its
        # wish, as on `main` (second deep review of #1170).
        ("eval", "Rind mit Zwiebeln und Garnelen", ["40"]),
        ("eval", "Gemüse mit Tofu und Zwiebeln", ["42"]),
        # "Nudeln" behind a removal asks, also as "Nudeln extra": it is a word
        # of "Gebratene Nudeln" (Maxi, 12.12.2026, #1182 E).
        ("eval", "Pho Bo ohne Koriander und Nudeln extra", []),
        # Behind a wish that removes nothing only the start of a name asks;
        # the Nigiri is then declined as a wish (docs/24, review points of
        # #1178).
        ("eval", "Pho Bo mit Nudeln extra und Garnelen", ["13"]),
        ("eval", "Pho Bo mit Garnelen und Nigiri", ["13"]),
        ("eval", "die 13 mit Koriander, Zwiebeln und Garnelen", ["13"]),
        # A card number in front of a later word of another name is asked
        # for, never dropped for that dish.
        ("eval", "die 13 Reis", []),
        ("eval", "die 13 klein", []),
    ],
)
def test_what_main_read_right_stays_read_after_1170(menus, menu, said, expected):
    assert booked(reading(menus, menu, said)) == expected


@pytest.mark.parametrize(
    ("menu", "said"),
    [
        # After a full stop a filler or a swap word in front still orders.
        ("test", "die 13 ohne Zwiebeln. Und bitte ein Schnitzel."),
        ("eval", "die 13 ohne Koriander. Und dafür Gyoza."),
        ("eval", "Pho Bo ohne Koriander. Dazu bitte eine Cola."),
    ],
)
def test_a_filler_in_front_of_an_order_still_asks(menus, menu, said):
    parts = reading(menus, menu, said)
    assert ASKS in parts, parts


@pytest.mark.parametrize(
    "said",
    [
        # A card letter said apart and a lettered number in a wish.
        "Bun Cha die 35 b",
        "die 13 ohne Koriander plus 35c",
    ],
)
def test_a_card_letter_is_still_read(menus, said):
    parts = reading(menus, "eval", said)
    assert parts in ([("35b", None)], [ASKS]), parts


@pytest.mark.parametrize(
    ("said", "expected"),
    [
        # Behind a "mit" name only a piece that makes another name with its
        # dish part stays a dish; a sauce of the same kind asks, as on `main`.
        ("Ente mit Mango und süß-sauer", []),
        # Inside a sentence a filler in front keeps a piece a wish.
        ("Pho Bo ohne Koriander, aber bitte eine große Portion", ["13"]),
        ("Pad Thai ohne Erdnüsse, und bitte ein Besteck", ["34"]),
    ],
)
def test_the_sweep_of_the_second_review_reads_as_main(menus, said, expected):
    assert booked(reading(menus, "eval", said)) == expected


@pytest.mark.parametrize(
    ("said", "number"),
    [
        # An option of the ordered dish, also said as a swap (deep review of
        # #1182 E): "Nudeln statt Reis" of the 33 and the 41, Tofu and
        # Garnelen of the 32 and the 30.
        ("Die 33 ohne Koriander, Nudeln statt Reis", "33"),
        ("Die 41 ohne Koriander, Nudeln statt Reis.", "41"),
        ("Die 32 ohne Huhn, aber dafür Tofu.", "32"),
        ("Die 30 ohne Huhn, aber dafür Garnelen.", "30"),
        ("Die 30 ohne Zwiebeln, mit Spiegelei und Garnelen.", "30"),
        # A word of the ordered dish's own name.
        ("Ente süß-sauer ohne Ananas, aber nicht zu süß", "48"),
        ("Die 47 ohne Gurke, schön knusprig bitte.", "47"),
        # An allergy denial removes nothing.
        ("Pho Bo mit Garnelen, keine Allergien, und Nudeln extra.", "13"),
    ],
)
def test_what_belongs_to_the_ordered_dish_stays_its_wish(menus, said, number):
    parts = reading(menus, "eval", said)
    assert ASKS not in parts and booked(parts) == [number], parts


@pytest.mark.parametrize(
    "said",
    [
        "Die 13 ohne Koriander, ich bin allergisch gegen Garnelen.",
        "Die 13 ohne Zwiebeln, ich vertrage keine Garnelen.",
        # The allergy's list runs on behind "und" (Codex, PR #1242).
        "Pho Bo ohne Koriander, ich bin allergisch gegen Erdnüsse und Garnelen",
        "Die 13 ohne Koriander, ich bin allergisch gegen Erdnüsse, Sesam und Garnelen.",
        # The wish starts with the allergy itself (Codex, PR #1242).
        "Pho Bo ich vertrage keine Milch und Garnelen",
        # The allergy word after its list (Codex, PR #1242).
        "Pho Bo ohne Koriander, gegen Garnelen und Erdnüsse bin ich allergisch",
    ],
)
def test_an_allergy_behind_a_removal_names_no_dish(menus, said):
    """Garnelen stand in "Sommerrollen mit Garnelen"; the allergy stays the
    13's note instead of a question that drops it."""
    parts = reading(menus, "eval", said)
    assert booked(parts) == ["13"], parts
    assert "allergie:" in notes(parts) and "garnelen" in notes(parts), parts


@pytest.mark.parametrize(
    "said",
    [
        "Die 13 ohne Koriander, Garnelen und Erdnüsse vertrage ich nicht.",
        # The negation behind the list (Codex, PR #1242).
        "Pho Bo ohne Koriander, ich vertrage Erdnüsse und Garnelen nicht",
        # The allergy's list in a sentence of its own.
        "Die 13 ohne Koriander, ich bin allergisch. Gegen Garnelen und Erdnüsse.",
    ],
)
def test_an_intolerance_around_its_list_names_no_dish(menus, said):
    """The Garnelen stay on the 13's note instead of a question that drops
    the rest of the sentence (Codex, PR #1242)."""
    parts = reading(menus, "eval", said)
    assert booked(parts) == ["13"] and "garnelen" in notes(parts), parts


@pytest.mark.parametrize(
    ("said", "asks"),
    [
        # A name that starts with a wish word still asks, as on `main`.
        ("die 13 ohne Koriander und extra Reis", True),
        # Prepositions and possessives of names name no dish.
        ("die 13 ohne Koriander, in einer Box", False),
        ("die 13 ohne Koriander, für meine Frau", False),
        ("die 13 ohne Koriander, ich meine ohne Petersilie", False),
    ],
)
def test_words_of_names_behind_a_removal(menus, said, asks):
    parts = reading(menus, "names", said)
    assert (ASKS in parts) is asks, parts
    if not asks:
        assert booked(parts) == ["13"], parts


@pytest.mark.parametrize(
    ("said", "numbers"),
    [
        ("Ente ohne Koriander, süß-sauer", ["47", "48", "49"]),
        ("Curry ohne Zwiebeln und Huhn", ["32", "33", "41"]),
    ],
)
def test_a_word_of_an_unclear_dish_is_left_to_its_question(menus, said, numbers):
    """A later word of one of the hits is that dish's question ("Meinen Sie
    Nummer 47 ..."), not a question about another dish in the wish."""
    session, tenant = menus
    found = search_menu(session, tenant("eval"), said, now=NOW)
    assert [h.number for h in found.results] == numbers


def test_a_dish_wins_over_an_ingredient_that_is_a_name_word(menus):
    """The question names the Ente, not the Zwiebeln before it, so an answer
    "zum Wunsch" cannot leave the Ente in the note."""
    session, tenant = menus
    with pytest.raises(Ambiguous) as asked:
        search_menu(
            session,
            tenant("eval"),
            "die 13 ohne Koriander, Zwiebeln und Ente",
            now=NOW,
        )
    assert "„Ente“" in (asked.value.say or ""), asked.value.say
