"""domain/callbacks/transfer.team_missed: nobody answered the team leg (T-10.8).

The dialplan reports a call whose leg at TEAM_PHONE nobody took; the card is
the team's only notice of it then (docs/20 §5). It is found by the id the line
gave the call, after our leg and its log are closed.
"""

import threading
import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

from api.domain.callbacks import create, create_callback, team_missed, transfer
from api.domain.callbacks.create import SUMMARY_BOOKED
from api.domain.callbacks.transfer import (
    SUMMARY_HUNG_UP,
    SUMMARY_LEFT,
    SUMMARY_MISSED,
    SUMMARY_NOTE_TO_CLEAR,
)
from api.domain.calls import end_call
from api.models import (
    AuditLog,
    Call,
    Callback,
    MenuItem,
    Order,
    OrderItem,
    OutboxEvent,
    Reservation,
)
from api.schemas.callbacks import CreateCallbackRequest
from api.schemas.calls import EndCallRequest
from scripts.seed import seed

STARTED = datetime(2026, 9, 15, 18, 0, tzinfo=UTC)
REPORTED = STARTED + timedelta(minutes=2)
CALLER = "+4972215550111"


@pytest.fixture
def session(migrated_db_url):
    engine = create_engine(migrated_db_url)
    with Session(engine) as s:
        yield s
    engine.dispose()


@pytest.fixture
def tenant_id(session) -> uuid.UUID:
    return uuid.UUID(
        seed(session, tenant_name="Testbetrieb", timezone="Europe/Berlin").tenant_id
    )


def make_call(
    session,
    tenant_id,
    *,
    sid: str = "1760000000.1",
    caller_id: str | None = CALLER,
    transfer_reason: str | None = "complaint",
    outcome: str | None = "transferred",
    started_at: datetime = STARTED,
) -> Call:
    call = Call(
        tenant_id=tenant_id,
        external_session_id=sid,
        caller_id=caller_id,
        transfer_reason=transfer_reason,
        outcome=outcome,
        started_at=started_at,
        ended_at=None if outcome is None else started_at + timedelta(seconds=40),
        duration_seconds=None if outcome is None else 40,
        delete_after=date(2026, 12, 15),
    )
    session.add(call)
    session.commit()
    return call


def cards(session, call_id) -> list[Callback]:
    return list(
        session.scalars(select(Callback).where(Callback.call_id == call_id)).all()
    )


def test_an_unanswered_team_leg_becomes_a_card_under_the_callers_number(
    session, tenant_id
):
    call = make_call(session, tenant_id)

    task = team_missed(session, tenant_id, "1760000000.1", now=REPORTED)

    assert task is not None
    assert task.phone == CALLER
    assert task.reason == "complaint"
    assert "niemand abgenommen" in task.summary
    [card] = cards(session, call.id)
    assert card.status == "open"
    session.refresh(call)
    assert call.outcome == "callback"
    audit = session.scalars(
        select(AuditLog).where(AuditLog.action == "callback.created")
    ).all()
    assert [a.actor for a in audit] == ["telephony"]
    assert audit[0].payload["call_id"] == str(call.id)
    events = session.scalars(select(OutboxEvent)).all()
    assert [e.event_type for e in events] == ["callback.created"]


def test_a_number_the_guest_named_wins_over_the_caller_id(session, tenant_id):
    call = make_call(session, tenant_id)

    task = team_missed(
        session, tenant_id, "1760000000.1", phone="0721 5550222", now=REPORTED
    )

    assert task is not None and task.phone == "+497215550222"
    assert [c.phone for c in cards(session, call.id)] == ["+497215550222"]


def test_a_named_number_that_is_no_number_falls_back_to_the_caller_id(
    session, tenant_id
):
    make_call(session, tenant_id)

    task = team_missed(session, tenant_id, "1760000000.1", phone="abc", now=REPORTED)

    assert task is not None and task.phone == CALLER


@pytest.mark.parametrize("caller_id", [None, "anonymous"])
def test_without_a_usable_number_there_is_no_card(session, tenant_id, caller_id):
    """callbacks.phone is required, and nobody could call back anyway; the
    caller is told to call again instead of hearing a promise."""
    call = make_call(session, tenant_id, caller_id=caller_id)

    assert team_missed(session, tenant_id, "1760000000.1", now=REPORTED) is None

    assert cards(session, call.id) == []
    session.refresh(call)
    # Nobody took the call and nobody can call back: a lost call, which must
    # not count as handed over (rule 4, #655).
    assert call.outcome == "abandoned"


def test_a_lost_team_leg_reported_before_the_call_log_stays_lost(session, tenant_id):
    call = make_call(session, tenant_id, caller_id=None, outcome=None)

    assert team_missed(session, tenant_id, "1760000000.1", now=REPORTED) is None
    ended = end_call(
        session,
        EndCallRequest(call_id=call.id, tenant_id=tenant_id, outcome="transferred"),
        now=REPORTED,
    )

    assert ended.outcome == "abandoned"


def test_a_lost_team_leg_leaves_an_error_and_a_caller_who_hung_up_as_logged(
    session, tenant_id
):
    outage = make_call(session, tenant_id, caller_id=None, outcome="error")
    hung_up = make_call(
        session, tenant_id, sid="1760000000.2", caller_id=None, outcome="transferred"
    )

    team_missed(session, tenant_id, "1760000000.1", now=REPORTED)
    team_missed(session, tenant_id, "1760000000.2", now=REPORTED, rang=False)

    session.refresh(outage)
    session.refresh(hung_up)
    assert (outage.outcome, hung_up.outcome) == ("error", "transferred")


@pytest.mark.parametrize(
    ("transfer_reason", "reason", "said"),
    [
        ("human_requested", "human_requested", "niemand abgenommen"),
        ("cancellation", "human_requested", "stornieren"),
        # The core's outage in the conversation (#769): the card as before.
        ("outage", "not_understood", "niemand abgenommen"),
        # Paused mode, shadow mode, the outage path: the core gave no reason.
        (None, "out_of_scope", "nicht bekannt"),
    ],
)
def test_the_reason_of_the_transfer_names_the_card(
    session, tenant_id, transfer_reason, reason, said
):
    make_call(session, tenant_id, transfer_reason=transfer_reason)

    task = team_missed(session, tenant_id, "1760000000.1", now=REPORTED)

    assert task is not None
    assert task.reason == reason
    assert said in task.summary


def test_a_caller_who_left_before_the_team_answered_says_so_on_its_card(
    session, tenant_id
):
    """The dialplan's `h` (#888 round 3): the caller hung up while the team
    rang or before it did. The card says so, not that the team let it ring
    out, and the call is a callback like any other card."""
    call = make_call(session, tenant_id, transfer_reason=None)

    task = team_missed(session, tenant_id, "1760000000.1", left=True, now=REPORTED)

    assert task is not None
    assert task.summary == f"{SUMMARY_LEFT} Anliegen nicht bekannt."
    assert "niemand abgenommen" not in task.summary
    session.refresh(call)
    assert call.outcome == "callback"


def test_a_call_the_team_never_rang_says_so_on_its_card(session, tenant_id):
    """Mode shadow with the recording question: the caller hung up before the
    line handed the call on (#252 no. 9). Nobody could have missed it."""
    call = make_call(session, tenant_id, transfer_reason=None, outcome="abandoned")

    task = team_missed(session, tenant_id, "1760000000.1", rang=False, now=REPORTED)

    assert task is not None
    assert task.summary == f"{SUMMARY_HUNG_UP} Anliegen nicht bekannt."
    assert "niemand abgenommen" not in task.summary
    assert task.reason == "out_of_scope"
    session.refresh(call)
    assert call.outcome == "callback"


# -- a booking of the call stands (#743 follow-up) -----------------------------------


def _reservation(session, call: Call, *, status: str = "confirmed") -> Reservation:
    reservation = Reservation(
        tenant_id=call.tenant_id,
        call_id=call.id,
        status=status,
        guest_name="Mueller",
        phone=CALLER,
        party_size=4,
        # 19:30 in Berlin: the card shows the restaurant's clock (CLAUDE.md §8).
        reserved_for=datetime(2026, 9, 20, 17, 30, tzinfo=UTC),
        # Can name the guest's health: never on a card (L13), which leads
        # with the kitchen marker for it (#969).
        note="Erdnussallergie",
        idempotency_key=uuid.uuid4().hex,
    )
    session.add(reservation)
    session.commit()
    return reservation


def _order(session, call: Call, *, status: str = "confirmed") -> Order:
    order = Order(
        tenant_id=call.tenant_id,
        call_id=call.id,
        type="pickup",
        status=status,
        customer_name="Schmidt",
        phone=CALLER,
        items_total_cents=1380,
        total_cents=1380,
        pickup_code="A17",
        note="Ohne Nuesse wegen Allergie",
        idempotency_key=uuid.uuid4().hex,
    )
    session.add(order)
    session.commit()
    return order


TABLE_BOOKED = "Reservierung, 4 Personen, 20.09.2026 19:30 Uhr, Name Mueller"


def test_a_card_without_the_cores_summary_names_the_booking_that_stands(
    session, tenant_id
):
    """The outage path writes no summary of its own: a guest who hung up on its
    sentence after a booking was confirmed. The card names the booking from
    the database instead of an unknown concern, or the team books it again."""
    call = make_call(session, tenant_id, transfer_reason=None, outcome="error")
    _reservation(session, call)

    task = team_missed(session, tenant_id, "1760000000.1", rang=False, now=REPORTED)

    assert task is not None
    assert task.summary == (
        f"{SUMMARY_HUNG_UP} {MARKER} {SUMMARY_BOOKED} {TABLE_BOOKED}."
    )
    assert "Allergie" not in task.summary and "nicht bekannt" not in task.summary


def test_a_missed_leg_names_every_booking_of_the_call_behind_its_reason(
    session, tenant_id
):
    """A cancellation's sentence stays; a table and a pickup both stand, and
    the card names both, in the order they were made, without their notes."""
    call = make_call(session, tenant_id, transfer_reason="cancellation")
    _reservation(session, call)
    _order(session, call, status="approved")

    task = team_missed(session, tenant_id, "1760000000.1", now=REPORTED)

    assert task is not None
    assert task.summary == (
        f"{SUMMARY_MISSED} {MARKER} Kunde wollte etwas stornieren. {SUMMARY_BOOKED} "
        f"{TABLE_BOOKED}; Bestellung zur Abholung, Name Schmidt, Code A17."
    )
    assert "Allergie" not in task.summary and "Nuesse" not in task.summary


@pytest.mark.parametrize("status", ["draft", "cancelled"])
def test_a_booking_that_does_not_stand_is_not_named(session, tenant_id, status):
    """Only what the guest's yes confirmed and nobody cancelled stands: a draft
    or a cancelled table is no booking, and another call's one is not this
    call's."""
    call = make_call(session, tenant_id, transfer_reason=None)
    _reservation(session, call, status=status)
    _order(session, call, status="draft" if status == "draft" else "cancelled")
    other = make_call(session, tenant_id, sid="1760000000.2", transfer_reason=None)
    _reservation(session, other)

    task = team_missed(session, tenant_id, "1760000000.1", now=REPORTED)

    assert task is not None
    assert task.summary == f"{SUMMARY_MISSED} {MARKER} Anliegen nicht bekannt."


def test_a_draft_next_to_a_standing_booking_is_left_out(session, tenant_id):
    """A guest who booked a table and then began a second one (a draft read
    back, no yes yet, #908): the card names what stands, not the draft."""
    call = make_call(session, tenant_id, transfer_reason=None, outcome="error")
    _reservation(session, call)
    _reservation(session, call, status="draft")
    _order(session, call, status="draft")

    task = team_missed(session, tenant_id, "1760000000.1", now=REPORTED)

    assert task is not None
    assert task.summary == (
        f"{SUMMARY_MISSED} {MARKER} {SUMMARY_BOOKED} {TABLE_BOOKED}."
    )


def test_a_card_with_more_bookings_than_it_holds_names_them_all(session, tenant_id):
    """`CreateCallbackRequest.summary` takes 1000 characters: a call with more
    tables than that still gets its card, not refused (rule 5), and no table
    is cut from it (#764); the card's own text gives way, its reason stays
    the card's label."""
    call = make_call(session, tenant_id, transfer_reason=None)
    for _ in range(20):
        _reservation(session, call)

    task = team_missed(session, tenant_id, "1760000000.1", now=REPORTED)

    assert task is not None
    assert task.summary.startswith(f"{SUMMARY_BOOKED} {TABLE_BOOKED};")
    assert task.summary.count("Name Mueller") == 20


def test_a_deleted_booking_is_not_named(session, tenant_id):
    call = make_call(session, tenant_id, transfer_reason=None)
    reservation = _reservation(session, call)
    reservation.deleted_at = REPORTED
    session.commit()

    task = team_missed(session, tenant_id, "1760000000.1", now=REPORTED)

    assert task is not None
    assert "nicht bekannt" in task.summary and SUMMARY_BOOKED not in task.summary
    # Its note still marks the card: the guest spoke of it in the call (#969).
    assert task.summary.startswith(f"{SUMMARY_MISSED} {MARKER}")


def test_the_cores_summary_is_followed_by_every_booking_of_the_call(session, tenant_id):
    """#764: the core's card named only the last booking sentence it still
    held, and none once a new draft began (a table confirmed, then an order
    started). The bookings come from the database behind the core's text."""
    call = make_call(session, tenant_id, transfer_reason="human_requested")
    _reservation(session, call)
    _order(session, call)
    summary = "Kunde möchte mit einem Mitarbeiter sprechen."

    task = team_missed(
        session, tenant_id, "1760000000.1", summary=summary, now=REPORTED
    )

    assert task is not None
    assert task.summary == (
        f"{SUMMARY_MISSED} {MARKER} {summary} {SUMMARY_BOOKED} {TABLE_BOOKED}; "
        "Bestellung zur Abholung, Name Schmidt, Code A17."
    )


def test_a_long_card_is_cut_in_its_own_text_never_in_the_bookings(session, tenant_id):
    """#764: every card names the bookings of its call, also one the core or
    the model wrote (`create_callback`). A card at the limit of 1000
    characters gives way to them, and the bookings stand whole at its end."""
    call = make_call(session, tenant_id)
    _reservation(session, call)
    booked = f"{SUMMARY_BOOKED} {TABLE_BOOKED}."

    task = create_callback(
        session,
        CreateCallbackRequest(
            call_id=call.id,
            tenant_id=tenant_id,
            phone=CALLER,
            reason="complaint",
            summary="Kunde sagte: " + "x" * 987,
        ),
        now=REPORTED,
    )

    assert task.summary.endswith(f" {booked}")
    assert task.summary.startswith("Kunde sagte: xxx")
    assert len(task.summary) == 1000
    assert cards(session, call.id)[0].summary == task.summary


def test_a_booking_the_team_moved_during_the_call_is_named_as_it_stands(
    session, tenant_id
):
    """#764 review: the call's session still holds the table it confirmed;
    the team moves it on the tablet meanwhile. The card names the new time,
    not the one in the session's memory."""
    call = make_call(session, tenant_id)
    reservation = _reservation(session, call)
    assert reservation.party_size == 4  # loaded into this session
    with Session(session.get_bind()) as tablet:
        moved = tablet.get_one(Reservation, reservation.id)
        moved.reserved_for = datetime(2026, 9, 20, 18, 0, tzinfo=UTC)
        tablet.commit()

    task = create_callback(
        session,
        CreateCallbackRequest(
            call_id=call.id,
            tenant_id=tenant_id,
            phone=CALLER,
            reason="human_requested",
            summary="Kunde wollte mit einem Menschen sprechen.",
        ),
        now=REPORTED,
    )

    assert task.summary.endswith("20.09.2026 20:00 Uhr, Name Mueller.")


def test_an_unknown_call_has_no_card(session, tenant_id):
    make_call(session, tenant_id)

    assert team_missed(session, tenant_id, "1760000000.9", now=REPORTED) is None
    assert session.scalar(select(func.count()).select_from(Callback)) == 0


def test_a_call_of_another_tenant_is_not_found(session, tenant_id):
    other = uuid.UUID(
        seed(session, tenant_name="Anderer Betrieb", timezone="Europe/Berlin").tenant_id
    )
    make_call(session, other)

    assert team_missed(session, tenant_id, "1760000000.1", now=REPORTED) is None


def test_the_newest_call_of_that_id_counts_and_an_old_one_never(session, tenant_id):
    """The line's ids are not unique for ever: an id seen again days later is
    another call."""
    old = make_call(session, tenant_id, started_at=STARTED - timedelta(days=3))

    assert team_missed(session, tenant_id, "1760000000.1", now=REPORTED) is None
    assert cards(session, old.id) == []

    new = make_call(session, tenant_id)
    assert team_missed(session, tenant_id, "1760000000.1", now=REPORTED) is not None
    assert len(cards(session, new.id)) == 1


def test_of_two_calls_with_that_id_in_the_window_the_newer_gets_the_card(
    session, tenant_id
):
    earlier = make_call(session, tenant_id, started_at=STARTED - timedelta(hours=1))
    later = make_call(session, tenant_id)

    assert team_missed(session, tenant_id, "1760000000.1", now=REPORTED) is not None

    assert cards(session, earlier.id) == []
    assert len(cards(session, later.id)) == 1


def test_a_second_report_returns_the_same_card(session, tenant_id):
    call = make_call(session, tenant_id)

    first = team_missed(session, tenant_id, "1760000000.1", now=REPORTED)
    again = team_missed(session, tenant_id, "1760000000.1", now=REPORTED)

    assert first is not None and again is not None
    assert first.callback_id == again.callback_id
    assert len(cards(session, call.id)) == 1
    assert session.scalar(select(func.count()).select_from(OutboxEvent)) == 1


def test_a_card_the_core_wrote_in_the_call_stays_the_only_one(session, tenant_id):
    call = make_call(session, tenant_id)
    earlier = create_callback(
        session,
        CreateCallbackRequest(
            call_id=call.id,
            tenant_id=tenant_id,
            phone=CALLER,
            reason="not_understood",
            summary="Anliegen konnte automatisch nicht geklärt werden.",
        ),
        now=STARTED,
    )

    task = team_missed(session, tenant_id, "1760000000.1", now=REPORTED)

    assert task is not None and task.callback_id == earlier.callback_id
    assert len(cards(session, call.id)) == 1


def test_an_open_card_counts_also_when_no_number_is_left(session, tenant_id):
    """Withheld caller id, the core wrote a card under the number the guest
    named, and the process that knew that number is gone: the card is there,
    and the caller may hear so (ultra review on PR #345)."""
    call = make_call(session, tenant_id, caller_id=None)
    earlier = create_callback(
        session,
        CreateCallbackRequest(
            call_id=call.id,
            tenant_id=tenant_id,
            phone="+497215550222",
            reason="human_requested",
            summary="Kunde wollte mit einem Menschen sprechen.",
        ),
        now=STARTED,
    )

    task = team_missed(session, tenant_id, "1760000000.1", now=REPORTED)

    assert task is not None and task.callback_id == earlier.callback_id
    session.refresh(call)
    assert call.outcome == "callback"


@pytest.mark.parametrize("logged", ["abandoned", "completed"])
def test_the_outcome_is_callback_whichever_write_comes_first(
    session, tenant_id, logged
):
    """The dialplan rang the team although the core handed nothing over (`voice`
    too slow to answer, the backstop): the log derives another outcome. The
    card makes it "callback", before the log or after it."""
    first = make_call(session, tenant_id, sid="1760000000.1", outcome=logged)
    assert team_missed(session, tenant_id, "1760000000.1", now=REPORTED) is not None
    session.refresh(first)
    assert first.outcome == "callback"

    second = make_call(session, tenant_id, sid="1760000000.2", outcome=None)
    assert team_missed(session, tenant_id, "1760000000.2", now=REPORTED) is not None
    ended = end_call(
        session,
        EndCallRequest(call_id=second.id, tenant_id=tenant_id, outcome=logged),
        now=REPORTED,
    )
    assert ended.outcome == "callback"


def test_an_error_outcome_stays(session, tenant_id):
    """The outage path logged the call as an error; the card does not hide it."""
    call = make_call(session, tenant_id, outcome="error")

    assert team_missed(session, tenant_id, "1760000000.1", now=REPORTED) is not None

    session.refresh(call)
    assert call.outcome == "error"


def test_a_report_before_the_call_log_keeps_its_outcome(session, tenant_id):
    """A busy team telephone answers within a fraction of a second, while the
    call log of our leg may still be written: the log keeps 'callback'."""
    call = make_call(session, tenant_id, outcome=None)

    assert team_missed(session, tenant_id, "1760000000.1", now=REPORTED) is not None
    ended = end_call(
        session,
        EndCallRequest(call_id=call.id, tenant_id=tenant_id, outcome="transferred"),
        now=REPORTED,
    )

    assert ended.outcome == "callback"
    session.refresh(call)
    assert call.ended_at is not None and call.outcome == "callback"


def test_an_outage_logged_after_the_report_stays_an_error(session, tenant_id):
    """The outage path hands the call on, the busy team answers before its log:
    the card stays, and so does the error the outage is counted by (Codex,
    own review of T-10.8)."""
    call = make_call(session, tenant_id, outcome=None)

    assert team_missed(session, tenant_id, "1760000000.1", now=REPORTED) is not None
    ended = end_call(
        session,
        EndCallRequest(call_id=call.id, tenant_id=tenant_id, outcome="error"),
        now=REPORTED,
    )

    assert ended.outcome == "error"
    assert len(cards(session, call.id)) == 1


@pytest.mark.parametrize(
    ("logged", "after"), [("transferred", "callback"), ("error", "error")]
)
def test_a_report_waits_for_the_call_log_and_reads_what_it_wrote(
    migrated_db_url, logged, after
):
    """Both take the call's row: the report that comes while end_call holds it
    waits, and reads the logged outcome after it. Without the lock it would
    turn an 'error' it never saw into 'callback'."""
    engine = create_engine(migrated_db_url)
    try:
        with Session(engine) as setup:
            tenant_id = uuid.UUID(
                seed(
                    setup, tenant_name="Testbetrieb", timezone="Europe/Berlin"
                ).tenant_id
            )
            call_id = make_call(setup, tenant_id, outcome=None).id

        results: list[object] = []

        def report() -> None:
            with Session(engine) as s:
                results.append(team_missed(s, tenant_id, "1760000000.1", now=REPORTED))

        # Closed whatever fails, or the row stays locked and the worker waits
        # until the database is dropped.
        with Session(engine) as holder:
            holder.execute(
                text("select 1 from calls where id = :id for update"), {"id": call_id}
            )
            worker = threading.Thread(target=report)
            worker.start()
            worker.join(timeout=0.5)
            assert worker.is_alive()  # waits on the row
            end_call(
                holder,
                EndCallRequest(call_id=call_id, tenant_id=tenant_id, outcome=logged),
                now=REPORTED,
            )
        worker.join(timeout=10)

        assert results and results[0] is not None
        with Session(engine) as check:
            call = check.get(Call, call_id)
            assert call is not None
            assert call.outcome == after
    finally:
        engine.dispose()


def _wait_for_advisory_waiter(engine) -> None:
    """Until a session waits on an advisory lock: proof of waiting, not a sleep."""
    for _ in range(100):
        with Session(engine) as probe:
            if probe.scalar(
                text(
                    "select count(*) from pg_locks"
                    " where locktype = 'advisory' and not granted"
                    " and database = (select oid from pg_database"
                    " where datname = current_database())"
                )
            ):
                return
        threading.Event().wait(0.05)
    raise AssertionError("nobody waits on the advisory lock")


def test_a_report_without_a_number_waits_for_the_card_the_core_is_writing(
    migrated_db_url,
):
    """#1273: the report takes the call's row with FOR NO KEY UPDATE, which the
    core's card insert does not block. Without a number it found no card yet,
    marked the call "abandoned" and returned none, and then the core's card
    came. It waits for the writer's lock of the card and reads it."""
    engine = create_engine(migrated_db_url)
    try:
        with Session(engine) as setup:
            tenant_id = uuid.UUID(
                seed(
                    setup, tenant_name="Testbetrieb", timezone="Europe/Berlin"
                ).tenant_id
            )
            call_id = make_call(setup, tenant_id, caller_id=None).id

        results: list[object] = []

        def report() -> None:
            with Session(engine) as s:
                results.append(team_missed(s, tenant_id, "1760000000.1", now=REPORTED))

        # The core's create_callback between its lock and its commit.
        with Session(engine) as core:
            create._lock_call(core, tenant_id, call_id)
            card = Callback(
                tenant_id=tenant_id,
                call_id=call_id,
                phone="+497215550222",
                reason="human_requested",
                summary="Kunde wollte mit einem Menschen sprechen.",
                status="open",
                created_at=STARTED,
            )
            core.add(card)
            core.flush()
            card_id = card.id
            worker = threading.Thread(target=report)
            worker.start()
            _wait_for_advisory_waiter(engine)
            core.commit()
        worker.join(timeout=10)

        assert results and getattr(results[0], "callback_id", None) == card_id
        with Session(engine) as check:
            call = check.get(Call, call_id)
            assert call is not None and call.outcome == "callback"
            assert len(cards(check, call_id)) == 1
    finally:
        engine.dispose()


def test_a_wait_for_the_card_that_runs_out_marks_the_call_abandoned(migrated_db_url):
    """#1273: the wait is bounded by the statement timeout. A writer that holds
    the lock longer must not leave the call "transferred" (counted as handed
    over) beside no card: the old path marks it abandoned."""
    engine = create_engine(migrated_db_url)
    quick = create_engine(
        migrated_db_url, connect_args={"options": "-c statement_timeout=1500"}
    )
    try:
        with Session(engine) as setup:
            tenant_id = uuid.UUID(
                seed(
                    setup, tenant_name="Testbetrieb", timezone="Europe/Berlin"
                ).tenant_id
            )
            call_id = make_call(setup, tenant_id, caller_id=None).id

        with Session(engine) as core:
            create._lock_call(core, tenant_id, call_id)
            with Session(quick) as reporter:
                task = team_missed(reporter, tenant_id, "1760000000.1", now=REPORTED)
            core.rollback()

        assert task is None
        with Session(engine) as check:
            call = check.get(Call, call_id)
            assert call is not None and call.outcome == "abandoned"
    finally:
        engine.dispose()
        quick.dispose()


def test_a_card_written_after_the_report_lifts_the_abandoned_call(migrated_db_url):
    """#1287 review: the report took the card lock first, found no card and
    committed "abandoned"; the core's card came after it. The call must not
    stay lost beside an open card: the insert of the card lifts it."""
    engine = create_engine(migrated_db_url)
    try:
        with Session(engine) as setup:
            tenant_id = uuid.UUID(
                seed(
                    setup, tenant_name="Testbetrieb", timezone="Europe/Berlin"
                ).tenant_id
            )
            call_id = make_call(setup, tenant_id, caller_id=None).id

        with Session(engine) as reporter:
            assert (
                team_missed(reporter, tenant_id, "1760000000.1", now=REPORTED) is None
            )
        with Session(engine) as core:
            create_callback(
                core,
                CreateCallbackRequest(
                    call_id=call_id,
                    tenant_id=tenant_id,
                    phone="+497215550222",
                    reason="human_requested",
                    summary="Kunde wollte mit einem Menschen sprechen.",
                ),
                now=REPORTED,
            )
        with Session(engine) as check:
            call = check.get(Call, call_id)
            assert call is not None and call.outcome == "callback"
            assert len(cards(check, call_id)) == 1
    finally:
        engine.dispose()


def test_a_card_keeps_an_error_and_a_completed_call(migrated_db_url):
    """Only a lost call is lifted: an error stays counted as the outage, and
    a call the agent completed keeps its outcome beside its card."""
    engine = create_engine(migrated_db_url)
    try:
        with Session(engine) as setup:
            tenant_id = uuid.UUID(
                seed(
                    setup, tenant_name="Testbetrieb", timezone="Europe/Berlin"
                ).tenant_id
            )
            ids = {
                outcome: make_call(setup, tenant_id, sid=sid, outcome=outcome).id
                for outcome, sid in (("error", "1.1"), ("completed", "1.2"))
            }
        for outcome, call_id in ids.items():
            with Session(engine) as core:
                create_callback(
                    core,
                    CreateCallbackRequest(
                        call_id=call_id,
                        tenant_id=tenant_id,
                        phone=CALLER,
                        reason="human_requested",
                        summary="Bitte zurückrufen.",
                    ),
                    now=REPORTED,
                )
            with Session(engine) as check:
                call = check.get(Call, call_id)
                assert call is not None and call.outcome == outcome
    finally:
        engine.dispose()


def test_a_wait_that_runs_out_with_a_number_marks_the_call_abandoned(
    migrated_db_url,
):
    """#1287 review: with the caller's number known, a writer holding the card
    lock past the statement timeout raised out of the report, and the call
    stayed "transferred" with no card. It ends abandoned, as without a number;
    the writer's card lifts it once it lands."""
    engine = create_engine(migrated_db_url)
    quick = create_engine(
        migrated_db_url, connect_args={"options": "-c statement_timeout=1500"}
    )
    try:
        with Session(engine) as setup:
            tenant_id = uuid.UUID(
                seed(
                    setup, tenant_name="Testbetrieb", timezone="Europe/Berlin"
                ).tenant_id
            )
            call_id = make_call(setup, tenant_id).id

        with Session(engine) as core:
            create._lock_call(core, tenant_id, call_id)
            with Session(quick) as reporter:
                task = team_missed(reporter, tenant_id, "1760000000.1", now=REPORTED)
            core.rollback()

        assert task is None
        with Session(engine) as check:
            call = check.get(Call, call_id)
            assert call is not None and call.outcome == "abandoned"
            assert cards(check, call_id) == []
    finally:
        engine.dispose()
        quick.dispose()


def test_a_report_waiting_on_a_card_of_an_abandoned_call_does_not_deadlock(
    migrated_db_url,
):
    """#1287 Codex: the log made the call "abandoned"; the core inserts its
    card under the key while the report holds the call's row (FOR NO KEY
    UPDATE) and waits for that key. The card's lift of the outcome must not
    wait for that row: a deadlock would abort one of them, the card maybe."""
    engine = create_engine(migrated_db_url)
    try:
        with Session(engine) as setup:
            tenant_id = uuid.UUID(
                seed(
                    setup, tenant_name="Testbetrieb", timezone="Europe/Berlin"
                ).tenant_id
            )
            call_id = make_call(
                setup, tenant_id, caller_id=None, outcome="abandoned"
            ).id

        results: list[object] = []
        errors: list[BaseException] = []

        def report() -> None:
            try:
                with Session(engine) as s:
                    results.append(
                        team_missed(s, tenant_id, "1760000000.1", now=REPORTED)
                    )
            except BaseException as exc:  # noqa: BLE001 - the test reads it
                errors.append(exc)

        with Session(engine) as core:
            create._lock_call(core, tenant_id, call_id)
            worker = threading.Thread(target=report)
            worker.start()
            _wait_for_advisory_waiter(engine)
            card = create_callback(
                core,
                CreateCallbackRequest(
                    call_id=call_id,
                    tenant_id=tenant_id,
                    phone="+497215550222",
                    reason="human_requested",
                    summary="Kunde wollte mit einem Menschen sprechen.",
                ),
                now=REPORTED,
            )
        worker.join(timeout=10)

        assert not errors
        assert results and getattr(results[0], "callback_id", None) == card.callback_id
        with Session(engine) as check:
            call = check.get(Call, call_id)
            assert call is not None and call.outcome == "callback"
            assert len(cards(check, call_id)) == 1
    finally:
        engine.dispose()


# -- the kitchen marker of a guest who spoke of an allergy (#956) ---------------

MARKER = f"{SUMMARY_NOTE_TO_CLEAR}."


def test_a_failed_call_with_an_allergy_said_leads_its_card_with_the_marker(
    session, tenant_id
):
    """#956: the voice failed mid-call, so the core wrote no card; the line's
    card still tells the team to ask about the kitchen note, in front of the
    reason, and names no allergy (L13)."""
    make_call(session, tenant_id, transfer_reason=None, outcome="error")

    task = team_missed(
        session, tenant_id, "1760000000.1", kitchen_note=True, now=REPORTED
    )

    assert task is not None
    assert task.summary == f"{SUMMARY_MISSED} {MARKER} Anliegen nicht bekannt."


def test_without_an_allergy_said_the_card_has_no_marker(session, tenant_id):
    make_call(session, tenant_id, transfer_reason=None, outcome="error")

    task = team_missed(session, tenant_id, "1760000000.1", now=REPORTED)

    assert task is not None
    assert SUMMARY_NOTE_TO_CLEAR not in task.summary


def test_the_marker_stands_before_the_bookings_of_a_failed_call(session, tenant_id):
    """A booking takes the place of "Anliegen nicht bekannt"; the marker still
    leads, and the bookings follow from the database."""
    call = make_call(session, tenant_id, transfer_reason=None, outcome="error")
    _reservation(session, call)

    task = team_missed(
        session, tenant_id, "1760000000.1", kitchen_note=True, now=REPORTED
    )

    assert task is not None
    assert task.summary == (
        f"{SUMMARY_MISSED} {MARKER} {SUMMARY_BOOKED} {TABLE_BOOKED}."
    )


def test_a_core_card_with_the_marker_carries_it_once(session, tenant_id):
    """The core's cards lead with the marker already (#940)."""
    make_call(session, tenant_id, transfer_reason="human_requested")
    summary = f"{MARKER} Kunde möchte mit einem Mitarbeiter sprechen."

    task = team_missed(
        session,
        tenant_id,
        "1760000000.1",
        summary=summary,
        kitchen_note=True,
        now=REPORTED,
    )

    assert task is not None
    assert task.summary == f"{SUMMARY_MISSED} {summary}"
    assert task.summary.count(SUMMARY_NOTE_TO_CLEAR) == 1


def test_a_core_card_without_the_marker_gets_it_in_front(session, tenant_id):
    make_call(session, tenant_id, transfer_reason="human_requested")
    summary = "Kunde möchte mit einem Mitarbeiter sprechen."

    task = team_missed(
        session,
        tenant_id,
        "1760000000.1",
        summary=summary,
        kitchen_note=True,
        now=REPORTED,
    )

    assert task is not None
    assert task.summary == f"{SUMMARY_MISSED} {MARKER} {summary}"


def test_a_call_the_team_never_rang_carries_the_marker_too(session, tenant_id):
    make_call(session, tenant_id, transfer_reason=None, outcome="abandoned")

    task = team_missed(
        session,
        tenant_id,
        "1760000000.1",
        rang=False,
        kitchen_note=True,
        now=REPORTED,
    )

    assert task is not None
    assert task.summary == f"{SUMMARY_HUNG_UP} {MARKER} Anliegen nicht bekannt."


def test_a_core_card_with_the_marker_only_inside_gets_it_in_front(session, tenant_id):
    """A health note replaced inside an order line (`_order_lines`) stands at
    the end of the core's card, where the cut for the bookings reaches first;
    the line's card leads with the marker as well."""
    make_call(session, tenant_id, transfer_reason="human_requested")
    summary = (
        f"Offene Bestellung, nicht gebucht: 1x 13 Pho Bo ({SUMMARY_NOTE_TO_CLEAR})."
    )

    task = team_missed(
        session,
        tenant_id,
        "1760000000.1",
        summary=summary,
        kitchen_note=True,
        now=REPORTED,
    )

    assert task is not None
    assert task.summary == f"{SUMMARY_MISSED} {MARKER} {summary}"


# -- the marker from the database, when the line's memory has none (#969) -------


@pytest.mark.parametrize("row", ["order", "reservation", "item"])
def test_a_health_note_of_the_call_marks_the_card_without_the_lines_memory(
    session, tenant_id, row
):
    """#969: `voice` restarted mid-call, or the report reached a process that
    never saw the call, so the line knows of no allergy. The core wrote it on a
    row of the call, a draft too: the card leads with the marker from there,
    and never names the note (L13)."""
    call = make_call(session, tenant_id, transfer_reason=None, outcome="error")
    if row == "reservation":
        _reservation(session, call, status="draft")
    else:
        order = _order(session, call, status="draft")
        if row == "item":
            order.note = None
            dish = MenuItem(
                tenant_id=tenant_id,
                number="13",
                name="Pho Bo",
                category="Suppen",
                price_cents=690,
            )
            session.add(dish)
            session.flush()
            session.add(
                OrderItem(
                    tenant_id=tenant_id,
                    order_id=order.id,
                    menu_item_id=dish.id,
                    quantity=2,
                    unit_price_cents=690,
                    note="WICHTIG !!! Allergie: Erdnuesse",
                )
            )
            session.commit()

    task = team_missed(session, tenant_id, "1760000000.1", now=REPORTED)

    assert task is not None
    assert task.summary == f"{SUMMARY_MISSED} {MARKER} Anliegen nicht bekannt."


@pytest.mark.parametrize(
    "note", ["Bitte klingeln", "Koriander vermeiden", "WICHTIG !!! Hintereingang"]
)
def test_a_note_that_speaks_of_no_health_marks_nothing(session, tenant_id, note):
    """Read as the core reads a note (`speaks_of_health`), not by the wider
    pattern the retention job deletes notes by: "vermeiden" names no health."""
    call = make_call(session, tenant_id, transfer_reason=None, outcome="error")
    _order(session, call, status="draft").note = note
    session.commit()

    task = team_missed(session, tenant_id, "1760000000.1", now=REPORTED)

    assert task is not None
    assert SUMMARY_NOTE_TO_CLEAR not in task.summary


def test_a_health_note_of_another_call_marks_nothing(session, tenant_id):
    make_call(session, tenant_id, transfer_reason=None, outcome="error")
    other = make_call(session, tenant_id, sid="1760000000.2", transfer_reason=None)
    _order(session, other, status="draft")

    task = team_missed(session, tenant_id, "1760000000.1", now=REPORTED)

    assert task is not None
    assert SUMMARY_NOTE_TO_CLEAR not in task.summary


def test_a_failing_read_of_the_notes_costs_the_marker_never_the_card(
    session, tenant_id, monkeypatch
):
    """Rule 5: the card is the team's only notice of the call; a read of the
    notes that fails (a statement timeout) leaves it without the marker."""
    call = make_call(session, tenant_id, transfer_reason=None, outcome="error")
    _order(session, call, status="draft")

    def broken(db, _call):
        db.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(transfer, "_call_notes", broken)

    task = team_missed(session, tenant_id, "1760000000.1", now=REPORTED)

    assert task is not None
    assert task.summary == f"{SUMMARY_MISSED} Anliegen nicht bekannt."
    assert len(cards(session, call.id)) == 1


def test_a_missed_leg_brings_the_open_order_onto_the_card_of_the_call(
    session, tenant_id
):
    """#998 no. 1: the core wrote a card earlier in the call, and the card of
    the handover names an order unplaced. Nobody answers the team leg: the
    open card gets the order, never a second card, and keeps its reason."""
    call = make_call(session, tenant_id, transfer_reason="human_requested")
    order = "Offene Bestellung, nicht aufgegeben: 2x 23 Pizza Margherita."
    earlier = create_callback(
        session,
        CreateCallbackRequest(
            call_id=call.id,
            tenant_id=tenant_id,
            phone=CALLER,
            reason="complaint",
            summary="Kunde hat sich beschwert.",
        ),
        now=STARTED,
    )

    task = team_missed(
        session,
        tenant_id,
        "1760000000.1",
        summary=f"Kunde wollte mit einem Menschen sprechen. {order}",
        now=REPORTED,
    )

    assert task is not None and task.callback_id == earlier.callback_id
    assert task.reason == "complaint"
    assert task.summary == (
        f"Kunde hat sich beschwert. {SUMMARY_MISSED} "
        f"Kunde wollte mit einem Menschen sprechen. {order}"
    )
    assert len(cards(session, call.id)) == 1
