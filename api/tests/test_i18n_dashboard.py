# ruff: noqa: F811
"""The display language of the operator dashboard: German by default, English by
the `lang` cookie, the tables in step, the switch and its edge cases."""

import re
import string
from pathlib import Path

import pytest

from api.core import i18n
from api.dashboard import app as web
from api.dashboard.text import CATALOG, DE, EN

# The fixtures of the login tests: a scratch operator database and a signed-in account.
from api.tests.test_dashboard_login import (  # noqa: F401
    PASSWORD,
    _code,
    _sign_in,
    client,
    clock,
    factors,
    operator_url,
    sessions,
)

DASHBOARD = Path(web.__file__).parent
KEY = re.compile(
    r"""["']((?:common|customer|dev|factors|manage|menu|notes|problems|review|shell)\.[a-z0-9_]*[a-z0-9])["']"""
)
# In Python only what a call names counts: the audit actions share the prefixes.
CALLED = re.compile(
    r"""\b(?:say|text|words)\(\s*["']([a-z]+\.[a-z0-9_]*[a-z0-9])["']"""
)
# Code, scripts and the cells of the dev tables (recorded results, English data) are not page text.
TAG = re.compile(r"<(script|style|code|td)\b.*?</\1>|<[^>]+>", re.S)
# Words that only one of the two languages uses; a page in the other one must not hold them.
ENGLISH_ONLY = re.compile(r"\b(the|and|with|your|Customers|Sign out|Sign in)\b")
GERMAN_ONLY = re.compile(r"\b(und|der|die|das|nicht|Sie|Kunden|Abmelden|Anmelden)\b")


def _visible(html: str) -> str:
    return TAG.sub(" ", html)


def test_both_tables_have_the_same_keys_and_fields():
    assert set(DE) == set(EN)
    for key in DE:
        assert DE[key].strip() and EN[key].strip(), key
        assert i18n.placeholders(DE[key]) == i18n.placeholders(EN[key]), key
        for text in (DE[key], EN[key]):
            fields = [name for _, name, _, _ in string.Formatter().parse(text) if name]
            assert all(name.isidentifier() for name in fields), key


def test_every_key_a_template_or_module_names_exists_in_german():
    named = set()
    for path in DASHBOARD.glob("*.py"):
        named |= set(CALLED.findall(path.read_text(encoding="utf-8")))
    for path in (DASHBOARD / "templates").glob("*.html"):
        named |= set(KEY.findall(path.read_text(encoding="utf-8")))
    assert named, "no key found: the pattern is broken"
    assert named - set(DE) == set()


def test_a_key_missing_in_english_shows_german_and_one_missing_in_german_fails():
    catalog = i18n.Catalog({"x.a": "Hallo", "x.b": "Zwei"}, {"x.a": "Hello"})
    i18n.use("en")
    assert catalog.text("x.a") == "Hello"
    assert catalog.text("x.b") == "Zwei"
    with pytest.raises(KeyError):
        catalog.text("x.c")
    with pytest.raises(KeyError):
        catalog.say("x.c")
    i18n.use(None)


def test_pick_takes_only_the_two_codes():
    assert [i18n.pick(v) for v in ("de", "en", "fr", "", None, "EN", "de;x")] == [
        "de",
        "en",
        "de",
        "de",
        "de",
        "de",
        "de",
    ]


def test_arguments_are_escaped_and_the_table_text_is_markup():
    i18n.use("en")
    shown = CATALOG.t("customer.back_to", key="<b>x</b>")
    assert "&lt;b&gt;" in shown and "<b>" not in shown
    assert "<code>" in CATALOG.t(
        "customer.log_intro", call_id="1", reason="r", reference="2", name="n"
    )
    i18n.use(None)


def test_the_sign_in_page_is_german_by_default(client):
    page = client.get("/login")
    assert '<html lang="de">' in page.text
    assert "Jeder Kunde auf einen Blick." in page.text
    assert not ENGLISH_ONLY.search(_visible(page.text))


def test_the_cookie_chooses_english_and_an_unknown_code_means_german(client):
    english = client.get("/login", cookies={"ops_lang": "en"})
    assert '<html lang="en">' in english.text
    assert "Every customer at a glance." in english.text
    assert not GERMAN_ONLY.search(_visible(english.text))
    for odd in ("fr", "", "DE", "en-US", "<script>"):
        assert (
            '<html lang="de">' in client.get("/login", cookies={"ops_lang": odd}).text
        )


def _switch(client, **form):
    client.get("/login")
    form.setdefault("csrf_token", client.cookies.get("ops_csrf", ""))
    return client.post("/language", data=form, follow_redirects=False)


def test_the_switch_sets_the_cookie_and_it_survives_a_reload(client):
    answer = _switch(client, lang="en", next="/login")
    assert answer.status_code == 303 and answer.headers["location"] == "/login"
    cookie = answer.headers["set-cookie"]
    assert "ops_lang=en" in cookie and "HttpOnly" in cookie and "Max-Age" in cookie
    assert "Every customer at a glance." in client.get("/login").text
    assert "Every customer at a glance." in client.get("/login").text
    _switch(client, lang="de", next="/login")
    assert "Jeder Kunde auf einen Blick." in client.get("/login").text


def test_the_switch_keeps_only_a_known_code_and_a_local_path(client):
    answer = _switch(client, lang="klingon", next="https://evil.example/x")
    assert answer.headers["location"] == "/"
    assert "ops_lang=de" in answer.headers["set-cookie"]
    answer = _switch(client, lang="en", next="//evil.example")
    assert answer.headers["location"] == "/"


def test_the_switch_needs_the_csrf_token(client):
    client.get("/login")
    answer = client.post("/language", data={"lang": "en"}, follow_redirects=False)
    assert answer.status_code == 403


def test_the_login_page_offers_both_languages_as_buttons(client):
    page = client.get("/login").text
    assert page.count('name="lang"') == 2
    assert (
        'value="de"' in page and 'value="en"' in page and 'aria-pressed="true"' in page
    )


PAGES = ("/", "/factors", "/dev", "/new-customer")


@pytest.mark.parametrize("language", ["de", "en"])
def test_the_signed_in_pages_hold_one_language(client, factors, clock, language):
    assert _sign_in(client, _code(factors.totp_secret, clock.at)).status_code == 303
    client.cookies.set("ops_lang", language)
    other = GERMAN_ONLY if language == "en" else ENGLISH_ONLY
    for path in PAGES:
        page = client.get(path)
        assert page.status_code == 200, path
        assert f'<html lang="{language}">' in page.text
        assert not other.search(_visible(page.text)), (
            path,
            other.findall(_visible(page.text)),
        )


def test_money_keeps_the_german_comma_in_german_only():
    cents = 1250
    i18n.use("de")
    assert web._euro(cents) == "12,50 EUR"
    i18n.use("en")
    assert web._euro(cents) == "12.50 EUR"
    i18n.use(None)


def test_how_long_ago_follows_the_language():
    from datetime import UTC, datetime, timedelta

    at_now = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    i18n.use("de")
    assert web._ago(at_now - timedelta(minutes=5), at_now) == "vor 5 Min."
    i18n.use("en")
    assert web._ago(at_now - timedelta(minutes=5), at_now) == "5 min ago"
    i18n.use(None)


@pytest.mark.parametrize(
    ("method", "path", "back"),
    [
        ("GET", "/factors", "/factors"),
        ("POST", "/customers/alpha/calls", "/customers/alpha"),
        ("POST", "/customers/alpha/manage/pin", "/customers/alpha"),
        ("POST", "/dev/call", "/dev"),
        ("POST", "/login", "/login"),
        ("POST", "/nowhere/at/all", "/"),
    ],
)
def test_the_switch_leads_back_to_a_page_a_get_can_show(method, path, back):
    """A page a POST rendered has no GET of its own: the redirect would be a 405."""
    from starlette.requests import Request

    request = Request({"type": "http", "method": method, "path": path, "headers": []})
    assert web._get_page(request) == back
