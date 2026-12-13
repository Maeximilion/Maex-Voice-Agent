"""Row locks that other tables reference take FOR NO KEY UPDATE, not FOR UPDATE.

An insert into a table with a foreign key takes FOR KEY SHARE on the row it
references. A plain FOR UPDATE on that row holds the insert until the lock
ends; FOR NO KEY UPDATE (`with_for_update(key_share=True)`) still keeps every
other writer out and lets the insert through (`importer.apply`, #572 PR 2).
Repo audit of 13.12.2026: a missed team leg deadlocked with the call's own
card, and a price check held up every order line (findings
customers-callbacks-calls-1, menu-2).
"""

import re
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from api.dashboard.models import Base as DashboardBase
from api.domain.callbacks import team_missed, transfer
from api.domain.menu import price_check
from api.domain.menu.importer import MENU_FILE, parse
from api.models import Base, Callback, OrderItem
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


# --- no new plain FOR UPDATE ---------------------------------------------------

API = Path(__file__).resolve().parents[1]
LOCK = re.compile(r"\.with_for_update\(([^)]*)\)")

# Plain FOR UPDATE (with or without SKIP LOCKED) kept where it blocks no insert:
# the tables it locks are referenced by no foreign key (checked below).
UNREFERENCED: dict[str, tuple[int, set[str]]] = {
    "dashboard/access.py": (1, {"operator_devices"}),
    "dashboard/passkeys.py": (1, {"operator_passkeys"}),
    "dashboard/push.py": (1, {"operator_pushes"}),
    "domain/access/sessions.py": (2, {"gui_devices", "gui_sessions"}),
    "domain/access/setup.py": (1, {"gui_setup_links"}),
    "domain/callbacks/board.py": (2, {"callbacks"}),
    "domain/callbacks/create.py": (1, {"callbacks"}),
    "domain/customers/requests.py": (1, {"data_subject_requests"}),
    "domain/operator.py": (1, {"service_config"}),
    "domain/ordering/handover.py": (5, {"outbox"}),
    "domain/ordering/selftest_slip.py": (1, {"outbox"}),
    "domain/ordering/ticket.py": (1, {"outbox"}),
    "domain/reservations/notice.py": (1, {"capacity"}),
    "domain/status/config.py": (1, {"service_config"}),
    "domain/status/holidays.py": (2, {"service_config", "special_days"}),
    "domain/status/staff_changes.py": (
        5,
        {"staff_changes", "service_config", "special_days"},
    ),
    "events/dispatcher.py": (1, {"outbox"}),
    "jobs/retention.py": (1, {"outbox"}),
}
# A lock that deletes its row or changes a key column needs FOR UPDATE: list
# it here with its reason. None does today.
KEY_WRITERS: dict[str, tuple[int, str]] = {}


def _plain_locks() -> dict[str, int]:
    found: dict[str, int] = {}
    for path in API.rglob("*.py"):
        if "tests" in path.parts:
            continue
        for args in LOCK.findall(path.read_text(encoding="utf-8")):
            if "key_share=True" not in args and "read=True" not in args:
                rel = path.relative_to(API).as_posix()
                found[rel] = found.get(rel, 0) + 1
    return found


def test_every_plain_for_update_is_on_the_list():
    """A new `.with_for_update()` on a row other tables reference holds up their
    inserts: use `key_share=True`, or list it here with its reason."""
    listed = {p: n for p, (n, _) in UNREFERENCED.items()}
    listed |= {p: n for p, (n, _) in KEY_WRITERS.items()}

    assert _plain_locks() == listed


def test_the_listed_tables_are_referenced_by_no_foreign_key():
    referenced = {
        fk.column.table.name
        for metadata in (Base.metadata, DashboardBase.metadata)
        for table in metadata.tables.values()
        for fk in table.foreign_keys
    }
    tables = set().union(*(t for _, t in UNREFERENCED.values()))

    assert tables <= {
        t for m in (Base.metadata, DashboardBase.metadata) for t in m.tables
    }
    assert tables & referenced == set()
