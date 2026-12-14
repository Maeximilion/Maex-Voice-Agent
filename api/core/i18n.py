"""Display language of the two browser apps (the operator dashboard, the tablet).

One plain lookup of a text by key and language, German and English. Reads no
settings and no database, so the dashboard may use it as it uses the other
`core/` helpers. What the voice agent says to callers is not part of it.

A page's language is set once per request (`use`, from the `lang` cookie);
`Catalog.t` (templates) and `Catalog.say` (Python-side messages, resolved when
the page renders) read it. The cookie holds nothing but a code of `LANGS`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from contextvars import ContextVar
from typing import Any

from markupsafe import Markup

LANGS = ("de", "en")
DEFAULT = "de"
COOKIE = "lang"
# A year; the choice is the browser's, not the restaurant's.
MAX_AGE = 365 * 24 * 3600
_PLACEHOLDER = re.compile(r"\{(\w+)")

_current: ContextVar[str] = ContextVar("display_language", default=DEFAULT)


_CODES = {code: code for code in LANGS}


def pick(value: str | None) -> str:
    """A language code as a cookie or form sent it: one of `LANGS`, else German.
    The answer is always one of our own constants, never the text that came in."""
    return _CODES.get(value or "", DEFAULT)


def use(value: str | None) -> str:
    """Set this request's language from a raw code (validated by `pick`)."""
    code = pick(value)
    _current.set(code)
    return code


def current() -> str:
    return _current.get()


def placeholders(text: str) -> frozenset[str]:
    """The `{name}` fields of a table text; both languages must name the same."""
    return frozenset(_PLACEHOLDER.findall(text))


class Say:
    """A message built in Python, turned into text when the page renders, in
    that request's language. Plain text: a template escapes all of it."""

    __slots__ = ("args", "catalog", "key")

    def __init__(self, catalog: Catalog, key: str, args: Mapping[str, Any]) -> None:
        self.catalog = catalog
        self.key = key
        self.args = args

    def __str__(self) -> str:
        return self.catalog.text(self.key, **self.args)

    def __repr__(self) -> str:
        return f"Say({self.key!r})"

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Say):
            return self.key == other.key and dict(self.args) == dict(other.args)
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self.key)

    def __add__(self, other: object) -> str:
        return str(self) + str(other)

    def __radd__(self, other: object) -> str:
        return str(other) + str(self)


class Catalog:
    """The two tables of one app. German is the reference: a key missing in
    English is shown in German, and a key missing in German is an error (a test
    walks every key both ways)."""

    def __init__(self, de: Mapping[str, str], en: Mapping[str, str]) -> None:
        self.tables: dict[str, Mapping[str, str]] = {"de": de, "en": en}

    def raw(self, key: str, lang: str | None = None) -> str:
        table = self.tables[pick(lang) if lang else current()]
        return table[key] if key in table else self.tables[DEFAULT][key]

    def text(self, key: str, /, lang: str | None = None, **args: Any) -> str:
        """Plain text with the arguments put in as they are."""
        raw = self.raw(key, lang)
        return raw.format(**args) if args else raw

    def t(self, key: str, /, **args: Any) -> Markup:
        """For a template: the table text is trusted markup (it may hold
        `<code>`), the arguments are escaped."""
        return Markup(self.raw(key)).format(**args)

    def say(self, key: str, /, **args: Any) -> Say:
        """For Python code: a message that is still to be put into words."""
        self.raw(key, DEFAULT)  # a key no German text stands for fails here
        return Say(self, key, args)
