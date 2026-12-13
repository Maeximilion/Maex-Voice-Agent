"""`team_missed` and the price check lock their rows FOR NO KEY UPDATE.

An insert into a table with a foreign key takes FOR KEY SHARE on the row it
references. A plain FOR UPDATE on that row holds the insert until the lock
ends; FOR NO KEY UPDATE (`with_for_update(key_share=True)`) still keeps every
other writer out and lets the insert through (`importer.apply`, #572 PR 2).
Repo audit of 13.12.2026: a missed team leg deadlocked with the call's own
card, and a price check held up every order line (findings
customers-callbacks-calls-1, menu-2).
"""

import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from api.domain.callbacks import team_missed, transfer
from api.domain.menu import price_check
from api.domain.menu.importer import MENU_FILE, parse
from api.models import Callback, OrderItem
from api.tests.test_domain_menu_importer_apply import item, run
from api.tests.test_domain_menu_importer_parse import files
from api.tests.test_domain_team_missed import REPORTED, _order, make_call
from scripts.seed import seed


@pytest.fixture
def engine(migrated_db_url):
    engine = create_engine(migrated_db_url)
    yield engine
    engine.dispose()


@pytest.fixture
def tenant_id(engine) -> uuid.UUID:
    with Session(engine) as s:
        return uuid.UUID(
            seed(s, tenant_name="Testbetrieb", timezone="Europe/Berlin").tenant_id
        )


def _insert_waits(engine, row) -> bool:
    """Does inserting `row` from another connection wait for a lock?"""
    with Session(engine) as other:
        other.execute(text("SET lock_timeout = '1s'"))
        other.add(row)
        try:
            other.commit()
        except OperationalError:
            return True
    return False


def test_a_missed_team_leg_does_not_hold_up_a_card_of_the_call(
    engine, tenant_id, monkeypatch
):
    """The dialplan's `h` reports the missed leg while the call's own thread
    writes its card: the card must not wait for the call row team_missed holds."""
    with Session(engine) as s:
        call = make_call(s, tenant_id)
        call_id, tenant = call.id, call.tenant_id
    waited = []

    def card_of_the_call_meanwhile(*args, **kwargs) -> None:
        row = Callback(
            tenant_id=tenant,
            call_id=call_id,
            phone="+4972215550111",
            reason="complaint",
            summary="Bestellung offen",
        )
        waited.append(_insert_waits(engine, row))

    monkeypatch.setattr(transfer, "create_callback", card_of_the_call_meanwhile)
    with Session(engine) as s:
        team_missed(s, tenant_id, "1760000000.1", now=REPORTED)
        s.rollback()

    assert waited == [False]


def test_a_price_check_does_not_hold_up_an_order_line(engine, tenant_id, monkeypatch):
    """An operator's price check during service: a draft that adds dish 23 goes
    through while the check holds the menu rows, here between its comparison
    and its record."""
    with Session(engine) as s:
        run(s, tenant_id)
        s.commit()
        dish = item(s, tenant_id, "23")
        order = _order(s, make_call(s, tenant_id), status="draft")
        line = OrderItem(
            tenant_id=tenant_id,
            order_id=order.id,
            menu_item_id=dish.id,
            quantity=1,
            unit_price_cents=dish.price_cents,
        )
    plan = parse(files(**{MENU_FILE: files()[MENU_FILE].replace("6,90", "7,20")}))

    real_record = price_check.record
    waited = []

    def a_draft_adds_the_dish_meanwhile(*args) -> None:
        waited.append(_insert_waits(engine, line))
        real_record(*args)

    monkeypatch.setattr(price_check, "record", a_draft_adds_the_dish_meanwhile)
    with Session(engine) as s:
        price_check.compare_and_record(s, tenant_id, plan)

    assert waited == [False]
