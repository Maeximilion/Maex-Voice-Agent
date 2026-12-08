"""Measure a menu extraction against the true menu (#572 PR 4, rule 4).

    python -m evals.menu_intake.score <extracted menu_items.csv> <true menu_items.csv>

Both are docs/14 `menu_items.csv` files. The true one for the pilot is its
register export through the converter (T-4.11) or the menu in its database;
real menus stay outside the repo (like `imports/`), and so do their results.

Rows are matched by card number in the form the search compares ("07" is
"7", case ignored). Prints one JSON object: rows found, missed and invented,
exact matches of name (spacing and case ignored) and price, the share of true
rows that need no edit (number, name and price right) and the rows marked
unreadable. The bar proposed on #572 to use a model at all: no invented row
that survives the review unnoticed, 80 percent of rows without an edit, and a
review clearly faster than typing; Maxi decides with these numbers.
"""

import csv
import io
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any


def _key(number: str) -> str:
    text = number.strip().lower()
    stripped = text.lstrip("0")
    return stripped if stripped and stripped[0].isdigit() else text


def _name(text: str) -> str:
    return " ".join(text.split()).casefold()


def _rows(text: str) -> dict[str, dict[str, str]]:
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")), delimiter=";")
    rows: dict[str, dict[str, str]] = {}
    for raw in reader:
        row = {k: (v or "").strip() for k, v in raw.items() if k is not None}
        if row.get("number"):
            rows.setdefault(_key(row["number"]), row)
    return rows


def score(extracted: str, truth: str) -> dict[str, Any]:
    got, want = _rows(extracted), _rows(truth)
    found = sorted(set(got) & set(want))
    names = [k for k in found if _name(got[k]["name"]) == _name(want[k]["name"])]
    prices = [k for k in found if got[k].get("price_eur") == want[k].get("price_eur")]
    clean = sorted(set(names) & set(prices))
    return {
        "true_rows": len(want),
        "extracted_rows": len(got),
        "found": len(found),
        "missed": sorted(set(want) - set(got)),
        "invented": sorted(set(got) - set(want)),
        "name_exact": len(names),
        "price_exact": len(prices),
        "wrong_price": [k for k in found if k not in prices],
        "no_edit": len(clean),
        "no_edit_share": round(len(clean) / len(want), 3) if want else 0.0,
        "marked_unreadable": sum(
            r.get("unreadable", "").lower() in ("ja", "yes", "true")
            for r in got.values()
        ),
    }


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2:
        print(__doc__.strip().split("\n\n")[1], file=sys.stderr)
        return 2
    extracted, truth = (Path(a).read_text(encoding="utf-8") for a in args)
    print(json.dumps(score(extracted, truth), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
