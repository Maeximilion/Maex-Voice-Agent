"""Read the dBase tables of the till, read-only (T-4.11).

A reader of our own instead of a library: the six files of the till only need
text, number, logical, date and memo, the format has been fixed for decades,
and the tests have to write synthetic files themselves anyway (real till data
never enters the repo). So it stays with the standard library.

Takes bytes, not paths: opening the file is the job of `scripts/kasse_to_csv.py`.
The reader returns deleted rows (marker `*`) with `deleted=True`; the till
blocks an article by marking it that way (docs/14 §Quelle Kasse).
"""

import struct
from dataclasses import dataclass

# Byte 29 in the header: language driver. Only what is known; anything else is
# an error instead of a guessed code page, otherwise umlauts would silently go wrong.
_CODEPAGES = {
    0x01: "cp437",
    0x02: "cp850",
    0x03: "cp1252",
    0x09: "cp437",
    0x0A: "cp850",
    0x0F: "cp437",  # German OEM, this is how the till writes
    0x10: "cp850",
    0x57: "cp1252",
    0x58: "cp1252",
}
_HEADER_END = 0x0D
_EOF = 0x1A
# Valid values of a logical field: true, false, unknown (empty or ?).
_LOGICAL = frozenset(["", "?", *"TtYyFfNn"])
_DELETED = ord("*")
_STATUS = (ord(" "), _DELETED)
# dBase IV: a memo block starts with FF FF 08 00 and the length including the header.
_MEMO_IV = b"\xff\xff\x08\x00"
_MEMO_III_END = b"\x1a"
# Version byte of the table -> memo format. It applies to every block of the
# .DBT, there is never a guess per block (Codex PR #149).
_MEMO_III, _MEMO_IV_FORMAT = "III", "IV"
_MEMO_FORMATS = {0x83: _MEMO_III, 0x8B: _MEMO_IV_FORMAT, 0x8E: _MEMO_IV_FORMAT}


class DbfError(ValueError):
    """The file is not a readable dBase table."""


@dataclass(frozen=True)
class Field:
    name: str
    type: str
    length: int
    decimals: int


@dataclass(frozen=True)
class Table:
    fields: tuple[Field, ...]
    encoding: str
    rows: tuple[dict[str, str], ...]
    deleted: tuple[bool, ...]

    def live(self) -> list[dict[str, str]]:
        """Only the rows that are not deleted."""
        return [r for r, d in zip(self.rows, self.deleted, strict=True) if not d]


def read_table(data: bytes, memo: bytes | None = None) -> Table:
    """Read a table. All values as text, without surrounding spaces; memo resolved.

    Numbers stay text ("  6.50" -> "6.50"): money only becomes cents during the
    conversion, never via float (CLAUDE.md §8). Every broken file ends in
    DbfError, so the caller shows a message instead of a traceback (review T-4.11).
    """
    try:
        return _read(data, memo)
    except UnicodeDecodeError as exc:
        raise DbfError(
            f"Zeichensatz passt nicht zum Inhalt (Byte 0x{exc.object[exc.start]:02x})"
        ) from exc
    except (IndexError, struct.error) as exc:
        raise DbfError("Datei beschädigt oder abgeschnitten") from exc


def _read(data: bytes, memo: bytes | None) -> Table:
    if len(data) < 32:
        raise DbfError("Datei zu kurz für einen dBase-Kopf")
    count, header_len, record_len = struct.unpack("<IHH", data[4:12])
    driver = data[29]
    encoding = _CODEPAGES.get(driver)
    if encoding is None:
        raise DbfError(f"Unbekannter Zeichensatz (Sprachtreiber 0x{driver:02x})")

    if header_len > len(data):
        raise DbfError("Datei kürzer als im Kopf angegeben")
    fields: list[Field] = []
    offset = 32
    while offset < header_len and data[offset] != _HEADER_END:
        raw = data[offset : offset + 32]
        name = raw[:11].split(b"\0", 1)[0].decode("ascii")
        fields.append(Field(name, chr(raw[11]), raw[16], raw[17]))
        offset += 32
    if sum(f.length for f in fields) + 1 != record_len:
        raise DbfError("Satzlänge passt nicht zu den Feldern")
    rest = len(data) - (header_len + count * record_len)
    if rest < 0:
        raise DbfError("Datei kürzer als im Kopf angegeben")
    if rest > 1 or (rest == 1 and data[-1] != _EOF):
        # More than the end marker 0x1A, even half a row: a copy made in the middle of
        # an append, the new row would otherwise be silently missing (Codex PR #149).
        raise DbfError(
            "Datei länger als im Kopf angegeben, Kopie während einer Änderung?"
        )
    memo_format = _MEMO_FORMATS.get(data[0])
    if any(f.type == "M" for f in fields):
        if memo is None:
            # Without the .DBT the long fields would be silently empty (docs/14).
            raise DbfError("Memo-Datei (.DBT) fehlt")
        if memo_format is None:
            raise DbfError(f"Unbekanntes Memo-Format (Version 0x{data[0]:02x})")

    rows: list[dict[str, str]] = []
    deleted: list[bool] = []
    for index in range(count):
        start = header_len + index * record_len
        record = data[start : start + record_len]
        if record[0] not in _STATUS:
            # Only " " and "*": a blocked article must not silently become
            # active again because its marker is broken (Codex PR #149).
            raise DbfError(f"Zeile {index + 1}: Löschmarke 0x{record[0]:02x} ungültig")
        is_deleted = record[0] == _DELETED
        deleted.append(is_deleted)
        row: dict[str, str] = {}
        pos = 1
        for field in fields:
            raw = record[pos : pos + field.length]
            pos += field.length
            if field.type == "M":
                # Never read the memo of deleted rows: their pointer can point into
                # the void and would otherwise block the whole import.
                row[field.name] = (
                    ""
                    if is_deleted
                    else _memo(memo or b"", raw, encoding, memo_format or "")
                )
            else:
                value = raw.decode(encoding).strip()
                if field.type == "L" and value not in _LOGICAL:
                    # A broken WRGSHOWALL would otherwise silently restrict an extra
                    # (Codex PR #149).
                    raise DbfError(
                        f"Zeile {index + 1}: {field.name} „{value}“ ist kein "
                        "logischer Wert"
                    )
                row[field.name] = value
        rows.append(row)
    return Table(tuple(fields), encoding, tuple(rows), tuple(deleted))


def _memo(memo: bytes, pointer: bytes, encoding: str, memo_format: str) -> str:
    text = pointer.decode("ascii", "replace").strip()
    if not text or text.strip("0") == "":
        return ""  # empty or 0: no memo
    if not text.isdigit():
        # A broken pointer is not an empty memo: otherwise e.g. the product
        # groups of an extra would silently disappear (Codex PR #149).
        raise DbfError(f"Memo-Zeiger „{text}“ unlesbar")
    if len(memo) < 32:
        raise DbfError("Memo-Datei zu kurz")
    # With dBase IV the block size is in bytes 20-21; dBase III only knows 512,
    # there the bytes are free and must not be read.
    # Little-endian, verified on the real till files: bytes 20-21 = 00 04
    # (1024), memo length 56 00 00 00 (86). Big-endian would give 4 and 1.4 bn.
    # (Codex PR #149 suggested big-endian, refuted).
    if memo_format == _MEMO_IV_FORMAT:
        block_size = struct.unpack("<H", memo[20:22])[0] or 512
    else:
        block_size = 512
    start = int(text) * block_size
    if start >= len(memo):
        raise DbfError(f"Memo-Block {text} fehlt in der .DBT")
    if memo_format == _MEMO_IV_FORMAT:
        if memo[start : start + 4] != _MEMO_IV:
            raise DbfError(f"Memo-Block {text} ohne dBase-IV-Kennung, .DBT beschädigt")
        length = struct.unpack("<I", memo[start + 4 : start + 8])[0]
        # Half a memo is not a shorter memo: otherwise e.g. product groups
        # of an extra would be silently missing (Codex PR #149).
        if length < 8 or start + length > len(memo):
            raise DbfError(f"Memo-Block {text} abgeschnitten")
        body = memo[start + 8 : start + length]
    else:
        end = memo.find(_MEMO_III_END, start)
        if end == -1:
            raise DbfError(f"Memo-Block {text} ohne Ende, .DBT abgeschnitten")
        body = memo[start:end]
    # 0x8D 0x0A is a soft line break of the memo editor, not an "ì" (review T-4.11).
    return body.replace(b"\x8d\x0a", b"\r\n").decode(encoding).strip()
