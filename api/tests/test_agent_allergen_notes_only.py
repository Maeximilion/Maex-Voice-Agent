"""Kitchen notes only: the production default `allergen_answers` off (Maxi,
01.12.2026).

The agent states no allergen at all. An allergy or an ingredient question
ends as the dish's kitchen note and one sentence to the guest; nobody calls
back about allergens. One check stays: a model sentence that promises a dish
free of something ("erdnussfrei", "ganz sicher") is replaced by that sentence
(`guards.allergen_claim`). The allergen answers themselves keep their tests
in `test_agent_allergens_beyond.py` and the files next to it, which run with
the switch on (`conftest._allergen_answers`).
Caller sentences in German: the core parses German.
"""

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from api.agent import prompt
from api.agent.guards import SAY_ALLERGY_NOTED
from api.agent.llm import LLMTurn
from api.config import settings
from api.domain.menu.importer import ALLERGENS_FILE, apply, parse
from api.domain.menu.search import SAY_ALLERGY_NOTE, say_allergy_note
from api.models import Callback
from api.tests.test_agent_allergens_beyond import CALLER, details, run, state_for
from api.tests.test_agent_allergy_notes import draft, search, stored
from api.tests.test_domain_draft_order import KARTE, NOW, _tenant

pytestmark = pytest.mark.allergen_notes


@pytest.fixture
def session(migrated_db_url):
    engine = create_engine(migrated_db_url)
    with Session(engine) as s:
        yield s
    engine.dispose()


@pytest.fixture
def known_tenant(session):
    """The test menu with gluten maintained for the 23."""
    tenant_id = _tenant(session, "Testbetrieb")
    card = {**KARTE, ALLERGENS_FILE: "number;allergen_codes;confirmed_by\n23;A;Maxi\n"}
    plan = parse(card)
    assert plan.ok, plan.errors
    apply(session, tenant_id, plan, now=NOW)
    return tenant_id


def test_the_default_states_no_allergens():
    assert settings.allergen_answers is False
    assert type(settings).model_fields["allergen_answers"].default is False


@pytest.mark.parametrize(
    "claim",
    [
        "Die Pho Bo ist erdnussfrei.",
        "Ja, das ist ganz sicher für Sie.",
        "Da kann ich garantieren, dass nichts drin ist.",
    ],
)
def test_a_promise_of_the_model_becomes_the_note_sentence(session, known_tenant, claim):
    state = state_for(session, known_tenant, phone=CALLER)

    result, _ = run(
        session,
        state,
        "Ich habe eine Erdnussallergie, geht die Pho Bo?",
        LLMTurn(say=claim),
    )

    assert result.say == [SAY_ALLERGY_NOTED]
    assert session.scalars(select(Callback)).all() == []


def test_a_question_about_traces_goes_to_the_model_not_to_the_team(
    session, known_tenant
):
    state = state_for(session, known_tenant, phone=CALLER)

    result, llm = run(
        session,
        state,
        "Sind da Spuren von Erdnüssen drin?",
        LLMTurn(say=SAY_ALLERGY_NOTED),
    )

    assert result.say == [SAY_ALLERGY_NOTED]
    assert len(llm.calls) == 1
    assert session.scalars(select(Callback)).all() == []


def test_an_allergen_lookup_says_only_the_note_sentence(session, known_tenant):
    """The 23 has gluten maintained; the guest still hears no allergen."""
    state = state_for(session, known_tenant, phone=CALLER)

    _, llm = run(
        session,
        state,
        "Ist in der 23 Gluten?",
        details(session, known_tenant, "23"),
        LLMTurn(say="Gut."),
    )

    told = llm.calls[-1][2]
    assert SAY_ALLERGY_NOTED in told
    assert "Laut unseren Angaben" not in told
    assert "Gluten" not in told.replace("Ist in der 23 Gluten?", "")


def test_the_allergy_still_has_to_reach_the_note(session, known_tenant):
    """The safety net of the draft stays: without the allergy on a note the
    draft goes back to the model once."""
    state = state_for(session, known_tenant, phone=CALLER)

    run(
        session,
        state,
        "Einmal die Pho Bo auf Müller, ich habe eine Erdnussallergie.",
        search(),
        draft(session, known_tenant),
        draft(session, known_tenant, line_note="WICHTIG !!! Allergie: Erdnuss"),
        LLMTurn(say="Passt das so?"),
    )

    assert stored(session) == (None, ["WICHTIG !!! Allergie: Erdnuss"])


def test_an_additive_on_a_note_is_written_not_sent_to_the_team(session, known_tenant):
    state = state_for(session, known_tenant, phone=CALLER)

    run(
        session,
        state,
        "Einmal die Pho Bo auf Müller, bitte ohne Glutamat.",
        search(),
        draft(session, known_tenant, line_note="WICHTIG !!! ohne Glutamat"),
        LLMTurn(say="Passt das so?"),
    )

    assert stored(session) == (None, ["WICHTIG !!! ohne Glutamat"])
    assert session.scalars(select(Callback)).all() == []


def test_the_search_promises_nothing_after_an_allergy():
    assert say_allergy_note("Pho Bo") == SAY_ALLERGY_NOTED


def test_the_switch_brings_the_old_sentence_back(monkeypatch):
    monkeypatch.setattr(settings, "allergen_answers", True)
    assert say_allergy_note("Pho Bo") == SAY_ALLERGY_NOTE.format(name="Pho Bo")


def test_the_prompt_swaps_only_its_allergy_line(monkeypatch):
    notes = prompt.build_system_prompt()
    monkeypatch.setattr(settings, "allergen_answers", True)
    answers = prompt.build_system_prompt()

    differ = [
        (a, n)
        for a, n in zip(answers.split("\n"), notes.split("\n"), strict=True)
        if a != n
    ]
    assert len(differ) == 1
    old, new = differ[0]
    assert old.startswith(prompt.ALLERGY_LINE) and "allergen_question" in old
    assert new.startswith("- Allergien") and "allergen_question" not in new
    assert SAY_ALLERGY_NOTED in new
