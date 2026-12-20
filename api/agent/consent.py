"""Is this sentence an explicit yes, and was the draft read out? (CLAUDE.md §2 rule 3)

One detector for two users: `guards.py` lets a `confirm` through only on a yes
to a draft that was read out, and `evals/recorder.py` counts a `confirm`
without that as a hard violation. Both must agree, or the eval would report
what the core already stops, or miss what it lets through. The stand-in model
in `sim/` keeps its own detection, so it is still checked by a rule that is
not its own.

The rule: a yes is a sentence that is nothing but the assent. It holds an
assent word, and every other word carries no order ("bitte", "danke", "so").
"Ja, und noch eine Cola", "Okay, die 23" and "Ich hätte gerne noch eine Suppe"
hold a yes word and are the start of a change. One closed rule instead of a
growing list of what must not follow a yes (as for card numbers, docs/04).

A question is no yes either: "Stimmt das so?" asks whether the read-back is
right, it does not say so (#251). Speech recognition often drops the question
mark, so the word order counts as well: the verb before its subject ("Ist das
richtig", "Passt das", "Ist alles richtig") is how a German yes-no question begins,
while the statement puts them the other way round ("Das ist richtig", "Das
passt").

Read out (`read_out`) means: the sentence that ended a turn held the words of
the draft, then the question that asks for the yes ("Passt das so?", "Ist das
so richtig?"), and nothing that could change either. An order's read-back
states its time before that question ("Es dauert so ungefähr 30 Minuten.
Passt das so?", #678, #1120 (d)): "Okay" or "Alles klar" to it is the yes
too (`answers_the_read_back`). Another question behind
the read-back would be what the guest's yes answers.

Strict on purpose: a yes that is missed costs the guest one more question, a
yes that is wrongly heard books a table or an order nobody agreed to.
ponytail: the word lists are hand-made. An unusual yes ("von mir aus") is
missed; add the word when the call log shows it, never a pattern that lets
free text through.
"""

import re
import unicodedata
from collections.abc import Callable
from itertools import pairwise
from typing import Literal

from api.domain.calls.consent import Answer
from api.domain.menu.numberwords import fold, hesitation
from api.domain.ordering.readback import states_the_time

_YES = frozenset(
    {
        "ja",
        "jawohl",
        "jo",
        # Maxi, #1120 (d): "jup" confirms, so do its spellings.
        "jup",
        "jupp",
        "jep",
        "jap",
        "japp",
        "genau",
        "richtig",
        "passt",
        "stimmt",
        # "Ja, hat alles gestimmt" to "Hat alles gestimmt?" (#1120 (d)).
        "gestimmt",
        "korrekt",
        "okay",
        "ok",
        "einverstanden",
        "bestaetigt",
        "bestätigt",
    }
)
# Words that may stand next to the assent. "gern" and "gerne" are here and not
# above: alone they are how an order begins ("Ich hätte gerne ..."), next to a
# yes they are politeness (Codex PR #222, P1).
_FILLER = frozenset(
    {
        "gern",
        "gerne",
        "bitte",
        "danke",
        "dankeschön",
        "dankeschoen",
        "schön",
        "schoen",
        "vielen",
        "dank",
        "so",
        "das",
        "alles",
        "ist",
        "hat",
        "es",
        "gut",
        "super",
        "prima",
        "perfekt",
        "wunderbar",
        "klar",
        "in",
        "ordnung",
        "doch",
        "natürlich",
        "natuerlich",
        "sicher",
    }
)
# "nicht" and "kein" are never filler: they turn a yes around ("stimmt nicht",
# "Ja, kein Reis"). These two phrases are the exception and stay a yes
# (review PR #142).
_HARMLESS = ("kein problem", "nicht schlecht")
# A guest who takes the agent for a person ("Ja, junge Frau") still answers
# the question: the form of address is cut like `_HARMLESS`, before any reader
# looks at the words (#648). The same five forms as
# `escalation._ADDRESSED_AS_A_PERSON`, which has the truthful sentence said;
# a test keeps the two lists equal. Whole phrases only: "Frau Müller" stays.
_ADDRESS = re.compile(
    r"\b(?:junge frau|junger mann|fr(?:ä|ae)ulein|gute frau|guter mann)\b"
)
# "das" right before "Fräulein" is its article: the form names a third person,
# and cut it left "Ja, das", a yes, "das" being filler (#862). Before the other
# forms "das" can only be the pronoun of the yes ("Ja genau das, guter Mann"
# with its comma lost), and any other article is no filler: such a sentence is
# no yes whether the form is cut or not.
_DAS_BEFORE = re.compile(r"\bdas\s+$")


def _lowered(text: str) -> str:
    """Lowercase, with the forms of address cut out (a decomposed "ä" or a
    no-break space in "junge Frau" is folded first, as in `escalation`)."""
    lowered = unicodedata.normalize("NFKC", text).lower()
    return _ADDRESS.sub(
        lambda m: (
            m[0]
            if m[0].startswith("fr") and _DAS_BEFORE.search(lowered, 0, m.start())
            else " "
        ),
        lowered,
    )


_WORD = re.compile(r"[a-zäöüß]+")
# Verb first, subject second: a question, with or without its mark. Only the
# verbs and subjects that are assent or filler words themselves, any other word
# makes the sentence no yes anyway.
#
# "alles" counts as the subject of a question after "ist" only ("Ist alles
# richtig"). "Passt alles" and "Stimmt alles" are how guests say yes, with the
# "es" in front left out: "Ja, passt alles." closes a real order in the eval
# targets (abholung_0064).
_VERB_SUBJECT = frozenset(
    {
        (verb, subject)
        for verb in ("ist", "stimmt", "passt", "hat")
        for subject in ("das", "es")
    }
    | {("ist", "alles")}
)
# Words that stand outside the clause that follows them: an assent or a thanks
# said first ("Ja, ist das richtig"). Any other word in front of the verb fills
# the first place of a statement: "Das ist es", "Es ist alles richtig",
# "Natürlich ist das richtig", "Genau so ist das richtig".
_OUTSIDE_THE_CLAUSE = frozenset(
    {"danke", "dankeschön", "dankeschoen", "vielen", "dank", "bitte"}
)
# A word as it is spoken, digits included: what a read-back is compared by.
_SPOKEN = re.compile(r"\w+")
# "Alles richtig", "Alles korrekt so", "Alles okay": a question or an answer.
_ELLIPTIC = re.compile(r"\balles (?:so )?(?:richtig|korrekt|okay|ok)\b")
# Assent words that are no adjective a question could end on.
_PLAIN_YES = frozenset(
    {"ja", "jawohl", "jo", "jup", "jupp", "jep", "jap", "japp"}
    | {"genau", "passt", "stimmt", "einverstanden"}
    | {"bestaetigt", "bestätigt"}
)
# Where one sentence ends and the next begins, as far as the text shows it.
_SENTENCE_END = re.compile(r"[.!;]")
# What a model may put in front of a read-back without saying anything about
# it. Whole phrases, hand-made and closed like the lists above: single words
# of them are no lead-in, "Noch ein Tisch ..." is another table.
_LEAD_INS = frozenset(
    {
        ("ich", "wiederhole"),
        ("zur", "kontrolle"),
        ("zur", "sicherheit"),
        ("zusammengefasst",),
        ("also",),
    }
)


def asks(lowered: str) -> bool:
    """The word order of a question, sentence by sentence and on the words
    alone: punctuation inside a sentence is not spoken, and speech recognition
    sets a comma where it likes ("Stimmt, das so"). The end of a sentence does
    count: in "Stimmt. Das passt." the second is a statement of its own."""
    sentences = [
        " ".join(_WORD.findall(sentence)) for sentence in _SENTENCE_END.split(lowered)
    ]
    if any(_verb_first(sentence.split()) for sentence in sentences):
        return True
    # Two short forms leave out what would tell them apart. "Alles richtig" has
    # no verb: the question "Ist alles richtig?" as much as the answer. "Ist so
    # richtig" has no subject: "Ist das so richtig?" as much as "Das ist so
    # richtig". Text has no voice that rises or falls, so either counts as a
    # yes only next to a word that cannot ask ("Ja, ist okay").
    words = {word for sentence in sentences for word in sentence.split()}
    return not words & _PLAIN_YES and any(
        _ELLIPTIC.search(sentence) or _opens_with_ist(sentence.split())
        for sentence in sentences
    )


def _opens_with_ist(words: list[str]) -> bool:
    """ "Ist ..." or "Hat ..." as the first word of its clause, an assent or a
    thanks in front not counted: the verb without a subject before it. "Hat
    alles gestimmt" asks as much as it answers (Codex review of #1196)."""
    at = 0
    while at < len(words) and (words[at] in _YES or words[at] in _OUTSIDE_THE_CLAUSE):
        at += 1
    return at < len(words) and words[at] in ("ist", "hat")


def _verb_first(words: list[str]) -> bool:
    """Does the verb open its clause, with the subject right behind it? Only
    then it is the order of a question. With anything else in the first place
    the verb comes second, as in every German statement."""
    return any(
        pair in _VERB_SUBJECT
        and all(word in _YES or word in _OUTSIDE_THE_CLAUSE for word in words[:at])
        for at, pair in enumerate(pairwise(words))
    )


def _neutral_start(words: list[str]) -> bool:
    """What may stand in front of a read-back: nothing, polite words, and after
    them at most one whole lead-in phrase."""
    at = 0
    while at < len(words) and _polite([words[at]]):
        at += 1
    return at == len(words) or tuple(words[at:]) in _LEAD_INS


def _polite(words: list[str]) -> bool:
    """Nothing but assent and filler words: they add nothing to what is said."""
    return all(word in _YES or word in _FILLER for word in words)


def is_yes(text: str) -> bool:
    """An assent word, and nothing else but filler. A digit is never part of a
    yes: "Ja, 2" changes a quantity. A question is none: it asks."""
    words = _plain_words(text)
    return any(word in _YES for word in words) and all(
        word in _YES or word in _FILLER for word in words
    )


def _plain_words(text: str, asking: Callable[[str], bool] = asks) -> list[str]:
    """The words of an answer that neither asks (`asking`) nor names a number,
    harmless phrases cut; none for any other."""
    lowered = _lowered(text)
    if any(char.isdigit() for char in lowered):
        return []
    if "?" in lowered or asking(lowered):
        return []
    for phrase in _HARMLESS:
        lowered = lowered.replace(phrase, " ")
    return _WORD.findall(lowered)


# What callers say to the time an order's read-back closes with (Maxi, #678,
# 23.11.2026): "Alles klar", "Gut", "In Ordnung". Filler words of `is_yes`,
# never an assent on their own: they acknowledge a statement and answer no
# question, so they count only there (`answers_the_read_back`).
_ACKNOWLEDGING = frozenset(
    {"gut", "klar", "ordnung", "super", "prima", "perfekt", "wunderbar"}
)
# A statement invites a reply that ends the call or opens with a sound:
# "Alles klar, tschüss", "Okay, bis gleich", "Oh, okay", "Na gut". Refused, the
# guest hangs up on a draft nobody sees (review of #678). Never an answer
# alone: "Tschüss" or "Bis gleich" acknowledges nothing.
_SOUNDS = frozenset({"oh", "ah", "aha", "ach", "na"})
_CLOSING = frozenset(
    {"tschüss", "tschüs", "tschuess", "tschues", "tschau", "ciao", "bye"}
    | {"servus", "ade", "bis", "gleich", "später", "spaeter", "dann", "nachher"}
    | {"auf", "wiederhören", "wiederhoeren", "wiedersehen"}
    | _SOUNDS
)


def answers_the_read_back(
    text: str, readback: str | None, *, table: bool = False
) -> bool:
    """Is `text` the guest's yes to `readback`? A yes (`is_yes`) always; an
    acknowledgement ("Alles klar", "Gut") only to an order's read-back that
    states its time, also with the question behind it (#1120 (d)), or to one
    that closes with a statement. Never to a table's (`table`): its read-back
    ends with the guest's note, which may sound like a time (deep review of
    #1120). Whether the read-back was what the guest heard last is the
    guard's to check."""
    if is_yes(text):
        return True
    if readback is None:
        return False
    if readback.rstrip().endswith("?") and (table or not states_the_time(readback)):
        return False
    return acknowledges(text)


def read_back_parts(readback: str | None) -> tuple[str, ...]:
    """The read-back as the core wrote it, and without its closing question:
    a model may close it with another question `read_out` accepts ("Hat alles
    gestimmt?"), and the core's words must still be found in what it said
    (deep review of #1120)."""
    if not readback:
        return ()
    body = _without_closing_question(readback)
    return (readback, body) if body != readback.rstrip() else (readback,)


def acknowledges(text: str) -> bool:
    """An acknowledgement of a statement: an assent or acknowledging word, the
    rest filler and closing words. Nothing was asked, so "Ist gut" is an answer
    here; a question mark, a verb before its subject ("Ist das gut", "Oh, ist
    das richtig") or a bare "Alles richtig" asks."""
    words = _plain_words(text, asking=_asks_after_sounds)
    # A hedge is no yes (G0 review #1130, finding 7): the "ja" right after a
    # sound doubts ("Na ja", "Ach ja", "Oh ja"). Words that end in a sound, a
    # hedged "ja", a "bis" or "auf", or a "dann" behind no goodbye ("Gut,
    # dann", not "Tschüss dann") were cut off before the rest.
    hedged = {i + 1 for i, word in enumerate(words[:-1]) if word in _SOUNDS}
    if words and (
        words[-1] in _SOUNDS | {"bis", "auf"}
        or (words[-1] == "ja" and len(words) - 1 in hedged)
        or (words[-1] == "dann" and not set(words[-2:-1]) & (_CLOSING - _SOUNDS))
    ):
        return False
    return any(
        (word in _ACKNOWLEDGING or word in _YES) and not (word == "ja" and i in hedged)
        for i, word in enumerate(words)
    ) and all(word in _YES or word in _FILLER or word in _CLOSING for word in words)


def _asks_after_sounds(lowered: str) -> bool:
    """`asks` without the "Ist ..." form, read past the sounds and goodbyes in
    front: "Oh, ist das richtig" and "Na, stimmt das" ask as plainly as
    without them (Codex, PR #954)."""
    sentences = [
        [word for word in _WORD.findall(sentence) if word not in _CLOSING]
        for sentence in _SENTENCE_END.split(lowered)
    ]
    if any(_verb_first(words) for words in sentences):
        return True
    words = {word for sentence in sentences for word in sentence}
    return not words & _PLAIN_YES and any(
        _ELLIPTIC.search(" ".join(sentence)) for sentence in sentences
    )


def _without_closing_question(readback: str) -> str:
    """The read-back without the question that closes it ("Passt das so?").
    Cut with string functions and not a pattern: the sentence holds the guest's
    name and note."""
    text = readback.rstrip()
    cut = max(text.rfind(". "), text.rfind("! "))
    return text[:cut] if text.endswith("?") and cut != -1 else text


# The questions that ask for the yes to what was just read out, word for word.
# Closed on purpose: the same words in another order or with one more ask
# something else ("Ist es richtig sicher?" asks about safety, and "richtig"
# means "really" there). The question a read-back brings itself always counts.
_CONFIRMATION_QUESTIONS = frozenset(
    {
        ("passt", "das", "so"),
        ("passt", "das"),
        ("passt", "es", "so"),
        ("stimmt", "das", "so"),
        ("stimmt", "das"),
        ("ist", "das", "so", "richtig"),
        ("ist", "das", "richtig"),
        ("ist", "das", "so", "korrekt"),
        ("ist", "das", "korrekt"),
        # Maxi, #1120 (d).
        ("hat", "alles", "gestimmt"),
    }
)


def _asks_to_confirm(words: list[str], own: list[str]) -> bool:
    """Is this the question the guest's yes answers: the read-back's own, or
    one of `_CONFIRMATION_QUESTIONS`."""
    return bool(words) and (words == own or tuple(words) in _CONFIRMATION_QUESTIONS)


def read_out(say: str, readback: str) -> bool:
    """Did this sentence read the draft to the guest and ask for a yes to it?

    Three parts, on the words alone (case and punctuation are not spoken):

    - The words of the draft, in order and without a gap: a read-back that
      leaves the name out or says another number is not this draft.
    - Behind them the question that asks for the yes, the draft's own or one
      of a few fixed forms (`_asks_to_confirm`), and nothing else. A
      read-back that closes with a statement, an order's time (#678), may
      also end the sentence. Without it the
      guest's "Ja" answers whatever was said last: "Das ist falsch: <draft>."
      asks nothing, and "<draft>. Möchten Sie noch einen Hochstuhl?" asks
      about the high chair. A read-back that is a question as a whole needs
      no second one.
    - In front of them nothing, or words that say nothing about the draft:
      polite ones ("Gerne, ...") and one whole phrase of `_LEAD_INS` ("Ich
      wiederhole: ..."). Any other word may change what follows ("Einmal
      statt zweimal ...", "Das ist falsch: ..."), and punctuation is no proof
      that it does not.
    """
    body = _without_closing_question(readback)
    draft = _SPOKEN.findall(body.lower())
    own_question = _SPOKEN.findall(readback.rstrip()[len(body) :].lower())
    said = _SPOKEN.findall(say.lower())
    size = len(draft)
    if not size:
        return False
    asks_itself = body.rstrip().endswith("?")
    for at in range(len(said) - size + 1):
        if said[at : at + size] != draft:
            continue
        after = said[at + size :]
        # A read-back that closes without a question, the time of an order
        # (#678), or that is one question as a whole, needs nothing behind it.
        closes_itself = asks_itself or not readback.rstrip().endswith("?")
        if not (_asks_to_confirm(after, own_question) or (closes_itself and not after)):
            continue
        if _neutral_start(said[:at]):
            return True
    return False


# Words a yes to a consent question may carry besides the assent and the
# filler of `is_yes`: "Ja, notieren Sie das", "Ja, auf jeden Fall".
_NOTE_IT = frozenset(
    {"notieren", "aufschreiben", "weitergeben", "sie", "unbedingt", "auf"}
    | {"jeden", "fall", "duerfen", "dürfen"}
)
_NO = frozenset({"nein", "nee", "ne", "nö", "noe"})
# "Lieber nicht", "Nein, bitte nicht", "Nicht nötig". "doch" is no part of a
# no: "Nein, doch" takes it back.
_NO_FILLER = (_FILLER - {"doch"}) | {"lieber", "besser", "nicht", "nötig", "noetig"}


# The answer to the search's question about which dish was meant (#1244). Its
# yes words are not those of a read-back: "Passt so", "Stimmt so" and "Danke"
# close a read-back and decline an offer (#1110 item 47a), so behind this
# question they decide nothing. "Gerne" alone is a yes here: the guest is
# asked, and "Ich hätte gerne ..." holds more words. Its yes also books a
# complaint rule's remedy (`accepts_offer`, with `_OFFER_YES` besides), which
# costs money.
_KEPT_YES = frozenset(
    {"ja", "jawohl", "jo", "jup", "jupp", "jep", "jap", "japp"}
    | {"genau", "richtig", "korrekt", "exakt", "gern", "gerne"}
)
# No "ne": in speech it is mostly the short "eine" ("Ne Ente bitte").
_KEPT_NO = frozenset({"nein", "nee", "nö", "noe"})
# What a plain yes may carry ("Ja bitte", "Ja, die", "Ja, danke schön"). All
# but the articles may stand next to the yes that books a remedy
# (`accepts_offer`): a word added here must not turn a decline into a yes.
_KEPT_POLITE = frozenset(
    {"bitte", "danke", "dankeschön", "dankeschoen", "schön", "schoen"}
    | {"vielen", "dank", "das", "die", "den", "der"}
)
# What a plain no may carry besides: "Nein danke, das wars", "Nein, sonst
# nichts", "Nein, auf keinen Fall", "Nein, ich glaube nicht". Never part of a
# yes: "Ja, lieber nicht" declines.
_KEPT_FILLER = _KEPT_POLITE | {
    "lieber",
    "nicht",
    "gar",
    "sonst",
    "nichts",
    "ist",
    "es",
    "alles",
    "wars",
    "war",
    "s",
    "passt",
    "schon",
    "auf",
    "keinen",
    "fall",
    "ich",
    "glaube",
}
# Sounds in front of the answer ("Ach nein", "Äh, ja") besides the ear's
# spellings of a hesitation (`numberwords.hesitation`: "eh", "ähh", "hmm"),
# as `escalation._AROUND` reads them around a decline. Not "na": "Na ja"
# doubts.
_KEPT_SOUNDS = frozenset({"ach", "oh", "also"})
# Behind a no, "gern" and "gerne" begin a wish ("Nein, ich hätte gerne die
# 17"): no yes that takes the no back.
_YES_BEHIND_A_NO = _KEPT_YES - {"gern", "gerne"}
KeptAnswer = Literal["yes", "no", "correction"]


def kept_answer(text: str, choices: int) -> KeptAnswer | None:
    """The guest's answer to the search's question about `choices` dishes,
    None for any other sentence: the model reads that one as it is. Behind
    that question nothing hangs on it but what the model is told (#1244). Its
    yes words also book a complaint rule's remedy, which costs money
    (`accepts_offer`, #1248, which has its own check since #1298), so a word
    added to `_KEPT_YES` must be a plain yes to an offer too.

    - yes: a yes word and at most "bitte" or "danke"; only to a question
      about one dish.
    - no: a no word first and nothing but filler ("Nein danke", "Nee, lieber
      nicht").
    - correction: a no word first, then something else ("Nein, die 17").

    A sound in front counts for nothing. A question asked back, a no taken
    back ("Nein, doch") or a yes behind the no is none of them."""
    lowered = _lowered(text)
    if "?" in lowered:
        return None
    words = _WORD.findall(lowered)
    while words and (words[0] in _KEPT_SOUNDS or hesitation(fold(words[0]))):
        words.pop(0)
    if not words:
        return None
    digits = any(char.isdigit() for char in lowered)
    if words[0] not in _KEPT_NO:
        plain = not digits and all(w in _KEPT_YES or w in _KEPT_POLITE for w in words)
        yes = choices == 1 and plain and any(w in _KEPT_YES for w in words)
        return "yes" if yes and not asks(" ".join(words)) else None
    rest = words[1:]
    if "doch" in rest or _YES_BEHIND_A_NO & set(rest) or asks(" ".join(rest)):
        return None
    if not digits and all(w in _KEPT_NO or w in _KEPT_FILLER for w in rest):
        return "no"
    return "correction"


# Words next to digits a guest dictates that say nothing else ("und dann 555",
# "weiter mit 5551234, bitte"), and those that do so only next to more digits than
# a dish has ("die 5551234", not "die 23").
_DICTATING = (
    _YES
    | _FILLER
    | _NO
    | {"und", "dann", "danach", "mit", "also", "weiter", "geht", "gehts", "zwar"}
)
_NAMING = frozenset({"die", "nummer", "rufnummer", "telefonnummer", "lautet"})
# What closes a number without a yes ("Das war's", "Mehr nicht"), next to words that
# only speak of it.
_CLOSES = _YES | {"alles", "ganze", "war", "wars", "fertig", "klar", "sicher"}
_CLOSES |= {"natürlich", "natuerlich", "komplett", "vollständig", "vollstaendig"}
# The words of a yes that closes the number: with any other one it is none ("Ja, da
# fehlt noch was", "Ja, das ist die falsche Nummer").
_WHOLE_ANSWER = _YES | _FILLER | _NAMING | _CLOSES | {"s", "schon", "sie"}
_OF_THE_NUMBER = _WHOLE_ANSWER | _DICTATING


def dictating(words: list[str], digits: int) -> Literal["yes", "no", ""] | None:
    """What the words around that many dictated digits say, None when one of them
    is about something else ("für 4", "19 Uhr", "die 23")."""
    plain = _DICTATING | _NAMING if digits > 3 else _DICTATING
    if any(word not in plain and not hesitation(fold(word)) for word in words):
        return None
    if _NO & set(words):
        return "no"
    return "yes" if _YES & set(words) else ""


def speaks_of_the_number_only(text: str) -> bool:
    """Nothing but words about the phone number ("Ja, das ist die ganze Nummer")."""
    return all(
        word in _OF_THE_NUMBER or hesitation(fold(word))
        for word in _WORD.findall(_lowered(text))
    )


def number_is_whole(text: str) -> bool | None:
    """The answer to "Ist das die ganze Telefonnummer?": a yes or a word that closes
    the number, next to nothing but words of `_WHOLE_ANSWER` ("Ja, das war's", "Das
    ist alles"), or a turn that begins with a no. None for anything else, a question
    asked back too: then nothing is settled."""
    lowered = _lowered(text).replace("mehr nicht", "alles")
    words = _WORD.findall(lowered)
    while words and (words[0] in _KEPT_SOUNDS or hesitation(fold(words[0]))):
        words.pop(0)
    if not words:
        return None
    if words[0] in _NO:
        return False
    # "Ja, ist es" answers, "Ist das die ganze Nummer" asks back.
    asking = "?" in lowered or (words[0] not in _YES and asks(" ".join(words)))
    plain = all(word in _WHOLE_ANSWER or hesitation(fold(word)) for word in words)
    return True if plain and not asking and _CLOSES & set(words) else None


# What the yes to a dish may carry and the yes to an offer may not: behind
# "Möchten Sie das?" "Ja, die" was cut off before the rest of its sentence.
_ARTICLES = frozenset({"das", "die", "den", "der"})
# A clear yes in other words books an offer too (Maxi, 14.12.2026, #1298).
# Never "passt", "stimmt", "okay" or "danke" alone: behind "Möchten Sie
# das?" they decline or say nothing (#1248).
_OFFER_YES = _KEPT_YES | {"einverstanden", "klar", "natürlich", "natuerlich"}


def accepts_offer(text: str) -> bool:
    """The guest's yes to a complaint rule's offer, which books its remedy
    (#1248): a yes word of the kept question ("Ja", "Gerne", "Genau") or a
    clear yes in other words (`_OFFER_YES`: "Einverstanden", "Ja, klar",
    "Ja, natürlich", "Ja, sehr gerne", #1298), at most with "bitte" or
    "danke". Never the read-back's yes (`is_yes`): behind "Möchten Sie das?"
    "Danke, passt so." declines. Not what the yes to a dish lets pass: a
    sound in front hedges ("Ach ja", "Äh, ja", G0 review #1130 finding 7),
    an article was cut off before its noun ("Ja, die ..."). A question, a
    digit, a sign it cannot read or any other word ("nicht", "aber") makes no
    yes. Its own check, no longer `kept_answer`'s: a guard added there does
    not reach the offer. Anything else goes to the team, which costs no
    money."""
    lowered = _lowered(text)
    # Besides the words, only spaces and punctuation: a digit, an emoji or a
    # letter `_WORD` cannot read ("Ja, нет") is something the check never saw.
    rest = _WORD.sub("", lowered)
    if "?" in rest or any(
        not (char.isspace() or unicodedata.category(char).startswith("P"))
        for char in rest
    ):
        return False
    words = _WORD.findall(lowered)
    # "sehr" only as the "sehr" of "sehr gerne": "Ja, sehr." says nothing.
    said = [
        word
        for i, word in enumerate(words)
        if not (word == "sehr" and words[i + 1 : i + 2] in (["gern"], ["gerne"]))
    ]
    # The closed word list is the question guard too: every word `asks` reads
    # a question by ("ist", "hat", "passt", "stimmt") makes no yes here.
    return any(word in _OFFER_YES for word in said) and all(
        word in _OFFER_YES or (word in _KEPT_POLITE and word not in _ARTICLES)
        for word in said
    )


def consent_answer(
    text: str, about: frozenset[str] = _NOTE_IT, refuse: frozenset[str] = frozenset()
) -> Answer:
    """The answer to a consent question, `about` the words it may carry. A
    yes as strict as for a booking (`is_yes`), with the words that say "note
    it" besides: anything more, as in "Ja, und noch eine Cola", is no
    explicit consent. A no is a sentence of a no word or "nicht" and filler
    ("Nein, nicht notieren"). Anything else is unclear, and unclear is no
    consent. An assent word
    stays a word of the yes, also when `about` names it: "Ich bin nicht
    einverstanden" is a no, "Ich bin einverstanden" a yes. `refuse` names words
    a no may carry and a yes never: they make no yes."""
    lowered = _lowered(text)
    rest = _WORD.sub(
        lambda word: (
            " " if word.group() in about and word.group() not in _YES else word.group()
        ),
        lowered,
    )
    if is_yes(text) or is_yes(rest):
        return "yes"
    if "?" in lowered or any(char.isdigit() for char in lowered):
        return "unclear"
    words = _WORD.findall(lowered)
    if (_NO & set(words) or "nicht" in words) and all(
        word in _NO or word in _NO_FILLER or word in about or word in refuse
        for word in words
    ):
        return "no"
    return "unclear"


# Words a yes or a no to the recording question may carry besides the assent
# and the filler: "Ja, ich bin damit einverstanden", "Nein, nicht aufnehmen".
_RECORD_IT = frozenset(
    {"ich", "bin", "damit", "wir", "sie", "dürfen", "duerfen", "können", "koennen"}
    | {"aufnehmen", "aufzeichnen", "einverstanden"}
)
# A sentence with one word of each list stops a running recording. Generous on
# purpose: a stop that is wrongly heard costs a recording, one that is missed
# keeps what the caller took back (L2). Hand-made like the lists above; the
# second list by the beginning of the word.
_RECORDED = frozenset(
    {"aufnahme", "aufzeichnung", "mitschnitt", "aufnehmen", "aufzeichnen"}
    | {"aufgenommen", "aufgezeichnet", "aufzunehmen", "aufzuzeichnen"}
    | {"aufnahmen", "aufzeichnungen", "mitschnitte"}
)
# "Nehmen Sie das nicht auf": in a main clause the verb splits, and only "auf"
# stays behind. Read with a plain negation only: "Nehmen Sie meine Bestellung
# auf, ohne Zwiebeln" is an order.
_SPLIT_VERBS = frozenset({"nehmen", "nehmt", "nimm", "zeichnen", "zeichnet"})
_PLAIN_NOT = frozenset({"nicht", "nichts", "kein", "keine"})
# Taking the consent back without naming the recording: while one runs, the
# recording is the only consent there is to take back.
_TAKE_BACK = ("widerruf",)
_CONSENT = frozenset(
    {"einwilligung", "zustimmung", "einverständnis", "einverstaendnis"}
)
# Word starts: "zurückziehen", "zurücknehmen" (#1130 finding 17).
_BACK = ("zurück", "zurueck")
# A refusal of the recording question may carry these besides its no: "Nein,
# das möchte ich nicht", "Nein, auf keinen Fall", "Nein, ich bin dagegen".
# Never part of a yes: "Ja, auf keinen Fall" stays unclear.
_REFUSE = frozenset({"möchte", "moechte", "will", "dagegen", "auf", "keinen", "fall"})
_STOPPED = ("stop", "beend", "lösch", "loesch", "abbrech", "ende", "aufhör", "aufhoer")
# "Ich widerspreche der Aufnahme": an objection names the recording, unlike
# the plain "Da muss ich widersprechen" about an order.
_OBJECTED = ("widersprech", "widerspruch")
_NOT = frozenset(
    {"aus", "nicht", "nichts", "keine", "kein", "keinen", "ohne", "weg"}
    | {"abschalten", "abstellen"}
)
# "Aufnahmestopp", "Aufzeichnungsende": the stop in one word, the noun first.
_RECORDING_NOUNS = ("aufnahme", "aufzeichnung", "mitschnitt")
# "Hören Sie auf, mich aufzunehmen": "aufhören" split in two, as German does.
_HEAR = ("hör", "hoer")
# "Schalten Sie die Aufnahme ab": "abschalten" split the same way.
_SWITCH = ("schalt", "stell")
# What may stand next to the words of a stop without saying anything else.
_ONLY_A_STOP = frozenset(
    {"sie", "die", "ich", "will", "möchte", "moechte", "werden", "wieder", "jetzt"}
    | {"mich", "uns", "auf", "das", "meine", "mehr", "bin", "damit"}
    | _SPLIT_VERBS
    | _CONSENT
    | {"ab", "der", "gegen"}
    | {"nehme", "einverstanden"}
)


def recording_answer(text: str) -> Answer:
    """The answer to the recording question (L2): only an explicit yes starts
    one. "Aufnahme stoppen" is a no here as anywhere, and the question asked
    back ("Bin ich damit einverstanden") is none."""
    if stops_recording(text):
        return "no"
    if any(
        _asks_back(_WORD.findall(sentence))
        for sentence in _SENTENCE_END.split(_lowered(text))
    ):
        return "unclear"
    return consent_answer(text, _RECORD_IT, refuse=_REFUSE)


def bare_recording_answer(text: str) -> bool:
    """Does the sentence answer the recording question and say nothing more?
    A yes always does (`is_yes`). A no with a request in it ("Nein, nicht
    aufnehmen. Ich hätte gern einen Tisch") is logged as the no, and the
    request still goes to the core (`after_recording_answer`)."""
    answer = recording_answer(text)
    return answer == "yes" or (
        answer == "no"
        and (
            only_stops_recording(text)
            or consent_answer(text, _RECORD_IT, refuse=_REFUSE) == "no"
        )
    )


_CLAUSE_MARKS = ",.!?;:"
# Answer words that may stand in front of a request without a comma.
_ANSWER_WORDS = _NO | {"ja"}
# Beginnings of words that may rule out what a request says ("nicht kalt").
_NEGATIONS = ("nicht", "nie", "kein", "ohne")


def _answer_clause(clause: str) -> bool:
    """A clause that is all answer: a yes or a no without a word that could
    rule out what the request says, or a stop that names the recording
    ("nicht aufnehmen"). A digit is always the request's (Codex PR #532)."""
    if any(char.isdigit() for char in clause) or not bare_recording_answer(clause):
        return False
    return stops_recording(clause) or not any(
        word not in _NO and word.startswith(_NEGATIONS)
        for word in _WORD.findall(clause.lower())
    )


def after_recording_answer(text: str) -> str:
    """What a sentence holds besides its answer to the recording question:
    "Nein, das Essen war kalt" goes on as "das Essen war kalt". The no answers
    the question, and no reader of the turn may take it for a word of the
    request, as the doubt of a complaint rule does (#526). The answer is the
    run of leading clauses that are all answer (`_answer_clause`); without
    such a clause, the leading "ja" or "nein" words, as speech recognition may
    drop the comma. A sentence with nothing behind its answer stays whole."""
    # shortcut: a no with a "nicht" that does not name the recording ("Lieber
    # nicht.") stays in front, and its "nicht" sends a complaint to the team;
    # widen `_answer_clause` when the call log shows such answers.
    cut = start = 0
    for end, char in enumerate(text + ","):
        if char not in _CLAUSE_MARKS:
            continue
        if text[start:end].strip():
            if not _answer_clause(text[start:end]):
                break
            cut = end
        start = end + 1
    if cut == 0:
        for word in _SPOKEN.finditer(text):
            if word.group().lower() not in _ANSWER_WORDS:
                break
            cut = word.end()
    rest = text[cut:].lstrip(_CLAUSE_MARKS + " \t\n")
    return rest or text


def _asks_back(words: list[str]) -> bool:
    """ "Bin ich ..." as the first words of a sentence, a thanks in front not
    counted: the verb before its subject, a question with or without its mark.
    "Ja, bin ich" stays the answer: the assent in front makes it the short
    form of "Ja, das bin ich"."""
    at = 0
    while at < len(words) and words[at] in _OUTSIDE_THE_CLAUSE:
        at += 1
    return words[at : at + 2] == ["bin", "ich"]


def _stop_in_one_word(word: str) -> bool:
    for noun in _RECORDING_NOUNS:
        if word.startswith(noun):
            rest = word[len(noun) :]
            # The linking "s" of "Aufzeichnungsstopp", the "s" of "stop" kept.
            return rest.startswith(_STOPPED) or rest[1:].startswith(_STOPPED)
    return False


def stops_recording(text: str) -> bool:
    """Does the caller take the recording back ("Aufnahme stoppen")?"""
    words = _WORD.findall(text.lower())
    said = set(words)
    if any(_stop_in_one_word(word) or word.startswith(_TAKE_BACK) for word in words):
        return True
    if _CONSENT & said and any(word.startswith(_BACK) for word in words):
        return True
    if {"nicht", "mehr", "einverstanden"} <= said:
        return True
    if "auf" in said and _SPLIT_VERBS & said and _PLAIN_NOT & said:
        return True
    split_stop = ("auf" in said and any(word.startswith(_HEAR) for word in words)) or (
        "ab" in said and any(word.startswith(_SWITCH) for word in words)
    )
    return bool(_RECORDED & said) and (
        split_stop
        or any(word in _NOT or word.startswith(_STOPPED + _OBJECTED) for word in words)
    )


def only_stops_recording(text: str) -> bool:
    """A stop and nothing else: no sentence for the model."""
    return stops_recording(text) and all(
        word in _RECORDED
        or word in _NOT
        or word.startswith(_STOPPED + _OBJECTED + _HEAR + _SWITCH + _BACK)
        or word.startswith(_TAKE_BACK)
        or _stop_in_one_word(word)
        or word in _FILLER
        or word in _ONLY_A_STOP
        for word in _WORD.findall(text.lower())
    )
