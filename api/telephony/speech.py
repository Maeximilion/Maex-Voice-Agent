"""Ports of the own voice layer: ear, mouth and the line (docs/20 §2, §4, §6).

A call session (`telephony/session.py`) sits between three things it does not
know by name:

- the `Ear` turns the caller's audio into text (speech-to-text),
- the `Mouth` turns a sentence into audio (text-to-speech),
- the `Line` is the caller's leg: it plays audio, drops what is queued, hands
  the call over or ends it.

One adapter per engine implements `Ear` or `Mouth` (`adapters/stt_<engine>.py`,
`adapters/tts_<engine>.py`, T-10.5), the media adapter implements `Line`
(`adapters/asterisk.py`, T-1.11), and `adapters/fake_speech.py` holds a fake of
each for tests. No engine and no telephone system is named here.

Audio is raw 16 bit mono in both directions, at the rate the line was dialled
with. Times are seconds on the session's clock.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Heard:
    """What the ear reports about the caller's speech.

    A partial (`final=False`) says the caller is speaking right now and what
    was understood so far. An adapter for an engine without partial transcripts
    still sends partials, with an empty text, from its own speech detector: at
    least once a second while the caller speaks. The session counts silence
    from them; without them a long order would be answered with "Sind Sie noch
    da?" in the middle of it. A final is one finished utterance: the engine's
    own end of utterance, or the silence detector of an adapter for an engine
    that has none (docs/20 §6). Every utterance that a partial announced ends
    with a final, also when nothing was understood (an empty text) or it was
    noise (`speech=False`): the session waits for it, and treats an ear that
    stays silent after a partial as failed.
    """

    text: str
    final: bool = True
    # When the audio this report is about ended, on the clock of the frames
    # fed (`Ear.feed`), not when the report is made: the ear may lag behind,
    # and audio may have waited before it was fed. For a final the session
    # measures it against the end of a read-back (hard rule 3); for a partial
    # against the start of the answer the caller may be talking over.
    ended_at: float = 0.0
    # Final only: was there speech energy under the words? An engine can make
    # words out of line noise; without energy they are not the caller's.
    speech: bool = True


@dataclass(frozen=True)
class SpeechUsage:
    """What one call cost the ear and the mouth: the seconds of audio fed to
    the ear (a streaming service bills what it was sent) and the characters
    given to the mouth (T-10.6). `no_caller_audio`: we answered at least a
    silence's length before the end of the call, and nothing of the caller had
    arrived by then, no frame or only digital zero (#651)."""

    heard_seconds: float = 0.0
    spoken_characters: int = 0
    no_caller_audio: bool = False


class Ear(Protocol):
    def open(self, sink: Callable[[Heard], None]) -> None:
        """Start listening for one call. Everything heard goes to `sink`, from
        any thread; the session only enqueues there."""
        ...

    def feed(self, frame: bytes, at: float) -> None:
        """Audio from the caller, in order; `at` is when the frame arrived.
        Raises when the engine fails. Must not wait for the engine: it is
        called fifty times a second by the one worker of the call. An adapter
        whose engine blocks runs it on a thread of its own, bounds its calls
        and reports through the sink."""
        ...

    def expect(self, terms: list[str]) -> None:
        """Words the caller's next utterances may hold (the dishes in question
        at this point of the call), until the next call of `expect`. An engine
        that takes key terms keeps what fits its prompt, one that takes none
        ignores them. Never raises."""
        ...

    def listen(self) -> None:
        """The agent's last sentence was heard to its end: what the caller says
        now answers it. An adapter whose speech detector grows dull on a quiet
        line takes a fresh one here, any other ignores it. Never raises."""
        ...

    def close(self) -> None:
        """The call is over. Never raises."""
        ...


class Mouth(Protocol):
    def speak(self, text: str) -> Iterable[bytes]:
        """The audio of one sentence, in pieces as the engine delivers them.
        Raises when the engine fails. The session gives a sentence a deadline
        and treats an engine that does not finish as failed."""
        ...


class Line(Protocol):
    """The caller's leg. Every method raises when the telephone system
    refuses.

    No method may wait for the telephone system: it hands the command over and
    returns. The session calls them from the one worker of the call, and it
    cannot bound them itself: a command it gave up waiting for could still be
    carried out later, a hangup while the dialplan is already ringing the
    team. An adapter whose transport can stall bounds and cancels its own
    commands and reports a leg it lost through `CallSession.closed`."""

    def answer(self) -> None:
        """Pick the call up. Before this the caller hears ringing."""
        ...

    def play(self, audio: bytes, mark: int) -> None:
        """Queue audio for the caller, behind what is queued already. When
        everything up to here was played, the line reports `mark` to the
        session (`CallSession.played`). Marks rise by one per call of `play`."""
        ...

    def flush(self) -> None:
        """Drop what is queued and not played yet. No mark is reported for it."""
        ...

    def transfer(self, target: str) -> None:
        """Hand the call to `target` (E.164). The leg is no longer ours."""
        ...

    def hangup(self) -> None:
        """End the call."""
        ...

    def record_team_leg(self) -> None:
        """The transfer that follows goes to a recorded team leg: the caller
        said yes, and the telephone system records it (T-11.3)."""
        ...
