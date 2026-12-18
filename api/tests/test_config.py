"""Settings: production refuses to start on a token anyone knows."""

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from api.config import TOKEN_PLACEHOLDER, VOICE_MODEL_HOSTS, Settings
from api.domain.customers.phone import E164

_REPO_ROOT = Path(__file__).resolve().parents[2]

LONG_ENOUGH = "k" * 32


def _settings(**values: Any) -> Settings:
    # No .env: only what the test names, and what it sets with monkeypatch.
    # pydantic-settings takes `_env_file` at runtime; without its mypy plugin
    # the signature mypy sees holds the fields only.
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def test_the_placeholder_is_what_the_example_file_ships():
    """The guard knows the placeholder by value; the example must not drift."""
    example = (_REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assert f"AGENT_API_TOKEN={TOKEN_PLACEHOLDER}" in example.splitlines()


@pytest.mark.parametrize(
    "token",
    [
        TOKEN_PLACEHOLDER,
        "",
        "short",
        "k" * 31,
        " " * 32,
        " " * 12 + TOKEN_PLACEHOLDER,
        TOKEN_PLACEHOLDER + " " * 12,
        " " * 16 + "short" + " " * 16,
        " " + LONG_ENOUGH,
        LONG_ENOUGH + " ",
        "k" * 16 + " " + "k" * 16,
        "\u00a0" + LONG_ENOUGH,
        LONG_ENOUGH + "\t",
    ],
)
def test_production_does_not_start_on_a_weak_token(token):
    with pytest.raises(ValidationError, match="AGENT_API_TOKEN"):
        _settings(env="prod", agent_api_token=token)


def test_an_unknown_environment_counts_as_production():
    """`ENV=production` or a typo must not be the way around the guard."""
    with pytest.raises(ValidationError, match="AGENT_API_TOKEN"):
        _settings(env="production", agent_api_token=TOKEN_PLACEHOLDER)


def test_production_starts_on_a_long_random_token():
    assert _settings(env="prod", agent_api_token=LONG_ENOUGH).env == "prod"


@pytest.mark.parametrize("env", ["dev", "test"])
def test_development_and_tests_keep_their_short_tokens(env):
    """`ci-token` and the placeholder of a copied .env.example keep working."""
    assert _settings(env=env, agent_api_token=TOKEN_PLACEHOLDER).env == env
    assert _settings(env=env, agent_api_token="ci-token").env == env


def test_the_error_does_not_print_the_token():
    with pytest.raises(ValidationError) as failure:
        _settings(env="prod", agent_api_token="short-secret")
    assert "short-secret" not in str(failure.value)


# Security audit of 15.10.2026, #252 finding 5: the proxy offers /v1/kitchen/*
# to the internet, so the bridge token gets the agent token's strength rule.
@pytest.mark.parametrize(
    "token", [TOKEN_PLACEHOLDER, "short", "k" * 31, "k" * 16 + " " + "k" * 16]
)
def test_production_does_not_start_on_a_weak_kitchen_token(token):
    with pytest.raises(ValidationError, match="KITCHEN_BRIDGE_TOKEN"):
        _settings(env="prod", agent_api_token=LONG_ENOUGH, kitchen_bridge_token=token)


def test_production_refuses_the_agent_token_as_kitchen_token():
    """One leaked value must not open both the tools and the kitchen slips."""
    with pytest.raises(ValidationError, match="KITCHEN_BRIDGE_TOKEN"):
        _settings(
            env="prod", agent_api_token=LONG_ENOUGH, kitchen_bridge_token=LONG_ENOUGH
        )


def test_production_starts_without_a_bridge_or_with_a_strong_kitchen_token():
    """Empty keeps /v1/kitchen/* closed, as before."""
    assert _settings(env="prod", agent_api_token=LONG_ENOUGH).kitchen_bridge_token == ""
    other = "b" * 32
    assert (
        _settings(
            env="prod", agent_api_token=LONG_ENOUGH, kitchen_bridge_token=other
        ).kitchen_bridge_token
        == other
    )


def test_the_api_and_voice_start_with_the_n8n_user_alone():
    """Compose hands every service the user and only the dispatcher the
    password (#359); the dispatcher checks it (test_events_dispatcher.py)."""
    assert _settings(env="prod", agent_api_token=LONG_ENOUGH).env == "prod"
    with_user_only = _settings(
        env="prod", agent_api_token=LONG_ENOUGH, n8n_basic_auth_user="maex"
    )
    assert with_user_only.n8n_basic_auth_password == ""


def test_development_keeps_short_kitchen_and_n8n_values():
    values = _settings(
        env="dev",
        kitchen_bridge_token="bridge",
        n8n_basic_auth_user="maex",
        n8n_basic_auth_password="change_me",
    )
    assert values.kitchen_bridge_token == "bridge"


@pytest.mark.parametrize(("sent", "unsent"), [(7, 21), (21, 20)])
def test_outbox_rows_never_go_before_their_payload_period(sent, unsent):
    """Repo audit 27.10.2026, finding 10: the row delete ignores the status, so
    a row period below the unsent one would drop a kitchen slip still pending."""
    with pytest.raises(ValidationError, match="RETENTION_OUTBOX_ROW_DAYS"):
        _settings(
            retention_outbox_row_days=20,
            retention_outbox_sent_days=sent,
            retention_outbox_unsent_days=unsent,
        )


def test_an_outbox_row_period_equal_to_the_payload_periods_passes():
    values = _settings(
        retention_outbox_row_days=21,
        retention_outbox_sent_days=21,
        retention_outbox_unsent_days=21,
    )
    assert values.retention_outbox_row_days == 21


@pytest.mark.parametrize(
    "name", ["retention_guest_details_days", "retention_callback_days"]
)
@pytest.mark.parametrize("days", [14, 36])
def test_a_copy_in_an_outbox_payload_never_outlives_its_row(name, days):
    """#207: guest details at 14 days stayed 30 in a payload never sent (the
    default unsent period), and a slip claimed on that last day keeps its
    payload the 7 days of a sent one on top."""
    with pytest.raises(ValidationError, match=name.upper()):
        _settings(**{name: days})


def test_a_row_period_as_long_as_the_longest_payload_passes():
    values = _settings(retention_guest_details_days=37, retention_callback_days=37)
    assert values.retention_guest_details_days == 37


def test_the_default_outbox_periods_pass():
    values = _settings()
    assert values.retention_outbox_row_days == 90
    assert values.retention_outbox_unsent_days == 30
    assert values.retention_outbox_sent_days == 7


@pytest.mark.parametrize(
    ("field", "name"),
    [
        ("gui_proxy_secret", "GUI_PROXY_SECRET"),
        ("voice_media_token", "VOICE_MEDIA_TOKEN"),
    ],
)
def test_production_refuses_a_token_shared_with_the_agent_token(field, name):
    """#687: only the kitchen token was compared with the agent token."""
    with pytest.raises(ValidationError, match=f"{name} must differ"):
        _settings(env="prod", agent_api_token=LONG_ENOUGH, **{field: LONG_ENOUGH})


def test_production_refuses_the_proxy_secret_as_the_media_token():
    with pytest.raises(ValidationError, match="VOICE_MEDIA_TOKEN must differ"):
        _settings(
            env="prod",
            agent_api_token=LONG_ENOUGH,
            gui_proxy_secret="p" * 64,
            voice_media_token="p" * 64,
        )


def test_dev_may_share_tokens():
    assert _settings(env="dev", gui_proxy_secret="x" * 40, voice_media_token="x" * 40)


@pytest.mark.parametrize(
    "number",
    [
        "07215551234",
        "0049 721 5551234",
        "+49 721 5551234",
        "+4907215551234x",
        "+497215551234\n",
        "",
    ],
)
@pytest.mark.parametrize("env", ["dev", "prod"])
def test_no_process_starts_on_a_team_phone_outside_e164(number, env):
    """#861: the staff sheet offers and stores E.164 numbers only and the
    dialplan compares as written, so a national TEAM_PHONE was a standard the
    staff could never go back to. Refused in every environment; the message
    leaves the number out, which may be somebody's own mobile."""
    with pytest.raises(ValidationError, match="TEAM_PHONE") as refused:
        _settings(env=env, agent_api_token=LONG_ENOUGH, team_phone=number)
    assert "5551234" not in str(refused.value)


def test_the_team_phone_check_reads_the_number_rule_of_the_domain():
    """Config sits below the domain and keeps its own copy of the rule."""
    from api.config import TEAM_PHONE_FORM

    assert TEAM_PHONE_FORM.pattern == E164.pattern
    assert _settings(team_phone="+497215551234").team_phone == "+497215551234"


def test_the_ring_threshold_of_a_caller_who_left_is_five_seconds():
    """Maxi's decision of 26.11.2026 (#1046, #1062): a caller who hung up
    before a team leg answered leaves a card once the team rang this long."""
    assert _settings().voice_left_min_ring_seconds == 5.0
    assert _settings(voice_left_min_ring_seconds=8).voice_left_min_ring_seconds == 8
    for wrong in (-1, 31, float("inf"), float("nan")):
        with pytest.raises(ValidationError):
            _settings(voice_left_min_ring_seconds=wrong)


def test_the_turn_end_defaults_to_the_ears_own_and_stays_in_bounds():
    """L4 of #1104 (Maxi, 18.12.2026): the ear's silence before a turn ends is
    a setting, by default the measured 0.7 s of the adapter. The floor keeps
    it longer than the pad the engine hears after the speech."""
    from api.telephony.adapters.stt_whisper import TURN_END_SECONDS

    assert _settings().voice_turn_end_seconds == TURN_END_SECONDS
    assert _settings(voice_turn_end_seconds=0.5).voice_turn_end_seconds == 0.5
    for wrong in (0.3, 1.6, "", float("inf"), float("nan")):
        with pytest.raises(ValidationError):
            _settings(voice_turn_end_seconds=wrong)


def test_the_shared_settings_are_built_once():
    """Built on first use, not on import (#983 point 1), then one object."""
    import api.config
    from api.config import settings

    assert isinstance(settings, Settings)
    assert api.config.settings is settings


@pytest.mark.parametrize(
    "name", ["ALLERGEN_ANSWERS", "VOICE_EAR_MEASURE", "RECORDING_ENABLED"]
)
def test_a_blank_switch_starts_with_its_default(name, monkeypatch):
    """A switch written as `NAME=` in .env is off, its default, instead of
    a validation error that stops every process at start (#1133 item 5)."""
    monkeypatch.setenv(name, "")

    assert getattr(_settings(), name.lower()) is False


@pytest.mark.parametrize("value", ["yes-please", "2"])
def test_a_switch_with_a_wrong_word_still_refuses_to_start(value, monkeypatch):
    """Only the blank line is read as the default: a typo is no silent off."""
    monkeypatch.setenv("ALLERGEN_ANSWERS", value)

    with pytest.raises(ValidationError, match="allergen_answers"):
        _settings()


@pytest.mark.parametrize("blank", ["", "  "])
def test_a_blank_model_host_list_is_the_default_not_a_refusal(blank, monkeypatch):
    """`VOICE_MODEL_HOSTS=` in .env, as the blank lines around it: the
    workbench's own model still answers (#1158)."""
    monkeypatch.setenv("VOICE_MODEL_HOSTS", blank)
    assert _settings().voice_model_hosts == VOICE_MODEL_HOSTS


def test_a_listed_model_host_is_kept_as_written(monkeypatch):
    monkeypatch.setenv("VOICE_MODEL_HOSTS", "model.invalid")
    assert _settings().voice_model_hosts == "model.invalid"
