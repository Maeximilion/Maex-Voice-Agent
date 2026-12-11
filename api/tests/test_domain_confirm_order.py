"""confirm fuer Bestellungen: Abholcode, Uebergabe je Modus, Idempotenz (docs/04 §confirm)."""

import threading
import uuid
from datetime import datetime, time, timedelta
from functools import partial

import pytest
from sqlalchemy import create_engine, delete, func, select, update
from sqlalchemy.orm import Session

from api.agent.guards import false_booking
from api.agent.state import ConversationState
from api.core.errors import Conflict, DishGone, NotFound
from api.domain.confirm import confirm
from api.domain.menu.search import SAY_SOLD_OUT
from api.domain.menu.sold_out import set_sold_out
from api.domain.ordering import draft_order
from api.domain.ordering.confirm import (
    ASK_OTHER_DISH,
    ASK_OTHER_OPTION,
    ASK_WITHOUT,
    SAY_NOT_PLACED,
    SAY_OFF_MENU,
    SAY_OPTION_GONE,
)
from api.domain.ordering.validation import SAY_OPTION_MISSING, SAY_OPTION_TWICE
from api.events.types import ORDER_CONFIRMED
from api.models import (
    AuditLog,
    CallModeWindow,
    ItemOption,
    MenuItem,
    Order,
    OutboxEvent,
    ServiceConfig,
)
from api.schemas.confirm import Confirmation, ConfirmRequest
from api.tests.test_domain_draft_order import (
    BERLIN,
    DIENSTAG,
    NOW,
    _call,
    _tenant,
    ente,
    item,
    request,
)


@pytest.fixture
def session(migrated_db_url):
    engine = create_engine(migrated_db_url)
    with Session(engine) as s:
        yield s
    engine.dispose()


@pytest.fixture
def tenant_id(session) -> uuid.UUID:
    tid = _tenant(session, "Testbetrieb")
    _mode(session, tid, "primary")
    return tid


@pytest.fixture
def call_id(session, tenant_id) -> uuid.UUID:
    return _call(session, tenant_id)


def _mode(session, tenant_id, mode: str) -> None:
    session.execute(
        update(ServiceConfig)
        .where(ServiceConfig.tenant_id == tenant_id)
        .values(call_mode=mode)
    )
    session.commit()


def _draft(session, tenant_id, call_id, now=NOW, note=None) -> uuid.UUID:
    items = [
        {"menu_item_id": item(session, tenant_id, "23"), "quantity": 2, "note": note}
    ]
    return draft_order(
        session, request(session, tenant_id, call_id, items), now=now
    ).order_id


def _confirm(session, tenant_id, call_id, order_id, key=None, now=None):
    req = ConfirmRequest(
        call_id=call_id,
        tenant_id=tenant_id,
        entity="order",
        entity_id=order_id,
        idempotency_key=key or uuid.uuid4().hex,
    )
    # The yes at the draft's clock unless a test names its own: the yes reads
    # the hours (#1186), which the wall clock of a test run may fall outside.
    return confirm(session, req, now or NOW)


def _events(session) -> list[OutboxEvent]:
    return list(
        session.scalars(
            select(OutboxEvent).where(OutboxEvent.event_type == ORDER_CONFIRMED)
        )
    )


# --- Normalfall --------------------------------------------------------------------


def test_bestaetigt_mit_abholcode_audit_und_ereignis(session, tenant_id, call_id):
    order_id = _draft(session, tenant_id, call_id, note="ohne Zwiebeln")
    result = _confirm(session, tenant_id, call_id, order_id)

    assert result.status == "confirmed"
    assert result.handover == "queued"
    assert result.pickup_code == "A1"

    order = session.get(Order, order_id)
    session.refresh(order)
    assert order.status == "confirmed"
    assert order.pickup_code == "A1"
    assert order.handover_state == "pending"

    audit = session.scalar(
        select(AuditLog).where(
            AuditLog.entity_id == order_id, AuditLog.action == "order.confirmed"
        )
    )
    assert audit is not None and audit.payload["pickup_code"] == "A1"

    [event] = _events(session)
    # Vollstaendig, damit die Kueche ohne zweite Abfrage druckt.
    assert event.payload["order_id"] == str(order_id)
    assert event.payload["pickup_code"] == "A1"
    assert event.payload["total_cents"] == 1380
    assert event.payload["items"] == [
        {
            "number": "23",
            "name": "Frühlingsrollen",
            "quantity": 2,
            "unit_price_cents": 690,
            "options": [],
            "note": "ohne Zwiebeln",
        }
    ]
    # No note of the whole order was given.
    assert event.payload["note"] is None


def test_ticket_carries_the_note_of_the_whole_order(session, tenant_id, call_id):
    """D24: the note of the whole order reaches the slip with the dishes."""
    items = [{"menu_item_id": item(session, tenant_id, "23"), "quantity": 1}]
    note = "WICHTIG: Keine Sesam. Grund: Allergie"
    order_id = draft_order(
        session, request(session, tenant_id, call_id, items, note=note), now=NOW
    ).order_id
    _confirm(session, tenant_id, call_id, order_id)

    [event] = _events(session)
    assert event.payload["note"] == note


def test_abholcodes_zaehlen_je_betriebstag_hoch(session, tenant_id, call_id):
    codes = [
        _confirm(
            session, tenant_id, call_id, _draft(session, tenant_id, call_id)
        ).pickup_code
        for _ in range(3)
    ]
    assert codes == ["A1", "A2", "A3"]


def test_neuer_betriebstag_beginnt_wieder_bei_eins(session, tenant_id, call_id):
    _confirm(session, tenant_id, call_id, _draft(session, tenant_id, call_id))
    mittwoch = datetime.combine(
        DIENSTAG + timedelta(days=1), time(18, 0), tzinfo=BERLIN
    )
    order_id = _draft(session, tenant_id, call_id, now=mittwoch)
    assert _confirm(session, tenant_id, call_id, order_id).pickup_code == "A1"


def test_betriebstag_nach_mitternacht_zaehlt_zum_vortag(session, tenant_id, call_id):
    """Der Betriebstag beginnt um 05:00 (core/time): 00:30 gehoert zum Abend davor."""
    _confirm(session, tenant_id, call_id, _draft(session, tenant_id, call_id))
    # Abholung bis 22:00, deshalb direkt in die Tabelle statt ueber draft_order.
    spaet = datetime.combine(DIENSTAG + timedelta(days=1), time(0, 30), tzinfo=BERLIN)
    order_id = _draft(session, tenant_id, call_id)
    session.execute(update(Order).where(Order.id == order_id).values(created_at=spaet))
    session.commit()
    assert _confirm(session, tenant_id, call_id, order_id).pickup_code == "A2"


# --- Modus -------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["overflow", "shadow", "paused"])
def test_ohne_primaerbetrieb_wartet_die_bestellung_auf_freigabe(
    session, tenant_id, call_id, mode
):
    """docs/02: jede KI-Bestellung ausserhalb von primary braucht die Freigabe
    in der GUI. Bis dahin geht nichts an die Kueche."""
    _mode(session, tenant_id, mode)
    order_id = _draft(session, tenant_id, call_id)
    result = _confirm(session, tenant_id, call_id, order_id)

    assert result.status == "confirmed"
    assert result.handover == "awaiting_approval"
    assert result.pickup_code == "A1"
    order = session.get(Order, order_id)
    session.refresh(order)
    assert order.handover_state is None
    assert _events(session) == []


def _overflow_approval(session, tenant_id, needed: bool) -> None:
    session.execute(
        update(ServiceConfig)
        .where(ServiceConfig.tenant_id == tenant_id)
        .values(overflow_needs_approval=needed)
    )
    session.commit()


def test_without_approval_in_overflow_the_order_goes_to_the_kitchen(
    session, tenant_id, call_id
):
    """After G5 the restaurant can switch the approval step of overflow off
    (T-8.2, docs/00 G5): the order goes to the kitchen as in primary."""
    _mode(session, tenant_id, "overflow")
    _overflow_approval(session, tenant_id, needed=False)
    order_id = _draft(session, tenant_id, call_id)

    result = _confirm(session, tenant_id, call_id, order_id)

    assert result.handover == "queued"
    assert len(_events(session)) == 1
    [entry] = session.scalars(
        select(AuditLog.payload).where(AuditLog.action == "order.confirmed")
    ).all()
    assert entry["call_mode"] == "overflow"
    assert entry["waits_for"] is None


def test_without_approval_in_overflow_the_amount_still_holds_the_order(
    session, tenant_id, call_id
):
    """The switch is about the mode only: an order above the restaurant's limit
    waits for "Passt" in every mode (#252)."""
    _mode(session, tenant_id, "overflow")
    _overflow_approval(session, tenant_id, needed=False)
    session.execute(
        update(ServiceConfig)
        .where(ServiceConfig.tenant_id == tenant_id)
        .values(order_approval_above_cents=0)
    )
    session.commit()
    order_id = _draft(session, tenant_id, call_id)

    result = _confirm(session, tenant_id, call_id, order_id)

    assert result.handover == "awaiting_approval"
    assert _events(session) == []
    [entry] = session.scalars(
        select(AuditLog.payload).where(AuditLog.action == "order.confirmed")
    ).all()
    assert entry["waits_for"] == "amount"


@pytest.mark.parametrize("mode", ["shadow", "paused"])
def test_the_overflow_switch_leaves_the_other_modes_waiting(
    session, tenant_id, call_id, mode
):
    _mode(session, tenant_id, mode)
    _overflow_approval(session, tenant_id, needed=False)
    order_id = _draft(session, tenant_id, call_id)

    result = _confirm(session, tenant_id, call_id, order_id)

    assert result.handover == "awaiting_approval"
    assert _events(session) == []


def test_without_approval_an_overflow_window_sends_the_order(
    session, tenant_id, call_id
):
    """The mode that holds decides, a window of `call_mode_windows` included."""
    _all_day_window(session, tenant_id, "overflow")
    _overflow_approval(session, tenant_id, needed=False)
    order_id = _draft(session, tenant_id, call_id)

    assert _confirm(session, tenant_id, call_id, order_id).handover == "queued"


def _all_day_window(session, tenant_id, mode: str) -> None:
    """A window of `mode` that holds whenever the test runs."""
    for weekday in range(7):
        session.add(
            CallModeWindow(
                tenant_id=tenant_id,
                weekday=weekday,
                starts_at=time(0),
                ends_at=time.max,
                call_mode=mode,
            )
        )
    session.commit()


def test_an_overflow_window_holds_the_order_for_approval(session, tenant_id, call_id):
    """The restaurant runs primary, but a window says overflow right now: the
    order waits for "Passt" as in overflow (T-8.1, docs/02 §4)."""
    _all_day_window(session, tenant_id, "overflow")
    order_id = _draft(session, tenant_id, call_id)

    result = _confirm(session, tenant_id, call_id, order_id)

    assert result.handover == "awaiting_approval"
    assert _events(session) == []
    [entry] = session.scalars(
        select(AuditLog.payload).where(AuditLog.action == "order.confirmed")
    ).all()
    assert entry["call_mode"] == "overflow"


def test_a_primary_window_sends_the_order_to_the_kitchen(session, tenant_id, call_id):
    _mode(session, tenant_id, "overflow")
    _all_day_window(session, tenant_id, "primary")
    order_id = _draft(session, tenant_id, call_id)

    result = _confirm(session, tenant_id, call_id, order_id)

    assert result.handover == "queued"
    assert len(_events(session)) == 1


def test_the_window_is_read_at_the_time_confirm_is_given(session, tenant_id, call_id):
    """An eval, a sim or a drill pinned to a primary window: the order goes to
    the kitchen as the routing of the same call decided, whatever the server's
    clock says (PR #433 review)."""
    _mode(session, tenant_id, "overflow")
    # Three days from the real date, so the server's clock never falls in it.
    at = datetime.now(BERLIN).replace(hour=12, minute=0) + timedelta(days=3)
    if at.weekday() == 0:
        # The seed's rest day: the yes reads the hours (#1186).
        at += timedelta(days=1)
    session.add(
        CallModeWindow(
            tenant_id=tenant_id,
            weekday=at.weekday(),
            starts_at=time(0),
            ends_at=time.max,
            call_mode="primary",
        )
    )
    session.commit()
    order_id = _draft(session, tenant_id, call_id)

    result = _confirm(session, tenant_id, call_id, order_id, now=at)

    assert result.handover == "queued"


# --- Idempotenz --------------------------------------------------------------------


def test_zweiter_aufruf_liefert_dasselbe_ohne_zweites_ereignis(
    session, tenant_id, call_id
):
    order_id = _draft(session, tenant_id, call_id)
    first = _confirm(session, tenant_id, call_id, order_id)
    # Anderer Schluessel: der Zustand traegt die Idempotenz, nicht der Schluessel.
    again = _confirm(session, tenant_id, call_id, order_id)

    assert again == first
    assert len(_events(session)) == 1
    audits = session.scalar(
        select(func.count())
        .select_from(AuditLog)
        .where(AuditLog.entity_id == order_id, AuditLog.action == "order.confirmed")
    )
    assert audits == 1


def test_modus_wechsel_danach_aendert_die_antwort_nicht(session, tenant_id, call_id):
    order_id = _draft(session, tenant_id, call_id)
    first = _confirm(session, tenant_id, call_id, order_id)
    _mode(session, tenant_id, "overflow")
    assert _confirm(session, tenant_id, call_id, order_id) == first


# --- Grenzfaelle -------------------------------------------------------------------


def test_stornierte_bestellung_ist_conflict(session, tenant_id, call_id):
    order_id = _draft(session, tenant_id, call_id)
    session.execute(
        update(Order).where(Order.id == order_id).values(status="cancelled")
    )
    session.commit()
    with pytest.raises(Conflict) as err:
        _confirm(session, tenant_id, call_id, order_id)
    assert err.value.say is not None
    assert "storniert" in err.value.say


def _two_dish_draft(session, tenant_id, call_id) -> uuid.UUID:
    items = [
        {"menu_item_id": item(session, tenant_id, "23"), "quantity": 1},
        {"menu_item_id": item(session, tenant_id, "13"), "quantity": 1},
    ]
    return draft_order(
        session, request(session, tenant_id, call_id, items), now=NOW
    ).order_id


def _dish(session, tenant_id, number: str, **values) -> None:
    session.execute(
        update(MenuItem)
        .where(MenuItem.tenant_id == tenant_id, MenuItem.number == number)
        .values(**values)
    )
    session.commit()


def _gone_say(sentence: str, name: str, ask: str = ASK_WITHOUT) -> str:
    return f"{sentence.format(name=name)} {SAY_NOT_PLACED} {ask.format(name=name)}"


def _refused_untouched(session, order_id) -> None:
    """Nothing left the draft: no code, no audit row, no ticket (CLAUDE.md §2 rule 3)."""
    order = session.get(Order, order_id)
    session.refresh(order)
    assert order.status == "draft"
    assert order.pickup_code is None
    assert order.handover_state is None
    assert _events(session) == []
    assert (
        session.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.entity_id == order_id, AuditLog.action == "order.confirmed")
        )
        == 0
    )


def test_a_dish_sold_out_after_the_read_back_refuses_the_yes(
    session, tenant_id, call_id
):
    """#1126: the team taps "Gericht aus" between the read-back and the guest's
    yes. The order would reach the kitchen with a dish that is out."""
    order_id = _two_dish_draft(session, tenant_id, call_id)
    _dish(session, tenant_id, "13", sold_out_until=NOW + timedelta(hours=3))

    with pytest.raises(DishGone) as err:
        _confirm(session, tenant_id, call_id, order_id, now=NOW)

    # The guest hears which dish is gone, that nothing is ordered yet, and a
    # question on: the order without it, or something else.
    assert err.value.say == _gone_say(SAY_SOLD_OUT, "Pho Bo")
    # And names the dish, so the conversation core drops it (#1184).
    assert err.value.menu_item_id == item(session, tenant_id, "13")
    _refused_untouched(session, order_id)


def test_the_tablets_tap_in_the_middle_of_a_call_holds_at_the_yes(
    migrated_db_url, session, tenant_id, call_id
):
    """The real switch on another tablet, while the call's session has the
    dish loaded: the yes reads the row again, not the call's copy."""
    order_id = _two_dish_draft(session, tenant_id, call_id)
    dish = session.get(MenuItem, item(session, tenant_id, "13"))
    assert dish.sold_out_until is None
    engine = create_engine(migrated_db_url)
    with Session(engine) as tablet:
        set_sold_out(tablet, tenant_id, dish.id, True, "Europe/Berlin", now=NOW)
    engine.dispose()

    with pytest.raises(Conflict) as err:
        _confirm(session, tenant_id, call_id, order_id, now=NOW)

    session.rollback()
    assert err.value.say == _gone_say(SAY_SOLD_OUT, "Pho Bo")
    _refused_untouched(session, order_id)


def test_a_dish_deactivated_after_the_read_back_refuses_the_yes(
    session, tenant_id, call_id
):
    """Taken off the menu is gone for good, the same as sold out for the guest."""
    order_id = _two_dish_draft(session, tenant_id, call_id)
    _dish(session, tenant_id, "23", active=False)

    with pytest.raises(DishGone) as err:
        _confirm(session, tenant_id, call_id, order_id, now=NOW)

    # Not "today": the dish is gone for good.
    assert err.value.say == _gone_say(SAY_OFF_MENU, "Frühlingsrollen")
    assert err.value.menu_item_id == item(session, tenant_id, "23")
    _refused_untouched(session, order_id)


@pytest.mark.parametrize("sentence", [SAY_SOLD_OUT, SAY_OFF_MENU])
@pytest.mark.parametrize("ask", [ASK_WITHOUT, ASK_OTHER_DISH])
def test_the_model_may_speak_every_gone_dish_sentence(
    call_id, tenant_id, sentence, ask
):
    """The model speaks the tool's `say`: none of the core's booking words, or
    the guard refuses it and the guest hears nothing about the dish."""
    state = ConversationState(call_id=call_id, tenant_id=tenant_id)
    assert false_booking(state, _gone_say(sentence, "Pho Bo", ask)) is None


def test_the_only_dish_gone_asks_for_something_else(session, tenant_id, call_id):
    """An order of one dish has no "without it" to offer."""
    order_id = _draft(session, tenant_id, call_id)
    _dish(session, tenant_id, "23", sold_out_until=NOW + timedelta(hours=3))

    with pytest.raises(Conflict) as err:
        _confirm(session, tenant_id, call_id, order_id, now=NOW)

    assert err.value.say == _gone_say(SAY_SOLD_OUT, "Frühlingsrollen", ASK_OTHER_DISH)
    _refused_untouched(session, order_id)


def test_one_dish_on_two_lines_gone_asks_for_something_else(
    session, tenant_id, call_id
):
    """The same dish twice with other notes is still one dish: nothing is
    left "without it"."""
    dish = item(session, tenant_id, "23")
    items = [
        {"menu_item_id": dish, "quantity": 1, "note": "scharf"},
        {"menu_item_id": dish, "quantity": 1, "note": "mild"},
    ]
    order_id = draft_order(
        session, request(session, tenant_id, call_id, items), now=NOW
    ).order_id
    _dish(session, tenant_id, "23", sold_out_until=NOW + timedelta(hours=3))

    with pytest.raises(Conflict) as err:
        _confirm(session, tenant_id, call_id, order_id, now=NOW)

    assert err.value.say == _gone_say(SAY_SOLD_OUT, "Frühlingsrollen", ASK_OTHER_DISH)


def test_a_gone_dish_is_named_as_it_was_read_back(session, tenant_id, call_id):
    """A menu import renamed the dish since the read-back: the guest hears the
    name read to them, the one the draft's snapshot holds."""
    order_id = _two_dish_draft(session, tenant_id, call_id)
    _dish(session, tenant_id, "13", name="Pho Bo Spezial", active=False)

    with pytest.raises(Conflict) as err:
        _confirm(session, tenant_id, call_id, order_id, now=NOW)

    assert err.value.say == _gone_say(SAY_OFF_MENU, "Pho Bo")


def test_a_dish_back_on_by_the_yes_confirms(session, tenant_id, call_id):
    """`sold_out_until` already passed at the yes: the dish is available again."""
    order_id = _two_dish_draft(session, tenant_id, call_id)
    _dish(session, tenant_id, "13", sold_out_until=NOW - timedelta(minutes=1))

    assert _confirm(session, tenant_id, call_id, order_id, now=NOW).status == (
        "confirmed"
    )


def test_a_confirmed_order_replays_after_its_dish_went_out(session, tenant_id, call_id):
    """The state carries idempotency: a dish sold out after the yes changes no
    answer and sends no second ticket."""
    order_id = _two_dish_draft(session, tenant_id, call_id)
    first = _confirm(session, tenant_id, call_id, order_id, now=NOW)
    _dish(session, tenant_id, "13", sold_out_until=NOW + timedelta(hours=3))

    assert _confirm(session, tenant_id, call_id, order_id, now=NOW) == first
    assert len(_events(session)) == 1


# --- Options at the yes (#1186) --------------------------------------------------


def _duck_draft(session, tenant_id, call_id) -> uuid.UUID:
    """Spring rolls, then the duck with chicken and peanut sauce."""
    items = [
        {"menu_item_id": item(session, tenant_id, "23"), "quantity": 1},
        ente(session, tenant_id, ("Fleisch", "Huhn"), ("Sauce", "Erdnuss")),
    ]
    return draft_order(
        session, request(session, tenant_id, call_id, items), now=NOW
    ).order_id


def _option(session, tenant_id, option: str, **values) -> None:
    """The team's menu import changes an option of the duck (47)."""
    rows = select(ItemOption.id).where(
        ItemOption.menu_item_id == item(session, tenant_id, "47"),
        ItemOption.option_name == option,
    )
    if values:
        session.execute(
            update(ItemOption).where(ItemOption.id.in_(rows)).values(**values)
        )
    else:
        session.execute(delete(ItemOption).where(ItemOption.id.in_(rows)))
    session.commit()


def _option_say(option: str) -> str:
    gone = SAY_OPTION_GONE.format(option=option, name="Ente knusprig")
    return f"{gone} {SAY_NOT_PLACED} {ASK_OTHER_OPTION.format(name='Ente knusprig')}"


@pytest.mark.parametrize(
    ("option", "change"),
    [("Erdnuss", {}), ("Huhn", {"option_name": "Hähnchen"})],
    ids=["dropped", "renamed"],
)
def test_an_option_gone_after_the_read_back_refuses_the_yes(
    session, tenant_id, call_id, option, change
):
    """#1186: a menu import drops or renames a chosen option between the
    read-back and the yes. The ticket would name an option the menu no longer
    has."""
    order_id = _duck_draft(session, tenant_id, call_id)
    _option(session, tenant_id, option, **change)

    with pytest.raises(Conflict) as err:
        _confirm(session, tenant_id, call_id, order_id, now=NOW)

    assert err.value.say == _option_say(option)
    _refused_untouched(session, order_id)


def test_an_option_in_another_spelling_still_confirms(session, tenant_id, call_id):
    """Options are told apart as `draft_order` tells them (`option_key`)."""
    order_id = _duck_draft(session, tenant_id, call_id)
    _option(session, tenant_id, "Erdnuss", option_name="ERDNUSS")

    assert _confirm(session, tenant_id, call_id, order_id, now=NOW).status == (
        "confirmed"
    )


def test_a_new_option_price_keeps_the_total_read(session, tenant_id, call_id):
    """The yes takes the total the guest was read, as with a dish's price."""
    order_id = _duck_draft(session, tenant_id, call_id)
    total = session.get(Order, order_id).total_cents
    _option(session, tenant_id, "Erdnuss", price_delta_cents=300)

    assert _confirm(session, tenant_id, call_id, order_id, now=NOW).status == (
        "confirmed"
    )
    order = session.get(Order, order_id)
    session.refresh(order)
    assert order.total_cents == total


def test_a_gone_dish_is_named_before_its_gone_option(session, tenant_id, call_id):
    """The dish and its option both went: the dish is what the guest hears."""
    order_id = _duck_draft(session, tenant_id, call_id)
    _option(session, tenant_id, "Erdnuss")
    _dish(session, tenant_id, "47", active=False)

    with pytest.raises(Conflict) as err:
        _confirm(session, tenant_id, call_id, order_id, now=NOW)

    assert err.value.say == _gone_say(SAY_OFF_MENU, "Ente knusprig")


def test_an_option_renamed_on_another_tablet_is_read_at_the_yes(
    migrated_db_url, tenant_id, call_id
):
    """The call's session keeps what it loaded across commits (`api/db.py`):
    with the draft's option rows still held, the yes reads the rename anyway."""
    engine = create_engine(migrated_db_url)
    with Session(engine, autoflush=False, expire_on_commit=False) as call:
        order_id = _duck_draft(call, tenant_id, call_id)
        held = call.scalars(select(ItemOption)).all()
        with Session(engine) as tablet:
            _option(tablet, tenant_id, "Huhn", option_name="Hähnchen")

        with pytest.raises(Conflict) as err:
            _confirm(call, tenant_id, call_id, order_id, now=NOW)
    engine.dispose()

    assert held
    assert err.value.say == _option_say("Huhn")


def _add_option(session, tenant_id, number: str, group: str, option: str) -> None:
    session.add(
        ItemOption(
            menu_item_id=item(session, tenant_id, number),
            group_name=group,
            option_name=option,
        )
    )
    session.commit()


def _required(session, tenant_id, number: str, group: str) -> None:
    session.execute(
        update(ItemOption)
        .where(
            ItemOption.menu_item_id == item(session, tenant_id, number),
            ItemOption.group_name == group,
        )
        .values(required=True)
    )
    session.commit()


def test_a_required_choice_added_after_the_read_back_is_asked_for(
    session, tenant_id, call_id
):
    """A menu import gives the spring rolls a required dip during the call: the
    ticket would lack a choice `draft_order` asks for (hard rule 2)."""
    order_id = _duck_draft(session, tenant_id, call_id)
    for option in ("Süß-sauer", "Chili"):
        _add_option(session, tenant_id, "23", "Dip", option)
    _required(session, tenant_id, "23", "Dip")

    with pytest.raises(Conflict) as err:
        _confirm(session, tenant_id, call_id, order_id, now=NOW)

    ask = SAY_OPTION_MISSING.format(group="Dip", name="Frühlingsrollen")
    assert err.value.say == f"{SAY_NOT_PLACED} {ask}"
    _refused_untouched(session, order_id)


def test_two_choices_of_a_group_made_required_since_are_asked_down_to_one(
    session, tenant_id, call_id
):
    _add_option(session, tenant_id, "47", "Sauce", "Chili")
    items = [
        ente(
            session,
            tenant_id,
            ("Fleisch", "Huhn"),
            ("Sauce", "Erdnuss"),
            ("Sauce", "Chili"),
        )
    ]
    order_id = draft_order(
        session, request(session, tenant_id, call_id, items), now=NOW
    ).order_id
    _required(session, tenant_id, "47", "Sauce")

    with pytest.raises(Conflict) as err:
        _confirm(session, tenant_id, call_id, order_id, now=NOW)

    ask = SAY_OPTION_TWICE.format(group="Sauce", name="Ente knusprig")
    assert err.value.say == f"{SAY_NOT_PLACED} {ask}"
    _refused_untouched(session, order_id)


@pytest.mark.parametrize(
    ("group", "option"), [("Sauce", "Erdnuss"), ("Fleisch", "Huhn")]
)
def test_an_option_whose_group_was_renamed_still_confirms(
    session, tenant_id, call_id, group, option
):
    """The importer re-adds the rows under the new group name: the option is
    still on the dish, so the guest is not told it is gone. A required group
    renamed still holds the guest's one choice."""
    order_id = _duck_draft(session, tenant_id, call_id)
    session.execute(
        update(ItemOption)
        .where(
            ItemOption.menu_item_id == item(session, tenant_id, "47"),
            ItemOption.group_name == group,
        )
        .values(group_name=f"{group}art")
    )
    session.commit()

    assert _confirm(session, tenant_id, call_id, order_id, now=NOW).status == (
        "confirmed"
    )


def test_the_model_may_speak_the_gone_option_sentence(call_id, tenant_id):
    state = ConversationState(call_id=call_id, tenant_id=tenant_id)
    assert false_booking(state, _option_say("Erdnuss")) is None
    for ask in (SAY_OPTION_MISSING, SAY_OPTION_TWICE):
        said = f"{SAY_NOT_PLACED} {ask.format(group='Dip', name='Pho Bo')}"
        assert false_booking(state, said) is None


def test_geloeschte_bestellung_ist_not_found(session, tenant_id, call_id):
    order_id = _draft(session, tenant_id, call_id)
    session.execute(update(Order).where(Order.id == order_id).values(deleted_at=NOW))
    session.commit()
    with pytest.raises(NotFound):
        _confirm(session, tenant_id, call_id, order_id)


def test_bestellung_aus_einem_anderen_anruf_ist_not_found(session, tenant_id, call_id):
    """Das Ja gehoert dem Gast in der Leitung (CLAUDE.md §2 Regel 3)."""
    order_id = _draft(session, tenant_id, call_id)
    other_call = _call(session, tenant_id)
    with pytest.raises(NotFound):
        _confirm(session, tenant_id, other_call, order_id)
    assert session.get(Order, order_id).status == "draft"


def test_bestellung_eines_anderen_mandanten_ist_not_found(session, tenant_id, call_id):
    order_id = _draft(session, tenant_id, call_id)
    other = _tenant(session, "Anderer Betrieb")
    with pytest.raises(NotFound):
        _confirm(session, other, _call(session, other), order_id)


def test_unbekannte_bestellung_ist_not_found(session, tenant_id, call_id):
    with pytest.raises(NotFound):
        _confirm(session, tenant_id, call_id, uuid.uuid4())


# --- Nebenlaeufigkeit --------------------------------------------------------------


def _parallel(engine, calls) -> list[object]:
    start = threading.Barrier(len(calls))
    results: list[object] = []
    lock = threading.Lock()

    def run(fn) -> None:
        start.wait(timeout=10)
        with Session(engine) as own:
            try:
                outcome: object = fn(own)
            except Exception as exc:  # noqa: BLE001 - im Test soll jeder Fehler auffallen
                outcome = exc
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=run, args=(fn,)) for fn in calls]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    return results


def test_parallel_auf_dieselbe_bestellung_ein_ereignis(migrated_db_url):
    engine = create_engine(migrated_db_url)
    with Session(engine) as s:
        tid = _tenant(s, "Testbetrieb")
        _mode(s, tid, "primary")
        cid = _call(s, tid)
        order_id = _draft(s, tid, cid)

    results = _parallel(
        engine,
        [lambda own: _confirm(own, tid, cid, order_id).pickup_code for _ in range(8)],
    )
    with Session(engine) as s:
        events = len(_events(s))
    engine.dispose()

    assert results == ["A1"] * 8, results
    assert events == 1


def _code_for(own, *, tid, cid, oid) -> str:
    return _confirm(own, tid, cid, oid).pickup_code


def test_parallel_auf_verschiedene_bestellungen_verschiedene_codes(migrated_db_url):
    engine = create_engine(migrated_db_url)
    with Session(engine) as s:
        tid = _tenant(s, "Testbetrieb")
        _mode(s, tid, "primary")
        cid = _call(s, tid)
        orders = [_draft(s, tid, cid) for _ in range(6)]

    results = _parallel(
        engine,
        [partial(_code_for, tid=tid, cid=cid, oid=oid) for oid in orders],
    )
    engine.dispose()

    codes = [code for code in results if isinstance(code, str)]
    assert sorted(codes) == sorted(f"A{n}" for n in range(1, 7)), results


def test_confirm_wartet_auf_laufenden_not_aus(migrated_db_url):
    """Codex PR #125, P1: ein Not-Aus, der gerade laeuft (Zeile gesperrt, Modus
    schon paused, noch nicht committed), darf von confirm nicht ueberholt werden.
    Sonst las confirm den alten Modus primary und schickte an die Kueche."""
    engine = create_engine(migrated_db_url)
    with Session(engine) as s:
        tid = _tenant(s, "Testbetrieb")
        _mode(s, tid, "primary")
        cid = _call(s, tid)
        order_id = _draft(s, tid, cid)

    results: list[object] = []

    def run() -> None:
        with Session(engine) as own:
            try:
                results.append(_confirm(own, tid, cid, order_id))
            except Exception as exc:  # noqa: BLE001 - im Test soll jeder Fehler auffallen
                results.append(exc)

    with Session(engine) as pauser:
        config = pauser.scalars(
            select(ServiceConfig)
            .where(ServiceConfig.tenant_id == tid)
            .with_for_update()
        ).one()
        config.call_mode = "paused"
        pauser.flush()

        thread = threading.Thread(target=run)
        thread.start()
        thread.join(timeout=1.5)
        blocked = thread.is_alive()
        pauser.commit()
    thread.join(timeout=10)

    with Session(engine) as s:
        events = len(_events(s))
    engine.dispose()

    assert blocked, "confirm muss auf den laufenden Not-Aus warten"
    [result] = results
    assert isinstance(result, Confirmation), result
    assert result.handover == "awaiting_approval", result
    assert events == 0
