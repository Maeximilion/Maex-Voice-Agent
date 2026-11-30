"""The kept question: do you want these options? (#1110 step 1, docs/04)

Two or more options of one optional group are never taken from the guest's
sentence. The core asks for them, keeps the question in the state, and only a
yes to exactly that question, heard to its end and heard last, writes them into
the order (CLAUDE.md §2 rules 2 and 3). Until then no order line of that dish
may hold one of them (`guards.take_cart`, `guards.refusal`), whatever the model
writes: it has no part in asking, in the answer or in the line.
"""

import re
from typing import Any

from pydantic import ValidationError

from api.agent.consent import is_yes
from api.agent.state import (
    ConversationState,
    OptionQuestion,
    cart_lines,
    line_key,
    replace_cart,
)
from api.domain.menu.items import option_key
from api.domain.menu.numberwords import fold
from api.domain.menu.wishes import HEALTH_NOTE_RE, read_back, speaks_of_health
from api.domain.ordering.readback import SpokenLine, spoken_line
from api.schemas.menu import OptionOut

# Draft wording, checked with the announcement texts (docs/05 §6).
SAY_OPTIONS = "{line}, dazu {options}. {ask}"
SAY_WHICH_OPTION = "Welche Auswahl bei {group} möchten Sie: {options}?"
SAY_MORE = "Darf es noch etwas sein?"
# How the question of two options is also answered: "Beides, bitte."
_BOTH = frozenset({"beides", "beide"})
_WITH_BOTH = _BOTH | {"ja", "bitte", "gern", "gerne", "genau", "danke"}
_WORD = re.compile(r"\w+")
_LEAVES_OUT = re.compile(r"\b(?:ohne|kein\w*|nicht|weg)\b", re.IGNORECASE)


def to_ask(data: dict[str, Any]) -> bool:
    """Did a search find several options of one group? Only the core's search
    of a sentence it may ask about does (`dispatch._search_menu`)."""
    options = (data.get("wish") or {}).get("options") or []
    return len({option["group"] for option in options}) < len(options)


def ask(
    state: ConversationState,
    data: dict[str, Any],
    said: str,
    cart: list[dict[str, Any]],
) -> OptionQuestion:
    """The question for a search `to_ask` about. The dish joins the order without
    the options, over `cart`, the order as the turn began: the sentence is
    nothing but this order, so what the model wrote before it searched was not
    said."""
    options = data["wish"]["options"]
    item = str(data["results"][0]["menu_item_id"])
    line = {"menu_item_id": item, "quantity": 1}
    held = state.held_options.setdefault(item, {})
    held.update({option_key(o["option"]): o["price_delta_cents"] for o in options})
    # A yes of before answered another question.
    state.licensed_options.pop(item, None)
    again = any(line_key(other) == line_key(line) for other in cart)
    replace_cart(state, [*cart, *([] if again else [line])])
    chosen = [{"group": o["group"], "name": o["option"]} for o in options]
    return _question(state, line, chosen, said)


def ask_for_less(
    state: ConversationState, order: Any
) -> tuple[list[dict[str, Any]], OptionQuestion] | None:
    """`order`, which the model wrote and the core refused for its held options,
    without them, and the question for them. None when it is no order or more
    than one line holds some: then the model gets the refusal."""
    try:
        lines = cart_lines(order)
    except ValidationError:
        return None
    places = [at for at, line in enumerate(lines) if unconfirmed(state, line)]
    if len(places) != 1:
        return None
    [at] = places
    asked = unconfirmed(state, lines[at])
    rest = [option for option in lines[at]["options"] if option not in asked]
    bare = {key: value for key, value in lines[at].items() if key != "options"}
    lines[at] = {**bare, "options": rest} if rest else bare
    return lines, _question(state, lines[at], asked)


def unconfirmed(state: ConversationState, line: dict[str, Any]) -> list[dict[str, str]]:
    """The options of an order line the guest was asked about and did not say
    yes to. By name: another group of the dish is no way around. Those of one
    yes may stand together, two yeses do not add up to a third set: then the
    ones beyond the yes that covers most of the line are asked for."""
    item = line["menu_item_id"]
    held = state.held_options.get(item, {})
    named = [o for o in line.get("options", []) if option_key(o["name"]) in held]
    names = {option_key(option["name"]) for option in named}
    allowed = state.licensed_options.get(item, [])
    yes = max((names & set(yes) for yes in allowed), key=len, default=set())
    return [option for option in named if option_key(option["name"]) not in yes]


def noted(state: ConversationState, item: str | None, note: str | None) -> bool:
    """Does a note order an option the guest did not say yes to: one of the dish
    `item`, or of any dish for the note of the whole order? The kitchen would
    make it, without a price. A note that leaves something out, or one about the
    guest's health, is none (allergies stay as they are).
    shortcut: a note that does both ("ohne Reis, mit Spiegelei") passes, and is
    read back; read its parts when the call log shows one."""
    if not note or _LEAVES_OUT.search(note) or HEALTH_NOTE_RE.search(note):
        return False
    if speaks_of_health(note):
        return False
    said = _WORD.findall(fold(note))
    dishes = state.held_options if item is None else {item}
    return any(
        not any(name in yes for yes in state.licensed_options.get(dish, []))
        and all(
            any(word.startswith(part) for word in said)
            for part in _WORD.findall(fold(name).removeprefix("extra "))
        )
        for dish in dishes
        for name in state.held_options.get(dish, {})
    )


def answered(state: ConversationState, text: str) -> str | None:
    """What the core says to a yes that takes the options of the question, and
    None for any other answer, which takes nothing. Call only when the question
    is what the guest heard last (`ConversationState.options_heard`)."""
    question = state.option_question
    if question is None or not _yes(text, len(question.options)):
        return None
    at = [
        n
        for n, line in enumerate(state.cart)
        if line_key(line) == line_key(question.line)
    ]
    if not at:
        return None
    line = {
        **question.line,
        "options": [*question.line.get("options", []), *question.options],
    }
    names = [option_key(option["name"]) for option in line["options"]]
    item = line["menu_item_id"]
    state.licensed_options.setdefault(item, []).append(names)
    state.option_question = None
    replace_cart(state, [*state.cart[: at[0]], line, *state.cart[at[0] + 1 :]])
    still_open = state.to_prompt_json()["cart"][at[0]].get("open")
    if not still_open:
        return f"{_spoken(state, line)}. {SAY_MORE}"
    offer = " oder ".join(still_open[0]["options"])
    which = SAY_WHICH_OPTION.format(group=still_open[0]["group"], options=offer)
    return f"{_spoken(state, line)}. {which}"


def _yes(text: str, options: int) -> bool:
    if is_yes(text):
        return True
    words = set(_WORD.findall(text.lower()))
    both = options == 2 and "?" not in text and bool(words & _BOTH)
    return both and words <= _WITH_BOTH


def _question(
    state: ConversationState,
    line: dict[str, Any],
    options: list[dict[str, str]],
    said: str | None = None,
) -> OptionQuestion:
    held = state.held_options[line["menu_item_id"]]
    spoken = read_back(
        [
            OptionOut(
                name=option["name"],
                price_delta_cents=held[option_key(option["name"])],
                default=False,
            )
            for option in options
        ]
    )
    which = {1: "das", 2: "beides"}.get(len(options), "alles zusammen")
    say = SAY_OPTIONS.format(
        line=_spoken(state, line), options=spoken, ask=f"Möchten Sie {which}?"
    )
    return OptionQuestion(
        line=line, options=options, say=say, said=said and _words(said)
    )


def _words(sentence: str) -> str:
    return " ".join(_WORD.findall(sentence.lower()))


def _spoken(state: ConversationState, line: dict[str, Any]) -> str:
    """The line as a read-back says it, without its note and its full stop."""
    seen = state.seen_items[line["menu_item_id"]]
    options = [{"option": option["name"]} for option in line.get("options", [])]
    spoken = SpokenLine(seen["number"], seen["name"], line["quantity"], options, None)
    return spoken_line(spoken).removesuffix(".")


def ordered(
    state: ConversationState, said: str, cart: list[dict[str, Any]]
) -> set[str]:
    """The dishes a sentence asks nothing about: in the order, or booked in this
    call, as it may mean that portion. But for the dish of the question when
    the guest says the sentence of it again and its line still stands alone."""
    lines = [*cart, *state.booked_cart]
    question = state.option_question
    if question is not None and question.said == _words(said):
        item = question.line["menu_item_id"]
        same = [line for line in lines if line["menu_item_id"] == item]
        if [line_key(line) for line in same] == [line_key(question.line)]:
            lines = [line for line in lines if line not in same]
    return {line["menu_item_id"] for line in lines}
