"""Understanding ladder as a state machine (docs/05 §2, docs/11 §agent).

Counts failed attempts per piece of information ("the same information" = a
field name like `party_size` or `reserved_for`) and climbs one level when two
attempts on the same level fail (docs/05 §2 rule). Per docs/05 §2, levels 4
(keypad) and 5 (SMS) are context-dependent tools, not mandatory stations of a
fixed chain — for stage 1 (reservation only: date, party size, name, phone
number) the ladder stays with the first three levels (ask specifically, have
it confirmed, have it spelled). After three level changes without success the
call ends at level 6 or 7 (docs/05 §2), regardless of whether 4/5 were used in
between — the ladder is a budget of attempts, not an obligation to pass
through every level.
"""

from dataclasses import dataclass

MAX_LEVEL = 7
FAILURES_BEFORE_LEVEL_UP = 2
LEVEL_UPS_BEFORE_END = 3


@dataclass
class _FieldState:
    level: int = 1
    failures_at_level: int = 0
    level_ups: int = 0


class UnderstandingLadder:
    """One field name per distinguishable piece of information (e.g. `party_size`,
    `reserved_for`, `guest_name`). Separate state per field: a customer who fails
    twice at the date does not lose an already understood name because of it."""

    def __init__(self) -> None:
        self._fields: dict[str, _FieldState] = {}

    def level_for(self, field_name: str) -> int:
        return self._fields.get(field_name, _FieldState()).level

    def record_failure(self, field_name: str) -> int:
        """One failed attempt for `field_name`. Returns the level that is operated
        on next."""
        state = self._fields.setdefault(field_name, _FieldState())
        state.failures_at_level += 1
        if (
            state.failures_at_level >= FAILURES_BEFORE_LEVEL_UP
            and state.level < MAX_LEVEL
        ):
            state.level += 1
            state.failures_at_level = 0
            state.level_ups += 1
        return state.level

    def record_success(self, field_name: str) -> None:
        """Information understood: its ladder state expires, a later new failed
        attempt at the same information starts at level 1 again."""
        self._fields.pop(field_name, None)

    def should_end_call(self, field_name: str) -> bool:
        """Three level changes without success on the same information (docs/05 §2)."""
        return (
            self._fields.get(field_name, _FieldState()).level_ups
            >= LEVEL_UPS_BEFORE_END
        )

    def active_levels(self) -> dict[str, int]:
        """Only fields above level 1, for the prompt hint to the model (`loop.py`) —
        a fresh field needs no mention in the compact state (docs/05 §5)."""
        return {name: st.level for name, st in self._fields.items() if st.level > 1}
