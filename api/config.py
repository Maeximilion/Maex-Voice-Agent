"""Einstellungen aus der Umgebung. Keine Werte hier hartkodieren."""

import re
from typing import TYPE_CHECKING, Any, Literal, Self

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Kept importable from here, "X as X" for strict mypy: the stack imports them so.
from api.core.tokens import (
    LOCAL_ENVS as LOCAL_ENVS,
)
from api.core.tokens import (
    TOKEN_MIN_LENGTH as TOKEN_MIN_LENGTH,
)
from api.core.tokens import (
    TOKEN_PLACEHOLDER as TOKEN_PLACEHOLDER,
)
from api.core.tokens import (
    valid_production_token as valid_production_token,
)

# The team number of .env.example: no telephone answers it (#687).
TEAM_PHONE_PLACEHOLDER = "+49000000000"
# E.164, the rule of `domain/customers/phone.py` (E164), which config sits below.
TEAM_PHONE_FORM = re.compile(r"^\+[1-9][0-9]{6,14}$")

# Upper limit of every deletion period in days (api/jobs/retention.py).
MAX_RETENTION_DAYS = 3660
# The model hosts `voice` takes by default: the workbench's own model server.
VOICE_MODEL_HOSTS = "localhost,127.0.0.1,::1,host.docker.internal"


class Settings(BaseSettings):
    # hide_input_in_errors: a value that fails validation is a secret or sits next
    # to one, and the error goes to the log.
    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", hide_input_in_errors=True
    )

    env: str = "dev"
    log_level: str = "INFO"

    database_url: str = "postgresql+psycopg://maex:change_me@db:5432/maex_agent"
    agent_api_token: str = TOKEN_PLACEHOLDER
    # Shared by Caddy and the API: outside dev and test the operations view
    # answers only requests that carry it, i.e. came through Caddy and its
    # Basic-Auth (api/core/auth.py, docs/13 §3). Empty closes the view there.
    gui_proxy_secret: str = ""

    tenant_name: str = "Pilotbetrieb"
    tenant_timezone: str = "Europe/Berlin"
    team_phone: str = TEAM_PHONE_PLACEHOLDER
    # The other numbers the dialplan transfers to (deploy/asterisk/render.sh),
    # comma-separated: the only ones the staff may set as today's team number
    # (#570 b), since the dialplan dials no other (T-10.13).
    transfer_targets: str = ""
    # The public host name of the operations view, as Caddy serves it: the
    # host of a setup link the stack makes (#571). Empty: the path alone.
    agent_domain: str = ""
    max_call_seconds: int = 420
    # Off (Maxi, 01.12.2026): the agent never states allergens. An allergy or
    # an ingredient question ends as the dish's kitchen note, nothing else. On
    # brings back the answers from `item_allergens` with all their guards and
    # the team callback for what no table answers (#798, L17).
    allergen_answers: bool = False
    # Written into a new tenant by the seed (service_config.privacy_notice_address,
    # docs/09 L4). Empty: none, and the greeting leaves the sentence out.
    privacy_notice_address: str = ""

    # Kalter Pfad: n8n und Dispatcher (docs/03 §outbox, docs/11 §events)
    n8n_webhook_url: str = "http://n8n:5678/webhook/maex"
    n8n_basic_auth_user: str = ""
    n8n_basic_auth_password: str = ""
    n8n_timeout_seconds: float = 10.0
    dispatcher_interval_seconds: float = 5.0
    dispatcher_batch: int = 20
    # Druckbruecke im Lokal (T-4.6): leer heisst, /v1/kitchen/* ist zu.
    kitchen_bridge_token: str = ""
    # The operator dashboard reads /v1/ops/* with it (#571, docs/23 §8). Empty: closed.
    ops_token: str = ""
    # The api's alias on its `ops` network: /v1/ops/* answers there only
    # (#888 C4, api/ops/network.py). Empty: no `ops` network, not checked.
    ops_network_host: str = ""
    # Betrieb, fuer den das Token gilt; ohne ihn ist /v1/kitchen/* zu. Jeder
    # andere tenant_id wird abgelehnt: ein Token oeffnet nie die Bons aller.
    kitchen_bridge_tenant_id: str = ""

    # Language model of the conversation core (T-2.4, docs/13 §0). Empty means
    # no model is configured: text phone and evals run on the scripted stand-in.
    llm_base_url: str = ""
    llm_model: str = ""
    llm_api_key: str = ""
    # Key of the Messages API for a `claude-*` model (`agent/messages_llm.py`,
    # T-5.3); such a model needs no `LLM_BASE_URL`.
    anthropic_api_key: str = ""
    llm_timeout_seconds: float = 15.0
    # Upper limit for one answer. A turn is a sentence or a tool call; a model
    # that reasons before it answers needs more.
    llm_max_output_tokens: int = 600
    # Sent as `reasoning_effort` when set. A reasoning model needs "none", or it
    # thinks until the output limit and answers nothing (docs/18 §5). Empty:
    # the parameter is not sent.
    llm_reasoning_effort: str = ""
    # A model server of our own that unloads an idle model: a call's start wakes
    # it once the model has not answered for this many seconds (#1105,
    # `agent/warm_up.py`). Two minutes less than the server's idle time. 0: off,
    # as for every hosted model.
    llm_warm_up_after_seconds: int = Field(default=0, ge=0)
    # Price of the model in cents per million tokens. Without both, the cost
    # of a call is unknown and stays empty; 0 is a price (a local model).
    llm_input_cents_per_mtok: int | None = Field(default=None, ge=0)
    llm_output_cents_per_mtok: int | None = Field(default=None, ge=0)
    # The model hosts `voice` may send real callers' words to: bare host names,
    # comma separated, no scheme or port; checked in every ENV (#1158 V2, C2;
    # Maxi 2026-12-12). The default names the workbench's own model server
    # only; a hosted model's host (a `claude-*` model's is api.anthropic.com) is
    # listed once its EU path and DPA exist (docs/09 U8). Any other host keeps
    # `voice` down: the dialplan rings the team (docs/20 §5).
    voice_model_hosts: str = VOICE_MODEL_HOSTS
    # Prices of the voice layer (docs/20 §7, §9, T-10.6), integer cents: the ear
    # per hour of audio, the mouth per million characters, a transfer leg per
    # hour. Without one the cost of a phone call is unknown and stays empty; 0
    # is a price (the local engines and the router of the test phase).
    voice_ear_cents_per_hour: int | None = Field(default=None, ge=0)
    voice_mouth_cents_per_mchar: int | None = Field(default=None, ge=0)
    voice_outbound_cents_per_hour: int | None = Field(default=None, ge=0)

    # Service `voice`, the own voice layer (docs/20 §7). It serves the tenant of
    # `tenant_name`. The telephone system presents the token as the password of Basic
    # credentials on the media connection and when the dialplan asks how a call
    # ended; without one `voice` does not start.
    voice_media_token: str = ""
    # The number the AI telephone answers (E.164). `voice` does not start when
    # the team number is this one: the team would ring us (docs/20 §5).
    voice_number: str = ""
    # Seconds of silence after a sentence before the code asks "Sind Sie noch
    # da?" (docs/20 §4). An assumption until real calls say otherwise.
    voice_silence_seconds: float = Field(default=8.0, gt=0)
    # A caller who hangs up after the handover and before a team leg answers
    # leaves a callback card only once the team rang this long (Maxi,
    # 26.11.2026, #1046, #1062); measured by the dialplan's `h`. At most 30, the
    # ring time of one leg: more would take the card of every caller who left
    # while the first leg rang (rule 5).
    voice_left_min_ring_seconds: float = Field(default=5.0, ge=0, le=30)
    # Ear and mouth by the names of their engines in
    # `telephony/adapters/speech_engines.py` (`EARS`, `MOUTHS`), the local
    # engines of the test phase (docs/20 §6).
    # `fake` is the drill pair of the workbench, an ear that hears nothing and
    # a mouth of noise, and is refused outside dev and test, as is the ear
    # `drill`, which hears "Ja" in a tone.
    voice_ear: str = ""
    voice_mouth: str = ""
    # Where the ear's engine runs: on the graphics card, or on the processor,
    # where it takes seconds for a sentence (docs/20 §11).
    voice_ear_device: Literal["cuda", "cpu"] = "cuda"
    # Test calls only (#678): one log line per utterance with the windows of
    # speech the detector counted, the floor, and what the engine heard, also
    # below the floor, where it is asked only for this.
    voice_ear_measure: bool = False
    # Silence after the caller's last word before the ear ends the turn
    # (`stt_whisper.TURN_END_SECONDS`, 0.7 s). Shorter cuts more callers who
    # pause (0.5 s: one spoken order in ten, docs/20 §11) and saved no time
    # (docs/22, run of 19.12.2026).
    # L4 of #1104 (Maxi, 18.12.2026): a setting for latency runs, the default
    # unchanged. The floor stays above the 0.3 s pad the engine hears. Outside dev
    # and test `voice` refuses less than 0.7 s (`telephony/app.py`, #1322 V2).
    voice_turn_end_seconds: float = Field(default=0.7, ge=0.4, le=1.5)
    # The mouth's voice, by the name of its file among the model files; empty
    # for the engine's own (`telephony/adapters/`). Which one is Maxi's to
    # hear (D4).
    voice_mouth_voice: str = ""
    # The first name the agent gives in the greeting, fitting the mouth's
    # voice; empty for none. The AI notice is said either way (docs/09 L1).
    agent_name: str = "Tom"
    # The recording of calls (docs/09 §1 L2, T-11.3). Off: no question is asked
    # and nothing is recorded. On only after the team's written consents (L11).
    recording_enabled: bool = False
    # Free megabytes on the disk of the recordings' folder below which a yes
    # records nothing and the call goes on (#252, audit of 02.11.2026): it is
    # the database's disk too. 2048: Postgres lets its write-ahead log grow to
    # 1 GB by default, and an hour of a recorded team leg is about 60 MB. 0
    # switches the check off.
    recording_min_free_mb: int = Field(default=2048, ge=0)

    menu_fuzzy_threshold_high: float = 0.72
    menu_fuzzy_threshold_low: float = 0.45

    # Anrufprotokoll (docs/17): Loeschfrist der CSV in Tagen, D10
    call_log_retention_days: int | None = None

    # Deletion periods in days (docs/03 "Loeschkonzept", decided by Maxi with
    # the legal check on 20.10.2026, L8, L13), kept by api/jobs/retention.py.
    # At least one day: 0 would strip the orders the kitchen is cooking. At most
    # ten years: a larger value overflows the date arithmetic of start_call
    # and of every pass (ultrareview PR #371).
    retention_caller_id_days: int = Field(default=90, ge=1, le=MAX_RETENTION_DAYS)
    # Name, phone, notes and customer link on orders and reservations.
    retention_guest_details_days: int = Field(default=90, ge=1, le=MAX_RETENTION_DAYS)
    # Phone and summary of a callback, counted from when it was done.
    retention_callback_days: int = Field(default=90, ge=1, le=MAX_RETENTION_DAYS)
    # A customer and their addresses, from the last contact: 24 months.
    retention_customer_days: int = Field(default=730, ge=1, le=MAX_RETENTION_DAYS)
    retention_outbox_sent_days: int = Field(default=7, ge=1, le=MAX_RETENTION_DAYS)
    retention_outbox_unsent_days: int = Field(default=30, ge=1, le=MAX_RETENTION_DAYS)
    retention_outbox_row_days: int = Field(default=90, ge=1, le=MAX_RETENTION_DAYS)
    retention_audit_log_days: int = Field(default=365, ge=1, le=MAX_RETENTION_DAYS)
    # A caller's allergy note goes this many business days after the one of the
    # order or reservation; 0 is the night after (L13).
    retention_allergy_note_days: int = Field(default=0, ge=0, le=MAX_RETENTION_DAYS)
    # A call recording, from its start (L2, T-11.3); the question names this
    # number. A withdrawal does not wait for it.
    retention_recording_days: int = Field(default=30, ge=1, le=MAX_RETENTION_DAYS)
    # An answer to a consent question goes at the end of this many calendar
    # years after the year it was given (Maxi, 26.10.2026): the proof of a
    # consent for as long as a claim can arise (§§ 195, 199 BGB).
    retention_consent_log_years: int = Field(default=3, ge=1, le=10)
    # The request log of data subjects (U2, accepted 02.11.2026): the details
    # go this many months after the answer, the thin row at the end of this
    # many calendar years after its year. At most 12 months, so the details
    # never outlast the row.
    retention_request_details_months: int = Field(default=3, ge=1, le=12)
    retention_request_log_years: int = Field(default=3, ge=1, le=10)
    # How often the dispatcher process runs the job. Each pass only does what is
    # due, so a restart or a missed pass is caught up by the next one.
    retention_interval_seconds: float = Field(default=3600.0, gt=0, le=86400)

    # Local hour from which the daily push about orders nobody marked as typed
    # into the register goes out, once per business day (T-11.6, L18). From 5:
    # a business day starts at 05:00 (core/time.py), an earlier hour would
    # belong to the day before.
    register_report_hour: int = Field(default=10, ge=5, le=23)

    # Alarms and the day report for the operator (T-8.3, api/jobs/monitor.py),
    # posted straight to the push server, topic `ops`: n8n down is one of the
    # outages they report. Without the token the push is only logged.
    monitor_push_url: str = "http://push/"
    monitor_push_token: str = ""
    # Model cost of one business day above which the operator gets a push (D17:
    # at most 100 euros a month for all the technology).
    alarm_cost_per_day_cents: int = Field(default=300, ge=0)
    # Calls that ended with an error within an hour from which a push goes out.
    alarm_error_calls_per_hour: int = Field(default=3, ge=1)
    # Calls in a row without any audio of the caller (`calls.line_note`) from
    # which a push goes out: one is a muted telephone, a row of them one-way
    # audio on our side (#651). 0 switches it off.
    alarm_no_audio_calls: int = Field(default=3, ge=0)
    # Local hour from which the day report on the previous business day goes out.
    monitor_report_hour: int = Field(default=8, ge=5, le=23)
    # Where the monitor reaches `voice` (T-8.3); empty on a stack without it.
    voice_url: str = ""
    # Minutes without a poll after which the print bridge counts as silent, while
    # pickup or delivery is open (domain/status/bridge.py).
    alarm_bridge_silent_minutes: int = Field(default=5, ge=1)
    # Hours without a good backup after which a push goes out; 0 switches it off.
    alarm_backup_hours: int = Field(default=26, ge=0)

    @field_validator(
        "allergen_answers", "voice_ear_measure", "recording_enabled", mode="before"
    )
    @classmethod
    def _blank_switch_is_off(cls, value: Any) -> Any:
        """`NAME=` in .env is the switch's default, off, not a start failure
        (#1133). Any other word still goes through the strict bool parsing."""
        return False if isinstance(value, str) and not value.strip() else value

    @field_validator("voice_model_hosts", mode="before")
    @classmethod
    def _blank_list_is_the_default(cls, value: Any) -> Any:
        """`VOICE_MODEL_HOSTS=` is the default list, not a voice that refuses
        even the workbench's own model."""
        return (
            VOICE_MODEL_HOSTS if isinstance(value, str) and not value.strip() else value
        )

    @model_validator(mode="after")
    def _outbox_rows_outlive_their_payloads(self) -> Self:
        """The row delete of api/jobs/retention.py goes by age, whatever the
        status: a row period below the unsent one would drop a kitchen slip
        still pending (repo audit of 27.10.2026, finding 10)."""
        if self.retention_outbox_row_days < max(
            self.retention_outbox_sent_days, self.retention_outbox_unsent_days
        ):
            raise ValueError(
                "RETENTION_OUTBOX_ROW_DAYS must be at least "
                "RETENTION_OUTBOX_SENT_DAYS and RETENTION_OUTBOX_UNSENT_DAYS"
            )
        return self

    @model_validator(mode="after")
    def _team_phone_in_e164(self) -> Self:
        """TEAM_PHONE in E.164, in every environment (#861): the dialplan
        compares a team number as written, and the staff choose and store
        E.164 numbers only, so a national standard could never be chosen
        again. The number stays out of the message: it can be a mobile."""
        if not TEAM_PHONE_FORM.fullmatch(self.team_phone):
            raise ValueError("TEAM_PHONE must be written in E.164, as +49...")
        return self

    @model_validator(mode="after")
    def _payload_copies_go_before_their_rows(self) -> Self:
        """Order, reservation and callback payloads copy name, phone, notes and
        summary. A payload lives up to the unsent period, then the sent one when
        the bridge claims the slip on that last day: a shorter row period would
        keep the copy after the row lost it (#207)."""
        payload = self.retention_outbox_unsent_days + self.retention_outbox_sent_days
        for name in ("retention_guest_details_days", "retention_callback_days"):
            if getattr(self, name) < payload:
                raise ValueError(
                    f"{name.upper()} must be at least RETENTION_OUTBOX_UNSENT_DAYS "
                    "plus RETENTION_OUTBOX_SENT_DAYS"
                )
        return self

    @model_validator(mode="after")
    def _production_needs_real_tokens(self) -> Self:
        """Refuse to start outside dev and test on a token anyone can know.

        The agent token is all that stands between the network and the write
        tools. A server set up from .env.example with the line left as it is,
        or left out, would otherwise run on a value printed in this repository.
        The kitchen token is offered to the internet by the proxy
        (/v1/kitchen/*) and gets the same rule when it is set (security audit
        of 15.10.2026, #252 finding 5); the n8n password is checked by the
        dispatcher, the one process that has it (api/events/dispatcher.py). The values themselves stay out of the messages: they end
        up in a log.
        """
        if self.env in LOCAL_ENVS:
            return self
        rule = (
            f"is the placeholder, contains whitespace, or is shorter than "
            f"{TOKEN_MIN_LENGTH} characters; set a random one in .env "
            "(openssl rand -hex 32)"
        )
        if not valid_production_token(self.agent_api_token):
            raise ValueError(f"AGENT_API_TOKEN {rule}")
        kitchen = self.kitchen_bridge_token
        if kitchen and not valid_production_token(kitchen):
            raise ValueError(f"KITCHEN_BRIDGE_TOKEN {rule}")
        # Every pair differs: one value copied into another line would hand the
        # agent token to Caddy's site file or the Asterisk container (#687).
        named = {
            "AGENT_API_TOKEN": self.agent_api_token,
            "KITCHEN_BRIDGE_TOKEN": kitchen,
            "GUI_PROXY_SECRET": self.gui_proxy_secret,
            "VOICE_MEDIA_TOKEN": self.voice_media_token,
        }
        seen: dict[str, str] = {}
        for name, value in named.items():
            if value and value in seen:
                raise ValueError(f"{name} must differ from {seen[value]}")
            if value:
                seen[value] = name
        ops = self.ops_token
        if ops and not valid_production_token(ops):
            raise ValueError(f"OPS_TOKEN {rule}")
        others = (
            self.agent_api_token,
            kitchen,
            self.gui_proxy_secret,
            self.voice_media_token,
            self.monitor_push_token,
        )
        # The dashboard holds every stack's ops token: none may open anything else.
        if ops and ops in others:
            raise ValueError("OPS_TOKEN must differ from every other token")
        return self


# Built on first use, not on import (#983 point 1): a tool that imports this
# module for `Settings` alone, as scripts/call_log.py does, still starts on an
# invalid .env and reports it itself. `from api.config import settings` builds
# it at that import, so the API stops on an invalid .env at start as before.
if TYPE_CHECKING:
    settings: Settings
else:

    def __getattr__(name: str) -> Any:
        if name == "settings":
            built = globals()["settings"] = Settings()
            return built
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
