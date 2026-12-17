"""The review of a menu intake (#572 PR 3, docs/23 §9).

The operator reviews a customer's menu as rows beside the sanitised pages:
dishes (number, name, category, price, description, aliases) and their
options. The rows start empty and are typed, or are loaded from the CSV set
the extraction wrote on the workbench (`scripts/menu_extract.py`, decision 2
of #572: the model never runs on the server). Every row stays editable.

Rules this module keeps (hard rules 1 to 3):

- A price starts unconfirmed, loaded or typed; the import is refused until the
  operator confirmed every price of dishes and options (`unconfirmed`); a
  confirmed price edited afterwards is unconfirmed again (`from_form`).
- There is no allergen column: since 01.12.2026 an allergy is a dish note and
  the agent states no allergen facts, and the set this review builds carries
  no `item_allergens.csv`, so the import leaves the stored lists as they are.
  Nothing a model read can reach them.
- The set goes through the stack's dry run before the import
  (`dashboard/app.py`): the importer's own rules, as for every import. Its
  messages are placed on the rows they name. The dashboard never imports the
  importer itself (it would build a customer stack's settings, docs/11).

The draft lives as JSON on the intake's row (op009) and goes with its files.
"""

import csv
import hashlib
import io
import json
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, fields, replace
from typing import Any

from api.dashboard.text import text as words
from api.domain.menu.csv_form import csv_text
from api.domain.menu.numberwords import canonical_card

MENU_FILE = "menu_items.csv"
OPTIONS_FILE = "item_options.csv"
ALIASES_FILE = "item_aliases.csv"
MAX_ITEMS = 600
MAX_OPTIONS = 2000
# The page ordinal of a row: 0 is "no page" (typed, or a CSV without pages).
NO_PAGE = 0

ITEM_HEADER = ("number", "name", "category", "price_eur", "description", "active")
OPTION_HEADER = (
    "number",
    "group_name",
    "option_name",
    "price_delta_eur",
    "is_default",
    "required",
)
ALIAS_HEADER = ("number", "alias")


@dataclass
class Item:
    page: int = NO_PAGE
    number: str = ""
    name: str = ""
    category: str = ""
    price: str = ""
    description: str = ""
    # Comma separated, as the operator types them; one alias row each.
    aliases: str = ""
    price_ok: bool = False
    # The extraction could not read the row for sure (its readability flag).
    unreadable: bool = False
    # Orderable; a loaded register set's "nein" is kept, never switched back on.
    active: bool = True


@dataclass
class Option:
    number: str = ""
    group: str = ""
    option: str = ""
    delta: str = ""
    default: bool = False
    required: bool = False
    price_ok: bool = False


@dataclass
class Draft:
    items: list[Item] = field(default_factory=list)
    options: list[Option] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        return asdict(self)


type Row = Item | Option


def _key(row: Row) -> tuple[str, ...]:
    """What a price tick confirms: the price of this dish's number, for an
    option also its group and name."""
    if isinstance(row, Item):
        return (row.number, row.price)
    return (row.number, row.group, row.option, row.delta)


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _of[T: (Item, Option)](kind: type[T], raw: Any) -> T:
    """A row from stored JSON, keeping only known fields of the right type."""
    found = raw if isinstance(raw, dict) else {}
    made = kind()
    for f in fields(kind):
        value = found.get(f.name)
        default = getattr(made, f.name)
        if isinstance(default, bool):
            setattr(made, f.name, value if isinstance(value, bool) else default)
        elif isinstance(default, int):
            ok = isinstance(value, int) and not isinstance(value, bool) and value >= 0
            setattr(made, f.name, value if ok else NO_PAGE)
        else:
            setattr(made, f.name, _text(value))
    return made


def from_json(raw: dict[str, Any] | None) -> Draft:
    raw = raw or {}
    items = raw.get("items")
    options = raw.get("options")
    items = items if isinstance(items, list) else []
    options = options if isinstance(options, list) else []
    return Draft(
        [_of(Item, r) for r in items[:MAX_ITEMS]],
        [_of(Option, r) for r in options[:MAX_OPTIONS]],
    )


def _number(value: str) -> int | None:
    """A small count from a form or CSV field; None for anything else (int()
    refuses strings over 4300 digits with a ValueError, a 500)."""
    return int(value) if value.isdecimal() and len(value) <= 6 else None


def _count(form: dict[str, str], name: str, cap: int) -> int:
    return min(_number(form.get(name, "")) or 0, cap)


def ordinal(value: str, pages: int) -> int:
    """A page ordinal of the intake, or "no page" for anything else."""
    found = _number(value)
    return found if found is not None and found <= pages else NO_PAGE


def seen(draft: Draft) -> str:
    """The draft a review page shows, posted back with its rows (`from_form`)."""
    text = json.dumps(draft.as_json(), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def _ticked(form: dict[str, str], at: str, fresh: bool, was: Row, now: Row) -> bool:
    """A price box counts only for the price the page showed for that dish, the
    one stored at that index: a box ticked and then left while its price or
    dish number is edited, or a price typed and ticked in one go, confirms
    nothing (hard rule 1, #1272).
    A tick on a price stored open counts only from a page showing the stored
    rows: a second click on Save, a resent post or an older tab does not
    confirm the price the first post opened again. An older tab keeps a
    stored tick only when its whole row is the stored one: another dish may
    stand at that index now, at the same price (#1272)."""
    if form.get(at + "price_ok") != "on" or _key(was) != _key(now):
        return False
    return fresh or (was.price_ok and replace(was, price_ok=False) == now)


def from_form(form: dict[str, str], pages: int, stored: Draft) -> Draft:
    """The rows the review form posted. A row ticked `drop` is left out; a
    page ordinal outside the intake's pages becomes "no page". A form index
    names the stored row of that index, the page being rendered from `stored`
    (its `seen`); a form from another draft keeps only the ticks of rows it
    posts unchanged."""
    fresh = form.get("seen") == seen(stored)
    draft = Draft()
    for i in range(_count(form, "items", MAX_ITEMS)):
        at = f"item-{i}-"
        if form.get(at + "drop") == "on":
            continue
        price = form.get(at + "price", "").strip()
        item = Item(
            page=ordinal(form.get(at + "page", ""), pages),
            number=form.get(at + "number", "").strip(),
            name=form.get(at + "name", "").strip(),
            category=form.get(at + "category", "").strip(),
            price=price,
            description=form.get(at + "description", "").strip(),
            aliases=form.get(at + "aliases", "").strip(),
            unreadable=form.get(at + "unreadable") == "on",
            active=form.get(at + "inactive") != "on",
        )
        was = stored.items[i] if i < len(stored.items) else Item()
        item.price_ok = _ticked(form, at, fresh, was, item)
        draft.items.append(item)
    for i in range(_count(form, "options", MAX_OPTIONS)):
        at = f"option-{i}-"
        if form.get(at + "drop") == "on":
            continue
        delta = form.get(at + "delta", "").strip()
        option = Option(
            number=form.get(at + "number", "").strip(),
            group=form.get(at + "group", "").strip(),
            option=form.get(at + "option", "").strip(),
            delta=delta,
            default=form.get(at + "default") == "on",
            required=form.get(at + "required") == "on",
        )
        was_option = stored.options[i] if i < len(stored.options) else Option()
        option.price_ok = _ticked(form, at, fresh, was_option, option)
        draft.options.append(option)
    return draft


def _rows(text: str | None) -> list[dict[str, str]]:
    if not text or not text.strip():
        return []
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")), delimiter=";")
    try:
        return [
            {k: (v or "").strip() for k, v in row.items() if k is not None}
            for row in reader
        ]
    except csv.Error as bad:
        # A field over csv.field_size_limit() is no ValueError, which is
        # what the caller turns into a refusal.
        raise ValueError(words("review.not_csv", reason=str(bad))) from bad


def _yes(value: str) -> bool:
    return value.strip().lower() in ("ja", "yes", "true", "1", "x")


def loaded(files: dict[str, str], pages: int, told: list[str] | None = None) -> Draft:
    """A draft from a docs/14 CSV set, as `scripts/menu_extract.py` writes it
    (with its extra columns `page` and `unreadable`) or typed elsewhere. Every
    price starts unconfirmed; an allergen file is never read. A set larger
    than the review holds is refused whole (ValueError), never cut. An alias
    goes to the dish of its number; one without a number, or whose number no
    dish has, is left out and counted into `told`: dishes without a printed
    number would otherwise share each other's aliases."""
    items = _rows(files.get(MENU_FILE))
    options = _rows(files.get(OPTIONS_FILE))
    if len(items) > MAX_ITEMS or len(options) > MAX_OPTIONS:
        raise ValueError(
            words(
                "review.too_big",
                items=len(items),
                options=len(options),
                max_items=MAX_ITEMS,
                max_options=MAX_OPTIONS,
            )
        )
    draft = Draft()
    for row in items:
        draft.items.append(
            Item(
                page=ordinal(row.get("page", ""), pages),
                number=row.get("number", ""),
                name=row.get("name", ""),
                category=row.get("category", ""),
                price=row.get("price_eur", ""),
                description=row.get("description", ""),
                unreadable=_yes(row.get("unreadable", "")),
                active=row.get("active", "").strip().lower()
                not in ("nein", "no", "false", "0"),
            )
        )
    aliases: dict[str, list[str]] = {}
    for row in _rows(files.get(ALIASES_FILE)):
        if row.get("alias"):
            number = row.get("number", "")
            key = canonical_card(number) if number else ""
            aliases.setdefault(key, []).append(row["alias"])
    numbered = {canonical_card(i.number) for i in draft.items if i.number}
    for item in draft.items:
        if item.number:
            item.aliases = ", ".join(aliases.get(canonical_card(item.number), []))
    left = sum(len(v) for k, v in aliases.items() if k not in numbered)
    if left and told is not None:
        told.append(
            words(
                "review.alias_left_one" if left == 1 else "review.alias_left_many",
                n=left,
            )
        )
    for row in options:
        draft.options.append(
            Option(
                number=row.get("number", ""),
                group=row.get("group_name", ""),
                option=row.get("option_name", ""),
                delta=row.get("price_delta_eur", ""),
                default=_yes(row.get("is_default", "")),
                required=_yes(row.get("required", "")),
            )
        )
    return draft


def spread(draft: Draft, target: str, group: str, option: str, delta: str) -> int:
    """An option for many dishes at once ("all curries: chicken, duck +2,00"):
    `target` is a category name, or card numbers separated by commas. Added
    unconfirmed, only after the operator asked for it; a dish that has the
    option already is skipped. Returns how many rows were added."""
    wanted = target.strip()
    if not wanted or not group.strip() or not option.strip():
        return 0
    by_category = [i for i in draft.items if i.category.casefold() == wanted.casefold()]
    if by_category:
        chosen = by_category
    else:
        numbers = {canonical_card(n) for n in wanted.split(",") if n.strip()}
        chosen = [i for i in draft.items if canonical_card(i.number) in numbers]
    have = {
        (canonical_card(o.number), o.group.casefold(), o.option.casefold())
        for o in draft.options
    }
    # A group the dish has already keeps one `required` (the importer refuses
    # a mixed group): a size spread onto a required "Größe" is required too.
    required = {
        (canonical_card(o.number), o.group.casefold())
        for o in draft.options
        if o.required
    }
    added = 0
    for item in chosen:
        key = (
            canonical_card(item.number),
            group.strip().casefold(),
            option.strip().casefold(),
        )
        if key in have or len(draft.options) >= MAX_OPTIONS:
            continue
        have.add(key)
        draft.options.append(
            Option(
                item.number,
                group.strip(),
                option.strip(),
                delta.strip(),
                required=key[:2] in required,
            )
        )
        added += 1
    return added


def _flag(value: bool) -> str:
    return "ja" if value else "nein"


def files(draft: Draft) -> dict[str, str]:
    """The docs/14 CSV set of the draft. The options and aliases files are
    only sent when the draft has such rows: a missing file leaves the stored
    ones as they are, an empty one would clear them for every dish of the set
    (`Plan.options_given` of the importer). Never an allergen file."""
    found = {
        MENU_FILE: csv_text(
            ITEM_HEADER,
            [
                (
                    i.number,
                    i.name,
                    i.category,
                    i.price,
                    i.description,
                    _flag(i.active),
                )
                for i in draft.items
            ],
        )
    }
    if draft.options:
        found[OPTIONS_FILE] = csv_text(
            OPTION_HEADER,
            [
                (
                    o.number,
                    o.group,
                    o.option,
                    o.delta,
                    _flag(o.default),
                    _flag(o.required),
                )
                for o in draft.options
            ],
        )
    aliases = [
        (i.number, alias.strip())
        for i in draft.items
        for alias in i.aliases.split(",")
        if alias.strip()
    ]
    if aliases:
        found[ALIASES_FILE] = csv_text(ALIAS_HEADER, aliases)
    return found


def unconfirmed(draft: Draft) -> int:
    """Prices not yet confirmed by the operator: the import waits for none."""
    return sum(not i.price_ok for i in draft.items) + sum(
        not o.price_ok for o in draft.options
    )


# "menu_items.csv Zeile 5" or "... line 5" in the importer's messages. Six
# digits hold every line of a file the stack takes; the stack's answer is
# outside input, and `int` refuses a run of thousands of digits.
_LINE = re.compile(
    r"^(menu_items|item_options|item_aliases)\.csv (?:Zeile|line) ([0-9]{1,6})"
)
# "item_options.csv: 47/Größe: ...": the importer's message on a whole group.
_GROUP = re.compile(r"^item_options\.csv: ([^/:]+)/([^:]+): ")
# The form the importer's `parse_eur` reads ("6,90", "6,9", "6"); the stack's
# check is the authority, this only marks a row before it is asked. Seven
# ASCII euro digits at most, as there.
_EUR = re.compile(r"^[0-9]{1,7}(?:,[0-9]{1,2})?$")
_SCRIPTS = ("LATIN", "CYRILLIC", "GREEK")


def _odd(text: str) -> str | None:
    """Control or format characters, or one word in two alphabets (a Cyrillic
    "a" in a Latin word reads the same and is never found by the search)."""
    if any(unicodedata.category(c) in ("Cc", "Cf") for c in text):
        return words("review.odd_control")
    for word in text.split():
        seen = {
            unicodedata.name(c, "").split(" ", 1)[0] for c in word if c.isalpha()
        } & set(_SCRIPTS)
        if len(seen) > 1:
            return words("review.odd_mixed", word=word)
    return None


@dataclass
class Checked:
    # Row index to its messages.
    items: dict[int, list[str]] = field(default_factory=dict)
    options: dict[int, list[str]] = field(default_factory=dict)
    # Messages for no single row.
    general: list[str] = field(default_factory=list)
    # Messages that block the import (the stack's errors, a price it cannot read).
    errors: int = 0


def _alias_lines(draft: Draft) -> dict[int, int]:
    """Line of item_aliases.csv (as `files` writes it) to its dish row."""
    lines: dict[int, int] = {}
    line = 2
    for index, item in enumerate(draft.items):
        for alias in item.aliases.split(","):
            if alias.strip():
                lines[line] = index
                line += 1
    return lines


def check(
    draft: Draft, errors: Iterable[str] = (), warnings: Iterable[str] = ()
) -> Checked:
    """The stack's messages on the set (`errors`, `warnings` of its dry run),
    placed on the rows they name, and the review's own: a price not in the
    docs/14 form, an unreadable row, odd characters, a group without default
    or with a default but not required."""
    found = Checked()
    aliases = _alias_lines(draft)
    told = [(m, True) for m in errors] + [(m, False) for m in warnings]
    first_of_group: dict[tuple[str, str], int] = {}
    for index, option in enumerate(draft.options):
        first_of_group.setdefault(
            (canonical_card(option.number), option.group.casefold()), index
        )
    for message, error in told:
        found.errors += error
        text = message if error else words("review.warn", message=message)
        hit = _LINE.match(message)
        name, line = (hit.group(1), int(hit.group(2))) if hit else ("", 0)
        group = _GROUP.match(message)
        at = (
            first_of_group.get(
                (canonical_card(group.group(1)), group.group(2).casefold())
            )
            if group
            else None
        )
        if at is not None:
            found.options.setdefault(at, []).append(text)
        elif name == "menu_items" and 0 <= line - 2 < len(draft.items):
            found.items.setdefault(line - 2, []).append(text)
        elif name == "item_options" and 0 <= line - 2 < len(draft.options):
            found.options.setdefault(line - 2, []).append(text)
        elif name == "item_aliases" and line in aliases:
            found.items.setdefault(aliases[line], []).append(text)
        else:
            found.general.append(text)
    for index, item in enumerate(draft.items):
        mine = found.items.setdefault(index, [])
        if not _EUR.fullmatch(item.price):
            found.errors += 1
            mine.append(words("review.price_form", price=item.price))
        if item.unreadable:
            mine.append(words("review.unreadable"))
        for value in (
            item.number,
            item.name,
            item.category,
            item.description,
            item.aliases,
        ):
            odd = _odd(value)
            if odd:
                mine.append(words("review.odd", odd=odd))
                break
    groups: dict[tuple[str, str], list[int]] = {}
    for index, option in enumerate(draft.options):
        mine = found.options.setdefault(index, [])
        groups.setdefault(
            (canonical_card(option.number), option.group.casefold()), []
        ).append(index)
        if not _EUR.fullmatch(option.delta.removeprefix("-")):
            found.errors += 1
            mine.append(words("review.delta_form", delta=option.delta))
        odd = _odd(option.group + " " + option.option)
        if odd:
            mine.append(words("review.odd", odd=odd))
    for members in groups.values():
        if not any(draft.options[i].default for i in members):
            found.options[members[0]].append(words("review.no_default"))
        elif not any(draft.options[i].required for i in members):
            # A default counts only in a required group: sizes that came back
            # optional would never be asked for on the phone.
            found.options[members[0]].append(words("review.default_not_required"))
    found.items = {k: v for k, v in found.items.items() if v}
    found.options = {k: v for k, v in found.options.items() if v}
    return found
