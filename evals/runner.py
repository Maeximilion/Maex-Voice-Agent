#!/usr/bin/env python3
"""Eval runner: every case from `evals/cases/` as a call, checked against the database state (docs/08 §3).

For every case:
  1. fresh call in the conversation core (sim/replay.py, like the text phone)
  2. feed in the customer sentences in order
  3. tool calls against the real domain logic on a throwaway database
  4. read the final state from the database, not from the model text (evals/judge.py)
  5. compare with `expected`, record hard metrics (evals/recorder.py)
Afterwards a report as JSON and Markdown in `evals/reports/` (evals/report.py).

Usage:

    make eval                          # all cases, in the API container
    make eval TAGS=abholung,noise      # only cases with one of these tags
    python -m evals.runner --model scripted --keep-db

Exit code: 0 passed · 1 failed (hard metric violated or accuracy below the
last run) · 2 case or invocation broken.

The database is a separate, freshly migrated one per run (evals/scratch_db.py),
with a tenant of its own per case and the eval menu from `evals/menu/` (test
data per docs/14).
The run never touches development or production data.

Dependencies: only the project itself (database from DATABASE_URL).
"""

import argparse
import hashlib
import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, update
from sqlalchemy.orm import Session

from api.agent.dispatch import dispatch
from api.agent.llm import LLMClient
from api.core.time import business_day, business_day_bounds_utc
from api.domain.menu.importer import apply, parse
from api.models import MenuItem
from evals.judge import (
    CaseError,
    judge,
    missing_tools,
    observe,
    offered_alternatives,
    unchecked_address,
    validate_case,
)
from evals.recorder import RecordingLLM
from evals.report import CaseResult, RunReport, previous_run, write
from evals.scratch_db import create_scratch_db, drop_scratch_db, migrate
from scripts.import_menu import read_files
from scripts.seed import seed
from sim.replay import customer_lines, replay
from sim.scripted_llm import ScriptedLLM
from sim.session import resolve_tenant

HERE = Path(__file__).resolve().parent
CASES = HERE / "cases"
MENU = HERE / "menu"
REPORTS = HERE / "reports"
TENANT = "Evalbetrieb"
TIMEZONE = "Europe/Berlin"
# A Tuesday in the evening window: pickup and reservation open. A case can
# set a time of its own with "now" (closing time, change of day).
DEFAULT_NOW = datetime.fromisoformat("2026-09-15T18:00:00+02:00")
MODELS = ("scripted",)


class UsageError(ValueError):
    """Invocation not executable, for instance a model that does not exist yet."""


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
    # Across all cases, before the tag filter: two files with the same id and
    # different tags would otherwise be one case or the other depending on the
    # filter - and the regression rule would compare apples with oranges.
    ids = [c["id"] for c in cases]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        raise CaseError(f"doppelte Fall-id: {duplicates}")
    return [c for c in cases if not tags or set(tags) & set(c.get("tags", []))]


def model_factory(model: str) -> Callable[[datetime], LLMClient]:
    if model == "scripted":
        return lambda now: ScriptedLLM(now=now, timezone=TIMEZONE)
    # A real model comes with T-2.4 (agent/llm.py); until then no silent
    # fallback to the script, otherwise a model comparison would compare the
    # script with itself.
    raise UsageError(f"Modell '{model}' gibt es noch nicht (kommt mit T-2.4)")


def menu_plan():
    """Read and check the eval menu once; per case it is only applied."""
    plan = parse(read_files(MENU))
    if not plan.ok:
        raise CaseError(f"Evalkarte evals/menu/ ungültig: {plan.errors}")
    return plan


def _prepare(session: Session, now: datetime, plan, name: str = TENANT):
    """Tenant with opening hours, capacity and eval menu.

    One of its own per case: otherwise earlier cases fill the capacity of a slot,
    count up the pickup code or leave callbacks open, and whether a case is green
    would depend on order and tag filter (docs/08 §3 step 1).
    """
    seed(session, tenant_name=name, timezone=TIMEZONE)
    tenant = resolve_tenant(session, name)
    apply(session, tenant.id, plan, now=now)
    return tenant


def _end_of_business_day(now: datetime) -> datetime:
    """End of the business day `now` belongs to (core/time: day from 05:00)."""
    day = business_day(now, TIMEZONE)
    return business_day_bounds_utc(day, TIMEZONE)[1]


def _sell_out(session: Session, tenant_id, numbers: list[str], now: datetime) -> None:
    """ "Heute aus" as on the tablet (T-4.8): until the end of the business day (05:00).

    The eval menu in the import format knows no daily state, so the case sets it
    itself (`"sold_out": ["48"]`). An unknown number is a broken case, not a
    silent nothing.
    """
    if not numbers:
        return
    changed = session.execute(
        update(MenuItem)
        .where(MenuItem.tenant_id == tenant_id, MenuItem.number.in_(numbers))
        .values(sold_out_until=_end_of_business_day(now))
    ).rowcount
    if changed != len(set(numbers)):
        raise CaseError(
            f"sold_out {numbers}: nicht jede Nummer steht auf der Evalkarte"
        )
    session.commit()


def _repeat_confirm(session: Session, case, call, tenant, llm, now) -> list[str]:
    """`"repeat_confirm": true`: send the model's last confirm a second time,
    like a platform that retries after a timeout. The replay ends with the
    confirmation, a second yes from the guest would never reach the model (Codex
    PR #145). The count happens afterwards in the comparison (`duplicate_confirms`).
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


def run_case(session: Session, case: dict[str, Any], make_llm, plan) -> CaseResult:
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
    llm = RecordingLLM(make_llm(now))
    try:
        tenant = _prepare(session, DEFAULT_NOW, plan, name=f"{TENANT} {case['id']}")
        _sell_out(session, tenant.id, case.get("sold_out", []), now)
        call, turns = replay(session, case, tenant, now=now, llm=llm)
        repeated = _repeat_confirm(session, case, call, tenant, llm, now)
        call.finish()
        seen = observe(session, call.call_id, llm.recording.confirms)
        diffs = judge(expected, seen) + repeated
        if "alternatives" in expected:
            # Inside the try: an unreadable tool result is a red case, not an
            # abort of the whole run (review PR #152).
            offered = offered_alternatives(llm.recording.ok_results, TIMEZONE)
            if offered != expected["alternatives"]:
                diffs.append(
                    f"alternatives: erwartet {expected['alternatives']!r}, "
                    f"angeboten {offered!r}"
                )
    except Exception as exc:  # noqa: BLE001 - a crashed case is a red case, not an abort
        session.rollback()
        result.error = f"{type(exc).__name__}: {exc}"
        return result

    rec = llm.recording
    missing = missing_tools(
        expected.get("tools", []), rec.ok_results, rec.error_results
    )
    unchecked = unchecked_address(expected, rec.ok_calls)
    if unchecked:
        diffs.append(unchecked)
    rejected = [m for m in missing if isinstance(m, dict) and "error" in m]
    succeeded = [m for m in missing if m not in rejected]
    if succeeded:
        diffs.append(f"tools: kein erfolgreicher Aufruf {succeeded}")
    if rejected:
        diffs.append(f"tools: keine Ablehnung mit diesem Code {rejected}")
    result.turns = len(turns)
    result.diffs = diffs
    result.guessed_items = len(rec.guessed)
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
) -> RunReport:
    """One whole run. `db_url` sets a migrated database from outside (tests)."""
    tags = sorted(tags or [])
    # Without an explicit folder every case folder gets its own report folder: a
    # run over targets/ must never become the baseline of the CI suite.
    report_dir = report_dir or default_report_dir(cases_dir)
    make_llm = model_factory(model)
    cases = load_cases(cases_dir, tags)
    if not cases:
        raise CaseError(f"kein Fall mit den Tags {tags} in {cases_dir}")
    stamp = stamp or datetime.now(UTC)

    own_db = db_url is None
    if own_db:
        db_url = create_scratch_db(prefix="maex_eval")
    engine = create_engine(db_url)
    try:
        if own_db:
            migrate(db_url)
        with Session(engine) as session:
            # A broken menu aborts the run instead of showing every case red.
            plan = menu_plan()
            results = [run_case(session, c, make_llm, plan) for c in cases]
    finally:
        engine.dispose()
        if own_db and not keep_db:
            drop_scratch_db(db_url)

    report = RunReport(
        run_at=stamp.isoformat(timespec="seconds"),
        model=model,
        tags=tags,
        cases=results,
        previous=previous_run(report_dir, model, tags),
    )
    report.decide()
    write(report, report_dir, stamp)
    return report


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
    parser.add_argument("--model", default="scripted", help=f"eines von {MODELS}")
    parser.add_argument("--cases", type=Path, default=CASES)
    # Without a value run() picks the report folder per case folder.
    parser.add_argument("--report-dir", type=Path, default=None)
    parser.add_argument(
        "--keep-db", action="store_true", help="Wegwerf-Datenbank nicht löschen"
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
        )
    except (CaseError, UsageError) as exc:
        print(f"Eval nicht gestartet: {exc}", file=sys.stderr)
        return 2
    print(report.to_markdown())
    return 0 if report.verdict == "bestanden" else 1


if __name__ == "__main__":
    raise SystemExit(main())
