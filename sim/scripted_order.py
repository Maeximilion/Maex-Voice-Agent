"""Pickup order in the rule-based stand-in model (`sim/scripted_llm.py`).

The flow from `prompts/system_v3.md` §Ablauf: dishes via `search_menu`, ask
for mandatory options, name and phone number, `draft_order`, read back,
`confirm` on a yes. A delivery adds `find_customer`, the address and
`check_delivery` before the draft. Like the rest of the script this only recognises patterns
and guesses nothing: a position enters the cart only with a `menu_item_id`
from `search_menu`; with several hits they are offered, never one chosen
(CLAUDE.md §2 rule 2). Names of dishes and options come from the tool results,
never from this module.
"""

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from api.agent.dispatch import SAY_ALLERGY_SCOPE
from api.agent.guards import SAY_ASK_ALLERGY
from api.agent.llm import LLMError, LLMTurn, ToolCall
from api.domain.menu.normalize import normalize_query
from api.domain.menu.numberwords import (
    NO_PREFIXES,
    CardFormat,
    canonical_card,
    find_quantity,
    fold,
    parse_cardinal,
    sole_item_number,
)
from api.domain.menu.search import (
    SAY_ALLERGY_NOTED,
    SAY_NOT_FOUND,
    SAY_SOLD_OUT,
    say_allergy_note,
    say_for_wish,
    say_understood,
)
from api.domain.menu.wishes import (
    ALLERGY_NOTE,
    classify_wish,
    kitchen_note,
    names_an_order,
    which_answer,
)
from api.schemas.menu import MenuHit, OptionGroup, Wish
from api.schemas.orders import NOTE_MAX

SAY_WHAT = "Was möchten Sie bestellen?"
SAY_MORE = "Darf es noch etwas sein?"
SAY_NAME = "Auf welchen Namen darf ich die Bestellung notieren?"
SAY_PHONE = "Unter welcher Telefonnummer sind Sie erreichbar?"
SAY_RESTART = "Dann noch einmal von vorn: was möchten Sie bestellen?"
# A surcharge without a `reason` on the menu: no reason is made up (prompt
# rule "Grund für einen Aufpreis: nur `reason`").
SAY_NO_REASON = "Der Aufpreis steht so in der Karte."
# "Warum kostet das mehr?" about a chosen surcharge: a German word pattern
# Maxi allowed for the stand-in (25.11.2026, #1023). Narrow on purpose: it
# matches only a why clause at the start of the sentence ("Ich weiß nicht,"
# may open it) and stops at the first joining word or punctuation, so what
# follows is searched as before: "Ich weiß nicht, warum das teurer ist, aber
# ich möchte noch die 23." stays an order of the 23 (Codex PR #1023, P1).
_WHY_MORE = re.compile(
    r"^\W*(?:(?:ich\s+wei(?:ß|ss)\s+nicht|keine\s+ahnung)\W+)?"
    r"(?:warum|wieso|weshalb)\b[^,;.!?]*?\b(?:kostet|teurer|aufpreis)\b"
    r"(?:\s+(?!(?:aber|und|dann|ich|wir)\b)[^\s,;.!?]+)*"
    r"[\s,;.!?]*(?:(?:aber|und|dann)\b\W*)?",
    re.IGNORECASE,
)
# Words after the why question that order nothing ("Warum kostet das mehr, bitte?").
_POLITE = frozenset({"bitte", "danke", "denn", "eigentlich"})
# An allergy without its ingredient: the model asks (Maxi, 15.11.2026), with
# the fixed question of an allergy turn (#798); the variant with the dish
# while another one is open too (Codex PR #139, P1) is refused in such a turn
# and said as the fixed one (`scripted_llm`).
SAY_ALLERGY_WHICH = SAY_ASK_ALLERGY
SAY_ALLERGY_WHICH_FOR = "Wogegen sind Sie bei {name} allergisch?"
# How a guest says that an allergy holds for every dish of the sentence.
_EVERY_DISH = frozenset({"alle", "allen", "alles", "beide", "beiden"})
SAY_ADDRESS = (
    "An welche Adresse dürfen wir liefern? Bitte nennen Sie Postleitzahl, Ort, "
    "Straße und Hausnummer."
)
# The fields of an address the script needs for `check_delivery`.
ADDRESS_FIELDS = ("postal_code", "city", "street", "house_number")

# Whoever says this is done with the dishes.
DONE_PHRASES = ("nein", "das war", "das wars", "nichts mehr", "alles", "sonst nichts")
CLEAR_MATCHES = ("exact_number", "alias", "fuzzy_single")
# Before the leading number word: articles and markers do not count.
_LEAD_SKIP = frozenset({"die", "der", "das", "den", "nummer", "nr"})


@dataclass
class CartItem:
    menu_item_id: str
    number: str
    name: str
    quantity: int
    options: list[dict[str, str]] = field(default_factory=list)
    # Mandatory groups without a choice: [{"group": ..., "options": [names]}]
    pending: list[dict[str, Any]] = field(default_factory=list)
    # Note for the kitchen ("ohne Karotten", an allergy), T-4.10.
    note: str | None = None
    # Options chosen with a surcharge and their `reason` from the menu, for
    # "Warum kostet das mehr?"; never sent to `draft_order`.
    surcharges: list[tuple[str, str | None]] = field(default_factory=list)


@dataclass(frozen=True)
class MenuNumbers:
    """What the script knows about the card numbers of the active menu: the
    format for spoken forms ("S zwölf", "Sushi zwölf") and the numbers
    themselves, as search_menu compares them (`canonical_card`). Read from the
    database by the caller (`sim/session.py`), never from this module."""

    card: CardFormat = NO_PREFIXES
    numbers: frozenset[str] = frozenset()

    @classmethod
    def from_items(cls, items: Iterable[tuple[str, str]]) -> "MenuNumbers":
        """From (number, category) of the active dishes."""
        rows = list(items)
        return cls(
            CardFormat.from_items(rows),
            frozenset(canonical_card(number) for number, _ in rows),
        )


class PickupScript:
    """Ein Objekt je Anruf, gehalten vom `ScriptedLLM`.

    `menu` reads the card numbers of the active menu when an answer has to be
    told apart from an order. Without it the script knows no menu: only plain
    numbers by rule A count ("Nummer 12", "die 25g")."""

    def __init__(self, menu: Callable[[], MenuNumbers] | None = None) -> None:
        self._menu = menu or MenuNumbers
        self.cart: list[CartItem] = []
        self.phase = "dishes"  # dishes · choose · option · more · customer
        # A delivery (docs/05 §Lieferung): the guest said so, or still means it
        # after `out_of_zone`, which takes it back.
        self.delivery = False
        # `find_customer` was asked; the default address it gave, once the
        # guest's yes stands; the question for it is open; the address
        # `check_delivery` accepted.
        self._looked_up = False
        self._stored_address: str | None = None
        self._same_open = False
        self._use_stored = False
        self._checked: tuple[Any, ...] | None = None
        self._suggestions: list[dict[str, Any]] = []
        self._suggestion_query = ""
        self._suggestion_wish: dict[str, Any] | None = None
        # The order_id whose readback is currently open. After a no it is gone:
        # the conversation state stays readback_pending until a new draft
        # comes, and a later yes would otherwise confirm the discarded order
        # (CLAUDE.md §2 rule 3).
        self.readback_for: str | None = None
        # Its sentence: an order's states the time before its question, and
        # "Alles klar" to that is the yes (#678).
        self.readback: str | None = None
        # Further unclear parts of a sentence: one follow-up question after the
        # other, none drops out silently. After the first answer the next one
        # is searched.
        self._later: list[str] = []
        # What should be said before a deferred search ("Gern, Nummer 23."): a
        # turn is a sentence or a tool call, never both.
        self._carry: str | None = None
        # The position for which "Wogegen sind Sie allergisch?" is open: the
        # answer is the ingredient, not a dish (Codex PR #139, P1).
        # Several positions: each one separately, in order (Codex PR #139, P1).
        self._allergy_for: list[CartItem] = []
        # An allergy said with several dishes and the dishes of that sentence:
        # SAY_ALLERGY_SCOPE is open until the answer names its dishes.
        self._allergy_scope: tuple[dict[str, Any], list[CartItem]] | None = None
        # The same, while a dish of that sentence is still to be chosen: the
        # allergy and where the sentence's dishes begin in the cart.
        self._scope_waiting: tuple[dict[str, Any], int] | None = None
        # If several are open, each question names its dish.
        self._allergy_named = False
        # What is asked after the allergy: never two questions at once,
        # otherwise "Nummer 12" would be the ingredient (Codex PR #139, P1).
        self._after_allergy: str | None = None
        # The position, its hit, the wish and the question for which "Meinen
        # Sie Reis bei Beilage oder bei Extra?" is open: the answer is the
        # group, not a dish (Codex PR #139).
        self._group_for: list[tuple[CartItem, dict[str, Any], dict[str, Any], str]] = []
        # The open follow-up question while an answer is being searched again.
        self._reopen: tuple[list[dict[str, Any]], str] | None = None
        # A correction at the read-back that is being looked up: the cart line
        # it replaces and the quantity, if the guest said one.
        self._replace: tuple[int, int | None] | None = None
        # A corrected order waits for the mandatory choice of its new dish:
        # with the answer it is complete again and goes back to the read-back.
        self._complete = False
        # The note for the whole order, once the core asked for one.
        self._order_note: str | None = None
        # What `get_service_status` said when neither pickup nor delivery takes
        # an order: every later sentence gets it again, no dish is asked for.
        self.closed: str | None = None

    # -- Customer turn ------------------------------------------------------

    def start(
        self, prefix: str | None = None, patch: dict[str, Any] | None = None
    ) -> LLMTurn:
        return LLMTurn(say=_join(prefix, SAY_WHAT), state_patch=patch or None)

    def on_customer(
        self, text: str, slots: dict[str, Any], patch: dict[str, Any]
    ) -> LLMTurn:
        if self.closed:
            return LLMTurn(say=self.closed, state_patch=patch or None)
        if self._same_open:
            self._same_open = False
            self._use_stored = _agrees(text)
            return self._next(slots, patch)
        if self._allergy_scope:
            return self._answer_scope(text, slots, patch)
        if self._allergy_for:
            return self._answer_allergy(text, slots, patch)
        if self._group_for:
            return self._answer_group(text, slots, patch)
        if self.phase == "choose":
            # "Nein, die 13": what follows the no can still name one of the
            # offered dishes - a choice with the quantity and the wish of the
            # question, not a new search (review PR #178).
            other = None if _finishes(text) else _replacement(text)
            hit = self._pick_suggestion(text) or (
                self._pick_suggestion(other, agree=False) if other else None
            )
            if hit is not None and hit.get("sold_out"):
                # Out today: do not add it, say so and offer the rest. Otherwise
                # draft_order would reject the cart and the order would never
                # be completed (Codex PR #133).
                sold = SAY_SOLD_OUT.format(name=hit["name"])
                self._suggestions = [h for h in self._suggestions if h is not hit]
                if self._suggestions:
                    return LLMTurn(
                        say=_join(sold, _offer(self._suggestions)),
                        state_patch=patch or None,
                    )
                self.phase = "dishes"
                return self._next(slots, patch, lead=sold)
            if hit is not None:
                # Quantity from the answer ("einmal die dreizehn", also without
                # a marker: "zwei Pho Bo", "zwei Nummer dreizehn"), else from
                # the question the suggestions belong to ("zwei Suppen") (Codex
                # PR #133). After a no the replacement says it: "Nein, lieber
                # zwei Nummer 13" (Codex PR #178).
                quantity = _stated_quantity(other or text, hit) or _quantity(
                    self._suggestion_query, hit
                )
                wish = self._add(
                    hit, self._suggestion_query, quantity, self._suggestion_wish
                )
                lead = _wish_sentence(hit, wish, text)
                # Only here is the follow-up question answered. Cleared in _add,
                # a clear part in the same sentence lost the open question
                # (Codex PR #130).
                self._suggestions = []
                self.phase = "dishes"
                return self._next(slots, patch, lead=lead)
            # "Nein, das wars" or "keine davon": the suggestions are discarded.
            # Searched again, the words found no dish, and the same question
            # would come back forever (Codex PR #133).
            if _finishes(text) or _rejects(text):
                self._suggestions = []
                # "keine davon, lieber Frühlingsrollen": only the rejection is
                # settled, the dish named with it is searched (Codex PR #133).
                if other:
                    self.phase = "dishes"
                    return _search(other, patch)
                self.phase = "customer" if _finishes(text) and self.cart else "dishes"
                return self._next(slots, patch)
            # None of the offered ones: another dish, search again with its own
            # quantity - putting the one from the question on it would be a
            # guess (review PR #133). That settles the follow-up question
            # (Codex PR #130, P1) - unless the search finds nothing: then it is
            # asked again instead of the position vanishing silently
            # (on_search_failed).
            self._reopen = (self._suggestions, self._suggestion_query)
            self.phase = "dishes"
            self._suggestions = []
            return _search(text, patch)
        surcharge = next(
            (i.surcharges[-1] for i in reversed(self.cart) if i.surcharges), None
        )
        why = _WHY_MORE.match(text) if surcharge else None
        rest = text[why.end() :] if why else ""
        ordering = bool(set(_words(rest)) - _POLITE)
        if (
            surcharge
            and why
            # "Warum kostet die 23 mehr?" names a dish: searched as before.
            and not _orders_something(why.group(0), self._numbers())
            and (not ordering or self.phase in ("dishes", "more"))
        ):
            # The reason of the last surcharge comes from the menu.
            option, reason = surcharge
            answer = (
                f"Der Aufpreis für {option}: {reason.rstrip('.')}."
                if reason
                else SAY_NO_REASON
            )
            if ordering:
                # "..., aber ich möchte noch die 23": the rest is searched on
                # its own, the answer is said before its result.
                self._carry = _join(self._carry, answer)
                return _search(rest, patch)
            return self._next(slots, patch, lead=answer)
        if self.phase == "option":
            return self._answer_option(text, slots, patch)
        if self.phase == "more":
            if _is_done(text):
                self.phase = "customer"
                return self._next(slots, patch)
            return _search(text, patch)
        if self.phase == "customer":
            return self._next(slots, patch, understood=bool(patch))
        return _search(text, patch)

    def on_lookup(
        self, data: dict[str, Any], say: str | None, slots: dict[str, Any]
    ) -> LLMTurn:
        """What `find_customer` said: only ids and the question (L12)."""
        if data.get("address_id") and say:
            self._stored_address = data["address_id"]
            self._same_open = True
            return LLMTurn(say=say)
        return self._next(slots, {})

    def on_zone(self, slots: dict[str, Any]) -> LLMTurn:
        self._checked = _address(slots)
        return self._next(slots, {})

    def takes_address(self, slots: dict[str, Any]) -> bool:
        """The next sentence answers the question for the address."""
        return (
            self.delivery
            and self.phase == "customer"
            and not self._use_stored
            and self._checked != _address(slots)
        )

    def on_order_refused(
        self, tool: str | None, code: str | None, hint: str | None = None
    ) -> None:
        """The tool's sentence offers pickup, asks for one more dish, or asks
        for the address again: a stored one the name did not recognize is off.
        A `confirm` the domain refused for good drops the read-back, as in the
        core (`state._refused_for_good`): no later yes goes to that order. The
        core's own refusal carries a `hint` and keeps the draft."""
        if tool == "confirm" and code in ("conflict", "out_of_zone") and hint is None:
            self.readback_for = None
        if code == "out_of_zone":
            self.delivery = self._use_stored = False
            self.phase = "more" if self.phase == "dishes" else self.phase
        elif code == "below_minimum":
            self.phase = "more"
        elif tool == "draft_order" and code == "invalid_input":
            self._use_stored = False

    def on_new_address(self, slots: dict[str, Any], patch: dict[str, Any]) -> LLMTurn:
        """A correction of the address at the read-back: the core took the
        draft back, the zone is checked again and a new draft is read out."""
        self.readback_for = None
        return self._next(slots, patch)

    def on_draft(self, data: dict[str, Any]) -> LLMTurn:
        self.readback_for = data["order_id"]
        self.readback = data["readback"]
        return LLMTurn(say=data["readback"])

    def to_pickup(self, slots: dict[str, Any]) -> LLMTurn:
        """ "So lange? Dann hole ich es doch ab" (#678): the same order drafted
        again for pickup, without the address, read back with its own time."""
        self.readback_for = None
        self.delivery = self._use_stored = False
        return LLMTurn(tool_call=ToolCall("draft_order", self._draft_args(slots)))

    def draft_now(self, slots: dict[str, Any]) -> LLMTurn:
        """The draft the core asks for instead of a question
        (`guards.late_read_back`). A cart is emptied only by a restart: then
        the question goes once more, and the core lets a second one through."""
        if self.cart:
            return LLMTurn(tool_call=ToolCall("draft_order", self._draft_args(slots)))
        return LLMTurn(say=SAY_RESTART)

    def on_readback(self, yes: bool, text: str = "") -> LLMTurn:
        order_id = self.readback_for
        if yes and order_id:
            return LLMTurn(
                tool_call=ToolCall(
                    "confirm", {"entity": "order", "entity_id": order_id}
                )
            )
        # After a no the draft that was read back stays a draft and is never
        # confirmed (rule 3), whatever follows.
        self.readback_for = None
        fix = self._correction(text)
        if fix is None:
            # A correction that is not one clear number is not guessed but taken
            # anew.
            return self._restart()
        # "Falsch, ich meinte die Nummer 25c": that one dish is looked up and
        # replaced, the rest of the order stays, and the new order is read back
        # before any yes (Maxi, 12.10.2026).
        at, card, quantity = fix
        self._replace = (at, quantity)
        return _search(f"Nummer {card}", {})

    def _numbers(self) -> MenuNumbers:
        """The card numbers of the active menu, read while a sentence of the
        guest is parsed, outside any tool call. If they cannot be read, that is
        an outage like a model that does not answer: the loop hands the call
        to the team on `LLMError` (rule 5, Codex PR #271), where any other
        exception would end the call."""
        try:
            return self._menu()
        except Exception as exc:
            raise LLMError("the card numbers of the menu could not be read") from exc

    def _restart(self) -> LLMTurn:
        self.cart = []
        self.phase = "dishes"
        return LLMTurn(say=SAY_RESTART)

    def _correction(self, text: str) -> tuple[int, str, int | None] | None:
        """The cart line a no at the read-back replaces, the card number named
        instead, and the quantity if one was said. Only where it is no guess:
        behind the no the sentence is one card number and nothing else (rule A,
        `sole_item_number`), so "um 13 Uhr" or "in 24 Minuten" name no dish; no
        word adds a dish or takes one away ("und noch die 13", "und die 13",
        "die 24 nicht");
        and there is exactly one line the number can stand for - the one with
        the same digits ("25c" for a 25d that was read back, "S12" for the 12),
        else the only line of the order. A number that went through a heard
        letter ("ist zwölf") names nothing."""
        said = _CORRECTION_LEAD.sub("", text)
        words = _words(said)
        # "und die 13" continues the order; inside a number ("drei und
        # zwanzig") the word adds nothing (Codex PR #271).
        if _CORRECTION_STOP & set(words) or words[:1] == ["und"]:
            return None
        ref, unclear = sole_item_number(said, self._numbers().card)
        if unclear or ref is None or not ref.valid or len(ref.cards) != 1 or ref.heard:
            return None
        named = canonical_card(ref.text)
        if any(canonical_card(item.number) == named for item in self.cart):
            return None
        lines = [
            i
            for i, item in enumerate(self.cart)
            if _digits(item.number) == _digits(named)
        ]
        if len(lines) != 1:
            lines = [0] if len(self.cart) == 1 else []
        return (lines[0], ref.text, _correction_quantity(said)) if lines else None

    def _replaced(
        self,
        replace: tuple[int, int | None],
        data: dict[str, Any],
        slots: dict[str, Any],
        say: str | None = None,
    ) -> LLMTurn:
        """The search for a correction came back: the one dish takes the place
        of the line, with its quantity and its note for the kitchen. Options
        belong to the old dish and go; a mandatory choice of the new one is
        asked, and its answer leads back to the read-back (`_next`). Anything
        but one clear dish starts the order again; a dish that is out today
        with the sentence the search wrote for it."""
        at, quantity = replace
        hits = data.get("results") or []
        if data.get("match_type") not in CLEAR_MATCHES or len(hits) != 1:
            return self._restart()
        if hits[0].get("sold_out"):
            turn = self._restart()
            return LLMTurn(say=_join(say, turn.say))
        old = self.cart[at]
        self._add(hits[0], "", quantity or old.quantity)
        new = self.cart.pop()
        new.note = new.note or old.note
        self.cart[at] = new
        # The order was complete before the correction: once the new dish has
        # its mandatory choice, it is drafted again instead of "Darf es noch
        # etwas sein?" (Codex PR #271).
        self._complete = True
        return self._next(slots, {})

    # -- Tool result -------------------------------------------------------

    def on_search(
        self,
        query: str,
        data: dict[str, Any],
        slots: dict[str, Any],
        say: str | None = None,
    ) -> LLMTurn:
        """`say` repeats what was clearly understood (from the code, Maxi PR #127);
        the script speaks it like a model that follows the rule in the prompt."""
        if self._replace is not None:
            replace, self._replace = self._replace, None
            return self._replaced(replace, data, slots, say)
        reopen, self._reopen = self._reopen, None
        if data.get("match_type") == "positions":
            unclear: str | None = None
            # The core's sentence of the part asked now, in the result's `say`.
            asked: str | None = None
            before = len(self.cart)
            for part in data["positions"]:
                if not part["ok"]:
                    # Every unclear part is asked about, one after the other
                    # (Codex PR #130, P1).
                    if unclear:
                        self._later.append(part["query"])
                    else:
                        unclear = asked = part.get("say")
                    continue
                if unclear and part.get("match_type") not in CLEAR_MATCHES:
                    self._later.append(part["query"])
                    continue
                # Every clear part goes into the cart, also after a follow-up
                # question; only the first one is spoken (Codex PR #130, P1).
                said = self._take(part["query"], part)
                # "heute aus" is a statement, not a question: the result's
                # `say` carries it, without a second search (review PR #133).
                if said and not _is_sold_out(part) and not unclear:
                    unclear, asked = said, part.get("say")
            # Like a model, the script speaks the result's `say` word for word:
            # it names every part not taken, with one question (#1115).
            lead_say = data.get("say")
            if data.get("allergy") and (unclear or self._later):
                # A dish of the sentence is still open: its question first, the
                # scope once every dish of the sentence is known (Codex PR #1082).
                self._scope_waiting = (data["allergy"], before)
                lead_say = _join(*(lead_say or "").split(SAY_ALLERGY_SCOPE)) or None
            elif data.get("allergy") and len(self.cart) > before:
                self._allergy_scope = (data["allergy"], self.cart[before:])
            if (
                self._allergy_for or self._group_for or self._allergy_scope
            ) and unclear:
                # Its question waits behind the allergy's or the group's.
                self._after_allergy = unclear
                if asked and lead_say:
                    lead_say = " ".join(lead_say.replace(asked, "").split()) or None
            lead = _join(self.take_carry(), lead_say)
            return self._next(slots, {}, lead=lead)
        carried = self._carried_wish(reopen, data)
        if carried is not None:
            # The new search hit one of the offered dishes: the wish from the
            # question applies to it, otherwise an allergy would silently drop
            # out (review PR #139).
            hit = data["results"][0]
            wish = self._add(hit, query, wish=carried)
            tail = (
                say_for_wish(MenuHit.model_validate(hit), Wish.model_validate(wish))
                if wish
                else None
            )
            return self._next(slots, {}, lead=_join(self.take_carry(), say, tail))
        taken = self._take(query, data)
        lead = _join(self.take_carry(), taken if taken is not None else say)
        return self._next(slots, {}, lead=lead)

    def _carried_wish(
        self,
        reopen: tuple[list[dict[str, Any]], str] | None,
        found: dict[str, Any],
    ) -> dict[str, Any] | None:
        """The wish of the open question, if the new search clearly found one of
        the offered dishes and carries no wish itself."""
        hits = found.get("results") or []
        if (
            reopen is None
            or self._suggestion_wish is None
            or found.get("wish")
            or found.get("match_type") not in CLEAR_MATCHES
            or not hits
            or hits[0].get("sold_out")
        ):
            return None
        offered = {h["menu_item_id"] for h in reopen[0]}
        return self._suggestion_wish if hits[0]["menu_item_id"] in offered else None

    def on_search_failed(self, say: str | None) -> LLMTurn | None:
        """The answer to a follow-up question found nothing: the question still
        stands. The general message ("nicht gefunden, Nummer?") would put a
        second question next to it; a precise one ("Nummer 99 habe ich nicht")
        goes along. None if no follow-up question was open.

        A correction at the read-back that names a number the menu does not
        have starts the order again; a lookup that failed without a sentence
        for the guest is answered with None as well."""
        if self._replace is not None:
            self._replace = None
            # Without a sentence for the guest the search did not answer at all:
            # that is an outage, and the caller hands the call to the team
            # (rule 5, Codex PR #271). The order stays as it was read back.
            if not say:
                return None
            # "Die Nummer 99 habe ich nicht auf der Karte": the guest hears why
            # the correction was not taken, as with a dish that is out.
            turn = self._restart()
            return LLMTurn(say=_join(_statement(say), turn.say))
        if self._reopen is None:
            return None
        self._suggestions, self._suggestion_query = self._reopen
        self._reopen = None
        self.phase = "choose"
        question = _offer(self._suggestions)
        lead = question if say in (None, SAY_NOT_FOUND) else _join(say, question)
        return LLMTurn(say=_join(self.take_carry(), lead))

    def take_carry(self) -> str | None:
        carry, self._carry = self._carry, None
        return carry

    # -- internal ----------------------------------------------------------

    def _take(self, query: str, found: dict[str, Any]) -> str | None:
        """Takes a clear hit into the cart. Otherwise the sentence that must be
        said: sold out (from the code) or the follow-up question for several."""
        hits = found.get("results") or []
        match_type = found.get("match_type")
        if match_type in CLEAR_MATCHES and hits:
            hit = hits[0]
            if hit.get("sold_out"):
                return found.get("say") or f"{hit['name']} ist heute leider aus."
            self._add(hit, query, wish=found.get("wish"))
            return None
        if hits:
            self.phase = "choose"
            self._suggestions = hits
            self._suggestion_query = query
            # A wish with several hits is classified after the choice.
            self._suggestion_wish = found.get("wish")
            return _offer(hits)
        return found.get("say")

    def _add(
        self,
        hit: dict[str, Any],
        query: str,
        quantity: int | None = None,
        wish: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        pending = [
            {
                "group": g["group"],
                "options": [o["name"] for o in g["options"]],
                # Surcharge and reason of each option, for the why question.
                "surcharges": {
                    o["name"]: o.get("reason")
                    for o in g["options"]
                    if (o.get("price_delta_cents") or 0) > 0
                },
            }
            for g in hit.get("option_groups", [])
            if g.get("required")
        ]
        self.cart.append(
            CartItem(
                menu_item_id=hit["menu_item_id"],
                number=hit["number"],
                name=hit["name"],
                quantity=quantity or _quantity(query, hit),
                pending=pending,
            )
        )
        return self._apply_wish(self.cart[-1], hit, wish)

    def _apply_wish(
        self, item: CartItem, hit: dict[str, Any], wish: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        """The wish from search_menu on the cart (T-4.10): an option of the menu
        is chosen (the mandatory question of that group is dropped), a note and
        an allergy go into `note`. What the menu does not know stays out - the
        sentence for it already came from the code (D8)."""
        if wish is None:
            return None
        if wish["kind"] == "open":
            groups = [
                OptionGroup.model_validate(g) for g in hit.get("option_groups", [])
            ]
            classified = classify_wish(wish["text"], groups)
            if classified is None:
                return None
            wish = classified.model_dump()
        if wish.get("note"):
            # Leaving out in addition to an extra ("ohne Zwiebeln, dafür mit Huhn").
            item.note = wish["note"]
        if wish["kind"] == "option":
            # Two options from different groups come one by one in `options`.
            for chosen in wish.get("options") or [wish]:
                group = chosen["group"]
                item.options.append({"group": group, "name": chosen["option"]})
                item.pending = [g for g in item.pending if g["group"] != group]
                if (chosen.get("price_delta_cents") or 0) > 0:
                    item.surcharges.append((chosen["option"], chosen.get("reason")))
        elif wish["kind"] == "open" and wish.get("groups"):
            # The option stands in several groups: the question stays open
            # until the answer names one, none is chosen here.
            question = say_for_wish(
                MenuHit.model_validate(hit), Wish.model_validate(wish)
            )
            self._group_for.append((item, hit, wish, question or ""))
        elif wish["kind"] == "allergy" and not wish.get("ingredient"):
            # The ingredient is missing: the question stays open until the answer comes.
            self._allergy_for.append(item)
            self._allergy_named = self._allergy_named or len(self._allergy_for) > 1
        elif wish["kind"] == "note":
            item.note = wish["text"]
        elif wish["kind"] == "allergy":
            # The model notes the allergy for the kitchen, as the search
            # wrote it, with the removal said with it (Maxi, 15.11.2026).
            item.note = wish["text"]
        return wish

    def _pick_suggestion(
        self, text: str, *, agree: bool = True
    ) -> dict[str, Any] | None:
        """Only an unambiguous mention counts: the number, or a name that
        matches exactly one of the offered ones. `agree=False`: a yes does not
        count, for what follows a rejection."""
        lowered = text.lower()
        # Also spoken ("die dreizehn") and with a leading zero (review PR #133).
        # Only if the sentence is the number itself: in "zwei Pho Bo" the two is
        # a quantity, not card 2 - the same rule as in the search (Codex PR
        # #133, P2).
        # Prefixes of the offered numbers ("S1 oder SM1?" - "SM eins", T-4.12).
        offered = CardFormat.from_items((h["number"], "") for h in self._suggestions)
        ref, _ = sole_item_number(text, offered)
        # "Ist eins" again after "Meinen Sie Nummer S1 ...?" is the same open
        # question: 1 or S1 by the letters of the menu, whatever was offered. A
        # number that went through a heard letter picks nothing; the name or a
        # yes does (Codex PR #257).
        on_menu, _ = sole_item_number(text, self._numbers().card)
        if ref is not None and not (on_menu is not None and on_menu.heard):
            cards = {canonical_card(c) for c in ref.cards}
            by_number = [
                h for h in self._suggestions if canonical_card(h["number"]) in cards
            ]
            if len(by_number) == 1:
                return by_number[0]
        by_name = [h for h in self._suggestions if h["name"].lower() in lowered]
        if len(by_name) == 1:
            return by_name[0]
        # "Meinen Sie Nummer 23?" - "Ja, genau": a yes takes the one suggestion.
        # Searched again, "Ja, genau" found no dish, and the same question came
        # back forever (eval suite T-5.2). Only after number and name, and never
        # if the sentence names another number: "Ja, aber lieber die 24" means
        # the 24. With several suggestions a yes is not a choice.
        if agree and len(self._suggestions) == 1 and ref is None and _agrees(text):
            return self._suggestions[0]
        return None

    def note_question(
        self, ingredient: str, slots: dict[str, Any], patch: dict[str, Any]
    ) -> LLMTurn:
        """Kitchen notes only: a question about an ingredient of the last
        dish goes on its note, as the notes prompt asks
        (`prompts/allergy_notes_v3.md`)."""
        item = self.cart[-1]
        item.note = kitchen_note(item.note, ALLERGY_NOTE.format(ingredient=ingredient))
        return self._next(slots, patch, lead=SAY_ALLERGY_NOTED)

    def _answer_allergy(
        self, text: str, slots: dict[str, Any], patch: dict[str, Any]
    ) -> LLMTurn:
        """The answer to "Wogegen?", read with `wishes.which_answer`. The
        model notes the allergy on the line, in front of a removal said with
        it (Maxi, 15.11.2026)."""
        wish = classify_wish(text, [])
        if (wish is None or wish.kind != "allergy") and _orders_something(
            text, self._numbers()
        ):
            # "Eine Cola bitte", "Nummer 12", also "Die 23 noch, ich habe keine
            # Allergie": not an ingredient - the question stays open instead
            # of noting "Keine Eine Cola" (review PR #139).
            return LLMTurn(
                say=self._allergy_question(),
                state_patch=patch or None,
                understanding_failure="allergy",
            )
        answer, removals = which_answer(text)
        item = self._allergy_for[0]
        for removal in removals:
            item.note = _with_removal(item.note, removal)
        if answer is None:
            return LLMTurn(
                say=self._allergy_question(),
                state_patch=patch or None,
                understanding_failure="allergy",
            )
        self._allergy_for.pop(0)
        lead = None
        if isinstance(answer, Wish) and answer.ingredient:
            item.note = kitchen_note(
                item.note, ALLERGY_NOTE.format(ingredient=answer.ingredient)
            )
            lead = say_allergy_note(item.name)
        if not self._allergy_for:
            self._allergy_named = False
        return self._next(slots, patch, lead=_join(lead, self._take_deferred()))

    def _answer_scope(
        self, text: str, slots: dict[str, Any], patch: dict[str, Any]
    ) -> LLMTurn:
        """The answer to SAY_ALLERGY_SCOPE, read the way a model would: every
        dish of that sentence ("für alle", "beide"), or the ones it names by
        number or name. Anything else asks again (Maxi, 27.11.2026)."""
        assert self._allergy_scope is not None
        wish, items = self._allergy_scope
        said = text.casefold()
        words = set(re.findall(r"\w+", said))
        if words & _EVERY_DISH:
            chosen = items
        else:
            chosen = [
                i
                for i in items
                if i.number.casefold() in words or i.name.casefold() in said
            ]
        if not chosen:
            return LLMTurn(
                say=SAY_ALLERGY_SCOPE,
                state_patch=patch or None,
                understanding_failure="allergy",
            )
        self._allergy_scope = None
        for item in chosen:
            if wish.get("ingredient"):
                # Next to what the dish already carries ("ohne Zwiebeln").
                item.note = kitchen_note(item.note, wish["text"])
            else:
                self._apply_wish(item, {}, wish)
        return self._next(slots, patch, lead=self._take_deferred())

    def asks_allergy(self) -> bool:
        """An allergy waits for its ingredient: the open question of the
        script is the one about it."""
        return bool(self._allergy_for)

    def _allergy_question(self) -> str:
        """The question for the first open allergy. With several, it names
        the dish so the answer belongs to it, also for the last one in the
        row (Codex PR #139, P1)."""
        if self._allergy_named:
            return SAY_ALLERGY_WHICH_FOR.format(name=self._allergy_for[0].name)
        return SAY_ALLERGY_WHICH

    def _take_deferred(self) -> str | None:
        """The question that was held back, once no other one is open."""
        if self._allergy_scope or self._allergy_for or self._group_for:
            return None
        deferred, self._after_allergy = self._after_allergy, None
        return deferred

    def _answer_group(
        self, text: str, slots: dict[str, Any], patch: dict[str, Any]
    ) -> LLMTurn:
        """The answer to "Meinen Sie Reis bei Beilage oder bei Extra?": the one
        group it names. A bare no drops the option, the dish stays as it is on
        the menu. Anything else leaves the question open - no group is chosen
        for the guest (CLAUDE.md §2 rule 2)."""
        item, hit, wish, question = self._group_for[0]
        said = set(_words(text))
        named = [g for g in wish["groups"] if set(_words(g)) <= said]
        # "Warme Beilage" names "Beilage" too: the longer name is the one meant
        # (Codex PR #178), unless the shorter one is said outside it as well
        # ("Beilage oder Warme Beilage?" leaves both open).
        named = [
            g
            for g in named
            if not any(
                set(_words(g)) < set(_words(o))
                and not set(_words(g)) <= set(_cut(_words(text), _words(o)))
                for o in named
            )
        ]
        rejected = _rejects(text) or "nicht" in said
        chosen = len(named) == 1 and not rejected
        dropped = rejected and not named
        if not (chosen or dropped):
            return LLMTurn(
                say=question,
                state_patch=patch or None,
                understanding_failure="option",
            )
        self._group_for.pop(0)
        lead = None
        if chosen:
            # Classified again against the one group: the option and its
            # surcharge come from the menu and are said like any other option
            # (Codex PR #178).
            groups = [g for g in hit["option_groups"] if g["group"] == named[0]]
            settled = self._apply_wish(
                item,
                {**hit, "option_groups": groups},
                {"kind": "open", "text": wish["text"]},
            )
            lead = _wish_sentence(hit, settled, text)
        return self._next(slots, patch, lead=_join(lead, self._take_deferred()))

    def _answer_option(
        self, text: str, slots: dict[str, Any], patch: dict[str, Any]
    ) -> LLMTurn:
        item, group = self._open_option()
        lowered = text.lower()
        chosen = [o for o in group["options"] if o.lower() in lowered]
        if len(chosen) != 1:
            return LLMTurn(
                say=_option_question(item, group),
                state_patch=patch or None,
                understanding_failure="option",
            )
        item.options.append({"group": group["group"], "name": chosen[0]})
        if chosen[0] in group["surcharges"]:
            item.surcharges.append((chosen[0], group["surcharges"][chosen[0]]))
        item.pending.remove(group)
        return self._next(slots, patch)

    def _open_option(self) -> tuple[CartItem, dict[str, Any]]:
        item = next(i for i in self.cart if i.pending)
        return item, item.pending[0]

    def _next(
        self,
        slots: dict[str, Any],
        patch: dict[str, Any],
        *,
        lead: str | None = None,
        understood: bool = True,
    ) -> LLMTurn:
        """Der naechste Schritt aus dem, was schon feststeht."""
        state_patch = patch or None
        if self._scope_waiting and not self._later and self.phase != "choose":
            allergy, start = self._scope_waiting
            self._scope_waiting = None
            self._allergy_scope = (allergy, self.cart[start:])
        if self._allergy_scope or self._allergy_for or self._group_for:
            # Only the question about the allergy or the group, no second one
            # next to it. If it is already in the search's sentence, not again.
            question = (
                SAY_ALLERGY_SCOPE
                if self._allergy_scope
                else self._allergy_question()
                if self._allergy_for
                else self._group_for[0][3]
            )
            said = _join(lead) or ""
            return LLMTurn(
                say=said if question in said else _join(lead, question),
                state_patch=state_patch,
            )
        if self._later and self.phase != "choose":
            self._carry = _join(self._carry, lead)
            return _search(self._later.pop(0), patch)
        if self.phase == "choose":
            # This is always the follow-up question with the suggestions (_take).
            return LLMTurn(say=_join(lead) or SAY_WHAT, state_patch=state_patch)
        if self._complete and not any(i.pending for i in self.cart):
            self._complete = False
            self.phase = "customer"
        if any(i.pending for i in self.cart):
            self.phase = "option"
            item, group = self._open_option()
            return LLMTurn(
                say=_join(lead, _option_question(item, group)), state_patch=state_patch
            )
        if not self.cart:
            self.phase = "dishes"
            return LLMTurn(say=_join(lead, SAY_WHAT), state_patch=state_patch)
        # The address counts in the sentence it was said in, whatever the
        # phase: "die 13 nach 54321 Musterstadt" hears `out_of_zone` first.
        if self.delivery and not self._use_stored:
            address = _address(slots)
            if all(address) and address != self._checked:
                return LLMTurn(
                    tool_call=ToolCall("check_delivery", _address_args(slots)),
                    state_patch=state_patch,
                )
        if self.phase != "customer":
            self.phase = "more"
            return LLMTurn(say=_join(lead, SAY_MORE), state_patch=state_patch)
        if self.delivery:
            if not self._looked_up and slots.get("phone"):
                self._looked_up = True
                name = slots.get("guest_name")
                return LLMTurn(
                    tool_call=ToolCall(
                        "find_customer", {"guest_name": name} if name else {}
                    ),
                    state_patch=state_patch,
                )
            if not self._use_stored and self._checked != _address(slots):
                return LLMTurn(
                    say=_join(lead, SAY_ADDRESS),
                    state_patch=state_patch,
                    understanding_failure=None if understood else "address",
                )
        if not slots.get("guest_name") and not self._use_stored:
            return LLMTurn(
                say=_join(lead, SAY_NAME),
                state_patch=state_patch,
                understanding_failure=None if understood else "guest_name",
            )
        if not slots.get("phone"):
            return LLMTurn(
                say=_join(lead, SAY_PHONE),
                state_patch=state_patch,
                understanding_failure=None if understood else "phone",
            )
        return LLMTurn(
            tool_call=ToolCall("draft_order", self._draft_args(slots)),
            state_patch=state_patch,
        )

    def draft_again(self, slots: dict[str, Any], note: str) -> LLMTurn:
        """The same draft once more, after the core sent it back, with `note`
        for the whole order, kept for every draft after it."""
        self._order_note = note
        return LLMTurn(tool_call=ToolCall("draft_order", self._draft_args(slots)))

    def _draft_args(self, slots: dict[str, Any]) -> dict[str, Any]:
        customer: dict[str, Any] = {"phone": slots["phone"]}
        if slots.get("guest_name"):
            customer["name"] = slots["guest_name"]
        if self.delivery and self._use_stored:
            customer["address_id"] = self._stored_address
        elif self.delivery:
            customer["address"] = _address_args(slots)
        return {
            "type": "delivery" if self.delivery else "pickup",
            "customer": customer,
            "items": [
                {
                    "menu_item_id": i.menu_item_id,
                    "quantity": i.quantity,
                    "options": i.options,
                    **({"note": i.note} if i.note else {}),
                }
                for i in self.cart
            ],
            **({"note": self._order_note} if self._order_note else {}),
        }


def _address(slots: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(slots.get(field) for field in ADDRESS_FIELDS)


def _address_args(slots: dict[str, Any]) -> dict[str, Any]:
    return {field: slots[field] for field in ADDRESS_FIELDS}


def _wish_sentence(
    hit: dict[str, Any], wish: dict[str, Any] | None, said: str
) -> str | None:
    """After the choice from suggestions the wish is classified first - and said
    as in the search: an option or a note repeated as well, the unknown
    rejected, the allergy without a promise (Codex PR #139)."""
    if wish is None:
        return None
    menu_hit, settled = MenuHit.model_validate(hit), Wish.model_validate(wish)
    echo = (
        None
        if settled.kind == "unknown"
        else say_understood([("alias", menu_hit, settled)], said)
    )
    return _join(echo, say_for_wish(menu_hit, settled)) or None


def _orders_something(text: str, menu: MenuNumbers) -> bool:
    """Is the answer to "Wogegen?" an order instead of an ingredient
    (`wishes.names_an_order`, with the numbers of the active menu)?"""
    return names_an_order(text, menu.card, menu.numbers)


def _offer(hits: list[dict[str, Any]]) -> str:
    offer = " oder ".join(f"Nummer {h['number']} {h['name']}" for h in hits)
    return f"Meinen Sie {offer}?"


def _is_sold_out(found: dict[str, Any]) -> bool:
    hits = found.get("results") or []
    return (
        found.get("match_type") in CLEAR_MATCHES
        and bool(hits)
        and bool(hits[0].get("sold_out"))
    )


# How a correction at the read-back opens ("Nein, ...", "Falsch, ..."); what
# follows has to be the card number alone.
_CORRECTION_LEAD = re.compile(r"^\W*(?:(?:nein|nee|falsch)\W+)+", re.IGNORECASE)
# One more dish, or one less, is no replacement of the dish that was read back.
_CORRECTION_STOP = frozenset(
    {
        "noch",
        "auch",
        "dazu",
        "zusaetzlich",
        "ausserdem",
        "nicht",
        "ohne",
        "kein",
        "keine",
    }
)


def _statement(say: str) -> str:
    """What a search says without the question it ends on ("Können Sie das noch
    einmal sagen?"): the restart asks its own, and two questions in a row leave
    the guest with nothing to answer."""
    sentences = re.split(r"(?<=[.!?])\s+", say.strip())
    kept = [s for s in sentences if not s.endswith("?")]
    return " ".join(kept) or say


def _correction_quantity(said: str) -> int | None:
    """The quantity said with a correction: marked ("zweimal", "2 x"), or bare
    directly before the marker ("zwei Nummer 24", Codex PR #271): a bare
    number word anywhere else is the number itself ("die drei und zwanzig")."""
    marked = find_quantity(said)
    if marked:
        return marked
    words = _words(said)
    at = next((i for i, w in enumerate(words) if w in ("nummer", "nr")), 0)
    return parse_cardinal(words[at - 1]) if at else None


def _digits(card: str) -> str:
    """The number of a card number without its letters: "25c" and "25d", "s12"
    and "12" are one family for a correction at the read-back."""
    return re.sub(r"\D", "", canonical_card(card))


def _search(text: str, patch: dict[str, Any]) -> LLMTurn:
    return LLMTurn(
        tool_call=ToolCall("search_menu", {"query": text}), state_patch=patch or None
    )


def _quantity(query: str, hit: dict[str, Any] | None = None) -> int:
    """Die Menge, eins, wenn keine genannt ist - sie wird beim Vorlesen bestaetigt."""
    return _stated_quantity(query, hit) or 1


def _stated_quantity(query: str, hit: dict[str, Any] | None = None) -> int | None:
    """The quantity that was said, or None. By the domain's rule (numberwords):
    with a marker ("zweimal", "2 x") it always applies. If the sentence is the
    card number itself ("die 7", "die sieben", "die 23 a"), a leading number
    word is a quantity only if the rest names the number without it ("zwei
    Nummer 23", not "die drei und zwanzig"). Next to
    a name it is a quantity ("zwei Frühlingsrollen") - unless the dish that
    was found explains it: its own number with an article in front ("die 23,
    Frühlingsrollen") or a name that itself starts with the number ("Acht
    Schätze", also "8 Schätze" found as "acht schaetze": the values are
    compared, not the spelling) (review and Codex PR #133)."""
    marked = find_quantity(query)
    if marked:
        return marked
    words = _words(query)
    at = next((i for i, w in enumerate(words) if w not in _LEAD_SKIP), None)
    if at is None:
        return None
    lead = parse_cardinal(words[at])
    if not lead:
        return None
    ref, _ = sole_item_number(query)
    if ref is not None:
        # "die drei und zwanzig": the lead word starts the number itself, and
        # without it the rest names another card or none (docs/24, PR #271).
        rest, _ = sole_item_number(" ".join(words[at + 1 :]))
        stands = lead != ref.value and rest is not None and rest.text == ref.text
        return lead if stands else None
    if hit is not None:
        name = _words(hit["name"])
        if name and parse_cardinal(name[0]) == lead:
            return None
        if at > 0 and canonical_card(str(lead)) == canonical_card(hit["number"]):
            return None
    return lead


def _words(text: str) -> list[str]:
    # Folded as in the number word parser: "fuenf" and "fünf" are one word
    # (Codex PR #133, P2).
    return re.findall(r"[^\W_]+", fold(text))


def _cut(words: list[str], name: list[str]) -> list[str]:
    """The words without each place where `name` is said word for word."""
    rest: list[str] = []
    at = 0
    while at < len(words):
        if name and words[at : at + len(name)] == name:
            at += len(name)
        else:
            rest.append(words[at])
            at += 1
    return rest


def _option_question(item: CartItem, group: dict[str, Any]) -> str:
    offer = " oder ".join(group["options"])
    return f"Welche Auswahl bei {group['group']} möchten Sie zu {item.name}: {offer}?"


# As an answer to a follow-up question: "keine davon", "nein" discards the suggestions.
REJECT_WORDS = ("nein", "keine", "keins", "keinen", "weder")


def _finishes(text: str) -> bool:
    """Done with the dishes, except for the bare "nein": as an answer to a
    follow-up question that only discards the suggestions."""
    lowered = text.lower()
    return any(
        re.search(rf"\b{re.escape(p)}\b", lowered) for p in DONE_PHRASES if p != "nein"
    )


# No "gern": "Ich haette gern die 24" is an order, not a yes.
_AGREE = re.compile(r"\b(ja|jawohl|genau|richtig|stimmt|korrekt)\b")
# "stimmt nicht", "nicht richtig", "ja, aber ...": not a yes to the suggestion.
_DOUBT = re.compile(r"\b(nein|nicht|aber|lieber|sondern|anders)\b")


def _agrees(text: str) -> bool:
    """A yes without doubt: "Ja, genau" takes the suggestion, "Das stimmt nicht" does not."""
    lowered = text.lower()
    return (
        bool(_AGREE.search(lowered))
        and not _DOUBT.search(lowered)
        and not _rejects(text)
    )


def _rejects(text: str) -> bool:
    lowered = text.lower()
    return any(re.search(rf"\b{w}\b", lowered) for w in REJECT_WORDS)


# What stands between a rejection and the dish named instead; none of it names
# a dish ("keine davon, lieber ...", "weder noch, dann ...", "nein, vielen
# Dank": courtesy alone is no replacement, Codex PR #178).
_REJECTION_FILL = frozenset(
    {"davon", "noch", "lieber", "sondern", "dann", "aber", "stattdessen", "doch"}
    | {"danke", "dank", "vielen", "schön", "schoen", "sehr", "bitte"}
)


def _replacement(text: str) -> str | None:
    """The dish named after a leading rejection ("keine davon, lieber
    Frühlingsrollen" -> "Frühlingsrollen"), or None if the answer only rejects.
    "Keine Suppe" and "weder die 12 noch die 13" negate the dish itself, and a
    second no ("nein, nicht die", "nein, lieber nichts") leaves nothing to
    search: they stay a rejection."""
    words = list(re.finditer(r"[^\W_]+", text))
    said = [w.group().lower() for w in words]
    if not said or said[0] not in REJECT_WORDS:
        return None
    at = next(
        (i for i, w in enumerate(said) if w not in (*REJECT_WORDS, *_REJECTION_FILL)),
        None,
    )
    if at is None or said[at - 1].startswith(("kein", "weder")):
        return None
    if any(w in (*REJECT_WORDS, "nicht", "nichts") for w in said[at:]):
        return None
    rest = text[words[at].start() :]
    return rest if normalize_query(rest) or re.search(r"\d", rest) else None


def _is_done(text: str) -> bool:
    lowered = text.lower()
    return any(re.search(rf"\b{re.escape(p)}\b", lowered) for p in DONE_PHRASES)


def _join(*parts: str | None) -> str:
    return " ".join(p for p in parts if p)


def _with_removal(note: str | None, removal: str | None) -> str | None:
    """The note with a removal added, each removal once, within an order line."""
    said = [n for n in (note or "").split(", ") if n]
    known = {n.lower() for n in said}
    new = [r for r in (removal or "").split(", ") if r and r.lower() not in known]
    if not new:
        return note
    joined = ", ".join([*said, *new])
    return joined if len(joined) <= NOTE_MAX else note
