"""agent/prompt.py: reads prompts/system_vN.md and adds the tool reference on request."""

import math
from pathlib import Path

import pytest

from api.agent.dispatch import TOOLS
from api.agent.llm import ORDER_FORMAT
from api.agent.prompt import CORE_TOKEN_BUDGET, PROMPT_VERSION, build_system_prompt
from api.config import settings

SYSTEM_CURRENT = (
    (Path(__file__).resolve().parents[2] / "prompts" / f"system_{PROMPT_VERSION}.md")
    .read_text(encoding="utf-8")
    .strip()
)


@pytest.mark.allergen_answers
def test_ohne_menue_index_kommt_der_reine_system_prompt():
    assert build_system_prompt() == SYSTEM_CURRENT


def test_aeltere_version_bleibt_ladbar():
    assert build_system_prompt(version="v1").startswith("# Rolle")


# --- The tool reference for a real model (T-2.4 part 3) -------------------------


@pytest.mark.allergen_answers
def test_tool_reference_names_every_tool_the_core_can_call():
    """A model can only call what it knows: every tool of `dispatch.TOOLS` with
    its arguments, after the system prompt."""
    prompt = build_system_prompt(tools=True)

    assert prompt.startswith(SYSTEM_CURRENT)
    for tool in TOOLS:
        assert f"## {tool}" in prompt


def test_tool_reference_leaves_out_what_is_not_for_the_model():
    """The file also serves clients over HTTP: its note on the bearer token
    stays out of the prompt."""
    prompt = build_system_prompt(tools=True)

    assert "Bearer" not in prompt
    assert "AGENT_API_TOKEN" not in prompt


@pytest.mark.parametrize("answers", [True, False], ids=["answers", "notes"])
def test_what_the_core_sends_stays_inside_its_budget(answers, monkeypatch):
    """Rule 6 measured on what a model really gets on every request: system
    prompt, tool reference and answer format. The 800 of docs/05 §5 is the
    budget of `system_vN.md` alone (test_prompts_v3.py). Measured with the
    longer of the two formats, the one a call about an order gets."""
    # Both allergy lines: kitchen notes only is the production default.
    monkeypatch.setattr(settings, "allergen_answers", answers)
    sent = f"{build_system_prompt(tools=True)}\n\n{ORDER_FORMAT}"
    tokens = math.ceil(len(sent) / 4)

    assert tokens < CORE_TOKEN_BUDGET, f"~{tokens} tokens, budget {CORE_TOKEN_BUDGET}"


@pytest.mark.parametrize("answers", [True, False], ids=["answers", "notes"])
def test_the_system_prompt_keeps_its_800_in_both_allergen_modes(answers, monkeypatch):
    """docs/05 §5: 800 tokens for the system prompt, measured on what the model
    gets, the notes-mode swap included (#1133 item 6: about 799 there on
    2026-12-11, so a prompt change makes room first)."""
    monkeypatch.setattr(settings, "allergen_answers", answers)
    tokens = math.ceil(len(build_system_prompt()) / 4)

    assert tokens < 800, f"~{tokens} tokens, budget 800"
