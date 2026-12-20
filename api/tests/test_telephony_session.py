"""telephony/session.py: the call session rules of docs/20 §4, with fakes for ear,
mouth and line (T-10.4).

One test per row of the rules table. The session is driven on one thread with a
clock the test sets: `drain()` handles what is queued and then the timers. What
the core would do is scripted in `Core`, which answers a turn through the same
port the real handler uses.
"""

import threading
import wave
from types import SimpleNamespace

import pytest

from api.config import settings
from api.domain.calls import recordings
from api.telephony.adapters.fake_speech import FakeEar, FakeLine, FakeMouth
from api.telephony.session import KEYPAD_MAX_DIGITS, SAMPLE_RATE, CallSession, Lines
from api.telephony.session import PLAYED_GRACE_SECONDS as GRACE
from api.telephony.session import UTTERANCE_LIMIT_SECONDS as UTTERANCE_LIMIT
from api.telephony.session import UTTERANCE_SECONDS as UTTERANCE
from api.telephony.speech import Heard, SpeechUsage

SILENCE = 6.0
GAP = 3.0
READBACK = "Zweimal Nummer 23. Macht 13 Euro 80. Stimmt das so?"


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class Core:
    """Stands in for `CallHandler`: records the events and answers as scripted.

    `on_start` and `replies[text]` are lists of calls on the port, as
    `(method, *arguments)`.
    """

    def __init__(self, port: Lines) -> None:
        self.port = port
        self.calls: list[tuple] = []
        self.on_start: list[tuple] = []
        self.replies: dict[str, list[tuple]] = {}
        self.on_silent: list[tuple] = []
        self.on_failure: list[tuple] = []
        self.crash_on: str | None = None
        self.unintelligible: list[bool] = []

    def _do(self, session_id: str, actions: list[tuple]) -> None:
        for method, *arguments in actions:
            getattr(self.port, method)(session_id, *arguments)

    def on_call_started(self, session_id: str) -> None:
        self.calls.append(("started",))
        self._do(session_id, self.on_start)

    def on_user_turn(self, session_id: str, text: str) -> None:
        self.calls.append(("turn", text))
        if text == self.crash_on:
            raise RuntimeError("the core crashed")
        self._do(session_id, self.replies.get(text, []))

    def on_dtmf(self, session_id: str, digits: str) -> None:
        self.calls.append(("dtmf", digits))

    def on_silence(self, session_id: str) -> None:
        self.calls.append(("silence",))
        self._do(session_id, self.on_silent)

    def on_voice_failure(self, session_id: str, *, bad_line: bool = False) -> None:
        self.calls.append(("voice_failure", bad_line))
        self._do(session_id, self.on_failure)

    def on_talked_over(self, session_id: str, text: str) -> None:
        self.calls.append(("talked_over", text))

    def on_unheard(self, session_id: str, unheard: str, *, by_key=False) -> None:
        self.calls.append(("unheard_by_key" if by_key else "unheard", unheard))

    def on_unintelligible(self, session_id: str, *, over: bool) -> None:
        self.unintelligible.append(over)

    def on_call_ended(
        self, session_id: str, speech=None, *, caller_hung_up=False, line_failed=False
    ):
        self.calls.append(("ended",))
        self.speech = speech
        self.hung_up = caller_hung_up
        self.line_failed = line_failed

    def on_recording_stopped(self, session_id: str) -> bool:
        self.calls.append(("recording_stopped",))
        return False

    def on_team_missed(
        self, session_id: str, *, left: bool = False, rang: bool = True
    ) -> bool:
        self.calls.append(("team_missed",))
        return False

    def turns(self) -> list[str]:
        return [call[1] for call in self.calls if call[0] == "turn"]

    def count(self, kind: str) -> int:
        return sum(1 for call in self.calls if call[0] == kind)


@pytest.fixture
def call():
    clock, line, ear, mouth, lines = (
        Clock(),
        FakeLine(),
        FakeEar(),
        FakeMouth(),
        Lines(),
    )
    core = Core(lines)
    session = CallSession(
        "s1",
        line=line,
        ear=ear,
        mouth=mouth,
        events=core,
        caller_id="+497215551234",
        clock=clock,
        silence_seconds=SILENCE,
        keypad_gap_seconds=GAP,
    )
    lines.add(session)
    drain = session.drain

    def drain_and_check() -> None:
        """After every step of a test: a call that is still open waits for
        something with a deadline. Without one it would sit on the line for
        ever when that something never comes (Codex PR #286)."""
        drain()
        assert session.over or session._until_next_timer() is not None

    session.drain = drain_and_check  # type: ignore[method-assign]  # the test wraps drain on purpose
    c = SimpleNamespace(
        clock=clock, line=line, ear=ear, mouth=mouth, lines=lines, core=core, s=session
    )

    def start(*on_start: tuple) -> None:
        core.on_start = list(on_start)
        session.start()
        session.drain()

    def said(text: str, *, after: float = 0.0, **more) -> None:
        """The caller finishes an utterance `after` seconds from now."""
        clock.now += after
        ear.hear(Heard(text, ended_at=clock.now, **more))
        session.drain()

    def partial(text: str) -> None:
        ear.hear(Heard(text, final=False, ended_at=clock.now))
        session.drain()

    def played(*, after: float = 0.0) -> None:
        """The line reports that everything queued was played."""
        clock.now += after
        session.played(line.mark)
        session.drain()

    def wait(seconds: float) -> None:
        clock.now += seconds
        session.drain()

    def key(digits: str) -> None:
        for digit in digits:
            session.key(digit)
        session.drain()

    c.start, c.said, c.partial, c.played, c.wait, c.key = (
        start,
        said,
        partial,
        played,
        wait,
        key,
    )
    return c


GREETING = ("say", "Guten Tag.")


# --- Call start ---------------------------------------------------------------------


def test_the_first_sentence_answers_the_line(call):
    call.start(GREETING)
    assert call.core.calls == [("started",)]
    assert call.line.actions == [("answer",), ("play", "Guten Tag.")]
    assert call.lines.caller_id("s1") == "+497215551234"


def test_a_transfer_before_any_sentence_leaves_the_call_unanswered(call):
    """Mode `paused` or `shadow`, the limit reached, the database down: the team
    telephone rings, and the caller never hears us."""
    call.start(("transfer", "+497215550000"))
    assert call.line.actions == [("transfer", "+497215550000")]
    assert (call.s.outcome, call.s.transfer_target) == ("transfer", "+497215550000")
    assert call.ear.closed


def test_the_line_is_answered_once(call):
    call.start(GREETING, ("say", "Was kann ich für Sie tun?"))
    assert call.line.kinds() == ["answer", "play", "play"]


# --- End of utterance ----------------------------------------------------------------


def test_a_finished_utterance_is_one_turn(call):
    call.start(GREETING)
    call.played()
    call.said("Einen Tisch für vier, bitte.", after=1.0)
    assert call.core.turns() == ["Einen Tisch für vier, bitte."]


def test_audio_goes_to_the_ear_with_its_arrival_time(call):
    call.start(GREETING)
    call.s.audio(b"\x01\x02")
    call.clock.now += 0.02
    call.s.audio(b"\x03\x04")
    call.s.drain()
    assert call.ear.frames == [(b"\x01\x02", 100.0), (b"\x03\x04", 100.02)]


def test_the_ear_learns_when_the_caller_may_answer(call):
    """When the last sentence queued was heard to its end, never while the
    agent speaks: there the ear takes a fresh detector (docs/20 §12)."""
    call.core.replies["Das wars"] = [("say", READBACK)]
    call.core.replies["Tschüss"] = [("say", "Auf Wiedersehen."), ("hangup",)]
    call.start(GREETING, ("say", "Was kann ich für Sie tun?"))
    call.s.played(call.line.mark - 1)
    call.s.drain()
    assert call.ear.listened == 0
    call.played(after=1.0)
    assert call.ear.listened == 1
    call.said("Das wars", after=1.0)
    assert call.ear.listened == 1
    call.played(after=5.0)
    assert call.ear.listened == 2
    call.said("Tschüss", after=1.0)
    call.played(after=1.0)
    assert call.ear.listened == 2  # nobody is asked anything any more


def test_the_end_reports_what_the_ear_and_the_mouth_cost(call):
    """T-10.6: seconds of audio fed to the ear (16 bit at the line's rate) and
    the characters given to the mouth go to the core with the end of the call."""
    call.core.replies["Tschüss"] = [("say", "Auf Wiedersehen."), ("hangup",)]
    call.start(GREETING)
    call.played()
    call.s.audio(b"\x00" * 2 * SAMPLE_RATE)  # one second of audio
    call.s.drain()
    call.said("Tschüss", after=1.0)
    call.played(after=1.0)
    call.s.closed()
    call.s.drain()

    assert call.core.speech == SpeechUsage(
        heard_seconds=1.0,
        spoken_characters=len("Guten Tag.") + len("Auf Wiedersehen."),
    )


# --- Draining -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ending", "action", "outcome"),
    [
        (("hangup",), ("hangup",), "hangup"),
        (("transfer", "+497215550000"), ("transfer", "+497215550000"), "transfer"),
    ],
)
def test_a_transfer_or_hangup_waits_for_the_end_of_the_last_sentence(
    call, ending, action, outcome
):
    call.core.replies["Tschüss"] = [("say", "Eins."), ("say", "Zwei."), ending]
    call.start(GREETING)
    call.played()
    call.said("Tschüss", after=1.0)
    assert call.line.played()[-2:] == ["Eins.", "Zwei."]
    assert action not in call.line.actions and call.s.outcome == "open"
    call.played(after=2.0)
    assert call.line.actions[-1] == action and call.s.outcome == outcome


def test_a_caller_who_hangs_up_before_the_transfer_is_reported_as_such(call):
    """The transfer waits for its sentence and the caller's leg goes first:
    the line never got it and nothing rings the team. The core leaves a card
    then (mode shadow with the recording question, #252 no. 9)."""
    call.core.replies["Nein"] = [("say", "Ich verbinde Sie."), ("transfer", "+49")]
    call.start(GREETING)
    call.played()
    call.said("Nein", after=1.0)
    call.s.closed()
    call.s.drain()

    assert ("transfer", "+49") not in call.line.actions
    assert call.s.outcome == "closed"
    assert call.core.hung_up is True


@pytest.mark.parametrize(
    "ending", [("transfer", "+497215550000"), ("hangup",), ("crash",)]
)
def test_a_call_the_line_ended_for_us_is_no_caller_who_hung_up(call, ending):
    """Handed on, hung up by us, or failed (the dialplan rings the team)."""
    if ending == ("crash",):
        call.core.crash_on = "Tschüss"
    else:
        call.core.replies["Tschüss"] = [("say", "Gut."), ending]
    call.start(GREETING)
    call.played()
    call.said("Tschüss", after=1.0)
    call.played(after=1.0)
    call.s.closed()
    call.s.drain()

    assert call.core.count("ended") == 1
    assert call.core.hung_up is False
    # Only a failed session leaves the team to the dialplan, after its end
    # was reported (#674).
    assert call.core.line_failed is (ending == ("crash",))


def _silent_call_ends(call, *frames: bytes) -> None:
    """Answered, the frames arrive, one silence passes, the leg closes."""
    call.start(GREETING)
    call.played()
    for frame in frames:
        call.s.audio(frame)
    call.wait(SILENCE)
    assert call.core.count("silence") == 1
    call.s.closed()
    call.s.drain()


@pytest.mark.parametrize("frames", [(), (b"\x00" * 640, b"\x00" * 640)])
def test_a_silence_without_any_caller_audio_is_reported_with_the_call(call, frames):
    """No frame at all, or only digital zero: nothing of the caller reached
    us, which a muted telephone and one-way audio on our side have in common.
    The call ends as a silent one does; the core marks it (#651)."""
    _silent_call_ends(call, *frames)

    assert call.core.speech.no_caller_audio is True


def test_a_caller_who_sends_sound_and_says_nothing_is_no_line_without_audio(call):
    """Room noise and no word: an ordinary silent guest, no mark."""
    _silent_call_ends(call, b"\x00" * 640, b"\x00\x01" * 320)

    assert call.core.speech.no_caller_audio is False


def test_a_caller_we_never_heard_who_gives_up_before_the_silence_is_marked(call):
    """One-way audio: the caller says "Hallo?" twice and hangs up before
    "Sind Sie noch da?". A silence's length since we answered, nothing came:
    the mark, or every such caller breaks the monitor's row (#651)."""
    call.start(GREETING)
    call.played(after=3.0)
    call.wait(SILENCE - 2.0)
    assert call.core.count("silence") == 0
    call.s.closed()
    call.s.drain()

    assert call.core.speech.no_caller_audio is True


def test_a_short_call_handled_late_carries_no_mark(call):
    """The caller hangs up a second after the answer and the worker gets to
    the close ten seconds later: the call lasted a second (Codex PR #667)."""
    call.start(GREETING)
    call.played()
    call.clock.now += 1.0
    call.s.closed()
    call.clock.now += 10.0
    call.s.drain()

    assert call.core.speech.no_caller_audio is False


def test_a_call_that_ends_before_a_silence_carries_no_mark(call):
    """Handed on or hung up within moments: too short to say that nothing
    came, and a streak of such calls must not raise the alarm (#651)."""
    call.start(GREETING)
    call.played()
    call.s.closed()
    call.s.drain()

    assert call.core.speech.no_caller_audio is False


def test_a_leg_closed_while_the_first_sentence_was_made_is_no_hangup(call):
    """The first sentence comes in the start turn and answers the leg after
    the dialplan's 10 s closed it; the close waited behind that turn. The team
    rings: no card "hung up before the team rang" (#652)."""
    call.core.on_start = [GREETING]
    call.s.start()
    call.s.closed()
    call.s.drain()

    assert ("answer",) in call.line.actions and call.s.outcome == "closed"
    assert call.core.hung_up is False


def test_a_leg_closed_before_we_answered_is_no_caller_who_hung_up(call):
    """Our first sentence was not on the line within the dialplan's 10 s: it
    closes our leg and rings the team. The core wrote the card "hung up
    before the team rang" for that call although the team rang (#652). A
    caller who gives up while it still rings is the same to us, and an
    unanswered call like any other: no card either."""
    call.s.start()
    call.s.closed()
    call.s.drain()

    assert call.line.actions == [] and call.s.outcome == "closed"
    assert call.core.count("ended") == 1
    assert call.core.hung_up is False


def test_a_second_report_of_the_same_close_keeps_the_first(call):
    """The router reports one close twice: the receive loop sees the leg go
    before we answered, the writer's send of the answer into it fails after
    the first sentence answered it. The later report must not turn the leg
    the dialplan closed into a caller who hung up on us (#1130 finding 25)."""
    play = call.line.play

    def play_then_the_writer_fails(audio: bytes, mark: int) -> None:
        play(audio, mark)
        call.s.closed()

    call.line.play = play_then_the_writer_fails
    call.core.on_start = [GREETING]
    call.s.start()
    call.s.closed()
    call.s.drain()

    assert ("answer",) in call.line.actions and call.s.outcome == "closed"
    assert call.core.hung_up is False


def test_a_hangup_the_line_refuses_ends_the_session_as_failed(call):
    """A line that raises did not carry the hangup out, and nothing says what
    the dialplan will do: the session fails and the dialplan rings the team
    (Codex on PR #310). A line that recorded the ending does not raise
    (`MediaLine`, test_telephony_asterisk.py)."""

    def refused() -> None:
        raise RuntimeError("the telephone system refused the hangup")

    call.line.hangup = refused
    call.core.replies["Tschüss"] = [("say", "Auf Wiederhören."), ("hangup",)]
    call.start(GREETING)
    call.played()
    call.said("Tschüss", after=1.0)
    call.played(after=1.0)
    assert call.s.outcome == "failed"
    assert call.core.count("voice_failure") == 1
    assert call.core.count("ended") == 1


def test_nothing_is_said_behind_a_transfer_or_hangup(call):
    call.core.replies["Tschüss"] = [
        ("say", "Auf Wiederhören."),
        ("hangup",),
        ("say", "x"),
    ]
    call.start(GREETING)
    call.played()
    call.said("Tschüss", after=1.0)
    assert call.line.played() == ["Guten Tag.", "Auf Wiederhören."]


def test_a_transfer_replaces_a_hangup_that_waits(call):
    """A failure while the farewell is playing: the team, not the dead line."""
    call.core.replies["Tschüss"] = [("say", "Auf Wiederhören."), ("hangup",)]
    call.start(GREETING)
    call.played()
    call.said("Tschüss", after=1.0)
    call.lines.transfer("s1", "+497215550000")
    call.lines.hangup("s1")
    call.played(after=1.0)
    assert call.line.actions[-1] == ("transfer", "+497215550000")


def test_speak_now_plays_what_the_turn_said_so_far_before_the_turn_goes_on(
    call, monkeypatch
):
    """The outage path (#754): its sentence is on the line while the core still
    works on the turn, the rest keeps its order, nothing is played twice, and
    the transfer still waits for the end of the last sentence."""
    seen: list[list[str]] = []
    transfer = call.lines.transfer

    def looking(session_id: str, target: str) -> None:
        seen.append(call.line.played())
        transfer(session_id, target)

    monkeypatch.setattr(call.lines, "transfer", looking)
    call.core.replies["Hilfe"] = [
        ("say", "Eins."),
        ("speak_now",),
        ("say", "Zwei."),
        ("transfer", "+497215550000"),
    ]
    call.start(GREETING)
    call.played()
    call.said("Hilfe", after=1.0)

    assert seen == [["Guten Tag.", "Eins."]]
    assert call.line.played() == ["Guten Tag.", "Eins.", "Zwei."]
    assert call.s.outcome == "open"
    call.played(after=1.0)
    assert call.line.actions[-1] == ("transfer", "+497215550000")


def test_speak_now_outside_a_turn_or_for_a_call_that_is_gone_does_nothing(call):
    call.start(GREETING)
    before = list(call.line.actions)

    call.lines.speak_now("s1")
    call.lines.speak_now("gone")
    call.s.drain()

    assert call.line.actions == before and call.s.outcome == "open"


def test_speak_now_behind_a_transfer_says_nothing_more(call):
    """What a turn asked for keeps its rules when it goes out early: nothing is
    spoken behind a transfer that waits."""
    call.core.replies["Hilfe"] = [
        ("say", "Eins."),
        ("transfer", "+497215550000"),
        ("say", "Zu spaet."),
        ("speak_now",),
    ]
    call.start(GREETING)
    call.played()
    call.said("Hilfe", after=1.0)
    call.played(after=1.0)

    assert call.line.played() == ["Guten Tag.", "Eins."]
    assert call.line.actions[-1] == ("transfer", "+497215550000")


# --- Read-back (hard rule 3) -----------------------------------------------------------


def test_a_read_back_is_not_interrupted(call):
    call.core.replies["Das wars"] = [("say", READBACK)]
    call.start(GREETING)
    call.played()
    call.said("Das wars", after=1.0)
    call.partial("ja genau das stimmt")
    call.key("1")
    assert "flush" not in call.line.kinds()


def test_a_yes_inside_the_read_back_is_no_answer(call):
    """An utterance counts only if it ends after the read-back was played to the
    end - also when the ear reports it late."""
    call.core.replies["Das wars"] = [("say", READBACK)]
    call.start(GREETING)
    call.played()
    call.said("Das wars", after=1.0)
    call.said("Ja", after=2.0)  # while it plays
    assert call.core.turns() == ["Das wars"]
    call.clock.now += 3.0
    spoken_before_the_end = call.clock.now - 0.1
    call.played()
    call.ear.hear(Heard("Ja genau", ended_at=spoken_before_the_end))
    call.s.drain()
    assert call.core.turns() == ["Das wars"]
    call.said("Ja", after=0.8)
    assert call.core.turns() == ["Das wars", "Ja"]


def test_a_yes_that_waited_in_the_queue_is_no_answer_to_the_read_back(call):
    """The guest says the order and at once "Ja", before the worker is through
    with the first sentence. What the core asks for in a turn is carried out
    before anything that is queued behind that turn, so the read-back protects
    itself before the "Ja" is looked at (Codex PR #286, hard rule 3)."""
    call.core.replies["Das wars"] = [("say", READBACK)]
    call.start(GREETING)
    call.played()
    call.clock.now += 1.0
    call.ear.hear(Heard("Das wars", ended_at=call.clock.now))
    call.ear.hear(Heard("Ja", ended_at=call.clock.now + 0.4))
    call.s.key("1")
    call.s.drain()
    assert call.core.turns() == ["Das wars"] and call.core.count("dtmf") == 0
    call.played(after=4.0)
    call.said("Ja", after=0.5)
    assert call.core.turns() == ["Das wars", "Ja"]


def test_keys_pressed_inside_the_read_back_are_dropped(call):
    call.core.replies["Das wars"] = [("say", READBACK)]
    call.start(GREETING)
    call.played()
    call.said("Das wars", after=1.0)
    call.key("1#")
    call.played(after=4.0)
    call.wait(GAP + 1)
    assert call.core.count("dtmf") == 0


def test_a_transcript_without_speech_energy_is_dropped(call):
    """Line noise that an engine turned into words is no yes."""
    call.start(GREETING)
    call.played()
    call.said("Ja", after=1.0, speech=False)
    assert call.core.turns() == []


@pytest.mark.parametrize("speech", [True, False])
def test_a_sound_without_words_is_reported_with_what_was_heard_before_it(call, speech):
    """No turn, but the core must not join digits over it (#1104 L4): a group
    of a phone number may be as short as a click."""
    call.core.replies["0721"] = [("say", "Wie geht es weiter?", True)]
    call.start(GREETING)
    call.played()
    call.said("0721", after=1.0)
    call.said("", after=0.5, speech=speech)  # into the question
    assert call.core.unintelligible == [True]

    call.core.unintelligible.clear()
    call.said("0721", after=1.0)
    call.played()
    call.said("", after=1.0, speech=speech)  # behind it
    assert call.core.unintelligible == [False]
    assert call.core.turns() == ["0721", "0721"]


def test_a_read_back_behind_an_interruptible_sentence_protects_both(call):
    call.core.replies["Das wars"] = [("say", "Gern.", True), ("say", READBACK)]
    call.start(GREETING)
    call.played()
    call.said("Das wars", after=1.0)
    call.partial("ja das stimmt so")
    call.said("Ja", after=0.5)
    assert "flush" not in call.line.kinds() and call.core.turns() == ["Das wars"]


# --- Barge-in --------------------------------------------------------------------------


def test_two_words_stop_a_sentence_that_may_be_interrupted(call):
    call.core.replies["Was gibt es"] = [("say", "Wir haben viele Gerichte.", True)]
    call.start(GREETING)
    call.played()
    call.said("Was gibt es", after=1.0)
    call.partial("die")
    assert "flush" not in call.line.kinds()
    call.partial("die dreiundzwanzig")
    assert call.line.kinds()[-1] == "flush"
    call.said("Die dreiundzwanzig bitte", after=1.0)
    assert call.core.turns()[-1] == "Die dreiundzwanzig bitte"
    assert call.line.kinds().count("flush") == 1


def test_a_barge_in_tells_the_core_what_was_not_heard(call):
    """The core measures the caller's next words against the sentence they
    answer (`last_say`, Codex PR #291): it learns which of its sentences the
    caller talked over, before the turn. A sentence the line reported as
    played was heard, also when one behind it is still playing."""
    call.core.replies["Einen Tisch"] = [
        ("say", "Gern.", True),
        ("say", "Für wie viele Personen?", True),
    ]
    call.start(GREETING)
    call.played()
    call.said("Einen Tisch", after=1.0)
    call.s.played(call.line.mark - 1)
    call.s.drain()
    call.partial("zu viert")
    assert call.line.kinds()[-1] == "flush"
    assert call.core.calls[-1] == ("unheard", "Für wie viele Personen?")
    call.said("Zu viert bitte", after=1.0)
    assert call.core.turns()[-1] == "Zu viert bitte"
    assert call.core.count("unheard") == 1


def test_a_key_or_a_finished_word_reports_the_cut_too(call):
    call.core.replies["Was gibt es"] = [("say", "Wir haben viele Gerichte.", True)]
    call.start(GREETING)
    call.played()
    call.said("Was gibt es", after=1.0)
    call.key("2")
    # A key reports it as typed (#1121).
    assert call.core.calls[-1] == ("unheard_by_key", "Wir haben viele Gerichte.")
    call.wait(GAP + 0.1)
    call.played()
    call.said("Was gibt es", after=1.0)
    call.said("Nein", after=1.0)
    assert call.core.calls[-2:] == [
        ("unheard", "Wir haben viele Gerichte."),
        ("turn", "Nein"),
    ]


def test_a_sentence_played_to_its_end_is_no_cut(call):
    call.core.replies["Was gibt es"] = [("say", "Wir haben viele Gerichte.", True)]
    call.start(GREETING)
    call.played()
    call.said("Was gibt es", after=1.0)
    call.played(after=2.0)
    call.said("Die dreiundzwanzig bitte", after=1.0)
    assert call.core.count("unheard") == 0
    assert call.core.turns()[-1] == "Die dreiundzwanzig bitte"


def test_an_utterance_the_ear_never_finishes_is_a_failure(call):
    """The caller talks over a sentence, playback is dropped, and then the ear
    owes the finished utterance. If it never comes, nothing else would ever
    happen on the call: a failure, and the team (Codex PR #286, rule 5)."""
    call.core.on_failure = OUTAGE
    call.core.replies["Was gibt es"] = [("say", "Wir haben viele Gerichte.", True)]
    call.start(GREETING)
    call.played()
    call.said("Was gibt es", after=1.0)
    call.partial("die dreiundzwanzig")
    assert call.line.kinds()[-1] == "flush"
    call.wait(UTTERANCE - 0.5)
    assert call.core.count("voice_failure") == 0 and call.core.count("silence") == 0
    call.wait(1.0)
    assert call.core.count("voice_failure") == 1
    assert call.line.played()[-1] == "Technische Störung."


def test_an_utterance_begun_on_a_quiet_line_and_never_finished_is_a_failure(call):
    call.core.on_failure = OUTAGE
    call.start(GREETING)
    call.played()
    call.clock.now += 1.0
    call.partial("ich hätte")
    call.wait(UTTERANCE + 0.5)
    assert call.core.count("voice_failure") == 1 and call.core.count("silence") == 0


def test_an_utterance_may_take_as_long_as_the_caller_speaks(call):
    call.start(GREETING)
    call.played()
    for _ in range(UTTERANCE_TICKS := 30):  # thirty seconds, reported once a second
        call.clock.now += 1.0
        call.partial("")
    call.said("Eine lange Bestellung", after=0.5)
    assert call.core.count("voice_failure") == 0
    assert (
        call.core.turns() == ["Eine lange Bestellung"] and UTTERANCE_TICKS > UTTERANCE
    )


def test_no_silence_is_counted_while_the_ear_owes_an_utterance(call):
    """The caller began to answer while the question was still playing. The
    question ends, the ear is still working on the answer: that is no silent
    line, however long the ear may take (Codex PR #286)."""
    call.core.replies["Was gibt es"] = [("say", READBACK)]
    call.start(GREETING)
    call.played()
    call.said("Was gibt es", after=1.0)
    call.partial("ja das")
    call.played(after=1.0)
    call.wait(SILENCE + 0.5)
    assert call.core.count("silence") == 0
    call.said("Ja, das stimmt", after=0.5)
    assert call.core.turns()[-1] == "Ja, das stimmt" and call.core.count("silence") == 0


def test_an_utterance_has_an_end_however_long_the_ear_reports_speech(call):
    """A detector stuck in "speech" reports it for ever. Without a limit the
    call would stay open past everything, the tenant's call limit included,
    which is checked when a turn begins (Codex PR #286)."""
    call.core.on_failure = OUTAGE
    call.start(GREETING)
    call.played()
    for _ in range(int(UTTERANCE_LIMIT) - 1):
        call.clock.now += 1.0
        call.partial("")
    assert call.core.count("voice_failure") == 0
    for _ in range(3):
        call.clock.now += 1.0
        call.partial("")
    assert call.core.count("voice_failure") == 1


def test_noise_does_not_move_the_silence(call):
    """Line noise is no sign of the caller: the silent line is counted from
    the end of playback as before it, or a burst every few seconds keeps the
    call on the AI leg past its limit with no turn at all (#675, rule 5)."""
    call.start(GREETING)
    call.played()
    call.clock.now += 1.0
    call.partial("")
    call.said("Ja", after=1.0, speech=False)
    call.wait(SILENCE - 2.5)
    assert call.core.count("silence") == 0
    call.wait(1.0)
    assert call.core.count("silence") == 1 and call.core.count("voice_failure") == 0


def test_noise_for_hours_still_reaches_the_silence(call):
    """#675: the reviewer's case, a burst of noise every five seconds for two
    hours. The silence comes on time each time, and the core gets its turn."""
    call.start(GREETING)
    call.played()
    played = call.clock.now
    for _ in range(int(2 * 3600 / 5)):
        call.partial("")
        call.said("hm", after=0.2, speech=False)
        call.wait(4.8)
        if call.core.count("silence"):
            break
    assert call.core.count("silence") == 1
    assert call.clock.now - played <= SILENCE + 5.0


def test_a_hash_alone_does_not_move_the_silence(call):
    """#675: a lone hash hands nothing over and is no sign of the caller."""
    call.start(GREETING)
    call.played()
    call.clock.now += SILENCE - 1.0
    call.key("#")
    call.wait(1.1)
    assert call.core.count("silence") == 1


def test_an_utterance_said_into_a_read_back_starts_the_silence_anew(call):
    """Speech taken for no answer, as into a read-back reported late, is the
    caller: the silent line is counted from there."""
    call.core.replies["Das wars"] = [("say", READBACK)]
    call.start(GREETING)
    call.played()
    call.said("Das wars", after=1.0)
    call.said("Ja", after=0.5)  # into the read-back that may not be interrupted
    call.played(after=0.1)
    call.ear.hear(Heard("Ja genau", ended_at=call.clock.now - 0.05))
    call.s.drain()
    assert call.core.turns() == ["Das wars"]
    call.wait(SILENCE - 0.5)
    assert call.core.count("silence") == 0
    call.wait(1.0)
    assert call.core.count("silence") == 1


def test_a_hash_alone_that_stopped_a_sentence_leaves_the_call_waiting(call):
    call.core.replies["Was gibt es"] = [("say", "Wir haben viele Gerichte.", True)]
    call.start(GREETING)
    call.played()
    call.said("Was gibt es", after=1.0)
    call.key("#")
    assert call.line.kinds()[-1] == "flush"
    call.wait(SILENCE + 0.1)
    assert call.core.count("silence") == 1


def test_a_key_stops_a_sentence_that_may_be_interrupted(call):
    call.core.replies["Was gibt es"] = [("say", "Wir haben viele Gerichte.", True)]
    call.start(GREETING)
    call.played()
    call.said("Was gibt es", after=1.0)
    call.key("2")
    assert call.line.kinds()[-1] == "flush"


def test_a_finished_word_stops_a_sentence_that_may_be_interrupted(call):
    """One word is no barge-in while it is being said, but a finished "Nein" is
    an answer: the agent stops and takes it, instead of talking over it."""
    call.core.replies["Was gibt es"] = [("say", "Wir haben viele Gerichte.", True)]
    call.start(GREETING)
    call.played()
    call.said("Was gibt es", after=1.0)
    call.said("Nein", after=1.0)
    assert call.line.kinds()[-1] == "flush" and call.core.turns()[-1] == "Nein"


def test_what_was_said_before_the_answer_began_does_not_stop_it(call):
    """The guest added a sentence while the core was still working. It is the
    next turn, and the answer to the first one is played to its end first."""
    call.core.replies["Die 23"] = [("say", "Nummer 23.", True)]
    call.core.replies["Und die 13"] = [("say", "Nummer 13.", True)]
    call.start(GREETING)
    call.played()
    call.clock.now += 1.0
    first, second = call.clock.now, call.clock.now + 0.5
    call.ear.hear(Heard("Die 23", ended_at=first))
    call.clock.now += 2.0  # the core took its time
    call.ear.hear(Heard("Und die 13", ended_at=second))
    call.s.drain()
    assert call.core.turns() == ["Die 23", "Und die 13"]
    assert "flush" not in call.line.kinds()
    assert call.line.played()[-2:] == ["Nummer 23.", "Nummer 13."]
    # The second sentence was said before the guest heard the answer to the
    # first: the core learns that before the turn (Codex PR #291).
    assert call.core.calls[-2:] == [("unheard", "Nummer 23."), ("turn", "Und die 13")]


def test_speech_that_began_before_the_answer_does_not_stop_it(call):
    """The guest was already saying the next sentence while the core worked on
    the first. That partial is older than the answer on the line: no barge-in,
    as for the finished utterance (Codex PR #286)."""

    class Slow(FakeMouth):
        def speak(self, text):
            call.clock.now += 2.0
            return super().speak(text)

    call.s._mouth = Slow()
    call.core.replies["Die 23"] = [("say", "Nummer 23.", True)]
    call.start()
    call.clock.now += 1.0
    call.ear.hear(Heard("Die 23", ended_at=call.clock.now))
    call.ear.hear(Heard("und die dreizehn", final=False, ended_at=call.clock.now))
    call.s.drain()
    assert call.line.played() == ["Nummer 23."] and "flush" not in call.line.kinds()
    call.partial("und die dreizehn bitte")  # still speaking, now over the answer
    assert call.line.kinds()[-1] == "flush"


def test_a_partial_counts_by_the_time_of_its_audio_not_of_its_report(call):
    """The audio waited in the queue while the core worked, so the ear reports
    the guest's words late. They were spoken before the answer was on the
    line: no barge-in, whenever the report arrives (Codex PR #286)."""
    call.core.replies["Die 23"] = [("say", "Nummer 23.", True)]
    call.start()
    call.said("Die 23", after=1.0)
    spoken = call.clock.now - 0.5  # before the answer was on the line
    call.clock.now += 2.0
    call.ear.hear(Heard("und die dreizehn", final=False, ended_at=spoken))
    call.s.drain()
    assert "flush" not in call.line.kinds()


def test_a_key_pressed_before_the_answer_does_not_stop_it(call):
    """As for speech: the key waited in the queue behind a slow turn."""

    class Slow(FakeMouth):
        def speak(self, text):
            call.clock.now += 2.0
            return super().speak(text)

    call.s._mouth = Slow()
    call.core.replies["Die 23"] = [("say", "Nummer 23.", True)]
    call.start()
    call.clock.now += 1.0
    call.ear.hear(Heard("Die 23", ended_at=call.clock.now))
    call.s.key("4")
    call.s.drain()
    assert call.line.played() == ["Nummer 23."] and "flush" not in call.line.kinds()
    call.wait(GAP + 0.1)
    # Typed before the answer began to play: the core learns that before the
    # keys, as for speech (deep review of the #888 round 3 `last_say` PR).
    assert call.core.calls[-2:] == [("unheard_by_key", "Nummer 23."), ("dtmf", "4")]


def _answer_after_a_slow_turn(call, *sentences: str, keys: str = "") -> float:
    """The guest said "Die 23", typed `keys` half a second later, and the core
    took two seconds to answer with `sentences`, all of them interruptible.
    Returns when the answer began to play."""
    call.core.replies["Die 23"] = [("say", text, True) for text in sentences]
    call.start(GREETING)
    call.played()
    call.clock.now += 1.0
    call.ear.hear(Heard("Die 23", ended_at=call.clock.now))
    call.clock.now += 0.5
    for digit in keys:
        call.s.key(digit)
    call.clock.now += 1.5  # the core took its time
    call.s.drain()
    return call.clock.now


def test_keys_typed_before_the_answer_and_handed_over_after_it_played_count_unheard(
    call,
):
    """The gap ends after the answer was played to its end. The keys were
    still typed before the guest heard a word of it."""
    _answer_after_a_slow_turn(call, "Nummer 23.", keys="4")
    assert "flush" not in call.line.kinds() and call.core.count("dtmf") == 0
    call.played(after=1.0)
    call.wait(GAP)
    assert call.core.calls[-2:] == [("unheard_by_key", "Nummer 23."), ("dtmf", "4")]


def test_keys_typed_after_the_answer_was_played_are_no_cut(call):
    _answer_after_a_slow_turn(call, "Nummer 23.")
    call.played(after=1.0)
    call.clock.now += 1.0
    call.key("42#")
    assert call.core.calls[-1] == ("dtmf", "42") and call.core.count("unheard") == 0
    # Keys report a cut as typed (#1121): that kind may not come here either.
    assert call.core.count("unheard_by_key") == 0


def test_a_final_reported_after_the_answer_was_played_is_still_older_than_it(call):
    """The ear reports the end of an utterance late, after the whole answer
    was played. The guest finished speaking before it began: they answer
    nothing of it (deep review of the #888 round 3 `last_say` PR)."""
    began = _answer_after_a_slow_turn(call, "Nummer 23.")
    call.played(after=1.0)
    call.ear.hear(Heard("Und die 13", ended_at=began - 0.5))
    call.s.drain()
    assert call.core.calls[-2:] == [("unheard", "Nummer 23."), ("turn", "Und die 13")]


def test_a_late_final_misses_only_the_sentences_played_after_it_ended(call):
    began = _answer_after_a_slow_turn(call, "Gern.", "Für wie viele Personen?")
    call.clock.now += 1.0
    call.s.played(call.line.mark - 1)  # "Gern." heard to its end
    call.played(after=1.0)
    call.ear.hear(Heard("Zu viert", ended_at=began + 1.5))
    call.s.drain()
    assert call.core.calls[-2:] == [
        ("unheard", "Für wie viele Personen?"),
        ("turn", "Zu viert"),
    ]


def test_a_late_final_said_after_the_answer_was_played_is_no_cut(call):
    _answer_after_a_slow_turn(call, "Nummer 23.")
    call.played(after=1.0)
    call.ear.hear(Heard("Und die 13", ended_at=call.clock.now + 0.5))
    call.clock.now += 1.0
    call.s.drain()
    assert call.core.turns()[-1] == "Und die 13" and call.core.count("unheard") == 0


def test_nothing_is_interrupted_once_a_transfer_or_hangup_waits(call):
    call.core.replies["Tschüss"] = [("say", "Auf Wiederhören.", True), ("hangup",)]
    call.start(GREETING)
    call.played()
    call.said("Tschüss", after=1.0)
    call.partial("halt warten Sie")
    call.key("1")
    call.said("Halt, noch etwas", after=0.5)
    assert "flush" not in call.line.kinds() and call.core.turns() == ["Tschüss"]
    call.played(after=1.0)
    assert call.s.outcome == "hangup"


# --- Keypad ----------------------------------------------------------------------------


def test_digits_are_handed_over_as_one_answer_at_the_hash(call):
    call.start(GREETING)
    call.played()
    call.clock.now += 1.0
    call.key("42#")
    assert call.core.calls[-1] == ("dtmf", "42")


def test_digits_are_handed_over_after_a_gap(call):
    call.start(GREETING)
    call.played()
    call.clock.now += 1.0
    call.key("4")
    call.wait(GAP - 0.5)
    call.key("2")
    call.wait(GAP - 0.5)
    assert call.core.count("dtmf") == 0
    call.wait(1.0)
    assert call.core.calls[-1] == ("dtmf", "42")


def test_digits_that_waited_in_the_queue_stay_one_answer(call):
    """The worker was busy for longer than the gap. The keys were pressed a
    second apart, and that is what counts, not when they are looked at
    (Codex PR #286)."""
    call.start(GREETING)
    call.played()
    call.clock.now += 1.0
    call.s.key("4")
    call.clock.now += 1.0
    call.s.key("2")
    call.clock.now += 10.0  # the worker comes to them only now
    call.s.drain()
    assert [c for c in call.core.calls if c[0] == "dtmf"] == [("dtmf", "42")]


def test_keys_without_end_are_handed_over_at_a_length(call):
    """A key every two seconds never leaves the gap, so the entry would never
    end and no turn would begin, the tenant's call limit included
    (Codex PR #286). No number on a telephone is that long."""
    call.start(GREETING)
    call.played()
    for n in range(KEYPAD_MAX_DIGITS + 3):
        call.clock.now += GAP - 1.0
        call.key(str(n % 10))
    handed = [c[1] for c in call.core.calls if c[0] == "dtmf"]
    assert [len(digits) for digits in handed] == [KEYPAD_MAX_DIGITS]


def test_a_hash_alone_hands_nothing_over(call):
    call.start(GREETING)
    call.played()
    call.clock.now += 1.0
    call.key("#")
    assert call.core.count("dtmf") == 0


# --- Silence ---------------------------------------------------------------------------


def test_silence_is_counted_from_the_end_of_playback(call):
    call.start(GREETING)
    call.wait(GRACE - 1)  # still playing: no silence yet
    assert call.core.count("silence") == 0
    call.played()
    call.wait(SILENCE - 0.5)
    assert call.core.count("silence") == 0
    call.wait(1.0)
    assert call.core.count("silence") == 1
    call.wait(SILENCE - 0.5)  # reported once per silence
    assert call.core.count("silence") == 1
    call.wait(1.0)  # the core said nothing: the next silence counts from the report
    assert call.core.count("silence") == 2


def test_a_re_prompt_starts_the_silence_anew(call):
    call.core.on_silent = [("say", "Sind Sie noch da?", True)]
    call.start(GREETING)
    call.played()
    call.wait(SILENCE + 0.1)
    call.wait(GRACE - 1)  # the re-prompt is still playing
    assert call.core.count("silence") == 1
    call.played()
    call.wait(SILENCE + 0.1)
    assert call.core.count("silence") == 2


def test_a_caller_who_speaks_is_not_silent(call):
    """From the first word of an utterance to its end no silence is counted."""
    call.start(GREETING)
    call.played()
    call.wait(SILENCE - 1)
    call.partial("ähm")
    call.wait(2.0)  # past the silence timeout, in the middle of the utterance
    assert call.core.count("silence") == 0
    call.said("Ähm, einen Tisch bitte", after=0.5)
    assert call.core.turns() == ["Ähm, einen Tisch bitte"]
    assert call.core.count("silence") == 0


def test_speech_without_words_yet_is_no_silence(call):
    """An ear without partial transcripts still says that the caller is
    speaking: a long order must not be answered with "Sind Sie noch da?" in the
    middle of it (Codex PR #286). Speech alone stops no sentence."""
    call.core.replies["Was gibt es"] = [("say", "Wir haben viele Gerichte.", True)]
    call.start(GREETING)
    call.played()
    for _ in range(20):  # twenty seconds of speech, reported once a second
        call.clock.now += 1.0
        call.partial("")
    assert call.core.count("silence") == 0
    call.said("Was gibt es", after=0.5)
    call.partial("")
    assert "flush" not in call.line.kinds()
    call.said("hm", after=0.5, speech=False)  # it was noise: the utterance ends
    call.played()
    call.wait(SILENCE + 0.1)
    assert call.core.count("silence") == 1


def test_an_answer_that_waited_in_the_queue_is_no_silence(call):
    """The guest answered three seconds after the question, the worker comes to
    it ten seconds later: an answer, not a silent line."""
    call.start(GREETING)
    call.played()
    call.clock.now += 3.0
    call.ear.hear(Heard("Einen Tisch bitte", ended_at=call.clock.now))
    call.clock.now += 10.0
    call.s.drain()
    assert call.core.turns() == ["Einen Tisch bitte"]
    assert call.core.count("silence") == 0


def test_a_turn_without_an_answer_starts_the_silence_too(call):
    call.start(GREETING)
    call.played()
    call.said("Hm", after=1.0)  # the core says nothing
    call.wait(SILENCE + 0.1)
    assert call.core.count("silence") == 1


def test_no_silence_once_the_call_is_ending(call):
    call.core.replies["Tschüss"] = [("say", "Auf Wiederhören."), ("hangup",)]
    call.start(GREETING)
    call.played()
    call.said("Tschüss", after=1.0)
    call.wait(SILENCE * 2)
    assert call.core.count("silence") == 0


# --- Ear or mouth fails ----------------------------------------------------------------

OUTAGE = [("say", "Technische Störung."), ("transfer", "+497215550000")]


def test_an_ear_that_fails_hands_the_call_to_the_team(call):
    call.core.on_failure = OUTAGE
    call.start(GREETING)
    call.played()
    call.ear.broken = True
    call.s.audio(b"\x00")
    call.s.audio(b"\x00")
    call.s.drain()
    assert call.core.count("voice_failure") == 1
    # An ear that raises is a fault of ours, not of the caller's line (#1131).
    assert ("voice_failure", False) in call.core.calls
    assert call.line.played()[-1] == "Technische Störung."
    call.played(after=1.0)
    assert call.s.outcome == "transfer"


def test_a_mouth_that_fails_still_hands_the_call_to_the_team(call):
    """The outage sentence cannot be spoken either. The transfer is what counts."""
    call.core.on_failure = OUTAGE
    call.core.replies["Hallo"] = [("say", "Guten Tag noch einmal.")]
    call.start(GREETING)
    call.played()
    call.mouth.broken = True
    call.said("Hallo", after=1.0)
    assert call.core.count("voice_failure") == 1
    assert call.line.played() == ["Guten Tag."]
    assert call.line.actions[-1] == ("transfer", "+497215550000")


def test_a_farewell_that_cannot_be_spoken_does_not_end_in_a_hangup(call):
    """The mouth fails on the last sentence and the hangup is asked for right
    behind it. A call whose voice failed is not hung up by us: the core's
    transfer, or the dialplan, takes it to the team (Codex PR #286, rule 5)."""
    call.core.replies["Tschüss"] = [("say", "Auf Wiederhören."), ("hangup",)]
    call.core.on_failure = [("transfer", "+497215550000")]
    call.start(GREETING)
    call.played()
    call.mouth.broken = True
    call.said("Tschüss", after=1.0)
    assert "hangup" not in call.line.kinds()
    assert call.line.actions[-1] == ("transfer", "+497215550000")


def test_a_failed_call_the_core_has_closed_already_goes_to_the_dialplan(call):
    """The handler had finished the call when it asked for the hangup, so it
    does not answer the failure. No hangup either way: ended as failed."""
    call.core.replies["Tschüss"] = [("say", "Auf Wiederhören."), ("hangup",)]
    call.start(GREETING)
    call.played()
    call.mouth.broken = True
    call.said("Tschüss", after=1.0)
    assert "hangup" not in call.line.kinds() and call.s.outcome == "failed"


def test_the_core_is_told_of_a_failure_even_if_the_line_refuses_the_flush(call):
    """Two things break at once: the ear, and the line when asked to drop what
    is queued. The core must still close its call (Codex PR #286)."""
    call.core.replies["Was gibt es"] = [("say", "Eine lange Liste.", True)]
    call.start(GREETING)
    call.played()
    call.said("Was gibt es", after=1.0)
    call.line.refuses_flush = True
    call.ear.broken = True
    call.s.audio(b"\x00")
    call.s.drain()
    assert call.core.count("voice_failure") == 1 and call.s.outcome == "failed"


def test_a_failure_drops_what_is_still_queued(call):
    call.core.on_failure = OUTAGE
    call.core.replies["Was gibt es"] = [("say", "Eine lange Liste.", True)]
    call.start(GREETING)
    call.played()
    call.said("Was gibt es", after=1.0)
    call.ear.broken = True
    call.s.audio(b"\x00")
    call.s.drain()
    assert call.line.kinds()[-2:] == ["flush", "play"]


def test_a_failure_behind_a_queued_transfer_performs_it_at_once(call):
    """The transfer waits for its sentence and the media connection breaks.
    The flush drops the sentence, so nothing reports its end; the core's own
    transfer does not replace the first, and the session sat on the line
    without a timer (#652, rule 5). The core is still told: its log says the
    voice failed."""
    call.core.replies["Chef"] = [("say", "Ich verbinde Sie."), ("transfer", "+4930")]
    call.core.on_failure = OUTAGE
    call.start(GREETING)
    call.played()
    call.said("Chef", after=1.0)
    call.s.broken()
    call.s.drain()

    assert call.core.count("voice_failure") == 1
    assert call.s.outcome == "transfer"
    assert call.line.actions[-1] == ("transfer", "+4930")
    assert call.line.played()[-1] == "Ich verbinde Sie."  # no sentence behind it


def test_the_close_behind_a_broken_line_is_no_caller_who_hung_up(call):
    """A frame the line does not understand: the router reports the session
    broken, then closes the leg itself. That close is ours, not the caller's:
    the session ends as failed and the dialplan rings the team, with no card
    "hung up before the team rang" (#1130 finding 24, docs/20 section 4)."""
    call.core.on_failure = OUTAGE
    call.start(GREETING)
    call.played()
    call.s.broken()
    call.s.closed()
    call.s.drain()

    assert call.core.count("voice_failure") == 1
    assert call.s.outcome == "failed"
    assert call.core.hung_up is False and call.core.line_failed is True


def test_speech_without_a_transcript_twice_is_a_failure_of_the_ear(call):
    call.core.on_failure = OUTAGE
    call.start(GREETING)
    call.played()
    call.said("", after=1.0)
    assert call.core.count("voice_failure") == 0
    call.said("Die 23", after=1.0)
    call.said("", after=1.0)
    assert call.core.count("voice_failure") == 0  # not twice in a row
    call.said("  ", after=1.0)
    assert call.core.count("voice_failure") == 1
    # Speech twice in a row and nothing made of it: the line is bad, and the
    # core says so before it rings the team (#1131).
    assert ("voice_failure", True) in call.core.calls


def test_a_failure_the_core_does_not_answer_ends_the_session_for_the_dialplan(call):
    """After a failure nothing listens any more. If the core neither transfers
    nor hangs up (it does not know the call), the session must not sit on the
    line: it ends as failed, and the dialplan rings the team (rule 5)."""
    call.start(GREETING)
    call.played()
    call.ear.broken = True
    call.s.audio(b"\x00")
    call.s.drain()
    assert call.core.count("voice_failure") == 1
    assert call.s.outcome == "failed" and "hangup" not in call.line.kinds()


def test_nothing_is_heard_after_a_failure(call):
    call.core.on_failure = OUTAGE
    call.start(GREETING)
    call.played()
    call.ear.broken = True
    call.s.audio(b"\x00")
    call.s.drain()
    call.said("Ja", after=0.5)
    call.key("1#")
    assert call.core.turns() == [] and call.core.count("dtmf") == 0


# --- The line goes, the core crashes -----------------------------------------------------


def test_a_caller_who_hangs_up_ends_the_call(call):
    call.start(GREETING)
    call.s.closed()
    call.s.drain()
    assert call.core.calls[-1] == ("ended",) and call.s.outcome == "closed"
    assert call.ear.closed
    call.said("Hallo", after=1.0)
    assert call.core.turns() == []


def test_a_crash_in_the_core_ends_the_session_without_a_hangup(call):
    """Only an explicit hangup lets the dialplan end the call; after anything
    else it rings the team (docs/20 §5)."""
    call.core.crash_on = "Hallo"
    call.start(GREETING)
    call.played()
    call.said("Hallo", after=1.0)
    assert call.s.outcome == "failed"
    assert "hangup" not in call.line.kinds() and "transfer" not in call.line.kinds()
    # The core is told of the failure first, so it logs one, not a caller who
    # hung up; then of the end of the leg, on which it closes its call log.
    assert call.core.calls[-2:] == [("voice_failure", False), ("ended",)]


def test_a_transfer_the_telephone_system_refuses_fails_the_session(call):
    call.line.refuses_transfer = True
    call.start(("transfer", "+497215550000"))
    assert call.s.outcome == "failed" and call.s.transfer_target is None


# --- A line that does not report the end of playback ------------------------------------


def test_a_lost_end_of_playback_is_a_failure_and_never_a_read_back_heard(call):
    """The line owes a mark for what it played. If none comes, nobody knows
    whether the guest heard the read-back: the call goes to the team, and no
    "Ja" is taken as its answer (Codex PR #286, hard rules 3 and 5)."""
    call.core.on_failure = OUTAGE
    call.core.replies["Das wars"] = [("say", READBACK)]
    call.start(GREETING)
    call.played()
    call.said("Das wars", after=1.0)
    call.wait(GRACE - 1)  # may still be playing
    assert call.core.count("voice_failure") == 0
    call.wait(1.5)  # the grace is over, no mark came
    assert call.core.count("voice_failure") == 1
    call.said("Ja", after=0.5)
    assert call.core.turns() == ["Das wars"]
    # The outage sentence gets no mark either: the transfer does not wait for it.
    call.wait(GRACE + 0.5)
    assert call.line.actions[-1] == ("transfer", "+497215550000")
    assert call.s.outcome == "transfer"


def test_a_lost_end_of_playback_of_a_plain_sentence_is_a_failure_too(call):
    call.core.on_failure = OUTAGE
    call.start(("say", "Was darf es sein?", True))
    call.wait(GRACE + 0.5)
    assert call.core.count("voice_failure") == 1 and call.core.count("silence") == 0


def test_a_farewell_nobody_may_have_heard_does_not_end_in_a_hangup(call):
    """The call was ending, the farewell was queued, and the line never said
    that it played. Hanging up would tell the dialplan that all is well; the
    caller may have heard nothing. Ended as failed, the team is rung
    (Codex PR #286, rule 5)."""
    call.core.replies["Tschüss"] = [("say", "Auf Wiederhören."), ("hangup",)]
    call.start(GREETING)
    call.played()
    call.said("Tschüss", after=1.0)
    call.wait(GRACE + 0.5)
    assert "hangup" not in call.line.kinds() and call.s.outcome == "failed"
    assert call.core.count("voice_failure") == 1


def test_a_lost_end_of_playback_does_not_hold_a_transfer_back(call):
    call.core.replies["Hilfe"] = [
        ("say", "Ich verbinde."),
        ("transfer", "+497215550000"),
    ]
    call.start(GREETING)
    call.played()
    call.said("Hilfe", after=1.0)
    call.wait(GRACE - 1)
    assert call.s.outcome == "open"
    call.wait(1.5)
    assert call.line.actions[-1] == ("transfer", "+497215550000")


def test_the_grace_counts_from_the_end_of_the_audio_not_from_its_start(call):
    """Ten seconds of audio are not given up on after five."""
    call.mouth.seconds = 10.0
    call.core.replies["Das wars"] = [("say", READBACK)]
    call.start()
    call.said("Das wars", after=1.0)
    call.wait(10.0 + GRACE - 1)
    assert call.core.count("voice_failure") == 0
    call.wait(1.5)
    assert call.core.count("voice_failure") == 1


def test_a_report_that_waited_in_the_queue_is_no_lost_end_of_playback(call):
    call.core.replies["Das wars"] = [("say", READBACK)]
    call.start(GREETING)
    call.played()
    call.said("Das wars", after=1.0)
    call.clock.now += 1.0
    call.s.played(call.line.mark)  # reported in time
    call.clock.now += GRACE * 4  # looked at late
    call.s.drain()
    assert call.core.count("voice_failure") == 0
    call.said("Ja", after=0.5)
    assert call.core.turns() == ["Das wars", "Ja"]


# --- A mouth that takes its time, or never finishes --------------------------------------


def test_a_second_sentence_that_took_long_to_make_is_no_lost_end_of_playback(call):
    """Two sentences in one turn, the second took six seconds to synthesize:
    its audio cannot be through before it was queued (Codex PR #286)."""

    class SlowOnTheSecond(FakeMouth):
        def speak(self, text):
            if text == "Zwei.":
                call.clock.now += 6.0
            return super().speak(text)

    call.s._mouth = SlowOnTheSecond()
    call.core.replies["Hallo"] = [("say", "Eins.", True), ("say", "Zwei.", True)]
    call.start()
    call.said("Hallo", after=1.0)
    assert call.core.count("voice_failure") == 0
    call.played(after=1.0)
    call.wait(SILENCE + 0.1)
    assert call.core.count("voice_failure") == 0 and call.core.count("silence") == 1


def test_what_was_said_while_the_mouth_was_working_does_not_stop_the_answer(call):
    """Playback begins when the audio is on the line, not when the sentence was
    asked for: an utterance that ended in between is the next turn and no
    barge-in (Codex PR #286)."""

    class SlowMouth(FakeMouth):
        def speak(self, text):
            call.clock.now += 2.0  # synthesis takes two seconds
            return super().speak(text)

    call.s._mouth = SlowMouth()
    call.core.replies["Die 23"] = [("say", "Nummer 23.", True)]
    call.core.replies["Und die 13"] = [("say", "Nummer 13.", True)]
    call.start()
    asked = call.clock.now + 1.0
    call.said("Die 23", after=1.0)
    call.ear.hear(Heard("Und die 13", ended_at=asked + 1.0))  # while it was made
    call.s.drain()
    assert "flush" not in call.line.kinds()
    assert call.line.played() == ["Nummer 23.", "Nummer 13."]


def test_a_mouth_that_never_finishes_does_not_hold_the_call(call):
    """A hung engine must not block the one worker of the call: after the
    deadline it is a failure, and the transfer still happens (Codex PR #286)."""
    hung = threading.Event()

    class HungMouth(FakeMouth):
        def speak(self, text):
            hung.wait(5)
            return super().speak(text)

    call.s._mouth = HungMouth()
    call.s._speak_seconds = 0.05
    call.core.on_failure = [("transfer", "+497215550000")]
    call.start(GREETING)
    hung.set()
    assert call.core.count("voice_failure") == 1
    assert call.line.actions == [("transfer", "+497215550000")]


def test_a_mouth_that_makes_no_audio_has_not_spoken(call):
    """An engine that returns an empty stream without an error. Queued as it
    is, the line would report the read-back as played, and the "Ja" behind it
    would answer a sentence nobody heard (Codex PR #286, hard rule 3)."""

    class Mute(FakeMouth):
        def speak(self, text):
            return iter(())

    call.core.on_failure = [("transfer", "+497215550000")]
    call.core.replies["Das wars"] = [("say", READBACK)]
    call.start(GREETING)
    call.played()
    call.s._mouth = Mute()
    call.said("Das wars", after=1.0)
    assert call.core.count("voice_failure") == 1
    assert call.line.played() == ["Guten Tag."]
    call.said("Ja", after=1.0)
    assert call.core.turns() == ["Das wars"]
    assert call.line.actions[-1] == ("transfer", "+497215550000")


def test_a_sentence_without_words_is_not_spoken_and_no_failure(call):
    """The core hands over an empty line now and then. Nothing to say is no
    broken mouth, and it protects nothing."""
    call.core.replies["Hm"] = [("say", "  "), ("say", "Wie bitte?", True)]
    call.start(GREETING)
    call.played()
    call.said("Hm", after=1.0)
    assert call.core.count("voice_failure") == 0
    assert call.line.played() == ["Guten Tag.", "Wie bitte?"]
    assert call.mouth.spoken == ["Guten Tag.", "Wie bitte?"]


def test_a_mouth_that_failed_is_not_asked_for_the_outage_sentence(call):
    """The engine hangs. Asking it again for the outage sentence would cost the
    caller a second deadline of silence before the team is rung
    (Codex PR #286)."""
    hung = threading.Event()
    asked: list[str] = []

    class HungMouth(FakeMouth):
        def speak(self, text):
            asked.append(text)
            hung.wait(5)
            return super().speak(text)

    call.s._mouth = HungMouth()
    call.s._speak_seconds = 0.05
    call.core.on_failure = OUTAGE
    call.start(GREETING)
    hung.set()
    assert asked == ["Guten Tag."]
    assert call.line.actions == [("transfer", "+497215550000")]


def test_a_mouth_that_raises_late_is_a_failure(call):
    class BrokenMidway(FakeMouth):
        def speak(self, text):
            yield b"half"
            raise RuntimeError("the stream broke")

    call.s._mouth = BrokenMidway()
    call.core.on_failure = [("transfer", "+497215550000")]
    call.start(GREETING)
    assert call.core.count("voice_failure") == 1 and call.line.played() == []


# --- The port over all sessions ---------------------------------------------------------


def test_the_port_reaches_a_call_by_its_session_id(call):
    call.start()
    call.lines.say("s1", "Guten Tag.")
    call.lines.say("other", "Niemand hört das.")
    call.lines.expect("other", ["Pho Bo"])
    call.lines.hangup("other")
    call.s.drain()
    assert call.line.played() == ["Guten Tag."]
    assert call.lines.caller_id("other") is None
    with pytest.raises(LookupError):
        call.lines.transfer("other", "+497215550000")
    call.lines.remove("s1")
    assert call.lines.caller_id("s1") is None


def test_key_terms_reach_the_ear_before_the_answer_to_the_turn(call):
    """Asked for in a turn, they are handed over when the turn returns, so the
    guest's answer to its question is heard with them (docs/20 §6)."""
    call.core.replies["Einmal Ente."] = [
        ("expect", ["Knusprige Ente", "Ente süß-sauer"]),
        ("say", "Die knusprige oder die süß-saure?", True),
    ]
    call.start(GREETING)
    call.played()
    call.said("Einmal Ente.", after=1.0)
    assert call.ear.expected == ["Knusprige Ente", "Ente süß-sauer"]
    assert call.line.played()[-1] == "Die knusprige oder die süß-saure?"


# --- The recording of a call the AI takes (T-11.3, docs/09 L2) --------------------------

FILE = "s1.wav"
A_FRAME = b"\x01\x02" * 160


@pytest.fixture
def folder(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "recording_enabled", True)
    monkeypatch.setattr(recordings, "FOLDER", tmp_path)
    return tmp_path


def on_the_tape(path) -> tuple[bytes, bytes]:
    """What the two channels of a finished recording hold."""
    with wave.open(str(path), "rb") as tape:
        assert (tape.getnchannels(), tape.getsampwidth()) == (2, 2)
        assert tape.getframerate() == SAMPLE_RATE
        data = tape.readframes(tape.getnframes())
    left, right = bytearray(), bytearray()
    for at in range(0, len(data), 4):
        left += data[at : at + 2]
        right += data[at + 2 : at + 4]
    return bytes(left), bytes(right)


def test_nothing_is_recorded_while_the_setting_is_off(call, tmp_path, monkeypatch):
    """The last gate behind the core's, and it costs the call nothing
    (docs/09 L2, CLAUDE.md §9)."""
    monkeypatch.setattr(recordings, "FOLDER", tmp_path)
    call.start(("say", "Guten Tag."))
    call.lines.start_recording("s1", FILE)
    call.s.audio(A_FRAME)
    call.s.drain()
    assert list(tmp_path.iterdir()) == []
    assert not call.s.over


def test_a_recording_holds_the_caller_left_and_the_ai_right(call, folder):
    call.start(("say", "Guten Tag."))
    call.played()
    call.lines.start_recording("s1", FILE)
    call.s.audio(A_FRAME)
    call.lines.say("s1", "Ab")
    call.s.audio(A_FRAME)
    call.s.drain()
    call.played()
    call.lines.hangup("s1")
    call.s.drain()
    call.played()
    call.s.drain()
    assert call.s.outcome == "hangup"

    left, right = on_the_tape(folder / FILE)
    assert left.startswith(A_FRAME + A_FRAME)
    # The sentence behind the first frame, and nothing of the greeting before.
    assert right[:320] == bytes(320)
    assert right[320:322] == b"Ab"


def test_what_was_said_before_the_yes_is_not_on_the_tape(call, folder):
    call.start(("say", "Guten Tag."))
    call.s.audio(b"\x09\x09" * 160)
    call.s.drain()
    call.played()
    call.lines.start_recording("s1", FILE)
    call.s.audio(A_FRAME)
    call.s.closed()
    call.s.drain()

    left, right = on_the_tape(folder / FILE)
    assert left == A_FRAME
    assert b"Guten" not in right


def test_a_recording_stops_at_the_handover(call, folder):
    """L11: the team is no part of the recording of a call the AI takes, and
    the sentence before the handover is the last on it. The line gets a plain
    transfer: the dialplan records nothing."""
    call.start(("say", "Guten Tag."))
    call.played()
    call.lines.start_recording("s1", FILE)
    call.s.audio(A_FRAME)
    call.lines.say("s1", "Ich verbinde Sie.")
    call.lines.transfer("s1", "+497215550000")
    call.s.drain()
    call.s.audio(b"\x07\x07" * 160)
    call.s.drain()
    call.played()
    call.s.drain()

    assert ("transfer", "+497215550000") in call.line.actions
    assert ("record_team_leg",) not in call.line.actions
    left, _ = on_the_tape(folder / FILE)
    assert b"\x07\x07" not in left


def test_a_recording_ends_with_a_caller_who_hangs_up(call, folder):
    call.start(("say", "Guten Tag."))
    call.played()
    call.lines.start_recording("s1", FILE)
    call.s.audio(A_FRAME)
    call.s.closed()
    call.s.drain()

    assert call.s.outcome == "closed"
    assert on_the_tape(folder / FILE)[0] == A_FRAME


def test_a_recording_ends_with_a_session_that_breaks(call, folder):
    call.start(("say", "Guten Tag."))
    call.played()
    call.lines.start_recording("s1", FILE)
    call.s.audio(A_FRAME)
    call.s.drain()
    call.core.crash_on = "Eins"
    call.said("Eins", after=1.0)

    assert call.s.outcome == "failed"
    assert on_the_tape(folder / FILE)[0] == A_FRAME


def test_a_withdrawal_stops_the_recording_and_deletes_the_file(call, folder):
    call.start(("say", "Guten Tag."))
    call.played()
    call.lines.start_recording("s1", FILE)
    call.s.audio(A_FRAME)
    call.lines.stop_recording("s1", discard=True)
    call.s.audio(A_FRAME)
    call.s.drain()

    assert list(folder.iterdir()) == []
    assert not call.s.over


def test_a_stop_without_discard_keeps_the_file(call, folder):
    call.start(("say", "Guten Tag."))
    call.played()
    call.lines.start_recording("s1", FILE)
    call.s.audio(A_FRAME)
    call.lines.stop_recording("s1")
    call.s.audio(b"\x07\x07" * 160)
    call.s.drain()

    assert on_the_tape(folder / FILE)[0] == A_FRAME


def test_a_flush_takes_what_was_not_played_off_the_tape(call, folder):
    call.start(("say", "Guten Tag."))
    call.played()
    call.lines.start_recording("s1", FILE)
    call.lines.say("s1", "Eine lange Antwort", True)
    call.s.drain()
    call.said("Halt.", after=0.1)
    call.s.closed()
    call.s.drain()

    assert ("flush",) in call.line.actions
    _, right = on_the_tape(folder / FILE)
    assert b"lange" not in right


def test_a_recording_that_cannot_begin_costs_the_call_nothing(
    call, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "recording_enabled", True)
    monkeypatch.setattr(recordings, "FOLDER", tmp_path / "gone")
    call.start(("say", "Guten Tag."))
    call.played()
    call.lines.start_recording("s1", FILE)
    call.s.audio(A_FRAME)
    call.s.drain()

    assert not call.s.over
    assert call.core.count("voice_failure") == 0
    assert call.ear.frames


def test_a_recording_that_fails_goes_and_costs_the_call_nothing(
    call, folder, monkeypatch
):
    call.start(("say", "Guten Tag."))
    call.played()
    call.lines.start_recording("s1", FILE)
    call.s.audio(A_FRAME)
    call.s.drain()

    def full(self, left, right):
        raise OSError("no space left on the device")

    monkeypatch.setattr("api.telephony.recording.Tape._write", full)
    call.s.audio(A_FRAME)
    call.s.drain()
    # The tape is gone: the next frame does not touch it.
    frames = len(call.ear.frames)
    call.s.audio(A_FRAME)
    call.s.drain()

    assert len(call.ear.frames) == frames + 1
    assert not call.s.over
    assert call.core.count("voice_failure") == 0
    assert list(folder.iterdir()) == []


def test_a_stop_said_into_a_protected_sentence_reaches_the_core_as_no_turn(
    call, folder
):
    """A read-back drops what is said into it (rule 3); a withdrawal must not
    get lost with it (L2)."""
    call.start(("say", "Guten Tag."))
    call.played()
    call.lines.start_recording("s1", FILE)
    call.lines.say("s1", READBACK)
    call.s.drain()

    call.said("Aufnahme stoppen", after=0.1)

    assert call.core.turns() == []
    assert ("talked_over", "Aufnahme stoppen") in call.core.calls


def test_a_protected_sentence_stays_protected_without_a_recording(call):
    """No turn without a recording either; the words still reach the core as
    talked over, where an allergy among them marks a card for the team (#970)."""
    call.start(("say", READBACK))
    call.said("Ich habe eine Nussallergie", after=0.1)
    assert call.core.turns() == []
    assert ("talked_over", "Ich habe eine Nussallergie") in call.core.calls


def test_a_recorded_team_leg_is_the_lines_to_record(call):
    """Mode `shadow`: the AI has no part in the call, so the session writes
    nothing, and the line tells the dialplan."""
    call.start(("say", "Frage."))
    call.played()
    call.lines.record_team_leg("s1")
    call.lines.transfer("s1", "+497215550000")
    call.s.drain()

    assert call.line.kinds()[-2:] == ["record_team_leg", "transfer"]
    assert call.s.outcome == "transfer"


# --- A stop while the call ends (#522, docs/09 L2) --------------------------------------

ENDINGS = pytest.mark.parametrize(
    "ending", [("hangup",), ("transfer", "+497215550000")], ids=["hangup", "transfer"]
)


def ending_after_a_recorded_turn(call, ending: tuple) -> None:
    """A recording runs, and the core ends the call: its last sentence plays."""
    call.core.replies["Danke"] = [("say", "Auf Wiederhören."), ending]
    call.start(GREETING)
    call.played()
    call.lines.start_recording("s1", FILE)
    call.said("Danke", after=1.0)
    assert call.s.outcome == "open"


@ENDINGS
def test_a_stop_said_while_the_call_ends_reaches_the_core_as_no_turn(
    call, folder, ending
):
    """The way to stop was promised at any time: the ear listens on while the
    last sentence plays, for a stop only."""
    ending_after_a_recorded_turn(call, ending)
    call.s.audio(A_FRAME)
    call.s.drain()
    call.partial("Aufnahme")
    call.said("Aufnahme stoppen", after=0.5)

    assert call.ear.frames[-1][0] == A_FRAME
    assert ("talked_over", "Aufnahme stoppen") in call.core.calls
    assert call.core.turns() == ["Danke"]
    call.played()
    assert call.line.actions[-1] == ending


@ENDINGS
def test_a_withdrawal_while_the_call_ends_deletes_the_file(call, folder, ending):
    """Also when the tape ended at the handover; and a second stop finds
    nothing left to stop."""
    ending_after_a_recorded_turn(call, ending)
    call.lines.stop_recording("s1", discard=True)
    call.s.drain()
    assert list(folder.iterdir()) == []

    call.said("Aufnahme stoppen", after=0.5)
    assert call.core.count("talked_over") == 0
    call.played()
    assert call.line.actions[-1] == ending


def test_nothing_is_listened_for_while_a_call_without_a_recording_ends(call):
    """The ear costs by the second: without a recording to stop it hears
    nothing of the farewell."""
    call.core.replies["Danke"] = [("say", "Auf Wiederhören."), ("hangup",)]
    call.start(GREETING)
    call.played()
    call.said("Danke", after=1.0)
    call.s.audio(A_FRAME)
    call.s.drain()
    call.said("Aufnahme stoppen", after=0.5)

    assert call.ear.frames == []
    assert call.core.count("talked_over") == 0


def test_an_ear_that_fails_while_a_recorded_call_ends_costs_the_ending_nothing(
    call, folder
):
    """Only a stop was listened for: the call ended as it should, and the
    team is not rung for it."""
    ending_after_a_recorded_turn(call, ("hangup",))
    call.ear.broken = True
    call.s.audio(A_FRAME)
    call.s.audio(A_FRAME)
    call.s.drain()
    call.said("Aufnahme stoppen", after=0.5)

    assert call.core.count("voice_failure") == 0
    assert call.core.count("talked_over") == 0
    call.played()
    assert call.s.outcome == "hangup"


def test_a_stop_after_the_line_is_gone_reaches_nobody(call, folder):
    ending_after_a_recorded_turn(call, ("hangup",))
    call.played()
    assert call.s.outcome == "hangup"

    call.said("Aufnahme stoppen", after=0.5)

    assert call.core.count("talked_over") == 0
    assert (folder / FILE).exists()


def test_a_stop_before_the_handover_keeps_the_team_leg_off_the_file(call):
    """Mode `shadow`: the line hears of the recorded leg only with the
    transfer, so a stop said into the sentences before it still holds."""
    call.start(("say", "Frage."))
    call.played()
    call.lines.record_team_leg("s1")
    call.lines.say("s1", "Ich verbinde Sie.")
    call.lines.transfer("s1", "+497215550000")
    call.s.audio(A_FRAME)
    call.s.drain()
    call.said("Aufnahme stoppen", after=0.5)
    assert ("talked_over", "Aufnahme stoppen") in call.core.calls

    call.lines.stop_recording("s1", discard=True)
    call.s.drain()
    call.played()

    assert call.ear.frames
    assert call.line.actions[-1] == ("transfer", "+497215550000")
    assert "record_team_leg" not in call.line.kinds()


# --- One worker per call -----------------------------------------------------------------


def test_the_worker_handles_the_events_of_a_call_in_order_and_ends_with_it():
    line, ear, mouth, lines = FakeLine(), FakeEar(), FakeMouth(), Lines()
    core = Core(lines)
    core.on_start = [GREETING]
    core.replies = {f"Satz {n}": [("say", f"Antwort {n}", True)] for n in range(20)}
    session = CallSession(
        "s1", line=line, ear=ear, mouth=mouth, events=core, silence_seconds=SILENCE
    )
    lines.add(session)
    # A daemon: a failure below must not leave the test run waiting for it.
    worker = threading.Thread(target=session.run, daemon=True)
    worker.start()

    def spoken(count: int) -> None:
        """Wait until the worker has queued that many sentences on the line."""
        for _ in range(500):
            if len(line.played()) >= count:
                return
            threading.Event().wait(0.01)
        raise AssertionError(f"the worker spoke {line.played()}")

    session.start()
    spoken(1)
    for n in range(20):
        session.played(line.mark)
        # Audio and keys from the line arrive on other threads meanwhile.
        session.audio(b"\x00")
        ear.hear(Heard(f"Satz {n}", ended_at=float("inf")))
        spoken(n + 2)
    session.closed()
    worker.join(timeout=5)
    assert not worker.is_alive() and session.outcome == "closed"
    assert core.turns() == [f"Satz {n}" for n in range(20)]
    assert line.played() == ["Guten Tag.", *(f"Antwort {n}" for n in range(20))]
    assert core.calls[-1] == ("ended",) and len(ear.frames) == 20


def test_the_worker_wakes_for_a_timer_without_an_event():
    """Nothing arrives on a silent line: the silence is reported all the same."""
    line, ear, mouth, lines = FakeLine(), FakeEar(), FakeMouth(), Lines()
    core = Core(lines)
    core.on_silent = [("hangup",)]
    session = CallSession(
        "s1", line=line, ear=ear, mouth=mouth, events=core, silence_seconds=0.05
    )
    lines.add(session)
    worker = threading.Thread(target=session.run, daemon=True)
    worker.start()
    session.start()
    worker.join(timeout=5)
    assert not worker.is_alive() and session.outcome == "hangup"
    assert core.count("silence") == 1


def test_an_event_cannot_overtake_one_that_has_its_time_already():
    """The time of an event and its place in the queue are taken together.
    Here the first poster is held between the clock and the queue until a
    second one has had every chance to get in front of it: without the lock it
    does, and the queue is out of order (Codex PR #286)."""
    import time

    first_has_its_time, second_tried = threading.Event(), threading.Event()
    calls = 0

    def clock() -> float:
        nonlocal calls
        calls += 1
        now = time.monotonic()
        if calls == 1:
            first_has_its_time.set()
            second_tried.wait(0.5)
        return now

    lines = Lines()
    session = CallSession(
        "s1",
        line=FakeLine(),
        ear=FakeEar(),
        mouth=FakeMouth(),
        events=Core(lines),
        silence_seconds=SILENCE,
        clock=clock,
    )

    def second() -> None:
        first_has_its_time.wait(5)
        session.key("1")
        second_tried.set()

    threads = [threading.Thread(target=session.audio, args=(b"",))]
    threads.append(threading.Thread(target=second))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    queued = [session._inbox.get_nowait() for _ in range(2)]
    assert [kind for kind, _, _ in queued] == ["audio", "key"]
    assert queued[0][1] <= queued[1][1]
