"""A dish behind a wish is never lost in the kitchen note or taken for
another dish (#1110, hard rules 1 and 2).

What follows a wish behind "und", a comma or a full stop is a further
ingredient or a dish, and the words alone do not always tell. The search reads
it as a dish when it starts like a dish of the card (a name, an alias or a card
number) and then asks; an ingredient word that only stands inside a name
("Zwiebeln" in "Rind mit Zwiebeln", "Garnelen" in "Sommerrollen mit Garnelen")
stays part of the wish. A card number the name search would strip makes the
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
    + "72;Rumpsteak 200g;Hauptgerichte;19,90;;ja\n",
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
        (
            "eval",
            "die 13 ohne Koriander und Zwiebeln",
            [("13", "ohne Koriander und Zwiebeln")],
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
            "die 13 ohne Koriander, Zwiebeln und Knoblauch",
            [("13", "ohne Koriander, Zwiebeln und Knoblauch")],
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
    ("menu", "said", "hidden"),
    [
        # Only the start of a dish name behind a removal (Maxi, 08.12.2026,
        # decision 1 on #1110): "Soße" begins "Soße Chop Suey".
        ("eval", "die 13 ohne Koriander und Soße", "soße"),
        ("eval", "die 13 ohne Koriander, Soße", "soße"),
    ],
)
def test_the_start_of_a_dish_name_behind_a_removal_asks(menus, menu, said, hidden):
    parts = reading(menus, menu, said)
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
            "die 13 ohne Koriander, Zwiebeln und Knoblauch",
            "ohne Koriander, Zwiebeln und Knoblauch",
        ),
        (
            "die 13 ohne Zwiebeln und ohne eine Karotte",
            "ohne Zwiebeln und ohne eine Karotte",
        ),
        ("die 13 ohne Zwiebeln. Danke.", None),
        # A thank-you after a full stop is no order (deep review 08.12.2026).
        ("die 13 ohne Zwiebeln. Und danke.", None),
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
        (
            "eval",
            "Gyoza und Pho Bo ohne Koriander und Zwiebeln",
            [("22", None), ("13", "ohne Koriander und Zwiebeln")],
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
