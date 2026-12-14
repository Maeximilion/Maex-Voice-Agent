"""Alarms and the day report for the operator (T-8.3, docs/02 §5, docs/13 §5).

One pass every INTERVAL_SECONDS in the dispatcher process (api/jobs/cold_path.py)
looks at each tenant and pushes to the operator, never to the team:

- the model cost of the business day above ALARM_COST_PER_DAY_CENTS, once a day;
- at least ALARM_ERROR_CALLS_PER_HOUR calls with outcome `error` in the last
  hour, at most once a clock hour;
- the last ALARM_NO_AUDIO_CALLS calls all without any audio of the caller
  (`calls.line_note`), the newest in the last hour, at most once a clock
  hour: a call the AI took ends as a silent call does, without the team, and
  a row of them is one-way audio on our side, not muted telephones (#651);
- events to n8n that failed in the last hour, at most once a clock hour
  (kitchen slips go to the print bridge, not to n8n, and are left out).
  n8n down shows up here first, so this push does not go through n8n;
- with VOICE_URL set, `voice` not answering, or Asterisk not registered: its
  healthcheck says so to `voice` while it is, and Asterisk takes no connection
  of its own (api/telephony/router.py). At most once a clock hour. A restart
  of `voice` in the moment of a pass reads as down;
- the print bridge silent while pickup or delivery is open, at most once a
  clock hour (domain/status/bridge.py; the tablet's header shows it too);
- no `backup.done` from scripts/backup.sh for ALARM_BACKUP_HOURS, once a day.
  The row is missed rather than a failure reported, so a cron line that never
  ran counts too;
- a call recording the deletion job should have taken, a day past
  RETENTION_RECORDING_DAYS or two of its passes after a withdrawal, once a day
  (#252, audit of 02.11.2026). Legal check L2 promises both;
- a step of the deletion job that failed in the last 24 hours
  (`retention.step_failed`), once a day: its personal data outlives the
  periods of L8 and L13 (repo audit of 13.12.2026);
- from MONITOR_REPORT_HOUR local time, the previous business day in one line:
  calls by outcome, cost, orders, reservations. A day without a call is
  reported too: no call at all can mean the line is down.

The push goes straight to the push server of the stack, topic `ops`, which only
the operator reads (Maxi, 29.10.2026). The audit log remembers each push sent
(`monitor.alarm`), so a restart does not send it again; a push that fails is
not recorded and goes out on the next pass. Without MONITOR_PUSH_TOKEN the
push is only logged (development, tests); outside them the dispatcher does not
start (`require_push_token`). Counts and amounts only, no guest
details.

Every pass ends with its row in `job_heartbeats`, written in its own transaction
after the pass has committed its audit rows (#1273): a dispatcher that does not
start or hangs takes these alarms with it, so `/health` reads the row and
answers 503 after SILENT_SECONDS without a pass (`silent`, api/main.py), and
the uptime check from outside pushes (repo audit of 13.12.2026, infra-1).
"""

import logging
import math
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta

import httpx
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from api.config import LOCAL_ENVS, TOKEN_MIN_LENGTH, settings, valid_production_token
from api.core.logging import error_text, get_logger, log
from api.core.time import business_day, business_day_bounds_utc, to_local
from api.domain.calls.figures import ORDERS_TAKEN
from api.domain.status import bridge, overview
from api.events.types import KITCHEN
from api.jobs.retention import STEP_FAILED
from api.models import (
    AuditLog,
    Call,
    JobHeartbeat,
    Order,
    OutboxEvent,
    Recording,
    Reservation,
    Tenant,
)

logger = get_logger("api.jobs.monitor")

INTERVAL_SECONDS = 300.0
# Its row in `job_heartbeats`, written after every pass in its own transaction.
HEARTBEAT = "monitor"
# Three passes missed: a slow pass or a restart of the dispatcher is no silence.
SILENT_SECONDS = 3 * INTERVAL_SECONDS
TOPIC = "ops"
ACTOR = "monitor"
# The ops API reads both (domain/status/overview.py).
ACTION = overview.ALARM_ACTION
BACKUP_DONE = overview.BACKUP_DONE
# Its healthcheck runs every 10 s: this long without one is not a hiccup.
ASTERISK_SILENT_SECONDS = 120.0
PRIORITIES = {"normal": 3, "high": 4}
# Outcomes in the day report, in this order; an unknown one is left out.
OUTCOME_WORDS = {
    "completed": "completed",
    "transferred": "to the team",
    "callback": "callback",
    "abandoned": "abandoned",
    "error": "error",
}

Send = Callable[[str, str, str], None]
# (kind, key, title, text, priority): the key makes a push once per day or hour.
Alarm = tuple[str, str, str, str, str]


def require_push_token() -> None:
    """Outside dev and test, refuse to start without the push token (#861).

    `push` only logs without a token, and `check` then books the alarm as sent,
    so a production stack with the token left out would never tell the operator
    anything. `push` itself must not raise instead: that would hide the alarm
    on the dashboard too. Only the dispatcher has the token (docker-compose.yml),
    so the check runs in its start (`api/jobs/cold_path.py`), as the dashboard's
    own push check does (`dashboard/config.py`, #836). The value stays out of
    the message: it ends up in a log. An empty `MONITOR_PUSH_URL` is refused
    as well: every alarm would fail and none reach the operator (#880)."""
    if settings.env in LOCAL_ENVS or (
        settings.monitor_push_url.strip()
        and valid_production_token(settings.monitor_push_token)
    ):
        return
    raise RuntimeError(
        "MONITOR_PUSH_URL is empty, or MONITOR_PUSH_TOKEN is empty, the "
        "placeholder, contains whitespace or is shorter than "
        f"{TOKEN_MIN_LENGTH} characters: the token of the push server's user "
        "`monitor` (docs/13 §8)"
    )


def push(title: str, text: str, priority: str) -> None:
    """POST to the push server; raises on a refused or failed request."""
    if not settings.monitor_push_token:
        log(logger, logging.WARNING, "Monitor push not sent, no token", title=title)
        return
    response = httpx.post(
        settings.monitor_push_url,
        json={
            "topic": TOPIC,
            "title": title,
            "message": text,
            "priority": PRIORITIES[priority],
        },
        headers={"Authorization": f"Bearer {settings.monitor_push_token}"},
        timeout=settings.n8n_timeout_seconds,
    )
    response.raise_for_status()


def asterisk_seen() -> float | None:
    """Seconds since Asterisk last said it is registered, None if it never did.
    Raises when `voice` does not answer."""
    response = httpx.get(
        f"{settings.voice_url}/asterisk/seen", timeout=settings.n8n_timeout_seconds
    )
    response.raise_for_status()
    seconds = response.json()["seconds"]
    if seconds is None:
        return None
    # Anything but a plain age in seconds is an answer the monitor cannot
    # read, never a healthy Asterisk (#1130): NaN would pass every limit.
    if (
        isinstance(seconds, bool)
        or not isinstance(seconds, int | float)
        or not math.isfinite(seconds)
        or seconds < 0
    ):
        raise ValueError(f"voice answered no age in seconds: {seconds!r}")
    return float(seconds)


def check(
    session: Session,
    now: datetime,
    send: Send = push,
    probe: Callable[[], float | None] = asterisk_seen,
) -> int:
    """One pass over every tenant. Commits; returns how many pushes went out.

    Each tenant runs in a savepoint of its own, as in api/jobs/daily_report.py:
    one that fails is logged, the others still get their pass.
    """
    sent = 0
    for tenant in session.scalars(select(Tenant).order_by(Tenant.id)).all():
        try:
            with session.begin_nested():
                for kind, key, title, text, priority in _due(
                    session, tenant, now, probe
                ):
                    if _sent(session, tenant, kind, key):
                        continue
                    try:
                        send(title, text, priority)
                    except Exception as exc:  # noqa: BLE001 - next pass tries again
                        log(
                            logger,
                            logging.ERROR,
                            "Monitor push failed",
                            kind=kind,
                            error=error_text(exc),
                        )
                        continue
                    session.add(
                        AuditLog(
                            tenant_id=tenant.id,
                            actor=ACTOR,
                            action=ACTION,
                            entity="monitor",
                            payload={"kind": kind, "key": key},
                        )
                    )
                    sent += 1
        except Exception as exc:  # noqa: BLE001 - one tenant must not stop the rest
            log(
                logger,
                logging.ERROR,
                "Monitor pass failed for a tenant",
                tenant_id=str(tenant.id),
                error=error_text(exc),
            )
    # The pass first: a heartbeat that cannot be written (its table missing
    # after a late migration or an old restore) must not take the audit rows
    # of pushes that went out with it, or they go out again next pass (#1273).
    session.commit()
    note_pass(session, now)
    session.commit()
    return sent


def note_pass(session: Session, now: datetime) -> None:
    """The heartbeat of a pass; `check` commits it in a short transaction of
    its own after the pass's, so its error ends the pass after the alarms
    are kept, and /health sees no heartbeat."""
    statement = insert(JobHeartbeat).values(job=HEARTBEAT, seen_at=now)
    session.execute(
        statement.on_conflict_do_update(
            index_elements=[JobHeartbeat.job],
            set_={"seen_at": statement.excluded.seen_at},
        )
    )


def silent(session: Session, now: datetime, since: datetime) -> bool:
    """No pass for SILENT_SECONDS, counted from `since` (the API's start) at the
    earliest: right after `up` the API answers before the first pass, and a pass
    from before a stop says nothing (repo audit of 13.12.2026, infra-1)."""
    seen = session.scalar(
        select(JobHeartbeat.seen_at).where(JobHeartbeat.job == HEARTBEAT)
    )
    last = since if seen is None else max(seen, since)
    return (now - last).total_seconds() >= SILENT_SECONDS


def _due(
    session: Session,
    tenant: Tenant,
    now: datetime,
    probe: Callable[[], float | None],
) -> list[Alarm]:
    hour = now.astimezone(UTC).strftime("%Y-%m-%dT%H")
    since = now - timedelta(hours=1)
    due: list[Alarm] = []

    day = business_day(now, tenant.timezone)
    start, end = business_day_bounds_utc(day, tenant.timezone)
    cost, unknown = _cost(session, tenant, start, end)
    if cost > settings.alarm_cost_per_day_cents:
        due.append(
            (
                "cost",
                day.isoformat(),
                "Cost above the daily limit",
                f"Today {_cost_text(cost, unknown)}, limit "
                f"{_euro(settings.alarm_cost_per_day_cents)}.",
                "high",
            )
        )

    errors = session.scalar(
        select(func.count())
        .select_from(Call)
        .where(
            Call.tenant_id == tenant.id,
            Call.outcome == "error",
            Call.ended_at > since,
        )
    )
    if (errors or 0) >= settings.alarm_error_calls_per_hour:
        due.append(
            (
                "errors",
                hour,
                "Calls with errors",
                f"{errors} calls ended with an error in the last hour.",
                "high",
            )
        )

    if _no_caller_audio(session, tenant, since):
        due.append(
            (
                "no_caller_audio",
                hour,
                "No audio from callers",
                f"The last {settings.alarm_no_audio_calls} calls brought no audio "
                "from the caller. One-way audio on our side? Check the access "
                "(tunnel, router, firewall).",
                "high",
            )
        )

    failed = session.scalar(
        select(func.count())
        .select_from(OutboxEvent)
        .where(
            OutboxEvent.tenant_id == tenant.id,
            OutboxEvent.status == "failed",
            # Kitchen slips go to the print bridge, not to n8n; the tablet
            # shows a failed one red (domain/ordering/handover.py).
            OutboxEvent.event_type.not_in(KITCHEN),
            # When it failed: the final failure stamps next_attempt_at
            # (events/outbox.py). Not updated_at: the deletion job rewrites
            # failed rows (allergy notes, expiry) without any delivery failing.
            OutboxEvent.next_attempt_at > since,
        )
    )
    if failed:
        due.append(
            (
                "outbox_failed",
                hour,
                "Events not delivered",
                f"{failed} events to n8n failed for good in the last hour. "
                "Is n8n running?",
                "high",
            )
        )

    if settings.voice_url:
        due.extend(_voice_layer(hour, probe))
    quiet = bridge.silence(session, tenant, now)
    if quiet is not None:
        last = (
            to_local(quiet.since, tenant.timezone).strftime("%Y-%m-%d %H:%M")
            if quiet.since
            else "never"
        )
        due.append(
            (
                "bridge_silent",
                hour,
                "Print bridge silent",
                f"Last poll: {last}. Slips are not printing; the tablet shows it. "
                "Check the register PC and the internet in the restaurant.",
                "high",
            )
        )
    if _backup_overdue(session, tenant, now):
        due.append(
            (
                "backup",
                day.isoformat(),
                "Backup overdue",
                f"No good backup for {settings.alarm_backup_hours} hours. "
                "See backups/backup.log.",
                "high",
            )
        )
    overdue = _recordings_overdue(session, tenant, now)
    if overdue:
        due.append(
            (
                "recordings",
                day.isoformat(),
                "Recordings not deleted",
                f"Still there past their period or withdrawal: {overdue}. The "
                "deletion job cannot remove them; the dispatcher's log names "
                'why ("Recording not deleted").',
                "high",
            )
        )

    retention = _retention_failed(session, tenant, now)
    if retention:
        failed_day, steps = retention
        due.append(
            (
                "retention_failed",
                failed_day.isoformat(),
                "Retention step failed",
                "Personal data may outlive its period. Failed in the last 24 "
                f"hours: {', '.join(steps)}. The dispatcher's log names why "
                '("Retention step failed").',
                "high",
            )
        )

    if to_local(now, tenant.timezone).time() >= time(settings.monitor_report_hour):
        due.append(_day_report(session, tenant, day - timedelta(days=1)))
    return due


def _no_caller_audio(session: Session, tenant: Tenant, since: datetime) -> bool:
    """True when the newest ALARM_NO_AUDIO_CALLS calls that ended all carry
    the note, and the newest of them ended after `since`: a row from hours
    ago, with no call after it, is not reported again and again."""
    # shortcut: every ended call counts, so one the team took before the AI
    # listened (overflow, paused) ends the row; count only calls the AI
    # answered once the call log knows which those are.
    limit = settings.alarm_no_audio_calls
    if not limit:
        return False
    newest = session.execute(
        select(Call.line_note, Call.ended_at)
        .where(Call.tenant_id == tenant.id, Call.ended_at.is_not(None))
        .order_by(Call.ended_at.desc())
        .limit(limit)
    ).all()
    return (
        len(newest) == limit
        and all(note == "no_caller_audio" for note, _ in newest)
        and newest[0].ended_at > since
    )


def _voice_layer(hour: str, probe: Callable[[], float | None]) -> list[Alarm]:
    try:
        seen = probe()
    except Exception as exc:
        # A mistyped VOICE_URL or an odd answer
        # must not drop the tenant's whole pass with every other alarm (#1130).
        if not isinstance(exc, httpx.HTTPError):
            # Not an outage of voice: a setting or the probe is wrong.
            logger.exception("the voice probe failed")
        return [
            (
                "voice_down",
                hour,
                "Voice layer not answering",
                f"voice does not answer ({error_text(exc)}). Calls ring the team "
                "through the dialplan or the router.",
                "high",
            )
        ]
    if seen is None or seen > ASTERISK_SILENT_SECONDS:
        return [
            (
                "asterisk_down",
                hour,
                "Asterisk not registered",
                "Asterisk has not reported a registration for over "
                f"{int(ASTERISK_SILENT_SECONDS)} seconds. No call reaches the AI.",
                "high",
            )
        ]
    return []


def _backup_overdue(session: Session, tenant: Tenant, now: datetime) -> bool:
    if not settings.alarm_backup_hours:
        return False
    last = session.scalar(
        select(func.max(AuditLog.at)).where(
            AuditLog.tenant_id == tenant.id, AuditLog.action == BACKUP_DONE
        )
    )
    return last is None or last < now - timedelta(hours=settings.alarm_backup_hours)


def _recordings_overdue(session: Session, tenant: Tenant, now: datetime) -> int:
    """Rows api/jobs/retention.py should have taken. A row goes only once its
    file is gone, so one still here is a file the job could not delete."""
    period = now - timedelta(days=settings.retention_recording_days + 1)
    passes = timedelta(seconds=2 * settings.retention_interval_seconds)
    withdrawn = now - max(timedelta(hours=2), passes)
    return (
        session.scalar(
            select(func.count())
            .select_from(Recording)
            .where(
                Recording.tenant_id == tenant.id,
                or_(Recording.started_at < period, Recording.withdrawn_at < withdrawn),
            )
        )
        or 0
    )


def _retention_failed(
    session: Session, tenant: Tenant, now: datetime
) -> tuple[date, list[str]] | None:
    """The deletion job's steps that failed in the last 24 hours, sorted, with
    the business day of the newest failure: the alarm is keyed by that day, so
    one failure pushes once however many passes see it."""
    rows = session.execute(
        select(AuditLog.at, AuditLog.payload).where(
            AuditLog.tenant_id == tenant.id,
            AuditLog.action == STEP_FAILED,
            AuditLog.at > now - timedelta(hours=24),
        )
    ).all()
    if not rows:
        return None
    day = business_day(max(at for at, _ in rows), tenant.timezone)
    return day, sorted({step for _, payload in rows for step in payload["steps"]})


def _day_report(session: Session, tenant: Tenant, day: date) -> Alarm:
    start, end = business_day_bounds_utc(day, tenant.timezone)
    outcomes = dict(
        session.execute(
            select(Call.outcome, func.count())
            .where(
                Call.tenant_id == tenant.id,
                Call.started_at >= start,
                Call.started_at < end,
                Call.is_test.is_(False),
            )
            .group_by(Call.outcome)
        ).all()
    )
    calls = sum(outcomes.values())
    orders = session.scalar(
        select(func.count())
        .select_from(Order)
        .where(
            Order.tenant_id == tenant.id,
            Order.status.in_(ORDERS_TAKEN),
            Order.created_at >= start,
            Order.created_at < end,
        )
    )
    reservations = session.scalar(
        select(func.count())
        .select_from(Reservation)
        .where(
            Reservation.tenant_id == tenant.id,
            Reservation.status == "confirmed",
            # The agent's day: a table the team entered by hand took no call (T-3.12).
            Reservation.source == "agent",
            Reservation.is_test.is_(False),
            Reservation.created_at >= start,
            Reservation.created_at < end,
        )
    )
    parts = [
        f"{outcomes[o]} {word}" for o, word in OUTCOME_WORDS.items() if o in outcomes
    ]
    text = f"{calls} calls" + (f" ({', '.join(parts)})" if parts else "")
    text += (
        f", cost {_cost_text(*_cost(session, tenant, start, end))}, "
        f"{orders} orders, {reservations} reservations."
    )
    return (
        overview.DAY_REPORT,
        day.isoformat(),
        f"Day report {day.isoformat()}",
        text,
        "normal",
    )


def _cost(
    session: Session, tenant: Tenant, start: datetime, end: datetime
) -> tuple[int, int]:
    """The known cost of the calls in the window, and how many calls have none:
    a price not set in .env or a transfer not measured leaves `cost_cents` empty,
    which is not a cost of zero."""
    known, unknown = session.execute(
        select(
            func.coalesce(func.sum(Call.cost_cents), 0),
            func.count().filter(Call.cost_cents.is_(None)),
        ).where(
            Call.tenant_id == tenant.id,
            Call.started_at >= start,
            Call.started_at < end,
            Call.is_test.is_(False),
        )
    ).one()
    return known or 0, unknown


def _cost_text(known: int, unknown: int) -> str:
    if not unknown:
        return _euro(known)
    return f"{_euro(known)} plus {unknown} calls of unknown cost"


def _sent(session: Session, tenant: Tenant, kind: str, key: str) -> bool:
    return (
        session.scalar(
            select(AuditLog.id)
            .where(
                AuditLog.tenant_id == tenant.id,
                AuditLog.action == ACTION,
                AuditLog.payload["kind"].astext == kind,
                AuditLog.payload["key"].astext == key,
            )
            .limit(1)
        )
        is not None
    )


def _euro(cents: int) -> str:
    return f"{cents // 100}.{cents % 100:02d} EUR"
