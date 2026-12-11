"""Read the register's dBase tables, read only (T-4.11).

Own reader instead of a library: the register's six files only need text,
number, logical, date and memo, the format has been fixed for decades, and the
tests have to write synthetic files themselves anyway (real register data never
goes into the repo). So it stays with the standard library.

Takes bytes, not paths: opening a file is the job of `scripts/kasse_to_csv.py`.
Deleted rows (mark `*`) come back with `deleted=True`; the register blocks an
item by marking it so (docs/14 §Quelle Kasse).
"""

import bisect
import struct
from dataclasses import dataclass

# Byte 29 of the header: language driver. Only what is known; anything else is
# an error instead of a guessed code page, or umlauts would turn wrong silently.
_CODEPAGES = {
    0x01: "cp437",
    0x02: "cp850",
    0x03: "cp1252",
    0x09: "cp437",
    0x0A: "cp850",
    0x0F: "cp437",  # German OEM, as the register writes it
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
# dBase IV: a memo block starts with FF FF 08 00 and the length including head.
_MEMO_IV = b"\xff\xff\x08\x00"
_MEMO_III_END = b"\x1a"
# Version byte of the table -> memo format. It holds for every block of the
# .DBT, never guessed per block (Codex PR #149).
_MEMO_III, _MEMO_IV_FORMAT = "III", "IV"
_MEMO_FORMATS = {0x83: _MEMO_III, 0x8B: _MEMO_IV_FORMAT, 0x8E: _MEMO_IV_FORMAT}


class DbfError(ValueError):
    """The file is no readable dBase table."""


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
    """Read a table. Every value as text, without edge spaces; memos resolved.

    Numbers stay text ("  6.50" -> "6.50"): money becomes cents only on
    conversion, never through float (CLAUDE.md §8). Every broken file ends in
    DbfError, so the caller shows a message instead of a traceback (review T-4.11).
    """
    try:
        return _read(data, memo)
    except UnicodeDecodeError as exc:
        raise DbfError(
            f"code page does not fit the content (byte 0x{exc.object[exc.start]:02x})"
        ) from exc
    except (IndexError, struct.error) as exc:
        raise DbfError("file damaged or cut off") from exc


def _read(data: bytes, memo: bytes | None) -> Table:
    if len(data) < 32:
        raise DbfError("file too short for a dBase header")
    count, header_len, record_len = struct.unpack("<IHH", data[4:12])
    driver = data[29]
    encoding = _CODEPAGES.get(driver)
    if encoding is None:
        raise DbfError(f"unknown code page (language driver 0x{driver:02x})")

    if header_len > len(data):
        raise DbfError("file shorter than its header says")
    fields: list[Field] = []
    offset = 32
    while offset < header_len and data[offset] != _HEADER_END:
        raw = data[offset : offset + 32]
        name = raw[:11].split(b"\0", 1)[0].decode("ascii")
        fields.append(Field(name, chr(raw[11]), raw[16], raw[17]))
        offset += 32
    if sum(f.length for f in fields) + 1 != record_len:
        raise DbfError("record length does not fit the fields")
    rest = len(data) - (header_len + count * record_len)
    if rest < 0:
        raise DbfError("file shorter than its header says")
    if rest > 1 or (rest == 1 and data[-1] != _EOF):
        # More than the end mark 0x1A, half a row too: a copy taken while a row
        # was appended, the new row would be missing silently (Codex PR #149).
        raise DbfError("file longer than its header says, copied during a change?")
    memo_format = _MEMO_FORMATS.get(data[0])
    if any(f.type == "M" for f in fields):
        if memo is None:
            # Without the .DBT the long fields would be empty silently (docs/14).
            raise DbfError("memo file (.DBT) missing")
        if memo_format is None:
            raise DbfError(f"unknown memo format (version 0x{data[0]:02x})")
    starts = (
        _memo_starts(data, header_len, record_len, count, fields) if memo_format else []
    )

    rows: list[dict[str, str]] = []
    deleted: list[bool] = []
    for index in range(count):
        start = header_len + index * record_len
        record = data[start : start + record_len]
        if record[0] not in _STATUS:
            # Only " " and "*": a blocked item must not come back to life
            # silently because its mark is broken (Codex PR #149).
            raise DbfError(f"row {index + 1}: invalid deletion mark 0x{record[0]:02x}")
        is_deleted = record[0] == _DELETED
        deleted.append(is_deleted)
        row: dict[str, str] = {}
        pos = 1
        for field in fields:
            raw = record[pos : pos + field.length]
            pos += field.length
            if field.type == "M":
                # Never read the memo of a deleted row: its pointer may point
                # nowhere and would block the whole import.
                try:
                    row[field.name] = (
                        ""
                        if is_deleted
                        else _memo(
                            memo or b"", raw, encoding, memo_format or "", starts
                        )
                    )
                except DbfError as exc:
                    raise DbfError(f"row {index + 1}: {field.name}: {exc}") from exc
            else:
                value = raw.decode(encoding).strip()
                if field.type == "L" and value not in _LOGICAL:
                    # A broken WRGSHOWALL would narrow an extra silently
                    # (Codex PR #149).
                    raise DbfError(
                        f"row {index + 1}: {field.name} {value!r} is no logical value"
                    )
                row[field.name] = value
        rows.append(row)
    return Table(tuple(fields), encoding, tuple(rows), tuple(deleted))


def _memo_starts(
    data: bytes, header_len: int, record_len: int, count: int, fields: list[Field]
) -> list[int]:
    """Sorted start blocks of every memo, deleted rows too: they own their blocks."""
    spans, pos = [], 1
    for field in fields:
        if field.type == "M":
            spans.append((pos, pos + field.length))
        pos += field.length
    starts = set()
    for index in range(count):
        record = header_len + index * record_len
        for a, b in spans:
            pointer = _pointer(data[record + a : record + b])
            if pointer.isdigit() and int(pointer):
                starts.add(int(pointer))
    return sorted(starts)


def _pointer(raw: bytes) -> str:
    # One reading for _memo and _memo_starts: if they disagreed on padding, a
    # pointer _memo follows would not bound the memo before it (#1074 review).
    text = raw.decode("ascii", "replace").strip()
    # An empty pointer filled with NUL bytes, as MS Access writes it, is empty
    # as Harbour reads it (#1079); a NUL next to a digit stays unreadable.
    return "" if not text.replace("\x00", "").strip() else text


def _memo(
    memo: bytes, pointer: bytes, encoding: str, memo_format: str, starts: list[int]
) -> str:
    text = _pointer(pointer)
    if not text or text.strip("0") == "":
        return ""  # empty or 0: no memo
    if not text.isdigit():
        # A broken pointer is no empty memo: or an extra's product groups, for
        # example, would vanish silently (Codex PR #149).
        raise DbfError(f"memo pointer {text!r} unreadable")
    if len(memo) < 32:
        raise DbfError("memo file too short")
    # dBase IV keeps the block size in bytes 20-21; dBase III knows only 512,
    # there the bytes are free and must not be read.
    # Little-endian, checked on the real register files: bytes 20-21 = 00 04
    # (1024), memo length 56 00 00 00 (86). Big-endian would give 4 and 1.4
    # billion (Codex PR #149 proposed big-endian, refuted).
    if memo_format == _MEMO_IV_FORMAT:
        block_size = struct.unpack("<H", memo[20:22])[0] or 512
    else:
        block_size = 512
    start = int(text) * block_size
    if start >= len(memo):
        raise DbfError(f"memo block {text} missing from the .DBT")
    # A memo ends where the next memo starts, never in another record's text
    # (Codex PR #149), in both formats. A next start beyond the file is a cut
    # copy and is reported as one below.
    # shortcut: blocks no record points at (an edited memo's old blocks, rows a
    # PACK removed) and old text in a memo's own last block are not known, so a
    # damaged memo before them still reads that text; upgrade with a real
    # dBase III source (the register writes dBase IV, where the length decides).
    after = bisect.bisect_right(starts, int(text))
    nxt = starts[after] if after < len(starts) else None
    bound = nxt * block_size if nxt is not None else len(memo)
    if bound > len(memo):
        nxt, bound = None, len(memo)
    if memo_format == _MEMO_IV_FORMAT:
        if memo[start : start + 4] != _MEMO_IV:
            raise DbfError(f"memo block {text} has no dBase IV mark, .DBT damaged")
        if start + 8 > len(memo):
            raise DbfError(f"memo block {text} cut off")
        length = struct.unpack("<I", memo[start + 4 : start + 8])[0]
        # Half a memo is no shorter memo: or an extra's product groups, for
        # example, would be missing silently (Codex PR #149).
        if length < 8 or start + length > len(memo):
            raise DbfError(f"memo block {text} cut off")
        if start + length > bound:
            raise DbfError(
                f"memo block {text} runs into the next memo (block {nxt}), .DBT damaged"
            )
        body = memo[start + 8 : start + length]
    else:
        end = memo.find(_MEMO_III_END, start, bound)
        if end == -1 and nxt is not None:
            raise DbfError(
                f"memo block {text} has no end marker before the next memo "
                f"(block {nxt}), .DBT damaged"
            )
        if end == -1:
            raise DbfError(f"memo block {text} has no end, .DBT cut off")
        body = memo[start:end]
    # 0x8D 0x0A is a soft line break of the memo editor, no "ì" (review T-4.11).
    value = body.replace(b"\x8d\x0a", b"\r\n").decode(encoding)
    # "002\x00" matches no product group and no allergen word, so the extra or
    # the carrier check would drop out silently (#1074 review); like the NUL
    # check of PR #169 the file is refused instead.
    bad = next(
        (c for c in value if (c < " " and c not in "\t\r\n") or c == "\x7f"), None
    )
    if bad is not None:
        raise DbfError(f"memo block {text} holds control byte 0x{ord(bad):02x}")
    return value.strip()
