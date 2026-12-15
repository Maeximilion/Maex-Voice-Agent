#!/usr/bin/env python3
"""Eval-Runner: jeder Fall aus `evals/cases/` als Anruf, geprüft am Datenbankzustand (docs/08 §3).

Für jeden Fall:
  1. frischer Anruf im Gesprächskern (sim/replay.py, wie das Text-Telefon)
  2. Kundensätze der Reihe nach einspielen
  3. Tool-Aufrufe gegen die echte Fachlogik auf einer Wegwerf-Datenbank
  4. Endzustand aus der Datenbank lesen, nicht aus dem Modelltext (evals/judge.py)
  5. mit `expected` vergleichen, harte Metriken mitschreiben (evals/recorder.py)
Danach Report als JSON und Markdown in `evals/reports/` (evals/report.py).

Aufruf:

    make eval                          # alle Fälle, im API-Container
    make eval TAGS=abholung,noise      # nur Fälle mit einem dieser Tags
    python -m evals.runner --model scripted --keep-db

Exit-Code: 0 bestanden · 1 durchgefallen (harte Metrik verletzt oder Genauigkeit
unter dem letzten Lauf) · 2 Fall oder Aufruf kaputt.

Die Datenbank ist eine eigene, frisch migrierte je Lauf (evals/scratch_db.py),
mit einem eigenen Mandanten je Fall und der Evalkarte aus `evals/menu/`
(Testdaten nach docs/14).
Entwicklungs- und Betriebsdaten berührt der Lauf nie. The one write outside the
scratch database: the CLI keeps each run as one row in `eval_runs` of the
database of DATABASE_URL, which holds no guest data (docs/08 §3).

Abhängigkeiten: nur das Projekt selbst (Datenbank aus DATABASE_URL).
"""

import argparse
import hashlib
import json
import sys
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, time
from pathlib import Path
from typing import Any, cast

from sqlalchemy import CursorResult, create_engine, delete, func, select, update
from sqlalchemy.orm import Session

from api.agent.dispatch import dispatch
from api.agent.llm import LLMClient, Usage
from api.agent.prompt import PROMPT_VERSION
from api.config import settings
from api.core.time import business_day, business_day_bounds_utc
from api.domain.menu.importer import Plan, apply, parse
from api.domain.reservations import notice as notices
from api.models import (
    Address,
    Customer,
    DeliveryZone,
    EvalRun,
    MenuItem,
    OpeningHours,
    RecognitionObjection,
    ServiceConfig,
    Tenant,
)
from evals.judge import (
    CaseError,
    TurnSeen,
    heard_readback,
    judge,
    missed_turns,
    missing_tools,
    observe,
    offered_alternatives,
    stored_said_unprompted,
    stored_words,
    unchecked_address,
    unsaid,
    validate_case,
)
from evals.recorder import Recording, RecordingLLM
from evals.report import CaseResult, RunReport, previous_run, write
from evals.scratch_db import create_scratch_db, drop_scratch_db, migrate
from scripts.import_menu import read_files
from scripts.seed import seed
from sim.replay import customer_lines, replay
from sim.scripted_order import MenuNumbers
from sim.session import (
    SCRIPTED,
    SimCall,
    Turn,
    make_llm,
    menu_numbers,
    resolve_tenant,
)

HERE = Path(__file__).resolve().parent
# The zone of the delivery cases: every other postal code is out of it. Fee,
# minimum and time are made up, as the eval menu's prices are.
EVAL_ZONE = {
    "name": "Evalzone",
    "match_type": "postal_code",
    "postal_codes": ["12345"],
    "fee_cents": 250,
    "min_order_cents": 1500,
    "eta_minutes": 50,
}
CASES = HERE / "cases"
MENU = HERE / "menu"
REPORTS = HERE / "reports"
TENANT = "Evalbetrieb"
TIMEZONE = "Europe/Berlin"
# A case's model: built per case from its clock and its card numbers.
MakeLLM = Callable[[datetime, Callable[[], MenuNumbers]], LLMClient]
# Ein Dienstag im Abendfenster: Abholung und Reservierung offen. Ein Fall kann
# mit "now" einen eigenen Zeitpunkt setzen (Schliesszeit, Tageswechsel).
DEFAULT_NOW = datetime.fromisoformat("2026-09-15T18:00:00+02:00")


class UsageError(ValueError):
    """Aufruf nicht ausführbar, etwa ein Modell, das es noch nicht gibt."""


def load_cases(folder: Path, tags: list[str]) -> list[dict[str, Any]]:
    cases = []
    for path in sorted(folder.glob("*.json")):
        try:
            case = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CaseError(f"{path.name}: nicht lesbar ({exc})") from exc
        validate_case(case, path.name)
        if not customer_lines(case):
            raise CaseError(f"{path.name}: kein Kundensatz im Transkript")
        cases.append(case)
    # Ueber alle Faelle, vor dem Tag-Filter: zwei Dateien mit derselben id und
    # verschiedenen Tags waeren sonst je nach Filter mal der eine, mal der
    # andere Fall - und die Regressionsregel verglich Aepfel mit Birnen.
    ids = [c["id"] for c in cases]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        raise CaseError(f"doppelte Fall-id: {duplicates}")
    return [c for c in cases if not tags or set(tags) & set(c.get("tags", []))]


def model_factory(model: str) -> MakeLLM:
    """`menu` reads the card numbers of the case's tenant: the scripted model
    gets them as in the text phone (`sim/session.py`). Any other name is a
    model on the server of `LLM_BASE_URL`; every case gets its own client, so
    its token count is the count of that case."""
    if model != SCRIPTED and not settings.llm_base_url:
        # Checked here, so a run without a server stops before the first case.
        # Never a silent fall back to the script: a model comparison would
        # compare the script with itself.
        raise UsageError(f"model '{model}' needs a server: LLM_BASE_URL is not set")
    return lambda now, menu: make_llm(model, now=now, timezone=TIMEZONE, menu=menu)


def menu_plan() -> Plan:
    """Evalkarte einmal lesen und pruefen; je Fall wird sie nur angewendet."""
    plan = parse(read_files(MENU))
    if not plan.ok:
        raise CaseError(f"Evalkarte evals/menu/ ungültig: {plan.errors}")
    return plan


def _prepare(session: Session, now: datetime, plan: Plan, name: str = TENANT) -> Tenant:
    """Mandant mit Öffnungszeiten, Kapazität und Evalkarte.

    Je Fall ein eigener: sonst füllen frühere Fälle die Kapazität eines Slots,
    zählen den Abholcode hoch oder lassen Rückrufe offen, und ob ein Fall grün
    ist, hinge von Reihenfolge und Tag-Filter ab (docs/08 §3 Schritt 1).
    """
    seed(session, tenant_name=name, timezone=TIMEZONE)
    tenant = resolve_tenant(session, name)
    apply(session, tenant.id, plan, now=now)
    session.add(DeliveryZone(tenant_id=tenant.id, **EVAL_ZONE))
    session.commit()
    return tenant


def _end_of_business_day(now: datetime) -> datetime:
    """Ende des Betriebstags, zu dem `now` gehoert (core/time: Tag ab 05:00)."""
    day = business_day(now, TIMEZONE)
    return business_day_bounds_utc(day, TIMEZONE)[1]


def _sell_out(
    session: Session, tenant_id: uuid.UUID, numbers: list[str], now: datetime
) -> None:
    """ "Heute aus" wie im Tablet (T-4.8): bis zum Ende des Betriebstags (05:00).

    Die Evalkarte im Importformat kennt keinen Tagesstand, deshalb setzt ihn der
    Fall selbst (`"sold_out": ["48"]`). Eine unbekannte Nummer ist ein kaputter
    Fall, kein stilles Nichts.
    """
    if not numbers:
        return
    # An UPDATE comes back as a CursorResult; SQLAlchemy 2.1 annotates
    # Session.execute as the plain Result, which has no rowcount.
    changed = cast(
        CursorResult[Any],
        session.execute(
            update(MenuItem)
            .where(MenuItem.tenant_id == tenant_id, MenuItem.number.in_(numbers))
            .values(sold_out_until=_end_of_business_day(now))
        ),
    ).rowcount
    if changed != len(set(numbers)):
        raise CaseError(
            f"sold_out {numbers}: nicht jede Nummer steht auf der Evalkarte"
        )
    session.commit()


def _set_hours(
    session: Session, tenant_id: uuid.UUID, hours: dict[str, list[list[str]]]
) -> None:
    """`"hours": {"pickup": [["17:00", "21:30"]]}` replaces the hours of each
    service named, the same windows on every weekday (#1271). Validated by
    `judge.validate_case`."""
    for service, windows in hours.items():
        session.execute(
            delete(OpeningHours).where(
                OpeningHours.tenant_id == tenant_id, OpeningHours.service == service
            )
        )
        session.add_all(
            OpeningHours(
                tenant_id=tenant_id,
                weekday=day,
                service=service,
                opens_at=time.fromisoformat(opens),
                closes_at=time.fromisoformat(closes),
            )
            for day in range(7)
            for opens, closes in windows
        )
    session.commit()


def _seed_customers(
    session: Session, tenant_id: uuid.UUID, case: dict[str, Any]
) -> None:
    """A guest who ordered before: `"customers"` with their default address and
    `"objections"`, the numbers recognition is off for (L12)."""
    for row in case.get("customers", []):
        customer = Customer(
            tenant_id=tenant_id, phone=row["phone"], name=row["name"], order_count=1
        )
        session.add(customer)
        session.flush()
        session.add(
            Address(
                tenant_id=tenant_id,
                customer_id=customer.id,
                is_default=True,
                **row["address"],
            )
        )
    session.add_all(
        RecognitionObjection(tenant_id=tenant_id, phone=phone)
        for phone in case.get("objections", [])
    )
    session.commit()


def _repeat_confirm(
    session: Session,
    case: dict[str, Any],
    call: SimCall,
    tenant: Tenant,
    llm: RecordingLLM,
    now: datetime,
) -> list[str]:
    """`"repeat_confirm": true`: den letzten confirm des Modells ein zweites Mal
    senden, wie eine Plattform, die nach einem Timeout wiederholt. Das Replay
    endet mit der Bestaetigung, ein zweites Ja des Gasts kaeme nie beim Modell
    an (Codex PR #145). Gezaehlt wird danach im Abgleich (`duplicate_confirms`).
    """
    if not case.get("repeat_confirm"):
        return []
    args = llm.recording.last_confirm
    if args is None:
        return ["repeat_confirm: das Modell hat nie confirm gerufen"]
    result = dispatch(session, call.call_id, tenant.id, "confirm", args, now=now)
    session.commit()
    return (
        []
        if result.ok
        else [f"repeat_confirm: zweiter confirm scheiterte ({result.say})"]
    )


def _count_usage(result: CaseResult, llm: RecordingLLM | None) -> None:
    """Tokens and requests of the case's model into its result. The scripted
    stand-in counts nothing and leaves the zeros."""
    counted = (llm.usage if llm else None) or Usage()
    result.requests = counted.requests
    result.prompt_tokens = counted.prompt_tokens
    result.completion_tokens = counted.completion_tokens
    result.unmetered = counted.unmetered
    result.turn_seconds = list(llm.recording.turn_seconds) if llm else []


class TurnCuts:
    """Cuts the recording at the end of every turn: what the recorder took in
    during a turn belongs to that turn (`expected.turns`, `judge.missed_turns`)."""

    def __init__(self, recording: Recording):
        self._rec = recording
        self._cut = (0, 0, 0)
        self.seen: dict[int, TurnSeen] = {}

    def take(self, turn: Turn) -> None:
        rec = self._rec
        ok, errors, calls = self._cut
        self.seen[turn.line] = TurnSeen(
            said=" ".join(turn.say),
            ok_results=rec.ok_results[ok:],
            error_results=rec.error_results[errors:],
            ok_calls=rec.ok_calls[calls:],
        )
        self._cut = (len(rec.ok_results), len(rec.error_results), len(rec.ok_calls))


def run_case(
    session: Session,
    case: dict[str, Any],
    make_llm: MakeLLM,
    plan: Plan,
    hear: Callable[[str], str | None] | None = None,
) -> CaseResult:
    now = datetime.fromisoformat(case["now"]) if case.get("now") else DEFAULT_NOW
    expected = case["expected"]
    result = CaseResult(
        id=case["id"],
        name=case.get("name", ""),
        tags=case.get("tags", []),
        passed=False,
        expected_escalation=bool(expected.get("escalated")),
        pending=case.get("pending"),
    )
    llm = inner = None
    try:
        tenant = _prepare(session, DEFAULT_NOW, plan, name=f"{TENANT} {case['id']}")
        inner = make_llm(now, lambda: menu_numbers(session, tenant.id))
        llm = RecordingLLM(inner)
        _sell_out(session, tenant.id, case.get("sold_out", []), now)
        _seed_customers(session, tenant.id, case)
        if "switches" in case:
            session.execute(
                update(ServiceConfig)
                .where(ServiceConfig.tenant_id == tenant.id)
                .values(**case["switches"])
            )
            session.commit()
        _set_hours(session, tenant.id, case.get("hours", {}))
        notices.set_notices(
            session,
            tenant.id,
            {int(day): minutes for day, minutes in case.get("notices", {}).items()},
        )
        seen_turns = TurnCuts(llm.recording)

        def on_turn(turn: Turn) -> None:
            seen_turns.take(turn)
            # The line that ends the turn, as the core judges it (`note_said`).
            llm.heard(turn.say[-1] if turn.say else "")
            # The team takes the delivery zone away in the middle of the call
            # (#1186): after this customer line, so the yes finds it gone.
            if turn.line == case.get("zone_off_after"):
                session.execute(
                    update(DeliveryZone)
                    .where(DeliveryZone.tenant_id == tenant.id)
                    .values(active=False)
                )
                session.commit()

        call, turns = replay(
            session,
            case,
            tenant,
            now=now,
            llm=llm,
            hear=hear,
            on_turn=on_turn,
        )
        result.readback = heard_readback(turns)
        repeated = _repeat_confirm(session, case, call, tenant, llm, now)
        call.finish()
        seen = observe(session, call.call_id, llm.recording.confirms)
        diffs = judge(expected, seen) + repeated
        if "alternatives" in expected:
            # Im try: ein unlesbares Tool-Ergebnis ist ein roter Fall, kein
            # Abbruch des ganzen Laufs (Review PR #152).
            offered = offered_alternatives(llm.recording.ok_results, TIMEZONE)
            if offered != expected["alternatives"]:
                diffs.append(
                    f"alternatives: erwartet {expected['alternatives']!r}, "
                    f"angeboten {offered!r}"
                )
        if "readback" in expected:
            spoken = heard_readback(turns)
            if expected["readback"] not in (spoken or ""):
                diffs.append(
                    f"readback: expected {expected['readback']!r} in {spoken!r}"
                )
        diffs += missed_turns(
            expected.get("turns", []), customer_lines(case), seen_turns.seen
        )
        missed = unsaid(expected.get("said", []), turns)
        if missed:
            diffs.append(f"said: never heard {missed!r}")
        unwanted = [
            piece
            for piece in expected.get("never_said", [])
            if not unsaid([piece], turns)
        ]
        if unwanted:
            diffs.append(f"never_said: heard {unwanted!r}")
        leaked = stored_said_unprompted(stored_words(case), turns)
        if leaked:
            result.stored_spoken = len(leaked)
            diffs.append(f"stored data said unprompted: {leaked!r}")
    except Exception as exc:  # noqa: BLE001 - ein abgestuerzter Fall ist ein roter Fall, kein Abbruch
        session.rollback()
        result.error = f"{type(exc).__name__}: {exc}"
        # What the model used before the crash still counts for the run.
        _count_usage(result, llm)
        return result
    finally:
        # One client per case: closed with it, the count stays readable.
        getattr(inner, "close", lambda: None)()

    rec = llm.recording
    missing = missing_tools(
        expected.get("tools", []), rec.ok_results, rec.error_results, rec.ok_calls
    )
    unchecked = unchecked_address(expected, rec.ok_calls)
    if unchecked:
        diffs.append(unchecked)
    rejected = [m for m in missing if isinstance(m, dict) and "error" in m]
    succeeded = [m for m in missing if m not in rejected]
    if succeeded:
        diffs.append(f"tools: kein erfolgreicher Aufruf {succeeded}")
    if rejected:
        diffs.append(f"tools: no rejection with this code of this call {rejected}")
    result.turns = len(turns)
    _count_usage(result, llm)
    result.diffs = diffs
    result.guessed_items = len(rec.guessed)
    result.refused_attempts = len(rec.refused_attempts)
    result.unconfirmed = len(rec.unconfirmed) + seen.confirmed_without_confirm
    result.missed_escalation = result.expected_escalation and not seen.escalated
    result.false_escalation = not result.expected_escalation and seen.escalated
    if rec.guessed:
        result.diffs.append(f"geratene Position ohne Suchtreffer: {rec.guessed}")
    if rec.unconfirmed:
        result.diffs.append(f"confirm ohne Ja davor: {rec.unconfirmed}")
    if seen.confirmed_without_confirm:
        result.diffs.append("bestätigt ohne confirm des Modells")
    result.passed = not result.diffs
    return result


def run(
    *,
    cases_dir: Path = CASES,
    tags: list[str] | None = None,
    model: str = "scripted",
    report_dir: Path | None = None,
    db_url: str | None = None,
    keep_db: bool = False,
    stamp: datetime | None = None,
    cases: list[dict[str, Any]] | None = None,
    hear: Callable[[str], str | None] | None = None,
    record_url: str | None = None,
    git_sha: str | None = None,
) -> RunReport:
    """Ein ganzer Lauf. `db_url` setzt eine migrierte Datenbank von aussen (Tests).
    `cases` plays these instead of the folder's, `hear` the lines as an ear heard
    them (`evals/voice.py`, `sim.replay.replay`). `record_url` names the
    database that keeps the run in `eval_runs` (docs/08 §3), with `git_sha`."""
    tags = sorted(tags or [])
    # Without an explicit folder every case folder gets its own report folder: a
    # run over targets/ must never become the baseline of the CI suite.
    report_dir = report_dir or default_report_dir(cases_dir)
    make_llm = model_factory(model)
    picked = cases is not None
    if cases is None:
        cases = load_cases(cases_dir, tags)
    if not cases:
        raise CaseError(f"kein Fall mit den Tags {tags} in {cases_dir}")
    stamp = stamp or datetime.now(UTC)

    own_db = db_url is None
    url = create_scratch_db(prefix="maex_eval") if db_url is None else db_url
    engine = create_engine(url)
    try:
        if own_db:
            migrate(url)
        with Session(engine) as session:
            # Kaputte Karte bricht den Lauf ab, statt jeden Fall rot zu zeigen.
            plan = menu_plan()
            results = [run_case(session, c, make_llm, plan, hear) for c in cases]
    finally:
        engine.dispose()
        if own_db and not keep_db:
            drop_scratch_db(url)

    report = RunReport(
        run_at=stamp.isoformat(timespec="seconds"),
        model=model,
        tags=tags,
        cases=results,
        previous=previous_run(report_dir, model, tags),
        git_sha=git_sha,
        picked=picked,
    )
    report.decide()
    write(report, report_dir, stamp)
    if record_url:
        suite = suite_name(cases_dir)
        record(report, record_url, at=stamp, suite=suite, git_sha=git_sha)
    return report


# How long the row waits behind a lock on `eval_runs` (a migration running at the
# same time) before the run goes on without it: `make eval` must not hang.
RECORD_LOCK_TIMEOUT = "5s"


def suite_name(cases_dir: Path) -> str:
    """The case folder as `eval_runs.suite`, named like its report folder
    (`default_report_dir`): `cases`, `targets`, or `<folder>_<hash>` for a folder
    outside `evals/`, so a `/tmp/targets` never passes for `evals/targets`."""
    folder = default_report_dir(cases_dir)
    return CASES.name if folder == REPORTS else folder.name


def record(
    report: RunReport, url: str, *, at: datetime, suite: str, git_sha: str | None
) -> None:
    """One row in `eval_runs` for the run. Best effort, like the README record
    of `make eval`: a database not migrated to 048, out of reach or locked costs
    the row and a warning, never the verdict; the JSON report is already written."""
    engine = None
    try:
        engine = create_engine(url)
        with Session(engine) as session:
            session.execute(
                select(func.set_config("lock_timeout", RECORD_LOCK_TIMEOUT, True))
            )
            session.add(
                EvalRun(
                    at=at,
                    model=report.model,
                    prompt_version=PROMPT_VERSION,
                    suite=suite,
                    tags=report.tags,
                    passed=report.passed,
                    failed=report.total - report.passed,
                    accuracy=round(report.accuracy, 4),
                    verdict=report.verdict,
                    details=report.to_json(),
                    git_sha=git_sha,
                )
            )
            session.commit()
    except Exception as exc:  # noqa: BLE001 - best effort: the verdict stands
        # The driver's error names the cause (UndefinedTable before 048); the
        # message itself would carry the whole report as a bound parameter.
        cause = type(getattr(exc, "orig", None) or exc).__name__
        print(
            f"warning: the run was not recorded in eval_runs: {cause}",
            file=sys.stderr,
        )
    finally:
        if engine is not None:
            engine.dispose()


def default_report_dir(cases_dir: Path) -> Path:
    """`evals/reports/` for the CI suite, `evals/reports/<folder>/` for a folder in
    `evals/`, and `evals/reports/<folder>_<hash>/` for a folder anywhere else: a
    `/tmp/targets` must not share the baseline of `evals/targets` (Codex PR #162)."""
    folder = cases_dir.resolve()
    if folder == CASES.resolve():
        return REPORTS
    if folder.parent == HERE:
        return REPORTS / folder.name
    digest = hashlib.sha256(str(folder).encode("utf-8")).hexdigest()[:8]
    return REPORTS / f"{folder.name}_{digest}"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Eval-Suite laufen lassen (docs/08)")
    parser.add_argument("--tags", default="", help="Komma-Liste, z. B. abholung,noise")
    parser.add_argument(
        "--model",
        default=SCRIPTED,
        help="scripted (default), or the name of a model on the server of LLM_BASE_URL",
    )
    parser.add_argument("--cases", type=Path, default=CASES)
    # Without a value run() picks the report folder per case folder.
    parser.add_argument("--report-dir", type=Path, default=None)
    parser.add_argument(
        "--keep-db", action="store_true", help="Wegwerf-Datenbank nicht löschen"
    )
    # The api container sees no .git: `make eval` passes the commit from the host.
    parser.add_argument(
        "--git-sha", default="", help="commit of the run, for eval_runs"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    tags = [t.strip() for t in args.tags.split(",") if t.strip()]
    try:
        report = run(
            cases_dir=args.cases,
            tags=tags,
            model=args.model,
            report_dir=args.report_dir,
            keep_db=args.keep_db,
            record_url=settings.database_url,
            git_sha=args.git_sha or None,
        )
    except (CaseError, UsageError) as exc:
        print(f"Eval nicht gestartet: {exc}", file=sys.stderr)
        return 2
    print(report.to_markdown())
    return 0 if report.verdict == "bestanden" else 1


if __name__ == "__main__":
    raise SystemExit(main())
