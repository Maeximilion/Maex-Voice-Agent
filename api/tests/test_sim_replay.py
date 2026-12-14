"""sim/replay.py und sim/session.py gegen eine echte Datenbank.

Das ist der Durchstich ohne Telefon (docs/11 §sim): Transkript -> Agent -> Fachlogik
-> DB. Geprueft wird der Datenbankzustand, nicht der Text des Agenten (docs/08 §3).
"""

import logging
import random
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from api.agent import loop
from api.agent.llm import ChatCompletionsLLM, LLMError
from api.config import settings
from api.domain import calls
from api.models import Call, Callback, Reservation
from scripts.seed import seed
from sim.replay import customer_lines, load_case, replay
from sim.scripted_llm import ScriptedLLM
from sim.scripted_order import MenuNumbers
from sim.session import SimCall, make_llm, render_turn, resolve_tenant

BERLIN = ZoneInfo("Europe/Berlin")
NOW = datetime(2026, 9, 15, 18, 0, tzinfo=BERLIN)  # Dienstag im Abendfenster

FALL = {
    "id": "reservierung_0001",
    "name": "Tisch fuer vier am Abend",
    "transcript": [
        {
            "role": "customer",
            "text": "Guten Tag, ich haette gern einen Tisch fuer vier Personen morgen um 19 Uhr.",
        },
        {"role": "agent", "text": "Auf welchen Namen?"},
        {"role": "customer", "text": "Auf den Namen Mueller."},
        {"role": "customer", "text": "Meine Nummer ist 0721 5551234."},
        {"role": "customer", "text": "Ja, passt so."},
    ],
}
FALL_BESCHWERDE = {
    "id": "eskalation_0001",
    "transcript": [
        {
            "role": "customer",
            "text": "Ich moechte mich beschweren, das Essen war kalt.",
        },
    ],
}


@pytest.fixture
def session(migrated_db_url):
    engine = create_engine(migrated_db_url)
    with Session(engine) as s:
        yield s
    engine.dispose()


@pytest.fixture
def tenant(session):
    seed(session, tenant_name="Testbetrieb", timezone="Europe/Berlin")
    return resolve_tenant(session, "Testbetrieb")


def test_transkript_nimmt_nur_die_kundenzuege():
    assert customer_lines(FALL) == [
        "Guten Tag, ich haette gern einen Tisch fuer vier Personen morgen um 19 Uhr.",
        "Auf den Namen Mueller.",
        "Meine Nummer ist 0721 5551234.",
        "Ja, passt so.",
    ]


def test_fall_ohne_kundenzug_wird_abgelehnt(tmp_path):
    """Ein Transkript ohne Kundensatz ergibt kein Gespraech, sondern einen stillen
    Leerlauf - lieber sofort ein Fehler als ein Lauf, der nichts geprueft hat."""
    pfad = tmp_path / "leer.json"
    pfad.write_text('{"id": "leer", "transcript": []}', encoding="utf-8")

    with pytest.raises(ValueError):
        load_case(pfad)


def test_durchstich_reservierung_landet_bestaetigt_in_der_db(session, tenant):
    call, turns = replay(session, FALL, tenant, now=NOW)

    assert turns[-1].ended is True
    reservierung = session.scalars(
        select(Reservation).where(Reservation.call_id == call.call_id)
    ).one()
    assert reservierung.status == "confirmed"
    assert reservierung.party_size == 4
    assert reservierung.guest_name == "Mueller"
    # Rufnummer normalisiert die Fachlogik, nicht der Simulator (CLAUDE.md §8).
    assert reservierung.phone == "+497215551234"

    ended = call.finish()
    assert ended.outcome == "completed"


def test_jeder_tool_aufruf_steht_im_anruf_log(session, tenant):
    """docs/04 §Gemeinsame Regeln: jeder Aufruf mit Dauer und Ergebnis in
    `calls.tool_calls` - auch auf dem direkten Weg ohne HTTP."""
    call, turns = replay(session, FALL, tenant, now=NOW)

    protokoll = session.execute(
        select(Call.tool_calls).where(Call.id == call.call_id)
    ).scalar_one()
    namen = [eintrag["name"] for eintrag in protokoll]
    assert namen == [
        "get_service_status",
        "check_slot",
        "create_reservation",
        "confirm",
    ]
    assert all(eintrag["duration_ms"] >= 0 for eintrag in protokoll)
    # Was angezeigt wird, kommt aus genau diesem Protokoll.
    assert sum(len(turn.tools) for turn in turns) == len(protokoll)


def test_beschwerde_bucht_nichts_und_gibt_ab(session, tenant):
    """docs/05 §4: Beschwerde ist ein Sofort-Ausloeser, vor dem Modell."""
    call, turns = replay(session, FALL_BESCHWERDE, tenant, now=NOW)

    assert turns[-1].ended is True
    assert call.state.stage in {"transferred", "callback", "ended"}
    assert (
        session.scalars(
            select(Reservation).where(Reservation.call_id == call.call_id)
        ).all()
        == []
    )
    assert call.finish().outcome in {"transferred", "callback", "abandoned"}


def test_rauschen_laesst_das_gespraech_nicht_abstuerzen(session, tenant):
    """Voll verrauscht versteht der Agent nichts mehr. Erwartet wird kein Erfolg,
    sondern ein sauberes Ende: kein Absturz, keine halbe Reservierung."""
    call, turns = replay(
        session, FALL, tenant, noise=1.0, rng=random.Random(5), now=NOW
    )

    assert turns
    offen = session.scalars(
        select(Reservation).where(
            Reservation.call_id == call.call_id, Reservation.status == "confirmed"
        )
    ).all()
    assert offen == []


def test_unbekannter_mandant_faellt_auf(session):
    from api.core.errors import NotFound

    with pytest.raises(NotFound):
        resolve_tenant(session, "gibt es nicht")


def test_zustand_je_zug_wird_festgehalten(session, tenant):
    """Der Zustand in der Ausgabe ist der von damals, nicht der vom Gespraechsende."""
    _call, turns = replay(session, FALL, tenant, now=NOW)

    assert turns[0].state["stage"] == "start"
    assert turns[-1].state["stage"] == "confirmed"
    assert "Kunde:" in render_turn(turns[0])


def test_zwei_anrufe_stoeren_sich_nicht(session, tenant):
    """Jeder Lauf bekommt seine eigene Anruf-Zeile: sonst schriebe der zweite Lauf
    seine Tool-Aufrufe in den Anruf des ersten."""
    erst, _ = replay(session, FALL, tenant, now=NOW)
    zweit, _ = replay(session, FALL, tenant, now=NOW)

    assert erst.call_id != zweit.call_id


def test_rueckruf_bleibt_ohne_reservierung(session, tenant):
    """Anliegen ausserhalb von Version 1 (Speisekarte) endet als Rueckruf-Aufgabe."""
    fall = {
        "id": "rueckruf_0001",
        "transcript": [
            {"role": "customer", "text": "Meine Nummer ist 0721 5551234."},
            {"role": "customer", "text": "Haben Sie eine Speisekarte?"},
        ],
    }

    call, _ = replay(session, fall, tenant, now=NOW)

    rueckrufe = session.scalars(
        select(Callback).where(Callback.call_id == call.call_id)
    ).all()
    assert [r.reason for r in rueckrufe] == ["out_of_scope"]


def test_sim_call_ohne_transkript_endet_als_abbruch(session, tenant):
    call = SimCall(session, tenant, now=NOW, external_session_id=f"sim-{uuid.uuid4()}")

    assert call.finish().outcome == "abandoned"


def test_dauer_wird_beim_abschluss_gemessen(session, tenant, monkeypatch):
    """Codex-Review PR #104 (P2): ein Gespraech im Terminal dauert so lange, wie es
    dauert. Mit dem Startzeitpunkt auch am Ende stuende in jedem Anruf 0 Sekunden
    und die Gespraechsdauer waere als Kennzahl wertlos."""
    zeiten = iter(
        [
            datetime(2026, 9, 15, 18, 0, tzinfo=BERLIN),
            datetime(2026, 9, 15, 18, 2, tzinfo=BERLIN),
        ]
    )
    monkeypatch.setattr("sim.session.utcnow", lambda: next(zeiten))

    call = SimCall(session, tenant, external_session_id=f"sim-{uuid.uuid4()}")

    assert call.finish().duration_seconds == 120


def test_fester_zeitpunkt_bleibt_fuer_die_wiedergabe_fest(session, tenant):
    """Mit `--now` bleibt der Lauf reproduzierbar: derselbe Fall ergibt dieselbe Dauer."""
    call = SimCall(session, tenant, now=NOW, external_session_id=f"sim-{uuid.uuid4()}")

    assert call.finish().duration_seconds == 0


def test_korrektur_beim_vorlesen_bucht_die_neue_zahl(session, tenant):
    """Codex-Review PR #104 (P1): der bestaetigte Vorgang muss der korrigierte sein."""
    fall = {
        "id": "reservierung_0002",
        "transcript": [
            {
                "role": "customer",
                "text": "Einen Tisch fuer vier Personen morgen um 19 Uhr.",
            },
            {"role": "customer", "text": "Auf den Namen Mueller."},
            {"role": "customer", "text": "Meine Nummer ist 0721 5551234."},
            {"role": "customer", "text": "Nein, wir sind fuenf Personen."},
            {"role": "customer", "text": "Ja, passt so."},
        ],
    }

    call, _ = replay(session, fall, tenant, now=NOW)

    bestaetigt = session.scalars(
        select(Reservation).where(
            Reservation.call_id == call.call_id, Reservation.status == "confirmed"
        )
    ).all()
    assert [r.party_size for r in bestaetigt] == [5]


def test_tisch_bestellen_bleibt_eine_reservierung(session, tenant):
    """Codex PR #130, P1: "einen Tisch bestellen" ist eine Reservierung, keine
    Abholung. "bestell" allein schaltet nicht in den Bestellfluss."""
    fall = {
        "id": "tisch_bestellen",
        "transcript": [
            {
                "role": "customer",
                "text": "Ich moechte fuer morgen um 19 Uhr einen Tisch fuer vier "
                "Personen bestellen.",
            },
            {"role": "customer", "text": "Auf den Namen Mueller."},
            {"role": "customer", "text": "Meine Nummer ist 0721 5551234."},
            {"role": "customer", "text": "Ja, passt so."},
        ],
    }
    call, turns = replay(session, fall, tenant, now=NOW)

    assert all("search_menu" not in str(t.tools) for t in turns)
    reservierung = session.scalars(
        select(Reservation).where(Reservation.call_id == call.call_id)
    ).one()
    assert reservierung.status == "confirmed"


# --- Model, tokens and cost in the call log (T-2.4) -----------------------------


def model_answering(content, usage):
    """A real model client whose server always gives the same recorded answer."""

    def handler(request):
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": content}}], "usage": usage},
        )

    return ChatCompletionsLLM(
        "http://model.test/v1", "test-model", transport=httpx.MockTransport(handler)
    )


def usage_lines(caplog):
    return [r.extra for r in caplog.records if r.getMessage() == "model usage"]


def test_call_with_a_model_logs_model_tokens_and_cost(
    session, tenant, monkeypatch, caplog
):
    monkeypatch.setattr(settings, "llm_input_cents_per_mtok", 300)
    monkeypatch.setattr(settings, "llm_output_cents_per_mtok", 1500)
    llm = model_answering(
        '{"say": "Für wie viele Personen?"}',
        {"prompt_tokens": 9000, "completion_tokens": 400},
    )
    call = SimCall(session, tenant, llm=llm, now=NOW)
    call.say("Guten Tag, einen Tisch bitte.")
    call.say("Morgen Abend.")

    with caplog.at_level(logging.INFO, logger="sim.session"):
        call.finish()

    row = session.get(Call, call.call_id)
    assert row.model == "test-model"
    # 18000 x 300 + 800 x 1500 = 6.6 million, per million tokens: 6.6 cents, up.
    assert row.cost_cents == 7
    lines = usage_lines(caplog)
    # The time the model took is measured, never a fixed number (docs/08 §9).
    assert lines[0].pop("seconds") >= 0
    assert lines == [
        {
            "call_id": str(call.call_id),
            "model": "test-model",
            "requests": 2,
            "prompt_tokens": 18000,
            "completion_tokens": 800,
            "unmetered": 0,
            "priced": True,
            "cost_cents": 7,
        }
    ]


def test_finishing_a_call_twice_logs_its_usage_once(session, tenant, caplog):
    """A second `finish` changes nothing in the call log (`end_call` is
    idempotent); a second log line would double the call's tokens for anyone
    who adds the lines up (Codex PR #211, P2)."""
    llm = model_answering(
        '{"say": "Gern."}', {"prompt_tokens": 500, "completion_tokens": 10}
    )
    call = SimCall(session, tenant, llm=llm, now=NOW)
    call.say("Hallo")

    with caplog.at_level(logging.INFO, logger="sim.session"):
        first = call.finish()
        second = call.finish()

    assert second == first
    assert len(usage_lines(caplog)) == 1


def test_a_finish_that_failed_before_the_model_ran_still_logs_its_usage_later(
    session, tenant, monkeypatch, caplog
):
    """A `finish` before the first request logs nothing; if its call log could
    not be written, a later one after a request logs the usage (ultra review on
    PR #298)."""
    import sim.session as sim_session

    llm = model_answering(
        '{"say": "Gern."}', {"prompt_tokens": 500, "completion_tokens": 10}
    )
    call = SimCall(session, tenant, llm=llm, now=NOW)
    real = calls.end_call

    def blip(*args, **kwargs):
        monkeypatch.setattr(sim_session, "end_call", real)
        raise RuntimeError("database blip")

    monkeypatch.setattr(sim_session, "end_call", blip)
    with caplog.at_level(logging.INFO, logger="sim.session"):
        with pytest.raises(RuntimeError):
            call.finish()
        call.say("Hallo")
        call.finish()
    assert len(usage_lines(caplog)) == 1


def test_a_finish_that_failed_after_the_model_ran_logs_every_request_later(
    session, tenant, monkeypatch, caplog
):
    """The call goes on after a `finish` whose call log could not be written:
    the line of the `finish` that succeeds holds the requests of both parts
    (own review on PR #310)."""
    import sim.session as sim_session

    llm = model_answering(
        '{"say": "Gern."}', {"prompt_tokens": 500, "completion_tokens": 10}
    )
    call = SimCall(session, tenant, llm=llm, now=NOW)
    real = calls.end_call

    def blip(*args, **kwargs):
        monkeypatch.setattr(sim_session, "end_call", real)
        raise RuntimeError("database blip")

    monkeypatch.setattr(sim_session, "end_call", blip)
    with caplog.at_level(logging.INFO, logger="sim.session"):
        call.say("Hallo")
        with pytest.raises(RuntimeError):
            call.finish()
        call.say("Noch etwas")
        call.finish()
    lines = usage_lines(caplog)
    assert [line["requests"] for line in lines] == [call.usage.requests]
    assert call.usage.requests >= 2


def test_call_with_an_unmetered_answer_logs_no_cost(
    session, tenant, monkeypatch, caplog
):
    """Prices are set, but the server sent no token numbers: the cost of the
    call is unknown, not 0 (Codex PR #211, P1)."""
    monkeypatch.setattr(settings, "llm_input_cents_per_mtok", 300)
    monkeypatch.setattr(settings, "llm_output_cents_per_mtok", 1500)
    call = SimCall(
        session, tenant, llm=model_answering('{"say": "Gern."}', {}), now=NOW
    )
    call.say("Hallo")

    with caplog.at_level(logging.INFO, logger="sim.session"):
        call.finish()

    row = session.get(Call, call.call_id)
    assert row.model == "test-model"
    assert row.cost_cents is None
    (line,) = usage_lines(caplog)
    assert line["unmetered"] == 1
    assert line["cost_cents"] is None


def test_call_that_never_asked_its_model_logs_no_model(
    session, tenant, monkeypatch, caplog
):
    """The caller hangs up before the first sentence: the call log must not
    claim that a model ran (Codex PR #211, P2)."""
    monkeypatch.setattr(settings, "llm_input_cents_per_mtok", 300)
    monkeypatch.setattr(settings, "llm_output_cents_per_mtok", 1500)
    llm = model_answering(
        '{"say": "Gern."}', {"prompt_tokens": 5, "completion_tokens": 1}
    )
    call = SimCall(session, tenant, llm=llm, now=NOW)

    with caplog.at_level(logging.INFO, logger="sim.session"):
        call.finish()

    row = session.get(Call, call.call_id)
    assert row.model is None
    assert row.cost_cents is None
    assert usage_lines(caplog) == []


def test_call_with_a_model_without_prices_logs_tokens_and_no_cost(
    session, tenant, monkeypatch, caplog
):
    monkeypatch.setattr(settings, "llm_input_cents_per_mtok", None)
    monkeypatch.setattr(settings, "llm_output_cents_per_mtok", None)
    llm = model_answering(
        '{"say": "Gern."}', {"prompt_tokens": 500, "completion_tokens": 10}
    )
    call = SimCall(session, tenant, llm=llm, now=NOW)
    call.say("Hallo")

    with caplog.at_level(logging.INFO, logger="sim.session"):
        call.finish()

    row = session.get(Call, call.call_id)
    assert row.model == "test-model"
    assert row.cost_cents is None
    (line,) = usage_lines(caplog)
    assert line["prompt_tokens"] == 500
    assert line["cost_cents"] is None


def test_call_on_the_scripted_stand_in_logs_no_model_and_no_cost(
    session, tenant, monkeypatch, caplog
):
    monkeypatch.setattr(settings, "llm_input_cents_per_mtok", 300)
    monkeypatch.setattr(settings, "llm_output_cents_per_mtok", 1500)
    call = SimCall(session, tenant, now=NOW)
    call.say("Guten Tag")

    with caplog.at_level(logging.INFO, logger="sim.session"):
        call.finish()

    row = session.get(Call, call.call_id)
    assert row.model is None
    assert row.cost_cents is None
    assert usage_lines(caplog) == []


# --- Model switch and the usage line of the text phone (T-2.4 part 3) -----------


def test_scripted_is_the_stand_in_and_any_other_name_a_model(monkeypatch):
    monkeypatch.setattr(settings, "llm_base_url", "http://model.test/v1")

    def build(name: str):
        return make_llm(name, now=NOW, timezone="Europe/Berlin", menu=MenuNumbers)

    assert isinstance(build("scripted"), ScriptedLLM)
    named = build("qwen3:14b")
    assert isinstance(named, ChatCompletionsLLM)
    assert named.usage.model == "qwen3:14b"


def test_call_names_its_usage_for_the_terminal(session, tenant, monkeypatch):
    """The text phone configures no logging, so the log line with the tokens
    is not shown there: the call says it itself (Codex PR #211, P2)."""
    monkeypatch.setattr(settings, "llm_input_cents_per_mtok", 300)
    monkeypatch.setattr(settings, "llm_output_cents_per_mtok", 1500)
    llm = model_answering(
        '{"say": "Gern."}', {"prompt_tokens": 9000, "completion_tokens": 400}
    )
    call = SimCall(session, tenant, llm=llm, now=NOW)
    call.say("Guten Tag")
    call.finish()

    line = call.usage_line()

    assert line is not None
    assert "test-model" in line
    assert "1 request" in line
    assert "9000" in line and "400" in line
    assert "4 cents" in line


def test_model_that_is_not_usable_opens_no_call(session, tenant, monkeypatch):
    """The model client is built before the call row is written: a model
    without a server must not leave an open call behind (own review of PR
    #235)."""
    monkeypatch.setattr(settings, "llm_base_url", "")

    with pytest.raises(LLMError):
        SimCall(session, tenant, model="qwen3:14b", now=NOW)

    assert session.scalars(select(Call)).all() == []


def test_call_on_the_stand_in_has_no_usage_line(session, tenant):
    call = SimCall(session, tenant, now=NOW)
    call.say("Guten Tag")
    call.finish()

    assert call.usage_line() is None


def test_the_call_limit_is_the_tenants_on_the_text_phone_too(
    session, tenant, monkeypatch
):
    """The text phone, the dev phone and the evals end a call at the limit in
    `service_config`, as the phone line does, not at the setting (#207).
    Checked on what the loop is built with: a limit of 0 against the real
    clock would depend on the clock moving between two reads."""
    from api.models import ServiceConfig
    from sim import session as sim_session

    built = {}

    class Recording(loop.ConversationLoop):
        def __init__(self, *args, **kwargs):
            built.update(kwargs)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(sim_session, "ConversationLoop", Recording)
    session.get(ServiceConfig, tenant.id).max_call_seconds = (
        settings.max_call_seconds + 1
    )
    session.flush()

    SimCall(session, tenant, now=NOW, external_session_id=f"sim-{uuid.uuid4()}")

    assert built["max_call_seconds"] == settings.max_call_seconds + 1
