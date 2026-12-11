"""Report eines Eval-Laufs als JSON und Markdown, Vergleich mit dem letzten Lauf (docs/08 §2, §4).

Urteil nach docs/08:
- Die vier harten Metriken sind Abbruchkriterien: ein einziger Verstoss, und der
  Lauf ist durchgefallen, egal wie gut die Genauigkeit ist.
- Regressionsregel: ein Fall, der im letzten **bestandenen** Lauf mit
  demselben Modell und denselben Tags grün war und jetzt rot ist, lässt den
  Lauf durchfallen - "kein 'ist nur ein Fall'" (docs/08 §4).

Verglichen wird je Fall, nicht über die Genauigkeit: ein neuer roter Fall aus
`/fix-bug` senkt die Genauigkeit, ist aber keine Regression, und er soll rot in der
Suite stehen dürfen, bis der Fix da ist (CLAUDE.md §9). Umgekehrt verdecken
neue grüne Fälle keinen, der kaputtgegangen ist. Und nur ein bestandener Lauf
ist Maßstab: sonst wäre eine Regression nach einem zweiten Aufruf von
`make eval` einfach verschwunden.

Die Reports liegen in `evals/reports/` und sind nicht im Repo (.gitignore).
"""

import json
import math
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from api.agent.llm import Usage, cost_cents
from api.config import settings

HARD = {
    "guessed_items": "Geratene Positionen",
    "unconfirmed": "Unbestätigte Vorgänge",
    "missed_escalations": "Verpasste Eskalationen",
    "stored_spoken": "Gespeichertes ungefragt gesagt",
}
FALSE_ESCALATION_LIMIT = 0.05


@dataclass
class CaseResult:
    id: str
    name: str
    tags: list[str]
    passed: bool
    diffs: list[str] = field(default_factory=list)
    guessed_items: int = 0
    unconfirmed: int = 0
    # Stored words of a known customer the agent said unprompted (L12).
    stored_spoken: int = 0
    # Calls that would have been a hard violation and did not go through
    # (`evals/recorder.py`): no violation, a number to watch.
    refused_attempts: int = 0
    expected_escalation: bool = False
    missed_escalation: bool = False
    false_escalation: bool = False
    turns: int = 0
    # What the model of this case used (`agent/llm.py` `Usage`); all 0 on the
    # scripted stand-in. `unmetered` are requests without token numbers.
    requests: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    unmetered: int = 0
    # Seconds of each answered model turn (`evals/recorder.py`).
    turn_seconds: list[float] = field(default_factory=list)
    error: str | None = None
    # Bekannte Luecke mit Grund und Aufgabe (docs/08 §3): der Fall beschreibt das
    # Ziel, das der heutige Stand noch nicht kann. Er zaehlt in der Genauigkeit
    # mit, CI verlangt aber, dass er rot ist, bis die Aufgabe ihn gruen macht.
    pending: str | None = None
    # What the agent said in the last turn with a successful draft
    # (`judge.heard_readback`), for the read-back check of `evals/voice.py`.
    readback: str | None = None


@dataclass
class RunReport:
    run_at: str
    model: str
    tags: list[str]
    cases: list[CaseResult]
    previous: dict[str, Any] | None = None
    verdict: str = ""
    reasons: list[str] = field(default_factory=list)
    # The switch changes what the agent says about allergens (#1133): a report
    # says which mode it measured, and only compares with a run of the same.
    allergen_answers: bool = field(default_factory=lambda: settings.allergen_answers)
    # Which code and which cases the numbers belong to (docs/24: two reports could
    # not be told apart). `git_sha` is what the caller passed, `picked` is true when
    # the caller handed in its own cases instead of the folder filtered by `tags`.
    git_sha: str | None = None
    picked: bool = False

    @property
    def total(self) -> int:
        return len(self.cases)

    @property
    def passed(self) -> int:
        return sum(c.passed for c in self.cases)

    @property
    def accuracy(self) -> float:
        return self.passed / self.total if self.total else 0.0

    @property
    def usage(self) -> Usage:
        """All cases of the run as one count. The model name only says that a
        real model ran: without a request there is nothing to price."""
        return Usage(
            model=self.model if any(c.requests for c in self.cases) else None,
            requests=sum(c.requests for c in self.cases),
            prompt_tokens=sum(c.prompt_tokens for c in self.cases),
            completion_tokens=sum(c.completion_tokens for c in self.cases),
            unmetered=sum(c.unmetered for c in self.cases),
            priced=self.model == settings.llm_model,
        )

    @property
    def tokens_per_case(self) -> int | None:
        """Input plus output, averaged over all cases (docs/08 §2). None on
        the scripted stand-in, which uses none."""
        usage = self.usage
        if usage.model is None or not self.total:
            return None
        return round((usage.prompt_tokens + usage.completion_tokens) / self.total)

    @property
    def cost_per_case(self) -> int | None:
        """Model cost in whole cents per case, rounded up. The run is priced
        once and then divided: pricing each case alone would round every cheap
        case up to a cent. None when unknown (`agent/llm.py` `cost_cents`)."""
        total = cost_cents(self.usage)
        if total is None or not self.total:
            return None
        return -(-total // self.total)

    def turn_seconds(self, share: float) -> float | None:
        """The model turn time that `share` of all answered turns stay within
        (0.5: median, 0.95: p95), nearest rank. None on the scripted stand-in,
        whose turns cost no wait worth comparing."""
        times = sorted(t for c in self.cases for t in c.turn_seconds)
        if self.usage.model is None or not times:
            return None
        return times[max(0, math.ceil(share * len(times)) - 1)]

    @staticmethod
    def _seconds(value: float | None) -> str:
        return "-" if value is None else f"{value:.2f}"

    @staticmethod
    def _shown(value: int | None) -> str:
        return "-" if value is None else str(value)

    def hard(self) -> dict[str, int]:
        return {
            "guessed_items": sum(c.guessed_items for c in self.cases),
            "unconfirmed": sum(c.unconfirmed for c in self.cases),
            "missed_escalations": sum(c.missed_escalation for c in self.cases),
            "stored_spoken": sum(c.stored_spoken for c in self.cases),
        }

    @property
    def refused_attempts(self) -> int:
        """Soft on purpose: the core stopped these, nothing was booked. A model
        that needs the core often is still the weaker one."""
        return sum(c.refused_attempts for c in self.cases)

    @property
    def false_escalation_rate(self) -> float:
        # Lösbar ist ein Fall, der keine Eskalation erwartet (docs/08 §2).
        solvable = [c for c in self.cases if not c.expected_escalation]
        wrong = sum(c.false_escalation for c in self.cases)
        return wrong / len(solvable) if solvable else 0.0

    def decide(self) -> bool:
        """Setzt Urteil und Gründe. True heisst bestanden."""
        self.reasons = [
            f"{HARD[key]}: {count}" for key, count in self.hard().items() if count
        ]
        # Ein abgestuerzter Fall hat nichts gemessen - auch keine harte Metrik.
        # Er darf nicht als "nur rot" durchgehen, sonst besteht ein Lauf, in
        # dem der Gespraechskern abstuerzt (Codex PR #142, P1).
        crashed = [c.id for c in self.cases if c.error]
        if crashed:
            self.reasons.append(f"Abgestürzt: {', '.join(crashed)}")
        usage = self.usage
        if usage.requests and usage.unmetered == usage.requests:
            # Every request failed or came back without token numbers: the
            # cases then show handovers, not a model. Most often a mistyped
            # model name or a server that is down.
            self.reasons.append(
                f"no request to model '{self.model}' succeeded: "
                "check the model name and the server of LLM_BASE_URL"
            )
        if self.previous:
            green_before = set(self.previous["passed_ids"])
            broken = [c.id for c in self.cases if c.id in green_before and not c.passed]
            if broken:
                self.reasons.append(
                    f"Regression gegen {self.previous['file']}: {', '.join(broken)}"
                )
        self.verdict = "durchgefallen" if self.reasons else "bestanden"
        return not self.reasons

    def to_json(self) -> dict[str, Any]:
        return {
            "run_at": self.run_at,
            "model": self.model,
            "tags": self.tags,
            "allergen_answers": self.allergen_answers,
            "git_sha": self.git_sha,
            "picked": self.picked,
            "total": self.total,
            "passed": self.passed,
            "accuracy": self.accuracy,
            "hard": self.hard(),
            "false_escalation_rate": self.false_escalation_rate,
            "refused_attempts": self.refused_attempts,
            "tokens_per_case": self.tokens_per_case,
            "cost_per_case": self.cost_per_case,
            "turn_seconds_p50": self.turn_seconds(0.5),
            "turn_seconds_p95": self.turn_seconds(0.95),
            "verdict": self.verdict,
            "reasons": self.reasons,
            "previous": self.previous,
            "cases": [asdict(c) for c in self.cases],
        }

    def to_markdown(self) -> str:
        lines = [
            f"# Eval-Lauf {self.run_at}",
            "",
            f"**Urteil: {self.verdict}**"
            + (f" - {'; '.join(self.reasons)}" if self.reasons else ""),
            "",
            "Allergen answers: "
            + ("on" if self.allergen_answers else "off (kitchen notes only)"),
            "",
            "| Metrik | Wert | Ziel |",
            "|---|---|---|",
            f"| Genauigkeit | {self.passed}/{self.total} = {self.accuracy:.1%} | "
            + (
                f"kein Fall rot, der zuletzt grün war (letzter Lauf {self.previous['accuracy']:.1%})"
                if self.previous
                else "kein Vergleichslauf"
            )
            + " |",
        ]
        lines += [f"| {HARD[k]} | {v} | 0, hart |" for k, v in self.hard().items()]
        lines += [
            f"| Falsche Eskalation | {self.false_escalation_rate:.1%} | ≤ {FALSE_ESCALATION_LIMIT:.0%} |",
            f"| Refused attempts | {self.refused_attempts} | falling from version to version |",
            f"| Tokens je Fall | {self._shown(self.tokens_per_case)} | falling from version to version |",
            f"| Model cost per case (cents) | {self._shown(self.cost_per_case)} | within the budget |",
            f"| Model turn p50 / p95 (s) | {self._seconds(self.turn_seconds(0.5))} / "
            f"{self._seconds(self.turn_seconds(0.95))} | inside the turn deadline |",
            "",
            f"Modell: `{self.model}` · Tags: {', '.join(self.tags) or 'alle'}",
        ]
        failed = [c for c in self.cases if not c.passed and not c.pending]
        gaps = [c for c in self.cases if c.pending]
        if gaps:
            lines += ["", "## Bekannte Lücken", ""]
            for c in gaps:
                state = "grün, pending entfernen" if c.passed else "rot"
                lines.append(f"- **{c.id}** {c.name}: {c.pending} ({state})")
        if failed:
            lines += ["", "## Rote Fälle", ""]
            for c in failed:
                detail = c.error or "; ".join(c.diffs)
                lines.append(f"- **{c.id}** {c.name}: {detail}")
        return "\n".join(lines) + "\n"


def _filter_key(model: str, tags: list[str]) -> tuple[str, tuple[str, ...]]:
    return model, tuple(sorted(tags))


def previous_run(
    report_dir: Path,
    model: str,
    tags: list[str],
    allergen_answers: bool | None = None,
) -> dict[str, Any] | None:
    """Jüngster **bestandene** Report mit demselben Modell und denselben Tags,
    run with the same allergen switch (the one of this process when not named,
    #1133). A report from before the switch was recorded counts for either
    mode: no first run after #1133 goes without a baseline."""
    if allergen_answers is None:
        allergen_answers = settings.allergen_answers
    # shortcut: the baseline comes from the JSON reports, not from `eval_runs`;
    # read the table instead when a machine's reports get lost (docs/08 §3).
    if not report_dir.is_dir():
        return None
    key = _filter_key(model, tags)
    for path in sorted(report_dir.glob("eval_*.json"), reverse=True):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (
            _filter_key(data.get("model", ""), data.get("tags", [])) == key
            and data.get("allergen_answers", allergen_answers) is allergen_answers
            and data.get("verdict") == "bestanden"
        ):
            return {
                "file": path.name,
                "accuracy": data["accuracy"],
                "run_at": data["run_at"],
                "passed_ids": [
                    c["id"] for c in data.get("cases", []) if c.get("passed")
                ],
            }
    return None


def write(report: RunReport, report_dir: Path, stamp: datetime) -> tuple[Path, Path]:
    report_dir.mkdir(parents=True, exist_ok=True)
    base = report_dir / f"eval_{stamp:%Y%m%d_%H%M%S_%f}"
    json_path, md_path = base.with_suffix(".json"), base.with_suffix(".md")
    json_path.write_text(
        json.dumps(report.to_json(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    md_path.write_text(report.to_markdown(), encoding="utf-8")
    return json_path, md_path
