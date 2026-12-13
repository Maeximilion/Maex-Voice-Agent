"""Requests of data subjects (T-11.8, docs/09 §2 U2): the log and its deadline, who
the person is, access, erasure and objection, on the verified person's rows only."""

import json
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import create_engine, func, select, update
from sqlalchemy.orm import Session

from api.core.errors import Ambiguous, Conflict, FieldErrors, InvalidInput, NotFound
from api.domain.confirm import confirm
from api.domain.customers import contact, find_customer
from api.domain.customers.contact import note_contact, note_order
from api.domain.customers.personal import thin_payload
from api.domain.customers.phone import number_or_none
from api.domain.customers.requests import (
    ERASED_UNSENT,
    NOTE_MAX,
    SAY_NO_DETAILS,
    Details,
    LedgerEntry,
    access_copy,
    answer_request,
    answered_requests,
    can_extend,
    erase,
    extend_deadline,
    get_request,
    has_run,
    log_request,
    log_request_once,
    log_token,
    look,
    open_requests,
    record_objection,
    replay_ledger,
    verify,
)
from api.domain.ordering.board import cancel_order, version_of
from api.domain.ordering.handover import ack_ticket
from api.jobs.retention import purge
from api.models import (
    Address,
    AuditLog,
    Call,
    Callback,
    ConsentLog,
    Customer,
    DataSubjectRequest,
    MenuItem,
    OpeningHours,
    Order,
    OrderItem,
    OutboxEvent,
    RecognitionObjection,
    Recording,
    Reservation,
    ServiceConfig,
)
from api.schemas.confirm import ConfirmRequest
from api.tests.test_domain_draft_order import _tenant, item

ZONE = "Europe/Berlin"
NOW = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)
PAST = datetime(2026, 10, 12, 18, 0, tzinfo=UTC)
FUTURE = NOW + timedelta(days=8)
PHONE = "+497221555123"
OTHER_PHONE = "+497221555999"
MUELLER = Details(name="Müller", days=(date(2026, 10, 12),))


@pytest.fixture
def session(migrated_db_url):
    engine = create_engine(migrated_db_url)
    with Session(engine) as s:
        yield s
    engine.dispose()


@pytest.fixture
def tenant_id(session) -> uuid.UUID:
    return _tenant(session, "Testbetrieb")


def _call(session, tenant_id, caller_id=PHONE, started_at=PAST) -> Call:
    call = Call(
        tenant_id=tenant_id,
        external_session_id=uuid.uuid4().hex,
        caller_id=caller_id,
        started_at=started_at,
        delete_after=started_at.date(),
    )
    session.add(call)
    session.flush()
    return call


def _order(
    session,
    tenant_id,
    name="Müller",
    phone=PHONE,
    ready_at=PAST,
    status="handed_over",
    call=None,
    customer=None,
    item_note=None,
) -> Order:
    call = call or _call(session, tenant_id, phone)
    order = Order(
        tenant_id=tenant_id,
        call_id=call.id,
        type="pickup",
        status=status,
        customer_id=customer.id if customer else None,
        customer_name=name,
        phone=phone,
        booked_on_own_line=phone == number_or_none(call.caller_id),
        note="Bitte klingeln",
        items_total_cents=1200,
        total_cents=1200,
        ready_at=ready_at,
        idempotency_key=uuid.uuid4().hex,
    )
    session.add(order)
    session.flush()
    session.add(
        OrderItem(
            tenant_id=tenant_id,
            order_id=order.id,
            menu_item_id=item(session, tenant_id, "23"),
            quantity=1,
            unit_price_cents=1200,
            note=item_note,
        )
    )
    session.flush()
    return order


def _reservation(
    session,
    tenant_id,
    name="Müller",
    phone=PHONE,
    reserved_for=PAST,
    status="confirmed",
    call=None,
) -> Reservation:
    call = call or _call(session, tenant_id, phone)
    reservation = Reservation(
        tenant_id=tenant_id,
        call_id=call.id,
        status=status,
        guest_name=name,
        phone=phone,
        booked_on_own_line=phone == number_or_none(call.caller_id),
        party_size=2,
        reserved_for=reserved_for,
        idempotency_key=uuid.uuid4().hex,
    )
    session.add(reservation)
    session.flush()
    return reservation


def _callback(session, tenant_id, call, phone=PHONE, status="done") -> Callback:
    callback = Callback(
        tenant_id=tenant_id,
        call_id=call.id,
        phone=phone,
        reason="out_of_scope",
        summary="Möchte seine Daten löschen lassen",
        status=status,
    )
    session.add(callback)
    session.flush()
    return callback


def _customer(session, tenant_id, name="Müller", phone=PHONE) -> Customer:
    """A customer with a confirmed delivery from their own line: only such a
    row is recognized (`find_customer`)."""
    customer = Customer(tenant_id=tenant_id, phone=phone, name=name, order_count=1)
    session.add(customer)
    session.flush()
    return customer


def _address(
    session, tenant_id, customer, street="Hauptstraße", is_default=True
) -> Address:
    """By default the address the team's mark of a delivery made the
    customer's (`board.settle_default`)."""
    address = Address(
        tenant_id=tenant_id,
        customer_id=customer.id,
        street=street,
        house_number="12a",
        postal_code="76530",
        city="Ort",
        is_default=is_default,
    )
    session.add(address)
    session.flush()
    return address


def _event(session, tenant_id, event_type="order.confirmed", status="sent", **ids):
    event = OutboxEvent(
        tenant_id=tenant_id,
        event_type=event_type,
        payload={"customer_name": "Müller", "phone": PHONE, **ids},
        status=status,
    )
    session.add(event)
    session.flush()
    return event


def _request(session, tenant_id, kind="erasure", **overrides) -> DataSubjectRequest:
    fields = {
        "kind": kind,
        "channel": "mail",
        "note": "Frau Müller, Bestellung vom 12.10.",
        "received_at": NOW,
        "zone": ZONE,
    } | overrides
    return log_request(session, tenant_id, **fields)


def _fresh(session, row):
    session.expire_all()
    return session.get(type(row), row.id)


# The log and its deadline


def test_a_request_gets_a_reference_and_the_deadline_of_one_month(session, tenant_id):
    request = _request(session, tenant_id)
    assert request.reference == "dsr_2026_001"
    assert request.deadline == date(2026, 12, 2)
    assert _request(session, tenant_id).reference == "dsr_2026_002"


def test_the_deadline_of_the_31st_is_the_last_day_of_a_shorter_month(
    session, tenant_id
):
    received = datetime(2027, 1, 31, 12, 0, tzinfo=UTC)
    assert _request(session, tenant_id, received_at=received).deadline == date(
        2027, 2, 28
    )


def test_the_year_of_a_reference_and_the_day_of_the_deadline_are_the_restaurants(
    session, tenant_id
):
    # 23:30 UTC on New Year's Eve is already the new year in Berlin.
    received = datetime(2026, 12, 31, 23, 30, tzinfo=UTC)
    request = _request(session, tenant_id, received_at=received)
    assert request.reference == "dsr_2027_001"
    assert request.deadline == date(2027, 2, 1)


def test_references_count_per_tenant(session, tenant_id):
    _request(session, tenant_id)
    assert _request(session, _tenant(session, "Zwei")).reference == "dsr_2026_001"


def test_a_line_of_the_interim_file_keeps_its_reference_and_dates(session, tenant_id):
    received = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)
    request = _request(
        session, tenant_id, received_at=received, reference="dsr_2026_007"
    )
    answer_request(session, request, "done", NOW, ZONE)
    assert (request.reference, request.deadline) == ("dsr_2026_007", date(2026, 11, 30))
    assert request.answered_at == NOW
    assert _request(session, tenant_id).reference == "dsr_2026_008"


def test_a_reference_that_can_hold_a_name_is_refused(session, tenant_id):
    with pytest.raises(InvalidInput):
        _request(session, tenant_id, reference="dsr_mueller")


def test_a_reference_is_logged_once(session, tenant_id):
    first = _request(session, tenant_id)
    with pytest.raises(Conflict):
        _request(session, tenant_id, reference=first.reference)


def test_a_reference_is_found_in_its_tenant_only(session, tenant_id):
    request = _request(session, tenant_id)
    assert get_request(session, tenant_id, request.reference) is request
    with pytest.raises(NotFound):
        get_request(session, _tenant(session, "Zwei"), request.reference)


def test_open_requests_come_by_deadline_and_stay_in_their_tenant(session, tenant_id):
    later = _request(session, tenant_id)
    sooner = _request(session, tenant_id, received_at=NOW - timedelta(days=20))
    done = _request(session, tenant_id)
    answer_request(session, done, "done", NOW, ZONE)
    _request(session, _tenant(session, "Zwei"))
    assert open_requests(session, tenant_id) == [sooner, later]


def test_a_complex_request_gets_two_more_months_once(session, tenant_id):
    request = _request(session, tenant_id)
    extend_deadline(session, request, ZONE)
    assert request.deadline == date(2027, 2, 2)
    with pytest.raises(Conflict):
        extend_deadline(session, request, ZONE)


def test_the_answer_sets_the_end_of_the_third_year_after_it(session, tenant_id):
    request = _request(session, tenant_id)
    answer_request(session, request, "done", NOW, ZONE)
    assert request.answered_at == NOW
    assert request.outcome == "done"
    assert request.delete_after == date(2029, 12, 31)
    # What the row keeps until then needs the details no longer than the period.
    assert request.verification_note is not None


def test_the_year_of_the_answer_is_the_restaurants(session, tenant_id):
    request = _request(session, tenant_id)
    answered = datetime(2026, 12, 31, 23, 30, tzinfo=UTC)
    answer_request(session, request, "done", answered, ZONE)
    assert request.delete_after == date(2030, 12, 31)


def test_a_request_is_answered_once(session, tenant_id):
    request = _request(session, tenant_id)
    answer_request(session, request, "done", NOW, ZONE)
    with pytest.raises(Conflict):
        answer_request(session, request, "refused", NOW, ZONE)


def test_an_answer_before_the_receipt_is_refused(session, tenant_id):
    request = _request(session, tenant_id)
    with pytest.raises(InvalidInput):
        answer_request(session, request, "done", NOW - timedelta(days=2), ZONE)


def test_the_log_writes_the_audit_log_without_a_name(session, tenant_id):
    request = _request(session, tenant_id)
    answer_request(session, request, "done", NOW, ZONE)
    entries = session.scalars(
        select(AuditLog).where(AuditLog.entity_id == request.id).order_by(AuditLog.id)
    ).all()
    assert [entry.action for entry in entries] == [
        "data_subject.request_logged",
        "data_subject.request_answered",
    ]
    assert "Müller" not in json.dumps([entry.payload for entry in entries])


# Who the person is


@pytest.mark.parametrize(
    "details",
    [
        Details(name="Müller"),
        Details(name="", days=(date(2026, 10, 12),)),
        Details(name="   ", days=(date(2026, 10, 12),)),
        Details(name="Müller", street="Hauptstraße", postal_code="76530"),
        Details(name="Müller", phones=(PHONE,)),
    ],
)
def test_a_name_alone_or_a_date_alone_verifies_nobody(session, tenant_id, details):
    _order(session, tenant_id)
    with pytest.raises(InvalidInput):
        verify(session, tenant_id, details, ZONE, NOW)


def test_a_name_with_the_date_of_an_order_verifies_the_person(session, tenant_id):
    order = _order(session, tenant_id)
    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    assert person.orders == [order]
    assert person.phones == {PHONE}


def test_the_date_is_the_restaurants(session, tenant_id):
    # 23:30 UTC is already the 13th in Berlin.
    late = datetime(2026, 10, 12, 23, 30, tzinfo=UTC)
    _order(session, tenant_id, ready_at=late)
    with pytest.raises(NotFound):
        verify(session, tenant_id, MUELLER, ZONE, NOW)
    details = Details(name="Müller", days=(date(2026, 10, 13),))
    assert verify(session, tenant_id, details, ZONE, NOW).orders


def test_a_name_with_the_date_of_a_reservation_verifies_the_person(session, tenant_id):
    reservation = _reservation(session, tenant_id)
    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    assert person.reservations == [reservation]


def test_a_table_the_team_entered_by_hand_joins_a_verified_person_only(
    session, tenant_id
):
    """A tablet reservation (T-3.12) has no line to prove its guest: alone it
    verifies nobody, it joins the person another row of its number verified,
    and its empty call stands for no call of theirs."""
    tablet = Reservation(
        tenant_id=tenant_id,
        call_id=None,
        source="tablet",
        status="confirmed",
        guest_name="Müller",
        phone=PHONE,
        party_size=2,
        reserved_for=PAST - timedelta(days=3),
        idempotency_key=uuid.uuid4().hex,
    )
    session.add(tablet)
    session.flush()
    alone = Details(name="Müller", days=(date(2026, 10, 9),))
    with pytest.raises(NotFound):
        verify(session, tenant_id, alone, ZONE, NOW)

    agent = _reservation(session, tenant_id)
    person = verify(session, tenant_id, MUELLER, ZONE, NOW)

    assert {r.id for r in person.reservations} == {tablet.id, agent.id}
    assert [c.id for c in person.calls] == [agent.call_id]
    tablet_id = tablet.id
    erase(session, _request(session, tenant_id), person)
    session.expire_all()
    assert session.get(Reservation, tablet_id) is None


def test_the_umlaut_spelling_of_the_name_makes_no_difference(session, tenant_id):
    order = _order(session, tenant_id)
    details = Details(name="  MUELLER ", days=MUELLER.days)
    assert verify(session, tenant_id, details, ZONE, NOW).orders == [order]


def test_a_name_with_the_delivery_address_verifies_the_person(session, tenant_id):
    customer = _customer(session, tenant_id)
    _address(session, tenant_id, customer)
    order = _order(session, tenant_id, customer=customer)
    details = Details(
        name="Müller",
        street="Hauptstrasse",
        house_number="12 A",
        postal_code="76530",
    )
    person = verify(session, tenant_id, details, ZONE, NOW)
    assert person.customers == [customer]
    assert person.orders == [order]


def test_a_customer_whose_orders_lost_their_name_is_still_reached(session, tenant_id):
    """Orders lose the name after 90 days, the customer stays for 24 months."""
    customer = _customer(session, tenant_id)
    customer.last_order_at = PAST
    other = _customer(session, tenant_id, name="Schmidt")
    other.last_order_at = PAST
    old = _order(session, tenant_id, name="", phone="")
    session.flush()
    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    assert person.customers == [customer]
    assert person.orders == []
    assert old.call_id not in {call.id for call in person.calls}


def _delivery(session, tenant_id, customer, address, status, caller_id=PHONE) -> Order:
    order = _order(
        session,
        tenant_id,
        status=status,
        customer=customer,
        call=_call(session, tenant_id, caller_id=caller_id),
    )
    order.type = "delivery"
    order.address_id = address.id
    session.flush()
    return order


def test_an_address_only_a_draft_brought_verifies_nobody(session, tenant_id):
    """#1130 finding 16: a caller who presents Müller's number orders a
    delivery to an address of their choice and hangs up before the yes. The
    draft hangs that address on Müller's customer row; it must not open it."""
    customer = _customer(session, tenant_id)
    _address(session, tenant_id, customer)
    planted = _address(
        session, tenant_id, customer, street="Fremdgasse", is_default=False
    )
    _delivery(session, tenant_id, customer, planted, status="draft")
    with pytest.raises(NotFound):
        verify(session, tenant_id, replace(ADDRESS, street="Fremdgasse"), ZONE, NOW)
    assert verify(session, tenant_id, ADDRESS, ZONE, NOW).customers == [customer]


@pytest.mark.parametrize(
    ("status", "caller_id", "verifies"),
    [("confirmed", PHONE, True), ("confirmed", OTHER_PHONE, False)],
    ids=["own-line", "named-number"],
)
def test_an_address_of_a_confirmed_own_line_delivery_verifies(
    session, tenant_id, status, caller_id, verifies
):
    """Not yet the default (the team marks it delivered later), but the guest
    said yes to it on their own line."""
    customer = _customer(session, tenant_id)
    _address(session, tenant_id, customer)
    second = _address(session, tenant_id, customer, street="Nebenweg", is_default=False)
    _delivery(session, tenant_id, customer, second, status, caller_id)
    details = replace(ADDRESS, street="Nebenweg")
    if verifies:
        assert verify(session, tenant_id, details, ZONE, NOW).customers == [customer]
    else:
        with pytest.raises(NotFound):
            verify(session, tenant_id, details, ZONE, NOW)


def test_a_wrong_house_number_verifies_nobody(session, tenant_id):
    _address(session, tenant_id, _customer(session, tenant_id))
    details = Details(
        name="Müller", street="Hauptstraße", house_number="13", postal_code="76530"
    )
    with pytest.raises(NotFound):
        verify(session, tenant_id, details, ZONE, NOW)


def test_the_right_date_with_a_wrong_name_verifies_nobody(session, tenant_id):
    _order(session, tenant_id, name="Schmidt")
    with pytest.raises(NotFound):
        verify(session, tenant_id, MUELLER, ZONE, NOW)


def test_the_right_name_with_a_wrong_date_verifies_nobody(session, tenant_id):
    _order(session, tenant_id)
    details = Details(name="Müller", days=(date(2026, 10, 13),))
    with pytest.raises(NotFound):
        verify(session, tenant_id, details, ZONE, NOW)


def test_a_row_of_another_tenant_verifies_nobody(session, tenant_id):
    _order(session, tenant_id)
    with pytest.raises(NotFound):
        verify(session, _tenant(session, "Zwei"), MUELLER, ZONE, NOW)


def test_a_shared_number_opens_only_the_row_with_the_name(session, tenant_id):
    mine = _order(session, tenant_id)
    theirs = _order(session, tenant_id, name="Schmidt")
    table = _reservation(session, tenant_id, name="Schmidt")
    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    assert person.orders == [mine]
    assert theirs not in person.orders
    assert table not in person.reservations


def test_the_same_name_on_another_number_is_another_person(session, tenant_id):
    mine = _order(session, tenant_id)
    _order(session, tenant_id, phone=OTHER_PHONE, ready_at=PAST + timedelta(days=1))
    assert verify(session, tenant_id, MUELLER, ZONE, NOW).orders == [mine]


TWO_DAYS = (date(2026, 10, 12), date(2026, 10, 13))


def test_a_second_number_counts_with_a_detail_of_its_own(session, tenant_id):
    """Only with every number named (`--phone`): re-audit 02.11.2026, evening,
    two details on two numbers are refused without them (below)."""
    mine = _order(session, tenant_id)
    second = _order(
        session, tenant_id, phone=OTHER_PHONE, ready_at=PAST + timedelta(days=1)
    )
    details = Details(name="Müller", days=TWO_DAYS, phones=(PHONE, OTHER_PHONE))
    person = verify(session, tenant_id, details, ZONE, NOW)
    assert {order.id for order in person.orders} == {mine.id, second.id}
    assert person.phones == {PHONE, OTHER_PHONE}


def _namesake_on_the_next_day(session, tenant_id) -> tuple[Order, Customer]:
    """Müller on PHONE on the 12th, and another Müller on OTHER_PHONE with an
    order on the 13th and the delivery address of ADDRESS."""
    mine = _order(session, tenant_id)
    _order(session, tenant_id, phone=OTHER_PHONE, ready_at=PAST + timedelta(days=1))
    namesake = _customer(session, tenant_id, phone=OTHER_PHONE)
    _address(session, tenant_id, namesake)
    return mine, namesake


WITH_ADDRESS = Details(
    name="Müller",
    days=TWO_DAYS[:1],
    street="Hauptstraße",
    house_number="12a",
    postal_code="76530",
)


@pytest.mark.parametrize(
    "details",
    [Details(name="Müller", days=TWO_DAYS), WITH_ADDRESS],
    ids=["two days", "day and address"],
)
def test_two_details_on_two_numbers_ask_for_every_number(session, tenant_id, details):
    """Re-audit 02.11.2026, evening: each detail opens one number, the union
    two, and `find`, `erase` and `object` would reach the namesake."""
    _namesake_on_the_next_day(session, tenant_id)
    with pytest.raises(Ambiguous, match="--phone"):
        verify(session, tenant_id, details, ZONE, NOW)


@pytest.mark.parametrize(
    "details",
    [Details(name="Müller", days=TWO_DAYS), WITH_ADDRESS],
    ids=["two days", "day and address"],
)
def test_one_number_named_keeps_only_its_rows(session, tenant_id, details):
    mine, namesake = _namesake_on_the_next_day(session, tenant_id)
    said = replace(details, phones=("07221 555123",))
    person = verify(session, tenant_id, said, ZONE, NOW)
    assert person.orders == [mine]
    assert person.phones == {PHONE}
    assert namesake not in person.customers


def test_two_details_on_one_number_need_no_number(session, tenant_id):
    first = _order(session, tenant_id)
    later = _order(session, tenant_id, ready_at=PAST + timedelta(days=1))
    person = verify(session, tenant_id, Details("Müller", TWO_DAYS), ZONE, NOW)
    assert {order.id for order in person.orders} == {first.id, later.id}
    assert person.phones == {PHONE}


def test_a_later_order_of_the_person_counts_without_a_date_of_its_own(
    session, tenant_id
):
    first = _order(session, tenant_id)
    later = _order(session, tenant_id, ready_at=PAST + timedelta(days=5))
    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    assert {order.id for order in person.orders} == {first.id, later.id}


def test_a_callback_on_the_call_of_an_order_is_the_persons(session, tenant_id):
    call = _call(session, tenant_id)
    _order(session, tenant_id, call=call)
    callback = _callback(session, tenant_id, call)
    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    assert person.calls == [call]
    assert person.callbacks == [callback]
    assert not person.unclaimed_calls
    assert not person.unclaimed_callbacks


def test_rows_with_only_the_number_wait_for_the_guests_word(session, tenant_id):
    _order(session, tenant_id)
    call = _call(session, tenant_id, caller_id="0049 7221 555123")
    callback = _callback(session, tenant_id, call)
    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    assert person.unclaimed_calls == [call]
    assert person.unclaimed_callbacks == [callback]
    assert call not in person.calls
    assert callback not in person.callbacks


def test_a_claimed_row_counts_as_the_persons(session, tenant_id):
    _order(session, tenant_id)
    call = _call(session, tenant_id)
    callback = _callback(session, tenant_id, call)
    person = verify(session, tenant_id, MUELLER, ZONE, NOW, claimed=[call.id])
    assert call in person.calls
    assert person.unclaimed_callbacks == [callback]
    person = verify(
        session, tenant_id, MUELLER, ZONE, NOW, claimed=[call.id, callback.id]
    )
    assert callback in person.callbacks
    assert not person.unclaimed_callbacks


def test_a_claim_on_a_row_not_on_offer_is_refused(session, tenant_id):
    _order(session, tenant_id)
    theirs = _order(session, tenant_id, name="Schmidt")
    for row_id in (theirs.call_id, uuid.uuid4()):
        with pytest.raises(InvalidInput):
            verify(session, tenant_id, MUELLER, ZONE, NOW, claimed=[row_id])


def test_a_call_with_two_guests_waits_for_the_guests_word(session, tenant_id):
    call = _call(session, tenant_id)
    _order(session, tenant_id, call=call)
    _reservation(session, tenant_id, name="Schmidt", call=call)
    callback = _callback(session, tenant_id, call)
    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    assert (person.calls, person.callbacks) == ([], [])
    assert person.unclaimed_calls == [call]
    assert person.unclaimed_callbacks == [callback]


def test_a_call_with_another_guests_name_is_not_offered(session, tenant_id):
    _order(session, tenant_id)
    theirs = _order(session, tenant_id, name="Schmidt")
    callback = _callback(session, tenant_id, session.get(Call, theirs.call_id))
    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    assert not person.unclaimed_calls
    assert not person.unclaimed_callbacks
    assert callback not in person.callbacks


# #888 S3: the caller ID is compared as a number, its digits only narrow the search.

LONGER_NUMBERS = [PHONE + "0", "+43" + PHONE.removeprefix("+49")]


@pytest.mark.parametrize("caller_id", LONGER_NUMBERS, ids=["extension", "abroad"])
def test_a_number_that_only_holds_the_persons_digits_is_not_offered(
    session, tenant_id, caller_id
):
    """A switchboard's extension, or the same digits behind another country
    code: a stranger's call, its times and its recording."""
    _order(session, tenant_id)
    stranger = _call(session, tenant_id, caller_id=caller_id)
    _recording(session, tenant_id, stranger)
    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    assert stranger not in [*person.calls, *person.unclaimed_calls]
    with pytest.raises(InvalidInput):
        verify(session, tenant_id, MUELLER, ZONE, NOW, claimed=[stranger.id])

    _erase(session, tenant_id)
    assert _fresh(session, stranger).caller_id == caller_id
    recording = session.scalar(
        select(Recording).where(Recording.call_id == stranger.id)
    )
    assert recording.withdrawn_at is None


def test_the_persons_number_in_another_spelling_is_still_offered(session, tenant_id):
    _order(session, tenant_id)
    calls = [
        _call(session, tenant_id, caller_id=spelling)
        for spelling in (PHONE, "07221 555123", "0049 7221 555123")
    ]
    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    assert set(person.unclaimed_calls) == set(calls)


# Security audit 02.11.2026 (docs/09 §5): a detail opens only what was booked on
# the line its call came from, and one person at a time.

ADDRESS = Details(
    name="Müller", street="Hauptstraße", house_number="12a", postal_code="76530"
)
OWN_DAY = PAST + timedelta(days=3)


def _planted(session, tenant_id, kind):
    """What a caller on OTHER_PHONE leaves behind who books under Müller's name
    and number: a draft needs no yes. A delivery draft also writes a customer
    with the planter's own address, and no confirmed delivery from its line
    ever counts on it (`customers.contact.note_order`)."""
    call = _call(session, tenant_id, caller_id=OTHER_PHONE)
    if kind == "order":
        _order(session, tenant_id, call=call, status="draft")
    elif kind == "reservation":
        _reservation(session, tenant_id, call=call, status="draft")
    else:
        row = Customer(
            tenant_id=tenant_id,
            phone=PHONE,
            name="Müller",
            created_at=PAST,
            last_contact_at=PAST,
        )
        session.add(row)
        session.flush()
        _address(session, tenant_id, row)


@pytest.mark.parametrize("kind", ["order", "reservation", "customer"])
@pytest.mark.parametrize("details", [MUELLER, ADDRESS], ids=["day", "address"])
def test_rows_booked_under_a_named_number_open_nothing(
    session, tenant_id, kind, details
):
    """The neighbour's own order is on another day: the planted rows must not
    lead to it."""
    _order(session, tenant_id, ready_at=OWN_DAY)
    _planted(session, tenant_id, kind)
    with pytest.raises(NotFound):
        verify(session, tenant_id, details, ZONE, NOW)


@pytest.mark.parametrize("caller_id", [None, "anonymous"])
def test_a_row_from_a_withheld_line_opens_nothing(session, tenant_id, caller_id):
    _order(session, tenant_id, call=_call(session, tenant_id, caller_id=caller_id))
    with pytest.raises(NotFound):
        verify(session, tenant_id, MUELLER, ZONE, NOW)


@pytest.mark.parametrize(
    ("kind", "status"),
    [("order", "draft"), ("reservation", "draft"), ("reservation", "cancelled")],
)
def test_a_booking_without_a_yes_on_the_own_line_opens_nothing(
    session, tenant_id, kind, status
):
    """#888 S4: a caller who presents Müller's number books under Müller's name
    and hangs up. The row looks booked on the own line, but nobody said yes."""
    (_order if kind == "order" else _reservation)(session, tenant_id, status=status)
    with pytest.raises(NotFound):
        verify(session, tenant_id, MUELLER, ZONE, NOW)


@pytest.mark.parametrize(
    ("kind", "status"),
    [
        ("order", "confirmed"),
        ("order", "approved"),
        ("order", "cancelled"),
        ("reservation", "confirmed"),
    ],
)
def test_a_booking_with_a_yes_on_the_own_line_opens_its_rows(
    session, tenant_id, kind, status
):
    row = (_order if kind == "order" else _reservation)(
        session, tenant_id, status=status
    )
    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    assert [*person.orders, *person.reservations] == [row]


def test_the_own_line_in_another_spelling_opens_its_rows(session, tenant_id):
    call = _call(session, tenant_id, caller_id="0049 7221 555123")
    order = _order(session, tenant_id, call=call)
    assert verify(session, tenant_id, MUELLER, ZONE, NOW).orders == [order]


def test_a_contact_booked_under_a_named_number_moves_no_day(session, tenant_id):
    """A table confirmed under Müller's number from another line must not make
    its day a detail of Müller."""
    customer = _customer(session, tenant_id)
    customer.last_order_at = customer.last_contact_at = PAST - timedelta(days=30)
    table = _reservation(
        session,
        tenant_id,
        call=_call(session, tenant_id, caller_id=OTHER_PHONE),
        reserved_for=FUTURE,
        status="draft",
    )
    assert _confirm(session, tenant_id, table, "reservation").status == "confirmed"
    day = Details(name="Müller", days=(NOW.date(), FUTURE.date()))
    with pytest.raises(NotFound):
        verify(session, tenant_id, day, ZONE, NOW)


def test_a_callback_on_the_own_line_moves_no_day(session, tenant_id):
    """#888 S4: a callback or a complaint moves `last_contact_at` of every
    customer on the presented number, no yes asked. A spoofed number would
    make today a detail of Müller."""
    customer = _customer(session, tenant_id)
    customer.last_order_at = PAST
    call = _call(session, tenant_id, started_at=NOW)
    note_contact(session, tenant_id, call.id, PHONE, NOW)
    assert customer.last_contact_at == NOW
    with pytest.raises(NotFound):
        verify(session, tenant_id, replace(MUELLER, days=(NOW.date(),)), ZONE, NOW)
    assert verify(session, tenant_id, MUELLER, ZONE, NOW).customers == [customer]


@pytest.mark.parametrize("details", [MUELLER, ADDRESS], ids=["day", "address"])
def test_one_detail_with_the_name_on_two_numbers_asks_for_more(
    session, tenant_id, details
):
    """Two guests called Müller, each on a number of their own: the union would
    hand one the other's data."""
    for phone in (PHONE, OTHER_PHONE):
        _address(session, tenant_id, _customer(session, tenant_id, phone=phone))
        _order(session, tenant_id, phone=phone)
    with pytest.raises(Ambiguous):
        verify(session, tenant_id, details, ZONE, NOW)


@pytest.mark.parametrize("said", ["07221 555123", PHONE])
def test_the_number_the_guest_used_tells_them_apart(session, tenant_id, said):
    mine = _order(session, tenant_id)
    theirs = _order(session, tenant_id, phone=OTHER_PHONE)
    details = Details(name="Müller", days=MUELLER.days, phones=(said,))
    person = verify(session, tenant_id, details, ZONE, NOW)
    assert person.orders == [mine]
    assert person.phones == {PHONE}
    copy = json.dumps(access_copy(session, tenant_id, person)["copy"], default=str)
    assert str(theirs.id) not in copy
    assert OTHER_PHONE not in copy


def test_a_number_narrows_and_never_opens(session, tenant_id):
    _order(session, tenant_id)
    details = Details(name="Müller", days=MUELLER.days, phones=(OTHER_PHONE,))
    with pytest.raises(NotFound):
        verify(session, tenant_id, details, ZONE, NOW)


# #523: the own line is read once, at the draft. An objection, an erasure and
# the caller ID's period clear `calls.caller_id`, the booking stays longer.

LONG_AGO = NOW - timedelta(days=100)


@pytest.mark.parametrize("kind", ["order", "reservation"])
def test_a_booking_stays_verifiable_after_the_objection(session, tenant_id, kind):
    """A pickup or table guest has no customer with an order counted: their
    booking is the only detail, and the objection cleared its caller ID."""
    row = (_order if kind == "order" else _reservation)(session, tenant_id)
    request = _request(session, tenant_id, kind="objection")
    record_objection(session, request, verify(session, tenant_id, MUELLER, ZONE, NOW))
    assert session.get(Call, row.call_id).caller_id is None

    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    assert [*person.orders, *person.reservations] == [_fresh(session, row)]
    # The call is the booking's, not the number's: it stays the person's.
    assert [call.id for call in person.calls] == [row.call_id]


def test_a_table_booked_long_ahead_verifies_after_the_caller_id_went(
    session, tenant_id
):
    """The caller ID goes 90 days after the call, the table's name 90 days
    after its own day."""
    call = _call(session, tenant_id, started_at=LONG_AGO)
    table = _reservation(session, tenant_id, call=call)
    session.commit()
    purge(session, NOW)
    assert _fresh(session, call).caller_id is None

    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    assert person.reservations == [_fresh(session, table)]


def test_a_kept_table_verifies_for_the_later_erasure(session, tenant_id):
    """The first erasure clears the caller ID of the kept table's call too."""
    table = _reservation(session, tenant_id, reserved_for=FUTURE)
    ahead = Details(name="Müller", days=(FUTURE.date(),))
    _erase(session, tenant_id, ahead, keep=[table.id])
    assert session.get(Call, table.call_id).caller_id is None

    person = verify(session, tenant_id, ahead, ZONE, NOW)
    assert person.reservations == [_fresh(session, table)]


@pytest.mark.parametrize("kind", ["order", "reservation"])
def test_a_booking_under_a_named_number_stays_closed_after_the_clean_up(
    session, tenant_id, kind
):
    """Booked under Müller's name and number from another line, the row never
    opened Müller: a cleared caller ID must not open it either."""
    call = _call(session, tenant_id, caller_id=OTHER_PHONE, started_at=LONG_AGO)
    (_order if kind == "order" else _reservation)(session, tenant_id, call=call)
    session.commit()
    purge(session, NOW)
    assert _fresh(session, call).caller_id is None
    with pytest.raises(NotFound):
        verify(session, tenant_id, MUELLER, ZONE, NOW)


def test_each_booking_of_a_call_keeps_its_own_line(session, tenant_id):
    """One call from Müller's line books Müller's table and one under a
    neighbour's name and number, both long ahead."""
    call = _call(session, tenant_id, started_at=LONG_AGO)
    mine = _reservation(session, tenant_id, call=call)
    _reservation(session, tenant_id, name="Schmidt", phone=OTHER_PHONE, call=call)
    session.commit()
    purge(session, NOW)
    assert _fresh(session, call).caller_id is None

    assert verify(session, tenant_id, MUELLER, ZONE, NOW).reservations == [
        _fresh(session, mine)
    ]
    with pytest.raises(NotFound):
        verify(session, tenant_id, replace(MUELLER, name="Schmidt"), ZONE, NOW)


# Access


def test_the_copy_holds_the_persons_rows_and_nothing_of_another_guest(
    session, tenant_id
):
    call = _call(session, tenant_id)
    order = _order(session, tenant_id, call=call, item_note="ohne Zwiebeln")
    _reservation(session, tenant_id, call=call)
    _callback(session, tenant_id, call)
    customer = _customer(session, tenant_id)
    _address(session, tenant_id, customer)
    session.add(
        ConsentLog(
            tenant_id=tenant_id,
            call_id=call.id,
            question="Darf ich?",
            answer="yes",
            answered_at=PAST,
        )
    )
    _event(session, tenant_id, order_id=str(order.id))
    _order(session, tenant_id, name="Schmidt", phone=PHONE, item_note="Schmidts Wunsch")
    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    copy = access_copy(session, tenant_id, person)
    text = json.dumps(copy, default=str, ensure_ascii=False)
    for held in (
        "Müller",
        "Bitte klingeln",
        "ohne Zwiebeln",
        "Hauptstraße",
        "Darf ich",
    ):
        assert held in text
    assert "Schmidt" not in text


def _recording(session, tenant_id, call) -> Recording:
    row = Recording(
        tenant_id=tenant_id,
        call_id=call.id,
        file_name=f"{call.external_session_id}.wav",
        started_at=PAST,
    )
    session.add(row)
    session.commit()
    return row


def test_the_copy_names_the_recording_of_the_persons_call(session, tenant_id):
    call = _call(session, tenant_id)
    _order(session, tenant_id, call=call)
    recorded = _recording(session, tenant_id, call)

    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    copy = access_copy(session, tenant_id, person)["copy"]

    assert [row["file_name"] for row in copy["recordings"]] == [recorded.file_name]


def test_the_erasure_withdraws_the_persons_recording(session, tenant_id):
    """U2: every store. The file goes with the next pass of the deletion job,
    the one process that holds the folder, and the ledger names the row."""
    call = _call(session, tenant_id)
    _order(session, tenant_id, call=call)
    other_call = _call(session, tenant_id, caller_id=OTHER_PHONE)
    _order(session, tenant_id, call=other_call, name="Schmidt", phone=OTHER_PHONE)
    recorded = _recording(session, tenant_id, call)
    other = _recording(session, tenant_id, other_call)
    request = _request(session, tenant_id)

    ledger = erase(session, request, verify(session, tenant_id, MUELLER, ZONE, NOW))

    session.commit()
    session.expire_all()
    assert session.get(Recording, recorded.id).withdrawn_at is not None
    assert session.get(Recording, other.id).withdrawn_at is None
    assert LedgerEntry("recordings", recorded.id, "withdrawn") in ledger


def test_the_team_sees_that_a_number_only_call_was_recorded(session, tenant_id):
    """The security review of T-11.3: the copy cannot name the recording of a
    call that is not yet the person's, so the team must know to ask about it;
    once claimed, the copy names it and the erasure withdraws it."""
    _order(session, tenant_id)
    recorded_call = _call(session, tenant_id)
    plain_call = _call(session, tenant_id)
    recorded = _recording(session, tenant_id, recorded_call)

    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    copy = access_copy(session, tenant_id, person)

    assert not copy["copy"]["recordings"]
    asked = {row["id"]: row["recorded"] for row in copy["ask_the_guest"]["calls"]}
    assert asked == {recorded_call.id: True, plain_call.id: False}
    claimed = verify(session, tenant_id, MUELLER, ZONE, NOW, claimed=[recorded_call.id])
    names = access_copy(session, tenant_id, claimed)["copy"]["recordings"]
    assert [row["file_name"] for row in names] == [recorded.file_name]


@pytest.mark.parametrize("caller_id", [OTHER_PHONE, None], ids=["other", "withheld"])
def test_a_call_from_another_line_under_the_persons_name_waits_for_their_word(
    session, tenant_id, caller_id
):
    """#1130 finding 15: someone books a table under Müller's name and number
    from a line of their own and says yes to the recording. That caller ID,
    consent and recording are not Müller's until Müller claims the call."""
    _order(session, tenant_id)
    other_call = _call(session, tenant_id, caller_id=caller_id)
    table = _reservation(session, tenant_id, call=other_call, reserved_for=FUTURE)
    session.add(
        ConsentLog(
            tenant_id=tenant_id,
            call_id=other_call.id,
            question="Darf ich?",
            answer="yes",
            answered_at=PAST,
        )
    )
    recorded = _recording(session, tenant_id, other_call)

    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    copy = access_copy(session, tenant_id, person)

    assert table in person.reservations
    assert other_call.id not in {row["id"] for row in copy["copy"]["calls"]}
    assert not copy["copy"]["consent_log"]
    assert not copy["copy"]["recordings"]
    asked = {row["id"]: row["recorded"] for row in copy["ask_the_guest"]["calls"]}
    assert asked == {other_call.id: True}
    claimed = verify(session, tenant_id, MUELLER, ZONE, NOW, claimed=[other_call.id])
    names = access_copy(session, tenant_id, claimed)["copy"]["recordings"]
    assert [row["file_name"] for row in names] == [recorded.file_name]


def test_the_copy_keeps_number_only_rows_apart_for_the_team(session, tenant_id):
    _order(session, tenant_id)
    call = _call(session, tenant_id)
    callback = _callback(session, tenant_id, call)
    session.add(RecognitionObjection(tenant_id=tenant_id, phone=PHONE))
    session.flush()
    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    copy = access_copy(session, tenant_id, person)
    assert not copy["copy"]["callbacks"]
    ask = copy["ask_the_guest"]
    assert [row["id"] for row in ask["calls"]] == [call.id]
    assert [row["id"] for row in ask["callbacks"]] == [callback.id]
    assert ask["recognition_objections"] == [PHONE]


def _labels(session, tenant_id, order, labels, action="order.draft_created"):
    session.add(
        AuditLog(
            tenant_id=tenant_id,
            actor="agent",
            action=action,
            entity="order",
            entity_id=order.id,
            payload={"labels": labels},
        )
    )
    session.flush()


def _lines_of_the_copy(session, tenant_id):
    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    return access_copy(session, tenant_id, person)["copy"]["orders"][0]["items"]


def test_the_copy_names_the_dish_as_it_was_ordered(session, tenant_id):
    """Renamed since the call: the guest ordered the name that was read back."""
    order = _order(session, tenant_id)
    _labels(session, tenant_id, order, [["23", "Pho wie damals"]])
    lines = _lines_of_the_copy(session, tenant_id)
    assert [(line["number"], line["dish"]) for line in lines] == [
        ("23", "Pho wie damals")
    ]


def test_the_copy_takes_the_labels_of_the_last_correction(session, tenant_id):
    order = _order(session, tenant_id)
    _labels(session, tenant_id, order, [["23", "Erst so"]])
    _labels(session, tenant_id, order, [["24", "Dann so"]], action="order.corrected")
    assert _lines_of_the_copy(session, tenant_id)[0]["dish"] == "Dann so"


def test_each_label_stays_with_its_line(session, tenant_id):
    order = _order(session, tenant_id, item_note="erste Position")
    first = session.scalar(select(OrderItem).where(OrderItem.order_id == order.id))
    session.add(
        OrderItem(
            tenant_id=tenant_id,
            order_id=order.id,
            menu_item_id=first.menu_item_id,
            quantity=3,
            unit_price_cents=1200,
            note="zweite Position",
            created_at=first.created_at + timedelta(microseconds=1),
        )
    )
    _labels(session, tenant_id, order, [["23", "Erste"], ["24", "Zweite"]])
    lines = _lines_of_the_copy(session, tenant_id)
    assert [(line["dish"], line["note"]) for line in lines] == [
        ("Erste", "erste Position"),
        ("Zweite", "zweite Position"),
    ]


def test_the_copy_falls_back_to_the_menu_without_stored_labels(session, tenant_id):
    order = _order(session, tenant_id)
    line = session.scalar(select(OrderItem).where(OrderItem.order_id == order.id))
    dish = session.get(MenuItem, line.menu_item_id)
    lines = _lines_of_the_copy(session, tenant_id)
    assert [(row["number"], row["dish"]) for row in lines] == [(dish.number, dish.name)]


def test_reading_the_copy_writes_nothing(session, tenant_id):
    order = _order(session, tenant_id)
    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    access_copy(session, tenant_id, person)
    assert not session.dirty
    assert _fresh(session, order).customer_name == "Müller"


# Erasure


def _everything(session, tenant_id):
    """The stores of U2 for one guest, each with a row of the kind the job changes."""
    call = _call(session, tenant_id)
    customer = _customer(session, tenant_id)
    address = _address(session, tenant_id, customer)
    order = _order(
        session, tenant_id, call=call, customer=customer, item_note="ohne Zwiebeln"
    )
    reservation = _reservation(session, tenant_id, call=call)
    callback = _callback(session, tenant_id, call)
    events = [
        _event(session, tenant_id, order_id=str(order.id), revision=1),
        _event(
            session,
            tenant_id,
            "reservation.confirmed",
            reservation_id=str(reservation.id),
        ),
        _event(session, tenant_id, "callback.created", callback_id=str(callback.id)),
    ]
    consent = ConsentLog(
        tenant_id=tenant_id,
        call_id=call.id,
        question="Darf ich?",
        answer="yes",
        answered_at=PAST,
    )
    session.add(consent)
    session.flush()
    return call, customer, address, order, reservation, callback, events, consent


def _erase(session, tenant_id, details=MUELLER, keep=(), claimed=()):
    request = _request(session, tenant_id)
    person = verify(session, tenant_id, details, ZONE, NOW, claimed=claimed)
    return erase(session, request, person, keep=keep)


def test_erasure_reaches_every_store_and_the_tax_row_stays(session, tenant_id):
    call, customer, address, order, reservation, callback, events, consent = (
        _everything(session, tenant_id)
    )
    total, items = order.total_cents, order.items_total_cents
    gone = [
        (Customer, customer.id),
        (Address, address.id),
        (Reservation, reservation.id),
        (OutboxEvent, events[1].id),
    ]
    _erase(session, tenant_id)
    session.expire_all()

    assert [session.get(*row) for row in gone] == [None] * 4

    kept = session.get(Order, order.id)
    assert kept.customer_name == ""
    assert kept.phone == ""
    assert kept.note is None
    assert kept.customer_id is None
    assert kept.address_id is None
    assert (kept.total_cents, kept.items_total_cents) == (total, items)
    assert kept.ready_at == PAST
    assert kept.call_id == call.id
    line = session.scalar(select(OrderItem).where(OrderItem.order_id == order.id))
    assert line.note is None
    assert line.unit_price_cents == 1200

    done = session.get(Callback, callback.id)
    assert (done.phone, done.summary) == ("", "")
    assert session.get(Call, call.id).caller_id is None
    assert session.get(OutboxEvent, events[0].id).payload == {
        "order_id": str(order.id),
        "revision": 1,
    }
    assert session.get(OutboxEvent, events[2].id).payload == {
        "callback_id": str(callback.id)
    }
    assert session.get(ConsentLog, consent.id) is not None


def test_erasure_leaves_another_guest_on_the_same_number_alone(session, tenant_id):
    _order(session, tenant_id)
    call = _call(session, tenant_id)
    theirs = _order(session, tenant_id, name="Schmidt", call=call)
    table = _reservation(session, tenant_id, name="Schmidt")
    customer = _customer(session, tenant_id, name="Schmidt")
    callback = _callback(session, tenant_id, call)
    event = _event(session, tenant_id, order_id=str(theirs.id))
    _erase(session, tenant_id)
    session.expire_all()
    assert session.get(Order, theirs.id).customer_name == "Schmidt"
    assert session.get(Order, theirs.id).phone == PHONE
    assert session.get(Reservation, table.id).guest_name == "Schmidt"
    assert session.get(Customer, customer.id) is not None
    assert session.get(Callback, callback.id).phone == PHONE
    assert session.get(Call, call.id).caller_id == PHONE
    assert session.get(OutboxEvent, event.id).payload["customer_name"] == "Müller"


def test_a_second_guest_on_one_call_keeps_their_event(session, tenant_id):
    call = _call(session, tenant_id)
    _order(session, tenant_id, call=call)
    table = _reservation(session, tenant_id, name="Schmidt", call=call)
    event = _event(
        session,
        tenant_id,
        "reservation.confirmed",
        reservation_id=str(table.id),
        call_id=str(call.id),
    )
    _erase(session, tenant_id)
    session.expire_all()
    assert session.get(Reservation, table.id).guest_name == "Schmidt"
    assert session.get(OutboxEvent, event.id).payload["phone"] == PHONE


def test_erasure_stays_in_the_tenant(session, tenant_id):
    other = _tenant(session, "Zwei")
    _order(session, tenant_id)
    theirs = _order(session, other)
    customer = _customer(session, other)
    table = _reservation(session, other)
    _erase(session, tenant_id)
    session.expire_all()
    assert session.get(Order, theirs.id).customer_name == "Müller"
    assert session.get(Customer, customer.id) is not None
    assert session.get(Reservation, table.id) is not None
    assert session.get(Call, theirs.call_id).caller_id == PHONE


def test_a_number_only_row_stays_until_the_guest_claims_it(session, tenant_id):
    _order(session, tenant_id)
    call = _call(session, tenant_id)
    callback = _callback(session, tenant_id, call)
    _erase(session, tenant_id)
    session.expire_all()
    assert session.get(Call, call.id).caller_id == PHONE
    assert session.get(Callback, callback.id).phone == PHONE


def test_a_claimed_row_goes_with_the_rest(session, tenant_id):
    _order(session, tenant_id)
    call = _call(session, tenant_id)
    callback = _callback(session, tenant_id, call)
    _erase(session, tenant_id, claimed=[call.id, callback.id])
    session.expire_all()
    assert session.get(Call, call.id).caller_id is None
    assert session.get(Callback, callback.id).phone == ""


def test_a_future_reservation_stops_the_erasure_until_it_is_closed(session, tenant_id):
    order = _order(session, tenant_id)
    table = _reservation(session, tenant_id, reserved_for=FUTURE)
    with pytest.raises(Conflict) as refused:
        _erase(session, tenant_id)
    assert str(table.id) in refused.value.message
    assert _fresh(session, order).customer_name == "Müller"
    assert _fresh(session, table).guest_name == "Müller"

    table.status = "cancelled"
    table_id = table.id
    _erase(session, tenant_id)
    session.expire_all()
    assert session.get(Reservation, table_id) is None
    assert session.get(Order, order.id).customer_name == ""


def test_a_future_reservation_the_guest_keeps_stays_whole(session, tenant_id):
    order = _order(session, tenant_id)
    table = _reservation(session, tenant_id, reserved_for=FUTURE)
    event = _event(
        session,
        tenant_id,
        "reservation.confirmed",
        reservation_id=str(table.id),
    )
    _erase(session, tenant_id, keep=[table.id])
    session.expire_all()
    assert session.get(Reservation, table.id).guest_name == "Müller"
    assert session.get(OutboxEvent, event.id).payload["phone"] == PHONE
    assert session.get(Order, order.id).customer_name == ""


def test_an_open_callback_stops_the_erasure_until_it_is_done(session, tenant_id):
    call = _call(session, tenant_id)
    _order(session, tenant_id, call=call)
    callback = _callback(session, tenant_id, call, status="open")
    with pytest.raises(Conflict):
        _erase(session, tenant_id)
    callback.status = "done"
    _erase(session, tenant_id)
    assert _fresh(session, callback).phone == ""


def test_an_order_still_in_the_kitchen_cannot_be_kept_and_waits(session, tenant_id):
    _order(session, tenant_id)
    cooking = _order(session, tenant_id, ready_at=FUTURE, status="confirmed")
    with pytest.raises(Conflict):
        _erase(session, tenant_id)
    with pytest.raises(InvalidInput):
        _erase(session, tenant_id, keep=[cooking.id])


@pytest.mark.parametrize(
    ("status", "handover_state"),
    [
        # Waiting for "Passt": `approve_order` builds the slip from these rows.
        ("confirmed", None),
        # A red card: "Nochmal senden" builds the slip from these rows.
        ("confirmed", "failed"),
        ("approved", "failed"),
        ("confirmed", "pending"),
        ("approved", "pending"),
    ],
)
def test_an_order_the_kitchen_has_no_slip_for_stops_the_erasure_past_its_time(
    session, tenant_id, status, handover_state
):
    order = _order(
        session,
        tenant_id,
        status=status,
        item_note="WICHTIG: Keine Erdnüsse. Grund: Allergie",
    )
    order.handover_state = handover_state
    session.flush()
    with pytest.raises(Conflict) as refused:
        _erase(session, tenant_id)
    assert str(order.id) in refused.value.message
    assert _fresh(session, order).customer_name == "Müller"
    line = session.scalar(select(OrderItem).where(OrderItem.order_id == order.id))
    assert line.note.startswith("WICHTIG")


def test_an_order_past_its_time_with_its_slip_out_is_finished(session, tenant_id):
    order = _order(session, tenant_id, status="approved")
    order.handover_state = "sent"
    session.flush()
    _erase(session, tenant_id)
    assert _fresh(session, order).customer_name == ""


def test_a_waiting_order_goes_once_the_kitchen_has_its_slip(session, tenant_id):
    order = _order(session, tenant_id, status="confirmed")
    with pytest.raises(Conflict):
        _erase(session, tenant_id)
    order.status = "approved"
    order.handover_state = "sent"
    session.flush()
    _erase(session, tenant_id)
    assert _fresh(session, order).customer_name == ""


def test_an_order_nobody_will_serve_goes_with_the_button(session, tenant_id):
    """Nobody ever tapped "Passt", so the order would stop the erasure for good."""
    order = _order(session, tenant_id, status="confirmed")
    session.commit()
    with pytest.raises(Conflict):
        _erase(session, tenant_id)

    cancel_order(session, tenant_id, order.id, version_of(session, order), now=NOW)

    assert verify(session, tenant_id, MUELLER, ZONE, NOW).open_rows == []
    _erase(session, tenant_id)
    kept = _fresh(session, order)
    assert (kept.customer_name, kept.status) == ("", "cancelled")


def test_a_cancel_note_on_its_way_stops_the_erasure_until_it_printed(
    session, tenant_id
):
    """The note carries the guest's name, like every slip: its event is open."""
    order = _order(session, tenant_id, status="approved")
    _labels(session, tenant_id, order, [["23", "Frühlingsrollen"]])
    printed = _event(session, tenant_id, order_id=str(order.id))
    printed.attempts = 1
    session.commit()

    cancel_order(session, tenant_id, order.id, version_of(session, order), now=NOW)

    with pytest.raises(Conflict) as refused:
        _erase(session, tenant_id)
    assert str(order.id) in refused.value.message
    note = session.scalar(
        select(OutboxEvent).where(
            OutboxEvent.status == "pending",
            OutboxEvent.payload["order_id"].astext == str(order.id),
        )
    )
    ack_ticket(session, tenant_id, note.id, True, NOW)

    _erase(session, tenant_id)
    assert _fresh(session, order).customer_name == ""


ALLERGY = "WICHTIG: Keine Erdnüsse. Grund: Allergie"
# Younger than `service_config.max_call_seconds`, 420 by default.
JUST_NOW = timedelta(minutes=2)
TOO_OLD = timedelta(minutes=8)


def _confirm(session, tenant_id, row, entity):
    request = ConfirmRequest(
        call_id=row.call_id,
        tenant_id=tenant_id,
        entity=entity,
        entity_id=row.id,
        idempotency_key=uuid.uuid4().hex,
    )
    return confirm(session, request, NOW)


def _draft(session, tenant_id, age=JUST_NOW, ended_at=None) -> Order:
    """A draft of a guest with an older order, the row that opens the person."""
    _order(session, tenant_id)
    draft = _order(session, tenant_id, status="draft", ready_at=None, item_note=ALLERGY)
    draft.created_at = NOW - age
    session.get(Call, draft.call_id).ended_at = ended_at
    session.flush()
    return draft


def _table_draft(session, tenant_id, age=JUST_NOW, ended_at=None) -> Reservation:
    _order(session, tenant_id)
    draft = _reservation(session, tenant_id, reserved_for=FUTURE, status="draft")
    draft.created_at = NOW - age
    session.get(Call, draft.call_id).ended_at = ended_at
    session.flush()
    return draft


def test_a_draft_its_call_can_confirm_stops_the_erasure(session, tenant_id):
    draft = _draft(session, tenant_id)
    with pytest.raises(Conflict) as refused:
        _erase(session, tenant_id)
    assert str(draft.id) in refused.value.message
    assert _fresh(session, draft).customer_name == "Müller"
    line = session.scalar(select(OrderItem).where(OrderItem.order_id == draft.id))
    assert line.note == ALLERGY


def test_the_yes_after_a_refused_erasure_brings_the_kitchen_its_allergy_note(
    session, tenant_id
):
    draft = _draft(session, tenant_id)
    with pytest.raises(Conflict):
        _erase(session, tenant_id)
    session.execute(
        update(ServiceConfig)
        .where(ServiceConfig.tenant_id == tenant_id)
        .values(call_mode="primary")
    )
    # NOW is a Monday, the seed's rest day, and the yes reads the hours (#1186).
    session.add(
        OpeningHours(
            tenant_id=tenant_id,
            weekday=NOW.weekday(),
            opens_at=time(0),
            closes_at=time(23, 59),
            service="pickup",
        )
    )
    _labels(session, tenant_id, draft, [["23", "Pho"]])
    assert _confirm(session, tenant_id, draft, "order").status == "confirmed"
    payload = session.scalar(
        select(OutboxEvent.payload).where(OutboxEvent.event_type == "order.confirmed")
    )
    assert payload["customer_name"] == "Müller"
    assert payload["items"][0]["note"] == ALLERGY


def test_an_order_draft_cannot_be_kept(session, tenant_id):
    draft = _draft(session, tenant_id)
    with pytest.raises(InvalidInput):
        _erase(session, tenant_id, keep=[draft.id])


@pytest.mark.parametrize(
    ("age", "ended_at"),
    [(JUST_NOW, NOW - timedelta(minutes=1)), (TOO_OLD, None)],
    ids=["call ended", "older than any call"],
)
def test_a_draft_no_call_can_confirm_goes_and_cannot_be_confirmed(
    session, tenant_id, age, ended_at
):
    """`confirm` itself takes any draft of its call, also of a call that ended,
    so an erasure closes it instead of leaving it to be confirmed without its
    notes, and waits for nobody."""
    draft = _draft(session, tenant_id, age, ended_at)
    _erase(session, tenant_id)
    kept = _fresh(session, draft)
    assert (kept.customer_name, kept.status) == ("", "cancelled")
    with pytest.raises(Conflict):
        _confirm(session, tenant_id, kept, "order")
    assert session.scalar(select(func.count()).select_from(OutboxEvent)) == 0


def test_a_reservation_draft_its_call_can_confirm_stops_the_erasure(session, tenant_id):
    draft = _table_draft(session, tenant_id)
    with pytest.raises(Conflict) as refused:
        _erase(session, tenant_id)
    assert str(draft.id) in refused.value.message
    assert _fresh(session, draft).guest_name == "Müller"


def test_the_yes_after_a_refused_erasure_keeps_the_reservation(session, tenant_id):
    draft = _table_draft(session, tenant_id)
    with pytest.raises(Conflict):
        _erase(session, tenant_id)
    assert _confirm(session, tenant_id, draft, "reservation").status == "confirmed"
    assert _fresh(session, draft).guest_name == "Müller"


def test_a_reservation_draft_the_guest_keeps_stays_whole(session, tenant_id):
    draft = _table_draft(session, tenant_id)
    _erase(session, tenant_id, keep=[draft.id])
    assert _fresh(session, draft).guest_name == "Müller"


@pytest.mark.parametrize(
    ("age", "ended_at"),
    [(JUST_NOW, NOW - timedelta(minutes=1)), (TOO_OLD, None)],
    ids=["call ended", "older than any call"],
)
def test_a_reservation_draft_no_call_can_confirm_goes_for_good(
    session, tenant_id, age, ended_at
):
    draft = _table_draft(session, tenant_id, age, ended_at)
    gone = SimpleNamespace(id=draft.id, call_id=draft.call_id)
    _erase(session, tenant_id)
    session.expire_all()
    assert session.get(Reservation, gone.id) is None
    with pytest.raises(NotFound):
        _confirm(session, tenant_id, gone, "reservation")


def test_a_soft_deleted_draft_stops_nothing(session, tenant_id):
    """A soft-deleted draft: `confirm` refuses it, so it stops nothing."""
    draft = _draft(session, tenant_id)
    draft.deleted_at = NOW
    session.flush()
    _erase(session, tenant_id)
    assert _fresh(session, draft).customer_name == ""


def test_an_unsent_event_stops_the_erasure_until_it_went_out(session, tenant_id):
    order = _order(session, tenant_id)
    event = _event(session, tenant_id, status="pending", order_id=str(order.id))
    with pytest.raises(Conflict):
        _erase(session, tenant_id)
    assert _fresh(session, order).customer_name == "Müller"
    event.status = "failed"
    _erase(session, tenant_id)
    assert _fresh(session, event).payload == {"order_id": str(order.id)}


def test_an_unsent_callback_event_stops_no_erasure(session, tenant_id):
    """`callback.created` carries ids and the reason only since #1158 D2:
    nothing of the guest for the erasure to wait for. One written before that
    still holds the number and loses it; n8n keeps the reason it reads, and the
    event still goes out."""
    call = _call(session, tenant_id)
    order = _order(session, tenant_id, call=call)
    callback = _callback(session, tenant_id, call)
    ids = {"callback_id": str(callback.id), "call_id": str(call.id)}
    event = _event(
        session,
        tenant_id,
        "callback.created",
        status="pending",
        reason="out_of_scope",
        **ids,
    )
    # Any other event's reason is free text (a printer's error) and goes.
    failed = _event(
        session,
        tenant_id,
        "order.handover_failed",
        status="failed",
        order_id=str(order.id),
        reason="Bon für Müller nicht gedruckt",
    )
    _erase(session, tenant_id)
    session.expire_all()
    assert _fresh(session, callback).phone == ""
    thinned = session.get(OutboxEvent, event.id)
    assert thinned.payload == {**ids, "reason": "out_of_scope"}
    assert thinned.status == "pending"
    assert session.get(OutboxEvent, failed.id).payload == {"order_id": str(order.id)}


def test_keeping_a_row_that_is_not_open_is_refused(session, tenant_id):
    order = _order(session, tenant_id)
    with pytest.raises(InvalidInput):
        _erase(session, tenant_id, keep=[order.id])


def test_the_ledger_names_every_row_without_a_name_or_a_number(session, tenant_id):
    call, customer, address, order, reservation, callback, events, _ = _everything(
        session, tenant_id
    )
    line = session.scalar(select(OrderItem).where(OrderItem.order_id == order.id))
    expected = {
        ("customers", customer.id, "deleted"),
        ("addresses", address.id, "deleted"),
        ("reservations", reservation.id, "deleted"),
        ("orders", order.id, "cleared"),
        ("order_items", line.id, "cleared"),
        ("callbacks", callback.id, "cleared"),
        ("calls", call.id, "cleared"),
        ("outbox", events[0].id, "thinned"),
        ("outbox", events[1].id, "deleted"),
        ("outbox", events[2].id, "thinned"),
    }
    ledger = _erase(session, tenant_id)
    assert {tuple(entry) for entry in ledger} == expected
    text = " ".join(str(entry) for entry in ledger)
    assert "Müller" not in text
    assert PHONE not in text


STORES: tuple[type[Any], ...] = (
    Address,
    Call,
    Callback,
    Customer,
    Order,
    OrderItem,
    OutboxEvent,
    Recording,
    Reservation,
    RecognitionObjection,
)


def _stores(session) -> dict[str, set[tuple[str, ...]]]:
    """Every row of the stores, without the times of the write itself."""
    session.expire_all()
    return {
        model.__tablename__: {
            tuple(
                repr(getattr(row, column.key))
                for column in model.__table__.columns
                if column.key != "updated_at"
            )
            for row in session.scalars(select(model))
        }
        for model in STORES
    }


def test_a_replay_after_a_restore_is_the_erasure_again(session, tenant_id):
    """U7 (#1085): a savepoint stands in for the dump. Every store of `erase`,
    the recording too, ends exactly as the erasure left it, and a second replay
    changes nothing."""
    call, *_ = _everything(session, tenant_id)
    _recording(session, tenant_id, call)
    request = _request(session, tenant_id)
    session.commit()
    dump = session.begin_nested()
    ledger = erase(session, request, verify(session, tenant_id, MUELLER, ZONE, NOW))
    erased = _stores(session)
    dump.rollback()
    assert _stores(session) != erased

    replay_ledger(session, tenant_id, ledger, date(2026, 11, 1))
    assert _stores(session) == erased
    replay_ledger(session, tenant_id, ledger, date(2026, 11, 1))
    assert _stores(session) == erased


def test_a_replay_fails_an_event_the_dump_held_pending(session, tenant_id):
    """#1158 D1: the dump was taken while an event still waited; it was sent and
    the guest erased afterwards. The replay thins the restored copy and must
    also take it out of the queue, as the deletion job does: else the dispatcher
    sends n8n or the print bridge an event without a guest."""
    _, _, _, _, _, _, events, _ = _everything(session, tenant_id)
    waiting = events[0]
    waiting.status = "pending"
    request = _request(session, tenant_id)
    session.commit()
    dump = session.begin_nested()
    session.execute(
        update(OutboxEvent)
        .where(OutboxEvent.id == waiting.id)
        .values(status="sent", sent_at=NOW)
    )
    ledger = erase(session, request, verify(session, tenant_id, MUELLER, ZONE, NOW))
    dump.rollback()
    session.expire_all()
    assert session.get(OutboxEvent, waiting.id).status == "pending"

    replay_ledger(session, tenant_id, ledger, date(2026, 11, 1))
    session.expire_all()
    replayed = session.get(OutboxEvent, waiting.id)
    assert replayed.status == "failed"
    assert replayed.last_error == ERASED_UNSENT
    assert not {"customer_name", "phone"} & replayed.payload.keys()
    # A sent copy keeps its state, and a second replay changes nothing.
    sent = session.get(OutboxEvent, events[2].id)
    assert (sent.status, sent.last_error) == ("sent", None)
    changed = replay_ledger(session, tenant_id, ledger, date(2026, 11, 1))
    assert changed["outbox thinned"] == 0


def test_a_row_stripped_after_the_dump_is_still_named_in_the_ledger(session, tenant_id):
    """Codex on #1088: the deletion job strips a row between the dump and the
    erasure. The erasure must still name it, or the replay leaves the dump's
    copy, an allergy note say, in place."""
    call, _, _, _, _, callback, events, _ = _everything(session, tenant_id)
    recorded = _recording(session, tenant_id, call)
    request = _request(session, tenant_id)
    session.commit()
    dump = session.begin_nested()
    session.execute(update(OrderItem).values(note=None))
    session.execute(update(Callback).values(phone="", summary=""))
    session.execute(update(Call).values(caller_id=None))
    session.execute(update(Recording).values(withdrawn_at=PAST))
    session.execute(
        update(OutboxEvent)
        .where(OutboxEvent.id == events[0].id)
        .values(payload=thin_payload())
    )
    ledger = erase(session, request, verify(session, tenant_id, MUELLER, ZONE, NOW))
    erased = _stores(session)
    dump.rollback()

    named = {(entry.table, entry.row_id) for entry in ledger}
    assert {("calls", call.id), ("callbacks", callback.id)} <= named
    assert ("recordings", recorded.id) in named
    assert ("outbox", events[0].id) in named
    assert any(table == "order_items" for table, _ in named)
    replay_ledger(session, tenant_id, ledger, date(2026, 11, 1))
    restored = _stores(session)
    # The withdrawal time is the job's, not the erasure's: only that may differ.
    for store in ("recordings",):
        restored.pop(store)
        erased.pop(store)
    assert restored == erased
    session.expire_all()
    assert session.get(Recording, recorded.id).withdrawn_at is not None


def test_the_erasure_writes_the_audit_log_with_counts_only(session, tenant_id):
    _everything(session, tenant_id)
    _erase(session, tenant_id)
    entry = session.scalar(
        select(AuditLog).where(AuditLog.action == "data_subject.erased")
    )
    assert entry.entity == "data_subject_request"
    assert entry.payload == {
        "addresses": 1,
        "calls": 1,
        "callbacks": 1,
        "customers": 1,
        "order_items": 1,
        "orders": 1,
        "outbox": 3,
        "reservations": 1,
    }


def test_a_second_run_finds_nobody_and_changes_nothing(session, tenant_id):
    _everything(session, tenant_id)
    _erase(session, tenant_id)
    with pytest.raises(NotFound):
        _erase(session, tenant_id)


def test_erasure_wants_an_erasure_request_that_is_still_open(session, tenant_id):
    _order(session, tenant_id)
    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    with pytest.raises(Conflict):
        erase(session, _request(session, tenant_id, kind="access"), person)
    answered = _request(session, tenant_id)
    answer_request(session, answered, "done", NOW, ZONE)
    with pytest.raises(Conflict):
        erase(session, answered, person)


# Objection


def test_an_objection_switches_recognition_off_for_the_persons_number(
    session, tenant_id
):
    customer = _customer(session, tenant_id)
    call = _call(session, tenant_id)
    _order(session, tenant_id, call=call)
    request = _request(session, tenant_id, kind="objection")
    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    assert find_customer(session, tenant_id, PHONE).found

    ledger = record_objection(session, request, person)
    assert not find_customer(session, tenant_id, PHONE).found
    assert _fresh(session, call).caller_id is None
    assert [(entry.table, entry.action) for entry in ledger] == [
        ("customers", "objected"),
        ("orders", "objected"),
        ("calls", "cleared"),
    ]
    # The customer stays: an objection is no erasure.
    assert _fresh(session, customer).name == "Müller"


def test_a_second_objection_on_the_number_changes_nothing(session, tenant_id):
    _order(session, tenant_id)
    session.add(RecognitionObjection(tenant_id=tenant_id, phone=PHONE))
    session.flush()
    request = _request(session, tenant_id, kind="objection")
    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    record_objection(session, request, person)
    rows = session.scalars(select(RecognitionObjection)).all()
    assert [row.phone for row in rows] == [PHONE]


def test_an_objection_stays_in_the_tenant(session, tenant_id):
    other = _tenant(session, "Zwei")
    _customer(session, other)
    _order(session, tenant_id)
    request = _request(session, tenant_id, kind="objection")
    record_objection(session, request, verify(session, tenant_id, MUELLER, ZONE, NOW))
    assert find_customer(session, other, PHONE).found
    assert not find_customer(session, tenant_id, PHONE).found


def test_an_objection_wants_an_objection_request(session, tenant_id):
    _order(session, tenant_id)
    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    with pytest.raises(Conflict):
        record_objection(session, _request(session, tenant_id), person)


# The tab "Daten" (#571, plan number 10): what the page's writes and its look add

OWNER = "gui:owner"


def _once(session, tenant_id, seen=None, **overrides) -> DataSubjectRequest:
    fields = {
        "kind": "access",
        "channel": "phone",
        "note": "Frau Müller, Bestellung vom 12.10.",
        "received_on": None,
        "now": NOW,
        "actor": OWNER,
    } | overrides
    if seen is None:
        seen = log_token(session, tenant_id)
    return log_request_once(session, tenant_id, seen, **fields)


def test_a_request_from_the_page_is_logged_once_per_form(session, tenant_id):
    seen = log_token(session, tenant_id)
    first = _once(session, tenant_id, seen)
    assert (first.reference, first.received_at, first.deadline) == (
        "dsr_2026_001",
        NOW,
        date(2026, 12, 2),
    )
    with pytest.raises(Conflict) as refused:
        _once(session, tenant_id, seen)
    assert "gerade geändert" in str(refused.value.say)
    assert _once(session, tenant_id).reference == "dsr_2026_002"
    actors = session.scalars(
        select(AuditLog.actor).where(AuditLog.action == "data_subject.request_logged")
    ).all()
    assert actors == [OWNER, OWNER]


def test_a_request_received_last_year_changes_the_token_too(session, tenant_id):
    """Its reference counts in the old year, the next one of this year stays."""
    seen = log_token(session, tenant_id)
    old = _once(session, tenant_id, seen, received_on=date(2025, 12, 30))
    assert old.reference == "dsr_2025_001"
    with pytest.raises(Conflict):
        _once(session, tenant_id, seen, received_on=date(2025, 12, 30))
    assert session.scalar(select(func.count()).select_from(DataSubjectRequest)) == 1


def test_from_the_page_the_deadline_moves_only_inside_the_first_month(
    session, tenant_id
):
    request = _request(session, tenant_id, kind="access")
    last_day = datetime(2026, 12, 2, 20, 0, tzinfo=UTC)
    too_late = last_day + timedelta(days=1)
    assert can_extend(request, ZONE, last_day) and not can_extend(
        request, ZONE, too_late
    )
    with pytest.raises(Conflict):
        extend_deadline(session, request, ZONE, OWNER, too_late)
    assert request.deadline == date(2026, 12, 2)
    # The server command enters late what the guest was told in time.
    extend_deadline(session, request, ZONE)
    assert request.deadline == date(2027, 2, 2)


@pytest.mark.parametrize("seen", ["", "1", "dsr_2026_001", "0-0.0", "x" * 5000])
def test_a_token_that_is_not_the_logs_writes_nothing(session, tenant_id, seen):
    with pytest.raises(Conflict):
        _once(session, tenant_id, seen)
    assert session.scalar(select(func.count()).select_from(DataSubjectRequest)) == 0


def test_a_day_of_receipt_is_the_restaurants_and_never_ahead(session, tenant_id):
    # 23:30 UTC is the next day in Berlin: that day is today there, not ahead.
    late = datetime(2026, 11, 2, 23, 30, tzinfo=UTC)
    today = _once(session, tenant_id, received_on=date(2026, 11, 3), now=late)
    assert today.received_at == late and today.deadline == date(2026, 12, 3)
    with pytest.raises(InvalidInput) as refused:
        _once(session, tenant_id, received_on=date(2026, 11, 4), now=late)
    assert "Zukunft" in str(refused.value.say)
    past = _once(session, tenant_id, received_on=date(2026, 10, 30), now=late)
    # Local midnight of that day, so the deadline counts from it.
    assert past.received_at == datetime(2026, 10, 29, 23, 0, tzinfo=UTC)
    assert past.deadline == date(2026, 11, 30)


@pytest.mark.parametrize("field", ["kind", "channel"])
def test_a_kind_or_a_channel_nobody_offered_is_refused(session, tenant_id, field):
    with pytest.raises(InvalidInput):
        _once(session, tenant_id, **{field: "fax"})
    assert session.scalar(select(func.count()).select_from(DataSubjectRequest)) == 0


def test_a_note_is_a_few_lines(session, tenant_id):
    assert _request(session, tenant_id, note="  Frau Müller \n").verification_note == (
        "Frau Müller"
    )
    assert _request(session, tenant_id, note="   ").verification_note is None
    assert _request(session, tenant_id, note="x" * NOTE_MAX).verification_note
    with pytest.raises(InvalidInput) as refused:
        _request(session, tenant_id, note="x" * (NOTE_MAX + 1))
    assert "zu lang" in str(refused.value.say)


def test_the_owner_is_the_actor_of_an_extension_and_an_answer(session, tenant_id):
    request = _request(session, tenant_id, kind="access")
    assert can_extend(request, ZONE)
    extend_deadline(session, request, ZONE, OWNER)
    assert not can_extend(request, ZONE)
    answer_request(session, request, "done", NOW, ZONE, OWNER, needs_run=True)
    assert not can_extend(request, ZONE)
    actors = session.scalars(
        select(AuditLog.actor)
        .where(AuditLog.entity_id == request.id)
        .order_by(AuditLog.id)
    ).all()
    assert actors == ["job:data_requests", OWNER, OWNER]


def test_an_outcome_the_table_does_not_know_is_refused_before_the_table(
    session, tenant_id
):
    request = _request(session, tenant_id)
    with pytest.raises(InvalidInput):
        answer_request(session, request, "erased", NOW, ZONE)
    assert request.answered_at is None


@pytest.mark.parametrize("kind", ["erasure", "objection"])
def test_from_the_page_done_needs_the_run_on_the_server(session, tenant_id, kind):
    _order(session, tenant_id)
    request = _request(session, tenant_id, kind=kind)
    assert not has_run(session, request)
    with pytest.raises(Conflict) as refused:
        answer_request(session, request, "done", NOW, ZONE, OWNER, needs_run=True)
    assert "noch nichts gelaufen" in str(refused.value.say)
    assert request.answered_at is None

    person = verify(session, tenant_id, MUELLER, ZONE, NOW)
    (erase if kind == "erasure" else record_objection)(session, request, person)
    request = get_request(session, tenant_id, request.reference, lock=True)
    assert has_run(session, request)
    answer_request(session, request, "done", NOW, ZONE, OWNER, needs_run=True)
    assert request.outcome == "done"


def test_the_run_of_another_request_is_not_this_ones(session, tenant_id):
    _order(session, tenant_id)
    ran = _request(session, tenant_id)
    waiting = _request(session, tenant_id)
    erase(session, ran, verify(session, tenant_id, MUELLER, ZONE, NOW))
    assert has_run(session, ran) and not has_run(session, waiting)


def test_the_job_answers_an_erasure_as_before(session, tenant_id):
    """The server command decides for itself: nothing left to erase is done."""
    request = _request(session, tenant_id)
    answer_request(session, request, "done", NOW, ZONE)
    assert request.outcome == "done"


def test_a_look_is_audited_before_a_row_is_read(session, tenant_id):
    order = _order(session, tenant_id)
    request = _request(session, tenant_id, kind="access")
    session.commit()

    copy = look(session, request, MUELLER, ZONE, NOW, actor=OWNER)

    assert [row["id"] for row in copy["copy"]["orders"]] == [order.id]
    # A look that verifies nobody is a look all the same, and it is kept.
    with pytest.raises(NotFound) as refused:
        look(session, request, replace(MUELLER, name="Schmidt"), ZONE, NOW, actor=OWNER)
    assert "Nicht bestätigt" in str(refused.value.say)
    session.rollback()
    looks = session.scalars(
        select(AuditLog).where(AuditLog.action == "data_subject.rows_read")
    ).all()
    assert [(entry.actor, entry.entity_id, entry.payload) for entry in looks] == [
        (OWNER, request.id, {}),
        (OWNER, request.id, {}),
    ]


def test_nobody_is_looked_at_for_an_answered_request(session, tenant_id):
    _order(session, tenant_id)
    request = _request(session, tenant_id, kind="access")
    answer_request(session, request, "done", NOW, ZONE)
    with pytest.raises(Conflict):
        look(session, request, MUELLER, ZONE, NOW, actor=OWNER)
    assert (
        session.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.action == "data_subject.rows_read")
        )
        == 0
    )


def test_the_newest_answers_come_first_and_stay_in_their_tenant(session, tenant_id):
    first = _request(session, tenant_id, kind="access")
    second = _request(session, tenant_id, kind="access")
    _request(session, tenant_id, kind="access")
    other = _request(session, _tenant(session, "Zwei"), kind="access")
    answer_request(session, first, "done", NOW, ZONE)
    answer_request(session, second, "refused", NOW + timedelta(hours=1), ZONE)
    answer_request(session, other, "done", NOW, ZONE)
    answered = answered_requests(session, tenant_id)
    assert [row.reference for row in answered] == ["dsr_2026_002", "dsr_2026_001"]
    assert len(answered_requests(session, tenant_id, limit=1)) == 1


def test_every_refusal_of_the_check_has_a_sentence_for_the_owner(session, tenant_id):
    _order(session, tenant_id)
    _order(session, tenant_id, phone=OTHER_PHONE)
    for details, error in (
        (Details(name="Müller"), InvalidInput),
        (replace(MUELLER, name="Schmidt"), NotFound),
        (MUELLER, Ambiguous),
    ):
        with pytest.raises(error) as refused:
            verify(session, tenant_id, details, ZONE, NOW)
        assert refused.value.say, details
    with pytest.raises(InvalidInput) as refused:
        verify(
            session,
            tenant_id,
            replace(MUELLER, phones=(PHONE,)),
            ZONE,
            NOW,
            claimed=[uuid.uuid4()],
        )
    assert "angekreuzte" in str(refused.value.say)


@pytest.mark.parametrize("note", [None, "", "   \n "])
def test_a_request_from_the_page_needs_the_guests_details(session, tenant_id, note):
    """Without them nobody can find the guest's rows: no request is logged and
    no deadline runs (#829-11, Maxi 2026-11-17)."""
    with pytest.raises(FieldErrors) as refused:
        _once(session, tenant_id, note=note)
    assert refused.value.faults == {"note": SAY_NO_DETAILS}
    assert session.scalar(select(func.count()).select_from(DataSubjectRequest)) == 0


def test_details_missing_and_a_day_ahead_are_named_together(session, tenant_id):
    with pytest.raises(FieldErrors) as refused:
        _once(session, tenant_id, note="", received_on=date(2026, 12, 24))
    assert set(refused.value.faults) == {"note", "received"}


# --- note_order under an objection recorded at the yes (#1284) ---------------


def _counted(session, tenant_id, phone=PHONE):
    row = Customer(
        tenant_id=tenant_id,
        phone=phone,
        name="Mueller",
        created_at=PAST,
        last_contact_at=PAST,
        last_order_at=PAST,
        order_count=1,
    )
    session.add(row)
    session.flush()
    order = _order(session, tenant_id, phone=phone, status="confirmed", customer=row)
    return row, order


def test_an_objection_recorded_after_the_read_leaves_the_order_uncounted(
    session, tenant_id, monkeypatch
):
    """The read said no objection; the team recorded one before the UPDATE ran."""
    row, order = _counted(session, tenant_id)
    monkeypatch.setattr(contact, "objected", lambda *_: False)
    session.add(RecognitionObjection(tenant_id=tenant_id, phone=PHONE))
    session.flush()

    note_order(session, order, NOW)
    session.refresh(row)

    assert (row.order_count, row.last_order_at, row.last_contact_at) == (1, PAST, PAST)


def test_an_order_without_an_objection_is_counted(session, tenant_id):
    row, order = _counted(session, tenant_id)

    note_order(session, order, NOW)
    session.refresh(row)

    assert (row.order_count, row.last_order_at, row.last_contact_at) == (2, NOW, NOW)


def test_an_objection_of_another_tenant_or_number_does_not_block_the_count(
    session, tenant_id
):
    row, order = _counted(session, tenant_id)
    session.add(RecognitionObjection(tenant_id=_tenant(session, "Zwei"), phone=PHONE))
    session.add(RecognitionObjection(tenant_id=tenant_id, phone=OTHER_PHONE))
    session.flush()

    note_order(session, order, NOW)
    session.refresh(row)

    assert row.order_count == 2
