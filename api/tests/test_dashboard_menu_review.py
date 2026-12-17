"""The review of a menu intake (#572 PR 3): rows beside the sanitised pages,
loaded from the extraction's CSV set or typed, the importer's findings on the
rows, every price confirmed by the operator before the import, and the
intake's files deleted once the import succeeded. No allergen data on this way
in. Against a scratch operator database and a mock stack, as the intake and
menu import tests."""

import httpx
import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, select

from api.dashboard import app as web
from api.dashboard import customers, review
from api.dashboard.models import MenuIntake
from api.dashboard.text import text as words
from api.domain.menu import importer
from api.tests import test_dashboard_customers as base
from api.tests.test_dashboard_customer_detail import STALE, _stack, _world
from api.tests.test_dashboard_customers import _config, _factory, _hull, _signed_in
from api.tests.test_dashboard_intakes import _csrf, _open, _sanitised, _upload
from api.tests.test_dashboard_menu_import import _answer, _hidden, _importer, _report

operator_url = base.operator_url
sessions = base.sessions
clock = base.clock
client = base.client
factors = base.factors

PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 64

EXTRACTED = (
    "number;name;category;price_eur;description;page;unreadable\n"
    "12;Pho Bo;Suppen;9,50;Rindfleisch;1;nein\n"
    "13;Pho Ga;Suppen;8,90;;1;ja\n"
    "47;Ente knusprig;Hauptgerichte;15,50;;2;nein\n"
)
OPTIONS = "number;group_name;option_name;price_delta_eur;is_default;required\n47;Groesse;gross;2,00;nein;nein\n"
ALIASES = "number;alias\n12;Pho mit Rind\n47;die knusprige Ente\n"
ALLERGENS = "number;allergen_codes;confirmed_by\n12;A,C;model\n"


# --- the rows, without a database ----------------------------------------------


def test_the_set_carries_no_allergen_file_and_only_given_parts():
    draft = review.loaded(
        {
            importer.MENU_FILE: EXTRACTED,
            importer.ALIASES_FILE: ALIASES,
            importer.ALLERGENS_FILE: ALLERGENS,
        },
        pages=2,
    )

    files = review.files(draft)

    assert set(files) == {importer.MENU_FILE, importer.ALIASES_FILE}
    plan = importer.parse(files)
    assert plan.ok, plan.errors
    assert plan.items["12"].price_cents == 950
    assert plan.allergens == {}
    assert plan.aliases["47"] == {"die knusprige ente"}


def test_loaded_rows_keep_their_page_and_start_unconfirmed():
    draft = review.loaded(
        {importer.MENU_FILE: EXTRACTED, importer.OPTIONS_FILE: OPTIONS}, pages=1
    )

    assert [(i.number, i.page, i.unreadable) for i in draft.items] == [
        ("12", 1, False),
        ("13", 1, True),
        # Page 2 of the extraction is no page of this intake.
        ("47", review.NO_PAGE, False),
    ]
    assert review.unconfirmed(draft) == 4
    assert draft.options[0].delta == "2,00" and not draft.options[0].price_ok


def test_the_importers_findings_land_on_the_row_they_name():
    draft = review.Draft(
        [
            review.Item(number="12", name="Pho", category="Suppen", price="9.50"),
            review.Item(
                number="13",
                name="Pho Ga",
                category="Suppen",
                price="8,90",
                unreadable=True,
            ),
            # A Cyrillic o (U+043E) inside a Latin word.
            review.Item(
                number="14", name="Ph\u043e Chay", category="Suppen", price="7,90"
            ),
        ],
        [review.Option("13", "Groesse", "gross", "1,00")],
    )

    found = review.check(
        draft,
        errors=["menu_items.csv Zeile 3: Kategorie fehlt"],
        warnings=[
            "item_options.csv Zeile 2: odd",
            "Alias „ente“ führt zu mehreren Gerichten: 12, 13",
        ],
    )

    assert found.errors == 2
    assert "9.50" in found.items[0][0]
    assert "menu_items.csv Zeile 3: Kategorie fehlt" in found.items[1]
    assert found.general == [
        "Warning: Alias „ente“ führt zu mehreren Gerichten: 12, 13"
    ]
    assert any("could not read" in line for line in found.items[1])
    assert any("mixes alphabets" in line for line in found.items[2])
    assert found.options[0] == [
        "Warning: item_options.csv Zeile 2: odd",
        "Warning: this group has no default option.",
    ]


@pytest.mark.parametrize("huge", ["9" * 4301, "10000000", "12345678,90"])
def test_a_price_with_more_than_seven_euro_digits_is_flagged(huge):
    """The bound of the importer's parse_eur: above 9.999.999,99 EUR the
    cents no longer fit the Integer column."""
    draft = review.Draft(
        [review.Item(number="12", name="Pho", category="Suppen", price=huge)],
        [review.Option("12", "Groesse", "gross", f"-{huge}", True, True)],
    )

    found = review.check(draft, errors=[], warnings=[])

    assert found.errors == 2
    assert found.items[0] == [words("review.price_form", price=huge)]
    assert found.options[0] == [words("review.delta_form", delta=f"-{huge}")]


def test_a_price_in_digits_of_another_script_is_flagged():
    draft = review.Draft(
        [review.Item(number="12", name="Pho", category="Suppen", price="\u09ea,90")],
        [],
    )

    assert review.check(draft, errors=[], warnings=[]).errors == 1


def test_a_stack_line_number_of_thousands_of_digits_is_no_crash():
    """The stack's answer is outside input (docs/23): `int` refuses a run of
    more than 4300 digits."""
    draft = review.Draft(
        [review.Item(number="12", name="Pho", category="Suppen", price="9,50")], []
    )

    found = review.check(
        draft, errors=["menu_items.csv Zeile " + "9" * 4400 + ": x"], warnings=[]
    )

    assert found.errors == 1


def test_a_field_longer_than_the_csv_reader_takes_is_refused_as_a_value_error():
    huge = "number;name;category;price_eur\n12;Pho;Suppen;" + "9" * 131_073 + "\n"

    with pytest.raises(ValueError, match="131072"):
        review.loaded({importer.MENU_FILE: huge}, pages=1)


def test_the_largest_price_is_not_flagged():
    draft = review.Draft(
        [review.Item(number="12", name="Pho", category="Suppen", price="9999999,99")],
        [review.Option("12", "Groesse", "gross", "-9999999,99", default=True)],
    )

    assert review.check(draft, errors=[], warnings=[]).errors == 0


def test_an_option_is_spread_over_a_category_or_numbers_once():
    draft = review.loaded({importer.MENU_FILE: EXTRACTED}, pages=2)

    by_category = review.spread(draft, "suppen", "Einlage", "mit Ente", "2,00")
    again = review.spread(draft, "Suppen", "Einlage", "mit Ente", "2,00")
    by_number = review.spread(draft, "47, 99", "Einlage", "mit Ente", "2,00")

    assert (by_category, again, by_number) == (2, 0, 1)
    assert [o.number for o in draft.options] == ["12", "13", "47"]
    assert not any(o.price_ok for o in draft.options)


def test_stored_junk_becomes_empty_rows_not_an_error():
    draft = review.from_json(
        {"items": [{"page": -3, "price_ok": "yes", "name": 7}, "x"], "options": "no"}
    )

    assert draft.items == [review.Item(), review.Item()]
    assert draft.options == []


# --- the pages -----------------------------------------------------------------


@pytest.fixture
def volume(tmp_path, monkeypatch):
    from api.dashboard.config import settings

    monkeypatch.setattr(settings, "operator_intake_dir", str(tmp_path))
    return tmp_path


@pytest.fixture
def stack(sessions, monkeypatch, volume):
    _world(sessions, monkeypatch, alpha=_stack("alpha"))
    seen: list[dict] = []
    monkeypatch.setattr(customers, "_import_client", _factory(_importer(seen)))
    return seen


def _intake(client, volume, pages: int = 2) -> str:
    intake = _open(client)
    answer = _upload(client, intake, PNG)
    assert answer.status_code == 201, answer.text
    _sanitised(volume, intake, answer.json()["file"], pages)
    return intake


def _fields(draft: review.Draft) -> dict[str, str]:
    """The review form as the page posts it."""
    form = {"items": str(len(draft.items)), "options": str(len(draft.options))}
    for i, item in enumerate(draft.items):
        at = f"item-{i}-"
        form |= {
            at + "page": str(item.page),
            at + "number": item.number,
            at + "name": item.name,
            at + "category": item.category,
            at + "price": item.price,
            at + "description": item.description,
            at + "aliases": item.aliases,
        }
        form |= {at + "price_ok": "on"} if item.price_ok else {}
        form |= {} if item.active else {at + "inactive": "on"}
    for i, option in enumerate(draft.options):
        at = f"option-{i}-"
        form |= {
            at + "number": option.number,
            at + "group": option.group,
            at + "option": option.option,
            at + "delta": option.delta,
        }
        form |= {at + "default": "on"} if option.default else {}
        form |= {at + "price_ok": "on"} if option.price_ok else {}
    return form


def _post(
    client, intake: str, draft: review.Draft, action: str, step: str = "", **more
):
    """The form posted from the review page as it stands (its `seen`)."""
    page = client.get(f"/customers/alpha/intakes/{intake}/review")
    data = {
        "csrf_token": _csrf(client),
        "seen": _hidden(page.text, "seen") if page.status_code == 200 else "",
        "action": action,
        "reason": "menu_change",
        "reference": "572",
        **_fields(draft),
        **more,
    }
    return client.post(
        f"/customers/alpha/intakes/{intake}/review{step}",
        data=data,
        follow_redirects=False,
    )


def _stored(sessions, intake: str) -> MenuIntake:
    with sessions() as db:
        found = db.scalar(select(MenuIntake).where(MenuIntake.id == intake))
        assert found is not None
        return found


def _confirmed(draft: review.Draft) -> review.Draft:
    for item in draft.items:
        item.price_ok = True
    for option in draft.options:
        option.price_ok = True
    return draft


def test_loaded_rows_are_stored_and_shown_beside_their_page(
    client, factors, clock, sessions, stack, volume
):
    _signed_in(client, factors, clock)
    intake = _intake(client, volume)

    answer = client.post(
        f"/customers/alpha/intakes/{intake}/review",
        data={
            "csrf_token": _csrf(client),
            "action": "load",
            "menu_items.csv": EXTRACTED,
            "item_allergens.csv": ALLERGENS,
        },
    )

    assert answer.status_code == 200, answer.text
    assert "3 dishes and 0 options loaded" in answer.text
    assert 'alt="Page 1 of the menu"' in answer.text
    assert 'name="item-2-name" value="Ente knusprig"' in answer.text
    assert "allergen_codes" not in str(_stored(sessions, intake).draft)
    assert len(review.from_json(_stored(sessions, intake).draft).items) == 3
    page = client.get(f"/customers/alpha/intakes/{intake}/review")
    assert 'value="Pho Bo"' in page.text and "3 prices still open" in page.text
    assert stack == []


def test_a_dish_is_added_to_a_page_and_a_removed_row_goes(
    client, factors, clock, sessions, stack, volume
):
    _signed_in(client, factors, clock)
    intake = _intake(client, volume)
    draft = review.loaded({importer.MENU_FILE: EXTRACTED}, pages=2)

    added = _post(client, intake, draft, "add:2", **{"item-0-drop": "on"})

    stored = review.from_json(_stored(sessions, intake).draft)
    assert added.status_code == 200, added.text
    assert [(i.number, i.page) for i in stored.items] == [("13", 1), ("47", 2), ("", 2)]


def test_the_import_waits_until_every_price_is_confirmed(
    client, factors, clock, sessions, stack, volume
):
    _signed_in(client, factors, clock)
    intake = _intake(client, volume)
    draft = _confirmed(review.loaded({importer.MENU_FILE: EXTRACTED}, pages=2))
    draft.items[2].price_ok = False
    # A tick counts for a price the page showed (#1272): the rows are saved first.
    _post(client, intake, draft, "save")

    checked = _post(client, intake, draft, "check", "/import")
    fields = {
        "checked": _hidden(checked.text, "checked"),
        "once": _hidden(checked.text, "once"),
    }
    refused = _post(client, intake, draft, "import", "/import", **fields)

    assert checked.status_code == 200, checked.text
    assert "1 price still wait" in checked.text
    assert 'value="import"' not in checked.text
    assert refused.status_code == 409
    assert "1 still open" in refused.text
    assert [s["body"]["dry_run"] for s in stack] == [True]
    assert _stored(sessions, intake).deleted_at is None


def test_a_checked_and_confirmed_menu_is_imported_and_its_intake_deleted(
    client, factors, clock, sessions, stack, volume
):
    _signed_in(client, factors, clock)
    intake = _intake(client, volume)
    draft = _confirmed(
        review.loaded(
            {importer.MENU_FILE: EXTRACTED, importer.ALIASES_FILE: ALIASES}, pages=2
        )
    )
    # A tick counts for a price the page showed (#1272): the rows are saved first.
    _post(client, intake, draft, "save")

    checked = _post(client, intake, draft, "check", "/import")
    fields = {
        "checked": _hidden(checked.text, "checked"),
        "once": _hidden(checked.text, "once"),
    }
    imported = _post(client, intake, draft, "import", "/import", **fields)

    assert 'value="import"' in checked.text
    assert imported.status_code == 200, imported.text
    assert "The intake's files and these rows are deleted." in imported.text
    sent = stack[-1]["body"]
    assert sent["dry_run"] is False
    assert set(sent["files"]) == {"menu_items.csv", "item_aliases.csv"}
    assert sent["files"] == stack[0]["body"]["files"]
    gone = _stored(sessions, intake)
    assert gone.deleted_at is not None and gone.draft is None
    assert not (volume / intake).exists()


def test_rows_edited_after_the_check_are_checked_again(
    client, factors, clock, sessions, stack, volume
):
    """#1288 review: a name edited after the check keeps every price tick, so
    the changed rows refuse the import, not an open price."""
    _signed_in(client, factors, clock)
    intake = _intake(client, volume)
    draft = _confirmed(review.loaded({importer.MENU_FILE: EXTRACTED}, pages=2))
    _post(client, intake, draft, "save")
    checked = _post(client, intake, draft, "check", "/import")
    fields = {
        "checked": _hidden(checked.text, "checked"),
        "once": _hidden(checked.text, "once"),
    }
    draft.items[0].name += " Spezial"

    edited = _post(client, intake, draft, "import", "/import", **fields)

    assert edited.status_code == 409
    assert str(web.MENU_CHANGED) in edited.text
    assert review.unconfirmed(review.from_json(_stored(sessions, intake).draft)) == 0
    assert len(stack) == 1
    assert _stored(sessions, intake).deleted_at is None


def test_a_price_edited_after_its_tick_waits_for_a_new_one(
    client, factors, clock, sessions, stack, volume
):
    """A box ticked for 9,50 does not confirm the 19,50 typed over it later,
    for a dish and an option alike: the import is refused."""
    _signed_in(client, factors, clock)
    intake = _intake(client, volume)
    draft = _confirmed(
        review.loaded({review.MENU_FILE: EXTRACTED, review.OPTIONS_FILE: OPTIONS}, 2)
    )
    saved = _post(client, intake, draft, "save")
    checked = _post(client, intake, draft, "check", "/import")
    fields = {
        "checked": _hidden(checked.text, "checked"),
        "once": _hidden(checked.text, "once"),
    }
    draft.items[0].price = "19,50"
    draft.options[0].delta = "3,00"

    refused = _post(client, intake, draft, "import", "/import", **fields)

    stored = review.from_json(_stored(sessions, intake).draft)
    assert saved.status_code == 200 and checked.status_code == 200, checked.text
    assert refused.status_code == 409 and "2 still open" in refused.text
    assert review.unconfirmed(stored) == 2
    assert stored.items[0].price == "19,50" and not stored.items[0].price_ok
    assert stored.options[0].delta == "3,00" and not stored.options[0].price_ok
    assert [s["body"]["dry_run"] for s in stack] == [True]


def test_a_second_post_of_the_same_form_confirms_no_edited_price(
    client, factors, clock, sessions, stack, volume
):
    """A double click on Save, or a post the browser sends again, is a form
    from before the first post opened the price: its tick does not count."""
    _signed_in(client, factors, clock)
    intake = _intake(client, volume)
    draft = _confirmed(review.loaded({review.MENU_FILE: EXTRACTED}, 2))
    _post(client, intake, draft, "save")
    seen = _hidden(client.get(f"/customers/alpha/intakes/{intake}/review").text, "seen")
    draft.items[0].price = "19,50"

    first = _post(client, intake, draft, "save", seen=seen)
    second = _post(client, intake, draft, "save", seen=seen)

    stored = review.from_json(_stored(sessions, intake).draft)
    assert first.status_code == 200 and second.status_code == 200, second.text
    assert [i.price_ok for i in stored.items] == [False, True, True]
    assert "1 price still open" in second.text


def test_a_tick_on_an_open_price_counts_only_for_the_price_shown():
    """#1272: 9,50 ticked on the page and then edited to 95,00 before the save
    confirmed 95,00. The tick counts for the price the page showed."""
    stored = review.Draft(
        [review.Item(number="12", price="9,50")],
        [review.Option("12", "Groesse", "gross", "2,00")],
    )
    edited = review.Draft(
        [review.Item(number="12", price="95,00", price_ok=True)],
        [review.Option("12", "Groesse", "gross", "20,00", price_ok=True)],
    )
    shown = review.Draft(
        [review.Item(number="12", price="9,50", price_ok=True)],
        [review.Option("12", "Groesse", "gross", "2,00", price_ok=True)],
    )
    fresh = {"seen": review.seen(stored)}

    after_edit = review.from_form(_fields(edited) | fresh, 2, stored)
    unchanged = review.from_form(_fields(shown) | fresh, 2, stored)

    assert [i.price_ok for i in after_edit.items] == [False]
    assert [o.price_ok for o in after_edit.options] == [False]
    assert review.unconfirmed(after_edit) == 2
    assert [i.price_ok for i in unchanged.items] == [True]
    assert [o.price_ok for o in unchanged.options] == [True]


def test_a_tick_stays_with_its_dish_number_on_a_fresh_page():
    """#1272 review: a stored tick confirmed 9,50 for dish 12. The row edited
    into dish 21 keeps the price text but is another dish: the tick goes. A
    fixed typo in the name keeps it."""
    stored = review.Draft(
        [
            review.Item(number="12", name="Pho Bo", price="9,50", price_ok=True),
            review.Item(number="13", name="Pho Ga", price="9,50", price_ok=True),
        ],
        [
            review.Option("12", "Groesse", "gross", "2,00", price_ok=True),
            review.Option("12", "Groesse", "klein", "1,00", price_ok=True),
            review.Option("12", "Beilage", "Reis", "1,00", price_ok=True),
        ],
    )
    posted = review.Draft(
        [
            review.Item(number="21", name="Bun Bo Hue", price="9,50", price_ok=True),
            review.Item(number="13", name="Pho Gà", price="9,50", price_ok=True),
        ],
        [
            review.Option("47", "Groesse", "gross", "2,00", price_ok=True),
            review.Option("12", "Extra", "klein", "1,00", price_ok=True),
            review.Option("12", "Beilage", "Nudeln", "1,00", price_ok=True),
        ],
    )

    draft = review.from_form(_fields(posted) | {"seen": review.seen(stored)}, 2, stored)

    assert [i.price_ok for i in draft.items] == [False, True]
    # An option's tick confirms its surcharge for its group and name too.
    assert [o.price_ok for o in draft.options] == [False, False, False]


def test_a_stale_form_keeps_a_tick_only_for_the_same_row():
    """#1272: an older tab names rows by index. When another dish now stands
    at that index with the same price, the old tick confirms nothing."""
    stored = review.Draft(
        [
            review.Item(number="12", name="Pho Bo", price="9,50", price_ok=True),
            review.Item(number="13", name="Pho Ga", price="9,50", price_ok=True),
            review.Item(number="15", name="Bun Cha", price="9,50", price_ok=True),
        ],
        [review.Option("13", "Groesse", "gross", "2,00", price_ok=True)],
    )
    older = review.Draft(
        [
            review.Item(number="12", name="Pho Bo", price="9,50", price_ok=True),
            review.Item(number="14", name="Bun Bo", price="9,50", price_ok=True),
            # Same number and price, another name: not the row the tick was for.
            review.Item(number="15", name="Bun Rieu", price="9,50", price_ok=True),
        ],
        [review.Option("14", "Groesse", "gross", "2,00", price_ok=True)],
    )

    stale = review.from_form(_fields(older), 2, stored)

    assert [i.price_ok for i in stale.items] == [True, False, False]
    assert [o.price_ok for o in stale.options] == [False]


def test_a_tick_counts_for_the_price_it_was_given_for():
    """The save's rule without a database: an unchanged price keeps its tick,
    an edited one loses it, a tick on a price stored open counts only for the
    price shown, and a row added since the last save, shown without a price,
    needs a tick on the next page."""
    stored = review.Draft(
        [
            review.Item(number="12", price="9,50", price_ok=True),
            review.Item(number="13", price="8,90", price_ok=True),
            review.Item(number="47", price="15,50"),
        ],
        [review.Option("47", "Groesse", "gross", "2,00", price_ok=True)],
    )
    posted = review.Draft(
        [
            review.Item(number="12", price="9,50", price_ok=True),
            review.Item(number="13", price="18,90", price_ok=True),
            review.Item(number="47", price="16,50", price_ok=True),
            review.Item(number="48", price="7,00", price_ok=True),
        ],
        [review.Option("47", "Groesse", "gross", "2,50", price_ok=True)],
    )

    form = _fields(posted) | {"seen": review.seen(stored)}

    draft = review.from_form(form, 2, stored)

    assert [i.price_ok for i in draft.items] == [True, False, False, False]
    assert [o.price_ok for o in draft.options] == [False]
    # A dropped row leaves the indexes of the rows after it as they were.
    shown = form | {"item-2-price": "15,50"}
    dropped = review.from_form(shown | {"item-0-drop": "on"}, 2, stored)
    assert [i.price_ok for i in dropped.items] == [False, True, False]
    # A form from another draft keeps only the ticks stored for its prices.
    stale = review.from_form(_fields(posted), 2, stored)
    assert [i.price_ok for i in stale.items] == [True, False, False, False]


def test_a_save_after_the_removal_does_not_bring_the_rows_back(
    client, factors, clock, sessions, stack, volume
):
    _signed_in(client, factors, clock)
    intake = _intake(client, volume)
    draft = review.loaded({importer.MENU_FILE: EXTRACTED}, pages=2)
    client.post(
        f"/customers/alpha/intakes/{intake}/delete", data={"csrf_token": _csrf(client)}
    )

    late = _post(client, intake, draft, "save")

    assert late.status_code == 404
    assert _stored(sessions, intake).draft is None


def test_a_review_needs_the_csrf_token_and_its_own_customer(
    client, factors, clock, sessions, stack, volume
):
    _signed_in(client, factors, clock)
    intake = _intake(client, volume)

    forged = _post(client, intake, review.Draft(), "save", csrf_token="x" * 43)
    other = client.get(f"/customers/beta/intakes/{intake}/review")

    assert forged.status_code in (400, 403)
    assert other.status_code == 404


def test_op009_adds_the_draft_and_its_downgrade_drops_only_it(operator_url):
    cfg = _config(operator_url)
    engine = create_engine(operator_url)
    try:
        command.upgrade(cfg, "head")
        columns = {c["name"] for c in inspect(engine).get_columns("menu_intakes")}
        assert "draft" in columns
        command.downgrade(cfg, "op008")
        columns = {c["name"] for c in inspect(engine).get_columns("menu_intakes")}
        assert "draft" not in columns and "deleted_at" in columns
        command.upgrade(cfg, "head")
    finally:
        engine.dispose()


def test_the_stacks_findings_of_a_check_are_shown_on_their_row(
    client, factors, clock, sessions, monkeypatch, volume
):
    _world(sessions, monkeypatch, alpha=_stack("alpha"))
    refused = _hull(_answer(errors=["menu_items.csv Zeile 3: Kategorie fehlt"]))
    seen: list[dict] = []
    monkeypatch.setattr(
        customers,
        "_import_client",
        _factory(_importer(seen, lambda _: httpx.Response(200, json=refused))),
    )
    _signed_in(client, factors, clock)
    intake = _intake(client, volume)
    draft = review.loaded({review.MENU_FILE: EXTRACTED}, pages=2)

    checked = _post(client, intake, draft, "check", "/import")

    assert checked.status_code == 200, checked.text
    assert '<a href="#item-1">Dish row 2</a>: menu_items.csv Zeile 3' in checked.text
    assert 'id="item-1-warn"' in checked.text
    assert 'value="import"' not in checked.text


def test_a_page_or_count_in_odd_digits_is_ignored_not_a_crash():
    draft = review.from_form(
        {
            "items": "\u00b2",
            "options": "1",
            "option-0-number": "12",
            "item-0-page": "\u00b2",
        },
        2,
        review.Draft(),
    )

    assert draft.items == [] and [o.number for o in draft.options] == ["12"]
    assert (
        review.from_form({"items": "1", "item-0-page": "\u00b2"}, 2, review.Draft())
        .items[0]
        .page
        == 0
    )


def test_aliases_and_spread_match_numbers_the_way_the_search_does():
    draft = review.loaded(
        {
            review.MENU_FILE: "number;name;category;price_eur\n7;Pho;Suppen;9,50\ns3;Reis;Beilagen;2,00\n",
            review.ALIASES_FILE: "number;alias\n07;Pho Bo\nS03;Reis\n",
        },
        pages=0,
    )

    assert [i.aliases for i in draft.items] == ["Pho Bo", "Reis"]
    assert review.spread(draft, "07, S03", "Extra", "Ei", "1,00") == 2


def test_a_set_larger_than_the_review_is_refused_whole(monkeypatch):
    monkeypatch.setattr(review, "MAX_ITEMS", 2)

    with pytest.raises(ValueError, match="3 dishes"):
        review.loaded({review.MENU_FILE: EXTRACTED}, pages=2)


@pytest.mark.parametrize("sent", [{}, {"menu_items.csv": EXTRACTED * 2}])
def test_a_refused_load_keeps_the_saved_rows(
    client, factors, clock, sessions, stack, volume, monkeypatch, sent
):
    _signed_in(client, factors, clock)
    intake = _intake(client, volume)
    _post(client, intake, review.loaded({review.MENU_FILE: EXTRACTED}, pages=2), "save")
    monkeypatch.setattr(review, "MAX_ITEMS", 4)

    answer = client.post(
        f"/customers/alpha/intakes/{intake}/review",
        data={"csrf_token": _csrf(client), "action": "load", **sent},
    )

    assert answer.status_code == 200, answer.text
    assert 'role="alert"' in answer.text
    assert len(review.from_json(_stored(sessions, intake).draft).items) == 3
    assert 'id="review-size"' in answer.text


def test_a_dish_the_register_marks_inactive_stays_inactive():
    draft = review.loaded(
        {
            review.MENU_FILE: "number;name;category;price_eur;active\n7;Pho;Suppen;9,50;nein\n8;Bun;Suppen;9,50;\n"
        },
        pages=0,
    )
    form = _fields(draft) | {"item-0-inactive": "on"}

    plan = importer.parse(review.files(review.from_form(form, 0, review.Draft())))

    assert [i.active for i in draft.items] == [False, True]
    assert (plan.items["7"].active, plan.items["8"].active) == (False, True)


def test_an_option_without_a_surcharge_is_refused_not_zero():
    draft = review.Draft(
        [review.Item(number="7", name="Pho", category="S", price="9,50")],
        [review.Option("7", "Extra", "Ei", "")],
    )

    found = review.check(draft)

    assert found.errors == 1
    assert "0,00 when there is none" in found.options[0][0]


def test_a_stale_factor_keeps_the_edits_and_goes_to_the_step_up(
    client, factors, clock, sessions, stack, volume
):
    _signed_in(client, factors, clock)
    intake = _intake(client, volume)
    clock.at += STALE
    draft = review.loaded({review.MENU_FILE: EXTRACTED}, pages=2)
    draft.items[0].name = "Pho Bo Spezial"

    answer = _post(
        client,
        intake,
        draft,
        "check",
        "/import",
        back=f"/customers/alpha/intakes/{intake}/review",
    )

    assert answer.status_code == 303
    assert answer.headers["location"].startswith("/step-up?next=")
    assert (
        review.from_json(_stored(sessions, intake).draft).items[0].name
        == "Pho Bo Spezial"
    )
    assert stack == []


def test_a_row_the_review_refuses_blocks_the_import(
    client, factors, clock, sessions, stack, volume
):
    _signed_in(client, factors, clock)
    intake = _intake(client, volume)
    draft = _confirmed(review.loaded({review.MENU_FILE: EXTRACTED}, pages=2))
    # An option row without a surcharge: the importer would store it as 0,00.
    # The mock stack passes the check, so only the review's own rule stops it.
    draft.options.append(review.Option("12", "Extra", "Ei", "", price_ok=True))
    # Saved first, so the ticks count and only the refused row blocks (#1272).
    _post(client, intake, draft, "save")
    checked = _post(client, intake, draft, "check", "/import")
    fields = {
        "checked": _hidden(checked.text, "checked"),
        "once": _hidden(checked.text, "once"),
    }

    refused = _post(client, intake, draft, "import", "/import", **fields)

    assert 'value="import"' not in checked.text
    assert "0 prices still open" in checked.text
    assert refused.status_code == 409
    assert "Fix the problems marked on the rows first" in refused.text
    assert [s["body"]["dry_run"] for s in stack] == [True]


def test_aliases_without_a_dish_number_are_left_out_and_counted():
    told: list[str] = []
    draft = review.loaded(
        {
            review.MENU_FILE: "number;name;category;price_eur\n;Pho Bo;Suppen;9,50\n;Ente;Haupt;15,50\n12;Reis;Beilagen;2,00\n",
            review.ALIASES_FILE: "number;alias\n;Pho mit Rind\n;die knusprige Ente\n99;Nudeln\n12;Reis natur\n",
        },
        pages=0,
        told=told,
    )

    assert [i.aliases for i in draft.items] == ["", "", "Reis natur"]
    assert told == ["3 aliases named no dish by its number and were left out."]


def test_a_number_of_thousands_of_digits_is_ignored_not_a_crash():
    huge = "9" * 5000

    draft = review.from_form(
        {"items": huge, "options": "1", "option-0-number": "12"}, 2, review.Draft()
    )

    assert draft.items == [] and len(draft.options) == 1
    assert review.ordinal(huge, 2) == review.NO_PAGE
    assert review.ordinal("2", 2) == 2 and review.ordinal("3", 2) == review.NO_PAGE


def test_an_empty_review_is_neither_checked_nor_imported(
    client, factors, clock, sessions, stack, volume
):
    _signed_in(client, factors, clock)
    intake = _intake(client, volume)

    for action in ("check", "import"):
        answer = _post(client, intake, review.Draft(), action, "/import")
        assert answer.status_code == 409
        assert "The review has no dishes" in answer.text

    assert stack == []
    assert _stored(sessions, intake).deleted_at is None


def test_a_set_is_loaded_only_once_every_file_is_sanitised(
    client, factors, clock, sessions, stack, volume
):
    _signed_in(client, factors, clock)
    intake = _intake(client, volume)
    assert _upload(client, intake, PNG).status_code == 201

    answer = client.post(
        f"/customers/alpha/intakes/{intake}/review",
        data={
            "csrf_token": _csrf(client),
            "action": "load",
            "menu_items.csv": EXTRACTED,
        },
    )

    assert answer.status_code == 200, answer.text
    assert "still being sanitised" in answer.text
    assert review.from_json(_stored(sessions, intake).draft).items == []


def test_a_warning_of_the_stack_is_listed_once_among_the_findings(
    client, factors, clock, sessions, monkeypatch, volume
):
    _world(sessions, monkeypatch, alpha=_stack("alpha"))
    said = "Gericht ohne Alias: 12"
    checked = _hull(
        _answer(warnings=[said], report=_report(dry_run=True, warnings=[said]))
    )
    monkeypatch.setattr(
        customers,
        "_import_client",
        _factory(_importer([], lambda _: httpx.Response(200, json=checked))),
    )
    _signed_in(client, factors, clock)
    intake = _intake(client, volume)
    draft = review.loaded({review.MENU_FILE: EXTRACTED}, pages=2)

    answer = _post(client, intake, draft, "check", "/import")

    assert answer.status_code == 200, answer.text
    # Once in the stack's report, once among the review's findings.
    assert answer.text.count(said) == 2


def test_a_default_in_a_group_that_is_not_required_is_flagged():
    """Sizes that came back optional are never asked for on the phone."""
    draft = review.Draft(
        [review.Item(number="47", name="Curry", category="Currys", price="11,50")],
        [
            review.Option("47", "Größe", "klein", "0,00", default=True),
            review.Option("47", "Größe", "groß", "3,40"),
            review.Option("47", "Fleisch", "Huhn", "0,00", default=True, required=True),
            review.Option("47", "Fleisch", "Ente", "2,00", required=True),
        ],
    )

    found = review.check(draft)

    assert found.options == {
        0: [
            "Warning: this group has a default but is not required, so the guest "
            "is never asked: tick required, or untick the default."
        ]
    }


def test_a_spread_option_joins_a_required_group_as_required():
    draft = review.Draft(
        [
            review.Item(number="21", name="Margherita", category="Pizza", price="8,00"),
            review.Item(number="22", name="Salami", category="Pizza", price="9,00"),
        ],
        [review.Option("21", "Größe", "normal", "0,00", default=True, required=True)],
    )

    added = review.spread(draft, "Pizza", "größe", "Familie", "6,00")

    assert added == 2
    assert [(o.number, o.option, o.required) for o in draft.options] == [
        ("21", "normal", True),
        ("21", "Familie", True),
        ("22", "Familie", False),
    ]


def test_the_stacks_message_on_a_whole_group_is_placed_on_its_first_row():
    draft = review.Draft(
        [review.Item(number="07", name="Curry", category="Currys", price="11,50")],
        [
            review.Option("07", "Extras", "Tofu", "1,50"),
            review.Option("07", "Größe", "klein", "0,00", required=True),
            review.Option("07", "Größe", "groß", "3,40", required=True),
        ],
    )
    message = (
        "item_options.csv: 7/Größe: Pflichtgruppe braucht genau einen Default, hat 0"
    )

    found = review.check(draft, errors=[message])

    assert found.errors == 1
    assert found.general == []
    assert message in found.options[1]
