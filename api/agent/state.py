"""Kompakter Gesprächszustand statt wachsendem Verlauf (docs/05 §5).

Nach jedem Zug wird der Stand zusammengefasst und dem Modell mitgegeben, statt den
ganzen bisherigen Wortlaut erneut zu schicken: der Zustand wächst nicht mit der
Gesprächsdauer, der Verlauf schon.
"""

import json
import re
import unicodedata
import uuid
from contextlib import suppress
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from api.agent.consent import (
    KeptAnswer,
    number_is_whole,
    speaks_of_the_number_only,
)
from api.agent.dispatch import ToolResult
from api.agent.escalation import SENTENCE
from api.agent.guest_details import (
    SAY_NUMBER_AGAIN,
    SAY_NUMBER_DONE,
    SAY_NUMBER_GOES_ON,
    SAY_NUMBER_NEXT,
    SAY_NUMBER_WHOLE,
    asks_for_a_phone_number,
    clean_name,
    counts_said,
    dictated,
    e164,
    ends_in_digits,
    first_digits,
    last_digits,
    last_group,
    may_go_on,
    name_said,
    names_a_phone_number,
    national,
    number_known,
    numbers_said,
    said_again,
    said_anew,
    too_long,
    whole_number,
    words_said,
)
from api.agent.intent import heard, names_the_way
from api.core.errors import InvalidInput
from api.domain.customers.phone import normalize_phone
from api.domain.menu.items import option_key
from api.domain.menu.numberwords import spoken_card
from api.domain.menu.search import CLEAR_MATCHES
from api.domain.menu.wishes import names_a_removal
from api.schemas.orders import MAX_ITEMS, OrderItemIn

Stage = Literal[
    "start",
    "collecting",
    "readback_pending",
    "confirmed",
    "callback",
    "transferred",
    "ended",
]


# Longest `last_say` the model gets back, in characters: a read-back with
# three dishes fits, a model that talks on is cut.
LAST_SAY_MAX = 300
# How many of the guest's sentences about their health the state keeps.
ALLERGY_SAID_MAX = 5


def last_words(say: str) -> str:
    """The sentence as `last_say` keeps it. A long one keeps its end: the
    guest answers the question it closes with, such as the "Passt das so?" of
    a read-back of six dishes (Codex PR #291)."""
    if len(say) <= LAST_SAY_MAX:
        return say
    return "…" + say[-(LAST_SAY_MAX - 1) :]


# What the state keeps of get_service_status: whether the restaurant is open,
# and whether it takes pickups, deliveries and tables, which can be off while it
# is open.
SERVICE_FLAGS = (
    "is_open",
    "pickup_enabled",
    "delivery_enabled",
    "reservations_enabled",
)


class RemedyOffer(BaseModel):
    """A rule of the catalogue the core offered the guest (D19), as the guest
    heard it: their yes books this, whatever the row says by then."""

    rule_id: uuid.UUID
    name: str
    remedy_cents: int
    offer_say: str
    granted_say: str
    # The guest's sentence: the card needs it, and it is on no transcript.
    complaint: str
    # The caller's order the remedy is for (#888 S8): its yes is booked for
    # this order once, and the card names it (`callbacks.order_line`).
    order_id: uuid.UUID
    order: str


# A word as it is heard, or a question mark: what a question is found by in
# a sentence. Case and the other marks are not spoken.
_HEARD_WORD = re.compile(r"\w+|\?")


class KeptQuestion(BaseModel):
    """The search's own question about which dish the guest meant ("Meinen Sie
    Nummer S7, Sushi Lachs?"), kept with what was read once the guest heard
    it, for the turn that answers it (#1244, step 1 of design 1+ of #1110).
    The model reads the answer; the core reads it first and tells the model.
    Nothing of it lets a dish into an order or takes one back: which dishes
    may enter an order stays `known_item_ids`, the read-back stays the guard."""

    # How many dishes it offers: a plain yes picks one only out of one.
    choices: int
    # The question as the search said it (`search._ambiguous`).
    say: str
    # The wish the search read next to the dish, in the guest's words.
    wish: str | None = None
    # The guest's sentence that led to the search.
    said: str | None = None
    # How the guest answered it in this turn (`consent.kept_answer`).
    answer: KeptAnswer | None = None

    def alone_in(self, text: str | None) -> bool:
        """Does `text` hold the question word for word (case, marks and the
        Unicode form aside) and closed by its own question mark, as the one
        question in it? Only the search's own
        sentence counts: another that names its dish may ask how many, with
        what or whether more is wanted (#1245 review, finding 1). Sentences
        that tell may stand around it, as in the core's split say (#1115);
        another question there (a part not on the card, a wish's group, a
        second dish) may be what the guest answers."""
        want = [word for word in _heard_words(self.say) if word != "?"]
        heard = _heard_words(text or "")
        words = [at for at, word in enumerate(heard) if word != "?"]
        size = len(want)
        for start in range(len(words) - size, -1, -1):
            if size and [heard[at] for at in words[start : start + size]] == want:
                # Its own mark right behind it: without it, its words may be
                # the head of a longer choice ("... oder Nummer 7, ...").
                end = words[start + size - 1] + 1
                own = end < len(heard) and heard[end] == "?"
                return own and heard.count("?") == 1
        return False


class HeldTurn(BaseModel):
    """What the guest said in the turns the core answered with a question about
    the phone number, and what they had heard before the first: read with the
    next turn as the one sentence it was before the ear cut it
    (`whole_turn`)."""

    said: str
    last_say: str | None
    last_said: str | None
    unheard_say: str | None


def _heard_words(text: str) -> list[str]:
    return _HEARD_WORD.findall(unicodedata.normalize("NFKC", text).lower())


class ConversationState(BaseModel):
    call_id: uuid.UUID
    tenant_id: uuid.UUID
    intent: str | None = None
    stage: Stage = "start"
    slots: dict[str, Any] = Field(default_factory=dict)
    reservation_id: uuid.UUID | None = None
    order_id: uuid.UUID | None = None
    # The sentence of the draft that waits for its yes, as the draft tool
    # returned it, and whether the guest heard it (`guards.note_said`). A yes
    # can only confirm what was read out (CLAUDE.md §2 rule 3, #251).
    readback: str | None = None
    readback_heard: bool = False
    transferred: bool = False
    # The sentence the core said when `confirm` went through (`loop.py`), built
    # from the confirm result: what was booked, the pickup code. The only
    # booking sentence the model may say, and only word for word
    # (`guards.false_booking`); a new draft takes it back.
    booking_say: str | None = None
    # The table draft whose read-back the guest heard (`guards.note_said`).
    # Taken out of the state by an order ("Ja, und dazu noch zwei
    # Frühlingsrollen"), a new number or an allergy, it is still a draft the
    # guest may believe booked: handovers name it and the order's yes hands
    # it to the team (G0 review #1130, finding 8). A correction of the table
    # itself (`check_slot`, `create_reservation`) or a refused `confirm`
    # clears it.
    table_heard: uuid.UUID | None = None
    # The heard table an order had taken the place of when the guest dropped
    # that order (`order_dropped`): a call that ends with it still open writes
    # a card for it (`loop.offer_unanswered`). A table read back and left for
    # a question or a "Nein" is not one: the guest knows it is not booked.
    table_left_by_drop: uuid.UUID | None = None
    # Memory of the core, never sent to the model (guards.py, rule 2): the
    # dishes an order may name. `known` came from a clear match of search_menu,
    # or was a candidate the guest heard by name or card number. `offered` are
    # the candidates of an unclear result of this turn, id to (number, name),
    # until the sentence that ends the turn shows which of them were named.
    known_item_ids: set[str] = Field(default_factory=set)
    offered_items: dict[str, tuple[str, str]] = Field(default_factory=dict)
    # The search's question about which dish was meant, from the end of the
    # turn that asked it to the end of the turn that answers it (#1244).
    kept_question: KeptQuestion | None = None
    # The order as it stands, lines in the form of `items` of draft_order. The
    # model writes it (`LLMTurn.cart`), the core takes it only with dishes it
    # knows (`guards.take_cart`), and it goes back with every turn: a model
    # keeps nothing between turns, and without it a dish found in one turn is
    # gone in the next.
    cart: list[dict[str, Any]] = Field(default_factory=list)
    # The lines of the order `confirm` booked last (`replace_cart`). Never sent.
    booked_cart: list[dict[str, Any]] = Field(default_factory=list)
    # What search_menu said about a dish: id to number, name and mandatory
    # option groups. Never sent as it is. The labels of the `cart` lines in the
    # prompt come from here, never from the model (CLAUDE.md §2 rule 1).
    #
    # Only the order goes back to the model, not what else a search delivered.
    # A first version also showed the dishes a search had found and the order
    # did not hold yet; on a real model the candidate the guest had NOT chosen
    # stayed in sight, and two turns later the model ordered it (07.10.2026).
    # ponytail: an answer like "die erste" to an offer can therefore not be
    # resolved from the state, the model searches again or asks. A view of the
    # open question for the one following turn if the call log shows the need.
    seen_items: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # Memory of the core, never sent to the model (agent/guest_details.py,
    # rule 2): the number the guest calls from, and the words and numbers the
    # guest said in this call. A name or phone number a model writes is taken
    # only when it stands in there. No sentence is kept.
    caller_phone: str | None = None
    # Each word with how often the guest said it in one sentence at most.
    said_words: dict[str, int] = Field(default_factory=dict)
    said_numbers: set[str] = Field(default_factory=set)
    # The numbers the guest said that may be a party size (`counts_said`):
    # a party size a model writes is taken only when it stands in there
    # (#1183). A yes says no number: it may answer another question in the
    # same sentence of the agent (Codex PR #1198, P1); the model asks for the
    # number in the guest's own words, as for a name.
    # shortcut: any count of the call counts (a time, the size before a
    # correction); the read-back names the size, the guest's no is the net.
    said_counts: set[int] = Field(default_factory=set)
    # The sentence that ended the last turn asked for the guest's number
    # (`guards.note_said`): the answer needs no word for what its digits are.
    asked_for_phone: bool = False
    # The digits of a phone number whose end the guest has not said, or may not
    # have, in the groups they were said in (`note_guest_details`), and the core's
    # question about them. Both last only while that question is the last thing
    # said (`guards.note_said`). Never sent.
    phone_begun: str | None = None
    number_question: str | None = None
    # The turns the core answered with that question. Never sent as they are.
    held_turn: HeldTurn | None = None
    # The guest has heard a first sentence: the model must not greet a second
    # time. Set by the phone line (telephony/handler.py), which says the AI
    # disclosure before the first turn, and with the first sentence of a call
    # on the text phone (`guards.note_said`), where the model says it.
    greeted: bool = False
    # The sentence that ended the last turn (`guards.note_said`), cut to
    # `LAST_SAY_MAX`. A model keeps nothing between turns: without it a "Ja",
    # a name or "nein, das wars" answers a question the model no longer knows
    # it asked (first full eval run, 13.10.2026). One sentence, replaced with
    # every turn, so the state stays compact and never grows into a transcript
    # (docs/05 §5).
    last_say: str | None = None
    # The same sentence whole, to say again when the guest only stops the
    # recording (`loop._still_open`): `last_say` keeps the end of a long one.
    # Never sent.
    last_said: str | None = None
    # What the guest had not heard to its end when they spoke: they talked
    # over it, or spoke before it began to play (`guards.note_unheard`). Their
    # words may not answer it. Gone with the next sentence said.
    unheard_say: str | None = None
    # What get_service_status said in this call about being open and taking
    # orders (`SERVICE_FLAGS`); None until then. The model reads from it that
    # the status is known: it asked again at the start of every turn, one
    # request each. All flags, or a model that sees only "open" could take a
    # pickup while the kitchen takes none (Codex PR #291, P1).
    service: dict[str, bool] | None = None
    # What `find_customer` said in this call: found or not, and the id of the
    # default address for `draft_order`. Ids only, no stored word enters the
    # state (L12); None until it was asked.
    customer: dict[str, Any] | None = None
    # Team extension from transfer_to_team, for the phone line to dial. Not part
    # of the prompt: the model has no use for the number.
    transfer_to: str | None = None
    # The call has spoken of allergies: the guest's own, the allergens of a
    # dish, an allergen named or coeliac disease (#763). A later "Ist das wirklich sicher?" asks beyond the maintained
    # values (`escalation.asks_beyond_the_allergens`, L17). Never sent.
    allergy_talk: bool = False
    # The guest's own sentences of this call that speak of their health, an
    # allergy or the like, and the answer to the model's question about one
    # (`loop._note_allergy_said`, Maxi 15.11.2026). A draft must then carry a
    # health note (`guards.unnoted_allergy`). Sent: the model keeps nothing
    # between turns, and a note it writes later needs the words. A bare
    # denial clears it. At most `ALLERGY_SAID_MAX` sentences that name
    # nothing; one that names what someone reacts to always stays (#940).
    allergy_said: list[str] = Field(default_factory=list)
    # The dishes of one sentence that each came with an allergy and no
    # ingredient, as the core says them ("Nummer 23 Frühlingsrollen"), two or
    # more, named in front of the question about them
    # (`guards.ask_for_the_dish`). Never sent.
    allergy_dishes: list[str] = Field(default_factory=list)
    # The guest's allergy or allergen of the last turn was not taken up and
    # that turn ended in the offer to look a dish up (`guards.leaves_a_question`,
    # #798): a dish the guest names next is the answer to it. Lasts one turn;
    # a second such turn goes to the team. Never sent.
    allergen_question_open: bool = False
    # The domain refused a dish of the order as gone and asked the guest for
    # the order without it or something else (`_dish_gone`, #1184): the
    # answer may ask for the replacement first (`guards.late_read_back`).
    # Lasts the next turn the model is asked in (`guards.begin_turn`). Never
    # sent.
    gone_dish_asked: bool = False
    # The allergen letters the guest named in the last turn that nothing
    # explained, whatever core sentence ended it: the same letter left open
    # again goes to the team (`guards.left_twice`, deep review of #860).
    # Never sent.
    allergen_question_codes: list[str] = Field(default_factory=list)
    # The allergen letters the guest named in this call, outside a denial
    # and without the names of dishes found (`guards.begin_allergen_turn`):
    # a new note may name only these, its dish's own text, or the guest's
    # health (`guards._note_licence`, Codex review of #860). Never sent.
    allergens_said: list[str] = Field(default_factory=list)
    # The note of the whole order and of the table as the last draft carried
    # it: a draft made again from `cart` or `slots` keeps it. Sent.
    order_note: str | None = None
    table_note: str | None = None
    # The card the core wrote for a handover the team takes live, for the
    # phone line to use when nobody answers the team leg
    # (`domain/callbacks/transfer.team_missed`). Never sent.
    handoff_summary: str | None = None
    # The card of an allergen handover (L17) that reached no team while no
    # number was known: the core asked for one, and the guest's answer makes
    # the callback (`loop.run_turn`, Codex PR #369). Never sent.
    callback_waits: str | None = None
    # How often the core put that question again (`loop._callback_answered`).
    callback_asks: int = 0
    # The reason the callback is made with: a question beyond the database,
    # or a line the core understood nothing on (Codex PR #437). Never sent.
    callback_reason: str = "out_of_scope"
    # Where the recording of this call stands (`agent/recording.py`, legal
    # check L2), and its file once the caller said yes. Never sent: the model
    # has no part in it.
    recording: Literal["asked", "on", "off", "withdrawn"] | None = None
    recording_file: str | None = None
    # The rule the core offered, while it waits for the guest's answer
    # (`loop._offer_answered`). Never sent: the model decides no remedy.
    remedy_offer: RemedyOffer | None = None

    def to_prompt_json(self) -> dict[str, Any]:
        """Format aus docs/05 §5: geht bei jedem Zug ans Modell statt des Verlaufs."""
        data: dict[str, Any] = {"stage": self.stage}
        if self.greeted:
            data["greeted"] = True
        if self.last_say:
            data["last_say"] = self.last_say
        if self.unheard_say:
            data["unheard_say"] = self.unheard_say
        if self.service is not None:
            data["service"] = dict(self.service)
        if self.customer is not None:
            data["customer"] = dict(self.customer)
        if self.intent:
            data["intent"] = self.intent
        if self.slots:
            data["slots"] = self.slots
        if self.reservation_id:
            # Ohne das kann ein zustandsloses LLMClient auf dem "Ja" nach dem
            # readback kein entity_id für `confirm` liefern (Codex-Review PR #101, P1).
            data["reservation_id"] = str(self.reservation_id)
        if self.order_id:
            # Dasselbe fuer Bestellungen: confirm braucht entity_id.
            data["order_id"] = str(self.order_id)
        if self.allergy_said:
            data["allergy_said"] = list(self.allergy_said)
        if (kept := self.kept_question) is not None:
            # The question by its words, which name the dishes, never by id.
            data["kept_question"] = {
                "asked": kept.say,
                **{
                    name: value
                    for name, key in (
                        ("guest_said", "said"),
                        ("wish", "wish"),
                        ("answer", "answer"),
                    )
                    if (value := getattr(kept, key)) is not None
                },
            }
        if self.order_note:
            data["order_note"] = self.order_note
        if self.table_note:
            data["table_note"] = self.table_note
        if self.booking_say:
            # The model keeps nothing between turns: asked for the booking or
            # the pickup code later, it repeats this sentence word for word.
            data["booking_say"] = self.booking_say
        if (
            self.stage == "readback_pending"
            and self.readback
            and not self.readback_heard
        ):
            # The draft is not what the guest heard last. A `confirm` is
            # refused until it is, and a model that keeps nothing between
            # turns needs the sentence to read it out. Gone again once heard.
            data["readback"] = self.readback
        if self.cart or self.seen_items or self.intent == "delivery":
            # From the first menu search on, also while it is empty: the model
            # has to write the dish it just found into it, and the client sends
            # the rules for that only when the state carries the field
            # (`agent/llm.py` `ORDER_FORMAT`). A call about a table never does.
            # A delivery from the wish on: an address said before the first
            # dish needs the names of its slots.
            data["cart"] = [self._line(line) for line in self.cart]
        return data

    def _line(self, line: dict[str, Any]) -> dict[str, Any]:
        """A line of the order as the model reads it: with the number and name
        of the card, and with `open` for mandatory groups nothing was chosen
        from yet. Without `open` a model would learn of a missing choice only
        from a failed draft_order, and by then no longer know the group."""
        seen = self.seen_items.get(line["menu_item_id"], {})
        chosen = {option_key(option["group"]) for option in line.get("options", [])}
        shown = {**line, **{k: seen[k] for k in ("number", "name") if seen.get(k)}}
        still_open = [
            group
            for group in seen.get("required", [])
            if option_key(group["group"]) not in chosen
        ]
        if still_open:
            shown["open"] = still_open
        return shown


def initial_state(
    call_id: uuid.UUID, tenant_id: uuid.UUID, caller_id: str | None = None
) -> ConversationState:
    """Zustand zu Gespraechsbeginn. Der Gast ruft an, seine Nummer kennt die
    Rufnummernerkennung schon: sie steht vorab in `slots.phone`, und der Agent
    fragt nicht danach (Maxi, PR #127). Nennt der Gast eine andere, ueberschreibt
    sein `state_patch` sie. Unterdrueckt oder keine gueltige Nummer: der Slot
    bleibt leer, und der Agent fragt wie bisher."""
    caller_phone = None
    if caller_id:
        with suppress(InvalidInput):
            caller_phone = normalize_phone(caller_id)
    return ConversationState(
        call_id=call_id,
        tenant_id=tenant_id,
        slots={"phone": caller_phone} if caller_phone else {},
        caller_phone=caller_phone,
    )


# What a guest can say about a reservation or an order. Anything else a model
# puts into its patch is dropped: `slots` goes back into the next prompt as what
# the guest said, and a tool result copied there (`open`, `closes`, a price)
# would be answered from on a later turn instead of asked from the database
# (CLAUDE.md §2 rule 1). Extend it when a flow needs a new guest detail.
# The address a guest said, in the fields of `customer.address` of draft_order.
ADDRESS_SLOTS = frozenset(
    {"street", "house_number", "postal_code", "city", "floor_note"}
)
GUEST_SLOTS = (
    frozenset({"party_size", "reserved_for", "guest_name", "phone", "note"})
    | ADDRESS_SLOTS
)


def apply_state_patch(
    state: ConversationState, patch: dict[str, Any]
) -> dict[str, Any]:
    """Vom Modell gelieferte Gesprächsdetails in den kompakten Zustand übernehmen
    (`LLMTurn.state_patch`), bevor sie mit dem nächsten Zug verloren gehen. Reine
    Gesprächsangaben (Name, Datum, Personenzahl, ...), keine Fachdaten aus der DB
    (CLAUDE.md §2 Regel 1 betrifft Preise/Zeiten/Verfügbarkeit/Allergene, nicht das,
    was der Gast gesagt hat). Returns what was taken: only `GUEST_SLOTS`, and
    of those a name or a phone number only when the guest said it
    (`agent/guest_details.py`). What is dropped leaves the slot as it was: an
    invented number never replaces the caller ID. The number the guest gave
    stands in `slots` before the model answers (`note_guest_details`); a model
    may only choose between that one and the caller ID."""
    named = {
        key: value
        for key, value in patch.items()
        if key in GUEST_SLOTS and _said_by_the_guest(state, key, value)
    }
    if "phone" in named:
        # One spelling from entry on, as for the caller ID (CLAUDE.md §8).
        named["phone"] = e164(named["phone"])
        _number_set(state, named["phone"])
    if "guest_name" in named:
        # As it was checked: the blanks around a name are no part of it.
        named["guest_name"] = clean_name(named["guest_name"])
    if state.stage == "readback_pending" and any(
        state.slots.get(slot) != named[slot] for slot in named.keys() & ADDRESS_SLOTS
    ):
        # The read-back named the old address: a yes must not send the driver
        # there (CLAUDE.md §2 rule 3), as after a new number.
        _drop_readback(state, "draft_order")
    state.slots.update(named)
    return named


def _number_set(state: ConversationState, number: str) -> None:
    """Call before `slots.phone` becomes `number`. The draft that waits for
    its yes was made under the number the state held: with another one it is
    no longer what the guest wants, and the readback does not name the
    number, so a later yes would book under the one the guest replaced
    (CLAUDE.md §2 rule 3). The draft is dropped as after any correction; the
    kind of booking stays what it was."""
    if state.stage == "readback_pending" and number != state.slots.get("phone"):
        _drop_readback(
            state, "create_reservation" if state.reservation_id else "draft_order"
        )


def _said_by_the_guest(state: ConversationState, slot: str, value: Any) -> bool:
    if slot == "guest_name":
        return name_said(value, state.said_words)
    if slot == "phone":
        return number_known(value, state.caller_phone, state.said_numbers)
    if slot == "party_size":
        return party_size_said(state, value) is True
    return True


def party_size_said(state: ConversationState, size: Any) -> bool | None:
    """Whether a party size is one the guest said in this call, read as the
    tool's validation reads it (4, 4.0, "04"; #1183, rule 2). None for a value
    that is no number at all: the validation names that one."""
    try:
        return _COUNT.validate_python(size) in state.said_counts
    except ValidationError:
        return None


_COUNT: TypeAdapter[int] = TypeAdapter(int)


_ORDER_WISHES: tuple[str, ...] = ("pickup", "delivery")


def note_guest_details(state: ConversationState, guest_text: str) -> bool:
    """Keeps the words and the number of a guest sentence, for every turn
    after it. Call it before the model is asked: what the guest names in a
    sentence is written by the model in the answer to that very sentence.

    A word counts as often as one sentence held it: "Müller" said in two
    turns is no "Müller Müller" (Codex PR #244, P2).

    Digits are a number to call only when the sentence says so or answers
    the agent's question for one (`guest_details.names_a_phone_number`,
    `asks_for_a_phone_number`; Codex PR #244, P1). Such a number goes into
    `slots` here, by the guest's own words: a guest who names another number
    than the one they call from is reached under that one (docs/05 §3), and a
    model that does not write it down cannot book under the caller ID all the
    same, since a tool books under the number in `slots`
    (`guards._phone_counts`; Codex PR #244, P2).

    A number the ear cut into several turns is put together (`_number_heard`):
    `number_question` is then what the core has to ask about it.

    True when the sentence gave such a number."""
    for word, count in words_said(guest_text).items():
        state.said_words[word] = max(state.said_words.get(word, 0), count)
    if state.phone_begun is None or not (dictated(guest_text) or ("",))[0]:
        # The "4" that ends a phone number is no number of guests.
        state.said_counts.update(counts_said(guest_text))
    number = _number_heard(state, guest_text)
    if not number:
        return False
    state.said_numbers.add(number)
    _number_set(state, number)
    state.slots["phone"] = number
    return True


_WHOLE = frozenset({SAY_NUMBER_WHOLE, SAY_NUMBER_DONE})
# Behind the digits so far: a sound the ear had no words for (`note_hole`).
_HOLE = "?"


def _number_heard(state: ConversationState, guest_text: str) -> str:
    """The phone number the turn gives, alone or with the pieces of the turns
    right before it, or empty. The ear ends a turn at a pause of half a second, so
    a number said in groups comes as "0721" and "5551234" (#1104 L4).

    Digits are joined only behind the core's own question about the number, so
    they answer nothing else, and only in a turn that says nothing but digits.
    What the ear makes of a group it did not hear ("von von von") is not skipped:
    it ends the number, or the next group would be joined over a hole.

    Where more digits may follow, the core asks whether the number is whole, and only
    a yes heard behind that question keeps a joined one. A number said in one go
    is kept at once, as any other: the card of a call that ends here needs it."""
    begun, asked = state.phone_begun, state.number_question
    state.phone_begun = state.number_question = None
    heard = asked is not None and (state.last_say or "").endswith(asked)
    if begun is None or asked is None:
        named = _number_named(state, guest_text)
        if asked and not (named or state.number_question or heard):
            # The guest has not heard that the number is needed anew (`note_hole`).
            return _ask_about_the_number(state, asked)
        return named
    # The digits are a number already, and the core asked whether it is whole.
    number = whole_number(begun) if asked in _WHOLE else ""
    piece = dictated(guest_text)
    if piece is not None and piece[0]:
        return _number_joined(state, guest_text, begun, number, *piece, heard, asked)
    named = _number_named(state, guest_text, begun=True)
    if named or state.phone_begun:
        # "Nein, meine Nummer ist 0171 2345678": said anew.
        return _said_anew(state, number, named)
    if number:
        whole = number_is_whole(guest_text)
        if whole and not ends_in_digits(guest_text):  # "Ja, und 56"
            if heard:
                return number
            return _ask_about_the_number(state, SAY_NUMBER_DONE, begun)
        _number_taken_back(state, number)
        if whole is False and heard and asked == SAY_NUMBER_WHOLE:
            return _ask_about_the_number(state, SAY_NUMBER_GOES_ON, begun)
    elif piece is None and not whole_number(begun):
        return ""
    return _ask_about_the_number(state, SAY_NUMBER_AGAIN)


def _number_named(
    state: ConversationState, guest_text: str, *, begun: bool = False
) -> str:
    """The number of a turn read alone, and the question about it when it is
    only a first piece or may go on. `begun`: the core has just asked about the
    number."""
    named = names_a_phone_number(guest_text)
    if not (named or begun or state.asked_for_phone):
        return ""
    whole = next(iter(numbers_said(guest_text)), "")
    if whole:
        said = last_digits(guest_text)
        # A guest who dictates in groups ("0721 545 048" of "... 4").
        last = last_group(said) if begun else 0
        if may_go_on(whole, last) and ends_in_digits(guest_text):
            begun_with = said if whole_number(said) == whole else whole
            _ask_about_the_number(state, SAY_NUMBER_WHOLE, begun_with)
        return whole
    question = SENTENCE.split(state.last_said or "")[-1]
    if (
        # "01234" behind "Ihre Telefonnummer habe ich. Wie ist die Postleitzahl?".
        state.intent != "delivery"
        or named
        or begun
        or asks_for_a_phone_number(question, asked_before=True)
    ) and (first := first_digits(guest_text)):
        ask = SAY_NUMBER_WHOLE if whole_number(first) else SAY_NUMBER_GOES_ON
        _ask_about_the_number(state, ask, first)
    return ""


def _number_joined(
    state: ConversationState,
    guest_text: str,
    begun: str,
    number: str,
    piece: str,
    said: str,
    heard: bool,
    asked: str,
) -> str:
    """The begun digits with the piece behind them; `number` is what they are
    already, where the core asked whether it is whole, `said` what stands around the
    piece (`dictated`). Nothing is guessed: digits that may be the last group said
    again, a number begun anew or a correction end the number, and the guest is
    asked for the whole one."""
    before, more = begun.replace(" ", ""), piece.replace(" ", "")
    if said_anew(begun, piece):
        named = _number_named(state, guest_text, begun=True)
        sure = named and (named == number or not may_go_on(named))
        corrected = said == "no" and not number  # "Nein, 0722."
        repeated = more.startswith(before) or before.startswith(more)
        if sure or corrected or repeated:
            return _said_anew(state, number, named)
    elif number and said == "yes":
        if len(more) > 2 and before.endswith(more):
            return number  # "Ja, 1234." One or two may be more of them.
    elif not (
        said == "doubt"
        or begun.endswith(_HOLE)
        or asked == SAY_NUMBER_DONE
        or (said == "no" and not (number and heard))
        or said_again(begun, piece, corrected=said == "no")
        or too_long(national(f"{begun} {piece}"))
    ):
        _number_taken_back(state, number)
        joined = whole_number(f"{begun} {piece}")
        if joined and not may_go_on(joined, last_group(piece)):
            return joined
        ask = SAY_NUMBER_WHOLE if joined else SAY_NUMBER_NEXT
        return _ask_about_the_number(state, ask, f"{begun} {piece}")
    _number_taken_back(state, number)
    return _ask_about_the_number(state, SAY_NUMBER_AGAIN)


def _said_anew(state: ConversationState, number: str, named: str) -> str:
    """`named` in place of the `number` in question. The same one said again is
    whole."""
    if named and named == number:
        state.phone_begun = state.number_question = None
    else:
        _number_taken_back(state, number)
    return named


def _ask_about_the_number(
    state: ConversationState, question: str, begun: str | None = None
) -> str:
    state.phone_begun = national(begun) if begun else None
    state.number_question = question
    return ""


def _number_taken_back(state: ConversationState, number: str) -> None:
    """The number kept while the core asked whether it is whole is not: neither
    the tools nor a model may take it."""
    state.said_numbers.discard(number)
    if number and state.slots.get("phone") == number:
        del state.slots["phone"]
        if state.caller_phone:
            state.slots["phone"] = state.caller_phone


def note_hole(state: ConversationState, *, over: bool) -> None:
    """Call when the caller made a sound the ear has no words for: a click, or a
    group of the number ("acht") too short for it. The next digits are not joined
    over it. `over`: the caller had not heard the core's question to its end, so
    the sound was no answer to it: then no yes closes the number either."""
    begun, asked = state.phone_begun, state.number_question
    if begun is None:
        return
    if over and asked in _WHOLE:
        _number_taken_back(state, whole_number(begun))
        _ask_about_the_number(state, SAY_NUMBER_AGAIN)
    elif not begun.endswith(_HOLE):
        state.phone_begun = f"{begun} {_HOLE}"


def number_stands(state: ConversationState) -> bool:
    """Is the number the core asks about one the guest said in one go? It is kept
    already, and without an answer it stands."""
    number = whole_number(state.phone_begun) if state.phone_begun else ""
    return bool(number) and state.slots.get("phone") == number


def goes_on(state: ConversationState, begun: str | None, guest_text: str) -> bool:
    """Did the turn bring the next digits of the number `begun`? Call it after
    `note_guest_details`."""
    piece = dictated(guest_text)
    if begun is None or piece is None or not piece[0]:
        return False
    now = state.phone_begun or national(state.slots.get("phone") or "")
    return f"{begun}{piece[0]}".replace(" ", "") == now.replace(" ", "")


def hold_turn(state: ConversationState, sentence: str) -> None:
    """Keeps what the guest said so far (`whole_turn`) while the core answers with
    `number_question`. Call it before that question is said."""
    if state.held_turn is not None:
        state.held_turn.said = sentence
        return
    state.held_turn = HeldTurn(
        said=sentence,
        last_say=state.last_say,
        last_said=state.last_said,
        unheard_say=state.unheard_say,
    )


def whole_turn(
    state: ConversationState, guest_text: str, *, joined: bool, asked: bool
) -> str:
    """The turns held so far with this one, as the one sentence the guest said.
    Digits `joined` to the number go on with it in the same sentence (`goes_on`).
    Where the core had `asked` about the number, a plain answer ("Ja.", "Nein.")
    stays out: to the model it would answer the question before."""
    if state.held_turn is None:
        return guest_text
    said = state.held_turn.said
    if joined:
        digits = (dictated(guest_text) or ("",))[0]
        return f"{said.rstrip(' .,;:!?-')} {digits}"
    answers = asked and speaks_of_the_number_only(guest_text)
    return said if answers else f"{said} {guest_text}"


def release_turn(state: ConversationState) -> None:
    """The model reads `whole_turn` now, in answer to what the guest had heard
    before the first piece."""
    held, state.held_turn = state.held_turn, None
    if held is not None:
        state.last_say, state.last_said = held.last_say, held.last_said
        state.unheard_say = held.unheard_say


def note_intent(state: ConversationState, guest_text: str) -> None:
    """Keeps what the guest called for (`agent/intent.py`) for the turns after
    this one. It fills an empty `intent`, and a later word only changes pickup
    to delivery or back: it never replaces what else the state holds (a side
    question about taking the dog along, in a call about a table), and from
    the draft on `intent` follows the tools as before. It is also what the
    call log says the call was about (`agent/outcome.py`).

    And never against what the state shows already: a guest who gave a party
    size without the word for a table asks whether the leftovers can be taken
    along, and a guest whose order stands in the state asks at which table to
    wait.
    ponytail: a guest who changes their mind before a draft, or wants a second
    thing after a booking, keeps the first wish in the state until a tool of
    the other flow drafts. The model reads the change in the sentence itself,
    and from the first menu search on the state carries the order (`cart`)."""
    wish = heard(guest_text)
    if wish is None:
        return
    if state.intent is not None:
        # Pickup or delivery is the one thing a later word changes, until a
        # draft says which it is: "dann lieber abholen", "bitte doch liefern".
        # A bare order word is none: "ich möchte zweimal die 23 bestellen"
        # after "etwas liefern lassen" leaves the delivery (Codex PR #472).
        if (
            state.intent in _ORDER_WISHES
            and wish in _ORDER_WISHES
            and names_the_way(guest_text)
            and state.order_id is None
            and state.stage != "confirmed"
        ):
            state.intent = wish
        return
    # An order outranks table details, and those a search that may have been
    # only a question about the menu.
    if state.cart:
        shown = _ORDER_WISHES
    elif state.slots.keys() & {"party_size", "reserved_for"}:
        shown = ("reservation",)
    elif state.seen_items:
        shown = _ORDER_WISHES
    else:
        shown = (wish,)
    if wish in shown:
        state.intent = wish


_FLAG: TypeAdapter[bool] = TypeAdapter(bool)
_LINES: TypeAdapter[list[OrderItemIn]] = TypeAdapter(
    Annotated[list[OrderItemIn], Field(max_length=MAX_ITEMS)]
)


def cart_lines(raw: Any) -> list[dict[str, Any]]:
    """`items` of draft_order, or the `cart` of a model, as the lines the state
    keeps: the same check as draft_order, and one form for the same order
    (`options: []` and no options are the same line). Raises pydantic's
    `ValidationError`. Which dishes a line may name is not checked here
    (`guards.take_cart`)."""
    lines = []
    for item in _LINES.validate_python(raw):
        line: dict[str, Any] = {
            "menu_item_id": str(item.menu_item_id),
            "quantity": item.quantity,
        }
        if item.options:
            line["options"] = [option.model_dump() for option in item.options]
        if note := (item.note or "").strip():
            line["note"] = note
        lines.append(line)
    return lines


def replace_cart(state: ConversationState, lines: list[dict[str, Any]]) -> None:
    """The order as the model now understands it. A change after the readback
    is a correction: the draft that was read out is no longer what the guest
    wants, and a later yes must not confirm it (CLAUDE.md §2 rule 3)."""
    if same_order(lines, state.cart):
        # The state keeps the sequence that was read out (Codex PR #237, P2).
        return
    if (
        state.stage == "confirmed"
        and not state.cart
        and same_order(lines, state.booked_cart)
    ):
        # The order just booked, sent again by a model that keeps nothing
        # between turns: no open order, or a later handover tells the guest
        # it is not placed (#207, Codex PR #347). Only while no new order is
        # being put together: one corrected back to the booked lines is taken
        # (Codex PR #415).
        # shortcut: an identical second order right after the booking reads
        # as the repeat; a draft sent with it as `cart` in the same answer is
        # refused (`guards._drafts_the_cart`), one without a `cart` goes
        # through. Track a started order if that shows in calls.
        return
    order_corrected(state)
    state.cart = lines


def same_order(lines: list[dict[str, Any]], other: list[dict[str, Any]]) -> bool:
    """The same order, whatever the sequence of its lines and options and the
    spelling of an option."""
    return _as_set(lines) == _as_set(other)


def _as_set(lines: list[dict[str, Any]]) -> list[str]:
    """Lines for comparison. Sorted, not a set: two equal lines are two."""
    return sorted(line_key(line) for line in lines)


def line_key(line: dict[str, Any]) -> str:
    """One line for comparison, whatever the sequence and spelling of its
    options."""
    return json.dumps(
        {
            **line,
            "options": sorted(
                (option_key(option["group"]), option_key(option["name"]))
                for option in line.get("options", [])
            ),
        },
        sort_keys=True,
    )


def draft_replaced(state: ConversationState, name: str) -> None:
    """The guest named an allergy after the draft (`name`) was read out
    (`loop.py`): the draft may not carry it, and a yes must not confirm it
    (Codex PR #368, P1)."""
    if state.stage == "readback_pending":
        _drop_readback(state, name)


def order_dropped(state: ConversationState) -> None:
    """The guest cancelled the order read back before their yes (#678):
    nothing was booked, so the draft and its lines go, and no later yes can
    confirm it. The row stays a draft, as every draft a guest walked away
    from. A heard table the order took the place of stays open, and is kept
    for the card at the call's end (`table_left_by_drop`)."""
    state.table_left_by_drop = state.table_heard
    _drop_readback(state, "draft_order")
    state.cart = []
    state.order_note = None
    state.kept_question = None
    # What the guest said before the cancel is answered with it.
    state.held_turn = None


def order_corrected(state: ConversationState) -> None:
    """Drops the draft that waits for its yes, an order or a reservation. A
    reservation too: the guest who goes on with the order after a table was
    read back has moved on, as with a menu search (`_supersedes`), and a yes
    to a question about the order must not book the table (Codex PR #237, P1)."""
    if state.stage == "readback_pending":
        _drop_readback(state, "draft_order")


def apply_tool_result(
    state: ConversationState,
    name: str,
    result: ToolResult,
    args: dict[str, Any] | None = None,
) -> list[str]:
    """Schreibt ein erfolgreiches Tool-Ergebnis in den Zustand. Fehlschläge ändern
    den Zustand nicht: das Modell entscheidet auf Basis von `say`/`error_code`,
    was als Nächstes versucht wird (Verständnis-Leiter, T-2.2).

    Ausnahme: der Gast korrigiert nach dem Vorlesen. Dann ist der vorgelesene
    Entwurf nicht mehr, was er will, auch wenn die Korrektur scheitert.

    A second exception: a refusal of `confirm` or `draft_order` that names a
    dish gone from the menu takes it out of the order (`_dish_gone`, #1184).

    Returns the guest details the core kept in `slots` itself (`_keep_table`),
    for the understanding ladder."""
    # A refused confirm forgets the table heard only when that table was the
    # draft refused: an order's dish gone at its yes leaves it open (#1126).
    if name in _CORRECTING_THE_TABLE or (
        _refused_for_good(name, result) and state.reservation_id == state.table_heard
    ):
        state.table_heard = None
    if state.stage == "readback_pending" and _supersedes(name, result):
        _drop_readback(state, name)
    if state.stage == "readback_pending" and _refused_for_good(name, result):
        # The intent stays: the guest still wants the table or the order, only
        # not this draft. `_drop_readback` would set it from the tool's name.
        intent = state.intent
        _drop_readback(state, name)
        state.intent = intent
    if not result.ok:
        if name in ("confirm", "draft_order") and (
            gone := result.data.get("menu_item_id")
        ):
            _dish_gone(state, str(gone))
        return []
    status = result.data.get("status", "draft")
    if name in ("create_reservation", "draft_order") and status != "draft":
        # The same key replays a draft that was decided since: the confirmed
        # order comes back as it is, no new draft to read out (Codex PR #347).
        # A cancelled one takes the booking sentence back (Codex PR #347).
        if status == "cancelled":
            state.booking_say = None
        return []
    kept: list[str] = []
    # Aktiv ist der Vorgang, der zuletzt vorgelesen wurde: wechselt der Gast
    # zwischen Reservierung und Bestellung, faellt die andere ID heraus. Sonst
    # stuenden zwei bestaetigbare Vorgaenge im Prompt, und das naechste Ja
    # koennte den verlassenen bestaetigen (Codex PR #127).
    if name == "create_reservation":
        state.intent = "reservation"
        state.reservation_id = uuid.UUID(result.data["reservation_id"])
        state.order_id = None
        state.stage = "readback_pending"
        state.booking_say = None
        state.table_note = _note_of(args)
        _to_read_out(state, result)
        kept = _keep_table(state, args or {}, with_time=True)
    elif name == "draft_order":
        state.intent = (args or {}).get("type", "pickup")
        state.order_id = uuid.UUID(result.data["order_id"])
        state.reservation_id = None
        state.stage = "readback_pending"
        state.booking_say = None
        state.order_note = _note_of(args)
        _to_read_out(state, result)
        # The order in the state is the one that was read out, also when the
        # model drafted without writing `cart` first: a correction after the
        # readback starts from these lines.
        with suppress(ValidationError):
            state.cart = cart_lines((args or {}).get("items"))
    elif name == "check_slot":
        free = result.data.get("available") is True
        kept = _keep_table(state, args or {}, with_time=free)
    elif name == "search_menu":
        _note_search(state, result.data)
    elif name == "find_customer":
        state.customer = {
            "found": result.data["found"],
            "address_id": result.data["address_id"],
        }
    elif name == "get_item_details":
        # Read as the tool read it: "true" is a yes there too.
        with suppress(ValidationError):
            if _FLAG.validate_python((args or {}).get("allergen_question")):
                state.allergy_talk = True
    elif name == "get_service_status":
        flags = {
            key: result.data[key]
            for key in SERVICE_FLAGS
            if isinstance(result.data.get(key), bool)
        }
        # Only a whole answer: a flag that is missing is unknown, never "no".
        if len(flags) == len(SERVICE_FLAGS):
            state.service = flags
    elif name == "confirm":
        if state.order_id is not None:
            # Booked: no longer an order that is being put together. The
            # lines stay known, so the same cart sent again is no new order
            # (`replace_cart`, #207).
            state.booked_cart, state.cart = state.cart, []
        state.stage = "confirmed"
        # Booked: nothing waits to be read out. Left in place, the sentence
        # would go back to the model with the next turn, as if it still had to
        # read a draft that no longer is one (Codex PR #258).
        state.readback = None
        state.readback_heard = False
    elif name == "create_callback":
        state.stage = "callback"
    elif name == "transfer_to_team" and result.data.get("available"):
        state.transferred = True
        state.stage = "transferred"
        state.transfer_to = result.data.get("transfer_to")
    return kept


def _keep_table(
    state: ConversationState, args: dict[str, Any], *, with_time: bool
) -> list[str]:
    """A good `check_slot` or table draft keeps its table in `slots`, so the
    turn that brings name and phone can draft without the model writing it
    down again. The workbench model left it out and asked for the time anew
    (G1 run of 14.12.2026, #1104). These are the model's tool arguments, not
    the database's answer: the size is one the guest said (`guards`, #1183),
    the time is the one the model checked or drafted, and the read-back with
    the guest's yes still decides (rule 3). `create_reservation` asks for
    availability again.

    A taken time leaves `slots` as they were: the domain's other times name
    no day, so the day the guest named, or a free time kept before, must stay
    (deep review of #1104; Codex PR #104, P1). A refused call
    (`ok` false) keeps nothing; `apply_tool_result` returns before."""
    kept = []
    with suppress(ValidationError):
        state.slots["party_size"] = _COUNT.validate_python(args.get("party_size"))
        kept.append("party_size")
    if with_time and args.get("reserved_for"):
        state.slots["reserved_for"] = args["reserved_for"]
        kept.append("reserved_for")
    return kept


def _dish_gone(state: ConversationState, item_id: str) -> None:
    """The domain refused a dish that went sold out or off the menu after the
    guest chose it (#1184). It leaves the order the core keeps, all its lines,
    and counts as gone from now on: the same order sent again, as `cart` or
    as a draft, is stopped by the core (`guards.take_cart`, `guards.refusal`),
    and the guest does not hear the refusal twice. A later search that finds
    it again writes it anew (`_note_search`)."""
    state.cart = [line for line in state.cart if line["menu_item_id"] != item_id]
    if item_id in state.seen_items:
        state.seen_items[item_id]["gone"] = True
    state.gone_dish_asked = True


def _note_of(args: dict[str, Any] | None) -> str | None:
    note = (args or {}).get("note")
    return note if isinstance(note, str) and note.strip() else None


def _to_read_out(state: ConversationState, result: ToolResult) -> None:
    """A new draft is a new sentence, and nobody heard it yet: a read-back of
    the draft before it does not count for this one."""
    state.readback = result.data.get("readback")
    state.readback_heard = False
    # The draft read out is what the guest answers next, not a question
    # before it (#1114; #1245 review, finding 15).
    state.kept_question = None


def _note_search(state: ConversationState, data: dict[str, Any]) -> None:
    """Remembers which dishes a search delivered and how sure it was. A sentence
    with several positions carries one result per part (`agent/dispatch.py`)."""
    parts = data.get("positions") if data.get("match_type") == "positions" else [data]
    allergic = [
        part
        for part in parts or []
        if (wish := part.get("wish")) and wish.get("kind") == "allergy"
    ]
    # A new sentence with an allergy replaces the dishes of the one before,
    # also one whose allergy waits for its dishes (`data["allergy"]`, #1084)
    # (`guards.ask_for_the_dish`).
    if allergic or data.get("allergy"):
        # A dish that is out is no dish of the order (`dispatch._search_menu`);
        # the same dish twice is named once.
        waiting = dict.fromkeys(
            f"Nummer {spoken_card(str(hit['number']))} {hit['name']}"
            for part in allergic
            if not part["wish"].get("ingredient")
            and part.get("match_type") in CLEAR_MATCHES
            and (hit := (part.get("results") or [None])[0])
            and not hit.get("sold_out")
        )
        state.allergy_dishes = list(waiting) if len(waiting) > 1 else []
    for part in parts or []:
        hits = part.get("results") or []
        clear = part.get("match_type") in CLEAR_MATCHES
        if clear:
            # The hit of a clear match is its first result, as everywhere else.
            hits = hits[:1]
            state.known_item_ids.update(str(h["menu_item_id"]) for h in hits)
        for h in hits:
            state.seen_items[str(h["menu_item_id"])] = _seen(h)
        if not clear:
            for h in hits:
                state.offered_items[str(h["menu_item_id"])] = (
                    str(h.get("number") or ""),
                    str(h.get("name") or ""),
                )


def search_question(result: ToolResult, said: str | None) -> KeptQuestion | None:
    """The question a `search_menu` result asks about which dish was meant
    (#1244): its one unclear part, with the dishes it offers, its wish and
    the guest's sentence. None for a clear result, a failed one, or one with
    two unclear parts: one question for a whole sentence is step 3's. Kept
    only once the turn ends with it said (`loop._keep_question`)."""
    if not result.ok:
        return None
    data = result.data
    parts = (
        [part for part in data.get("positions") or [] if part.get("ok")]
        if data.get("match_type") == "positions"
        else [{**data, "say": result.say}]
    )
    unclear = [
        part
        for part in parts
        if part.get("match_type") == "ambiguous"
        and part.get("results")
        and part.get("say")
    ]
    if len(unclear) != 1:
        return None
    part = unclear[0]
    wish = part.get("wish")
    return KeptQuestion(
        choices=len(part["results"]),
        say=part["say"],
        wish=wish.get("text") if isinstance(wish, dict) else None,
        # Its start, where the dish is: the state stays of constant size.
        said=said[:LAST_SAY_MAX] if said else None,
    )


def _seen(hit: dict[str, Any]) -> dict[str, Any]:
    """What the state keeps of a search hit. Of the options the groups with the
    names to choose from: no price, the total comes from draft_order (CLAUDE.md
    §2 rule 1). `required` is shown to the model as `open` while nothing is
    chosen; both lists are what `guards.take_cart` checks a line against."""

    def groups(required: bool) -> list[dict[str, Any]]:
        return [
            {
                "group": group["group"],
                "options": [option["name"] for option in group.get("options", [])],
            }
            for group in hit.get("option_groups") or []
            if bool(group.get("required")) is required
        ]

    return {
        "number": str(hit.get("number") or ""),
        "name": str(hit.get("name") or ""),
        # As of this search; for `guards.take_cart`, never shown to the model.
        # A refusal of the domain adds "gone" later (`_dish_gone`).
        "sold_out": bool(hit.get("sold_out")),
        "required": groups(True),
        "optional": groups(False),
        # The options that change the price, which no note may order
        # (`guards.take_cart`, #1120 (c)), as [group, name]; never shown to the
        # model. Not the register's deductions ("Ohne Fleisch" -1,00 EUR): a
        # removal stays a note at the full price (docs/24, `wishes.kitchen_note`).
        "priced": [
            [group["group"], option["name"]]
            for group in hit.get("option_groups") or []
            for option in group.get("options", [])
            if option.get("price_delta_cents") and not names_a_removal(option["name"])
        ],
    }


# Tools, mit denen eine Korrektur nach dem Vorlesen beginnt: eine Reservierung ueber
# check_slot, eine Bestellung ueber draft_order (prompts/system_v3.md).
_CORRECTING = frozenset({"check_slot", "create_reservation", "draft_order"})
# Eine Korrektur der Gerichte beginnt mit search_menu: das loest den
# vorgelesenen Entwurf ab, erfolgreich oder nicht - endet der Zug mit einer
# Rueckfrage, darf ein Ja darauf nicht den alten bestaetigen (Codex PR #127, P1).
# get_item_details nicht: es beantwortet eine Frage (Allergene, Beschreibung) und
# aendert nichts; eine andere Option geht nur ueber draft_order (Codex PR #127, P2).
_MENU_LOOKUP = frozenset({"search_menu"})
_CORRECTING_THE_TABLE = frozenset({"check_slot", "create_reservation"})
_PICKUP_TOOLS = frozenset({"draft_order"}) | _MENU_LOOKUP


def _supersedes(name: str, result: ToolResult) -> bool:
    """Loest dieser Aufruf den vorgelesenen Entwurf ab, ohne selbst einen neuen
    zu liefern? Ein neuer Entwurf ersetzt die ID ohnehin; ein gescheiterter
    draft_order oder create_reservation und jede neue Slotpruefung liefern
    keinen, und der alte bliebe bestaetigbar. Das naechste Ja bestaetigte dann
    den Entwurf, den der Gast gerade korrigiert hat (Codex PR #127, P1)."""
    if name == "check_slot" or name in _MENU_LOOKUP:
        return True
    return name in _CORRECTING and not result.ok


def _refused_for_good(name: str, result: ToolResult) -> bool:
    """`confirm` reached the domain and the domain said no to the draft itself:
    its seats went to someone else, or it was cancelled (`conflict`). It can
    never be confirmed as it is. Left in the state it would still wait for its
    yes, and a "Ja" to the next question would try again and book it once the
    reason has passed (Codex PR #256). Any other failure of `confirm` is a slip
    of the call (`invalid_input`, `not_found` on a wrong `entity`) and says
    nothing about the draft.

    The core's own refusal (`guards.py`: no yes from the guest) is a conflict
    too, and it comes through here like a tool result. It is about the guest's
    sentence, not about the draft, which stays; it is told apart by its `hint`,
    which only the core sets.

    A delivery whose address left every zone since the read-back is refused
    as `out_of_zone` (#1186), the code the call log keeps for #524: the same
    for the draft, which can never be confirmed as it is."""
    return (
        name == "confirm"
        and not result.ok
        and result.error_code in ("conflict", "out_of_zone")
        and result.hint is None
    )


def _drop_readback(state: ConversationState, name: str) -> None:
    """Die Absicht folgt dem Ablauf, der den alten Entwurf abloest: wechselt der
    Gast von der Bestellung zum Tisch und der Slot ist belegt, geht es danach um
    Alternativen, nicht mehr um die Abholung (Codex PR #127, P2)."""
    state.order_id = None
    state.reservation_id = None
    state.readback = None
    state.readback_heard = False
    if name not in _PICKUP_TOOLS:
        state.intent = "reservation"
    elif state.intent != "delivery":
        state.intent = "pickup"
    state.stage = "collecting"
