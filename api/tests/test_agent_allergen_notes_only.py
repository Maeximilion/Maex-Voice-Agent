"""Kitchen notes only: the production default `allergen_answers` off (Maxi,
01.12.2026).

The agent states no allergen at all. An allergy or an ingredient question
ends as the dish's kitchen note and one sentence to the guest; nobody calls
back about allergens. One check stays: a model sentence that states
allergens ("erdnussfrei", "Da ist keine Erdnuss drin") is replaced by that
sentence, the rest of the answer stays (`guards.without_allergen_sentences`).
The allergen answers themselves keep their tests
in `test_agent_allergens_beyond.py` and the tests next to it marked
`allergen_answers`, which run with the switch on (`conftest._allergen_answers`).
Caller sentences in German: the core parses German.
"""

import json

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from api.agent import prompt
from api.agent.guards import SAY_ALLERGY_NOTED
from api.agent.llm import LLMTurn, ToolCall
from api.agent.prompt import CORE_TOKEN_BUDGET
from api.config import settings
from api.domain.menu.importer import ALLERGENS_FILE, apply, parse
from api.domain.menu.search import SAY_ALLERGY_NOTE, say_allergy_note
from api.models import Callback
from api.tests.test_agent_allergens_beyond import CALLER, details, run, state_for
from api.tests.test_agent_allergy_notes import draft, drafts_logged, search, stored
from api.tests.test_domain_draft_order import KARTE, NOW, _tenant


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
    assert type(settings).model_fields["allergen_answers"].default is False


@pytest.mark.parametrize(
    "claim",
    [
        "Die Pho Bo ist erdnussfrei.",
        "Ja, das ist ganz sicher für Sie.",
        "Da kann ich garantieren, dass nichts drin ist.",
        "Nein, da ist keine Erdnuss drin.",
        "Die Pho Bo enthält Erdnüsse.",
        "Bei Ihrer Allergie ist die Pho Bo kein Problem.",
        "Die Pho Bo ist für Allergiker geeignet.",
        "Die Pho Bo ist erdnussfrei. " + SAY_ALLERGY_NOTED,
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


@pytest.mark.parametrize(
    "claim",
    [
        "Nein, da sind keine Muscheln drin.",
        "Die Pho Bo enthält keine Shrimps.",
        "Da ist kein Lachs drin.",
        "Da ist keine Austernsauce drin.",
        "Da sind keine Calamari drin.",
        "Da ist keine Butter drin.",
        "Da ist kein Eigelb drin.",
        "Die Pizza hat keinen Mozzarella.",
    ],
)
def test_an_everyday_allergen_word_is_a_claim_too(session, known_tenant, claim):
    """Shellfish, molluscs, fish, egg and milk in the words guests and
    kitchens use (G0 code review #1130, finding 2)."""
    state = state_for(session, known_tenant, phone=CALLER)

    result, _ = run(
        session,
        state,
        "Ich habe eine Allergie gegen Meeresfrüchte, geht die Pho Bo?",
        LLMTurn(say=claim),
    )

    assert result.say == [SAY_ALLERGY_NOTED]


@pytest.mark.parametrize(
    ("said", "answer"),
    [
        ("Haben Sie Lachs?", "Nein, Lachs haben wir leider nicht."),
        ("Haben Sie Lachs?", "Wir haben leider keinen Lachs."),
        ("Was ist die 13?", "Das ist ein mildes Butter Chicken."),
        ("Einmal die Pho Bo auf den Namen Krebs.", "Danke, Herr Krebs."),
        ("Einmal die Pho Bo auf den Namen Hummer.", "Danke, Herr Hummer."),
        ("Was ist die 13?", "Das sind gebratene Austernpilze mit Gemüse."),
    ],
)
def test_menu_talk_with_an_everyday_word_stays(session, known_tenant, said, answer):
    """The everyday words count only where a dish is said to hold none (#1130
    review)."""
    state = state_for(session, known_tenant, phone=CALLER)

    result, _ = run(session, state, said, LLMTurn(say=answer))

    assert result.say == [answer]


def test_only_the_sentence_that_states_an_allergen_goes(session, known_tenant):
    state = state_for(session, known_tenant, phone=CALLER)

    result, _ = run(
        session,
        state,
        "Ich habe eine Erdnussallergie, geht die Pho Bo?",
        LLMTurn(say="Gern. Da ist keine Erdnuss drin. Die ist scharf. Noch etwas?"),
    )

    assert result.say == [f"Gern. {SAY_ALLERGY_NOTED} Die ist scharf. Noch etwas?"]


@pytest.mark.parametrize(
    ("said", "answer"),
    [
        (
            "Gibt es die Nudeln auch glutenfrei?",
            "Möchten Sie normale oder glutenfreie Nudeln?",
        ),
        (
            "Einmal die Pho Bo, bitte ohne Glutamat.",
            "Gern, Nummer 13 Pho Bo, ohne Glutamat. Noch etwas?",
        ),
        ("Einmal die Pho Bo.", "Gern, die Pho Bo. Noch etwas?"),
    ],
)
def test_a_sentence_that_states_no_allergen_is_said(
    session, known_tenant, said, answer
):
    """A question of the model, an additive echoed and a plain sentence stay."""
    state = state_for(session, known_tenant, phone=CALLER)

    result, _ = run(session, state, said, LLMTurn(say=answer))

    assert result.say == [answer]


def test_a_dish_named_like_an_allergen_is_no_statement(session, known_tenant):
    """The 47's option "Erdnuss" said with the dish the search found."""
    state = state_for(session, known_tenant, phone=CALLER)

    result, _ = run(
        session,
        state,
        "Einmal die 47 mit Erdnuss.",
        LLMTurn(tool_call=ToolCall("search_menu", {"query": "47"})),
        LLMTurn(say="Gern, die Ente knusprig mit Erdnuss. Noch etwas?"),
    )

    assert result.say == ["Gern, die Ente knusprig mit Erdnuss. Noch etwas?"]


def test_a_promise_on_a_note_is_refused_next_to_an_additive(session, known_tenant):
    """An additive on the note does not hide "erdnussfrei" (`_claims_in`)."""
    state = state_for(session, known_tenant, phone=CALLER)

    run(
        session,
        state,
        "Einmal die Pho Bo auf Müller, ich habe eine Erdnussallergie, ohne Glutamat.",
        search(),
        draft(
            session, known_tenant, line_note="WICHTIG !!! erdnussfrei, ohne Glutamat"
        ),
        draft(
            session,
            known_tenant,
            line_note="WICHTIG !!! Allergie: Erdnuss, ohne Glutamat",
        ),
        LLMTurn(say="Passt das so?"),
    )

    assert stored(session) == (None, ["WICHTIG !!! Allergie: Erdnuss, ohne Glutamat"])
    assert drafts_logged(session, state) == ["invalid_input", None]


@pytest.mark.parametrize(
    "said",
    [
        "Nicht die Garnelen, sondern die Pho Bo auf Müller.",
        "Ist in der Pho Bo Erdnuss drin? Dann einmal auf Müller.",
    ],
)
def test_the_core_reads_no_guest_words_for_a_note(session, known_tenant, said):
    """No German-word pattern decides that a guest stated an allergy (AGENTS.md,
    #798): a rejected dish or an ingredient question forces no note; the
    prompt has the model note the question (Codex review of #1134)."""
    state = state_for(session, known_tenant, phone=CALLER)

    run(
        session,
        state,
        said,
        search(),
        draft(session, known_tenant),
        LLMTurn(say="Passt das so?"),
    )

    assert stored(session) == (None, [None])
    assert state.allergy_said == []


def test_two_allergies_say_the_noted_sentence_once(session, known_tenant):
    state = state_for(session, known_tenant, phone=CALLER)
    said = "Die 13 mit Erdnussallergie und die 23 mit Sesamallergie."

    _, llm = run(
        session,
        state,
        said,
        LLMTurn(tool_call=ToolCall("search_menu", {"query": said})),
        LLMTurn(say="Gut."),
    )

    said = json.loads(llm.calls[-1][2])["say"]
    assert said.count(SAY_ALLERGY_NOTED) == 1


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
    assert "glutenhaltig" not in told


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


@pytest.mark.parametrize(
    ("said", "line_note", "order_note"),
    [
        (
            "Einmal die Pho Bo auf Müller, ich darf weder Nüsse noch Sesam essen.",
            "WICHTIG !!! darf weder Nüsse noch Sesam essen",
            None,
        ),
        (
            "Einmal die Pho Bo auf Müller. Nur Sesam und Senf sind tabu für mich.",
            "WICHTIG !!! Nur Sesam und Senf sind tabu",
            None,
        ),
        # For all dishes: the order's kitchen comment.
        (
            "Einmal die Pho Bo auf Müller. KEINE ERDNUSS, Notfall!",
            None,
            "WICHTIG !!! KEINE ERDNUSS, Notfall!",
        ),
    ],
)
def test_an_ingredient_the_guest_excludes_reaches_the_kitchen_note(
    session, known_tenant, said, line_note, order_note
):
    """Maxi, #1120 (b), 2026-12-11: whatever the guest says must not be in the
    food goes on the dish's kitchen note, or the order's, in the guest's words.
    The core's allergy net knows none of these sentences; no guard of the core
    stands between them and the note the model writes."""
    state = state_for(session, known_tenant, phone=CALLER)

    run(
        session,
        state,
        said,
        search(),
        draft(session, known_tenant, line_note=line_note, order_note=order_note),
        LLMTurn(say="Passt das so?"),
    )

    assert stored(session) == (order_note, [line_note])
    assert drafts_logged(session, state) == [None]


def test_the_notes_prompt_notes_every_excluded_ingredient():
    """Maxi, #1120 (b): the model is told to note an excluded ingredient, not
    only a named allergy, and where a note for all dishes goes."""
    line = next(
        row
        for row in prompt.build_system_prompt().splitlines()
        if row.startswith("- Allergien")
    )

    assert line.startswith("- Allergien, ungewollte Zutaten und Zutatenfragen:")
    assert "ins `note` des Gerichts, für alle: Bestellung" in line
    assert "+ Worte des Gasts ohne Nummer" in line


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
    assert len(differ) == 2
    (rule, ruled), (old, new) = differ
    assert "Allergene" in rule and "Allergene" not in ruled
    assert old.startswith(prompt.ALLERGY_LINE) and "allergen_question" in old
    assert new.startswith("- Allergien") and "allergen_question" not in new
    assert SAY_ALLERGY_NOTED in new


def test_the_notes_prompt_names_no_allergen_lookup():
    sent = prompt.build_system_prompt(tools=True)
    tools = sent[sent.index("# Tools") :]

    assert "Allergen" not in tools
    assert "`allergen_question` (Pflicht, immer `false`)" in tools


def test_the_notes_system_prompt_keeps_its_budget():
    """The 860 of docs/05 §5 (800 until the call rules of 14.12.2026) for the
    system prompt alone, next to the budget of the core's whole request
    (`test_agent_prompt.py`)."""
    alone = len(prompt.build_system_prompt()) / 4
    sent = len(prompt.build_system_prompt(tools=True)) / 4

    assert alone < 860, f"~{alone} tokens"
    assert sent < CORE_TOKEN_BUDGET


def test_a_system_prompt_without_the_allergy_line_is_refused(tmp_path, monkeypatch):
    (tmp_path / "system_vx.md").write_text("# Rolle\n- Keine Zeile dazu\n")
    (tmp_path / "allergy_notes_vx.md").write_text("- Allergien: nur notieren\n")
    monkeypatch.setattr(prompt, "PROMPTS_DIR", tmp_path)

    with pytest.raises(ValueError, match="Allergien"):
        prompt.build_system_prompt(version="vx")
