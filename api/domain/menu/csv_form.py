"""The CSV form of docs/14, written once for the import files and every export
of them (repo audit 13.12.2026). Standard library only: `scripts/call_log.py`
and `scripts/menu_extract.py` import it without the database's packages."""

import csv
import io
from collections.abc import Iterable, Sequence


def csv_text(header: Sequence[str], rows: Iterable[Sequence[str]]) -> str:
    """The docs/14 CSV form: semicolon, as a German spreadsheet expects; UTF-8
    without BOM. The one writer of the import format and its exports."""
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";", lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    return out.getvalue()
