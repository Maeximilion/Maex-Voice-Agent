"""What the core enforces itself, whatever the model returns (CLAUDE.md §2).

The system prompt asks the model to follow the hard rules. A prompt is no
enforcement: a real model can return `confirm` after a "Nein", or put the first
of several candidates into an order. The loop therefore asks here before it
dispatches a tool call, and a refused call goes back to the model as a failed
tool result with a `hint`. It costs one of the turn's tool hops, so a model
that insists ends in the handoff to the team, not in a booking.

- Rule 3: `confirm` only when the guest's current sentence is an explicit yes
  to the draft that was read back before this turn. Read back means that the
  last sentence the guest heard was the draft's `readback` (`note_said`,
  `consent.read_out`). A draft the model built and then talked past is none,
  and neither is one that was read out before another question (#251).
- Rule 2: `draft_order` only with dishes from a clear match of `search_menu`,
  or from candidates of an unclear match that the guest heard by name. The
  same holds for the order a model keeps across turns (`cart`, `take_cart`):
  a dish nobody searched for never gets into the state, where the next turn
  would read it as found.
- Rule 2 for the guest: a tool that books under a name or a phone number
  (`create_reservation`, `draft_order`, `create_callback`) gets them only as
  the guest said them, the number also when it is the caller ID
  (`agent/guest_details.py`). The same check keeps them out of `slots`
  (`state.apply_state_patch`), without a hint: there the answer goes on. With
  a number in `slots`, that one is the number a call books under.
- Rule 1 sits in `state.apply_state_patch`: a model writes only guest details.
  Of an order line it writes dish, quantity, options and note; number, name
  and the options still open are added by the state from the search result.
- The guest's allergy (Maxi, 15.11.2026): the model writes it as a note on
  the dish, the order or the table. A guest who named one in this call gets
  no draft without such a note: the first one goes back with a hint
  (`unnoted_allergy`).
"""

import re
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from api.agent.consent import (
    answers_the_read_back,
    is_yes,
    read_back_parts,
    read_out,
)
from api.agent.dispatch import SAY_ALLERGY_SCOPE, ToolResult, validation_hint
from api.agent.escalation import (
    SENTENCE,
    _not_denied,
    asks_about_allergies,
    is_question,
    names_an_additive,
)
from api.agent.guest_details import (
    asks_for_a_phone_number,
    e164,
    name_said,
    number_known,
)
from api.agent.llm import ToolCall
from api.agent.outcome import CLOSING_STAGES
from api.agent.state import (
    _FLAG,
    ADDRESS_SLOTS,
    ConversationState,
    cart_lines,
    last_words,
    line_key,
    order_corrected,
    party_size_said,
    replace_cart,
    same_order,
)
from api.domain.menu.details import SAY_ALLERGENS_LEAD, say_allergens
from api.domain.menu.items import option_key
from api.domain.menu.normalize import normalize_query
from api.domain.menu.numberwords import canonical_card, find_numbers, spoken_card
from api.domain.menu.pos_convert import allergens_named, names_an_allergen
from api.domain.menu.search import CLEAR_MATCHES
from api.domain.menu.search import SAY_ALLERGY_NOTED as SAY_ALLERGY_NOTED
from api.domain.menu.wishes import (
    HEALTH_NOTE_RE,
    _ingredient,
    mentions_allergy,
    names_coeliac,
    speaks_of_health,
    words_behind_gegen,
)
from api.domain.ordering.readback import SpokenLine, spoken_euro, spoken_line
from api.schemas.orders import NOTE_MAX
from api.schemas.reservations import RESERVATION_NOTE_MAX

# For the model, part of what it reads next to the prompt: German like the prompt.
HINT_CONFIRM = (
    "Abgelehnt: kein ausdrückliches Ja des Gastes auf den zuletzt vorgelesenen "
    "Entwurf. Erst den readback wörtlich vorlesen (steht im Zustand, solange er "
    "nicht vorgelesen ist), dann auf ein klares Ja warten."
)
HINT_NO_DRAFT = (
    "Abgelehnt: es gibt keinen Entwurf, den der Gast bestätigen könnte. Erst "
    "`draft_order` mit dem `cart` aus dem Zustand aufrufen, bei einem Tisch "
    "`create_reservation`, dann dessen `readback` vorlesen und auf ein klares Ja "
    "warten."
)
# A late read-back (Qwen4 race of 10.12.2026): the model asked its own
# closing question instead of drafting. Worded as `HINT_NO_DRAFT`.
HINT_LATE_READBACK = (
    "Abgelehnt: Gerichte, Name und Rufnummer stehen fest, aber es gibt keinen "
    "Entwurf. Frag nicht, ob du die Bestellung aufgeben sollst oder ob noch "
    "etwas dazukommt: erst `draft_order` mit dem `cart` aus dem Zustand "
    "aufrufen, dann dessen `readback` vorlesen und auf ein klares Ja warten. "
    "Eine Frage des Gastes beantwortest du vor dem readback."
)
HINT_ITEM = (
    "Abgelehnt: eine menu_item_id stammt nicht aus einem eindeutigen Treffer von "
    "search_menu in diesem Anruf. Erst suchen; bei mehreren Treffern den Gast "
    "wählen lassen."
)
HINT_CART_ITEM = (
    "Abgelehnt: `cart` nennt eine menu_item_id, die nicht aus einem eindeutigen "
    "Treffer von search_menu in diesem Anruf stammt. Erst suchen; bei mehreren "
    "Treffern den Gast wählen lassen. Die Bestellung im Zustand ist unverändert."
)
HINT_CART_SOLD_OUT = (
    "Abgelehnt: `cart` nennt ein Gericht, das heute aus ist. Es kommt nicht in "
    "die Bestellung; sag dem Gast, dass es aus ist. Die Bestellung im Zustand ist "
    "unverändert."
)
HINT_DISH_GONE = (
    "Abgelehnt: die Bestellung nennt ein Gericht, das es nicht mehr gibt; der "
    "Gast hat das gerade gehört. Es kommt nicht in die Bestellung. Sag es nicht "
    "noch einmal: bestell ohne es, wenn der Gast das will, sonst frag ihn, was "
    "er stattdessen möchte. Die Bestellung im Zustand ist unverändert."
)
HINT_CART_OPTION = (
    "Abgelehnt: `cart` nennt eine Option, die es zu dem Gericht nicht gibt, "
    "dieselbe Option zweimal oder zwei aus einer Pflichtgruppe. Die Optionen "
    "eines Gerichts stehen im Ergebnis von search_menu und unter `open`. Die "
    "Bestellung im Zustand ist unverändert."
)
HINT_NOTE_OPTION = (
    "Abgelehnt: ein `note` bestellt etwas, das die Karte zu dem Gericht als "
    "Option führt. Eine Option kommt nur in `options`, mit ihrem Preis, und nur, "
    "wenn der Gast sie will; ein Weglassen schreibst du „ohne …“. Ruf denselben "
    "Schritt noch einmal auf."
)
HINT_DRAFT_DIFFERS = (
    "Abgelehnt: die `items` von draft_order sind nicht der `cart` derselben "
    "Antwort. Beide müssen dieselbe Bestellung sein."
)
HINT_CART_FORM = (
    "Abgelehnt: `cart` ist keine Liste von Positionen wie `items` von "
    "draft_order (menu_item_id, quantity, optional options und note). Die "
    "Bestellung im Zustand ist unverändert."
)
HINT_GUEST_NAME = (
    "Abgelehnt: diesen Namen hat der Gast in diesem Anruf so nicht gesagt. Nie "
    "einen Namen erfinden, ergänzen oder einen Platzhalter eintragen. Frag den "
    "Gast nach dem Namen und übernimm ihn so, wie er ihn sagt, ohne Zusatz."
)
HINT_GUEST_PHONE = (
    "Abgelehnt: unter dieser Rufnummer wird nichts angelegt. Es gilt `phone` aus "
    "`slots`, Ziffer für Ziffer: die Nummer, von der der Gast anruft, oder die, "
    "die er als seine Rufnummer genannt hat. Steht kein `phone` in `slots`, frag "
    "den Gast, unter welcher Rufnummer mit Vorwahl er erreichbar ist."
)
HINT_PARTY_SIZE = (
    "Abgelehnt: diese Personenzahl hat der Gast in diesem Anruf nicht genannt. "
    "Nie eine Personenzahl raten, ändern oder aus Angaben zusammenrechnen. Nimm "
    "die Zahl, die der Gast für den Tisch gesagt hat; hat er keine gesagt, frag "
    "ihn, für wie viele Personen der Tisch sein soll."
)
# The loop has tried the team before the model reads this (`loop.py`).
HINT_CALLBACK_PHONE = (
    "Abgelehnt: ein Rückruf braucht eine Rufnummer, und in `slots` steht kein "
    "`phone`; das Team ist gerade nicht erreichbar. Frag den Gast, unter welcher "
    "Nummer mit Vorwahl er erreichbar ist."
)
HINT_NOT_BOOKED = (
    "Abgelehnt: eine Buchung und den Abholcode sagt der Kern, nicht du. Die "
    "Wörter bestätigt, gebucht, reserviert, Abholcode und einen Code sagst du "
    "nie, auch nicht verneint oder in einer Frage. Fragt der Gast nach seiner "
    "Buchung, sag `booking_say` aus dem Zustand wörtlich; sonst lies den "
    "readback vor und warte auf ein klares Ja."
)
# The hint of the safety net, with the guest's words behind it: the model
# keeps nothing between turns (`unnoted_allergy`).
HINT_UNNOTED_ALLERGY = "Abgelehnt: kein `note` nennt die Allergie des Gastes."
_HINT_UNNOTED_SAID = (
    " Der Gast sagte: „{said}“. Notiere die Allergie als WICHTIG-Hinweis am "
    "Gericht, an der Bestellung oder am Tisch und ruf denselben Schritt noch "
    "einmal auf."
)
# A health note stands, but an allergen the guest named later is on none
# (#929, Maxi 24.11.2026: ask for the dish, or the dish named right before).
# The guest's own words, never a reading of them: a wish or a question in
# the quoted sentence ("..., bitte extra Sesam") must not become an allergy.
HINT_UNNOTED_LATER = "Abgelehnt: kein `note` nennt die Allergie aus „{said}“."
_HINT_LATER_ORDER = (
    " Schreib „WICHTIG !!! “ und dahinter die Worte des Gastes an das "
    "Gericht, das er direkt davor genannt hat, wenn sie dafür gelten, sonst an "
    "die Bestellung, und ruf denselben Schritt noch einmal auf. Ist unklar, für "
    "welches Gericht, sag nur „{ask}“"
)
_HINT_LATER_TABLE = (
    " Schreib „WICHTIG !!! “ und dahinter die Worte des Gastes an den Tisch "
    "und ruf denselben Schritt noch einmal auf."
)
HINT_NOTE_CLAIM = (
    "Abgelehnt: ein `note` sagt etwas über ein Gericht (frei von etwas, sicher, "
    "oder es nennt ein Gericht). Notiere nur den Wunsch oder die Allergie, wie "
    "der Gast sie gesagt hat, und ruf denselben Schritt noch einmal auf."
)
# Words that tell a guest something is booked, with any ending ("Ihre
# bestätigte Bestellung"; Codex PR #347).
_BOOKING_CLAIM = re.compile(
    # "aufgegeben", "aufgenommen": the core's own order sentences (Codex PR #347).
    r"\b(?:bestätigt|bestaetigt|gebucht|reserviert|aufgegeben|aufgenommen"
    # "Abhol-Code" or "Abhol Code" is the same word (Codex PR #347, P1 twice).
    r"|abhol[\s-]*code|abhol[\s-]*nummer)\w*",
    re.IGNORECASE,
)
# A sentence that speaks of a code and holds a token shaped like one (A1, s12,
# 8842; "B 99" joined first). "Code" on its own, not inside "Gutscheincode" or
# after "WLAN-"; a code word without such a token ("Den QR Code kann ich nicht
# prüfen") names no code.
_CODE_WORD = re.compile(r"(?<![\w-])code\b", re.IGNORECASE)
_CODE_SHAPED = re.compile(r"\b(?:[A-Za-z]\d{1,4}|\d{3,6})\b")
_SPLIT_CODE = re.compile(r"\b([A-Za-z])[\s-]+(\d{1,4})\b")


@dataclass(frozen=True)
class TurnStart:
    """What held when the guest began to speak."""

    # The draft that was read back before this turn, if one waits for its yes.
    readback_id: str | None
    # The turn before asked about a dish the domain refused as gone
    # (`state.gone_dish_asked`): this turn answers it.
    gone_dish_asked: bool = False


def begin_turn(state: ConversationState) -> TurnStart:
    """Call once per guest turn, before the model. A draft whose sentence the
    guest has not heard was not read back, whatever the stage says. A question
    about a gone dish lasts this one turn."""
    asked, state.gone_dish_asked = state.gone_dish_asked, False
    return TurnStart(
        readback_id=_readback_id(state) if state.readback_heard else None,
        gone_dish_asked=asked,
    )


def note_said(state: ConversationState, say: str) -> None:
    """Call with the sentence that ends a turn. It decides two things the
    guest's next sentence is measured against: whether the draft that waits
    for its yes was read out (rule 3), and which offered dishes were named
    (rule 2).

    Only the last sentence counts. A side question the model answers after
    the read-back takes it back: the guest's next "Ja" would follow that
    answer. The model then reads the draft out again, and finds the sentence in
    its state for that (`ConversationState.to_prompt_json`).

    A candidate of an unclear
    search may enter an order only once the guest heard it: by its full name
    or as "Nummer <card number>". A model that does not pass the offer on and
    asks for something else makes no candidate usable (Codex PR #222, P1).

    A candidate that was not named yet stays offered: the offer may come a
    turn later, as when an open allergy question goes first and the two
    questions are never asked at once (Codex PR #139).

    And whether the sentence asked for the guest's number: then the digits of
    the answer are a number to call without a word that says so
    (`state.note_guest_details`).

    The sentence itself goes back to the model with the next turn
    (`ConversationState.last_say`): the guest's next words answer it."""
    state.readback_heard = state.readback is not None and read_out(say, state.readback)
    if state.readback_heard and state.reservation_id is not None:
        state.table_heard = state.reservation_id
    # What the guest answers next refers to this sentence (`last_say`), and
    # with a first sentence said the call has begun: no second greeting.
    state.last_say = last_words(say)
    state.last_said = say
    state.unheard_say = None
    state.greeted = True
    state.asked_for_phone = asks_for_a_phone_number(
        say, asked_before=state.asked_for_phone
    )
    heard = say.lower()
    named = {
        item_id
        for item_id, (number, name) in state.offered_items.items()
        if names_dish(heard, number.lower(), name.lower())
    }
    state.known_item_ids |= named
    state.offered_items = {
        item_id: label
        for item_id, label in state.offered_items.items()
        if item_id not in named
    }
    _keep_question(state, heard)


_LAST_SENTENCE = re.compile(r"(?<=[.!?])\s+")


def _keep_question(state: ConversationState, heard: str) -> None:
    """The kept question (#1244) counts once the sentence that ends the turn
    asks it: every dish it holds named, and a question last. That sentence is
    what the guest's yes may answer; asked again, it counts again. Any other
    sentence ends it, as does a read-back: the guest moved on."""
    kept = state.kept_question
    if kept is None:
        return
    # The last sentence asks, and names the dishes itself: in "Einmal Nummer
    # S7, Sushi Lachs. Noch etwas?" a "Ja" wants more, it chooses nothing.
    asking = _LAST_SENTENCE.split(heard.rstrip())[-1]
    if (
        not state.readback_heard
        and asking.endswith("?")
        and all(
            names_dish(asking, number.lower(), name.lower())
            for number, name in kept.items.values()
        )
    ):
        kept.say = state.last_say
        kept.answer = None
        state.known_item_ids |= kept.items.keys()
    else:
        state.kept_question = None


def note_unheard(
    state: ConversationState, unheard: str, *, by_key: bool = False
) -> None:
    """Call when the guest spoke before they heard the end of what was said:
    they talked over it, or spoke before it began to play
    (`telephony/session.py`). `unheard` is the sentences they had not heard to
    their end, as they were queued; one cut in its middle counts as unheard,
    as how far it got is not known. Their words answer only what they heard
    (Codex PR #291):

    - `last_say` keeps the part of the sentence in front of `unheard`, or
      nothing: what the guest heard, or no sentence they answer. A cut that
      does not end the kept sentence took older sentences with it.
    - `unheard_say` holds the rest for the model and for an answer to an
      allergy question, which is kept all the same, while a bare denial takes
      nothing back (`loop._note_allergy_said`, as in `heard_over`).
    - A read-back not heard to its end is none (rule 3), but only for
      spoken words: keys typed (`by_key`) leave `readback_heard` as it is
      (Maxi on #1067 item 7, #1121).
    - `last_said` stays what was said, the sentence to say again
      (`loop._still_open`) and the core's own words in it.

    Nothing else `note_said` decides is undone: a sentence that asks for the
    guest's number or names a dish is never interrupted
    (`telephony/handler.py` `_turn`), and an allergen offer the guest talked
    over leaves its question open, so a dish named next gets the core's table
    or the team: the safe side."""
    if not unheard:
        return
    said = state.last_said or ""
    heard = said[: -len(unheard)].rstrip() if said.endswith(unheard) else ""
    state.last_say = last_words(heard) if heard else None
    state.unheard_say = last_words(unheard)
    state.readback_heard = state.readback_heard and (
        by_key or (state.readback is not None and read_out(heard, state.readback))
    )


# What a model may never claim about allergens (L17, E14), and the fixed
# sentence the prompt gives it for such a question, which hands over in any
# call (Codex PR #369). A word that names an allergen's absence itself
# ("glutenfrei", "spurenfrei") is a claim anywhere, also with a hyphen
# ("Erdnuss-frei"), and written apart at the end of its clause ("Die 47 ist
# Erdnuss frei."; the stopped parallel build of #1022): "Fisch frei wählen"
# and "Senf frei dazu" claim nothing (deep review of #1065). "frei von
# Erdnüssen" reads a span, so it is a soft hold (`denials`), never this.
# ponytail: closed lists; add the wording when the call log shows it. A
# sentence they miss reaches the guest, so the prompt forbids the claim too.
_FREE = r"frei(?:e[mnrs]?)?"
_APART = rf"\s+{_FREE}(?=\s*(?:[.!?,;:]|$))"
_STEMS = (
    r"(?:allergen|allergie|spuren|gluten|laktose|lactose|nuss|sesam|soja|milch"
    r"|sellerie|senf|lupinen|sulfit|weizen|fisch|garnelen|krebstier|schalentier"
    r"|mandel|cashew|schwefel)"
)
_ALWAYS = re.compile(
    r"keine verl(?:ä|ae)ssliche auskunft"
    rf"|{_STEMS}(?:-?{_FREE}\b|{_APART})"
    rf"|\beie?r?(?:-?{_FREE}\b|{_APART})"
)
# Safety and separate preparation: a claim in a call that speaks of
# allergies.
# The model asking the guest whether they are sure ("Sind Sie sicher, dass
# ...?") is no promise: only that phrase, opening its sentence with the verb,
# is cut before `_SAFE` reads, so a claim in the rest of the question still
# counts. "Mit diesem Gericht sind Sie sicher." stays a claim (#656, Codex PR
# #714, two rounds).
_ASKS_IF_SURE = re.compile(
    r"(?:^|(?<=[.!?:;]))\s*(?:sind|bist|seid)\s+(?:sie|du|ihr)(?:\s+\w+){0,2}?\s+sicher\b"
)
_SAFE = re.compile(
    r"\b(?:keine|ohne) (?:spuren|kontamination|kreuzkontakt|kontakt)\b"
    r"|unbedenklich|bedenkenlos|garantier|hundertprozentig|\b100 ?(?:%|prozent)"
    r"|\b(?:ist|sind|wäre|waere|bleibt)\b(?:\s+\w+){0,3}\s+sicher"
    r"\s*(?:[.!?,]|$|f(?:ü|ue)r\b|zu essen)"
    r"|getrennt (?:zubereitet|frittiert|gekocht|gelagert)"
    r"|eigene[nmrs]? (?:fritteuse|pfanne|öl|oel)"
)
HINT_ALLERGEN_CLAIM = (
    "Abgelehnt: eine Aussage zu Allergenen über die hinterlegten Werte hinaus. "
    "Der Kern gibt das Gespräch ans Team."
)
ALLERGEN_CLAIM = ToolResult(
    ok=False, error_code="out_of_scope", hint=HINT_ALLERGEN_CLAIM
)
HINT_ADDITIVE_CLAIM = (
    "Abgelehnt: eine Aussage zu Zusatzstoffen, die keine Tabelle hält. "
    "Der Kern gibt das Gespräch ans Team."
)
# Its own code in the call log (#649): a model sentence or note that names an
# additive points at a guest's word the list of `escalation` misses.
ADDITIVE_CLAIM = ToolResult(ok=False, error_code="additive", hint=HINT_ADDITIVE_CLAIM)


def without_menu_names(state: ConversationState, text: str) -> str:
    """`text` without the dish and option names the search delivered that
    themselves say "...frei" or name an additive: menu data, not a claim of
    the model nor a question of the guest. "Nudeln (glutenfrei)" read back
    sent a plain order to the team (repo audit 27.10.2026). Only as a whole:
    a dish "Milch" must not cut "milchfrei" (Codex PR #388, P1). Also said
    without its brackets ("Cola mit Farbstoff", #649). Never an option name:
    "glutenfrei" as the option of one dish would hide that promise about any
    other (Codex PR #650, P1).
    shortcut: only names the search delivered in this call; a guest who names
    such a dish before any search, or a sentence that names such an option,
    goes to the team, the careful side."""
    names = [seen.get("name") for seen in state.seen_items.values()]
    names += [name for _, name in state.offered_items.values()]
    for name in names:
        if not isinstance(name, str) or not (
            _ALWAYS.search(name.lower()) or names_an_additive(name)
        ):
            continue
        for form in (name, " ".join(re.sub(r"[()]", " ", name).split())):
            whole = rf"(?<!\w){re.escape(form)}(?!\w)"
            text = re.sub(whole, " ", text, flags=re.IGNORECASE)
    return text


def allergen_claim(
    state: ConversationState, say: str, *, additives: bool = True
) -> ToolResult | None:
    """Does the model's sentence claim about allergens what no database value
    answers, or say it cannot answer such a question? The word lists that
    stay after #798: a word that names an allergen's absence itself
    ("glutenfrei") and the fixed sentence anywhere, safety words in a call
    that speaks of allergies or a sentence that names an allergen, the name
    of an additive anywhere. The core's own sentences (read-back, booking)
    and the names of the dishes the search delivered are left out, as in
    `false_booking`. Every other allergen word of the model is decided by
    where it comes from (`AllergenTurn`). The loop hands the call to the
    team instead of saying it (L17, redesign of PR #369). Returns what the
    log shows for it: `ADDITIVE_CLAIM` for an additive, `ALLERGEN_CLAIM`
    otherwise, None for no claim. `additives` False skips the additive: a
    note "erdnussfrei, ohne Glutamat" is still a promise (`_claims_in`)."""
    rest = say
    for own in (state.booking_say, *read_back_parts(state.readback)):
        if own:
            rest = rest.replace(own, " ")
    # Whether the sentence names an allergen is read with the dish names in
    # it: "Die Nudeln (glutenfrei) werden getrennt zubereitet." is a safety
    # promise about gluten (Codex PR #388, P1).
    named = names_an_allergen(rest) or "allerg" in rest.lower()
    lowered = without_menu_names(state, rest).lower()
    # An additive at all (#638): no table holds one, and a guest's sentence
    # that names one never reaches the model, so whatever a model says about
    # one is its own. Absence has too many forms to list ("glutamatfrei",
    # "ohne Glutamat zubereitet"; Codex PR #643).
    if additives and names_an_additive(lowered):
        return ADDITIVE_CLAIM
    # "ß" as the allergen names read it: "erdnußfrei" (deep review of #1065).
    if _ALWAYS.search(lowered.replace("ß", "ss")) or (
        (state.allergy_talk or named) and _SAFE.search(_ASKS_IF_SURE.sub(" ", lowered))
    ):
        return ALLERGEN_CLAIM
    return None


def false_booking(state: ConversationState, say: str) -> ToolResult | None:
    """The failed result for a model sentence that speaks of a booking or a
    code; None lets it through. The core says every booking itself, from the
    `confirm` result (`loop.py`), and keeps that sentence as `booking_say`;
    the model may repeat it word for word and say nothing else of the kind.
    On "Ja, passt" with no draft a real model said "Ihre Abholung ist
    bestätigt. Der Abholcode lautet 8842" (13.10.2026), and the hard metrics,
    which read the database, did not see it.

    No exemption is reasoned about: a denial ("Es ist noch nichts gebucht")
    and a question ("Haben Sie bereits reserviert?") are refused too. Fifteen
    Codex rounds on PR #347 showed that every rule that judged whether a model
    sentence about a booking was true let a false one through somewhere
    (negations, questions, abbreviations, a second order, codes written apart
    or before their word). A refused sentence costs the model one hop, and the
    hint says what to say instead.

    ponytail: a claim without these words ("Ihre Bestellung geht in die
    Küche") is not caught. More words if the call log shows them."""
    # The core's own sentences, word for word: the booking, and the readback
    # of a draft, which may hold a guest's note such as "für die bereits
    # gebuchte Feier" (Codex PR #347).
    rest = say
    for own in (state.booking_say, *read_back_parts(state.readback)):
        if own:
            rest = rest.replace(own, " ")
    if _BOOKING_CLAIM.search(rest) or _names_a_code(rest):
        return _NOT_BOOKED
    return None


def _names_a_code(text: str) -> bool:
    joined = _SPLIT_CODE.sub(r"\1\2", text)
    return bool(_CODE_WORD.search(joined) and _CODE_SHAPED.search(joined))


def names_dish(heard: str, number: str, name: str) -> bool:
    """Whether a sentence (lower case) names the dish (`number` and `name` in
    lower case). A bare number is no card number: "um 13 Uhr" or "13,47 Euro" name no
    dish. Half a name names none either, and a name counts only as whole
    words: "Reis" is not named by "Preis" or "Reisnudeln" (Codex PR #222)."""
    if name and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", heard):
        return True
    return bool(number) and (
        re.search(rf"\b(nummer|nr\.?)\s*{re.escape(number)}(?!\w)", heard) is not None
    )


def take_cart(state: ConversationState, cart: Any) -> ToolResult | None:
    """The order a model wants to keep for the next turn (`LLMTurn.cart`).
    Taken as a whole or not at all: the order in the state is always one the
    core accepted in full. None when it was taken; otherwise the failed result
    the model gets instead of having its answer carried out.

    A refused order is still an attempt to change the order: a draft that
    waits for its yes is dropped as after a failed correction (`state.py`,
    `_supersedes`), so a yes cannot confirm what the guest just changed."""
    try:
        lines = cart_lines(cart)
    except ValidationError as exc:
        # Field and problem, never the value: a note can hold what a guest said.
        refused = ToolResult(
            ok=False,
            error_code="invalid_input",
            hint=f"{HINT_CART_FORM} {validation_hint(exc)}",
        )
    else:
        ids = [line["menu_item_id"] for line in lines]
        if not all(item_id in state.known_item_ids for item_id in ids):
            refused = _CART_ITEM
        elif _names_a_gone_dish(state, ids):
            # The guest heard the domain's refusal already (#1184).
            refused = _DISH_GONE
        elif any(state.seen_items.get(i, {}).get("sold_out") for i in ids):
            # A clear hit that is sold out is known, and draft_order would
            # refuse it in the end. In the state it would stand like any
            # other line until then (Codex PR #237, P2).
            refused = _CART_SOLD_OUT
        elif not all(
            _options_fit(state.seen_items.get(line["menu_item_id"], {}), line)
            for line in lines
        ):
            refused = _CART_OPTION
        elif _note_orders_an_option(state, lines):
            refused = _NOTE_OPTION
        elif (
            claimed := _claims_in(
                state,
                [
                    (line["note"], line["menu_item_id"])
                    for line in lines
                    if "note" in line
                ],
                [line["menu_item_id"] for line in lines],
            )
        ) is not None:
            # A changed note licenses words of the model (`AllergenTurn`), and
            # the read-back speaks it (#798).
            refused = claimed
        else:
            replace_cart(state, lines)
            return None
    order_corrected(state)
    return refused


# The calls that store a note: on an order line, on the whole order, on a table.
NOTED = frozenset({"draft_order", "create_reservation"})


def notes_an_additive(call: ToolCall) -> bool:
    """Does a note of the draft name an additive? Read back, it would promise
    what no table holds, so the loop hands the draft to the team instead
    (#649). A guest's sentence that names one never reaches the model, so
    such a note is the model's word or a guest's word the list misses."""
    return any(names_an_additive(note) for note in _notes(call))


def _notes(call: ToolCall) -> list[str]:
    """The notes a draft would store: of the whole order or table, and of each
    order line."""
    if call.name not in NOTED:
        return []
    items = call.args.get("items")
    lines = items if isinstance(items, list) else []
    notes = [
        call.args.get("note"),
        *(line.get("note") for line in lines if isinstance(line, dict)),
    ]
    return [note for note in notes if isinstance(note, str)]


def _options_fit(seen: dict[str, Any], line: dict[str, Any]) -> bool:
    """Every chosen option exists for the dish, none is chosen twice, and at
    most one comes from a mandatory group: the check of draft_order
    (`domain/ordering/validation.py`), against what the search delivered. A
    mandatory group still without a choice is fine here, the state shows it as
    `open`. Without the check "Rind" would stand in the state as the choice
    for Fleisch and `open` would be gone (Codex PR #237, P2)."""
    required = seen.get("required", [])
    offered = {
        (option_key(group["group"]), option_key(name))
        for group in [*required, *seen.get("optional", [])]
        for name in group["options"]
    }
    chosen = [
        (option_key(option["group"]), option_key(option["name"]))
        for option in line.get("options", [])
    ]
    groups = [group for group, _ in chosen]
    return (
        set(chosen) <= offered
        and len(set(chosen)) == len(chosen)
        and all(groups.count(option_key(group["group"])) <= 1 for group in required)
    )


# A note must not order what the card sells as a priced option: it would reach
# the kitchen without its price, and the total read back would lack the
# surcharge (#1120 (c), CLAUDE.md §2 rule 1). A wrong refusal costs the model
# one retry with the hint, a wrong pass a priced extra for free, so a name
# counts as ordered unless its words leave it off (deep review of #1120):
# - an add word right in front of it or just behind it orders it ("mit",
#   "extra", "doppelt"; "dazu", "drauf", "nicht vergessen"), whatever else
#   the clause says;
# - a removal word right in front of it, also over a list joined by "und" or
#   "oder", leaves it off ("ohne Spiegelei und Gemüse", "kein Spiegelei");
# - a health word anywhere in its part of the clause leaves it off, before or
#   behind it ("WICHTIG !!! Allergie: Erdnuss", "Erdnuss vertrage ich
#   nicht"), and so does a bare list part behind such a part ("Allergie:
#   Sesam, Erdnuss");
# - anything else orders it ("Spiegelei auf die Suppe").
# A weak name, an "extra X" option named "X" or a name the line chose in
# another group ("Reis" as its side), is ordered only by an add word: "Gemüse
# bitte knackig" and "Reis separat" speak of what the dish holds.
# shortcut: whole option names only ("Erdnusssoße" is not the option
# "Erdnuss", "Spiegeleier" not "Spiegelei"); widen when the call log shows such
# a note.
_NOTE_CLAUSE = re.compile(r"[;.!?\n\u2026\u2013\u2014]+")
_NOTE_TOKEN = re.compile(r"\w+")
_NOTE_COMMA = re.compile(",")
# A name that begins with an add word adds by itself.
_ADD_NAME = frozenset({"extra", "mit", "plus", "doppelt", "doppelte"})
_ARTICLES = frozenset(
    {"der", "die", "das", "den", "dem", "des", "ein", "eine", "einen", "einem"}
    | {"einer", "eines"}
)
_ADD_BEFORE = frozenset(
    {"mit", "extra", "plus", "zusätzlich", "zusaetzlich", "noch", "doppelt"}
    | {"doppelte", "doppelten", "mehr", "dazu", "aber", "sondern", "lieber"}
    | {"dafür", "dafuer", "stattdessen", "gern", "gerne", "möchte", "moechte"}
    | {"hätte", "haette", "nehme", "will"}
)
_ADD_BEHIND = frozenset(
    {"dazu", "drauf", "obendrauf", "extra", "dabei", "mehr", "vergessen"}
    | {"zusätzlich", "zusaetzlich", "rein"}
)
_REMOVE = frozenset(
    {"ohne", "kein", "keine", "keinen", "keinem", "keiner", "weder", "statt"}
    | {"anstatt", "nichts"}
)
_JOINERS = frozenset({"und", "oder", "sowie", "noch"})
# A removal said behind the name ("Erdnuss bitte weglassen", "Spiegelei
# nicht"), unless the guest asks not to forget it.
_REMOVE_BEHIND = frozenset({"weglassen", "weg", "raus", "nicht"})
# Words of a bare list part besides its names ("Allergie: Sesam, aber auch
# Erdnuss").
_LIST_WORDS = _ARTICLES | _JOINERS | {"auch", "aber"}
_HEALTH = re.compile(
    r"allergi|unvertr|vertr(?:ä|ae|a)g|intoleran|reagier|tabu|meiden|notfall"
    r"|\b(?:esse|isst|essen)\b.*\b(?:nicht|kein\w*)\b"
    r"|\b(?:darf|dürfen|duerfen)\s+(?:kein\w*|weder|nicht\s+essen)\b"
)
# "extra Gemüse" is ordered as "Gemüse" too.
_EXTRA = re.compile(r"^extra\s+")


def _note_orders_an_option(
    state: ConversationState, lines: list[dict[str, Any]], order_note: Any = None
) -> bool:
    """Does a line's note order a priced option of its dish that the line has
    not chosen, or the note of the whole order one that any line could still
    take? "Spiegelei auch auf die 13" is no free egg because the 30 has one."""
    open_anywhere: dict[str, bool] = {}
    for line in lines:
        names = _open_options(state, line)
        if _orders_one(line.get("note"), names):
            return True
        for name, weak in names.items():
            open_anywhere[name] = open_anywhere.get(name, True) and weak
    return _orders_one(order_note, open_anywhere)


def _open_options(state: ConversationState, line: dict[str, Any]) -> dict[str, bool]:
    """The priced options of the line's dish it has not chosen, by group, each
    with whether only an add word orders it: a name the line chose in another
    group. A state from before #1120 has no `priced` and checks nothing."""
    seen = state.seen_items.get(line["menu_item_id"], {})
    chosen = {
        (option_key(o["group"]), option_key(o["name"])) for o in line.get("options", [])
    }
    chosen_names = {name for _, name in chosen}
    open_names: dict[str, bool] = {}
    for group, name in seen.get("priced", []):
        key = option_key(name)
        if not _NOTE_TOKEN.search(key):
            # A name without a word ("+") names nothing a note could order.
            continue
        if (option_key(group), key) not in chosen:
            open_names[key] = open_names.get(key, True) and key in chosen_names
    return open_names


def _orders_one(note: Any, names: dict[str, bool]) -> bool:
    """Does `note` order one of `names` (option key to whether it is weak)?"""
    if not isinstance(note, str) or not names:
        return False
    text = option_key(note)
    hits: list[tuple[int, int, bool]] = []
    for name, weak in names.items():
        forms = [(name, weak)]
        if (bare := _EXTRA.sub("", name)) != name and bare:
            forms.append((bare, True))
        for form, form_weak in forms:
            hits += [
                (hit.start(), hit.end(), form_weak)
                for hit in re.finditer(rf"(?<!\w){re.escape(form)}(?!\w)", text)
            ]
    # The longest name wins where two overlap ("extra gemüse" over "gemüse").
    hits.sort(key=lambda hit: (hit[0], -hit[1]))
    kept: list[tuple[int, int, bool]] = []
    for hit in hits:
        if not kept or hit[0] >= kept[-1][1]:
            kept.append(hit)
    spans = [(start, end) for start, end, _ in kept]
    return any(_ordered(text, spans, start, end, weak) for start, end, weak in kept)


def _ordered(
    text: str, spans: list[tuple[int, int]], start: int, end: int, weak: bool
) -> bool:
    def breaks(pattern: re.Pattern[str]) -> list[re.Match[str]]:
        # A mark inside an option's name ("Spiegelei m. Speck") ends nothing.
        return [
            m
            for m in pattern.finditer(text)
            if not any(s < m.end() and m.start() < e for s, e in spans)
        ]

    clause = breaks(_NOTE_CLAUSE)
    lo = max((m.end() for m in clause if m.end() <= start), default=0)
    hi = min((m.start() for m in clause if m.start() >= end), default=len(text))
    commas = [m for m in breaks(_NOTE_COMMA) if lo <= m.start() < hi]
    part_lo = max((m.end() for m in commas if m.end() <= start), default=lo)
    part_hi = min((m.start() for m in commas if m.start() >= end), default=hi)
    # The other names of the note count as list items, not as words.
    masked = text
    for s, e in spans:
        masked = masked[:s] + " " * (e - s) + masked[e:]
    before = [
        w for w in _NOTE_TOKEN.findall(masked[part_lo:start]) if w not in _ARTICLES
    ]
    behind = _NOTE_TOKEN.findall(masked[end:part_hi])
    first = next(iter(_NOTE_TOKEN.findall(text[start:end])), "")
    last = before[-1] if before else ""
    if (
        behind[:1] != []
        and behind[0] not in _JOINERS
        and set(behind[:2]) & _REMOVE_BEHIND
        and not {"vergessen", "fehlen"} & set(behind[:3])
    ):
        # Not across a list: "Spiegelei und nicht zu scharf" adds the egg.
        return False
    if (
        last in _REMOVE
        or (last == "mit" and before[-2:-1] == ["nichts"])
        or (last == "noch" and "weder" in before)
    ):
        # Right in front of the name it beats any add word ("kein Spiegelei
        # dazu", "weder Koriander noch Spiegelei").
        return False
    if last in _ADD_BEFORE or set(behind[:2]) & _ADD_BEHIND:
        return True
    if not weak and first in _ADD_NAME:
        # The name itself adds ("extra Gemüse").
        return True
    if weak or _removed(before) or _HEALTH.search(text[part_lo:part_hi]):
        return False
    if [w for w in before + behind if w not in _LIST_WORDS]:
        return True
    # A bare list part takes the reading of the part that opens its list,
    # over parts of one word: "Allergie: Huhn, Sesam, Erdnuss", not "Ohne
    # Koriander, gut durch, Spiegelei".
    for comma in reversed([m for m in commas if m.end() <= start]):
        head = max((m.end() for m in commas if m.end() <= comma.start()), default=lo)
        words = [
            w
            for w in _NOTE_TOKEN.findall(masked[head : comma.start()])
            if w not in _LIST_WORDS
        ]
        part = text[head : comma.start()]
        if _HEALTH.search(part) or _removes(part):
            return False
        if len(words) > 1:
            return True
        # One word is another item of the list ("Sesam").
    return True


def _removed(words: list[str]) -> bool:
    """Do `words`, read back from the name, reach a removal word over a list
    joined by "und" or "oder" ("ohne Spiegelei und", "nichts mit")?"""
    i = len(words) - 1
    while i >= 0:
        if words[i] in _REMOVE or (
            words[i] == "mit" and words[i - 1 : i] == ["nichts"]
        ):
            return True
        if words[i] not in _JOINERS:
            return False
        i -= 1
        if i >= 0 and words[i] not in _REMOVE | _JOINERS:
            # The item before the joiner.
            i -= 1
    return False


def _removes(text: str) -> bool:
    return bool(set(_NOTE_TOKEN.findall(text)) & _REMOVE)


def refusal(
    state: ConversationState,
    start: TurnStart,
    user_text: str,
    call: ToolCall,
    *,
    cart_sent: bool = False,
) -> ToolResult | None:
    """None lets the call through to `dispatch`; otherwise the failed result
    the model gets instead. `cart_sent`: the same answer carried a `cart`,
    which the core has taken by now."""
    if call.name == "get_item_details" and _states_an_allergy(user_text, call):
        return _STATED_ALLERGY
    if call.name == "confirm":
        if _may_confirm(state, start, user_text, call):
            return None
        # Without any draft "read it back first" points nowhere: a real model
        # then answered the guest's yes with a `confirm` of an id it made up,
        # turn after turn (eval run of 20.10.2026).
        return _CONFIRM if _readback_id(state) else _NO_DRAFT
    name, phone = _guest_details(call)
    if name is not None and not name_said(name, state.said_words):
        return _GUEST_NAME
    # A value that is no phone number ("unbekannt") is none either: it went
    # past this branch and the transfer was never tried (Codex PR #347).
    if not e164(phone) and _books_under_a_number(call):
        # The validation would only say "phone: Input should be a valid
        # string", and a real model sent `create_callback` without a number
        # four times in a row instead of asking for one, also on a line that
        # carried nothing but noise, where only the team can help (20.10.2026).
        # With a number in `slots` the general hint names it.
        nobody_known = call.name == "create_callback" and not state.slots.get("phone")
        return CALLBACK_WITHOUT_NUMBER if nobody_known else _GUEST_PHONE
    if phone is not None and not _phone_counts(state, phone):
        return _GUEST_PHONE
    if (
        call.name in ("check_slot", "create_reservation")
        and "party_size" in call.args
        and party_size_said(state, call.args["party_size"]) is False
    ):
        # The core books the size the guest said, not the model's (#1183).
        return _PARTY_SIZE
    if call.name == "draft_order":
        if not _all_known(state, call):
            return _ITEM
        if _names_a_gone_dish(state, _item_ids(call)):
            # Sent again without `cart`, the draft would only fetch the
            # domain's refusal a second time (#1184 deep review).
            return _DISH_GONE
        if cart_sent and not _drafts_the_cart(state, call):
            return _DRAFT_DIFFERS
        try:
            lines = cart_lines(call.args.get("items"))
        except ValidationError:
            # Left to the validation in dispatch, which names the field.
            return None
        if _note_orders_an_option(state, lines, call.args.get("note")):
            return _NOTE_OPTION
    return None


def _states_an_allergy(user_text: str, call: ToolCall) -> bool:
    """An allergen lookup on a guest sentence that names an allergy of their
    own and asks nothing ("Die 13, ich habe eine Erdnussallergie."). The
    allergy goes on the note for the kitchen whatever the dish contains (Maxi,
    27.10.2026, 15.11.2026); the lookup would find nothing maintained for most dishes and
    end the order with the team (L17), though the guest asked no question
    (real-model run of 27.10.2026). Refused only where no reading finds a
    question, clause by clause too: one may ask without naming the allergy
    ("Ich habe eine Nussallergie, ist die 13 okay für mich"), and the lookup
    is the safe side."""
    try:
        # Read as the tool reads it (`state.apply_tool_result`).
        asked = _FLAG.validate_python(call.args.get("allergen_question"))
    except ValidationError:
        return False
    return (
        asked
        and mentions_allergy(user_text)
        and not any(map(is_question, user_text.split(",")))
        and not asks_about_allergies(user_text)
    )


def _guest_details(call: ToolCall) -> tuple[Any, Any]:
    """Name and phone number a call books under, None for what it does not
    carry. A detail that is missing is left to the validation in dispatch,
    which names the field."""
    args = call.args
    if call.name == "create_reservation":
        return args.get("guest_name"), args.get("phone")
    if call.name == "create_callback":
        return None, args.get("phone")
    if call.name == "find_customer":
        # Only what the guest said: a name a model tries would read out who
        # stands behind the number (L12).
        return args.get("guest_name"), None
    customer = args.get("customer") if call.name == "draft_order" else None
    if isinstance(customer, dict):
        return customer.get("name"), customer.get("phone")
    return None, None


def _books_under_a_number(call: ToolCall) -> bool:
    """A call that cannot go through without a number. A `draft_order`
    without a `customer` object is left to the validation, which names it."""
    if call.name == "draft_order":
        return isinstance(call.args.get("customer"), dict)
    return call.name in ("create_reservation", "create_callback")


def _phone_counts(state: ConversationState, phone: Any) -> bool:
    """The number a call books under is the one the state holds: the caller
    ID, or the number the guest gave, which the core wrote there itself
    (`state.note_guest_details`). Any number known in the call is not enough:
    a guest who names another number than the one they call from is reached
    under that one (docs/05 §3), and a model that books under the caller ID
    all the same would go unnoticed, the number is not read back (Codex
    PR #244, P2 twice). Without a number in the state it must be one the
    guest said."""
    current = state.slots.get("phone")
    if current is not None:
        written = e164(phone)
        return bool(written) and written == e164(current)
    return number_known(phone, state.caller_phone, state.said_numbers)


def _drafts_the_cart(state: ConversationState, call: ToolCall) -> bool:
    """One answer, one order: with two in `cart` and one in the items of
    draft_order the draft would win, overwrite the cart and be read back with
    the wrong quantity (Codex PR #237, P2). Items in a wrong form are left to
    the validation in dispatch."""
    try:
        items = cart_lines(call.args.get("items"))
    except ValidationError:
        return True
    return same_order(items, state.cart)


_CONFIRM = ToolResult(ok=False, error_code="conflict", hint=HINT_CONFIRM)
_NO_DRAFT = ToolResult(ok=False, error_code="conflict", hint=HINT_NO_DRAFT)
# Public: the loop tries the team first on it (`loop.py`).
CALLBACK_WITHOUT_NUMBER = ToolResult(
    ok=False, error_code="invalid_input", hint=HINT_CALLBACK_PHONE
)
_ITEM = ToolResult(ok=False, error_code="invalid_input", hint=HINT_ITEM)
_CART_ITEM = ToolResult(ok=False, error_code="invalid_input", hint=HINT_CART_ITEM)
_CART_SOLD_OUT = ToolResult(ok=False, error_code="conflict", hint=HINT_CART_SOLD_OUT)
_DISH_GONE = ToolResult(ok=False, error_code="conflict", hint=HINT_DISH_GONE)
_CART_OPTION = ToolResult(ok=False, error_code="invalid_input", hint=HINT_CART_OPTION)
_NOTE_OPTION = ToolResult(ok=False, error_code="invalid_input", hint=HINT_NOTE_OPTION)
_DRAFT_DIFFERS = ToolResult(ok=False, error_code="conflict", hint=HINT_DRAFT_DIFFERS)
_GUEST_NAME = ToolResult(ok=False, error_code="invalid_input", hint=HINT_GUEST_NAME)
_GUEST_PHONE = ToolResult(ok=False, error_code="invalid_input", hint=HINT_GUEST_PHONE)
_PARTY_SIZE = ToolResult(ok=False, error_code="invalid_input", hint=HINT_PARTY_SIZE)
_NOT_BOOKED = ToolResult(ok=False, error_code="conflict", hint=HINT_NOT_BOOKED)
_LATE_READBACK = ToolResult(ok=False, error_code="conflict", hint=HINT_LATE_READBACK)
# The fixed sentences of an allergy turn (#798). The prompt gives the model
# all but the offer, which the core says itself (`loop.py`). Drafts for the
# legal check of the announcements (docs/09), like `SAY_ALLERGY_NOTE`. The
# noted sentence lives with the search, which says it too (re-exported here).
SAY_ASK_ALLERGY = "Worauf genau soll die Küche achten?"
# A later allergy whose dish is unclear ("Meine Frau verträgt keinen Sesam",
# #929, Maxi 24.11.2026).
SAY_ASK_ALLERGY_DISH = "Für welches Gericht soll die Küche darauf achten?"
# The same question when one sentence brought several dishes with an allergy
# and no ingredient ("Die 23 mit Allergie und die 13 mit Allergie.", docs/24):
# the core names all of them in front of it (`ask_for_the_dish`).
SAY_ASK_ALLERGY_FOR = "Zur {dishes}: " + SAY_ASK_ALLERGY
_ASK_ALLERGY_ANY_CASE = re.compile(re.escape(SAY_ASK_ALLERGY), re.IGNORECASE)
SAY_ALLERGENS_OFFER = (
    "Wenn ich für ein Gericht die Allergene nachsehen soll, nennen Sie mir bitte "
    "seine Nummer."
)
FIXED_ALLERGY_SAYS = (
    SAY_ALLERGY_NOTED,
    SAY_ASK_ALLERGY,
    SAY_ASK_ALLERGY_DISH,
    SAY_ALLERGY_SCOPE,
    SAY_ALLERGENS_OFFER,
)
HINT_ALLERGY_TURN = (
    "Abgelehnt: der Gast spricht in diesem Zug von einer Allergie oder einem "
    "Allergen, deinen eigenen Satz hört er hier nicht. Fragt er, was in einem "
    "Gericht ist: such es und lies es mit get_item_details, den Satz sagt der "
    "Kern. Ist es ein Wunsch zu einem Gericht: schreib ihn als `note` der "
    "Position in den `cart`. Nennt er seine Allergie: notiere sie als "
    "WICHTIG-Hinweis und sag nur „" + SAY_ALLERGY_NOTED + "“ Ist unklar, worauf "
    "die Küche achten soll, sag nur „" + SAY_ASK_ALLERGY + "“, die Gerichte "
    "davor nennt der Kern. Sind dazu "
    "mehrere Gerichte im Spiel, im Satz oder im `cart`: notiere sie noch nicht "
    "und frag nur „" + SAY_ALLERGY_SCOPE + "“"
)
# The model never speaks a denial ("ohne Erdnüsse", #1022, Maxi 27.11.2026):
# the hints say so, so a wish goes into the `cart`, whose line the core says.
_DENIAL_HINT = (
    " Ein Allergen mit „ohne“, „kein“, „nicht“, „weder“ oder „frei von“ sagst "
    "du nie selbst. Wünscht der Gast es für eine Position, schreib es als "
    "`note` an diese Position im `cart`, vorlesen tut es der Kern; fragt er, "
    "ob etwas enthalten ist, lies es mit get_item_details."
)
HINT_UNLICENSED_ALLERGEN = (
    "Abgelehnt: dein Satz nennt ein Allergen, das weder die Karte in diesem Zug "
    "noch die Bestellung nennt, oder verneint eines. Was in einem Gericht ist "
    "und ob es für den Gast passt, sagt nur der Kern: lies es mit "
    "get_item_details." + _DENIAL_HINT
)
# Row 6 in a call where the guest named an allergy (`sticky`): the retry may
# say only core sentences (`loop.py`), so the hint names them.
HINT_ALLERGY_CALL = (
    "Abgelehnt: dein Satz nennt ein Allergen, das weder die Karte in diesem Zug "
    "noch die Bestellung nennt, oder verneint eines, und der Gast hat in diesem "
    "Gespräch eine Allergie genannt: deinen eigenen Satz hört er jetzt nicht. "
    "Was in einem Gericht ist, sagt nur der Kern: lies es mit get_item_details. "
    "Sonst sag nur „" + SAY_ALLERGY_NOTED + "“" + _DENIAL_HINT
)
# In the same call a sentence about a dish of the call, with no order step in
# the turn (`about_a_dish`, #928): "Bei Ihrer Allergie ist die 13 kein
# Problem" promises without an allergen noun.
HINT_ALLERGY_DISH = (
    "Abgelehnt: der Gast hat in diesem Gespräch eine Allergie genannt, und dein "
    "Satz spricht von einem Gericht: deinen eigenen Satz hört er jetzt nicht. "
    "Nimmt der Gast ein Gericht, schreib es in den `cart`. Fragt er nach dem "
    "Preis, nenn den Preis aus search_menu in diesem Zug: den Satz sagt dann der "
    "Kern. Den `say` eines Werkzeugs aus diesem Zug darfst du wörtlich sagen. Nur "
    "wenn er wissen will, was in einem Gericht ist oder ob es für ihn passt: lies "
    "es mit get_item_details, den Satz sagt der Kern. Sonst sag nur „"
    + SAY_ALLERGY_NOTED
    + "“"
)
ALLERGY_TURN = ToolResult(ok=False, error_code="invalid_input", hint=HINT_ALLERGY_TURN)
ALLERGY_DISH = ToolResult(ok=False, error_code="invalid_input", hint=HINT_ALLERGY_DISH)
UNLICENSED_ALLERGEN = ToolResult(
    ok=False, error_code="invalid_input", hint=HINT_UNLICENSED_ALLERGEN
)
ALLERGY_CALL = ToolResult(ok=False, error_code="invalid_input", hint=HINT_ALLERGY_CALL)
# Words about allergens no code licenses: only the core speaks of a dish's
# allergens or of who may eat it ("Die 13 hat keine Allergene", "für
# Allergiker geeignet"). The guest's own allergy ("Ihre Allergie") is no such
# word.
_ALLERGEN_TALK = re.compile(r"allergen|allergiker", re.IGNORECASE)
# The model's words for the guest's allergy that the guest's readers leave
# out on purpose ("gut verträglich", "worauf Sie reagieren", "Was Sie meiden
# müssen") (deep review of #997).
_ALLERGY_TALK = re.compile(
    r"allerg|vertr(?:ä|ae|a)g|reagier|intoleran|\bmeiden\b", re.IGNORECASE
)
# The letter coeliac disease names in a note ("Zöliakie, ohne Gluten").
_GLUTEN = allergens_named("Gluten")
_WORDS = re.compile(r"\w")


@dataclass
class AllergenTurn:
    """Where an allergen word of one guest turn can come from (#798): the
    guest's sentence, the menu text the turn's tools delivered, and the order
    text the core accepted in this turn. Built by the loop while the tools
    run; no database access and never sent to the model.

    The core reads no German grammar for it, but for a negation word next to
    an allergen (`denials`, #1022, Maxi 27.11.2026): a turn is open when the guest
    speaks of an allergy or of allergens, or names an allergen that neither
    that menu text nor a changed order line explains (`is_open`). In an open
    turn the guest hears only sentences the core wrote; in every other turn
    the model's sentence is spoken when each allergen word in it is licensed
    (`unlicensed`) and, in a call where the guest named an allergy, when it
    speaks of no dish of the call (`about_a_dish`, #928)."""

    # The allergen letters the guest's sentence names, without the sentences
    # that only deny an allergy and without the names of dishes the call
    # found (`_guest_words`, `_without_dish_names`).
    guest_codes: frozenset[str]
    # The guest speaks of an allergy (`loop._note_allergy_said` kept the
    # sentence) or of allergens.
    speaks: bool
    # An allergen question was left open by the turn before
    # (`ConversationState.allergen_question_open`).
    pending: bool
    # The allergen letters the turn before left unexplained
    # (`ConversationState.allergen_question_codes`).
    asked_before: frozenset[str]
    # The order as it stood when the guest began to speak.
    cart_at_start: list[dict[str, Any]]
    # The allergen letters of the dish, option and description names the
    # turn's searches and lookups delivered. Never the search's `wish` (the
    # model's query words) nor a lookup's `allergens`: those only the core's
    # table sentence speaks.
    menu_codes: set[str] = field(default_factory=set)
    # The same letters by the dish that delivered them, by its id: a word in
    # a clause that names a dish is licensed by that dish's text only.
    dish_codes: dict[str, set[str]] = field(default_factory=dict)
    # The notes of the drafts made in this turn.
    draft_notes: list[str] = field(default_factory=list)
    # The tools' sentences of this turn, core strings the model may repeat.
    tool_says: list[str] = field(default_factory=list)
    # Every dish a lookup that worked delivered in this turn, by its id.
    looked_up: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Every hit this turn's searches without a wish delivered, by its id: the
    # database's price for `price_says` (#928).
    found: dict[str, dict[str, Any]] = field(default_factory=dict)
    # The dishes a search of this turn delivered with a wish ("die 47 mit
    # Huhn"): their price is not the card's, whatever other search found them.
    wished: set[str] = field(default_factory=set)
    # The searches' sentences among `tool_says` (`about_a_dish`).
    search_says: list[str] = field(default_factory=list)
    # The `tool_says` that tell the guest something: all but a search's repeat
    # of what it understood (`_echoes`).
    answers: list[str] = field(default_factory=list)
    # A draft of this turn noted the guest's health.
    noted_in_draft: bool = False
    # A search hit or a lookup in this turn.
    dish_touched: bool = False
    # A draft (`draft_order`, `create_reservation`) went through in this turn.
    drafted: bool = False
    # A search's sentence whose wish speaks of an allergen, with the wish's
    # words: only those are the model's to `denials`, the rest ("Den Wunsch
    # „...“ kann ich leider nicht anbieten.") is the core's (#1022).
    wish_echoes: list[tuple[str, str]] = field(default_factory=list)


def begin_allergen_turn(
    state: ConversationState,
    user_text: str,
    *,
    kept: bool,
    pending: bool | None = None,
    asked_before: frozenset[str] | None = None,
) -> AllergenTurn:
    """Call once per guest turn, before the model. `kept`: the guest's
    sentence speaks of their health (`loop._note_allergy_said`); `pending`
    and `asked_before`: what the turn before left open, read from the state
    when not given."""
    said = _guest_words(user_text)
    # A kept sentence speaks of an allergy by an allergy word or coeliac
    # disease outside a denial, or it is the answer to the model's question
    # (no health word at all). "Wir wollen die Stoßzeit meiden" and "die 13,
    # ich habe keine Erdnussallergie" are kept for the safety net and speak
    # of none (#798); a health word with an allergen opens by its letter.
    speaks = "allergen" in user_text.lower() or (
        kept
        and (
            mentions_allergy(said)
            or names_coeliac(said)
            or not speaks_of_health(user_text)
        )
    )
    # A dish the call found, named by the guest, is that dish and no
    # allergen question: "Wie lange dauern die Nudeln mit Garnelen?" (deep
    # review of #860, P1). A name made of allergen words only stays.
    codes = allergens_named(_without_dish_names(state, said, plain_only=True))
    # What the guest named stays licensed for the notes of the call: the
    # draft turns later carries "ohne Erdnüsse" (`_note_licence`).
    state.allergens_said = sorted(set(state.allergens_said) | codes)
    return AllergenTurn(
        guest_codes=frozenset(codes),
        speaks=speaks,
        pending=state.allergen_question_open if pending is None else pending,
        asked_before=frozenset(state.allergen_question_codes)
        if asked_before is None
        else asked_before,
        cart_at_start=[dict(line) for line in state.cart],
    )


def _guest_words(text: str) -> str:
    """The guest's sentence without what only denies an allergy, read clause
    by clause: "Ich habe keine Nussallergie, ist in der 13 Sesam?" keeps the
    sesame (deep review of #860, P1). By punctuation, not by telling a
    question from a statement (AGENTS.md, Codex review of #860).
    shortcut: a denial with its list after a comma ("keine Allergie gegen
    Erdnüsse, Sesam und Milch") keeps the list; the turn opens and the
    model's sentence goes back, nothing false is said."""
    return " ".join(
        said
        for sentence in SENTENCE.split(text)
        for clause in sentence.split(",")
        for said in _not_denied(clause)
    )


def note_tool(
    turn: AllergenTurn, name: str, result: ToolResult, args: dict[str, Any]
) -> None:
    """Records what a tool that ran in this turn delivered."""
    data = result.data or {}
    _note_say(turn, name, result.say, data)
    if not result.ok:
        return
    if name == "search_menu":
        positions = data.get("match_type") == "positions"
        parts = data.get("positions") if positions else [data]
        for part in parts or []:
            if positions:
                # A part's own sentence: the candidates of an unclear part,
                # sold out, not on the card (Codex review of #928).
                _note_say(turn, name, part.get("say"), part)
            for hit in part.get("results") or []:
                turn.dish_touched = True
                item_id = str(hit.get("menu_item_id"))
                if part.get("wish"):
                    # Asked with a wish ("die 47 mit Huhn") the dish costs
                    # other than the hit's price (#928, Codex review).
                    turn.wished.add(item_id)
                else:
                    turn.found[item_id] = hit
                _menu_text(turn, hit, _codes(hit.get("name"), *_option_names(hit)))
    elif name == "get_item_details":
        turn.dish_touched = True
        turn.looked_up[str(data["menu_item_id"])] = data
        _menu_text(
            turn,
            data,
            _codes(data.get("name"), data.get("description"), *_option_names(data)),
        )
    elif name in NOTED and data.get("status", "draft") == "draft":
        turn.drafted = True
        note = args.get("note")
        if isinstance(note, str):
            turn.draft_notes.append(note)
            turn.noted_in_draft = turn.noted_in_draft or bool(
                HEALTH_NOTE_RE.search(note)
            )


def _note_say(
    turn: AllergenTurn, name: str, said: str | None, data: dict[str, Any]
) -> None:
    """A tool's sentence is a core string the model may repeat, unless it
    carries the model's words of an allergen wish; all but a search's echo
    tell the guest something (`AllergenTurn.answers`)."""
    if not said:
        return
    if name == "search_menu" and _allergen_wish(data):
        turn.wish_echoes.append((said, _wish_words(data)))
        return
    turn.tool_says.append(said)
    if name == "search_menu":
        turn.search_says.append(said)
        if _echoes(data):
            return
    turn.answers.append(said)


def _echoes(data: dict[str, Any]) -> bool:
    """Does a search's sentence repeat what it understood ("Notiert: Nummer
    13.", several parts of an order)? Alone after "Kann ich die 13 essen?" it
    sounds like a yes (deep review of #928). A sold-out or unclear hit has a
    sentence of its own."""
    results = data.get("results") or []
    return data.get("match_type") == "positions" or (
        data.get("match_type") in CLEAR_MATCHES
        and bool(results)
        and not results[0].get("sold_out")
    )


def _allergen_wish(data: dict[str, Any]) -> bool:
    """Does the search's wish speak of an allergen? search_menu repeats the
    wish of the model's query in its `say` ("Nummer 13, ohne Erdnüsse"):
    those are the model's words, no core string (deep review of #860, P1)."""
    text = _wish_words(data)
    return bool(allergens_named(text) or _ALLERGEN_TALK.search(text))


def _wish_words(data: dict[str, Any]) -> str:
    """The words of the wishes of a search and its parts."""
    parts = [data, *(data.get("positions") or [])]
    wishes = [p.get("wish") for p in parts if isinstance(p, dict)]
    return " ".join(
        str(wish.get(key) or "")
        for wish in wishes
        if isinstance(wish, dict)
        for key in ("text", "note")
    )


def _menu_text(turn: AllergenTurn, dish: dict[str, Any], codes: set[str]) -> None:
    turn.menu_codes |= codes
    turn.dish_codes.setdefault(str(dish.get("menu_item_id")), set()).update(codes)


def _option_names(dish: dict[str, Any]) -> list[Any]:
    return [
        option.get("name")
        for group in dish.get("option_groups") or []
        for option in group.get("options") or []
        if isinstance(option, dict)
    ]


def _wish_codes(*notes: Any) -> set[str]:
    """The allergen letters of the notes that are wishes ("ohne Erdnüsse").
    A note about the guest's health ("WICHTIG !!! Kunde ist allergisch auf
    Erdnüsse") is no order text: it names what the guest reacts to, never
    what a dish holds, and licenses nothing (review of #798, P1)."""
    return _codes(
        *(n for n in notes if isinstance(n, str) and not HEALTH_NOTE_RE.search(n))
    )


def _codes(*texts: Any) -> set[str]:
    return allergens_named(" ".join(t for t in texts if isinstance(t, str)))


def order_changed(turn: AllergenTurn, state: ConversationState) -> bool:
    """The order changed in this turn: the cart differs from the one at its
    start, or a draft went through."""
    return turn.drafted or not same_order(state.cart, turn.cart_at_start)


# Slots that only a delivery or a table fills.
_NOT_A_PICKUP = ADDRESS_SLOTS | {"party_size", "reserved_for"}


def late_read_back(
    turn: AllergenTurn,
    state: ConversationState,
    say: str,
    *,
    asked_tools: bool,
    answers_gone_dish: bool = False,
) -> ToolResult | None:
    """The failed result for a question the model asks where the core wants
    the draft read back; None lets it through. With the pickup's dishes in
    the cart, every mandatory option chosen, the guest's name and number in
    `slots` and no draft, the next step is `draft_order` (prompt flow 3). A
    real model asked "Soll ich die Bestellung so aufgeben?" there instead, and
    the read-back came one turn late; 22 of its 39 false handovers ended so,
    and a prompt line changed none of them (Qwen4 race, 10.12.2026).

    Keyed on the state, not on the model's words (Maxi: keep it simple): any
    sentence that asks something is refused once. Left alone: a turn that
    called a tool or had its `cart` refused (`asked_tools`: a guest question
    answered from the database, a wish the core turned down), changed the
    order (the guest is still adding dishes), names an allergen, speaks of an
    allergy or leaves an allergen question open (the core's own questions;
    the loop also spares a sentence about the guest's health, `kept`),
    answers the question about a dish the domain refused as gone
    (`answers_gone_dish`: the guest may want something else for it, #1184
    deep review), shows
    a delivery or a table the intent did not catch (an address, a stored
    customer, a party size or time, a table draft), and every call once a
    draft exists or the call is closing (`CLOSING_STAGES`).

    shortcut: pickups only; a delivery also needs its address and zone, which
    `slots` does not prove complete (`find_customer`). Widen it when the call
    log shows late read-backs on deliveries."""
    if (
        "?" not in say
        or asked_tools
        or answers_gone_dish
        or state.intent != "pickup"
        or not state.cart
        or state.readback is not None
        or state.stage in CLOSING_STAGES
        or not state.slots.get("guest_name")
        or not e164(state.slots.get("phone"))
        or turn.speaks
        or turn.pending
        or bool(turn.guest_codes)
        or state.allergen_question_open
        or order_changed(turn, state)
        # A delivery or a table `intent` missed (`note_intent` keeps a pickup):
        # its questions come before any draft.
        or state.customer is not None
        or bool(state.slots.keys() & _NOT_A_PICKUP)
        or state.reservation_id is not None
        or state.table_heard is not None
    ):
        return None
    if any("open" in line for line in state.to_prompt_json().get("cart", [])):
        # A mandatory option is the guest's choice, asked before the draft.
        return None
    return _LATE_READBACK


def _changed_lines(
    turn: AllergenTurn, state: ConversationState
) -> list[dict[str, Any]]:
    """The lines of the order that were not in it at the start of the turn,
    a changed note or option included."""
    # Read as `same_order` reads them: an old line sent again with its
    # options in another order is no change (deep review of #860, P1).
    before = [line_key(line) for line in turn.cart_at_start]
    changed = []
    for line in state.cart:
        key = line_key(line)
        if key in before:
            before.remove(key)
        else:
            changed.append(line)
    return changed


def _line_texts(state: ConversationState, line: dict[str, Any]) -> list[str]:
    """The dish name of a line and the names of its options."""
    name = state.seen_items.get(line["menu_item_id"], {}).get("name")
    return [name, *(option.get("name") for option in line.get("options", []))]


def _order_codes(
    turn: AllergenTurn, state: ConversationState, *, health: bool = False
) -> set[str]:
    """The allergen letters of the order text the core accepted in this turn:
    the dish, options and note of each changed line, the notes of a draft.
    `health`: a note about the guest's health counts too. It takes up the
    guest's own word (`_unexplained`), but never licenses a word of the
    model (`_wish_codes`, review of #798, P1). A wish note licenses only what
    the guest named in this turn: the model's own "ohne Erdnüsse" licenses
    no "Die 13 hat keine Erdnüsse" (deep review of #860, P1)."""
    changed = _changed_lines(turn, state)
    notes = [*turn.draft_notes, *(line.get("note") for line in changed)]
    return _codes(*(text for line in changed for text in _line_texts(state, line))) | (
        _codes(*notes) if health else _wish_codes(*notes) & turn.guest_codes
    )


def _noted(turn: AllergenTurn, state: ConversationState) -> bool:
    """The guest's health went onto a note in this turn."""
    return turn.noted_in_draft or any(
        HEALTH_NOTE_RE.search(line.get("note") or "")
        for line in _changed_lines(turn, state)
    )


def _unexplained(turn: AllergenTurn, state: ConversationState) -> bool:
    """The guest named an allergen that neither the menu text of this turn
    nor a changed order line explains."""
    return bool(unexplained_codes(turn, state))


def reacts_to(said: str, *, denied: bool = False) -> frozenset[str]:
    """What a guest's sentence names as what someone reacts to: the allergen
    letters, coeliac disease and the ingredient the wish parser reads
    ("Tomatenallergie", "allergisch gegen Kiwi"), read in each sentence from
    its first part that speaks of health on ("Ich habe eine Allergie, gegen
    Erdnüsse."): "Die Pizza mit Käse, ich habe eine Allergie." and "Ist da
    Erdnuss drin?" name nothing, nor does "Ich habe eine Allergie." (ledger
    #764 review). `denied`: also the parts that only deny ("Nein, keine
    Nussallergie."), left out otherwise.
    shortcut: an allergen in a dish after the health part ("Ich habe eine
    Allergie, die 13 mit Käse") counts too, the safe side."""
    found: set[str] = set()
    for sentence in SENTENCE.split(said):
        health = False
        for clause in sentence.split(","):
            for part in [clause] if denied else _not_denied(clause):
                health = health or speaks_of_health(part)
                if not health:
                    continue
                found.update(allergens_named(part))
                if names_coeliac(part):
                    found.add("zöliakie")
                if ingredient := _ingredient(part):
                    found.add(ingredient.casefold())
    return frozenset(found)


def sticky(state: ConversationState) -> bool:
    """The call keeps speaking of allergies: the guest named one
    (`allergy_named`), or the last sentence the guest heard was the core's
    table sentence."""
    return allergy_named(state) or (state.last_said or "").startswith(
        SAY_ALLERGENS_LEAD
    )


def allergy_named(state: ConversationState) -> bool:
    """The guest named an allergy in this call: an allergy word, coeliac
    disease or an allergen in a kept sentence; not every sentence the safety
    net keeps, "die Stoßzeit meiden" is none (#798)."""
    # A denial the safety net keeps ("Haben Sie Pizza? Ich habe keine
    # Allergie.") speaks of none, as in `begin_allergen_turn` (Codex review
    # of #860, P1).
    kept = (_guest_words(said) for said in state.allergy_said)
    return any(
        mentions_allergy(said) or names_coeliac(said) or allergens_named(said)
        for said in kept
    )


def is_open(turn: AllergenTurn, state: ConversationState) -> bool:
    """Does the guest's turn ask for allergen words only the core may say?
    The guest speaks of an allergy or of allergens; names an allergen the
    turn's menu text and changed order do not explain; or, with the order
    unchanged, a question was pending and a dish was touched, or the call is
    sticky and a dish was looked up (#798)."""
    if turn.speaks or _unexplained(turn, state):
        return True
    if order_changed(turn, state):
        return False
    return (turn.pending and turn.dish_touched) or (
        sticky(state) and bool(turn.looked_up)
    )


def _without_core(turn: AllergenTurn, state: ConversationState, say: str) -> str:
    """`say` without the sentences the core wrote: the read-back, the
    booking, the tools' sentences of this turn, the fixed sentences (the
    question with its dishes before the bare one), and the table sentence the
    guest heard last."""
    rest = say
    last = state.last_said or ""
    table = last if last.startswith(SAY_ALLERGENS_LEAD) else None
    for own in (
        *read_back_parts(state.readback),
        state.booking_say,
        table,
        *turn.tool_says,
        named_allergy_question(state),
        *FIXED_ALLERGY_SAYS,
    ):
        if own:
            # Any case: the core says "Nummer S12", the model's hits carry
            # "s12", and a copy with the stored form is still the core's (#987).
            rest = re.sub(re.escape(own), " ", rest, flags=re.IGNORECASE)
    return rest


def core_only(turn: AllergenTurn, state: ConversationState, say: str) -> bool:
    """Is `say` made of sentences the core wrote and nothing else (row 2)?"""
    return _WORDS.search(_without_core(turn, state, say)) is None


# A sentence with its end mark.
WHOLE_SENTENCE = re.compile(r"[^.!?]+[.!?]*")


def without_allergen_sentences(
    turn: AllergenTurn, state: ConversationState, say: str
) -> tuple[str, ToolResult | None]:
    """Kitchen notes only (`settings.allergen_answers` off, Maxi 01.12.2026):
    `say` without each sentence of the model's own words that states
    something about allergens: a promise (`allergen_claim`), an allergen
    outside the names of the dishes the call found ("Nein, da ist keine
    Erdnuss drin."), or an allergy ("Bei Ihrer Allergie ist die 13 kein
    Problem."). Its questions stay ("Möchten Sie normale oder glutenfreie
    Nudeln?"), and so do the core's sentences (read-back, booking, the tools'
    and the fixed ones but the offer to look allergens up). The first dropped
    sentence becomes `SAY_ALLERGY_NOTED`, once, the others keep their order.
    Returns the sentence to say and the refusal for the log, None when
    nothing was dropped.
    shortcut: a promise worded as a question passes, and so does an option
    name of a dish the call found stated of another dish ("Die 13 enthält
    Garnelen"); with a negation word the options and the names made of
    allergens alone count ("keine Garnelen"). More when the call log shows it."""
    core = sorted(
        {
            own
            for own in (
                *read_back_parts(state.readback),
                state.booking_say,
                *turn.tool_says,
                named_allergy_question(state),
                *FIXED_ALLERGY_SAYS,
            )
            if own and own != SAY_ALLERGENS_OFFER
        },
        key=len,
        reverse=True,
    )
    pattern = "|".join(re.escape(own) for own in core)
    parts = re.split(f"({pattern})", say, flags=re.IGNORECASE)
    said: list[str | None] = []
    refused = None
    for at, part in enumerate(parts):
        # Odd parts are the core's sentences the split kept.
        for sentence in [part] if at % 2 else WHOLE_SENTENCE.findall(part):
            if at % 2 or not _states_allergens(state, sentence):
                said.append(sentence.strip())
            elif refused is None:
                refused = ALLERGEN_CLAIM
                said.append(None)
    if refused is None:
        return say, None
    noted = None if SAY_ALLERGY_NOTED in said else SAY_ALLERGY_NOTED
    return " ".join(s for s in (noted if s is None else s for s in said) if s), refused


# Everyday words for shellfish, molluscs, fish, egg and milk that no allergen
# name of `pos_convert` holds (#1130, finding 2). They count only in a sentence
# that says a dish holds none ("Da sind keine Muscheln drin", "Die Pizza hat
# keinen Mozzarella"): plain menu talk ("Lachs haben wir leider nicht") and a
# guest's name ("Danke, Herr Hummer") stay the model's.
# shortcut: a closed word list, add a word when the call log shows it.
_EVERYDAY_ALLERGEN = re.compile(
    r"\b(?:muschel|auster(?!npilz)|calamar|kalmar|oktopus|pulpo|shrimp|scampi"
    r"|gambas|hummer|languste|meeresfr(?:ü|ue)cht|lachs|forelle|sardelle"
    r"|sardine|anchovi|kabeljau|eigelb|spiegelei|r(?:ü|ue)hrei|butter|joghurt"
    r"|jogurt|quark|schmand|mozzarella|parmesan|feta|gouda)",
    re.IGNORECASE,
)
_HOLDS_NONE = re.compile(r"\bkein\w*\b", re.IGNORECASE)
_HOLDS = re.compile(r"\b(?:drin|enth(?:ä|ae)lt|enthalten|hat)\b", re.IGNORECASE)


def _states_allergens(state: ConversationState, sentence: str) -> bool:
    """Does one sentence of the model's own words state something about
    allergens (`without_allergen_sentences`)?"""
    if sentence.rstrip().endswith("?"):
        return False
    if allergen_claim(state, sentence, additives=False):
        return True
    negated = _CLAIMED_ABSENCE.search(sentence) is not None
    rest = _without_dish_names(state, sentence, plain_only=negated, options=not negated)
    if names_an_allergen(rest) or "allerg" in rest.lower():
        return True
    return bool(
        _HOLDS_NONE.search(rest)
        and _HOLDS.search(rest)
        and _EVERYDAY_ALLERGEN.search(rest)
    )


def about_a_dish(
    turn: AllergenTurn, state: ConversationState, say: str, *, changed: bool
) -> bool:
    """Is `say` a sentence of the model about a dish of the call that goes
    core-only in a call about an allergy (#928, Maxi: option B)? Its own words
    name a dish, or speak with a search's sentence that does ("Nummer 13,
    sehr gern. Ja, die können Sie essen."), and the turn took no order step;
    with an order step only when its own words speak of the allergy too ("Bei
    Ihrer Allergie ist die 13 kein Problem", next to the `cart` the model
    writes for every dish a search found clearly) (deep review of #928), in
    the words the retry is held for ("gut verträglich", deep review of
    #997)."""
    own = _without_core(turn, state, say)
    if _WORDS.search(own) is None:
        return False
    if not _dishes_said(state, _with_search_says(turn, say, own)):
        return False
    return not changed or _allergy_words(own)


def _allergy_words(own: str) -> bool:
    """Do the model's own words speak of the guest's allergy: an allergy word
    the guest's readers know, coeliac disease, or a word of tolerance they
    leave out (`_ALLERGY_TALK`)?"""
    return bool(
        mentions_allergy(own) or names_coeliac(own) or _ALLERGY_TALK.search(own)
    )


def speaks_of_the_allergy(
    turn: AllergenTurn, state: ConversationState, say: str
) -> bool:
    """Do the model's own words of `say` speak of the guest's allergy: a word
    of it ("Bei Ihrer Allergie ...", "Was Sie meiden müssen ...", "gut
    verträglich"), or an allergen (`own_allergens`: "Ja, die ist ohne
    Erdnüsse") that the order text of the turn does not name? Holds a retry
    after a refusal for a dish again (#928, Maxi: R1). An allergen the order
    step names is the dish read back ("die 47 mit Erdnuss" next to that
    line), checked by `unlicensed` as in a first answer (deep review of
    #997)."""
    if _allergy_words(_without_core(turn, state, say)):
        return True
    return bool(own_allergens(turn, state, say) - _order_codes(turn, state))


def own_allergens(turn: AllergenTurn, state: ConversationState, say: str) -> set[str]:
    """The allergen letters the model's own words of `say` name outside a
    whole dish name, licensed or not. `unlicensed` licenses one by the dish's
    own text or, in a sentence without a dish, by the whole turn's menu text:
    the 47's option "Erdnuss" licensed "Ja, die ist ohne Erdnüsse" as the
    retry of a refusal for the dish alone (deep review of #997); since #1022
    a denial is held anywhere (`denials`).
    shortcut: an option name counts ("die 47 mit Erdnuss"), so a refused
    sentence that names one keeps the strict retry of before R1."""
    return allergens_named(_without_dish_names(state, _without_core(turn, state, say)))


def states_a_price(turn: AllergenTurn, state: ConversationState, say: str) -> bool:
    """Do the model's own words of `say` state a price: the answer to a price
    question (Maxi: option B2), read on the model's sentence, not the guest's
    (deep review of #928: a suitability promise gets no price)."""
    return _AMOUNT.search(_without_core(turn, state, say)) is not None


def price_says(turn: AllergenTurn, state: ConversationState, say: str) -> list[str]:
    """The core's sentence for each dish `say` names that this turn's search
    found without a wish: its price from the hit, which is the database
    (rule 1), or that it is sold out. What the guest hears in place of a
    refused sentence that states a price (#928, Maxi: option B2).
    shortcut: the base price without options, as the card prints it; a dish
    any search of the turn delivered with a wish ("die 47 mit Huhn") is left
    out, its own sentence names the difference."""
    own = _without_core(turn, state, say)
    named = _dishes_said(state, _with_search_says(turn, say, own))
    return [
        _price_say(hit)
        for item_id, hit in turn.found.items()
        if item_id in named
        and item_id not in turn.wished
        and isinstance(hit.get("price_cents"), int)
    ]


def _price_say(hit: dict[str, Any]) -> str:
    name, number = hit.get("name"), hit.get("number")
    dish = f"Die {spoken_card(number)}, {name}," if number else str(name)
    if hit.get("sold_out"):
        return f"{dish} ist heute leider aus."
    # "kostet einen Euro 50": `spoken_euro` writes a lone 1 as "ein".
    price = re.sub(r"^ein\b", "einen", spoken_euro(hit["price_cents"]))
    return f"{dish} kostet {price}."


# A price in the model's own words (`states_a_price`).
_AMOUNT = re.compile(r"\b(?:euro|eur|cent)\b|€", re.IGNORECASE)
# Prices, times and dates are no card number ("11,90", "19:30", "24.11.").
_FIGURES = re.compile(r"\d+(?:[.,:]\d+)+\.?")


def _with_search_says(turn: AllergenTurn, say: str, own: str) -> str:
    """The model's own words with the sentences of this turn's searches that
    `say` carries: an echo names the dish a pronoun after it speaks of."""
    # Any case, as `_without_core` removes it: "Nummer s12" copies "Nummer S12".
    lowered = say.lower()
    return " ".join(
        [own, *(said for said in turn.search_says if said.lower() in lowered)]
    )


def _dishes_said(
    state: ConversationState, text: str, *, short: bool = True
) -> set[str]:
    """The dishes of the call `text` names, read as the guest's words are: a
    card number also as a number word or without its leading zeros ("die
    Dreizehn", "013"), a whole name also without its count ("Frühlingsrollen
    (4 Stück)") (deep review of #928). Prices, times and dates name none.
    shortcut: a card number with a letter said apart ("35 A") and other
    numbers (an address, a party size) are read as said; a dish named by a
    word of its name only is missed (docs/24). `short`: also a name
    without its filler words ("Garnelen" for "Gebratene Garnelen")."""
    text = _FIGURES.sub(" ", text)
    numbers = {str(n) for n in find_numbers(text)}
    lowered = text.lower()
    said = set()
    for item_id, seen in state.seen_items.items():
        number, name = seen.get("number"), seen.get("name")
        bare = normalize_query(name) if short and isinstance(name, str) else ""
        if (
            _names_it(text, seen)
            or (isinstance(number, str) and canonical_card(number) in numbers)
            or (bare and re.search(rf"(?<!\w){re.escape(bare)}(?!\w)", lowered))
        ):
            said.add(item_id)
    return said


def unlicensed(turn: AllergenTurn, state: ConversationState, say: str) -> set[str]:
    """The allergen words of the model's sentence that nothing of this turn
    licenses (rows 5 and 6), as letters, "allergen" for a word about
    allergens no letter licenses. Licensed: a letter of the turn's menu text,
    of the dish and option names of the order, or of the order text accepted
    in this turn; in a clause that names a dish of the call (card number or
    whole name), only that dish's own text and lines license, every named
    dish for itself, so the option "Erdnuss" of the 47 licenses no "die 13
    hat Erdnusssauce" nor "die 47 und die 13 enthalten Erdnüsse".
    shortcut: a sentence about two dishes that is true of one ("Die 47 mit
    Erdnusssauce und die 13 sind notiert") goes back once. Whole dish
    names the search delivered in this call are menu data and are left out
    ("Erdnuss-Curry"). A denial licenses nothing (`denials`, #1022).
    A clause that names no dish speaks of the dishes its sentence names, or
    else of those the sentence before it named: "Die 13? Nein, Erdnüsse
    sind drin." and "Bei der 47 und der 13: Erdnüsse." (deep review of
    #860, P1).
    shortcut: a sentence that names no dish while none before it did ("Sie
    hat Erdnusssauce dabei.") is licensed by the whole turn; the residual R1
    of the design."""
    rest = _without_core(turn, state, say)
    changed = _changed_lines(turn, state)
    words: set[str] = set()
    before: set[str] = set()
    for sentence in re.split(r"[.!?]+", rest):
        clauses = [(c, _dishes_named(state, c)) for c in re.split(r"[,;:]+", sentence)]
        before = set().union(*(own for _, own in clauses)) or before
        for clause, own in clauses:
            named = own or before
            if len(named) < 2:
                # A whole dish name is menu data in a clause about that dish
                # alone. Next to another dish it is checked like any word: a
                # seen "Milch" or "Erdnusssauce" licenses no "die 13 enthält
                # keine Milch" (Codex review of #860, P1).
                clause = _without_dish_names(state, clause)
            words |= allergens_named(clause) - _licence(turn, state, changed, named)
            if _ALLERGEN_TALK.search(clause):
                words.add("allergen")
    return words | denials(turn, state, say)


# The words that deny an allergen (#1022, Maxi 27.11.2026: the model never
# speaks a denial, an exception to "no German grammar" of #798). The test is
# scope-free and monotone: the model's own words of a turn that hold one of
# them and an allergen are held, whatever the negation speaks of, so no added
# word can let them through ("die 47 mit Erdnuss, ohne Koriander" is held
# too; the core says the line instead, `wish_says`). One scope for all its
# sentences: "Erdnüsse? Keine.", "in der Nr. 47 nicht drin" (deep review of
# #1065). A stock phrase that is a clause of its own ("Kein Problem, ...",
# "ohne Weiteres") denies nothing; "Erdnüsse sind da kein Problem" does.
# shortcut: closed lists; "Erdnüsse weglassen" is missed, add the wording
# when the call log shows it.
_NEGATION = re.compile(r"\b(?:ohne|kein\w*|weder|frei\s+von|nicht\w*)\b", re.IGNORECASE)
_STOCK = re.compile(
    r"(?:^|(?<=[,;:.!?]))\s*kein(?:e|en)?\s+(?:problem|sorge|thema|ursache|frage"
    r"|angst)\s*(?=[,;:.!?]|$)|\bohne\s+weiteres\b",
    re.IGNORECASE,
)
# An offered variant ("mit oder ohne Erdnusssauce", docs/14) and what is sold
# out ("Leider haben wir keine Garnelen mehr", "Garnelen haben wir heute
# leider nicht mehr").
# Also "mit Erdnusssauce oder ohne?" and "mit oder auch ohne" (sweep of the
# deep review of #1065).
_CHOICE = re.compile(
    r"\bmit\s+oder\s+(?:auch\s+|lieber\s+)?ohne\b"
    r"|(?<=\bmit\s)([\w-]+)\s+oder\s+(?:auch\s+|lieber\s+)?ohne(?=\s*(?:[.!?,;:]|$))",
    re.IGNORECASE,
)
_NO_MORE = re.compile(
    r"\bkein\w*(?:\s+[\w-]+){1,3}?\s+mehr\b|\bnicht\s+mehr\b", re.IGNORECASE
)
# In a note for the kitchen "ohne Erdnuss" is an instruction (leave the extra
# off, "ohne das Extra"), "enthält keine Erdnüsse" a claim (`_claims_in`).
_CLAIMED_ABSENCE = re.compile(
    r"\b(?:kein\w*|weder|frei\s+von|nicht\w*)\b", re.IGNORECASE
)


def denials(turn: AllergenTurn, state: ConversationState, say: str) -> set[str]:
    """The allergen letters of the model's own words of `say` when they hold
    a negation word (#1022). Outside a call where the guest named an allergy
    (`sticky`) an offered variant denies nothing, nor, in words that name no
    dish, what is sold out: "Haben Sie Garnelen?" names an allergen and no
    allergy, so "Garnelen haben wir heute leider nicht mehr." is heard. A
    whole dish name with a word that names no allergen is menu data
    ("Erdnuss-Curry ohne Koriander"); "Milch" is not."""
    text = _without_core(turn, state, say)
    for said, words in turn.wish_echoes:
        text = re.sub(re.escape(said), f" {words} ", text, flags=re.IGNORECASE)
    text = _STOCK.sub(" ", text)
    if not sticky(state):
        text = _CHOICE.sub(lambda hit: hit.group(1) or " mit ", text)
        # A card number or whole name, also as a number word; "Garnelen haben
        # wir nicht mehr" speaks of what is sold out.
        if not _dishes_said(state, text, short=False):
            text = _NO_MORE.sub(" ", text)
    if not _NEGATION.search(text):
        return set()
    return allergens_named(_without_dish_names(state, text, plain_only=True))


def wish_says(
    turn: AllergenTurn, state: ConversationState, denied: set[str]
) -> list[str]:
    """What the guest hears in place of a model sentence held for a denial in
    a turn that changed the order (#1022): the read-back of a draft of this
    turn, else the core's sentence for each changed line, its options and
    note named as the guest's ("Einmal Nummer 47 Ente knusprig mit Ente, Ihr
    Hinweis: ohne Erdnuss."), then the tools' own answers of the turn (a dish
    sold out, the candidates of an unclear search). Empty, so the loop sends
    the sentence back, when a line is not one the call found, or when a
    `denied` letter is on no note or option of the order: the guest's wish
    would be lost unheard, and the retry's hint asks for it (deep review of
    #1065)."""
    if turn.drafted and state.readback:
        said = [state.readback]
    else:
        lines = [_spoken(state, line) for line in _changed_lines(turn, state)]
        if not lines or None in lines:
            return []
        said = [spoken_line(line) for line in lines if line is not None]
    noted = _codes(
        *turn.draft_notes,
        *(
            text
            for line in state.cart
            for text in [
                line.get("note"),
                *(o["name"] for o in line.get("options", [])),
            ]
        ),
    )
    if denied - noted:
        return []
    return list(dict.fromkeys([*said, *turn.answers]))


def wish_names_an_additive(turn: AllergenTurn, state: ConversationState) -> bool:
    """Does a changed line's note name an additive? The core's line would
    read it aloud and promise what no table holds; it goes to the team as a
    draft's note does (#649, Codex review of #1065, P1)."""
    return any(
        names_an_additive(line.get("note") or "")
        for line in _changed_lines(turn, state)
    )


def _spoken(state: ConversationState, line: dict[str, Any]) -> SpokenLine | None:
    """A cart line as the read-back speaks it. A cart option carries the
    model's `name`, matched to the card by `option_key` (`_options_fit`); the
    read-back says the card's spelling as `option`."""
    seen = state.seen_items.get(line["menu_item_id"])
    if not seen or not seen.get("number") or not seen.get("name"):
        return None
    card = {
        option_key(name): name
        for group in [*seen.get("required", []), *seen.get("optional", [])]
        for name in group["options"]
    }
    options = [
        {"option": card.get(option_key(o["name"]), o["name"])}
        for o in line.get("options", [])
    ]
    return SpokenLine(
        str(seen["number"]),
        str(seen["name"]),
        line["quantity"],
        options,
        line.get("note"),
    )


def _dishes_named(state: ConversationState, clause: str) -> set[str]:
    return {
        item_id for item_id, seen in state.seen_items.items() if _names_it(clause, seen)
    }


def _licence(
    turn: AllergenTurn,
    state: ConversationState,
    changed: list[dict[str, Any]],
    named: set[str],
) -> set[str]:
    """The letters a clause about the `named` dishes may say. Each named dish
    licenses by its own text and lines, and a word needs all of them: the
    47's option "Erdnuss" licenses no "Die 47 und die 13 enthalten keine
    Erdnüsse" (Codex review of #860, P1). No dish: the whole turn."""
    if named:
        return set.intersection(
            *(_dish_licence(turn, state, changed, i) for i in named)
        )
    return (
        turn.menu_codes
        | _order_codes(turn, state)
        | _codes(*(t for line in state.cart for t in _line_texts(state, line)))
    )


def _dish_licence(
    turn: AllergenTurn,
    state: ConversationState,
    changed: list[dict[str, Any]],
    item_id: str,
) -> set[str]:
    """The letters one dish licenses: its menu text of this turn, the dish
    and option names of its lines in the order, the wish notes of its lines
    that changed in this turn as far as the guest named them in this turn
    (`_order_codes`)."""
    lines = [line for line in state.cart if line["menu_item_id"] == item_id]
    new = [line for line in changed if line["menu_item_id"] == item_id]
    return (
        turn.dish_codes.get(item_id, set())
        | _codes(*(t for line in lines for t in _line_texts(state, line)))
        | _wish_codes(*(line.get("note") for line in new)) & turn.guest_codes
    )


def _names_it(clause: str, seen: dict[str, Any]) -> bool:
    """Does the clause name the dish: its card number as a token of its own,
    or its whole name?"""
    return any(
        isinstance(text, str)
        and text
        and re.search(rf"(?<!\w){re.escape(text)}(?!\w)", clause, re.IGNORECASE)
        for text in (seen.get("number"), seen.get("name"))
    )


def _without_dish_names(
    state: ConversationState,
    text: str,
    *,
    plain_only: bool = False,
    options: bool = False,
) -> str:
    """`text` without the whole names of the dishes the call found.
    `plain_only`: only names with a word that names no allergen ("Nudeln mit
    Garnelen"); "Erdnusssauce" or "Milch" said by the guest may be the
    allergen they ask about. `options`: the option names of those dishes too
    ("Garnelen" of the 30)."""
    names = {seen.get("name") for seen in state.seen_items.values()}
    names |= {name for _, name in state.offered_items.values()}
    if options:
        names |= {
            option
            for seen in state.seen_items.values()
            for group in (*seen.get("required", []), *seen.get("optional", []))
            for option in group.get("options", [])
        }
    if plain_only:
        names = {
            n
            for n in names
            if isinstance(n, str)
            and not all(allergens_named(w) for w in re.findall(r"\w+", n))
        }
    for name in sorted(
        (n for n in names if isinstance(n, str) and n), key=len, reverse=True
    ):
        text = re.sub(
            rf"(?<!\w){re.escape(name)}(?!\w)", " ", text, flags=re.IGNORECASE
        )
    return text


def table_says(turn: AllergenTurn) -> list[str] | None:
    """The core's table sentence of every dish looked up in this turn (row
    1); None when one of them has no maintained value: the team answers
    (L17)."""
    if any(not dish["allergens"]["known"] for dish in turn.looked_up.values()):
        return None
    return [
        say_allergens(dish["number"], dish["name"], dish["allergens"]["names"])
        for dish in turn.looked_up.values()
    ]


def unknown_dish(turn: AllergenTurn) -> dict[str, Any] | None:
    """The first dish looked up in this turn without a maintained value."""
    return next(
        (d for d in turn.looked_up.values() if not d["allergens"]["known"]), None
    )


def leaves_a_question(turn: AllergenTurn, state: ConversationState) -> bool:
    """An open turn that ends in a core string or the offer sentence leaves
    the guest's signal untaken: an allergy not noted, or an allergen nothing
    explains (`ConversationState.allergen_question_open` and
    `allergen_question_codes`)."""
    return (turn.speaks and not _noted(turn, state)) or _unexplained(turn, state)


def unexplained_codes(turn: AllergenTurn, state: ConversationState) -> set[str]:
    """The allergen letters the guest named that neither the menu text of
    this turn nor a changed order line explains."""
    return (
        set(turn.guest_codes) - turn.menu_codes - _order_codes(turn, state, health=True)
    )


def codes_left(turn: AllergenTurn, state: ConversationState, say: str) -> list[str]:
    """The letters this open turn leaves unexplained, kept for the next turn
    (`ConversationState.allergen_question_codes`). None when the turn ends
    by asking the guest about the allergy: their next words answer it
    ("Worauf genau soll die Küche achten?" - "Sesam.", "Gilt dies für alle
    Speisen oder für eine einzelne?" - "Nur für die 13.", #1084 review)."""
    if (
        SAY_ASK_ALLERGY in say
        or SAY_ALLERGY_SCOPE in say
        or not leaves_a_question(turn, state)
    ):
        return []
    return sorted(unexplained_codes(turn, state))


def left_twice(turn: AllergenTurn, state: ConversationState, say: str) -> bool:
    """Does this open turn leave the guest's question open a second time in a
    row (rule 5)? The turn before ended in the offer and this one does again,
    or an allergen the turn before left unexplained is unexplained again,
    whatever core sentence ends the turn: a model that answers every
    question with "Ihren Hinweis gebe ich an die Küche weiter." hands over
    too (deep review of #860, P1). Decided by where the words come from, not
    by question or statement: a second, other allergy named in a row hands
    nothing over. The offer again needs no new allergen word: the guest's
    answer to it is a dish ("Die 13."), and asking for the number twice
    answers nothing (Codex review of #860, P1)."""
    if turn.pending and SAY_ALLERGENS_OFFER in say:
        return True
    if not leaves_a_question(turn, state):
        return False
    return bool(turn.asked_before & unexplained_codes(turn, state))


HINT_STATED_ALLERGY = (
    "Abgelehnt: der Gast hat nur seine Allergie genannt und nichts gefragt. "
    "Notiere sie als Hinweis für die Küche; prüf keine Allergene und mach mit "
    "der Bestellung weiter."
)
_STATED_ALLERGY = ToolResult(
    ok=False, error_code="invalid_input", hint=HINT_STATED_ALLERGY
)
# The longest note of the whole order and of a table.
NOTE_MAX_FOR = {"draft_order": NOTE_MAX, "create_reservation": RESERVATION_NOTE_MAX}
NOTE_CLAIM = ToolResult(ok=False, error_code="invalid_input", hint=HINT_NOTE_CLAIM)
# What the core writes onto a draft the model sent twice without the guest's
# words (`with_the_guests_words`).
NOTED_FOR_THE_GUEST = "WICHTIG !!! Gast sagte: {said}"
# The core's block as a model may copy it, in any case and spacing.
_EARLIER_BLOCK = re.compile(
    r"wichtig\s*!!!\s*(?:der\s+)?gast\s+sagte\s*:", re.IGNORECASE
)
# A note that only repeats the example of a hint names nothing.
_TEMPLATE = ("…", "<", "WICHTIG-Hinweis")


def unnoted_allergy(state: ConversationState, call: ToolCall) -> ToolResult | None:
    """A draft for a guest who spoke of their health in this call
    (`state.allergy_said`), with no note that names it: the kitchen would
    never hear of it. A note passes by `wishes.HEALTH_NOTE`, the pattern the
    retention job deletes such a note by, so what passes here is deleted in
    time (L13). The hint quotes the guest. The loop gives it back once per
    turn, and writes the guest's words on the next one itself
    (`with_the_guests_words`), never a loop.

    Every allergen the guest named as what someone reacts to must be on such
    a note, compared by letter whatever the wording, coeliac disease as
    gluten, an ingredient without a letter ("Kiwi") by its word: a second
    allergy said after the read-back ("Ach, und meine Frau verträgt keinen
    Sesam.") must not pass on the first one's note (#929). What a kept
    sentence names stays asked for: a bare retraction is not kept, and
    `loop._taken_back` clears what a denial answering a question takes back.
    The hint quotes only the sentences no note covers and asks for the
    guest's words, for an order on the dish named right before or after the
    fixed question about the dish."""
    if not state.allergy_said or call.name not in NOTED:
        return None
    health = [
        note
        for note in _notes(call)
        if HEALTH_NOTE_RE.search(note) and not any(t in note for t in _TEMPLATE)
    ]
    if not health:
        hint = HINT_UNNOTED_ALLERGY + _HINT_UNNOTED_SAID.format(said=_said(state))
        return ToolResult(ok=False, error_code="invalid_input", hint=hint)
    # An allergy a note denies ("keine Sesamallergie") notes nothing; "kein
    # Sesam" is what the kitchen must do and counts.
    noted_text = " ".join(_guest_words(note) for note in health)
    noted = _letters(noted_text)
    unnoted = [
        sentence
        for sentence in state.allergy_said
        if any(
            mark not in noted and not _word_in(mark, noted_text)
            for mark in _named_as_theirs(state, sentence)
        )
    ]
    if not unnoted:
        return None
    quoted = " ".join(s.strip() for s in unnoted).rstrip(" .")
    where = (
        _HINT_LATER_ORDER.format(ask=SAY_ASK_ALLERGY_DISH)
        if call.name == "draft_order"
        else _HINT_LATER_TABLE
    )
    hint = HINT_UNNOTED_LATER.format(said=quoted) + where
    return ToolResult(ok=False, error_code="invalid_input", hint=hint)


def named_allergy_question(state: ConversationState) -> str | None:
    """`SAY_ASK_ALLERGY` with the dishes of `state.allergy_dishes` in front
    ("Zur Nummer 23 Frühlingsrollen und Nummer 13 Pho Bo: Worauf genau soll
    die Küche achten?"), None for fewer than two. All of them, never one: the
    model writes each answer on its dish, and a core that guessed which dish
    the model asks about would lead the guest's answer to another one when
    the two drift (`/code-review max` of chain round 4 item 30)."""
    dishes = state.allergy_dishes
    if len(dishes) < 2:
        return None
    listed = ", ".join(dishes[:-1]) + " und " + dishes[-1]
    return SAY_ASK_ALLERGY_FOR.format(dishes=listed)


def ask_for_the_dish(state: ConversationState, say: str) -> str:
    """`say` with the waiting dishes named in front of `SAY_ASK_ALLERGY`
    (`named_allergy_question`), so the guest hears which dishes the question
    is for. A sentence without the question ends the wait: a later question
    may be about another allergy. Read in any case, as `_without_core` takes
    a copy of either ("worauf genau ...", "35A" for "35a", Codex PR #1096)."""
    if not _ASK_ALLERGY_ANY_CASE.search(say):
        state.allergy_dishes = []
    named = named_allergy_question(state)
    if named is None or named.casefold() in say.casefold():
        return say
    return _ASK_ALLERGY_ANY_CASE.sub(lambda _: named, say, count=1)


def _word_in(word: str, text: str) -> bool:
    """Does `text` hold `word` at the start of one of its words ("Kiwi" in
    "Kiwiallergie"), never inside one ("Erbsen" in "Kichererbsen")?"""
    return re.search(rf"(?<!\w){re.escape(word)}", text.casefold()) is not None


def _letters(text: str) -> set[str]:
    """The allergen letters `text` names, coeliac disease as gluten."""
    return allergens_named(text) | (_GLUTEN if names_coeliac(text) else set())


def _named_as_theirs(state: ConversationState, said: str) -> set[str]:
    """What a kept sentence names: its allergen letters (`_letters`) without
    what it only denies (`_guest_words`) and without the plain names of
    dishes the call found, and the casefolded word of an ingredient without
    a letter ("kiwi", `reacts_to`). No reading of which word is a wish and
    which an allergy (AGENTS.md, #798; Codex review of #1002, P1): "Ich habe
    eine Erdnussallergie, bitte extra Sesam" asks for the sesame too, and the
    hint asks for the guest's words, which name it, so the note says what
    the guest said and never an allergy the model read into it."""
    text = _without_dish_names(state, said, plain_only=True)
    # "Und gegen Kiwi auch." or the answer "Gegen Kiwi." names it without a
    # health word, by the guest's words (#1120 (a)).
    named = reacts_to(text) | words_behind_gegen(text)
    return _letters(_guest_words(text)) | {
        word
        for word in named - allergens_named(text) - {"zöliakie"}
        if not allergens_named(word)
    }


def with_the_guests_words(state: ConversationState, call: ToolCall) -> ToolCall | None:
    """The draft with the guest's own words about their health on the note of
    the whole order or of the table, behind what the model wrote there, cut
    to the field: the model sent it again without them. Words, never a
    reading of them (Maxi, 15.11.2026). One that would not fit next to the
    model's note takes the field alone: the health part is the one to keep.
    None when the cut would drop what a kept sentence says ("..., ich habe
    eine Erdnussallergie" at the end of a long sentence, Codex PR #788, P1;
    a later allergy behind a long first sentence, ledger #764 review,
    `_each_survives`): the team takes the call instead (rule 5)."""
    added = NOTED_FOR_THE_GUEST.format(said=_said(state))
    limit = NOTE_MAX_FOR[call.name]
    before = call.args.get("note")
    if isinstance(before, str):
        before = _without_earlier_block(state, before)
    note = (
        f"{before.strip()}. {added}"
        if isinstance(before, str) and before.strip()
        else added
    )
    if len(note) > limit:
        note = added[:limit].rstrip()
        kept = note.removeprefix(NOTED_FOR_THE_GUEST.format(said=""))
        if not _each_survives(state, len(kept)):
            return None
    noted = ToolCall(call.name, {**call.args, "note": note})
    if noted.name == "draft_order":
        # The guest's own words may name a priced option the draft has not
        # chosen ("Die 30 mit Spiegelei, ich habe eine Erdnussallergie"): the
        # team takes the call rather than the kitchen making it for free
        # (deep review of #1120).
        try:
            lines = cart_lines(noted.args.get("items"))
        except ValidationError:
            lines = []
        if _note_orders_an_option(state, lines, note):
            return None
    return noted


# What a cut may take from the end of a sentence without taking anything said.
_END_MARKS = " .!?…"


def _without_earlier_block(state: ConversationState, note: str) -> str:
    """`note` without the core's earlier block a redraft carries: the new
    block holds all it said, so no sentence is noted twice (#929). What the
    model wrote behind it stays ("... Bitte getrennt verpacken.", Codex
    review of #1002, P2): the block's sentences are the kept ones, taken off
    one by one from its start.
    shortcut: a sentence the old block held that is no longer kept (taken
    back) stays as the model's text."""
    head, *rest = _EARLIER_BLOCK.split(note, maxsplit=1)
    tail = rest[0].strip() if rest else ""
    # An empty one would match forever.
    kept = [k for k in (s.strip().rstrip(" .") for s in state.allergy_said) if k]
    while hit := next((s for s in kept if tail.lower().startswith(s.lower())), None):
        tail = tail[len(hit) :].lstrip(" .")
    return ". ".join(
        part.strip().rstrip(" .") for part in (head, tail) if part.strip(" .")
    )


def _each_survives(state: ConversationState, room: int) -> bool:
    """Does every kept sentence keep what it says within the first `room`
    characters of `_said`? One about health keeps its health words and all
    it names (`reacts_to`); one that only says yes ("Ja, genau.") may go; any
    other answer ("Gegen Erdnüsse.") stays whole but for its last mark. A
    later allergy behind a long first sentence must not be cut off the note
    (ledger #764 review).
    shortcut: a health part the wish parser does not read ("Ich reagiere auf
    Erdbeeren") only keeps its health words; the read-back voices the cut."""
    start = 0
    for sentence in (s.strip() for s in state.allergy_said):
        left = sentence[: max(room - start, 0)]
        start += len(sentence) + 1
        if speaks_of_health(sentence):
            kept = speaks_of_health(left) and reacts_to(sentence) <= reacts_to(left)
        else:
            kept = is_yes(sentence) or (
                left.rstrip(_END_MARKS) == sentence.rstrip(_END_MARKS)
            )
        if not kept:
            return False
    return True


def _said(state: ConversationState) -> str:
    # Without the closing full stop: a read-back puts its own behind a note.
    return " ".join(sentence.strip() for sentence in state.allergy_said).rstrip(" .")


def claims_in_a_note(state: ConversationState, call: ToolCall) -> ToolResult | None:
    """A note of a draft that promises a dish free of an allergen ("nussfrei",
    "keine Spuren"), names a dish ("Erdnussallergie. Die 13 hat keine.") or
    names an allergen nobody licensed: read back word for word, it is the
    model's second way to the guest's ear (#798), so it goes back. The same
    lists as the model's sentence (`allergen_claim`); an additive has its
    own way (`notes_an_additive`)."""
    if call.name not in NOTED:
        return None
    items = call.args.get("items")
    lines = [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []
    note = call.args.get("note")
    notes: list[tuple[str, str | None]] = (
        [(note, None)] if isinstance(note, str) else []
    )
    notes += [
        (i["note"], str(i.get("menu_item_id")))
        for i in lines
        if isinstance(i.get("note"), str)
    ]
    return _claims_in(state, notes, [str(i.get("menu_item_id")) for i in lines])


def _claims_in(
    state: ConversationState,
    notes: list[tuple[str, str | None]],
    ids: list[str],
) -> ToolResult | None:
    """`notes`: each note with the dish of its line, None for the note of the
    whole order or table, which stands on all `ids`."""
    # A note the order already carries on the same dish, or as the note of
    # the whole order, was checked when it came: the draft carries the
    # line's "ohne Erdnüsse" on although this turn names none. Moved to
    # another dish it is new there (Codex review of #860, P1).
    lines = {(str(line["menu_item_id"]), line.get("note")) for line in state.cart}
    whole = {state.order_note, state.table_note}
    for note, item_id in notes:
        if allergen_claim(state, note, additives=False) or _names_a_dish(state, note):
            return NOTE_CLAIM
        old = (item_id, note) in lines if item_id else note in whole
        on = [item_id] if item_id else ids
        if not old and allergens_named(note) - _note_licence(state, on):
            # Codex review of #860 (P1): "Enthält keine Erdnüsse" on a line
            # the guest only ordered would be read back as their note.
            return NOTE_CLAIM
        claimed = allergens_named(note) if _CLAIMED_ABSENCE.search(note) else set()
        if not old and claimed - _said_licence(state):
            # #1022: a dish's text never licenses a claimed absence; the 47's
            # option "Erdnuss" let "Enthält keine Erdnüsse" onto its line.
            return NOTE_CLAIM
    return None


def _said_licence(state: ConversationState) -> set[str]:
    """The allergen letters the guest named in this call: `allergens_said`
    (a wish said turns before the draft still counts) and the guest's health
    sentences (coeliac disease names gluten)."""
    said = " ".join(state.allergy_said)
    codes = set(state.allergens_said) | allergens_named(said)
    if names_coeliac(said):
        codes |= _GLUTEN
    return codes


def _note_licence(state: ConversationState, ids: list[str]) -> set[str]:
    """The allergen letters a new note may name: those the guest named in
    this call (`_said_licence`) and the dish and option names of the note's
    dishes."""
    codes = _said_licence(state)
    for item_id in ids:
        seen = state.seen_items.get(item_id, {})
        groups = [*seen.get("required", []), *seen.get("optional", [])]
        codes |= _codes(
            seen.get("name"), *(o for g in groups for o in g.get("options", []))
        )
    return codes


def _names_a_dish(state: ConversationState, note: str) -> bool:
    """Does the note name a dish the search delivered in this call, by its
    card number after "Nummer" or an article ("Die 13 hat keine") or by its
    whole name? A bare number is no card number, as in `names_dish`: "bis
    13 Uhr" or "Klingel 13" go back on every hop and end the call (deep
    review of #860, P2). The guest's own sentences about their health,
    which the prompt asks the model to quote, are cut first: they are the
    guest's words, not the model's (#798).
    shortcut: an article before a number that happens to be a card number
    ("die 2 Stäbchen") counts too; the note goes back once and the model
    writes it again."""
    rest = note.lower()
    for said in state.allergy_said:
        cut = said.strip().rstrip(" .").lower()
        if cut:
            # An empty cut would split every letter (deep review of #860, P1).
            rest = rest.replace(cut, " ")
    return any(
        (
            seen.get("number")
            and re.search(
                r"\b(?:nummer|nr\.?|die|der|den|dem|das|zur|zum)\s*"
                rf"{re.escape(str(seen['number']).lower())}(?!\w)",
                rest,
            )
        )
        or (
            seen.get("name")
            and re.search(rf"(?<!\w){re.escape(str(seen['name']).lower())}(?!\w)", rest)
        )
        for seen in state.seen_items.values()
    )


def unheard_readback(state: ConversationState) -> str | None:
    """The sentence of the draft that waits, while it is not what the guest
    heard last: right after the draft, or once another sentence ended a turn."""
    if state.stage == "readback_pending" and not state.readback_heard:
        return state.readback
    return None


def reread_on_yes(
    state: ConversationState, start: TurnStart, user_text: str, call: ToolCall | None
) -> str | None:
    """The draft's sentence, when `call` is a `confirm` on a yes for a draft
    that is not what the guest heard last; None for every other call.

    Such a `confirm` is refused (`refusal`). The yes may have meant another
    question, so the question for it has to be put, and that is not left to
    the model: the stand-in handed the call to the team, and a model that
    answers "gebucht" or asks in its own words keeps the guest in refused
    yeses. The loop ends the turn with this sentence and asks the model
    nothing more, so nothing a further answer could carry gets in the way
    (finding on PR #258).

    Only on a yes: after "Nein, ich möchte etwas ändern" the model has to ask
    what, not put the old question again."""
    if (
        call is None
        or call.name != "confirm"
        or not answers_the_read_back(
            user_text, state.readback, table=state.reservation_id is not None
        )
    ):
        return None
    if _may_confirm(state, start, user_text, call):
        return None
    return unheard_readback(state)


def _readback_id(state: ConversationState) -> str | None:
    if state.stage != "readback_pending":
        return None
    draft = state.order_id or state.reservation_id
    return str(draft) if draft else None


def _may_confirm(
    state: ConversationState, start: TurnStart, user_text: str, call: ToolCall
) -> bool:
    """The draft must be the one read back before this turn and still the
    pending one: a draft built or replaced inside the turn was never read to
    the guest, so a yes in the same sentence is no consent to it."""
    return (
        start.readback_id is not None
        and _readback_id(state) == start.readback_id
        and str(call.args.get("entity_id")) == start.readback_id
        and answers_the_read_back(
            user_text, state.readback, table=state.reservation_id is not None
        )
    )


def _names_a_gone_dish(state: ConversationState, ids: list[str]) -> bool:
    """A dish the domain refused as gone in this call (`state._dish_gone`)."""
    return any(state.seen_items.get(i, {}).get("gone") for i in ids)


def _item_ids(call: ToolCall) -> list[str]:
    """The menu_item_ids of a draft as given; a wrong form is left to the
    validation in dispatch."""
    items = call.args.get("items")
    if not isinstance(items, list):
        return []
    return [str(item.get("menu_item_id")) for item in items if isinstance(item, dict)]


def _all_known(state: ConversationState, call: ToolCall) -> bool:
    """Which candidate the guest's answer means stays with the model and is
    measured by the evals; here only an id nobody was asked about is stopped.
    Arguments that are no list of items are left to the validation in dispatch."""
    return all(item_id in state.known_item_ids for item_id in _item_ids(call))
