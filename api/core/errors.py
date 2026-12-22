"""Error classes of the domain logic. Translated centrally into the response envelope (docs/04 §1).

Domain code raises these classes, never HTTPException. The agent reads every
response aloud, so errors carry a code, a message for the log and optionally a
sentence (say).
"""

ERROR_CODES = (
    "invalid_input",
    "not_found",
    "ambiguous",
    "closed",
    "out_of_zone",
    "below_minimum",
    "conflict",
    "service_unavailable",
)


class AppError(Exception):
    code: str = "service_unavailable"
    # 200, so the voice platform hands the response to the agent instead of discarding it.
    status: int = 200

    def __init__(self, message: str, say: str | None = None, status: int | None = None):
        super().__init__(message)
        self.message = message
        self.say = say
        if status is not None:
            self.status = status


class InvalidInput(AppError):
    code = "invalid_input"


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


class ServiceUnavailable(AppError):
    code = "service_unavailable"


class Unauthorized(InvalidInput):
    status = 401
