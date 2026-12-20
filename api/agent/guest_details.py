"""Did the guest say this name, this phone number? (CLAUDE.md §2 rule 2)

A model writes the guest's name and number in two places: into `slots`, and
into the arguments of the tools that book under them. On a real model both
were invented to get a draft through ("Max Mustermann", "Gast", a number
nobody had said), and once the caller ID came back with digits missing
(07.10.2026). The name is read back, the number is not: an order can end
under a number that reaches a stranger.

So the core hears both itself, in the guest's own sentences and before the
model is asked, the way `intent.py` hears the wish: plain words, no
understanding of language, no tokens. It keeps no sentence, only the words
and the numbers of the call (`state.note_guest_details`), and takes from a
model only what stands in there:

- a name, when each of its words was said as a whole word in this call, as
  often as the name holds it, or was spelled letter by letter in one sentence
  (docs/05 §2, rung 3), and it holds nothing but those words;
- a number, when it is the caller ID or a phone number the guest gave: the
  last digits of a turn that names them as a number to call
  (`names_a_phone_number`), or that answers the agent's question for one.
  They begin with an area code or a country code and are compared in E.164.
  A date, a time or a number without an area code is no phone number,
  whatever a model makes of its digits, and digits next to other digits that
  may belong to them are none either. A number said in words is read as these
  digits (`_in_digits`), by the reading of `domain/menu/numberwords.py`.

The number is not left to the model at all: the one the guest gave goes into
`slots` by the core's own hand (`state.note_guest_details`), and a tool books
under the number that stands there (`guards._phone_counts`). Which of the
words a guest said is the name stays with the model, and the readback follows
it. Strict on purpose: a name or number that is missed costs the guest one
more question, one that is wrongly taken books under a stranger.

The sentences behind each rule are the cases of
`api/tests/test_agent_guest_details.py`.

ponytail: words are not understanding. Not heard: a number without its area
code or with a country code and no plus ("plus vier neun ..."), a number named
without a word for it before the agent has asked, a number that stands next to
other digits that may belong to it, one with a dash or a slash between blanks
("0721 / 5551234"), an extension of one or two digits behind a hyphen ("0721
5551234-0"), a number in words that runs into a word
that does not close it ("... drei drei zu erreichen") or has a word inside it
("null sieben zwei eins und dann ..." without "Vorwahl", "dreimal fünf"),
letter names when spelling ("Doppel-L", "Ypsilon"), a name written with
another accent than it was said with, and a spelling the agent proposed and
the guest only agreed to ("Maier mit a-i?" - "Ja"). Each ends in a question
for the guest, never in a booking.
ponytail: blanks alone do not tell where a number ends. "0171 2345678 19
Uhr" is read as one number of thirteen digits and stands in `slots` as that;
numbers are said in groups, so a blank cannot end one. In words the same
holds for a number word behind the last digit ("... drei drei zwei bitte"),
and for one behind a pause when the digits before it may still be a number
that goes on ("null drei null eins zwei drei vier fünf sechs sieben, vier").
And a number the guest names for another reason with a word for it ("meine
alte Nummer war
...") is taken for the one to call. Reading the number back would close both
(docs/01_STATUS.md, Open Points). The ear of the voice layer decides how
numbers and letters arrive as text (T-10.5); read them here once it shows
that.

The name of a recognized caller never comes through here. `find_customer`
gives ids only (L12), so a model cannot write it: `draft_order` without a name
runs under the name of the customer the number recognizes, in the domain
(`domain/delivery/address.py`), and neither the read-back nor the booking
sentence says it. A name a model does write has to be one the guest said.
"""

import re
import unicodedata
from collections import Counter
from collections.abc import Mapping
from itertools import pairwise

from api.agent.consent import dictating
from api.core.errors import InvalidInput
from api.domain.customers.phone import (
    FIXED_LENGTH,
    normalize_phone,
    read_bracketed_zero,
)
from api.domain.menu.numberwords import (
    ARTICLES,
    CARD_SUFFIXES,
    MAX_VALUE,
    find_together,
    fold,
    hesitation,
    parse_cardinal,
)

# What the core asks when a turn ended inside a phone number, behind each further
# piece (short, the guest is dictating), where the number may be whole, once more
# behind a yes said before that was heard, and where it is not sure of the digits
# (`state.note_guest_details`, #1104 L4). Draft wording, checked with the texts of
# docs/05 §6.
SAY_NUMBER_GOES_ON = "Wie geht die Telefonnummer weiter?"
SAY_NUMBER_NEXT = "Und weiter?"
SAY_NUMBER_WHOLE = "Ist das die ganze Telefonnummer?"
SAY_NUMBER_DONE = "War das die ganze Telefonnummer?"
SAY_NUMBER_AGAIN = (
    "Das habe ich nicht sicher verstanden. "
    "Wie lautet die ganze Telefonnummer mit Vorwahl?"
)
# Letters only: digits and punctuation belong to no name.
_WORD = re.compile(r"[^\W\d_]+")
# Digits with everything that can stand between digits. A word ends the run.
_DIGIT_RUN = re.compile(r"\+?\d[\d\s\-/().,]*")
# Where one number ends inside such a run and other digits begin: a comma, a
# period before a blank, a dash or a slash next to a blank, a bracket that
# opens behind a blank.
_NUMBER_END = re.compile(r",|\.\s|\s[-/(]|[-/]\s")
# What may stand around a number without being part of it.
_AROUND_A_NUMBER = " \t\r\n\f\v-/().,"
# Marks digits said in words until `_read_together` has read them.
_SAID = "\0"
# "doppel fünf", "Doppel-Null", "doppelt 5".
_DOUBLE = re.compile(r"\bdoppelt?[\s\-]*([^\W\d_]+|\d+)")
# Digits with what may stand between the pieces of a number said in words, and
# the blanks before a word that may claim the last of them. A word that closes
# the number claims none.
_SPOKEN_RUN = re.compile(
    rf"(\d+{_SAID}*(?:[\s,.\-]+\d+{_SAID}*)*)"
    r"(\s*(?!(?:bitte|danke|erreichbar|ist)\b)(?=[^\W\d_]))?"
)
# What a guest says between the area code and the rest, folded, in a sentence
# that says "Vorwahl".
_AFTER_AREA_CODE = re.compile(
    rf"(?<=[\d{_SAID}])[\s,.\-]+"
    r"(?:(?:und|dann|danach|die|ist|nummer|rufnummer|vorwahl)[\s,.\-]+)+(?=\d)"
)
# An area code has this many digits or more, the zero included.
_AREA_CODE_DIGITS = 3
# Digits said in words, fewer than this are an area code and something else
# ("null sieben zwei eins, zweiundvierzig").
_SHORTEST_NUMBER = 8
# With this many digits a number is complete for a pause: what follows the pause
# is something else.
_COMPLETE_NUMBER = 11
# Digits behind +49: no number has more, and one with fewer than the second may
# as likely be the first half of a longer one (`may_go_on`).
_LONGEST_GERMAN = 11
_SHORT_GERMAN = 9
# The same for a number of another country, its code counted (E.164).
_LONGEST_ABROAD = 15
_SHORT_ABROAD = 11
# A last group of this many digits closes a number, a shorter one is followed by
# more as often as not.
_LAST_GROUP = 4
# Germany's country code, however its digits are grouped, before the area code: a
# trunk zero alone behind it waits for that.
_GERMANY = re.compile(r"(?:\+ ?|0 ?0 ?)4 ?9 ?(?:0 ?)?(?=[1-9])")
# "hundert" as a word of its own: "zwei hundert dreißig" is not 2, 100 and 30.
_HUNDREDS = frozenset({"100", "1000"})
# What ends a turn behind the last digit, when the number may go on: nothing, a
# hesitation, or the words that lead to the rest ("0721 und dann", "0721 ist die
# Vorwahl").
_LEADS_ON = frozenset(
    {"und", "dann", "danach", "die", "ist", "nummer", "rufnummer", "vorwahl"}
)
# What may stand between two letters a guest spells.
_BETWEEN_LETTERS = " \t,-."
# Other digits of a turn with this many digits may be the head of the number.
_HEAD_DIGITS = 6
# This many digits behind a hyphen, a slash or a closing bracket, after what
# is a complete number already, are an hour or a count as likely as an
# extension.
_SHORT_TAIL = 2
# Digits too many for a card number, or for a few of them, with whatever stands
# between digits ("030 5551234", "01 71 23 45 678", "+49 171 2345678").
_LONG_DIGITS = re.compile(r"\s*[+(]?(?:\d[\s\-/().,]*){6}")
# A single letter right behind one of these belongs to the word before it.
_APOSTROPHES = ("'", "\N{RIGHT SINGLE QUOTATION MARK}")
# What may stand between two words of a name, and nowhere else in it. The
# apostrophe in either form: a guest named O'Brien is refused on every try
# when the text arrives with the typographic one (Codex PR #244, P2).
_IN_A_NAME = frozenset({" ", "-", ", ", ". ", *_APOSTROPHES})
# A date or a time begins with one or two digits and a separator. No phone
# number does: an area code has three digits or more, the zero included.
_DATE_LIKE = re.compile(r"\d{1,2}[./-]")
# The same date written with blanks: day, month, year. Told from a number in
# three groups by the day and the month being one.
_SPACED_DATE = re.compile(r"(\d{1,2})\s+(\d{1,2})\s+(\d{2}|\d{4})")
# An hour written without its colon. Only one that begins with a zero can be
# taken for the head of a number (`_may_be_a_head`).
_COMPACT_TIME = re.compile(r"(?<!\d)(0\d) ?([0-5]\d)(?=\s*uhr\b)", re.IGNORECASE)
# Words that say the digits of a turn are a number to call, folded. "Nummer"
# only as a word of its own or with what kind of line it is: the number of an
# order, an invoice or a house is none. No word for calling as such: "ich
# rufe an wegen meiner Bestellung 0171 ..." names no number to call.
_PHONE_WORDS = frozenset(
    {
        "nummer",
        "rufnummer",
        "festnetznummer",
        "kontaktnummer",
        "tel",
        "festnetz",
        "vorwahl",
        "durchwahl",
    }
)
_PHONE_STEMS = (
    "telefon",
    "handy",
    "mobil",
    "erreich",
    "rueckruf",
    "zurueckruf",
)
# A "Nummer" with a card number behind it ("Ihre Nummer 23 ist notiert"). Not
# with a phone number behind it ("Ist Ihre Nummer 0171 2345678 noch aktuell?").
_NAMED_CARD_NUMBER = re.compile(
    rf"\bnummer(?!{_LONG_DIGITS.pattern})(?=\s*(?:[a-z]\s*)?\d)", re.IGNORECASE
)
# And what else stands on the card in the agent's sentence: every "Nummer" but
# "Ihre Nummer" and "unter welcher Nummer".
_CARD_NUMBER = re.compile(
    rf"(?<!ihre )(?<!ihrer )(?<!unter welcher )\bnummer\b(?!{_LONG_DIGITS.pattern})"
    rf"|{_NAMED_CARD_NUMBER.pattern}",
    re.IGNORECASE,
)


def _nfc(text: str) -> str:
    """One form for the same letter: an "ü" may arrive as u with a mark of its
    own, which is no letter and would cut the word in two (Codex PR #244,
    P2)."""
    return unicodedata.normalize("NFC", text)


def words_said(sentence: str) -> Counter[str]:
    """The words of a guest sentence, folded, each with how often it stands
    there, and what the guest spelled in it."""
    lowered = _nfc(sentence).lower()
    said = Counter(fold(word) for word in _WORD.findall(lowered))
    spelled, hanging = _spelled(lowered)
    said.subtract(hanging)
    said.update(spelled)
    return +said


def _spelled(sentence: str) -> tuple[set[str], list[str]]:
    """What single letters spell that follow each other: "M E I E R", "M, A,
    I, E, R" or "M wie Martha, A wie Anton", where the word behind "wie" is
    passed over. Any other word ends a row, and so does anything between two
    letters but a blank, a comma, a hyphen or a period. A letter that belongs
    to a card number or hangs on an apostrophe is none of a name: the a of
    "23a" and of "die 23 a, M E I E R", the s of "ich bin's" (Codex PR #244,
    P2 twice, and the reviews between them). One letter alone spells nothing.
    Those letters come back as well: they are no word the guest said, or
    "A Meier" would pass (Codex PR #244, P2). A letter of a row stays a word,
    the row may be initials ("J. R. Müller"), and so does one before a phone
    number ("Frau M 0171 2345678").
    ponytail: a single letter that is a word of its own right before the row
    is joined to it ("Menü B. M E I E R" spells "bmeier"), and a name that
    begins with a to g, spelled right behind digits, loses that letter. Both
    end in a question for the guest."""
    spelled: set[str] = set()
    hanging: list[str] = []
    row: list[str] = []
    after_wie = False
    end = 0
    for match in _WORD.finditer(sentence):
        word, start, stop = match.group(), match.start(), match.end()
        gap = sentence[end:start]
        clean_gap = all(char in _BETWEEN_LETTERS for char in gap)
        end = stop
        if after_wie and clean_gap:
            after_wie = False
            continue
        after_wie = False
        if not clean_gap:
            row = _close(row, spelled)
        # The letter of a card number, at its digits or a blank apart: a
        # suffix the card knows behind them ("23a", "23 a"), any letter that
        # opens a row before them ("S 12"). And the s of "ich bin's". A
        # spelled name next to digits keeps its letters: "für 4 M E I E R",
        # "M E I E R 19 Uhr".
        hangs = (
            (gap.rstrip()[-1:].isdigit() and word in CARD_SUFFIXES)
            or (not row and sentence[stop : stop + 3].lstrip()[:1].isdigit())
            or sentence[start - 1 : start] in _APOSTROPHES
        )
        if word == "wie" and row:
            after_wie = True
        elif len(word) == 1 and not hangs:
            row.append(fold(word))
        else:
            row = _close(row, spelled)
            if len(word) == 1 and not _LONG_DIGITS.match(sentence, stop):
                hanging.append(fold(word))
    _close(row, spelled)
    return spelled, hanging


def _close(row: list[str], spelled: set[str]) -> list[str]:
    if len(row) > 1:
        spelled.add("".join(row))
    return []


def clean_name(name: str) -> str:
    """The name as it is checked and kept: one form for its letters, without
    the blanks around it, which the tools drop as well."""
    return _nfc(name).strip()


def name_said(name: object, words: Mapping[str, int]) -> bool:
    """Every word of the name is one the guest said, as often as the name
    holds it, and the name is nothing but those words with one separator
    between two of them. A digit, a bracket, a row of dashes, a period at the
    end or a word said once and written twice was not said, and the tool
    would store it (Codex PR #244, P2 five times). A period stands only
    behind a word that another follows ("Dr. Müller"). A name without a
    letter is none; a line break or two blanks inside it are no separator."""
    if not isinstance(name, str):
        return False
    written = clean_name(name)
    parts = Counter(fold(word) for word in _WORD.findall(written.lower()))
    if not parts or any(words.get(part, 0) < count for part, count in parts.items()):
        return False
    before, *between, after = _WORD.split(written)
    return before == "" and after == "" and all(gap in _IN_A_NAME for gap in between)


def names_a_phone_number(sentence: str) -> bool:
    """Does the sentence say that its digits are a number to call? By a word
    for it ("meine Nummer ist", "erreichbar unter", "Handy"), or by "unter"
    right before the digits ("bitte unter 0171 2345678").

    Without that, digits that look like a phone number may be anything: in
    "zu meiner alten Bestellung 0171 2345678 habe ich eine Frage" they are
    no number the team should call back (Codex PR #244, P1)."""
    text = _in_digits(sentence)
    words = set(_WORD.findall(text))
    if words & _PHONE_WORDS or any(word.startswith(_PHONE_STEMS) for word in words):
        return True
    runs = list(_DIGIT_RUN.finditer(text))
    if not runs or not runs[-1][0].startswith(("0", "+")):
        return False
    before = text[: runs[-1].start()].rstrip(" \t:(")
    return before.endswith("unter") and not before[-6:-5].isalpha()


def asks_for_a_phone_number(say: str, *, asked_before: bool = False) -> bool:
    """Does the agent's sentence ask for the guest's number? Then the digits
    of the answer need no word for what they are
    (`state.note_guest_details`).

    As `names_a_phone_number`, without the "Nummer" that stands on the card:
    the menu's "Können Sie mir die Nummer sagen?" and every readback name it
    (Codex PR #244, P1). Behind a question for the phone number the bare
    word goes on with it ("Können Sie die Nummer wiederholen?"): only a card
    number ends it.
    shortcut: a sentence that only mentions the line counts ("Das Team ist
    nicht erreichbar"), and a model's first "Nennen Sie mir eine Nummer" does
    not; upgrade when a call log shows either."""
    card = _NAMED_CARD_NUMBER if asked_before else _CARD_NUMBER
    return names_a_phone_number(card.sub("-", " ".join(say.split())))


def numbers_said(sentence: str) -> set[str]:
    """The phone number of what a guest said in one turn, in E.164: the last
    digits in it, when they are a number. At most one. Whether the turn names
    them as a number to call is another question (`names_a_phone_number`).

    Only the last, because digits that are followed by more digits may be a
    number that goes on: "0171 234 äh 5678", "0171 234. 5678" and "0721 555
    und dann 1234" begin with a valid number that has digits missing, and
    "0171 2345678 - 19 Uhr" would be a number nobody said if read as one
    (Codex PR #244, P1 twice, and the review after it). And only when no
    other digits of the turn may be its head (`_may_be_a_head`). A count, a
    date or a dish before the number does no harm: "für 4 am 16.09., meine
    Nummer ist 0171 2345678". A guest whose number stands next to other such
    digits is asked again and says it alone. An hour without its colon is read
    with one: "um 0900 Uhr, meine Nummer ist ..." (Codex PR #244, P2). A number
    said in words is read as these digits (`_in_digits`)."""
    groups = _groups(_in_digits(sentence))
    if not groups or any(_may_be_a_head(group) for group in groups[:-1]):
        return set()
    if _ends_with_other_digits(groups[-1]):
        return set()
    number = e164(groups[-1])
    return {number} if number and not _cut_short(number) else set()


def _groups(text: str) -> list[str]:
    """The digits of a text, cut where one number may end."""
    return [
        piece.strip(_AROUND_A_NUMBER)
        for run in _DIGIT_RUN.findall(_COMPACT_TIME.sub(r"\1:\2", text))
        for piece in _NUMBER_END.split(_without_trunk_zero(run))
        if _has_digit(piece)
    ]


def _behind_the_digits(text: str) -> int | None:
    """Where the last digit of the text ends, if the number may go on there:
    "0721", "0721 äh", "0721 und dann". Not "0721 5551 bitte"."""
    last = max((digit.end() for digit in re.finditer(r"\d", text)), default=None)
    if last is None:
        return None
    behind = _WORD.findall(text[last:])
    leads_on = all(word in _LEADS_ON or hesitation(word) for word in behind)
    return last if leads_on else None


def ends_in_digits(sentence: str) -> bool:
    """Does nothing stand behind the last digit that closes the number?"""
    return _behind_the_digits(_digits_written(sentence)) is not None


def last_digits(sentence: str) -> str:
    """The last digits of a turn, in the groups they were said in."""
    runs = _DIGIT_RUN.findall(_digits_written(sentence))
    return national(_grouped(runs[-1])) if runs else ""


def first_digits(sentence: str) -> str:
    """The first piece of a phone number, in the groups it was said in: the
    digits a turn ends with, when they begin like one and no other digits of
    the turn may belong to them. Also a whole number `numbers_said` does not take, when
    it was said digit by digit ("0, 7, 2, 1, ..."). Empty for any other turn."""
    text = _digits_written(sentence)
    runs = list(_DIGIT_RUN.finditer(text[: _behind_the_digits(text) or 0]))
    if not runs or _in_doubt(sentence, text[runs[-1].start() :]):
        return ""
    run, before = runs[-1][0], text[: runs[-1].start()]
    said, sizes = national(_grouped(run)), [_digits(group) for group in _groups(run)]
    if (
        any(map(_may_be_a_head, _groups(before)))
        or not said.startswith(("0", "+"))
        or (_digits(said) < _AREA_CODE_DIGITS and not said.startswith("+"))
        or _DATE_LIKE.match(run)
        or _is_date(said)
        or _ends_with_other_digits(run.strip(_AROUND_A_NUMBER))
        or too_long(said)
        # A comma ends a number unless every digit has one: "0721, 5551234" is
        # two, "0,75" a drink.
        or (
            len(sizes) > 1 < max(sizes)
            and (sizes[0] < _AREA_CODE_DIGITS or whole_number(said))
        )
    ):
        return ""
    return said


def dictated(sentence: str) -> tuple[str, str] | None:
    """A turn that says nothing but digits of a number: the digits in their
    groups, and what the words around them say (`consent.dictating`): "yes",
    "no" or nothing, or "doubt" when the digits cannot be put in a row. The digits are
    empty for a turn of such words alone. None for a turn that says anything else
    ("für 4", "19:30"), also the nonsense the ear makes of a group."""
    text = _digits_written(sentence)
    said = dictating(_WORD.findall(text), _digits(text))
    # The voice goes up behind a group ("555?").
    if said is None or _WORD.sub("", text).strip(f"0123456789+?!{_AROUND_A_NUMBER}"):
        return None
    return _grouped(text), "doubt" if _in_doubt(sentence, text) else said


def _in_doubt(sentence: str, digits: str) -> bool:
    """Digits that may not belong in a row: a word between them ("drei und
    zwanzig", "5551 äh 5552"), one digit alone behind a longer group ("5551234,
    4"), a group said twice ("555. 555."), or a "hundert" that belongs to the word
    before it."""
    groups = [_only_digits(group) for group in _groups(digits)]
    words = _WORD.findall(fold(_nfc(sentence)))
    return (
        re.search(r"\d\W*[^\W\d_]\D*\d", digits) is not None
        or (len(groups) > 1 and len(groups[-1]) == 1 < len(groups[-2]))
        or any(one == other and len(one) > 1 for one, other in pairwise(groups))
        or any(_said_digits(word) in _HUNDREDS for word in words)
    )


def said_again(begun: str, piece: str, *, corrected: bool) -> bool:
    """May the piece be the digits that were said last, said again? Then only the
    guest knows: "0721 55", then "55 12 34"; a last group of one digit is one the
    ear cut ("0721 5", then "5551234"); and a group with one other digit may put
    the last one right ("0721 5551", then "5552"), with a "Nein" also a pair."""
    digits, more = _only_digits(begun), _only_digits(piece)
    if len(digits) <= _AREA_CODE_DIGITS:
        return False  # "030", then "30 12 34 56"
    if any(digits.endswith(more[:size]) for size in range(2, len(more) + 1)):
        return True
    *groups, last = begun.split()
    if not groups:
        return False
    if len(last) == 1:
        alone = len(groups[-1]) > 1 and (len(more) > 1 or len(groups) > 1)
        return (alone and more.startswith(last)) or (corrected and len(more) == 1)
    others = sum(one != other for one, other in zip(last, more, strict=False))
    shortest = 2 if corrected else _AREA_CODE_DIGITS
    return len(last) == len(more) >= shortest and others == 1


def said_anew(begun: str, piece: str) -> bool:
    """Is the piece the number from its start, not the rest of it? It begins
    with the zero of an area code or the plus. One or two digits are a pair of the
    number ("05"), and right behind a country code the zero is the trunk digit
    ("0033", then "06 12 34 56 78")."""
    said, digits = _only_digits(begun), _only_digits(piece)
    only_the_code = said.startswith(("00", "+")) and len(said.lstrip("0+")) <= 3
    start = ("00", "+") if only_the_code else ("0", "+")
    return digits.startswith(start) and len(digits) >= _AREA_CODE_DIGITS


def national(said: str) -> str:
    """The digits said with Germany's country code as they are said without."""
    found = _GERMANY.match(said)
    return f"0{said[found.end() :]}" if found else said


def whole_number(said: str) -> str:
    """The E.164 number of the digits a guest said, empty while digits are
    missing."""
    number = e164(_only_digits(said))
    return "" if not number or _cut_short(number) else number


def may_go_on(number: str, last: int = 0) -> bool:
    """May more digits follow the E.164 number? `last`: how many the last group of
    a joined number has, 0 for a number said in one go. No digit count says for sure
    where a number ends, so the count decides only where hardly a number is
    longer: eleven digits behind +49, ten when they end with a long group, and never
    abroad but for a country of one length. A number said in one go counts
    as before unless it is so short that it is as likely the "07221 555" of a number
    that goes on.
    shortcut: a number said in one go and cut behind nine digits ("030 5551234"
    of "... 56"), or ten of a mobile one, passes for whole; reading the number
    back would close it (docs/24)."""
    digits = len(number) - 3
    if not number.startswith("+49"):
        fixed = any(number[1 : 1 + size] in FIXED_LENGTH for size in (1, 2, 3))
        return not fixed and (bool(last) or len(number) - 1 < _SHORT_ABROAD)
    if digits >= _LONGEST_GERMAN:
        return False
    if _GERMAN_MOBILE.match(number):
        # All numbers with 015 have eleven digits (libphonenumber 9.0.43).
        return bool(last) or number.startswith("+4915")
    if last:
        return digits < _LONGEST_GERMAN - 1 or last < _LAST_GROUP
    return digits < _SHORT_GERMAN


def too_long(said: str) -> bool:
    """Has what was said (`national`) more digits than a phone number?"""
    digits = _only_digits(said)
    if digits.startswith(("00", "+")):
        return len(digits.lstrip("+").removeprefix("00")) > _LONGEST_ABROAD
    return len(digits) > _LONGEST_GERMAN + 1


def counts_said(sentence: str) -> set[int]:
    """The party sizes a guest sentence may name (#1183): each number that
    stands alone as one word ("vier", "12", "vierundzwanzig"), and "zu viert"
    and its siblings (`find_together`). Numbers in a row are the digits of a
    phone number, a date or a price and name no count ("null eins sieben
    eins", "0171 2345678"), whether the core took them as a number or not,
    also with a pause between them ("null eins sieben eins äh zwei"); a bare
    article is none ("ein Tisch").
    shortcut: a count said in two words ("zwei und zwanzig") is none; the
    model asks again."""
    text = fold(_nfc(sentence))
    words = [word.strip(_AROUND_A_NUMBER + ":;!?") for word in text.split()]
    # A separator alone ("030 / 5551234") stands inside the row, as a pause.
    said = [_number_of(word) for word in words if word and not _pause(word)]
    alone = {
        number
        for at, number in enumerate(said)
        if number is not None
        and (at == 0 or said[at - 1] is None)
        and (at + 1 == len(said) or said[at + 1] is None)
    }
    return {number for number in alone if 0 < number <= MAX_VALUE} | find_together(text)


def _pause(word: str) -> bool:
    """A word that stands between the pieces of one dictated number."""
    return hesitation(word) or word in ("und", "dann")


def _number_of(word: str) -> int | None:
    """The number one folded word says, digits or a number word."""
    if word.isascii() and word.isdigit():
        return int(word)
    return None if word in ARTICLES else parse_cardinal(word)


# German mobile numbers (015, 016, 017) have ten or eleven digits behind +49.
_GERMAN_MOBILE = re.compile(r"\+491[5-7]")


def _cut_short(number: str) -> bool:
    """Is the German `number` shorter than any number of its kind? A guest who
    pauses inside the number ("0171 234", pause) is heard up to the pause, and
    a callback to those digits reaches nobody (G0 review #1130, finding 11).
    The same floor as digits said in words (`_SHORTEST_NUMBER`, the zero
    included), ten digits for a mobile."""
    if not number.startswith("+49"):
        return False
    national = len(number) - 3
    shortest = 10 if _GERMAN_MOBILE.match(number) else _SHORTEST_NUMBER - 1
    return national < shortest


def _in_digits(sentence: str) -> str:
    """The sentence folded, with what it says in number words in digits, for
    the rules of `numbers_said`: an ear that writes "vier" or "4" does not change
    what the guest said. So digits and number words are one row of digits, a
    word that is no number ends it as it ends digits, and a bare article is no
    digit ("eine Cola"). Each word stands for itself: "vierzig sieben" is 40 and
    7 in a phone number, not the 47 of a dish.

    The pauses of a number said in words are `_read_together`. Naming the area
    code says that the number goes on behind it, so what is said between the
    two is a pause and the digits count as said in words."""
    text = _marked(sentence)
    if "vorwahl" in text:
        text = _AFTER_AREA_CODE.sub(", ", text).replace(",", f"{_SAID},")
    return _SPOKEN_RUN.sub(_read_together, text)


def _digits_written(sentence: str) -> str:
    """As `_in_digits`, with every pause left as it stands."""
    return _marked(sentence).replace(_SAID, "")


def _marked(sentence: str) -> str:
    text = _DOUBLE.sub(_doubled, fold(_nfc(sentence)))
    return _WORD.sub(_marked_digits, text).replace(f"{_SAID}-", f"{_SAID} ")


def _said_digits(word: str) -> str:
    """The digits a folded word says: "null" 0, "zweiundsiebzig" 72."""
    value = None if word in ARTICLES else parse_cardinal(word)
    return "" if value is None else str(value)


def _marked_digits(word: re.Match[str]) -> str:
    digits = _said_digits(word[0])
    return f"{digits}{_SAID}" if digits else word[0]


def _doubled(double: re.Match[str]) -> str:
    """ "doppel fünf" is fünf twice. Of anything but one digit it says nothing."""
    said = double[1]
    digits = said if said.isdigit() else _said_digits(said)
    return f"{said} {said}" if len(digits) == 1 else double[0]


def _read_together(run: re.Match[str]) -> str:
    """A pause the ear writes between the pieces of a number said in words
    goes, from the first piece that begins like an area code on: "Null sieben
    zwei eins, fünf fünf fünf, vier vier drei drei." Digits alone stay as they
    stand, a comma ends those (`numbers_said`).

    Behind a pause may stand something else ("..., neunzehn"), so nothing joins
    a number that is complete. A word right behind digits said in words may
    claim the last of them ("neunzehn Uhr", "zwei Cola"), and such digits too
    short for a number hold something else as well. Then the last digit stays
    apart, and what stands before it reads as digits followed by more digits:
    no number."""
    if _SAID not in run[1]:
        return run[0]
    groups: list[str] = []
    for piece in _NUMBER_END.split(run[1]):
        if groups and _goes_on(groups[-1]):
            groups[-1] += piece
        else:
            groups.append(piece.strip(_AROUND_A_NUMBER))
    last = groups[-1].rstrip(_SAID)
    if _SAID in groups[-1] and (run[2] is not None or _digits(last) < _SHORTEST_NUMBER):
        groups[-1:] = [last[:-1], last[-1:]]
    return ", ".join(filter(None, groups)).replace(_SAID, "") + (run[2] or "")


def _goes_on(group: str) -> bool:
    """Digits that begin like an area code and are no complete number yet. A
    date does not: joined to what follows it would pass as a number. The date
    is read without the marks of digits said in words (Codex PR #481, P1)."""
    return (
        group.startswith("0")
        and _digits(group) >= _AREA_CODE_DIGITS
        and not _is_complete(group)
        and not _is_date(group.replace(_SAID, ""))
    )


def _is_complete(group: str) -> bool:
    """Enough digits that what follows a pause is something else. Of a country
    whose numbers all have one length (`FIXED_LENGTH`) a number said with "00" and
    its code is complete at that length, without the code and the trunk zero:
    "0033 06 12 34 56 78" is the nine digits of the French guest (#804). Any other
    count is the German one, with the code and the zero in it: a number of a
    country not listed, said in pairs, is cut early and refused, and a short one
    never takes the digits that follow it. Of a listed country it does: five
    pairs after "0033" are a French number, which is exactly how a full one is
    said, so a number one pair short with a stray pair behind it reads the same
    and is told apart by nothing (#849). One really short ends at its last group
    and `e164` refuses it by its length (`wrong_length`)."""
    digits = "".join(char for char in group if char.isdigit())
    if digits.startswith("00"):
        said = digits[2:]
        for size in (1, 2, 3):
            if length := FIXED_LENGTH.get(said[:size]):
                return len(said[size:].removeprefix("0")) >= length
    return len(digits) >= _COMPLETE_NUMBER


def _digits(text: str) -> int:
    return sum(char.isdigit() for char in text)


def _only_digits(group: str) -> str:
    return re.sub(r"[^0-9+]", "", group)


def _grouped(text: str) -> str:
    """The digits of a text with one blank between the groups they stand in.
    "5.551.234" is one, as the ear writes 5551234."""
    groups = re.findall(r"\+?[0-9]+(?:\.[0-9]+)*", text)
    return " ".join(group.replace(".", "") for group in groups)


def last_group(said: str) -> int:
    """How many digits the last group of `_grouped` digits has. Digits said one by
    one are one group ("1 2 3 4")."""
    *_, last = re.findall(r"[0-9]{2,}|[0-9](?: [0-9](?![0-9]))*", said)
    return _digits(last)


def _without_trunk_zero(run: str) -> str:
    """ "+43 (0)664 1234567" is one number. Read at the bracket as two, its
    tail became a German one. As `normalize_phone` reads the "(0)"."""
    return read_bracketed_zero(run)


def _may_be_a_head(group: str) -> bool:
    """Other digits of the turn that may be the first part of the number: they
    begin like one, or are too many for a count, a time or a dish. Then the
    last digits may be only its tail: "0171 20, 034567", "0043, 0664 1234567"
    and "0171 20 äh 034567" end with a valid German number nobody said
    (review of 31a3a81). A date is no head, with its separators or with
    blanks and a full year ("am 01 10 2026, meine Nummer ist ..."; Codex
    PR #244, P2), and neither is an hour: "um 09:30 Uhr, 0171 2345678".
    Digits in pairs with blanks are one, they may be a number said that way
    ("02 11 55, 01 23 45"; review of 8835fa3).
    ponytail: a head is told by how it begins. Two to five digits that begin
    with 1 to 9 are none ("49 171, 0345678"), nor is a head in an earlier
    turn; both leave a tail that begins with 0 standing as a number."""
    text = group.lstrip("( ")
    if _DATE_LIKE.match(text) or _is_date(text, full_year=True):
        return False
    digits = _digits(text)
    if digits >= _HEAD_DIGITS or text.startswith("+"):
        return True
    return digits >= _AREA_CODE_DIGITS and text.startswith("0")


def _ends_with_other_digits(group: str) -> bool:
    """ "0171 2345678-19 Uhr passt": behind a hyphen, a slash or a closing
    bracket stand one or two digits, and what stands before them is a
    complete number already. An extension or an hour, the text does not say
    which (Codex PR #244, P1). "0171/234-5678" and "(0171) 2345678" are no
    such case: there the digits behind the mark are the number itself."""
    cut = max(group.rfind(mark) for mark in "-/)")
    if cut < 0:
        return False
    tail = group[cut + 1 :].strip()
    return (
        tail.isdigit()
        and len(tail) <= _SHORT_TAIL
        and bool(e164(group[:cut], exact_length=False))
    )


def _is_date(text: str, *, full_year: bool = False) -> bool:
    """ "01 10 2026": day, month and year with blanks between them (Codex
    PR #244, P1). "07 21 5551" is none, there is no month 21. `full_year`
    asks for a year of this or the last century: "02 11 55" may be the half
    of a number said in pairs."""
    date = _SPACED_DATE.fullmatch(text)
    if not date or not (1 <= int(date[1]) <= 31 and 1 <= int(date[2]) <= 12):
        return False
    return not full_year or (date[3].startswith(("19", "20")) and len(date[3]) == 4)


def _has_digit(text: str) -> bool:
    return any(char.isdigit() for char in text)


def number_known(number: object, caller: str | None, numbers: set[str]) -> bool:
    """`caller` is the caller ID in E.164, `numbers` what the guest said. A
    model may write the number in another spelling, never with other digits."""
    written = e164(number)
    return bool(written) and (written == caller or written in numbers)


def e164(written: object, *, exact_length: bool = True) -> str:
    """The phone number in E.164, the one form the same number has. Empty for
    what is no phone number as it is said: only digits that begin with the
    zero of an area code or the plus of a country code are one. A date, a
    time, a number of guests or a year are digits too, and `normalize_phone`
    would make "16.09.2026" the number +16092026 (Codex PR #244, P1). A number
    without an area code is none either: it would be stored as an
    international one. Nor is one that is too short or too long: kept by its
    digits, "um 0 Uhr" would be a number a model could put in the place of
    the caller ID. A number of a country with one length is refused at another
    count of digits (`wrong_length`), except as the head of a number that an hour
    follows (`_ends_with_other_digits`, `exact_length=False`)."""
    if not isinstance(written, str):
        return ""
    # "(0721) 5551234" begins with the area code as well.
    text = written.strip().lstrip("( ")
    if not text.startswith(("0", "+")) or _DATE_LIKE.match(text) or _is_date(text):
        return ""
    try:
        return normalize_phone(written, exact_length=exact_length)
    except InvalidInput:
        return ""
