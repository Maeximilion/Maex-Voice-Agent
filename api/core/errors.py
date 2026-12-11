"""Fehlerklassen der Fachlogik. Werden zentral in die Antwort-Hülle übersetzt (docs/04 §1).

Fachcode wirft diese Klassen, nie HTTPException. Der Agent liest jede Antwort vor,
deshalb tragen Fehler einen Code, eine Meldung fürs Log und optional einen Satz (say).
"""

import uuid

# How a tool's sentence announces the team. The conversation core carries out
# the handover of a failed result that ends with it and does not ask the model
# again (`agent/loop.py`, #655): build every such sentence from this one.
SAY_TO_THE_TEAM = "Ich verbinde Sie mit dem Restaurant."
# The sentence for every failure the guest cannot fix: the agent hands the call
# to the team. Defined once here, so domain code needs no import of the HTTP hull.
SAY_ON_FAILURE = f"Bei mir gibt es gerade eine technische Störung. {SAY_TO_THE_TEAM}"

ERROR_CODES = (
    "invalid_input",
    "not_found",
    "ambiguous",
    "closed",
    "out_of_zone",
    "below_minimum",
    "conflict",
    "service_unavailable",
    "out_of_time",
)


class AppError(Exception):
    code: str = "service_unavailable"
    # 200, damit die Voice-Plattform die Antwort dem Agenten vorlegt statt sie zu verwerfen.
    status: int = 200

    def __init__(self, message: str, say: str | None = None, status: int | None = None):
        super().__init__(message)
        self.message = message
        self.say = say
        if status is not None:
            self.status = status


class InvalidInput(AppError):
    code = "invalid_input"


class FieldErrors(InvalidInput):
    """Every fault of one form at once, each by the field it is about (#821):
    `faults` maps a key the caller's form knows to the sentence for it, in the
    order the fields were checked. `say` is the first, for a reader that shows
    one sentence. Never empty."""

    def __init__(self, message: str, faults: dict[str, str]):
        super().__init__(message, say=next(iter(faults.values())))
        self.faults = faults


class NotFound(AppError):
    code = "not_found"


class Ambiguous(AppError):
    code = "ambiguous"


class Closed(AppError):
    code = "closed"


class OutOfZone(AppError):
    code = "out_of_zone"


class BelowMinimum(AppError):
    code = "below_minimum"


class Conflict(AppError):
    code = "conflict"


class TeamDecides(Conflict):
    """A table that is free, but larger than the agent books itself
    (`service_config`, #252). No draft: the wish goes to the team as a
    callback. A conflict for every client; the conversation core tells it
    apart and creates that callback itself (`agent/loop.py`)."""


class DishGone(Conflict):
    """A dish of the order is sold out or off the menu now (#1184). A conflict
    for every client; `menu_item_id` names the dish, so the conversation core
    drops it from the order it keeps and does not send it again
    (`agent/state.py`)."""

    def __init__(self, message: str, say: str, menu_item_id: uuid.UUID):
        super().__init__(message, say=say)
        self.menu_item_id = menu_item_id


class DishOffMenu(NotFound):
    """A dish of the draft that this restaurant took off the menu (`active`
    false) since the guest chose it (#1184 deep review). `not_found` for every
    client, like an unknown dish; `menu_item_id` names it for the conversation
    core, as `DishGone` does."""

    def __init__(self, message: str, say: str, menu_item_id: uuid.UUID):
        super().__init__(message, say=say)
        self.menu_item_id = menu_item_id


class ServiceUnavailable(AppError):
    code = "service_unavailable"


class OutOfTime(AppError):
    """A tool's statement ran into what was left of the guest's turn on the
    phone line (`db.bounded_by`): the core hands the call over like a model
    that answered too late (`agent/loop.py`)."""

    code = "out_of_time"


class Unauthorized(InvalidInput):
    status = 401
