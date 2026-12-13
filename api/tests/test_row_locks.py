"""Row locks on rows other tables reference take FOR NO KEY UPDATE.

An insert into a table with a foreign key takes FOR KEY SHARE on the row it
references. A plain FOR UPDATE on that row holds the insert until the lock
ends; FOR NO KEY UPDATE (`with_for_update(key_share=True)`) still keeps every
other writer out and lets the insert through (`importer.apply`, #572 PR 2).
Repo audit of 13.12.2026: a missed team leg deadlocked with the call's own
card, and a price check held up every order line (findings
customers-callbacks-calls-1, menu-2). The other such locks followed
(Maxi's decision on #1266, 13.12.2026); a guard below keeps new plain locks
off referenced tables.
"""

import ast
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


# --- no new plain FOR UPDATE on a referenced row ---------------------------------

API = Path(__file__).resolve().parents[1]

# Plain FOR UPDATE (with or without SKIP LOCKED) kept where it holds up no
# insert: the tables it locks are referenced by no foreign key (checked below).
UNREFERENCED: dict[str, tuple[int, set[str]]] = {
    "dashboard/access.py": (
        5,
        {"operator_devices", "operator_sessions", "operator_login_failures"},
    ),
    "dashboard/passkeys.py": (1, {"operator_passkeys"}),
    "dashboard/push.py": (1, {"operator_pushes"}),
    "domain/access/admin.py": (1, {"gui_sessions"}),
    "domain/access/sessions.py": (
        4,
        {"gui_devices", "gui_sessions", "gui_login_failures"},
    ),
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
# Plain FOR UPDATE on a referenced row, kept on purpose: the lock must wait for
# an insert that points at the row (Maxi's decision on #1266, 13.12.2026).
ON_PURPOSE: dict[str, tuple[int, str]] = {
    "domain/ordering/board.py": (
        1,
        "settle_default: the customer row waits for the new address row of a "
        "correction of the same customer (Codex #537, "
        "test_two_address_corrections_of_one_customer_at_once)",
    ),
    "domain/ordering/correction.py": (
        1,
        "_move: the customer row first, in the order settle_default takes it "
        "(Codex #537)",
    ),
    "domain/ordering/confirm.py": (
        1,
        "confirm_order: the yes reads the lines for the total and the payload; "
        "kept plain until a review shows nothing inserts a line meanwhile",
    ),
    "domain/reservations/floor_plan.py": (
        1,
        "_keep_booked: removed tables wait for a booking's share lock and "
        "reservation rows that point at them (Codex PR #724)",
    ),
}


def _weak(flags: dict[str, ast.expr]) -> bool:
    """FOR NO KEY UPDATE or FOR SHARE: a literal True for `key_share` or
    `read`. Anything else, a variable included, counts as plain."""
    for name in ("key_share", "read"):
        value = flags.get(name)
        if isinstance(value, ast.Constant) and value.value is True:
            return True
    return False


def _locks_in(source: str) -> list[bool]:
    """One entry per row lock in `source`, True where it is plain FOR UPDATE:
    `.with_for_update(...)` on a select, `with_for_update=...` on `Session.get`."""
    plain = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Attribute) and node.func.attr == "with_for_update":
            plain.append(not _weak({k.arg: k.value for k in node.keywords if k.arg}))
        for keyword in node.keywords:
            if keyword.arg != "with_for_update":
                continue
            value = keyword.value
            if isinstance(value, ast.Constant) and value.value in (False, None):
                continue
            flags = (
                {
                    k.value: v
                    for k, v in zip(value.keys, value.values, strict=True)
                    if isinstance(k, ast.Constant) and isinstance(k.value, str)
                }
                if isinstance(value, ast.Dict)
                else {}
            )
            plain.append(not _weak(flags))
    return plain


def _plain_locks() -> dict[str, int]:
    found: dict[str, int] = {}
    for path in API.rglob("*.py"):
        if "tests" in path.parts:
            continue
        count = sum(_locks_in(path.read_text(encoding="utf-8")))
        if count:
            found[path.relative_to(API).as_posix()] = count
    return found


def test_every_plain_for_update_is_on_a_list():
    """A new plain FOR UPDATE on a row other tables reference holds up their
    inserts: use `key_share=True`, or list it here with its reason."""
    listed = {path: n for path, (n, _) in UNREFERENCED.items()}
    for path, (n, _) in ON_PURPOSE.items():
        listed[path] = listed.get(path, 0) + n

    assert _plain_locks() == listed


def test_the_scan_sees_every_way_of_locking():
    """A select's lock and `Session.get`'s count, a key share or shared lock
    does not, and a flag the scan cannot read counts as plain (a scan that
    matched nothing would pass the test above on an empty list)."""
    plain = [
        "q.with_for_update()",
        "q.with_for_update(skip_locked=True)",
        "q.with_for_update(key_share=False)",
        "q.with_for_update(key_share=flag)",
        "db.get(Row, key, with_for_update=True)",
        "db.get(Row, key, with_for_update=lock)",
        'db.get(Row, key, with_for_update={"key_share": False})',
    ]
    weak = [
        "q.with_for_update(key_share=True)",
        "q.with_for_update(read=True)",
        'db.get(Row, key, with_for_update={"key_share": True})',
    ]
    unlocked = ["db.get(Row, key)", "db.get(Row, key, with_for_update=False)"]

    assert [_locks_in(code) for code in plain] == [[True]] * len(plain)
    assert [_locks_in(code) for code in weak] == [[False]] * len(weak)
    assert [_locks_in(code) for code in unlocked] == [[]] * len(unlocked)


def test_the_listed_tables_are_referenced_by_no_foreign_key():
    metadata = (Base.metadata, DashboardBase.metadata)
    referenced = {
        fk.column.table.name
        for m in metadata
        for table in m.tables.values()
        for fk in table.foreign_keys
    }
    tables = set().union(*(t for _, t in UNREFERENCED.values()))

    assert tables <= {t for m in metadata for t in m.tables}
    assert tables & referenced == set()
