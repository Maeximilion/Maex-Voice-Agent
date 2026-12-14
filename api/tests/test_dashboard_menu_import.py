"""The menu import on the operator dashboard (#572 PR 2): a CSV set is checked
by a dry run on the customer's stack, then imported once, and only the set the
check covered. Every request stands behind the step-up, the page's CSRF token
and a reason, and is in the operator's audit before the stack is asked.
Against a scratch operator database and a mock transport."""

import json
import re
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from api.core import ops_reason
from api.dashboard import app as web
from api.dashboard import customers
from api.tests import test_dashboard_customers as base
from api.tests.test_dashboard_customer_detail import STALE, _csrf, _stack, _world
from api.tests.test_dashboard_customers import (
    _audit,
    _customer,
    _factory,
    _hull,
    _raising,
    _signed_in,
)

# Fixtures of the list tests, taken by assignment (see the detail tests).
operator_url = base.operator_url
sessions = base.sessions
clock = base.clock
client = base.client
factors = base.factors

ROOT = Path(__file__).resolve().parents[2]
MENU = "number;name;category;price_eur;description;active\n47;Ente knusprig;Hauptgerichte;15,50;;\n"
ALIASES = "number;alias\n47;die knusprige Ente\n"


def _report(**over: Any) -> dict:
    return {
        "dry_run": True,
        "changed": True,
        "items_new": ["47"],
        "items_updated": [],
        "items_not_in_file": [],
        "items_deactivated": [],
        "price_changes": [],
        "option_price_changes": [],
        "options_differ": [],
        "price_changes_applied": False,
        "suggest_deactivate": False,
        "options_added": 0,
        "options_removed": 0,
        "options_changed": 0,
        "allergens_changed": [],
        "aliases_added": 1,
        "aliases_removed": 0,
        "warnings": [],
    } | over


def _answer(key: str = "alpha", **over: Any) -> dict:
    return {
        "tenant": {"key": key, "name": f"Restaurant {key}"},
        "errors": [],
        "warnings": [],
        "problem": None,
        "unclear": False,
        "report": None,
    } | over


def _importer(seen: list[dict], answer=None):
    """The stack's import route: echoes dry_run into its report, records what
    it was sent."""

    def handler(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content)
        seen.append(
            {
                "path": request.url.path,
                "headers": dict(request.headers),
                "body": sent,
            }
        )
        if answer is not None:
            return answer(request)
        report = _report(dry_run=sent["dry_run"])
        return httpx.Response(200, json=_hull(_answer(report=report)))

    return handler


@pytest.fixture
def stack(sessions, monkeypatch):
    _world(sessions, monkeypatch, alpha=_stack("alpha"))
    seen: list[dict] = []
    monkeypatch.setattr(customers, "_import_client", _factory(_importer(seen)))
    return seen


def _form(client, action: str = "check", **fields: str | None) -> dict[str, str]:
    data: dict[str, str | None] = {
        "csrf_token": _csrf(client),
        "back": "/customers/alpha/menu",
        "reason": "menu_change",
        "reference": "572",
        "menu_items.csv": MENU,
        "item_aliases.csv": ALIASES,
        "action": action,
    }
    data.update(fields)
    return {k: v for k, v in data.items() if v is not None}


def _post(client, action: str = "check", **fields: str | None):
    return client.post(
        "/customers/alpha/menu",
        data=_form(client, action, **fields),
        follow_redirects=False,
    )


def _hidden(text: str, name: str) -> str:
    marker = f'name="{name}" value="'
    start = text.index(marker) + len(marker)
    return text[start : text.index('"', start)]


def _rows(sessions) -> list[tuple[str, dict]]:
    return [(r.action, r.detail) for r in _audit(sessions) if "menu_import" in r.action]


def test_a_check_is_a_dry_run_with_the_account_and_reason(
    client, factors, clock, sessions, stack
):
    _signed_in(client, factors, clock)

    answer = _post(client)

    assert answer.status_code == 200, answer.text
    (asked,) = stack
    assert asked["path"] == customers.MENU_IMPORT_PATH
    assert asked["body"] == {
        "files": {"menu_items.csv": MENU, "item_aliases.csv": ALIASES},
        "dry_run": True,
        "apply_price_changes": False,
        "deactivate_missing": False,
    }
    assert asked["headers"]["x-ops-reason"] == "menu_change #572"
    assert asked["headers"]["x-ops-actor"] == "maxi"
    assert "Check: nothing stored yet" in answer.text
    assert 'value="import"' in answer.text
    assert [a for a, _ in _rows(sessions)] == [
        "customer.menu_import_asked",
        "customer.menu_import_done",
    ]
    assert _rows(sessions)[0][1]["dry_run"] is True


def test_the_checked_set_is_imported_once(client, factors, clock, sessions, stack):
    _signed_in(client, factors, clock)
    checked = _post(client).text
    fields = {"checked": _hidden(checked, "checked"), "once": _hidden(checked, "once")}

    first = _post(client, "import", **fields)
    again = _post(client, "import", **fields)

    assert first.status_code == 200 and "Imported" in first.text
    assert [s["body"]["dry_run"] for s in stack] == [True, False]
    assert again.status_code == 409
    assert len(stack) == 2


def test_a_set_edited_after_the_check_is_not_imported(
    client, factors, clock, sessions, stack
):
    _signed_in(client, factors, clock)
    checked = _post(client).text
    fields = {"checked": _hidden(checked, "checked"), "once": _hidden(checked, "once")}

    edited = _post(
        client, "import", **{"menu_items.csv": MENU + "48;Neu;X;1,00;;\n"}, **fields
    )
    switched = _post(client, "import", apply_price_changes="on", **fields)

    assert edited.status_code == 409 and switched.status_code == 409
    assert str(web.MENU_CHANGED) in edited.text
    assert len(stack) == 1


def test_an_import_without_a_check_is_refused(client, factors, clock, sessions, stack):
    _signed_in(client, factors, clock)

    answer = _post(client, "import", checked="0" * 64, once="00")

    assert answer.status_code == 409
    assert stack == []


@pytest.mark.parametrize(
    "fields",
    [
        {"reason": "", "reference": "572"},
        {"reason": "menu_change", "reference": "x"},
        {"menu_items.csv": "   "},
    ],
)
def test_nothing_is_sent_without_a_reason_or_a_menu_file(
    client, factors, clock, sessions, stack, fields
):
    _signed_in(client, factors, clock)

    answer = _post(client, **fields)

    assert answer.status_code == 400
    assert stack == [] and _rows(sessions) == []


def test_the_stacks_file_errors_are_shown_and_offer_no_import(
    client, factors, clock, sessions, monkeypatch
):
    _world(sessions, monkeypatch, alpha=_stack("alpha"))
    errors = ["menu_items.csv Zeile 2: Preis 'viel' ist kein Betrag"]
    refusing = _importer(
        [], lambda r: httpx.Response(200, json=_hull(_answer(errors=errors)))
    )
    monkeypatch.setattr(customers, "_import_client", _factory(refusing))
    _signed_in(client, factors, clock)

    answer = _post(client)

    assert "Nothing was stored" in answer.text
    assert "Preis &#39;viel&#39; ist kein Betrag" in answer.text
    assert 'value="import"' not in answer.text
    assert [a for a, _ in _rows(sessions)][-1] == "customer.menu_import_not_done"


def test_a_lost_answer_to_an_import_is_unclear(
    client, factors, clock, sessions, monkeypatch, stack
):
    _signed_in(client, factors, clock)
    checked = _post(client).text
    fields = {"checked": _hidden(checked, "checked"), "once": _hidden(checked, "once")}
    monkeypatch.setattr(
        customers,
        "_import_client",
        _factory(_raising(httpx.ReadTimeout("slow"))),
    )

    answer = _post(client, "import", **fields)

    assert "unknown whether the import was stored" in answer.text
    assert _rows(sessions)[-1][0] == "customer.menu_import_unclear"


def test_a_stale_factor_goes_to_the_step_up_and_nothing_is_sent(
    client, factors, clock, sessions, stack
):
    _signed_in(client, factors, clock)
    clock.at += STALE

    answer = _post(client)

    assert answer.status_code == 303
    assert answer.headers["location"].startswith("/step-up?next=")
    assert stack == [] and _rows(sessions) == []


def test_no_session_no_page(client, sessions, stack):
    assert client.post("/customers/alpha/menu", data={}).status_code == 401
    answer = client.get("/customers/alpha/menu", follow_redirects=False)
    assert answer.status_code == 303 and answer.headers["location"] == web.LOGIN
    assert stack == []


def test_the_customer_page_links_the_menu_import(
    client, factors, clock, sessions, stack
):
    _signed_in(client, factors, clock)

    assert 'href="/customers/alpha/menu"' in client.get("/customers/alpha").text
    page = client.get("/customers/alpha/menu")
    assert page.status_code == 200
    assert '<option value="menu_change">' in page.text
    assert 'value="import"' not in page.text


def test_another_customers_answer_is_no_answer():
    other = _importer([], lambda r: httpx.Response(200, json=_hull(_answer("beta"))))

    found = customers.import_menu(
        _customer("alpha"),
        {"menu_items.csv": MENU},
        dry_run=True,
        apply_price_changes=False,
        deactivate_missing=False,
        actor="maxi",
        reason="menu_change #572",
        client=_factory(other),
    )

    assert isinstance(found, str)


@pytest.mark.parametrize(
    "files,actor,reason",
    [
        ({"menu_items.csv": MENU}, "", "menu_change #572"),
        ({"menu_items.csv": MENU}, "maxi", "menu_change"),
        ({"item_aliases.csv": ALIASES}, "maxi", "menu_change #572"),
        ({"menu_items.csv": MENU, "../x.csv": "a"}, "maxi", "menu_change #572"),
    ],
)
def test_import_menu_asks_nothing_without_account_reason_or_a_set(files, actor, reason):
    with pytest.raises(ValueError):
        customers.import_menu(
            _customer("alpha"),
            files,
            dry_run=True,
            apply_price_changes=False,
            deactivate_missing=False,
            actor=actor,
            reason=reason,
            client=_factory(_raising(AssertionError("asked"))),
        )


def test_menu_change_is_listed_for_the_menu_only():
    assert "menu_change" in ops_reason.MENU_REASONS
    assert "menu_change" not in ops_reason.REASONS
    assert ops_reason.REASONS.items() <= ops_reason.MENU_REASONS.items()


def test_an_unknown_commit_outcome_is_unclear_not_nothing_stored(
    client, factors, clock, sessions, monkeypatch, stack
):
    _signed_in(client, factors, clock)
    checked = _post(client).text
    fields = {"checked": _hidden(checked, "checked"), "once": _hidden(checked, "once")}
    unknown = _answer(problem="The commit did not finish.", unclear=True)
    monkeypatch.setattr(
        customers,
        "_import_client",
        _factory(_importer([], lambda r: httpx.Response(200, json=_hull(unknown)))),
    )

    answer = _post(client, "import", **fields)

    assert "Unknown whether it was stored" in answer.text
    assert "Nothing was stored" not in answer.text
    action, detail = _rows(sessions)[-1]
    assert action == "customer.menu_import_unclear"
    assert detail["problem"] == "The commit did not finish."


def test_a_long_warning_line_is_still_read(
    client, factors, clock, sessions, monkeypatch
):
    """The importer names every dish without an alias in one warning: 300 dishes
    pass 1,000 characters."""
    _world(sessions, monkeypatch, alpha=_stack("alpha"))
    line = "Gericht ohne Alias: " + ", ".join(str(n) for n in range(1, 301))
    report = _report(warnings=[line])
    long = _importer(
        [],
        lambda r: httpx.Response(
            200, json=_hull(_answer(warnings=[line], report=report))
        ),
    )
    monkeypatch.setattr(customers, "_import_client", _factory(long))
    _signed_in(client, factors, clock)

    answer = _post(client)

    assert len(line) > 1000
    assert 'value="import"' in answer.text
    assert "300" in answer.text


def test_the_token_of_one_check_imports_no_other_set(
    client, factors, clock, sessions, stack
):
    _signed_in(client, factors, clock)
    checked = _post(client).text
    other = MENU + "99;Nie geprueft;X;1,00;;\n"
    files = {"menu_items.csv": other, "item_aliases.csv": ALIASES}
    switches = {"apply_price_changes": False, "deactivate_missing": False}

    answer = _post(
        client,
        "import",
        **{"menu_items.csv": other},
        checked=web._fingerprint(files, switches),
        once=_hidden(checked, "once"),
    )

    assert answer.status_code == 409
    assert [s["body"]["dry_run"] for s in stack] == [True]


def test_line_breaks_are_sent_as_the_script_reads_them(
    client, factors, clock, sessions, stack
):
    _signed_in(client, factors, clock)
    crlf = MENU.replace("\n", "\r\n").replace(
        ";;\r\n", ';"Zeile eins\r\nZeile zwei";\r\n'
    )

    _post(client, **{"menu_items.csv": crlf})

    sent = stack[0]["body"]["files"]["menu_items.csv"]
    assert "\r" not in sent
    assert '"Zeile eins\nZeile zwei"' in sent


def test_a_failing_import_ask_is_unclear_not_a_server_error(
    client, factors, clock, sessions, monkeypatch, stack
):
    _signed_in(client, factors, clock)
    checked = _post(client).text
    fields = {"checked": _hidden(checked, "checked"), "once": _hidden(checked, "once")}
    monkeypatch.setattr(
        customers, "_import_client", _factory(_raising(RuntimeError("odd")))
    )

    answer = _post(client, "import", **fields)

    assert answer.status_code == 200
    assert _rows(sessions)[-1][0] == "customer.menu_import_unclear"


def test_a_stack_slower_than_the_deadline_is_left(monkeypatch):
    def slow(request: httpx.Request) -> httpx.Response:
        time.sleep(0.5)
        return httpx.Response(200, json=_hull(_answer(report=_report())))

    monkeypatch.setattr(customers, "IMPORT_DEADLINE_SECONDS", 0.05)
    started = time.monotonic()

    found = customers.import_menu(
        _customer("alpha"),
        {"menu_items.csv": MENU},
        dry_run=True,
        apply_price_changes=False,
        deactivate_missing=False,
        actor="maxi",
        reason="menu_change #572",
        client=_factory(slow),
    )

    assert found == customers.TOO_SLOW
    assert time.monotonic() - started < 0.4


def test_the_register_hint_and_prices_in_whole_cents(
    client, factors, clock, sessions, monkeypatch
):
    _world(sessions, monkeypatch, alpha=_stack("alpha"))
    report = _report(
        suggest_deactivate=True,
        price_changes=[["47", 1550, 1600]],
        option_price_changes=[["47", "Fleisch", "Ente", -50, 250]],
    )
    hinted = _importer(
        [], lambda r: httpx.Response(200, json=_hull(_answer(report=report)))
    )
    monkeypatch.setattr(customers, "_import_client", _factory(hinted))
    _signed_in(client, factors, clock)

    answer = _post(client)

    assert "Deactivate dishes not in the file" in answer.text
    assert "15.50 EUR" in answer.text and "16.00 EUR" in answer.text
    assert "-0.50 EUR" in answer.text and "2.50 EUR" in answer.text
    assert web._euro(-150) == "-1.50 EUR" and web._euro(5) == "0.05 EUR"


def test_the_import_ends_before_the_proxy_gives_up_on_the_page():
    """Caddy drops a dashboard page without headers after its timeout: the
    import's deadline, with time to draw the page, stays below it."""
    caddy = (ROOT / "deploy" / "caddy" / "ops.caddy").read_text()
    found = re.search(r"response_header_timeout (\d+)s", caddy)

    assert found is not None
    assert int(found.group(1)) >= customers.IMPORT_DEADLINE_SECONDS + 3
    assert customers.IMPORT_TIMEOUT_SECONDS <= customers.IMPORT_DEADLINE_SECONDS
