"""Event types of the cold path (docs/03 §outbox, docs/11 §events).

Names instead of strings in the domain code: a typo shows up at import and
not only at the CHECK constraint of the table.
"""

ORDER_CONFIRMED = "order.confirmed"
RESERVATION_CONFIRMED = "reservation.confirmed"
CALLBACK_CREATED = "callback.created"
ORDER_HANDOVER_FAILED = "order.handover_failed"
DAILY_REPORT = "daily.report"

ALL = (
    ORDER_CONFIRMED,
    RESERVATION_CONFIRMED,
    CALLBACK_CREATED,
    ORDER_HANDOVER_FAILED,
    DAILY_REPORT,
)

# These events are fetched by the print bridge in the restaurant (T-4.6), not
# by the dispatcher: the server in the data centre cannot reach the printer in
# the restaurant, but the bridge can reach the server (docs/02 §Kuechenbon).
KITCHEN = (ORDER_CONFIRMED,)
