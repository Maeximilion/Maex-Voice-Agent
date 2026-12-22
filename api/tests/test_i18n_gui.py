# ruff: noqa: F811
"""The display language of the operations view: German by default, English by
the `lang` cookie, the tables in step, the switch and its edge cases."""

import re
from pathlib import Path

import pytest

from api.core import i18n
from api.gui import router as gui_router
from api.gui.text import DE, EN

# The fixtures of the board tests: a scratch database, a seeded restaurant, a client.
from api.tests.test_gui_router import (  # noqa: F401
    client,
    engine,
    feste_uhr,
    tenant_id,
)

GUI = Path(gui_router.__file__).parent
PARTS = "|".join(sorted({key.split(".")[0] for key in DE}))
KEY = re.compile(rf"""["']((?:{PARTS})\.[a-z0-9_]*[a-z0-9])["']""")
CALLED = re.compile(
    r"""\b(?:say|text|tx|txCount)\(\s*["']([a-z]+\.[a-z0-9_]*[a-z0-9])["']"""
)
TAG = re.compile(r"<(script|style|code)\b.*?</\1>|<[^>]+>", re.S)
GERMAN_ONLY = re.compile(
    r"\b(und|der|die|das|nicht|Sie|keine|Bitte|Gäste|Anrufe|Abholung|Lieferung)\b"
)
COOKIE = "maex_lang"
PAGES = ("/gui/", "/gui/anmelden", "/gui/anrufe", "/gui/kennzahlen", "/gui/menue")


def _visible(html: str) -> str:
    return TAG.sub(" ", html)


def test_both_tables_have_the_same_keys_and_fields():
    assert set(DE) == set(EN)
    for key in DE:
        assert DE[key].strip() and EN[key].strip(), key
        assert i18n.placeholders(DE[key]) == i18n.placeholders(EN[key]), key


def test_every_key_a_template_or_module_names_exists_in_german():
    named: set[str] = set()
    for path in GUI.glob("*.py"):
        named |= set(CALLED.findall(path.read_text(encoding="utf-8")))
    for path in (GUI / "templates").rglob("*.html"):
        named |= set(KEY.findall(path.read_text(encoding="utf-8")))
    assert not sorted(named - set(DE))


def test_a_key_missing_in_english_shows_german_and_one_missing_in_german_fails():
    catalog = i18n.Catalog({"a.b": "Hallo", "a.c": "Nur Deutsch"}, {"a.b": "Hello"})
    assert catalog.text("a.b", "en") == "Hello"
    assert catalog.text("a.c", "en") == "Nur Deutsch"
    with pytest.raises(KeyError):
        catalog.text("a.nothing", "en")


def test_the_board_is_german_by_default(client, tenant_id):
    page = client.get("/gui/")
    assert page.status_code == 200
    assert '<html lang="de">' in page.text


@pytest.mark.parametrize("path", PAGES)
def test_the_cookie_chooses_english_and_the_page_holds_one_language(
    client, tenant_id, path
):
    client.cookies.set(COOKIE, "en")
    page = client.get(path)
    assert page.status_code == 200, path
    assert '<html lang="en">' in page.text
    assert not GERMAN_ONLY.search(_visible(page.text)), (
        path,
        GERMAN_ONLY.findall(_visible(page.text)),
    )


@pytest.mark.parametrize("odd", ["fr", "", "DE", "en-US", "<script>"])
def test_an_unknown_language_cookie_means_german(client, tenant_id, odd):
    client.cookies.set(COOKIE, odd)
    assert '<html lang="de">' in client.get("/gui/").text


def test_the_switch_sets_the_cookie_and_leads_back(client, tenant_id):
    answer = client.post(
        "/gui/sprache",
        data={"csrf_token": "testtoken", "lang": "en", "next": "/gui/anrufe"},
        follow_redirects=False,
    )
    assert answer.status_code == 303
    assert answer.headers["location"] == "/gui/anrufe"
    assert f"{COOKIE}=en" in answer.headers["set-cookie"]
    assert "HttpOnly" in answer.headers["set-cookie"]
    assert '<html lang="en">' in client.get("/gui/anrufe").text


@pytest.mark.parametrize(
    "target",
    [
        "https://evil.example/",
        "//evil.example",
        "/gui/../x",
        "/gui/inhaber",
        "//[",
        "http://[::1",
    ],
)
def test_the_switch_leads_nowhere_but_the_view(client, tenant_id, target):
    answer = client.post(
        "/gui/sprache",
        data={"csrf_token": "testtoken", "lang": "en", "next": target},
        follow_redirects=False,
    )
    assert answer.headers["location"] == "/gui/"


def test_the_switch_takes_only_the_two_codes_and_needs_the_token(client, tenant_id):
    answer = client.post(
        "/gui/sprache",
        data={"csrf_token": "testtoken", "lang": "fr", "next": "/gui/"},
        follow_redirects=False,
    )
    assert f"{COOKIE}=de" in answer.headers["set-cookie"]
    refused = client.post(
        "/gui/sprache", data={"lang": "en", "next": "/gui/"}, follow_redirects=False
    )
    assert refused.status_code == 403
    assert "set-cookie" not in refused.headers


@pytest.mark.parametrize(
    ("current", "back"),
    [
        ("http://testserver/gui/anrufe", "/gui/anrufe"),
        ("http://[", "/gui/"),
        ("//[/gui/anrufe", "/gui/"),
        ("", "/gui/"),
    ],
)
def test_the_settings_sheet_leads_back_to_a_page_of_the_view(
    client, tenant_id, current, back
):
    """A malformed address gave a 500 (#1322 G1)."""
    headers = {"HX-Request": "true", "HX-Current-URL": current}
    page = client.get("/gui/einstellungen", headers=headers)
    assert page.status_code == 200
    assert f'name="next" value="{back}"' in page.text


def test_the_sign_in_page_and_the_settings_sheet_offer_both_buttons(client, tenant_id):
    for url in ("/gui/anmelden", "/gui/einstellungen"):
        page = client.get(url, headers={"HX-Request": "true"})
        assert 'name="lang" value="de"' in page.text, url
        assert 'name="lang" value="en"' in page.text, url
