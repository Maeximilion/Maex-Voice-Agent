"""Convert till files (.dbf) into the CSV files per docs/14 (T-4.11).

Usage:
    python -m scripts.kasse_to_csv imports/kasse --out imports
    python -m scripts.kasse_to_csv imports/kasse --out imports --allergens-confirmed-by Maxi

Reads copies only: artikel.DBF + .DBT, zutaten.DBF + .DBT, warengrp.dbf,
zutgrp.DBF (upper and lower case do not matter). Writes menu_items.csv,
item_options.csv and item_allergens.csv into the target folder.
item_aliases.csv from the chat stays; rows for numbers the till does not
deliver are in item_aliases.verworfen.csv and come back as soon as the dish is
there again.

The import reads the folder as one set of files. Hence all or nothing: first
everything is read and computed, then every file is written as a copy next to
it, only after that are all of them swapped. Without a single dish the
converter writes nothing. Afterwards as always:
    python -m scripts.import_menu imports --dry-run

Exit code: 0 written, 1 written but articles with errors in the report
(not taken over), 2 nothing written (folder, file or format not readable,
target locked, e.g. open in Excel). The logic is in
api/domain/menu/pos_convert.py.
"""

import argparse
import contextlib
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from api.domain.menu.importer import ALIASES_FILE, FILES, parse
from api.domain.menu.pos_convert import convert, split_aliases
from api.domain.menu.pos_dbf import DbfError, Table, read_table

# Product groups that are not ordered on the phone (drinks, set menus, deposit,
# internals), Maxi 26.09.2026. Can be overridden with --skip-groups.
ALIASES_DROPPED = "item_aliases.verworfen.csv"
DEFAULT_SKIP_GROUPS = (
    "015,016,017,018,019,020,021,022,023,024,025,100,101,102,"
    "EXS,FRE,GAH,GEH,GET,OHN,PFA,RTN,SON"
)


def _find(folder: Path, name: str) -> Path:
    for path in folder.iterdir():
        if path.name.lower() == name.lower():
            return path
    raise FileNotFoundError(f"{name} fehlt in {folder}")


def load(folder: Path, table: str, memo: bool = False) -> Table:
    try:
        data = _find(folder, f"{table}.dbf").read_bytes()
        memo_data = _find(folder, f"{table}.dbt").read_bytes() if memo else None
    except FileNotFoundError:
        raise
    except OSError as exc:
        # Locked (the till has the file open), folder instead of file, read error:
        # a message with exit 2 instead of a traceback (Codex PR #149).
        raise DbfError(f"{table}: Datei nicht lesbar ({exc.strerror or exc})") from exc
    try:
        return read_table(data, memo_data)
    except DbfError as exc:
        raise DbfError(f"{table}: {exc}") from exc


class AliasFileError(OSError):
    """Alias file not readable for the import: then nothing is written."""


class ImportCheckError(Exception):
    """The set of files would not pass the check of import_menu."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


class PartialPublishError(Exception):
    """Swap failed and so did the rollback: the folder is mixed."""


@dataclass
class Output:
    """What is written and what is removed, plus notes for the report."""

    write: dict[str, str] = field(default_factory=dict)
    remove: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def plan_aliases(out: Path, numbers: list[str], output: Output) -> None:
    """Split alias file and separated rows against the new menu, read-only. A
    read error (locked) goes to the caller as OSError before any file is
    written."""
    source, side = out / ALIASES_FILE, out / ALIASES_DROPPED
    texts: dict[Path, str | None] = {}
    for path in (source, side):
        try:
            texts[path] = (
                path.read_text(encoding="utf-8-sig") if path.is_file() else None
            )
        except UnicodeDecodeError as exc:
            # import_menu reads the file as UTF-8 and would abort on it: a
            # set of files the import cannot read is not
            # written (Codex PR #149).
            raise AliasFileError(
                0, f"{path.name} ist nicht UTF-8, als UTF-8 speichern", str(path)
            ) from exc
    if texts[source] is None and texts[side] is None:
        return
    split = split_aliases(texts[source], texts[side], numbers)
    if split is None:
        # import_menu would not read the file like this: write nothing (Codex PR #149).
        raise AliasFileError(
            0,
            f"{ALIASES_FILE} ohne Spalte number oder alias, oder mit anderen Spalten "
            f"als {ALIASES_DROPPED}",
            str(source),
        )
    output.write[ALIASES_FILE] = split.kept
    if split.dropped is None:
        # All rows are back in the alias file; the side file is empty.
        if side.exists():
            output.remove.append(ALIASES_DROPPED)
        return
    output.write[ALIASES_DROPPED] = split.dropped
    output.notes.append(
        "Warnung: Aliase zu Nummern, die die Kasse nicht liefert, liegen in "
        f"{ALIASES_DROPPED} und kommen zurück, sobald das Gericht wieder "
        f"übernommen wird: {', '.join(split.dropped_numbers)}"
    )


def publish(out: Path, output: Output) -> None:
    """All or nothing, as far as the file system allows (Codex PR #149):
    1. open every existing target file as a trial - locked (Excel) shows up
       before anything is swapped;
    2. write every file as a copy next to it - disk full shows up before
       anything is swapped;
    3. only then swap, every old file to .bak first; if a swap fails,
       everything swapped is rolled back.
    So the folder stays as it was, unless the rollback itself fails
    (PartialPublishError, its own message)."""
    targets = [out / name for name in [*output.write, *output.remove]]
    for path in targets:
        if path.exists():
            try:
                with path.open("a", encoding="utf-8"):
                    pass
            except OSError as exc:
                raise OSError(exc.errno, exc.strerror, str(path)) from exc
    staged: list[tuple[Path, Path]] = []
    try:
        for name, text in output.write.items():
            path = out / name
            tmp = path.with_name(path.name + ".tmp")
            staged.append((tmp, path))
            tmp.write_text(text, encoding="utf-8")
    except BaseException:
        for tmp, _ in staged:
            tmp.unlink(missing_ok=True)
        raise
    # Every old file to .bak first, then the new one into its place. If a step
    # fails, everything swapped is rolled back (Codex PR #149).
    moves: list[tuple[Path | None, Path]] = [*staged]
    moves += [(None, out / name) for name in output.remove]
    done: list[tuple[Path, Path | None]] = []
    try:
        for tmp, path in moves:
            backup = None
            if path.exists():
                backup = path.with_name(path.name + ".bak")
                os.replace(path, backup)
            done.append((path, backup))
            if tmp is not None:
                os.replace(tmp, path)
    except BaseException:
        failed = []
        for path, backup in reversed(done):
            try:
                if backup is not None:
                    os.replace(backup, path)
                else:
                    path.unlink(missing_ok=True)
            except OSError:
                failed.append(path.name)
        # Clean-up must never cover up the message "gemischt" (Codex PR #149).
        for tmp, _ in staged:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
        if failed:
            raise PartialPublishError(
                "Zurückrollen gescheitert bei " + ", ".join(failed)
            ) from None
        raise
    # From here on everything is swapped. A .bak that cannot be deleted
    # (virus scanner, Explorer) is only clean-up work, not an error (Codex PR #149).
    leftover = []
    for _, backup in done:
        if backup is not None:
            try:
                backup.unlink(missing_ok=True)
            except OSError:
                leftover.append(backup.name)
    if leftover:
        output.notes.append(
            "Warnung: alles geschrieben, aber nicht löschbar (später von Hand "
            "entfernen): " + ", ".join(leftover)
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Kassendateien in CSV umwandeln")
    parser.add_argument("folder", type=Path, help="Ordner mit den Kopien der Kasse")
    parser.add_argument("--out", type=Path, default=Path("imports"))
    parser.add_argument(
        "--allergens-confirmed-by",
        default=None,
        help="wer die Allergene in der Kasse geprüft hat; ohne: keine übernommen",
    )
    parser.add_argument("--skip-groups", default=DEFAULT_SKIP_GROUPS)
    args = parser.parse_args(argv)

    if not args.folder.is_dir():
        print(f"Ordner nicht gefunden: {args.folder}", file=sys.stderr)
        return 2
    try:
        tables = {
            "artikel": load(args.folder, "artikel", memo=True),
            "warengrp": load(args.folder, "warengrp"),
            "zutaten": load(args.folder, "zutaten", memo=True),
            "zutgrp": load(args.folder, "zutgrp"),
        }
        result = convert(
            **tables,
            skip_groups=args.skip_groups.split(","),
            allergens_confirmed_by=args.allergens_confirmed_by,
        )
    except (FileNotFoundError, DbfError) as exc:
        print(f"Fehler: {exc} - nichts geschrieben.", file=sys.stderr)
        return 2
    if not result.menu:
        # Wrong product groups, wrong folder, copy in the middle of a change:
        # an empty menu would deactivate everything on import (review T-4.11).
        print(result.as_text())
        print("Fehler: kein Gericht übernommen - nichts geschrieben.", file=sys.stderr)
        return 2

    output = Output(write=result.csv_files())
    try:
        args.out.mkdir(parents=True, exist_ok=True)
        plan_aliases(args.out, [row["number"] for row in result.menu], output)
        # Check like import_menu before anything is swapped: an alias the import
        # rejects would make the whole set unusable (Codex PR #149).
        check = parse({name: output.write.get(name) for name in FILES})
        if not check.ok:
            raise ImportCheckError(check.errors)
        publish(args.out, output)
    except ImportCheckError as exc:
        print(
            "Fehler: den Satz lehnte import_menu ab. Nichts geschrieben, der "
            "Ordner ist auf dem alten Stand.",
            file=sys.stderr,
        )
        for error in exc.errors:
            print(f"  {error}", file=sys.stderr)
        return 2
    except PartialPublishError as exc:
        print(
            f"Fehler: {exc}. Der Ordner ist gemischt: nicht importieren, die "
            ".bak-Dateien zurückbenennen oder erneut umwandeln.",
            file=sys.stderr,
        )
        return 2
    except AliasFileError as exc:
        print(
            f"Fehler: {exc.strerror}. Nichts geschrieben, der Ordner ist auf dem "
            "alten Stand.",
            file=sys.stderr,
        )
        return 2
    except OSError as exc:
        name = Path(exc.filename).name if exc.filename else args.out
        print(
            f"Fehler: {name} nicht les- oder schreibbar ({exc.strerror or exc}), "
            "Datei offen? Nichts geschrieben, der Ordner ist auf dem alten Stand.",
            file=sys.stderr,
        )
        return 2
    print(result.as_text())
    for note in output.notes:
        print(note)
    print(
        f"Geschrieben nach {args.out}. Weiter: python -m scripts.import_menu "
        f"{args.out} --dry-run"
    )
    return 1 if result.errors else 0


if __name__ == "__main__":
    sys.exit(main())
