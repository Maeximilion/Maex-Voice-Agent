"""check_slot: Ist der Wunschtermin frei, und wenn nicht, welche zwei Termine im selben Service?

Ein Service ist ein Öffnungsfenster für `dinein` (Mittag, Abend). Buchbar ist ein Beginn
frühestens `reservation_lead_minutes` nach Öffnung und spätestens
`reservation_last_start_minutes` vor Schluss (T-1.14, D12). Alternativen kommen nur aus
dem Service des Wunsches; außerhalb der Öffnung heißt es „geschlossen", nur morgens vor
der ersten Öffnung darf ein späterer Service desselben Tages einspringen.

Limits for a reservation by phone (#252), all three from `service_config`: no
table further ahead than `reservation_max_days_ahead` days, and a table that is
free is booked by the agent only up to `reservation_max_party_size` guests, on
the same day up to `reservation_max_party_size_same_day`. Above that the answer
is `team_callback`: the wish goes to the team, which calls back.
"""

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from api.core.errors import InvalidInput, NotFound
from api.core.time import real_time, utcnow
from api.domain.reservations.capacity import (
    CapacityWindow,
    booked_guests,
    capacity_windows,
)
from api.domain.reservations.spoken import (
    WEEKDAYS,
    spoken_daytime,
    spoken_party_size,
    spoken_time,
)
from api.domain.status.hours import (
    Window,
    load_hours,
    open_window_at,
    windows_for_day,
)
from api.models import ServiceConfig, Tenant
from api.schemas.reservations import SlotCheck

MAX_ALTERNATIVES = 2
# Eine Alternative wird ohne Tag angesagt ("halb zwei"), der Gast hoert die Deutung,
# die dem Wunsch am naechsten liegt. Eindeutig ist sie nur unter sechs Stunden
# Abstand: die andere Haelfte der Uhr (+-12 h) liegt dann weiter weg, jeder andere
# Tag (+-24 h) sowieso. Sonst kaeme am Ruhetag Sonntag 21:30 als "halb zehn"
# (Befund T-5.2, reservierung_0027) und nachts um halb eins der Mittag als "halb
# zwei" (Review PR #152). Keine Oeffnungszeit, sondern eine Regel der Ansage.
# Weiter weg (morgens auf den Abend) nennt der Satz die Tageszeit.
UNAMBIGUOUS = timedelta(hours=6)
DINEIN = "dinein"
Fit = Callable[[datetime, Window], bool]
ASK_OTHER_TIME = "Zu welcher anderen Uhrzeit passt es Ihnen?"
# Nothing later on the day can be reserved either: another time would be
# refused the same way, every time, until the ladder escalates (#527).
ASK_OTHER_DAY = (
    "Auch später an dem Tag geht es leider nicht mehr. Welcher andere Tag passt Ihnen?"
)
SAY_RESERVATIONS_OFF = "Reservierungen nehmen wir gerade leider nicht an."


def check_slot(
    session: Session,
    tenant_id: uuid.UUID,
    reserved_for: datetime,
    party_size: int,
    now: datetime | None = None,
    call_id: uuid.UUID | None = None,
) -> SlotCheck:
    """`call_id` is the asking call: its own drafts do not count (#207)."""
    # Eine Abfrage statt zwei: der heisse Pfad braucht Zeitzone und Abstaende (D12).
    row = session.execute(
        select(Tenant, ServiceConfig)
        .join(ServiceConfig, ServiceConfig.tenant_id == Tenant.id)
        .where(Tenant.id == tenant_id),
        # The session of a call does not expire: a tap on the tablet has to count.
        execution_options={"populate_existing": True},
    ).first()
    if row is None:
        raise NotFound("Mandant unbekannt")
    tenant, config = row
    if not config.reservations_enabled:
        return _unavailable([], SAY_RESERVATIONS_OFF)
    now = now or utcnow()
    if reserved_for <= now:
        raise InvalidInput(
            "Zeitpunkt liegt in der Vergangenheit",
            say="Dieser Zeitpunkt ist schon vorbei.",
        )

    zone = ZoneInfo(tenant.timezone)
    local = reserved_for.astimezone(zone)
    # Fenster des Vortags reichen über Mitternacht (18:00 bis 01:00), deshalb beide Tage.
    yesterday, today = local.date() - timedelta(days=1), local.date()

    hours = load_hours(session, tenant_id, yesterday, days=2)
    service = open_window_at(hours, local, DINEIN, zone)
    # Days of the restaurant's service, not hours or calendar days: at ten in
    # the evening the last day of the horizon can still be booked for its
    # whole evening, 00:15 after a Monday evening included, and that 00:15
    # asked for at 23:00 is the same day (#681), as hours and capacity count it.
    service_day = service[0].astimezone(zone).date() if service else local.date()
    days_ahead = (service_day - now.astimezone(zone).date()).days
    if days_ahead > config.reservation_max_days_ahead:
        return _unavailable([], _say_too_far_ahead(config.reservation_max_days_ahead))
    limit = config.reservation_max_party_size
    if days_ahead <= 0:
        limit = min(limit, config.reservation_max_party_size_same_day)

    today_services = windows_for_day(hours, today, DINEIN, zone)
    services = windows_for_day(hours, yesterday, DINEIN, zone) + today_services
    windows = [
        w
        for d in (yesterday, today)
        for w in capacity_windows(session, tenant_id, d, zone)
    ]
    booked = booked_guests(
        session,
        tenant_id,
        windows,
        now=now,
        draft_lifetime=timedelta(seconds=config.max_call_seconds),
        call_id=call_id,
    )
    lead = timedelta(minutes=config.reservation_lead_minutes)
    last = timedelta(minutes=config.reservation_last_start_minutes)

    def seats_free(at: datetime) -> bool:
        window = _window_for(windows, at)
        if window is None:
            return False
        return booked[window] + party_size <= window.max_guests

    def inside_notice(at: datetime) -> bool:
        # The restaurant's notice for the day (T-3.13): measured in UTC, for the
        # same reason as `distance` below.
        window = _window_for(windows, at)
        if window is None:
            return False
        notice = timedelta(minutes=window.notice_minutes)
        return at.astimezone(UTC) < now.astimezone(UTC) + notice

    def seated(at: datetime, service: Window) -> bool:
        return startable(at, service, lead, last) and seats_free(at)

    def fits(at: datetime, service: Window) -> bool:
        return seated(at, service) and not inside_notice(at)

    def free_slots(service: Window, fit: Fit = fits) -> list[datetime]:
        return [
            slot
            for window in windows
            for slot in window.grid()
            if slot != local and slot > now and fit(slot, service)
        ]

    def team_decides() -> SlotCheck:
        # "noch heute" only where the day is the reason.
        today_only = party_size <= config.reservation_max_party_size
        return SlotCheck(
            available=False,
            team_callback=True,
            say=_say_team_decides(party_size, today_only),
        )

    def unavailable(chosen: list[datetime], say: str) -> SlotCheck:
        # Another time for a party the agent may not book itself would end
        # with the team too, after a yes it could never keep (#681).
        if chosen and party_size > limit:
            return team_decides()
        return _unavailable(chosen, say)

    if (
        service is not None
        and startable(local, service, lead, last)
        and _window_for(windows, local) is None
    ):
        # Open, but no capacity is kept for this time: a special opening on
        # the day off, special hours beyond the windows. Not "full" from an
        # empty restaurant; the team decides (repo audit 27.10.2026).
        return SlotCheck(
            available=False, team_callback=True, say=_say_team_decides_time(local)
        )
    if service is not None and fits(local, service):
        # Free by the numbers. Whether the agent books it itself is the
        # restaurant's rule (#252): above the limit, and on the same day above
        # the smaller one, the team calls back. Only here: a closed day stays
        # closed and a full evening full, whatever the size of the party.
        if party_size > limit:
            return team_decides()
        return SlotCheck(available=True)

    # In UTC gemessen: zwei Zeiten derselben ZoneInfo zieht Python als Wandzeit ab,
    # an der Zeitumstellung laege die Grenze sonst eine Stunde daneben.
    wish_utc = local.astimezone(UTC)

    def distance(slot: datetime) -> timedelta:
        return abs(slot.astimezone(UTC) - wish_utc)

    if service is not None:
        candidates = [s for s in free_slots(service) if distance(s) < UNAMBIGUOUS]
        candidates.sort(key=lambda slot: (distance(slot), slot))
        chosen = candidates[:MAX_ALTERNATIVES]
        if startable(local, service, lead, last) and inside_notice(local):
            # Any service of the day, a later one included: lunch inside the
            # notice can still leave the evening.
            day_over = not chosen and not any(free_slots(other) for other in services)
            if party_size > limit:
                # The rule of the day calls nobody back, and a party above the
                # limit hears no other time either (#681).
                return _unavailable(
                    [], _say_too_soon(seats_free(local), local, [], day_over)
                )
            say = _say_too_soon(seats_free(local), local, chosen, day_over)
        elif startable(local, service, lead, last):
            say = _say_full(local, chosen)
        else:
            say = _say_with_options(
                f"Um {spoken_time(local)} können wir leider keinen Tisch reservieren.",
                local,
                chosen,
            )
        return unavailable(chosen, say)

    # Ruhetag oder geschlossener Sondertag: der Gast soll das hoeren, statt es mit
    # anderen Uhrzeiten am selben Tag zu versuchen (Review PR #152). Nicht, wenn der
    # Wunsch noch im Fenster des Vorabends liegt (Montag 00:30 nach Sonntag).
    if not today_services:
        return _unavailable(
            [], f"Am {WEEKDAYS[local.weekday()]} haben wir leider geschlossen."
        )

    if _is_morning(local, services, today_services):
        for later in today_services:
            chosen = free_slots(later)[:MAX_ALTERNATIVES]
            if chosen:
                return unavailable(
                    chosen,
                    _say_with_options(
                        f"Um {spoken_time(local)} haben wir noch geschlossen.",
                        local,
                        chosen,
                    ),
                )
        # Seats are free, only the notice hides them: not "nichts mehr frei".
        if any(free_slots(later, seated) for later in today_services):
            return _unavailable(
                [],
                f"Um {spoken_time(local)} haben wir noch geschlossen, "
                "und so kurzfristig kann ich keinen Tisch reservieren.",
            )
        # Der ganze Tag ist voll: das soll der Gast hoeren, nicht nur "geschlossen"
        # und dann bei jeder genannten Uhrzeit "nichts frei" (Review PR #158).
        return _unavailable(
            [],
            f"Um {spoken_time(local)} haben wir noch geschlossen, "
            "und an dem Tag ist leider nichts mehr frei.",
        )

    # D12: zwischen zwei Services und nach dem letzten keine Alternative aus einem
    # anderen Service, der Gast nennt selbst eine Uhrzeit.
    return _unavailable(
        [], f"Um {spoken_time(local)} haben wir leider geschlossen. {ASK_OTHER_TIME}"
    )


def _is_morning(local: datetime, services: list[Window], today: list[Window]) -> bool:
    """Vor der ersten Öffnung des Tages und näher an ihr als am letzten Schluss davor.

    Dienstag 01:00 nach einem Montagabend bis 01:00 ist Nacht, kein Morgen (D12).
    Ohne Fenster am Vortag (Ruhetag) zählt Mitternacht als letzter Schluss, sonst
    wäre 01:00 nach dem Ruhetag ein Morgen (Review PR #158). Gerechnet in UTC wie
    `distance`, sonst läge die Grenze an der Zeitumstellung eine Stunde daneben.
    """
    wish = local.astimezone(UTC)
    first_open = today[0][0].astimezone(UTC)
    if wish >= first_open:
        return False
    closed_before = [
        c.astimezone(UTC) for _, c in services if c.astimezone(UTC) <= wish
    ]
    if closed_before:
        last_close = max(closed_before)
    else:
        midnight = datetime.combine(local.date(), time(0), tzinfo=local.tzinfo)
        last_close = midnight.astimezone(UTC)
    return first_open - wish < wish - last_close


def startable(at: datetime, service: Window, lead: timedelta, last: timedelta) -> bool:
    """Is `at` a start in `service`: `lead` after it opens, `last` before it
    closes. The close itself is never a start, also with no margin. Measured
    in real minutes (UTC): wall-clock arithmetic of one zone would put the
    last start an hour off across a clock change (plan #1181 item 33)."""
    opens, closes = (real_time(bound).astimezone(UTC) for bound in service)
    start = at.astimezone(UTC)
    return opens + lead <= start <= closes - last and start < closes


def _window_for(windows: list[CapacityWindow], at: datetime) -> CapacityWindow | None:
    return next((w for w in windows if w.contains(at)), None)


def _unavailable(chosen: list[datetime], say: str) -> SlotCheck:
    return SlotCheck(
        available=False,
        alternatives=[slot.astimezone(UTC) for slot in chosen],
        say=say,
    )


def _say_too_far_ahead(max_days: int) -> str:
    if max_days == 0:
        # 0 is today only (migration 007).
        return "Tische reserviere ich nur für heute. Passt es Ihnen heute?"
    span = "einen Tag" if max_days == 1 else f"{max_days} Tage"
    return (
        f"So weit im Voraus kann ich noch keinen Tisch reservieren, höchstens {span} "
        "im Voraus. Welcher frühere Tag passt Ihnen?"
    )


def _say_team_decides(party_size: int, today_only: bool) -> str:
    """No promise of a callback: that sentence comes from `create_callback`,
    once the callback exists."""
    today = " noch heute" if today_only else ""
    return (
        f"Für {spoken_party_size(party_size)}{today} kann ich den Tisch nicht selbst "
        "zusagen, das bespricht das Team persönlich mit Ihnen."
    )


def _say_team_decides_time(wish: datetime) -> str:
    """As `_say_team_decides`, for a time without capacity."""
    return (
        f"Um {spoken_time(wish)} kann ich den Tisch nicht selbst zusagen, das "
        "bespricht das Team persönlich mit Ihnen."
    )


def _say_too_soon(
    seats_free: bool, wish: datetime, alternatives: list[datetime], day_over: bool
) -> str:
    """Inside the notice nothing is booked. "Laut unseren Reservierungen": the
    database knows the bookings and not who walks in, and the guest hears no more
    than that. No promise of a table (T-3.13, hard rule 1)."""
    if seats_free:
        lead_in = (
            "Laut unseren Reservierungen ist zu der Zeit noch Platz, "
            "aber so kurzfristig kann ich Ihnen keinen Tisch fest zusagen."
        )
    else:
        lead_in = (
            "Laut unseren Reservierungen ist zu der Zeit leider alles belegt, "
            "und so kurzfristig kann ich keinen Tisch reservieren."
        )
    if day_over:
        return f"{lead_in} {ASK_OTHER_DAY}"
    return _say_with_options(lead_in, wish, alternatives)


def _say_full(wish: datetime, alternatives: list[datetime]) -> str:
    if not alternatives:
        # Nicht "an dem Tag": gesucht wird nur im Abstand, in dem die Ansage
        # eindeutig ist; ein Termin weiter weg kann noch frei sein (Review PR #152).
        return f"Um {spoken_time(wish)} ist leider nichts frei, auch nicht kurz davor oder danach."
    return _say_with_options(
        f"Um {spoken_time(wish)} sind wir leider voll.", wish, alternatives
    )


def _say_with_options(
    lead_in: str, wish: datetime, alternatives: list[datetime]
) -> str:
    if not alternatives:
        return f"{lead_in} {ASK_OTHER_TIME}"
    options = " oder ".join(_spoken_options(wish, alternatives))
    return f"{lead_in} {options[0].upper() + options[1:]} ginge."


def _spoken_options(wish: datetime, alternatives: list[datetime]) -> list[str]:
    """Ab sechs Stunden Abstand mit Tageszeit, gleiche Tageszeit nur einmal."""
    parts, previous = [], None
    for slot in alternatives:
        if abs(slot.astimezone(UTC) - wish.astimezone(UTC)) < UNAMBIGUOUS:
            parts.append(spoken_time(slot))
            previous = None
            continue
        daytime, clock = spoken_daytime(slot).split(" ", 1)
        parts.append(clock if daytime == previous else f"{daytime} {clock}")
        previous = daytime
    return parts
