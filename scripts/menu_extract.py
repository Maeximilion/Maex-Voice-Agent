"""Read menu pages with a local vision model into the docs/14 CSV set (#572 PR 4).

Runs on the workbench only (decision 2 of #572, Maxi 08.12.2026): the model is
a llama-server with a vision model on the RTX 4080; the pages never go to a
hosted provider. The result is loaded into the dashboard's review
(`api/dashboard/review.py`), where the operator checks every row and confirms
every price; nothing goes from here into a customer's menu.

    python -m scripts.menu_extract page-01.png page-02.png --out imports/extract

The pages are the sanitised PNGs the dashboard's review offers to save (or
photos as JPEG/PNG), in page order. Settings by environment:
MENU_VISION_BASE_URL (default http://127.0.0.1:8080/v1), MENU_VISION_MODEL,
MENU_VISION_API_KEY (only where the server wants one). The prompt is
`prompts/menu_intake_v2.md` (#1174: v1 asked for guessed phone names, left the
base size out of its size group, had the model work out surcharges and showed
a rule the model copied). A page's ordinal is the NN of its file name
`page-NN.png` (as the review saves it) when every page is named so, else its
place on the command line.

Writes into --out: menu_items.csv (with the review's extra columns `page` and
`unreadable`), item_options.csv, rules.txt (extras printed once for many
dishes, for the review's "one option for many dishes") and meta.json (model,
prompt, seconds and tokens per page). Never an allergen or alias file: the
model's answer is read field by field and anything else is dropped; a phone
name is not printed, so a model's alias is a guess and the operator types
aliases in the review. A folder that holds an item_aliases.csv is refused
before the first page: it would be pasted as if this run wrote it. A price
the docs/14 form does not take stays empty and the row is marked unreadable.
The surcharge of a choice printed with its own price is worked out here, in
cents, never by the model; a copied placeholder of the prompt's example is
read as nothing printed.

Exit code: 0 written, 1 a page that is no image or a model that does not
answer as asked, 2 wrong arguments.
"""

import argparse
import base64
import json
import os
import re
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx

from api.domain.menu.csv_form import csv_text

PROMPT = Path(__file__).resolve().parents[1] / "prompts" / "menu_intake_v2.md"
KINDS = {b"\x89PNG\r\n\x1a\n": "image/png", b"\xff\xd8\xff": "image/jpeg"}
# The form the importer reads (docs/14 "6,90"); "9.50" is the same price
# written with a dot, nothing else is turned into one. Seven euro digits at
# most, the bound of the importer's parse_eur, so `_cents` never meets the
# thousands of digits `int` refuses. ASCII digits only, as there.
_EUR = re.compile(r"^[0-9]{1,7}(?:,[0-9]{1,2})?$")
_DOT = re.compile(r"^([0-9]+)\.([0-9]{1,2})$")
TIMEOUT = 300.0
MAX_TEXT = 200
# A value of the prompt's example ("<dish name as printed>"), copied.
_PLACEHOLDER = re.compile(r"^<[^<>]*>$")
_PAGE_NAME = re.compile(r"^page-(\d{1,3})\.", re.IGNORECASE)
ALIASES = "item_aliases.csv"


class Refused(Exception):
    """A page or an answer this script does not use, with the reason."""


def kind(data: bytes) -> str:
    for magic, mime in KINDS.items():
        if data.startswith(magic):
            return mime
    raise Refused("not a PNG or JPEG (judged by its first bytes)")


def price(raw: Any) -> str | None:
    """The price in the docs/14 form, or None where it is not one."""
    text = (
        str(raw).replace("€", "").replace("EUR", "").strip().removeprefix("+")
        if raw is not None
        else ""
    )
    dotted = _DOT.fullmatch(text)
    if dotted:
        text = f"{dotted.group(1)},{dotted.group(2)}"
    return text if _EUR.fullmatch(text) else None


def _text(raw: Any) -> str:
    """A printed field as one line: strings (a whole number, as a dish number
    is often written, as its digits), no control characters, no copied
    placeholder."""
    if isinstance(raw, int) and not isinstance(raw, bool):
        raw = str(raw)
    if not isinstance(raw, str):
        return ""
    # Whitespace first: a line break or no-break space is not printable and
    # would glue two words together.
    text = "".join(c for c in " ".join(raw.split()) if c.isprintable())[:MAX_TEXT]
    return "" if _PLACEHOLDER.fullmatch(text) else text


def _cents(eur: str) -> int:
    """Cents of a price in the form `price` returns ("9", "9,5", "9,50")."""
    euros, _, part = eur.partition(",")
    return int(euros) * 100 + int(part.ljust(2, "0"))


def _eur(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    return f"{sign}{abs(cents) // 100},{abs(cents) % 100:02d}"


def _delta(option: dict[str, Any], base: str | None) -> str:
    """An option's surcharge over its dish's price. A choice printed with its
    own price gets the difference worked out here (rule 1: never by the
    model); a surcharge printed as such is taken as printed. What cannot be
    read stays as printed and a missing one empty: the review refuses both
    until the operator types it; never an assumed 0,00."""
    if option.get("price") is not None:
        own = price(option["price"])
        if own is None:
            return _text(option["price"])
        # Without the dish's price the choice's own price is no surcharge.
        return _eur(_cents(own) - _cents(base)) if base is not None else ""
    raw = option.get("price_delta")
    return price(raw) or _text(raw)


def _whole(digits: str) -> int | str:
    """A JSON number as an int; one longer than any price stays its text,
    which `price` refuses and `_text` keeps (`int` refuses thousands of
    digits, and json.loads would refuse the whole page)."""
    return int(digits) if len(digits) <= 18 else digits


def _answer(content: str) -> dict[str, Any]:
    body = content.strip()
    if body.startswith("```"):
        body = body.strip("`").removeprefix("json").strip()
    try:
        found = json.loads(body, parse_int=_whole)
    except ValueError as bad:
        raise Refused("the model did not answer with JSON") from bad
    if not isinstance(found, dict) or not isinstance(found.get("rows"), list):
        raise Refused("the model's answer has no list of rows")
    return found


def ask(
    client: httpx.Client, base_url: str, model: str, image: bytes, prompt: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """One page to the OpenAI-compatible chat API: its answer and token usage."""
    url = f"data:{kind(image)};base64,{base64.b64encode(image).decode()}"
    sent = {
        "model": model,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": prompt},
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": url}},
                    {"type": "text", "text": "Read this menu page."},
                ],
            },
        ],
    }
    response = client.post(f"{base_url.rstrip('/')}/chat/completions", json=sent)
    response.raise_for_status()
    try:
        data = response.json()
    except ValueError as bad:
        raise Refused("the server did not answer with JSON") from bad
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as bad:
        raise Refused("the model's answer has no message") from bad
    return _answer(content if isinstance(content, str) else ""), data.get("usage") or {}


class Collected:
    """The rows of all pages, as the CSV files take them."""

    def __init__(self) -> None:
        self.items: list[tuple[str, ...]] = []
        self.options: list[tuple[str, ...]] = []
        self.rules: list[str] = []

    def add(self, page: int, answer: dict[str, Any]) -> None:
        for row in answer.get("rows") or []:
            if not isinstance(row, dict):
                continue
            number = _text(row.get("number"))
            found = price(row.get("price"))
            options = row.get("options")
            if options is None:
                options = []
            # Anything but a plain "no" marks the row (a hint for the review);
            # options in another shape are lost, so the row says so.
            unreadable = (
                row.get("unreadable") not in (None, False)
                or found is None
                or not isinstance(options, list)
                or not all(isinstance(o, dict) for o in options)
            )
            self.items.append(
                (
                    number,
                    _text(row.get("name")),
                    _text(row.get("category")),
                    found or "",
                    _text(row.get("description")),
                    str(page),
                    "ja" if unreadable else "nein",
                )
            )
            for option in options if isinstance(options, list) else []:
                if isinstance(option, dict):
                    self.options.append(
                        (
                            number,
                            _text(option.get("group")),
                            _text(option.get("option")),
                            _delta(option, found),
                            "ja" if option.get("default") is True else "nein",
                            "ja" if option.get("required") is True else "nein",
                        )
                    )
        rules = answer.get("rules")
        for rule in rules if isinstance(rules, list) else []:
            if not isinstance(rule, dict):
                continue
            scope = rule.get("scope")
            raw = rule.get("price_delta")
            parts = [
                ", ".join(_text(s) for s in scope)
                if isinstance(scope, list)
                else _text(scope),
                _text(rule.get("group")),
                _text(rule.get("option")),
                price(raw) or _text(raw),
            ]
            # All of it a copied placeholder: nothing printed.
            if any(parts):
                self.rules.append(f"page {page}: " + " | ".join(parts))

    def files(self) -> dict[str, str]:
        return {
            "menu_items.csv": csv_text(
                (
                    "number",
                    "name",
                    "category",
                    "price_eur",
                    "description",
                    "page",
                    "unreadable",
                ),
                self.items,
            ),
            "item_options.csv": csv_text(
                (
                    "number",
                    "group_name",
                    "option_name",
                    "price_delta_eur",
                    "is_default",
                    "required",
                ),
                self.options,
            ),
            "rules.txt": "".join(f"{line}\n" for line in self.rules),
        }


def extract(
    pages: Sequence[Path],
    out: Path,
    *,
    base_url: str,
    model: str,
    client: Callable[[], httpx.Client],
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Every page in order, then the files; returns what meta.json holds."""
    prompt = PROMPT.read_text(encoding="utf-8")
    collected = Collected()
    meta: dict[str, Any] = {"model": model, "prompt": PROMPT.name, "pages": []}
    if (out / ALIASES).exists():
        raise Refused(
            f"{out / ALIASES} is no file of this run (it writes no aliases) and "
            "would be pasted as if it were: move it away or choose another folder"
        )
    for path in pages:
        # Every page is judged before the first request, not after minutes of GPU.
        with path.open("rb") as head:
            kind(head.read(16))
    named = [_PAGE_NAME.match(path.name) for path in pages]
    ordinals = (
        [int(m.group(1)) for m in named if m]
        if all(named)
        else list(range(1, len(pages) + 1))
    )
    with client() as http:
        for number, path in zip(ordinals, pages, strict=True):
            started = clock()
            answer, usage = ask(http, base_url, model, path.read_bytes(), prompt)
            collected.add(number, answer)
            meta["pages"].append(
                {
                    "page": number,
                    "seconds": round(clock() - started, 1),
                    "rows": len(answer.get("rows") or []),
                    "prompt_tokens": usage.get("prompt_tokens"),
                    "completion_tokens": usage.get("completion_tokens"),
                }
            )
    out.mkdir(parents=True, exist_ok=True)
    for name, text in collected.files().items():
        (out / name).write_text(text, encoding="utf-8")
    (out / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return meta


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("pages", nargs="+", type=Path, help="page images in order")
    parser.add_argument(
        "--out", type=Path, required=True, help="folder for the CSV set"
    )
    args = parser.parse_args(argv)
    base_url = os.environ.get("MENU_VISION_BASE_URL", "http://127.0.0.1:8080/v1")
    model = os.environ.get("MENU_VISION_MODEL", "local")
    key = os.environ.get("MENU_VISION_API_KEY", "")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        meta = extract(
            args.pages,
            args.out,
            base_url=base_url,
            model=model,
            client=lambda: httpx.Client(timeout=TIMEOUT, headers=headers),
        )
    except (Refused, httpx.HTTPError, OSError) as problem:
        print(f"menu_extract: {problem}", file=sys.stderr)
        return 1
    rows = sum(p["rows"] for p in meta["pages"])
    print(f"{len(meta['pages'])} pages, {rows} rows written to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
