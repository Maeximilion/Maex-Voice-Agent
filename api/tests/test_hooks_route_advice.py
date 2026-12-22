"""`.claude/hooks/route_advice.sh`: advice only, never a block.

The hook compares the session's model and effort with the Model Routing table in
CLAUDE.md. Needs bash and jq; under `make test` (api container) the tests are skipped,
in CI a missing tool is a failure.
"""

import json
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

from api.tests.test_scripts_backup import BASH

HOOK = Path(__file__).resolve().parents[2] / ".claude" / "hooks" / "route_advice.sh"
HOOKS_PROMPT = "Check the hooks and the settings of this project, please"


@pytest.fixture
def run(tmp_path, request):
    missing = "bash" if BASH is None else None if shutil.which("jq") else "jq"
    if missing:
        if os.environ.get("CI"):
            pytest.fail(f"route advice tests need {missing}")
        pytest.skip(f"route advice tests need {missing}")

    def _run(
        prompt,
        model="claude-sonnet-5-6",
        effort="medium",
        sid=None,
        level=None,
        lang=None,
        effort_in=None,
        **extra,
    ):
        payload = {
            "session_id": sid or request.node.name,
            "hook_event_name": "UserPromptSubmit",
            "prompt": prompt,
            "model": model,
            **extra,
        }
        if effort_in:
            payload["effort"] = effort_in
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("CLAUDE_EFFORT", "CLAUDE_CODE_EFFORT_LEVEL")
        }
        env |= {"HOME": str(tmp_path), "MSYS_NO_PATHCONV": "1"}
        if effort:
            env["CLAUDE_EFFORT"] = effort
        if level:
            env["CLAUDE_CODE_EFFORT_LEVEL"] = level
        if lang is not None:
            env = {k: v for k, v in env.items() if not k.startswith("LC_")}
            env["LANG"] = lang
        assert BASH is not None  # the module skips without bash
        out = subprocess.run(
            [BASH, str(HOOK)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            check=True,
        ).stdout
        return json.loads(out) if out.strip() else None

    return _run


def message(out):
    return out["systemMessage"]


def test_the_hook_and_the_routing_table_name_the_same_models():
    hook, table = (
        HOOK.read_text("utf-8"),
        (HOOK.parents[2] / "CLAUDE.md").read_text("utf-8"),
    )
    ids = dict(re.findall(r"\b(opus|sonnet|haiku|fable)_id=(\S+)", hook))
    assert sorted(ids) == ["fable", "haiku", "opus", "sonnet"]
    # The hook takes a Route line only with an ID that stands in backticks in CLAUDE.md.
    assert [i for i in ids.values() if f"`{i}`" not in table] == []


def test_a_security_audit_runs_at_xhigh_but_a_fix_from_one_does_not(run):
    audit = run("Run the scoped security audit of docs/09", "claude-opus-5-6", "high")
    assert "claude-opus-5-6 at effort xhigh" in message(audit)
    fix = "Fix the token finding of the security audit in api/core"
    assert run(fix, "claude-opus-5-6", "high") is None


def test_default_work_gets_opus_high(run):
    out = run(HOOKS_PROMPT)
    assert "claude-opus-5-6 at effort high" in message(out)
    assert "decision" not in out


def test_trigger_words_go_to_opus_high(run):
    out = run("Fix the migration for the delivery zone", "claude-opus-5-6", "medium")
    assert "effort high" in message(out)


def test_gui_work_gets_sonnet_medium_and_a_stronger_session_a_thread(run):
    out = run("Adjust the GUI template for the order list", "claude-opus-5-6", "high")
    assert "claude-sonnet-5-6 at effort medium" in message(out)
    assert "fresh thread" in message(out)


def test_docs_only_prompt_stays_on_sonnet_despite_hard_rule_words(run):
    prompt = "Update docs/03_DATA_MODEL.md to correct a typo in the migration section"
    assert run(prompt) is None
    out = run(prompt + " and in db/migrations/007.py", sid="code")
    assert "effort high" in message(out)


def test_pure_search_goes_to_haiku(run):
    out = run("Search the repository for every reference to route_advice")
    assert "claude-haiku-5-5 at effort medium" in message(out)
    assert run("Find and fix every caller of the hook", sid="fix") is not None


def test_short_task_is_routed_and_answers_are_not(run):
    assert "effort high" in message(run("Fix migration downgrade"))
    assert run("ok, weiter") is None


def test_slash_commands_without_their_own_check_are_routed(run):
    out = run('/fix-bug "Migration fails while upgrading the schema"')
    assert "effort high" in message(out)


def test_full_model_id_is_compared(run):
    out = run(HOOKS_PROMPT, model="claude-opus-4-6", effort="high")
    assert "claude-opus-5-6 at effort high" in message(out)
    assert run(HOOKS_PROMPT, "claude-opus-5-6[1m]", "high", sid="suffix") is None


def test_claude_code_effort_variable_is_read(run):
    out = run(
        "Fix the migration downgrade", "claude-opus-5-6", effort="", level="medium"
    )
    assert "effort medium" in message(out)


def test_unknown_effort_is_asked_about_only_for_xhigh(run):
    assert run(HOOKS_PROMPT, "claude-opus-5-6", effort="") is None
    out = run(
        "This is the third attempt to fix the migration downgrade",
        "claude-opus-5-6",
        "",
        sid="x",
    )
    assert "effort unknown" in message(out)


BRIEF = "Route: claude-sonnet-5-6 medium\nUpdate the GUI screen for the migration."


def test_route_line_that_matches_the_thread_is_silent(run):
    # The brief names "migration", which alone would ask for Opus.
    assert run(BRIEF, "claude-sonnet-5-6", "medium") is None


def test_mismatch_stops_once_then_carries_on_then_is_silent(run):
    first = run(BRIEF, "claude-opus-5-6", "xhigh")
    assert "the brief asks for claude-sonnet-5-6 at effort medium" in message(first)
    context = first["hookSpecificOutput"]["additionalContext"]
    assert "do not start the task" in context
    assert "ROUTE-MISMATCH want=claude-sonnet-5-6 medium" in context
    assert "have=claude-opus-5-6 xhigh" in context
    # The resend still on the wrong setting: no second stop, no loop.
    second = run(BRIEF, "claude-opus-5-6", "xhigh")
    assert "carry on" in second["hookSpecificOutput"]["additionalContext"]
    assert run(BRIEF, "claude-opus-5-6", "xhigh") is None


def test_switched_thread_gets_the_resent_brief_without_a_note(run):
    assert run(BRIEF, "claude-opus-5-6", "xhigh") is not None
    assert run(BRIEF, "claude-sonnet-5-6", "medium") is None


def test_route_line_is_read_after_a_wrapper_tag(run):
    out = run(f"<brief>\n{BRIEF}\n</brief>", "claude-opus-5-6", "high")
    assert "routing check" in message(out)


REMINDER = "<system-reminder>\nThe worktree was reassigned.\n</system-reminder>\n\n"
APP_BRIEF = "Background (from the session that started this one):\nDocs.\n\nTask:\n"


@pytest.mark.parametrize("reminder", ["", REMINDER, REMINDER * 2])
def test_route_line_is_read_behind_the_desktop_app_wrapper(run, reminder):
    out = run(reminder + APP_BRIEF + BRIEF, "claude-opus-5-6", "xhigh")
    context = out["hookSpecificOutput"]["additionalContext"]
    assert "ROUTE-MISMATCH want=claude-sonnet-5-6 medium" in context


def test_route_line_in_the_app_background_is_only_text(run):
    prompt = REMINDER + APP_BRIEF.replace("Docs.", BRIEF) + "Fix a typo."
    assert run(prompt, "claude-opus-5-6", "xhigh") is None


def test_a_task_line_in_the_app_background_is_no_boundary(run):
    background = "Task:\nRoute: claude-haiku-5-5 medium\nDocs."
    prompt = REMINDER + APP_BRIEF.replace("Docs.", background) + BRIEF
    assert run(prompt, "claude-sonnet-5-6", "medium") is None


def test_route_line_further_down_is_only_text(run):
    prompt = f"Update this hook, the fixture reads:\nRoute: claude-haiku-5-5 medium\n{HOOKS_PROMPT}"
    out = run(prompt, "claude-haiku-5-5", effort="")
    assert "routing advice: this prompt fits claude-opus-5-6" in message(out)


def test_a_haiku_route_runs_at_its_default_medium(run):
    brief = "Route: claude-haiku-5-5 medium\nFind every caller of confirm."
    assert run(brief, "claude-haiku-5-5", "medium") is None
    assert run(brief, "claude-haiku-5-5", effort="", sid="unknown") is None
    out = run(brief, "claude-sonnet-5-6", sid="other")
    assert "routing check" in message(out)
    context = out["hookSpecificOutput"]["additionalContext"]
    assert "ROUTE-MISMATCH want=claude-haiku-5-5 medium" in context


@pytest.mark.parametrize(
    "prompt",
    [
        "Change whether a booking should be accepted",
        "Fix how reservations are cancelled",
    ],
)
def test_booking_decisions_are_opus_work(run, prompt):
    assert "effort high" in message(run(prompt, "claude-opus-5-6", "medium"))


def test_running_tests_is_not_a_lookup(run):
    assert run("Find and run the existing tests for the GUI") is None
    out = run(
        "Find the deployment config and deploy it", "claude-opus-5-6", "high", sid="d"
    )
    assert out is None


def test_speech_to_menu_matching_is_opus_work(run):
    out = run("Fix speech-to-menu item matching", "claude-opus-5-6", "medium")
    assert "effort high" in message(out)


def test_docs_next_to_unnamed_work_takes_the_default(run):
    out = run("Update README and refactor authentication", "claude-opus-5-6", "high")
    assert out is None
    assert run("Update README with the new setup steps", sid="r") is None


@pytest.mark.parametrize(
    "prompt",
    [
        "Fix how orders are confirmed after a customer yes",
        "Change when an order becomes confirmed",
    ],
)
def test_confirmation_wording_is_opus_work(run, prompt):
    assert "effort high" in message(run(prompt, "claude-opus-5-6", "medium"))


@pytest.mark.parametrize(
    "prompt",
    [
        "Update the telephony docs with setup details",
        "Document the agent behavior in the docs",
    ],
)
def test_docs_named_after_an_area_stay_on_sonnet(run, prompt):
    assert run(prompt) is None


def test_docs_next_to_a_code_fix_take_the_default(run):
    out = run("Update README and fix authentication", "claude-opus-5-6", "high")
    assert out is None


def test_an_unknown_model_id_is_a_malformed_route(run):
    brief = "Route: claude-sonet-5-5 medium\nUpdate the GUI."
    out = run(brief, "claude-opus-5-6", "high")
    assert "Route line is not" in message(out)


def test_the_model_is_read_from_a_transcript_attachment(run, tmp_path):
    transcript = tmp_path / "t.jsonl"
    line = {
        "type": "attachment",
        "attachment": {"type": "model", "identity": {"modelId": "claude-sonnet-5-6"}},
    }
    transcript.write_text(json.dumps(line) + "\n")
    out = run(BRIEF, model="", transcript_path=str(transcript))
    assert out is None


@pytest.mark.parametrize(
    "prompt, model, effort, expected",
    [
        (
            "This is the fifth attempt to fix authentication",
            "claude-opus-5-6",
            "high",
            "xhigh",
        ),
        ("Fix the discount calculation", "claude-opus-5-6", "medium", "effort high"),
        ("Run the unit test suite", "claude-sonnet-5-6", "medium", None),
        (
            "Import the menu CSV and refactor authentication",
            "claude-opus-5-6",
            "high",
            None,
        ),
        (
            "Update the GUI labels and fix authentication",
            "claude-opus-5-6",
            "high",
            None,
        ),
        ("Read the application logs", "claude-sonnet-5-6", "medium", "haiku"),
        ("Fix README", "claude-sonnet-5-6", "medium", None),
        (
            "Don't use Fable for this gate review",
            "claude-fable-5-2",
            "high",
            "opus-5-6",
        ),
        ("Apply the requested review changes", "claude-sonnet-5-6", "medium", None),
        ("Resolve the review findings", "claude-sonnet-5-6", "medium", None),
    ],
)
def test_round_13_wording(run, prompt, model, effort, expected):
    out = run(prompt, model, effort)
    if expected is None:
        assert out is None
    else:
        assert expected in message(out)


@pytest.mark.parametrize(
    "prompt, model, effort, expected",
    [
        ("Run pytest", "claude-sonnet-5-6", "medium", None),
        (
            "Change the availability page title in the GUI",
            "claude-sonnet-5-6",
            "medium",
            None,
        ),
        (
            "This is the 13th attempt to fix authentication",
            "claude-opus-5-6",
            "high",
            "xhigh",
        ),
        ("Fix the tip calculation", "claude-opus-5-6", "medium", "effort high"),
        (
            "Change how bookings are rescheduled",
            "claude-opus-5-6",
            "medium",
            "effort high",
        ),
        (
            "Optimize authentication",
            "claude-sonnet-5-6",
            "medium",
            "opus-5-6 at effort high",
        ),
        ("Go ahead with it", "claude-sonnet-5-6", "medium", None),
    ],
)
def test_round_14_wording(run, prompt, model, effort, expected):
    out = run(prompt, model, effort)
    if expected is None:
        assert out is None
    else:
        assert expected in message(out)


def test_a_resend_reads_the_model_the_switch_stored(run):
    run("", hook_event_name="SessionStart", model="claude-opus-5-6", sid="r")
    first = run(BRIEF, model="", effort="medium", sid="r")
    assert "do not start" in first["hookSpecificOutput"]["additionalContext"]
    run(
        "",
        hook_event_name="PostModelSwitch",
        model="",
        to_model="claude-sonnet-5-6",
        sid="r",
    )
    assert run(BRIEF, model="", effort="medium", sid="r") is None


def test_a_resend_waits_for_a_slow_model_switch(run):
    run("", hook_event_name="SessionStart", model="claude-opus-5-6", sid="slow")
    run(BRIEF, model="", effort="medium", sid="slow")
    # The switch lands 1.5 s after the resend starts.
    switch = threading.Timer(
        1.5,
        run,
        args=("",),
        kwargs={
            "hook_event_name": "PostModelSwitch",
            "model": "",
            "to_model": "claude-sonnet-5-6",
            "sid": "slow",
        },
    )
    switch.start()
    try:
        assert run(BRIEF, model="", effort="medium", sid="slow") is None
    finally:
        switch.join()


@pytest.mark.parametrize("effort", ["high", "none"])
def test_a_haiku_route_needs_effort_medium(run, effort):
    brief = f"Route: claude-haiku-5-5 {effort}\nFind every caller."
    assert "Route line is not" in message(run(brief, "claude-haiku-5-5", "medium"))


def test_an_outage_banner_is_gui_work(run):
    assert run("Fix the outage banner in the GUI") is None


def test_gui_next_to_unnamed_implementation_takes_the_default(run):
    out = run("Update the GUI and implement authentication", "claude-opus-5-6", "high")
    assert out is None


def test_a_matching_brief_resets_the_retry_count(run):
    assert "do not start" in str(run(BRIEF, "claude-opus-5-6", "xhigh"))
    assert run(BRIEF, "claude-sonnet-5-6", "medium") is None
    # Moved back to the wrong setting later: a new episode stops again.
    assert "do not start" in str(run(BRIEF, "claude-opus-5-6", "xhigh"))


def test_a_mere_fable_mention_is_no_request(run):
    out = run("Mention Fable in the README", "claude-fable-5-2", "high")
    assert "claude-sonnet-5-6 at effort medium" in message(out)


@pytest.mark.parametrize(
    "prompt, extra",
    [
        ("ja", {}),
        ("/task T-1.2 start it now without further questions", {}),
        ("/done", {}),
        ("<task-notification>done</task-notification> " + HOOKS_PROMPT, {}),
        (HOOKS_PROMPT, {"agent_id": "sub1"}),
    ],
)
def test_prompts_without_a_task_are_left_alone(run, prompt, extra):
    assert run(prompt, **extra) is None


def test_matching_session_is_silent_and_advice_is_given_once(run):
    assert run(HOOKS_PROMPT, "claude-opus-5-6", "high") is None
    assert run(HOOKS_PROMPT, sid="again") is not None
    assert run(HOOKS_PROMPT, sid="again") is None


def test_a_pure_search_for_a_hard_rule_term_stays_on_haiku(run):
    out = run("Search the repository for every menu_item_id reference")
    assert "claude-haiku-5-5 at effort medium" in message(out)


@pytest.mark.parametrize(
    "prompt",
    [
        "Add tests for existing code behavior in the order list",
        "Fix the review comments on this pull request",
        "Confirm the existing GUI tests pass",
    ],
)
def test_sonnet_work_from_the_table_is_recognised(run, prompt):
    assert run(prompt) is None


def test_confirm_counts_only_with_an_order_booking_or_its_code(run):
    out = run("Change how confirm handles the order", "claude-opus-5-6", "medium")
    assert "effort high" in message(out)
    out = run("Make sure we confirm the order only after a yes", sid="order")
    assert "effort high" in message(out)


def test_a_mixed_docs_and_code_task_keeps_the_higher_setting(run):
    prompt = "Update README and domain order logic to fix the migration downgrade"
    assert "effort high" in message(run(prompt))


def test_a_python_import_is_not_a_data_import(run):
    out = run("Fix the circular import in core/config.py")
    assert "claude-opus-5-6 at effort high" in message(out)
    assert run("Run the menu import for the new register export", sid="menu") is None


@pytest.mark.parametrize(
    "brief",
    [
        "Route: claude-opus-5-6 xhgh\nUpdate the domain code.",
        "Route: claude-opus-5-6\nUpdate the domain code.",
        "Route: claude-opus-5-6 high please\nUpdate the domain code.",
        "Route: claude-opus-5-6 none\nUpdate the domain code.",
        "Route: claude-sonnet-5-6 low\nUpdate the GUI.",
        "Route: claude-sonnet-5-6 high\nUpdate the GUI.",
    ],
)
def test_a_malformed_route_line_is_reported(run, brief):
    out = run(brief, "claude-opus-5-6", "high")
    assert "Route line is not" in message(out)
    assert "Carry on" in out["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize(
    "prompt",
    [
        "Fix the delivery fee calculation",
        "Fix the reservation conflict check",
        "Update README and fix the allergen matching",
        "Find every migration and correct its downgrade",
        "ok\nFix migration downgrade",
    ],
)
def test_hard_rule_work_reaches_opus_high(run, prompt):
    assert "effort high" in message(run(prompt, "claude-opus-5-6", "medium"))


@pytest.mark.parametrize(
    "prompt",
    [
        "Fix the fallback font in the GUI template",
        "Fix the React hooks in the GUI",
    ],
)
def test_gui_words_that_look_like_hard_rules_stay_on_sonnet(run, prompt):
    assert run(prompt) is None


def test_existing_code_without_tests_is_not_sonnet_work(run):
    out = run("Refactor the existing code to fix authentication failures")
    assert "claude-opus-5-6 at effort high" in message(out)


def test_a_pasted_search_stays_a_search(run):
    search = "Search the repository for every menu_item_id reference"
    prompt = f"<pasted_content id=1>{search}</pasted_content>"
    assert "claude-haiku-5-5 at effort medium" in message(run(prompt))


def test_unknown_model_never_stops_a_routed_thread(run):
    out = run(BRIEF, model="", effort="xhigh")
    assert "not known" in message(out)
    assert "its effort is xhigh" in message(out)
    assert "Carry on" in out["hookSpecificOutput"]["additionalContext"]
    assert run(HOOKS_PROMPT, model="", sid="plain") is None


def test_unknown_model_with_the_routed_effort_is_silent(run):
    # A thread's first prompt in the desktop app: no model known, the effort took.
    assert run(REMINDER + APP_BRIEF + BRIEF, model="") is None
    out = run(
        "Route: claude-haiku-5-5 medium\nFind the seed.",
        model="",
        effort="high",
        sid="h",
    )
    assert "not known" in message(out)


def test_an_effort_only_match_clears_an_earlier_mismatch(run):
    assert run(BRIEF, "claude-opus-5-6", "xhigh", sid="s") is not None
    assert run(BRIEF, model="", sid="s") is None
    # The same route wrong again later in the session stops once more.
    again = run(BRIEF, "claude-opus-5-6", "xhigh", sid="s")
    assert "do not start" in again["hookSpecificOutput"]["additionalContext"]


def test_a_half_applied_switch_carries_on(run):
    first = run(BRIEF, "claude-opus-5-6", "xhigh")
    assert "do not start" in first["hookSpecificOutput"]["additionalContext"]
    second = run(BRIEF, "claude-sonnet-5-6", "xhigh")
    assert "carry on" in second["hookSpecificOutput"]["additionalContext"]


def test_every_advice_is_given_once_per_session(run):
    high, xhigh = (
        HOOKS_PROMPT,
        "This is the third attempt to fix the migration downgrade",
    )
    assert run(high) is not None
    assert run(xhigh) is not None
    assert run(high) is None


def test_a_draft_in_the_gui_is_not_the_confirm_step(run):
    assert run("Fix the draft badge color in the GUI") is None
    out = run("Change how a draft order expires", "claude-opus-5-6", "medium", sid="x")
    assert "effort high" in message(out)


def test_a_search_asked_as_a_question_goes_to_haiku(run):
    out = run("Can you search the repository for every menu_item_id reference?")
    assert "claude-haiku-5-5 at effort medium" in message(out)


def test_fable_asked_for_by_name_is_kept(run):
    prompt = "Perform the G1 gate review on Fable as requested"
    assert run(prompt, "claude-fable-5-2", "high") is None
    # Named but not asked for: the table decides, Fable is never recommended.
    prompt = "Fix the price rounding in domain/ordering, do not switch to Fable"
    out = run(prompt, "claude-opus-5-6", "medium", sid="opus")
    assert "claude-opus-5-6 at effort high" in message(out)
    # Withdrawn: the table decides again.
    out = run(
        "Move this GUI task off Fable and onto Sonnet",
        "claude-fable-5-2",
        "high",
        sid="off",
    )
    assert "claude-sonnet-5-6 at effort medium" in message(out)


@pytest.mark.parametrize(
    "prompt",
    [
        "Leave it on Fable and fix the price rounding",
        "Fix the price rounding with no shortcuts on Fable",
        "Use claude-fable-5-2 for the G1 gate review",
        # German prompt input: the hook reads Maxi's German prompts.
        "Bitte mit Fable das Gate G1 pruefen",
    ],
)
def test_a_fable_request_in_other_words_is_kept(run, prompt):
    assert run(prompt, "claude-fable-5-2", "high") is None


@pytest.mark.parametrize(
    "prompt",
    [
        "Fix transfer_to_team when the team is busy",
        "Calls are not transferred to the team anymore, fix it",
    ],
)
def test_call_transfer_wording_stays_opus_work(run, prompt):
    assert "effort high" in message(run(prompt, "claude-opus-5-6", "medium"))


def test_transfer_counts_only_for_a_call(run):
    assert run("Fix file transfer progress in the GUI") is None
    out = run(
        "Fix the call transfer to the team phone", "claude-opus-5-6", "medium", sid="c"
    )
    assert "effort high" in message(out)


def test_a_route_line_without_a_space_after_the_colon_is_read(run):
    brief = "Route:claude-sonnet-5-6 medium\nUpdate the GUI screen."
    assert run(brief, "claude-sonnet-5-6", "medium") is None


def test_a_wrapper_closed_on_the_route_line_is_still_a_route(run):
    brief = "<brief>Route: claude-sonnet-5-6 medium</brief>\nUpdate the GUI."
    out = run(brief, "claude-opus-5-6", "high")
    assert "the brief asks for claude-sonnet-5-6" in message(out)


def test_umlauts_fold_without_a_locale(run):
    # German prompt input: the keyword lists match Maxi's German prompts.
    out = run(
        "Öffnungszeiten für Montag im Code korrigieren bitte",
        "claude-opus-5-6",
        "medium",
        lang="",
    )
    assert "effort high" in message(out)


def test_an_unknown_effort_stops_an_xhigh_thread_once_only(run):
    brief = "Route: claude-opus-5-6 xhigh\nFix the migration downgrade."
    first = run(brief, "claude-opus-5-6", effort="")
    assert "do not start" in first["hookSpecificOutput"]["additionalContext"]
    second = run(brief, "claude-opus-5-6", effort="")
    assert "carry on" in second["hookSpecificOutput"]["additionalContext"]
    assert (
        run("Route: claude-opus-5-6 high\nFix it.", "claude-opus-5-6", "", sid="h")
        is None
    )


def test_the_live_effort_wins_over_the_start_variable(run):
    assert run(BRIEF, "claude-sonnet-5-6", "medium", level="high") is None
    out = run(BRIEF, "claude-sonnet-5-6", "", level="high", effort_in="medium", sid="o")
    assert out is None


@pytest.mark.parametrize(
    "prompt, model, effort, expected",
    [
        (
            "Fix the allergen badge color in the GUI",
            "claude-sonnet-5-6",
            "medium",
            None,
        ),
        (
            "Fix the GUI badge color for allergen status",
            "claude-sonnet-5-6",
            "medium",
            None,
        ),
        ("Import the menu prices from CSV", "claude-sonnet-5-6", "medium", None),
        (
            "Import the menu from CSV and fix the allergen matching",
            "claude-opus-5-6",
            "medium",
            "effort high",
        ),
        (
            "Update the GUI template and refactor api/core/auth.py",
            "claude-opus-5-6",
            "high",
            None,
        ),
        (
            "Fix the GUI template api/gui/templates/orders.html",
            "claude-sonnet-5-6",
            "medium",
            None,
        ),
        (
            "Inspect the logs for yesterday's failed call",
            "claude-sonnet-5-6",
            "medium",
            "haiku",
        ),
        (
            "Update the reservation status transition handler",
            "claude-opus-5-6",
            "high",
            None,
        ),
        (
            "Fix the availability badge color in the GUI",
            "claude-sonnet-5-6",
            "medium",
            None,
        ),
        (
            "Align the opening hours label in the GUI",
            "claude-sonnet-5-6",
            "medium",
            None,
        ),
        (
            "Fix when an unanswered call should be ended",
            "claude-opus-5-6",
            "medium",
            "effort high",
        ),
        (
            "Perform the G1 gate review on Fable as requested",
            "claude-fable-5-2",
            "medium",
            "claude-fable-5-2 at effort high",
        ),
        (
            "Update the project status after this task",
            "claude-sonnet-5-6",
            "medium",
            None,
        ),
        ("Find where we write menu_item_id", "claude-sonnet-5-6", "medium", "haiku"),
        ("Fix the price typography in the GUI", "claude-sonnet-5-6", "medium", None),
        (
            "Refactor authentication",
            "claude-sonnet-5-6",
            "medium",
            "opus-5-6 at effort high",
        ),
    ],
)
def test_lookups_looks_and_short_tasks(run, prompt, model, effort, expected):
    out = run(prompt, model, effort)
    if expected is None:
        assert out is None
    else:
        assert expected in message(out)


def test_a_model_switch_without_a_model_forgets_the_old_one(run):
    run("", hook_event_name="SessionStart", model="claude-opus-5-6", sid="s")
    run("", hook_event_name="PostModelSwitch", model="", sid="s")
    assert "not known" in message(run(BRIEF, model="", effort="high", sid="s"))


def test_a_docs_file_named_after_an_opus_area_stays_on_sonnet(run):
    assert run("Update docs/13_DEPLOYMENT.md to fix a typo please") is None
    out = run("Fix the voice greeting template so callers hear it", sid="v")
    assert "claude-opus-5-6 at effort high" in message(out)


@pytest.mark.parametrize(
    "prompt",
    [
        "Change how drafts expire after fifteen minutes",
        "Check the draft -> confirmed step",
    ],
)
def test_the_draft_lifecycle_is_opus_work(run, prompt):
    assert "effort high" in message(run(prompt, "claude-opus-5-6", "medium"))


def test_a_debugging_question_is_not_a_lookup(run):
    out = run("Could you find out why the confirm step double-books a reservation?")
    assert "effort high" in message(out)


@pytest.mark.parametrize(
    "prompt",
    [
        "Fix authentication and update the GUI labels",
        "Fix authentication and update the README",
        "Fix the login check, then adjust the order list template",
        # A closing "in the GUI" places only an action on a screen part.
        "Fix authentication and update the labels in the GUI",
    ],
)
def test_a_leading_fix_outside_gui_or_docs_keeps_the_default(run, prompt):
    # Issue #332 point 1: the mixed task takes the higher setting in either order.
    assert run(prompt, "claude-opus-5-6", "high") is None


@pytest.mark.parametrize(
    "prompt",
    [
        "Fix the GUI labels and update the README",
        "Fix and restyle the GUI labels",
        "Update docs/03_DATA_MODEL.md and fix the typo in the migration section",
        "Fix the project status and update the README",
        "Fix the failing unit test and update the README",
        "Fix the header and footer in the GUI",
        "Fix the links and sections in the documentation",
        "Fix the salt, pepper and vinegar labels in the GUI template",
        # #207 (Codex 4335527001): the closing qualifier belongs to both actions.
        "Fix the header and update the footer in the GUI",
        "Fix the section and update the links in the docs",
    ],
)
def test_a_leading_gui_or_docs_fix_stays_on_sonnet(run, prompt):
    assert run(prompt) is None


@pytest.mark.parametrize(
    "prompt",
    [
        "Update the project status after the migration",
        "Fix the review feedback about the migration",
        "Run the existing tests for the price calculation",
        "Fix the review comments on the allergen matching.",
        "Update project status after migration 007",
    ],
)
def test_a_hard_rule_subject_of_sonnet_work_stays_on_sonnet(run, prompt):
    # Issue #332 point 2: status, review and existing-test work about a hard-rule topic.
    assert run(prompt) is None


def test_hard_rule_work_next_to_sonnet_work_keeps_opus(run):
    out = run("Update the project status after the migration and fix the downgrade")
    assert "effort high" in message(out)
    out = run("Fix the review comments on domain/ordering.py", sid="path")
    assert "claude-opus-5-6 at effort high" in message(out)
    # Writing findings is the review itself, not a fix of existing feedback.
    out = run("Write review findings on migration", sid="write")
    assert "effort high" in message(out)


HANDOVER = """Check Model and Effort if it is right for the handover:

## Handover 09.11.2026 - T-3.5

Status: the callback list is merged; migrate the dispatcher next. Escalation unchanged.
Open: seed script for the usability test.
"""

# The form /handover writes since 12.11.2026: the block opens with the heading
# and names the command that resumes it last.
HANDOVER_START = """## Handover 12.11.2026 - #671 - model switch
Route: claude-sonnet-5-6 medium
Where: branch fix/671-migration-downgrade, PR #671, head abc1234, all pushed
Next: 1. Wait for the review of the head. 2. Fix the migration downgrade finding.
Start with /ship 671
"""


@pytest.mark.parametrize(
    "prompt",
    [
        HANDOVER,
        "<pasted_content>\n" + HANDOVER + "</pasted_content>",
        HANDOVER_START,
        "create an issue for the hook, then work on /task 3.5 in a fresh session "
        "with a handover",
        "Fix the migration downgrade for T-6.3 before the release",
        "Is Sonnet medium the right model and effort for this?",
        "Which model fits the gate review",
        "warum ist das effort so hoch?",
    ],
)
def test_prompts_without_a_task_of_their_own_get_no_advice(run, prompt):
    # Issue #578: state text, task ids and routing questions are no task to classify.
    assert run(prompt, "claude-sonnet-5-6", "medium") is None


def test_a_routing_question_that_asks_for_work_is_still_routed(run):
    out = run("Which model? Fix the migration downgrade first")
    assert "effort high" in message(out)
    out = run("Why does the model router fail in the hooks?", sid="router")
    assert "claude-opus-5-6 at effort high" in message(out)
    out = run(
        "Does the data model in docs/03 cover allergens?", sid="data", effort="high"
    )
    assert "claude-sonnet-5-6 at effort medium" in message(out)


def test_the_default_needs_a_prompt_that_asks_for_work(run):
    assert run("the session from yesterday looked fine to me") is None
    out = run("Review the diff of the last pull request", sid="review")
    assert "claude-opus-5-6 at effort high" in message(out)
    out = run("Please work on issue 578 now", sid="work")
    assert "claude-opus-5-6 at effort high" in message(out)


@pytest.mark.parametrize(
    "prompt",
    [
        "This is the third attempt to fix authentication",
        "This failure survived two fix attempts; debug it now",
    ],
)
def test_only_a_stall_reaches_xhigh(run, prompt):
    assert "effort xhigh" in message(run(prompt, "claude-opus-5-6", "high"))


def test_hard_rule_work_is_silent_on_opus_high_and_xhigh_is_told_to_go_down(run):
    prompt = "Fix the migration for the delivery zone"
    assert run(prompt, "claude-opus-5-6", "high") is None
    out = run(prompt, "claude-opus-5-6", "xhigh", sid="down")
    assert "claude-opus-5-6 at effort high" in message(out)
    assert "switching down" in message(out)


@pytest.mark.parametrize("effort", ["medium", "high", "xhigh"])
def test_a_fable_route_takes_the_efforts_of_the_table(run, effort):
    brief = f"Route: claude-fable-5-2 {effort}\nReview gate G1."
    assert run(brief, "claude-fable-5-2", effort) is None


def test_a_fable_route_at_max_and_the_old_fable_id_are_malformed(run):
    out = run("Route: claude-fable-5-2 max\nReview gate G1.", "claude-fable-5-2", "max")
    assert "cannot be checked" in message(out)
    brief = "Route: claude-fable-5-1 high\nReview gate G1."
    out = run(brief, "claude-fable-5-2", "high", sid="old")
    assert "cannot be checked" in message(out)


def test_a_fable_session_asked_for_by_name_is_told_to_leave_xhigh(run):
    prompt = "Perform the G1 gate review on Fable as requested"
    out = run(prompt, "claude-fable-5-2", "xhigh")
    assert "claude-fable-5-2 at effort high" in message(out)


def test_confirmed_orders_next_to_gui_work_stay_opus_work(run):
    out = run("Change when orders are confirmed in the GUI")
    assert "claude-opus-5-6 at effort high" in message(out)
