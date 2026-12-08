"""The stack's side of the menu import over the ops API (#572 PR 2, docs/23 §8):
the operator dashboard sends a ready CSV set, the stack runs the importer's own
checks and answers with its report. A dry run writes nothing, the same set
twice changes nothing, a price change needs its switch, and the audit row
names the operator and the reason."""

import pytest
from sqlalchemy import select

from api.domain.menu.importer import (
    ACTION_IMPORTED,
    ALIASES_FILE,
    ALLERGENS_FILE,
    MENU_FILE,
    OPTIONS_FILE,
)
from api.models import AuditLog, MenuItem
from api.schemas.ops import MAX_CSV_CHARS
from api.tests import test_ops_status as base
from api.tests.test_domain_menu_importer_parse import ALIASES, ALLERGENS, MENU, OPTIONS
from api.tests.test_ops_status import AUTH

# Fixtures of the status tests, taken by assignment (see test_ops_detail.py).
bridge_settings = base.bridge_settings
http = base.http
session = base.session
tenant = base.tenant

PATH = "/v1/ops/menu/import"
ASK = AUTH | {"X-Ops-Reason": "menu_change #572", "X-Ops-Actor": "maxi"}
SET = {
    MENU_FILE: MENU,
    OPTIONS_FILE: OPTIONS,
    ALLERGENS_FILE: ALLERGENS,
    ALIASES_FILE: ALIASES,
}


def body(**over):
    return {"files": SET, "dry_run": False} | over


def items(session, tenant) -> dict[str, MenuItem]:
    session.expire_all()
    return {
        i.number: i
        for i in session.scalars(
            select(MenuItem).where(MenuItem.tenant_id == tenant.id)
        )
    }


def imported(session, tenant) -> list[AuditLog]:
    session.expire_all()
    return list(
        session.scalars(
            select(AuditLog).where(
                AuditLog.tenant_id == tenant.id, AuditLog.action == ACTION_IMPORTED
            )
        )
    )


def test_import_creates_the_dishes_and_names_the_operator(http, session, tenant):
    answer = http.post(PATH, json=body(), headers=ASK)

    assert answer.status_code == 200, answer.text
    data = answer.json()["data"]
    assert data["tenant"]["key"] == base.KEY
    assert data["errors"] == [] and data["problem"] is None
    report = data["report"]
    assert report["dry_run"] is False and report["changed"] is True
    assert sorted(report["items_new"]) == ["12", "23", "47"]
    assert items(session, tenant)["47"].price_cents == 1550
    (row,) = imported(session, tenant)
    assert row.actor == "operator:maxi"
    assert row.payload is not None and row.payload["reason"] == "menu_change #572"


def test_a_dry_run_writes_nothing(http, session, tenant):
    before = items(session, tenant)

    answer = http.post(PATH, json=body(dry_run=True), headers=ASK)

    report = answer.json()["data"]["report"]
    assert report["dry_run"] is True
    assert sorted(report["items_new"]) == ["12", "23", "47"]
    assert items(session, tenant).keys() == before.keys()
    assert imported(session, tenant) == []


def test_dry_run_is_the_default(http, session, tenant):
    answer = http.post(PATH, json={"files": SET}, headers=ASK)

    assert answer.json()["data"]["report"]["dry_run"] is True
    assert "47" not in items(session, tenant)


def test_the_same_set_twice_changes_nothing(http, session, tenant):
    http.post(PATH, json=body(), headers=ASK)

    second = http.post(PATH, json=body(), headers=ASK).json()["data"]["report"]

    assert second["changed"] is False
    assert second["items_new"] == [] and second["items_updated"] == []
    assert len(imported(session, tenant)) == 1


def test_a_price_change_waits_for_its_switch(http, session, tenant):
    http.post(PATH, json=body(), headers=ASK)
    dearer = SET | {MENU_FILE: MENU.replace("15,50", "16,90")}

    held = http.post(PATH, json=body(files=dearer), headers=ASK).json()["data"]
    assert held["report"]["price_changes"] == [["47", 1550, 1690]]
    assert held["report"]["price_changes_applied"] is False
    assert items(session, tenant)["47"].price_cents == 1550

    taken = http.post(
        PATH, json=body(files=dearer, apply_price_changes=True), headers=ASK
    ).json()["data"]
    assert taken["report"]["price_changes_applied"] is True
    assert items(session, tenant)["47"].price_cents == 1690


def test_a_bad_file_returns_the_importers_errors_and_writes_nothing(
    http, session, tenant
):
    broken = SET | {MENU_FILE: MENU.replace("15,50", "viel")}
    before = items(session, tenant)

    data = http.post(PATH, json=body(files=broken), headers=ASK).json()["data"]

    assert data["report"] is None
    assert any("47" in e or "viel" in e for e in data["errors"]), data["errors"]
    assert items(session, tenant).keys() == before.keys()
    assert imported(session, tenant) == []


def test_dropping_most_of_the_menu_is_refused(http, session, tenant):
    http.post(PATH, json=body(), headers=ASK)
    # Only the inactive soup: both active dishes would go.
    one = {MENU_FILE: MENU.splitlines()[0] + "\n" + MENU.splitlines()[3] + "\n"}

    data = http.post(
        PATH, json=body(files=one, deactivate_missing=True), headers=ASK
    ).json()["data"]

    assert data["report"] is None and data["problem"]
    assert items(session, tenant)["47"].active is True


@pytest.mark.parametrize(
    "headers,status",
    [
        ({}, 401),
        ({k: v for k, v in ASK.items() if k != "X-Ops-Reason"}, 400),
        ({k: v for k, v in ASK.items() if k != "X-Ops-Actor"}, 400),
        (ASK | {"X-Ops-Customer": "someone-else"}, 409),
    ],
)
def test_token_reason_account_and_customer_are_needed(
    http, session, tenant, headers, status
):
    answer = http.post(PATH, json=body(), headers=headers)

    assert answer.status_code == status
    assert "47" not in items(session, tenant)


@pytest.mark.parametrize(
    "files",
    [
        {OPTIONS_FILE: OPTIONS},  # no menu file
        SET | {MENU_FILE: "x" * (MAX_CSV_CHARS + 1)},
        SET | {"other.csv": "a;b\n"},
    ],
)
def test_a_set_outside_the_shape_is_refused(http, session, tenant, files):
    answer = http.post(PATH, json=body(files=files), headers=ASK)

    assert answer.json()["ok"] is False
    assert answer.json()["error"]["code"] == "invalid_input"
    assert "47" not in items(session, tenant)
