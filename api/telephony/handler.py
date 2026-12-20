"""Provider-neutral call handler: events from the line in, agent core and call log behind.

Every adapter feeds this one handler, so what happens on a call does not depend on
the provider (docs/11 §telephony). The code, not the model, says the AI disclosure
before anything else (docs/05 §6). The mode decides whether the agent answers at
all (docs/02 §4). Each turn runs through the same `agent/loop.py` as `sim/` and the
evals; when the conversation says transferred or over, the handler dials the team
or says goodbye and hangs up. It closes the call log when the adapter reports the
end of the leg (`on_call_ended`), not when it asks for it: the last sentence is
still playing then, and the line may still fail.

Every failure ends with the team (CLAUDE.md §2 rule 5): an exception anywhere in a
call, from the database, the model or the adapter, is answered with the outage
sentence and a transfer to the team extension. If even that transfer fails, the
error is raised to whoever fed the event, and the line in front of the handler
has to reach the team: with the own voice layer the call session ends as failed
without a hangup (`telephony/session.py`) and the dialplan rings the team
(docs/02 §5, docs/20 §5).

Live calls are held in this process. A turn for a call this process does not know
(after a restart) goes to the team instead of being answered without context.

With the own voice layer (docs/20 §4) the handler also says which sentence the
caller may talk over, answers a silent line with two questions from the code
before it ends the call, and sends a call whose ear or mouth failed to the team.

With `RECORDING_ENABLED` the first sentence asks whether the call may be recorded
(docs/09 L2, `agent/recording.py`). The core takes the answer on a call the AI
answers, and the handler follows `state.recording` on the line. In mode `shadow`
no core runs: the handler takes the answer itself, and the call goes to the team
whatever it is, recorded only after a yes. A caller who hangs up before the line
hands such a call on leaves a callback card: the team never rang (#252 no. 9).
"""

import logging
import re
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from fractions import Fraction
from math import ceil

from sqlalchemy import text
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.orm import Session

from api.agent import recording
from api.agent.consent import recording_answer, stops_recording
from api.agent.escalation import arms_the_net, takes_for_a_person
from api.agent.guards import names_dish, note_said, note_unheard
from api.agent.llm import LLMClient, Usage, cost_cents
from api.agent.loop import SAY_HUMAN_ANSWER, SAY_NOT_A_PERSON, ConversationLoop
from api.agent.outcome import CLOSING_STAGES, call_outcome, call_usage, log_usage
from api.agent.prompt import build_system_prompt
from api.agent.state import ConversationState, initial_state, note_hole, number_stands
from api.config import settings
from api.core.logging import bind_call_id, get_logger, log
from api.core.time import utcnow
from api.domain.callbacks import team_missed
from api.domain.callbacks.create import SAY_NOTED
from api.domain.calls import (
    CallRouting,
    call_routing,
    current_team_phone,
    end_call,
    start_call,
    takes_call,
)
from api.domain.calls.consent import Answer
from api.domain.menu.items import active_count
from api.schemas.calls import (
    CALLER_ID_MAX_LENGTH,
    EndCallRequest,
    Outcome,
    StartCallRequest,
)
from api.telephony.key_terms import spoken_name
from api.telephony.port import TelephonyPort
from api.telephony.speech import SpeechUsage

# docs/05 §6. Drafts until the legal check in docs/09. It ends on what the caller
# answers: with `RECORDING_ENABLED` that is the recording question (`greeting`).
# Answered the way a person at the restaurant would, the restaurant's name
# first; the AI notice stays in the first sentence (docs/09 L1, Maxi 30.11.2026).
GREETING = "{name}, guten Tag, hier spricht {speaker}.{privacy} {ask}"
SPEAKER = "der KI-Assistent"
NAMED_SPEAKER = "{agent}, der KI-Assistent"
# Where the full privacy notice is (docs/09 L4), from service_config; left out
# while the restaurant has set none.
PRIVACY_POINTER = " Hinweise zum Datenschutz finden Sie unter {address}."
# Mode `shadow`, behind the answer to the recording question. Draft.
SAY_TO_THE_TEAM = "Ich verbinde Sie mit dem Restaurant."
SAY_OUTAGE = (
    "Bei mir hakt es gerade technisch. Ich verbinde Sie direkt mit dem Restaurant."
)
# The outage sentence when it is the first of the call, before the greeting
# (the database down at the start, a call this process does not know): the AI
# says it is one first (docs/09 L1), without the restaurant's name, which may
# not be readable then.
_SAY_AI_FIRST = "Hier ist der KI-Assistent des Restaurants."
SAY_OUTAGE_FIRST = f"{_SAY_AI_FIRST} {SAY_OUTAGE}"
# Instead of the outage sentence when the ear made nothing of the caller's
# speech twice in a row (`session.UNHEARD_LIMIT`): said plainly, and the team
# takes over (#1131, rule 5). Calling back later is the sentence after a team
# leg nobody answered (`ANNOUNCEMENTS`). No "mir" or "uns" next to "schlecht":
# heard back, it would read as a guest who fell ill (`escalation._FELL_ILL`).
SAY_BAD_LINE = (
    "Ich verstehe Sie leider sehr schlecht, vielleicht ist die Verbindung "
    "gerade schwach. Ich verbinde Sie mit dem Restaurant."
)
# The caller hears a goodbye before the line goes dead. The code adds it unless
# the agent's last sentence already parts ("bis dann" after a reservation, "bis
# gleich" after a pickup), so it is never said twice.
FAREWELL = "Danke für Ihren Anruf, auf Wiederhören."
# How long a call may ring while the model loads (`agent/warm_up.py` `ring`),
# counted from `on_call_started`, so the routing read is inside it. The dialplan
# gives `voice` 10 s to answer before the team rings (`Dial(...,10,...)` in
# `extensions.conf`); the 4 s left are for what the count does not see: the media
# connection and the ear's opening before it, the first sentence's audio after
# it. A test holds that margin to the dial timeout.
RING_SECONDS = 6.0
# After a team leg nobody answered, played by the dialplan from files the
# process renders at its start (`app.announce`), so it is heard with `voice`
# down too; by their file names. "noted" only once the card is written
# (`on_team_missed`), the other on anything else (docs/20 §5). Drafts.
SAY_NOBODY_ANSWERED = "Im Restaurant geht gerade leider keiner ran."
ANNOUNCEMENTS = {
    "missed_noted": f"{SAY_NOBODY_ANSWERED} {SAY_NOTED} {FAREWELL}",
    "missed_later": (
        f"{SAY_NOBODY_ANSWERED} Rufen Sie gern später nochmal an. {FAREWELL}"
    ),
}
# What the code asks into a silent line, in this order; after the last one the
# next silence ends the call with the farewell (docs/20 §4). Drafts.
STILL_THERE = (
    "Sind Sie noch da?",
    "Ich höre Sie leider nicht. Sind Sie noch dran?",
)
# In these stages nothing the agent says may be talked over: a read-back and
# its question are played to the end (rule 3), and so is what is said before a
# transfer.
_NOT_INTERRUPTIBLE = frozenset({"readback_pending", "transferred"})
_GOODBYE = re.compile(
    r"auf wiederh(ö|oe)ren|auf wiedersehen|tschüss|tschuess"
    r"|bis (dann|gleich|bald|später|spaeter|morgen)\b"
    r"|schönen (tag|abend)|schoenen (tag|abend)",
    re.IGNORECASE,
)

# Keys other than digits (`*`, `#`) only end an entry on the keypad.
_DIGIT = re.compile(r"[0-9]")
# Closed calls are remembered so a late event is ignored instead of being read
# as a call this process lost. Bounded: a restaurant line has a few hundred a day.
CLOSED_MEMORY = 10_000
# Numbers guests named in calls handed to the team, for the card of a team leg
# nobody answers; the call log keeps only the caller id. The report comes one
# to two minutes after the handover (the last sentence, a leg of 30 s per
# number tried: a listed one, the team's, TEAM_PHONE, one more after a change
# during the call), and an answered leg sends none: older entries are dropped
# at the next call's end, handover or report, so a number does not land on
# another call with the same id (Codex on PR #345, #861).
# shortcut: on a quiet line the last entry stays in memory until the next
# call ends; drop it on a timer if that matters (#861 review).
NAMED_PHONES_KEPT = 1000
NAMED_PHONE_SECONDS = 300.0
# How long the log of a call that ended as it should waits on a lock. Longer
# than the line's bound for a turn (`telephony/app.py`, `DB_TIMEOUT_MS`): after
# our hangup or transfer nobody waits on it, and a lock held for a moment must
# not cost the call its end (Codex on PR #298). Not for ever: the call's thread
# and its connection are given back when a lock is not coming free.
END_CALL_TIMEOUT_MS = 30_000

logger = get_logger(__name__)

SessionFactory = Callable[[], Session]
LLMFactory = Callable[[Session], LLMClient]


# A database that does not answer: lost, refused, or too slow for the line's
# bounds (statement and lock timeouts, a pool with no free connection). A
# second read of the team number would only wait out another timeout before
# the team rings (ledger #764, #926). A constraint or data error comes from a
# database that answers, and the number of now is read again (#710).
_DATABASE_DOWN = (OperationalError, InterfaceError, PoolTimeout)


class _CallGone(Exception):
    """The call went to the team in the middle of a turn: the voice failed on
    a sentence the core spoke inside it (`_speak_now`)."""


@dataclass
class _LiveCall:
    session_id: str
    session: Session
    call_id: uuid.UUID
    tenant_id: uuid.UUID
    team_phone: str
    state: ConversationState
    loop: ConversationLoop | None = None
    # The model client of this call, made by the factory and closed with the call.
    llm: LLMClient | None = None
    # Silences in a row that the code has answered with a question.
    silences: int = 0
    # The database stopped answering in this call (`_DATABASE_DOWN`): the
    # outage path dials `team_phone` unread, also when a failing voice takes
    # the call there a second time (#926).
    database_lost: bool = False
    # Its log is written, or being written: taken under the lock by the one
    # caller of `_finish` (`_claim`).
    finished: bool = False
    # The guest spoke of their health where no core turn hears it: the answer
    # in mode shadow, or words said into a protected sentence (#970). Only
    # this flag is kept, for the card's kitchen marker; never the words.
    health_heard: bool = False


class CallHandler:
    """Implements `port.CallEvents` for one tenant's line."""

    def __init__(
        self,
        port: TelephonyPort,
        *,
        tenant_id: uuid.UUID,
        session_factory: SessionFactory,
        llm_factory: LLMFactory,
        now: datetime | None = None,
        fallback_team_phone: str | None = None,
        warm_up: Callable[[float], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._port = port
        self._tenant_id = tenant_id
        self._session_factory = session_factory
        self._llm_factory = llm_factory
        # Wakes a model server that sleeps (`agent/warm_up.py`) and waits for it
        # at most the seconds it is given; never raises.
        self._warm_up = warm_up
        # A fixed instant keeps a played call reproducible; without it every event
        # runs on the real clock.
        self._now = now
        # What a call's length is measured with (`max_call_seconds`); a test
        # sets it instead of waiting.
        self._clock = clock
        # The only number left when the database cannot be read.
        self._fallback_team_phone = fallback_team_phone or settings.team_phone
        self._lock = threading.Lock()
        self._live: dict[str, _LiveCall] = {}
        # Calls the core has sent to the team or ended, until the adapter reports
        # the end of the leg; with the outcome to log, None to derive it.
        self._ending: dict[str, tuple[_LiveCall, Outcome | None]] = {}
        self._starting: set[str] = set()
        # Calls whose leg ended while they were still being opened; they are
        # closed as soon as the opening is done.
        self._ended_while_starting: set[str] = set()
        # The calls the agent took and whose leg has not ended: the count for
        # the limit of concurrent AI calls (D16, T-10.9). In memory: a call row
        # a crash left open in the database must not keep the agent off.
        self._ai_calls: set[str] = set()
        self._closed: OrderedDict[str, None] = OrderedDict()
        # What a card for a team leg nobody answers needs and only this
        # process knows: a number the guest named, the card the core wrote,
        # whether the guest spoke of an allergy (#956).
        self._named_phones: OrderedDict[
            str, tuple[str | None, str | None, bool, float]
        ] = OrderedDict()

    # -- events from the line ----------------------------------------------------

    def on_call_started(self, session_id: str) -> None:
        with self._lock:
            if self._known(session_id):
                return  # repeated start event: one call row, one greeting
            self._starting.add(session_id)

        arrived = self._clock()
        session: Session | None = None
        routing: CallRouting | None = None
        try:
            session = self._session_factory()
            routing = call_routing(session, self._tenant_id, self._now)
            caller_id = self._port.caller_id(session_id)
            if caller_id is not None and len(caller_id) > CALLER_ID_MAX_LENGTH:
                # No number is that long, and the dialplan does not bound it:
                # a call with a withheld number, never one refused (#674).
                caller_id = None
            call_id = start_call(
                session,
                StartCallRequest(
                    tenant_id=self._tenant_id,
                    external_session_id=session_id,
                    caller_id=caller_id,
                ),
                now=self._now,
            ).call_id
        except Exception:
            _close_quietly(session)
            # Out of the start and the decision in one step: an end of the
            # leg that comes after it finds the call closed, never a start
            # that is still running (Codex on PR #298).
            with self._lock:
                hung_up = session_id in self._ended_while_starting
                self._ended_while_starting.discard(session_id)
                self._starting.discard(session_id)
                self._remember_closed(session_id)
            if hung_up:
                # Nobody is on the line to hand to the team.
                logger.exception(
                    "call could not be opened, the caller had hung up already",
                    extra={"extra": {"session_id": session_id}},
                )
                return
            logger.exception(
                "call could not be opened, handing it to the team",
                extra={"extra": {"session_id": session_id}},
            )
            # Today's team number once it was read, not the environment's (#674).
            self._fail(session_id, None, routing.team_phone if routing else None)
            return

        bind_call_id(str(call_id))
        live = _LiveCall(
            session_id=session_id,
            session=session,
            call_id=call_id,
            tenant_id=self._tenant_id,
            # The number of this call's own legs (outage, shadow): read once,
            # never again while the database may be gone (docs/20, #683).
            team_phone=routing.team_phone,
            state=initial_state(call_id, self._tenant_id, caller_id=caller_id),
        )
        with self._lock:
            self._starting.discard(session_id)
            hung_up = session_id in self._ended_while_starting
            self._ended_while_starting.discard(session_id)
            takes = False
            if hung_up:
                self._remember_closed(session_id)
                self._claim(live)
            else:
                self._live[session_id] = live
                # The decision and the place in one step: two calls that start
                # at once cannot both take the last one (T-10.9).
                takes = takes_call(routing, len(self._ai_calls))
                if takes:
                    self._ai_calls.add(session_id)
        if routing.ai_answers and not takes and not hung_up:
            logger.info(
                "call limit reached, the team takes the call",
                extra={
                    "extra": {"session_id": session_id, "limit": routing.call_limit}
                },
            )
        routing = replace(routing, ai_answers=takes)
        if hung_up:
            # The end of the leg came while the call row was written (#207):
            # no greeting into a dead line, and the log is closed now.
            self._finish(live)
            return
        self._guarded(live, lambda: self._open(live, routing, arrived))

    def on_user_turn(self, session_id: str, text: str) -> None:
        live = self._lookup(session_id)
        if live is not None:
            self._guarded(live, lambda: self._turn(live, text))

    def on_dtmf(self, session_id: str, digits: str) -> None:
        """Digits from the keypad go to the agent as the caller's answer, the way a
        spoken number would. The agent never asks for keys (docs/05 §2); a caller
        who types a number anyway is understood."""
        keyed = "".join(_DIGIT.findall(digits))
        if keyed:
            self.on_user_turn(session_id, keyed)

    def on_silence(self, session_id: str) -> None:
        live = self._lookup(session_id)
        if live is not None:
            self._guarded(live, lambda: self._silent(live))

    def on_talked_over(self, session_id: str, text: str) -> None:
        """Also on a call the core was ending: a stop said into the farewell
        or the sentence before a transfer holds (L2, #522)."""
        with self._lock:
            ending = self._ending.get(session_id)
        live = ending[0] if ending is not None else self._lookup(session_id)
        if live is not None:
            self._guarded(
                live, lambda: self._talked_over(live, text, ending=ending is not None)
            )

    def on_unheard(
        self, session_id: str, unheard: str, *, by_key: bool = False
    ) -> None:
        live = self._lookup(session_id)
        if live is not None:
            self._guarded(
                live, lambda: note_unheard(live.state, unheard, by_key=by_key)
            )

    def on_unintelligible(self, session_id: str, *, over: bool) -> None:
        live = self._lookup(session_id)
        if live is not None:
            note_hole(live.state, over=over)

    def on_voice_failure(self, session_id: str, *, bad_line: bool = False) -> None:
        """Ear or mouth failed: the outage sentence, as far as it can still be
        spoken, and the team (rule 5). Also on a call the core was ending: a
        goodbye nobody may have heard is no reason to hang up. `bad_line`: the
        ear made nothing of the caller, who hears that instead (#1131)."""
        with self._lock:
            ending = self._ending.get(session_id)
        live = ending[0] if ending is not None else self._lookup(session_id)
        if live is not None:
            logger.error(
                "the voice layer failed, handing the call to the team",
                extra={"extra": {"session_id": session_id, "bad_line": bad_line}},
            )
            self._fail(session_id, live, bad_line=bad_line)

    def on_call_ended(
        self,
        session_id: str,
        speech: SpeechUsage | None = None,
        *,
        caller_hung_up: bool = False,
        line_failed: bool = False,
    ) -> None:
        with self._lock:
            self._ai_calls.discard(session_id)  # the leg is gone, its place is free
            # A team that answered sends no report (#861): what older calls
            # kept goes here; this call's own entry is fresh and stays.
            self._forget_old_named_phones()
            if session_id in self._starting:
                self._ended_while_starting.add(session_id)
                return  # `on_call_started` closes it once the call is open
            live, outcome = self._live.pop(session_id, None), None
            if live is None:
                live, outcome = self._ending.pop(session_id, (None, None))
            if live is None or not self._claim(live):
                return  # closed already, or never known
            self._remember_closed(session_id)
        # The caller hung up on the sentences before the transfer, so before
        # the line had it: the team never rang (#674). A transfer with nothing
        # said before it reaches the line at once.
        # The same for the outage sentence of a failed turn (`_fail`): its
        # call is in `_ending` as an error, and a sentence is always said
        # before its transfer (#741). The outcome stays "error".
        unheard_handover = caller_hung_up and (
            outcome == "error"
            or (live.state.greeted and live.state.stage == "transferred")
        )
        if unheard_handover and outcome is None:
            outcome = "abandoned"
        # A failed session: the dialplan rings the team after this write.
        self._finish(live, outcome, speech=speech, caller_waits=line_failed)
        if unheard_handover or (
            caller_hung_up and live.loop is None and live.state.recording is not None
        ):
            # Or mode shadow with the recording question, hung up on. The card
            # is the team's only notice then (#252 no. 9).
            with self._lock:
                phone, summary, kitchen_note, _ = self._named_phones.pop(
                    session_id, (None, None, False, 0.0)
                )
            self._card(
                session_id,
                phone=phone,
                summary=summary,
                # Also an allergy said over the question before any handover
                # kept it (#970).
                kitchen_note=kitchen_note or live.health_heard,
                rang=False,
            )

    def on_team_missed(
        self, session_id: str, *, left: bool = False, rang: bool = True
    ) -> bool:
        with self._lock:
            self._forget_old_named_phones()
            phone, summary, kitchen_note, _ = self._named_phones.pop(
                session_id, (None, None, False, 0.0)
            )
        return self._card(
            session_id,
            phone=phone,
            summary=summary,
            kitchen_note=kitchen_note,
            rang=rang,
            left=left,
        )

    def team_phone(self) -> str:
        """The number the team is at now, for the legs the dialplan dials on
        its own (#835): `voice` crashed in the call, ended it with no transfer
        to a listed number, or a listed number nobody took. Asked at the call's
        start and before each such leg (#861). Empty when the database cannot
        be read: the dialplan keeps the number it had, TEAM_PHONE of its
        environment at the start (rule 5). Never raises."""
        session: Session | None = None
        try:
            session = self._session_factory()
            return current_team_phone(session, self._tenant_id, self._now)
        except Exception as exc:  # noqa: BLE001 - the dialplan has its own number
            logger.error(
                "the team number for the dialplan could not be read",
                extra={"extra": {"error": type(exc).__name__}},
            )
            return ""
        finally:
            _close_quietly(session)

    def on_recording_stopped(self, session_id: str) -> bool:
        session: Session | None = None
        try:
            session = self._session_factory()
            return recording.withdrawn_on_the_team_leg(
                session, self._tenant_id, session_id, self._now
            )
        except Exception as exc:  # noqa: BLE001 - the dialplan deleted the file
            logger.error(
                "the stop of a recorded team leg was not logged",
                extra={
                    "extra": {"session_id": session_id, "error": type(exc).__name__}
                },
            )
            return False
        finally:
            _close_quietly(session)

    # -- the call ----------------------------------------------------------------

    def _open(self, live: _LiveCall, routing: CallRouting, arrived: float) -> None:
        if settings.recording_enabled and routing.mode == "shadow":
            # The AI takes no call in this mode, so the question comes before
            # the team rings, and its first sentence still names the AI (L2).
            self._ask_recording(live, routing)
            return
        if not routing.ai_answers:
            # Agent switched off or in shadow mode: the team takes the call, and
            # the agent says nothing at all.
            self._transfer(live, routing.team_phone)
            return
        # First of all: the call rings on while the model loads, so the first
        # turn finds it loaded; at most until `RING_SECONDS` after its arrival.
        if self._warm_up is not None:
            self._warm_up(RING_SECONDS - (self._clock() - arrived))
        live.llm = self._llm_factory(live.session)
        live.loop = ConversationLoop(
            live.session,
            live.llm,
            # The same prompt as the text phone and the evals (sim/session.py):
            # a real model learns the tools from it.
            build_system_prompt(tools=True),
            # The tenant's limit, not the setting of the same name: that one
            # is only what the seed writes into a new tenant.
            max_call_seconds=routing.max_call_seconds,
            # Only here a guest holds a receiver and waits (#252).
            turn_deadline_seconds=routing.turn_deadline_seconds,
            now=self._now,
            clock=self._clock,
            speak=lambda text: self._speak_now(live, text),
        )
        if settings.recording_enabled:
            self._ask_recording(live, routing)
            return
        live.state.greeted = True
        self._port.say(live.session_id, greeting(routing))

    def _ask_recording(self, live: _LiveCall, routing: CallRouting) -> None:
        """Played to the end like every first sentence: only a yes to a
        question heard to the end counts."""
        live.state.greeted = True
        live.state.recording = "asked"
        self._port.say(live.session_id, greeting(routing, ask=recording.question()))

    def _follow_recording(self, live: _LiveCall, before: str | None) -> None:
        """What the core decided in a turn, on the line, before its sentences."""
        state = live.state
        if state.recording == before:
            return
        if state.recording == "on" and state.recording_file:
            self._port.start_recording(live.session_id, state.recording_file)
        elif state.recording == "withdrawn":
            self._port.stop_recording(live.session_id, discard=True)

    def _to_the_team_after_the_question(self, live: _LiveCall, answer: Answer) -> None:
        """Mode `shadow`: the answer decides only whether the team leg is
        recorded. A human is no price of a no, and an error ends with the team
        like everything else, without a recording."""
        bind_call_id(str(live.call_id))
        recording.settle(live.session, live.state, answer, self._now)
        if live.state.recording == "on":
            self._port.record_team_leg(live.session_id)
            self._port.say(live.session_id, recording.SAY_HOW_TO_STOP)
        self._port.say(live.session_id, SAY_TO_THE_TEAM)
        self._transfer(live, self._team_phone(live))

    def _talked_over(self, live: _LiveCall, text: str, *, ending: bool) -> None:
        """Into a read-back or another protected sentence, or into the last
        sentence before the call ends (`ending`): no turn, and what was said
        to the guest stands. Only the withdrawal counts, and an allergy among
        the words: for the kitchen marker of a missed team leg (#970), and
        for the core, which keeps it or, while a draft waits for its yes or an
        offer for its answer, takes the words as a turn
        (`ConversationLoop.heard_over`, #1003). Never at `ending`: the core
        only keeps it, for the cards written when the call closes."""
        if not live.health_heard and arms_the_net(text):
            live.health_heard = True
            if ending and self._to_the_team(live):
                # Into the sentence before a transfer or the outage sentence:
                # the line kept what the card needs already, without it. Not
                # into a farewell: no report would ever take the entry.
                self._keep_named_phone(live)
        if live.loop is not None and live.loop.heard_over(
            live.state, text, ending=ending
        ):
            # A turn like any other: the core takes a stop among the words
            # itself, after the sentence they answer (`run_turn`), and the
            # notice here would have become that sentence (#1003 review).
            self._turn(live, text)
            return
        if live.state.recording != "on" or not stops_recording(text):
            return
        recording.withdraw(live.session, live.state, self._now)
        self._follow_recording(live, "on")
        if ending:
            return  # nothing is said behind the farewell or the transfer sentence
        self._port.say(live.session_id, recording.SAY_RECORDING_STOPPED)
        # The notice is the last sentence heard: an "Okay" answers it, not the
        # read-back or the question it was said into (rule 3, L13).
        note_said(live.state, recording.SAY_RECORDING_STOPPED)

    def _to_the_team(self, live: _LiveCall) -> bool:
        """The call ending is a handover to the team or an outage."""
        with self._lock:
            ending = self._ending.get(live.session_id)
        failed = ending is not None and ending[1] == "error"
        return failed or live.state.stage == "transferred"

    def _turn(self, live: _LiveCall, text: str) -> None:
        if live.loop is None:
            if live.state.recording != "asked":
                raise RuntimeError("turn on a call the agent does not answer")
            if takes_for_a_person(text):
                # Always a truthful answer (L1), and a person is on the way.
                self._port.say(live.session_id, SAY_NOT_A_PERSON)
            # No core hears the answer: the card of a leg nobody takes still
            # leads with the kitchen marker (#970).
            live.health_heard = live.health_heard or arms_the_net(text)
            self._to_the_team_after_the_question(live, recording_answer(text))
            return
        bind_call_id(str(live.call_id))
        live.silences = 0
        known = set(live.state.known_item_ids)
        before = live.state.recording
        try:
            result = live.loop.run_turn(live.state, text)
        finally:
            # Also when the turn broke behind a withdrawal: the file goes.
            self._follow_recording(live, before)
        ending = result.ended or live.state.stage in CLOSING_STAGES
        # The core takes the sentence that ends a turn as heard
        # (`guards.note_said`): digits behind a question for the guest's number
        # are that number, and a dish that was named may enter the order. Such
        # a sentence is played to the end, or the guest would be measured
        # against words they talked over (Codex PR #286).
        # So is the answer to "Sind Sie ein Mensch?": a yes to the offer in it
        # hands the call over (agent/loop.py, ultrareview of PR #372).
        # The same for a remedy the core offers: a yes books it. And the way
        # to stop a recording that has just started (L2).
        # Not the dish of the early echo (#1131): the guest named it by its
        # number, and their next number follows the echo at once; protected,
        # it would go as talked over.
        named = (live.state.known_item_ids ^ known) - {result.echoed}
        counted_as_heard = (
            (before == "asked" and live.state.recording == "on")
            or live.state.asked_for_phone
            or bool(named)
            or live.state.last_say == SAY_HUMAN_ANSWER
            or live.state.remedy_offer is not None
        )
        interruptible = (
            not ending
            and not counted_as_heard
            and live.state.stage not in _NOT_INTERRUPTIBLE
        )
        menu_size = self._menu_size(live)
        said = " ".join(result.say)
        self._port.expect(live.session_id, key_terms(live.state, said, menu_size))
        for line in result.say[result.spoken :]:
            # The core's question about the rest of a phone number may be talked
            # over at any stage, not what stands in front of it: the guest is
            # still dictating, and the next digits must not be lost (#1104 L4).
            dictating = line == live.state.number_question and not ending
            self._port.say(
                live.session_id, line, interruptible=interruptible or dictating
            )
        if live.state.stage == "transferred":
            self._transfer(live, live.state.transfer_to or self._team_phone(live))
        elif ending:
            self._hangup(live, last_said=result.say[-1] if result.say else "")

    def _speak_now(self, live: _LiveCall, text: str) -> None:
        """A sentence the core says inside a turn, before its answer: played
        at once, while the model works on (#1131). The echo of a number the
        guest named, so it may be talked over: the next number comes right
        behind it. If the voice failed on it, the call went to the team
        already (`on_voice_failure`), and the turn ends here: nothing more is
        asked or written for a call that is over."""
        self._port.say(live.session_id, text, interruptible=True)
        self._port.speak_now(live.session_id)
        with self._lock:
            gone = self._live.get(live.session_id) is not live
        if gone or live.finished:
            raise _CallGone(live.session_id)

    def _silent(self, live: _LiveCall) -> None:
        """The caller says nothing: ask twice, then say goodbye and end the
        call. A draft that waits for its yes stays a draft. Silence on the
        recording question is no consent, and the call goes on."""
        if live.state.recording == "asked":
            if live.loop is None:
                self._to_the_team_after_the_question(live, "unclear")
                return
            recording.settle(live.session, live.state, "unclear", self._now)
            note_said(live.state, recording.SAY_WHAT_CAN_I_DO)
            self._port.say(
                live.session_id, recording.SAY_WHAT_CAN_I_DO, interruptible=True
            )
            return
        if live.silences >= len(STILL_THERE):
            self._hangup(live, last_said="")
            return
        if live.loop is not None and number_stands(live.state):
            # Asked whether the number is whole, the guest says nothing: it stands
            # as said, and the turn it came in gets its answer (#1104 L4).
            live.state.phone_begun = live.state.number_question = None
            self._turn(live, "")
            return
        # The number said so far stands too, and its question is put alone: a "Ja"
        # to "Sind Sie noch da?" would answer it.
        question = live.state.number_question or STILL_THERE[live.silences]
        live.silences += 1
        # The last thing the guest heard is this question now, not the
        # read-back: a "Ja" to it confirms nothing (rule 3), the core reads the
        # draft out again first.
        note_said(live.state, question)
        # And the key terms follow it: the names asked about before would bend
        # a "Ja" into a dish (Codex PR #292).
        menu_size = self._menu_size(live)
        self._port.expect(live.session_id, key_terms(live.state, question, menu_size))
        self._port.say(live.session_id, question, interruptible=True)

    def _menu_size(self, live: _LiveCall) -> int:
        """For the ear's key terms only, so best effort: 0 hands no names
        over, and an error never changes what the caller hears (#674). In a
        savepoint, so the turn's transaction stays usable."""
        try:
            with live.session.begin_nested():
                size = active_count(live.session, live.tenant_id)
            # The database answers again: the call outlived a blip (#1130).
            live.database_lost = False
            return size
        except Exception as exc:
            logger.exception("the menu size for the key terms could not be read")
            if isinstance(exc, _DATABASE_DOWN):
                # The turn goes on without names; its outage path reads no number.
                live.database_lost = True
            return 0

    def _team_phone(self, live: _LiveCall) -> str:
        """The number a handover without a named target dials: the one that
        holds now, so a change during the call is followed (#710). The call's
        own number when the database cannot be read: the outage path must not
        depend on the read (rule 5, docs/20 §5). In a savepoint, so the turn's
        transaction stays usable."""
        try:
            with live.session.begin_nested():
                number = current_team_phone(live.session, live.tenant_id, self._now)
        except Exception as exc:
            logger.exception(
                "the team number could not be read again, using the call's own",
                extra={"extra": {"session_id": live.session_id}},
            )
            if isinstance(exc, _DATABASE_DOWN):
                live.database_lost = True
            return live.team_phone
        live.team_phone = number
        return number

    def _transfer(self, live: _LiveCall, target: str) -> None:
        live.state.stage = "transferred"
        self._keep_named_phone(live)
        self._await_end(live)
        self._port.transfer(live.session_id, target)

    def _hangup(self, live: _LiveCall, *, last_said: str) -> None:
        if not _GOODBYE.search(last_said):
            self._port.say(live.session_id, FAREWELL)
        self._await_end(live)
        self._port.hangup(live.session_id)

    def _guarded(self, live: _LiveCall, step: Callable[[], None]) -> None:
        try:
            step()
        except _CallGone:
            # Handed to the team inside the step (`_speak_now`): its failure
            # path did all there is to do.
            return
        except Exception as exc:
            logger.exception(
                "call failed, handing it to the team",
                extra={"extra": {"session_id": live.session_id}},
            )
            # The database is the failure: a second read would only add a
            # connect timeout of silence before the outage sentence.
            if isinstance(exc, _DATABASE_DOWN):
                live.database_lost = True
            self._fail(live.session_id, live)
            return
        self._release(live)

    def _release(self, live: _LiveCall) -> None:
        """Ends the transaction the step's reads opened (every write commits
        itself), so the call's connection goes back to the pool between two
        events. Held idle in transaction, a database restart while the guest
        speaks sent the call to the team on its next turn, where the pool's
        pre-ping hands a fresh connection (#1130 finding 18)."""
        session = live.session
        if session.new or session.dirty or session.deleted:
            # Not to be dropped unseen: kept for the commit that comes with it.
            logger.warning(
                "a step left writes not yet committed, the transaction stays"
            )
            return
        try:
            session.rollback()
        except Exception:
            # The next event checks a connection out again, or fails there.
            logger.exception("the call's transaction could not be ended")

    def _fail(
        self,
        session_id: str,
        live: _LiveCall | None,
        team_phone: str | None = None,
        *,
        bad_line: bool = False,
    ) -> None:
        """Outage sentence (`SAY_BAD_LINE` for a `bad_line`), then the team:
        the call's number, else `team_phone` as routed, else the environment's. The sentence is best effort, the
        transfer is not: if the line refuses it, the call is logged as an
        error at once and the error is raised to the call session, which ends as
        failed so the dialplan rings the team (docs/20 §5)."""
        with self._lock:
            self._live.pop(session_id, None)
            self._ending.pop(session_id, None)
            self._starting.discard(session_id)
            self._ended_while_starting.discard(session_id)
            self._remember_closed(session_id)
            # Not for a call whose end was handled already: an adapter on
            # more than one thread can report it in the meantime, and its
            # session is the other thread's then.
            still_open = live is not None and not live.finished
            if live is not None and still_open:
                self._ending[session_id] = (live, "error")
        if live is not None and still_open:
            try:
                live.session.rollback()
            except Exception:
                logger.exception("rollback after the failure failed")
        target = (
            live.team_phone
            if live is not None
            else team_phone or self._fallback_team_phone
        )
        if live is not None:
            self._keep_named_phone(live)
        try:
            try:
                greeted = live is not None and live.state.greeted
                if bad_line:
                    sentence = (
                        SAY_BAD_LINE if greeted else f"{_SAY_AI_FIRST} {SAY_BAD_LINE}"
                    )
                else:
                    sentence = SAY_OUTAGE if greeted else SAY_OUTAGE_FIRST
                self._port.say(session_id, sentence)
            except Exception:
                logger.exception("outage sentence could not be spoken")
            if live is not None and not live.database_lost:
                # The sentence goes out before the read: inside a turn of the
                # own voice layer it would wait for the end of the turn, behind
                # the read (#754). The read runs while the caller hears it, and
                # the transfer waits for its end anyway. After a database error
                # there is no read at all (ledger #764), also not when the
                # voice fails behind it and brings the call here again (#926).
                self._port.speak_now(session_id)
                if still_open and live.finished:
                    # The mouth failed on the sentence, and that failure took
                    # the call to the team already (`on_voice_failure`).
                    return
                target = self._team_phone(live)
            self._port.transfer(session_id, target)
        except Exception:
            logger.exception(
                "transfer to the team failed, the dialplan has to ring the team",
                extra={"extra": {"session_id": session_id}},
            )
            # No end of the leg will be reported for a transfer that never began.
            # The agent's place is free: the AI leg is unusable, and the
            # dialplan rings the team. Otherwise the place stays taken until
            # the end of the leg, after the outage sentence (T-10.9).
            with self._lock:
                self._ending.pop(session_id, None)
                self._ai_calls.discard(session_id)
                claimed = live is not None and self._claim(live)
            if live is not None and claimed:
                self._finish(live, outcome="error", caller_waits=True)
            raise

    def _finish(
        self,
        live: _LiveCall,
        outcome: Outcome | None = None,
        *,
        caller_waits: bool = False,
        speech: SpeechUsage | None = None,
    ) -> None:
        """Write the call log and release the session. Never raises: the call has
        already gone to the team or ended, and a failure here must not send it
        through the outage path a second time. Called once per call, by
        whoever claimed it (`_claim`)."""
        try:
            usage = call_usage(live.llm)
            log_usage(logger, live.call_id, usage)
            if speech is not None:
                # The ear seconds and mouth characters of the G1 cost figure
                # (docs/08 §9): with local engines the cost stays unknown, so
                # the quantities are all a run can report.
                log(
                    logger,
                    logging.INFO,
                    "speech usage",
                    call_id=str(live.call_id),
                    heard_seconds=round(speech.heard_seconds, 2),
                    spoken_characters=speech.spoken_characters,
                )
            # A statement that failed and was caught leaves the transaction
            # aborted, and nothing more would run in it.
            try:
                live.session.rollback()
            except Exception:
                # A connection the database dropped meanwhile (a restart while
                # the last sentence played): the writes below take a fresh one
                # instead of leaving the log open (#1130 review).
                logger.exception("the call's transaction could not be rolled back")
            if live.loop is not None:
                # A database error on that card costs the card, never the log
                # below: without it the call counts as an outage (#953 review).
                try:
                    live.loop.offer_unanswered(
                        live.state, with_the_team=outcome == "error" or caller_waits
                    )
                except Exception:
                    logger.exception("the card of an open offer or order failed")
                    live.session.rollback()
            derived, intent = call_outcome(live.state)
            # The line bounds its statements (`db.bounded_sessions`); this
            # write waits longer, in this transaction only, which the commit
            # of `end_call` ends. Not when the transfer to the team failed:
            # no hangup went out then, and the dialplan rings the team only
            # once the session has ended and its connection is closed, after
            # this write (ultra review on PR #310). A transfer that went out
            # was a hangup to the line: nobody waits on its log, an error or
            # not (own review on PR #310).
            if not caller_waits:
                live.session.execute(
                    text(f"set local statement_timeout = {END_CALL_TIMEOUT_MS}")
                )
            end_call(
                live.session,
                EndCallRequest(
                    call_id=live.call_id,
                    tenant_id=live.tenant_id,
                    outcome=outcome or derived,
                    intent=intent,
                    cost_cents=_cost(live, usage, speech, outcome),
                    model=usage.model,
                    # A call the AI took ends as a silent one does, without
                    # the team (Maxi, 11.11.2026); in mode shadow the team
                    # takes it. The note is all that tells it from a guest
                    # who said nothing (#651).
                    line_note=(
                        "no_caller_audio"
                        if speech is not None and speech.no_caller_audio
                        else None
                    ),
                ),
                now=self._now or utcnow(),
            )
        except Exception:
            logger.exception("call log could not be closed")
        finally:
            _close_quietly(live.session)
            _close_model(live.llm)

    def _card(
        self,
        session_id: str,
        *,
        phone: str | None = None,
        summary: str | None = None,
        kitchen_note: bool = False,
        rang: bool = True,
        left: bool = False,
    ) -> bool:
        """A callback card for a call the team did not take (`team_missed`), in
        a session of its own: our leg's may be closed. Never raises."""
        session: Session | None = None
        try:
            session = self._session_factory()
            card = team_missed(
                session,
                self._tenant_id,
                session_id,
                phone=phone,
                summary=summary,
                now=self._now or utcnow(),
                rang=rang,
                kitchen_note=kitchen_note,
                left=left,
            )
        except Exception as exc:  # noqa: BLE001 - a lost card costs no call
            # The type only: a message can carry the guest's number.
            logger.error(
                "no callback card for a call the team did not take",
                extra={
                    "extra": {"session_id": session_id, "error": type(exc).__name__}
                },
            )
            return False
        finally:
            _close_quietly(session)
        return card is not None

    # -- bookkeeping ---------------------------------------------------------------

    def _lookup(self, session_id: str) -> _LiveCall | None:
        """The live call, or None when the event is to be ignored. A call this
        process never saw goes to the team first."""
        with self._lock:
            live = self._live.get(session_id)
            if live is not None or self._known(session_id):
                return live
            self._remember_closed(session_id)
        logger.warning(
            "event for an unknown call, handing it to the team",
            extra={"extra": {"session_id": session_id}},
        )
        self._fail(session_id, None)
        return None

    def _known(self, session_id: str) -> bool:
        return (
            session_id in self._live
            or session_id in self._ending
            or session_id in self._starting
            or session_id in self._closed
        )

    def _await_end(self, live: _LiveCall) -> None:
        """The core is done with the call: nothing the caller says reaches it
        any more, and the log waits for the end of the leg."""
        with self._lock:
            self._live.pop(live.session_id, None)
            self._ending[live.session_id] = (live, None)
            self._remember_closed(live.session_id)

    def _claim(self, live: _LiveCall) -> bool:
        """Under `_lock`: True for the one caller that writes the call's log.
        The end of the leg and a failure may both come to it, on two threads,
        and a claim taken later than the event would leave a gap between."""
        if live.finished:
            return False
        live.finished = True
        return True

    def _remember_closed(self, session_id: str) -> None:
        self._closed[session_id] = None
        self._closed.move_to_end(session_id)
        while len(self._closed) > CLOSED_MEMORY:
            self._closed.popitem(last=False)

    def _keep_named_phone(self, live: _LiveCall) -> None:
        """Before the handover, so a report that comes at once finds it. Only a
        number other than the caller id, which the call log has, the card the
        core wrote for the handover (`state.handoff_summary`), and whether the
        guest spoke of an allergy: a call that failed has no card of the core,
        and the line's must still lead with the kitchen marker (#956)."""
        phone = live.state.slots.get("phone")
        if phone == live.state.caller_phone:
            phone = None
        summary = live.state.handoff_summary
        kitchen_note = bool(live.state.allergy_said) or live.health_heard
        if not phone and not summary and not kitchen_note:
            return
        with self._lock:
            self._forget_old_named_phones()
            self._named_phones[live.session_id] = (
                phone,
                summary,
                kitchen_note,
                self._clock(),
            )
            self._named_phones.move_to_end(live.session_id)
            while len(self._named_phones) > NAMED_PHONES_KEPT:
                self._named_phones.popitem(last=False)

    def _forget_old_named_phones(self) -> None:
        """Under `_lock`. Oldest first, in the order they were kept."""
        while self._named_phones:
            *_, kept_at = next(iter(self._named_phones.values()))
            if self._clock() - kept_at <= NAMED_PHONE_SECONDS:
                return
            self._named_phones.popitem(last=False)


def greeting(routing: CallRouting, ask: str = recording.SAY_WHAT_CAN_I_DO) -> str:
    """The first sentence of a call the AI answers: the AI notice, and where the
    privacy notice is once the restaurant has set it (docs/09 L1, L4), and what
    the caller answers."""
    address = (routing.privacy_notice_address or "").strip()
    privacy = PRIVACY_POINTER.format(address=address) if address else ""
    agent = settings.agent_name.strip()
    speaker = NAMED_SPEAKER.format(agent=agent) if agent else SPEAKER
    return GREETING.format(
        name=routing.tenant_name, speaker=speaker, privacy=privacy, ask=ask
    )


def _cost(
    live: _LiveCall, usage: Usage, speech: SpeechUsage | None, outcome: str | None
) -> int | None:
    """The call's cost for its log; never stops the log from being written.
    A team leg is any handover: the tool's, or the outage path's (`_fail`,
    outcome "error"), which the dialplan also takes for a failed session."""
    leg = live.state.transferred or live.state.stage == "transferred"
    try:
        return call_cost_cents(usage, speech, transferred=leg or outcome == "error")
    except Exception:
        logger.exception("the cost of the call could not be computed")
        return None


def call_cost_cents(
    usage: Usage, speech: SpeechUsage | None, *, transferred: bool
) -> int | None:
    """The cost of a phone call in whole cents (T-10.6): the model's
    (`cost_cents`) and the voice layer's, ear and mouth by their prices, each
    rounded up. None when any part is unknown: a model cost unknown, no
    measurement, a price missing, or a transfer leg with a price above 0,
    whose length the line does not report yet. Unknown is never 0.
    shortcut: the transfer leg is unpriced until the trunk (T-10.12) reports
    its length; the router of the test phase costs nothing."""
    model = cost_cents(usage)
    ear = settings.voice_ear_cents_per_hour
    mouth = settings.voice_mouth_cents_per_mchar
    outbound = settings.voice_outbound_cents_per_hour
    if model is None or speech is None or ear is None or mouth is None:
        return None
    if transferred and outbound != 0:
        return None
    # The seconds come from whole frames: a float like 0.1 must not round a
    # whole cent up (`limit_denominator`).
    voice = Fraction(speech.heard_seconds).limit_denominator(1_000_000) * ear / 3600
    voice += Fraction(speech.spoken_characters * mouth, 1_000_000)
    return model + ceil(voice)


def _close_quietly(session: Session | None) -> None:
    if session is None:
        return
    try:
        session.close()
    except Exception:
        logger.exception("database session could not be closed")


def _close_model(llm: LLMClient | None) -> None:
    """A client that talks to a model server holds connections (`ChatCompletionsLLM`);
    one per call and never closed, they pile up over a day of calls (#252). A
    client with nothing to close has no `close`."""
    close = getattr(llm, "close", None)
    if close is None:
        return
    try:
        close()
    except Exception:
        logger.exception("model client could not be closed")


def key_terms(state: ConversationState, said: str, menu_size: int) -> list[str]:
    """The dish names in question after a turn, for the speech engine (docs/20
    §6): first those the agent named in what it said (the guest answers "die
    26 oder die 26d?" next), then those of the order, which a correction
    names. They come from the searches of this call, so from the active menu in
    the database, and are never the menu (CLAUDE.md §2 rule 6): terms that
    would hold every dish of it, `menu_size`, are not handed over at all."""
    heard = said.lower()
    ids = [
        *(
            item_id
            for item_id, seen in state.seen_items.items()
            # As a guest says the name: the agent does too, without "(4 Stück)".
            if names_dish(
                heard, seen["number"].lower(), spoken_name(seen["name"]).lower()
            )
        ),
        *(line["menu_item_id"] for line in state.cart),
    ]
    known = list(dict.fromkeys(i for i in ids if i in state.seen_items))
    if len(known) >= menu_size:
        return []
    names = (spoken_name(state.seen_items[item_id]["name"]) for item_id in known)
    return list(dict.fromkeys(name for name in names if name))
