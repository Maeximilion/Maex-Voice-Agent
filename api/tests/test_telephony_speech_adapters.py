"""telephony/adapters: the ear and the mouth of the test phase (T-10.5, docs/20 §6).

Against stand-ins for the engines: the detector reads the first byte of a
window (1 speech, 2 in between, 0 silence), the engine returns a fixed text and
keeps what it was given. The real engines are tested in
`test_telephony_speech_engines.py`, inside the image that has them.
"""

import threading
from itertools import pairwise
from types import SimpleNamespace
from typing import Any

import pytest

from api.telephony.adapters.stt_whisper import (
    FRESH_ON_SECONDS,
    MIN_SPEECH_SECONDS,
    PAD_SECONDS,
    PARTIAL_SECONDS,
    SAMPLE_RATE,
    TURN_END_SECONDS,
    WINDOW,
    Measure,
    SegmentingEar,
    log_measure,
)
from api.telephony.adapters.tts_piper import PiperMouth
from api.telephony.speech import Heard

SECONDS = WINDOW / SAMPLE_RATE  # one window
FRAME = 640  # 20 ms, what the media channel sends


def windows(seconds: float) -> int:
    return round(seconds / SECONDS)


def speech(n: int) -> bytes:
    return b"\x01" * (2 * WINDOW * n)


def between(n: int) -> bytes:
    return b"\x02" * (2 * WINDOW * n)


def silence(n: int) -> bytes:
    return b"\x00" * (2 * WINDOW * n)


def probability(window: bytes) -> float:
    return {1: 0.9, 2: 0.4, 0: 0.0}[window[0]]


class Engine:
    def __init__(self, text: str = "die 23", fails: bool = False) -> None:
        self.text = text
        self.fails = fails
        self.given: list[tuple[bytes, list[str]]] = []

    def __call__(self, audio: bytes, terms: list[str]) -> str:
        if self.fails:
            raise RuntimeError("engine failed")
        self.given.append((audio, terms))
        return self.text


def hear(ear, audio: bytes, *, frame: int = 2 * WINDOW, terms=None):
    """Feed `audio` in frames, each stamped with the time its end arrived,
    then close the ear and wait for its thread. What the ear reported."""
    heard: list[Heard] = []
    ear.open(heard.append)
    if terms is not None:
        ear.expect(terms)
    for start in range(0, len(audio), frame):
        chunk = audio[start : start + frame]
        ear.feed(chunk, (start + len(chunk)) / 2 / SAMPLE_RATE)
    end_of_audio(ear)
    return heard


def end_of_audio(ear: SegmentingEar) -> None:
    """Let the worker take everything fed, then stop it. `close` would drop
    what is still queued, as on a call that is gone."""
    ear._frames.put(None)
    assert ear.worker is not None
    ear.worker.join(5)


def at(n: int) -> Any:
    """When the audio of the n-th window (counted from 1) began: speech in it
    ended at that time or later."""
    return pytest.approx((n - 1) * SECONDS)


def finals(heard):
    return [h for h in heard if h.final]


# --- the ear -------------------------------------------------------------------------


def test_speech_is_reported_while_it_lasts_and_ends_in_one_final():
    engine = Engine()
    ear = SegmentingEar(engine, lambda: probability)
    heard = hear(ear, silence(10) + speech(31) + silence(30))

    partials = [h for h in heard if not h.final]
    assert [h.text for h in partials] == ["", ""]
    assert partials[0].ended_at == at(11)
    assert finals(heard) == [heard[-1]]
    assert (heard[-1].text, heard[-1].speech) == ("die 23", True)
    # The end of the speech, not when the silence after it was over.
    assert heard[-1].ended_at == at(41)
    # The engine hears the speech with a little before and after it.
    pad = windows(PAD_SECONDS)
    assert len(engine.given[0][0]) == 2 * WINDOW * (pad + 31 + pad)


def test_a_pause_shorter_than_the_turn_end_keeps_one_utterance():
    """A guest who stops to think between two dishes is not answered in the
    middle of the order (docs/20 §11: 500 ms cut one order in ten)."""
    engine = Engine()
    pause = windows(TURN_END_SECONDS) - 1
    heard = hear(
        SegmentingEar(engine, lambda: probability),
        speech(10) + silence(pause) + speech(10) + silence(30),
    )
    assert len(finals(heard)) == 1
    # The pause was asked early and dropped; the final holds both halves.
    pad = windows(PAD_SECONDS)
    assert [len(audio) for audio, _ in engine.given] == [
        2 * WINDOW * (10 + pad),
        2 * WINDOW * (10 + pause + 10 + pad),
    ]


# --- the engine starts during the turn end (#1104) -----------------------------------


class Texts(Engine):
    """Answers with the next of `texts`, one per request."""

    def __init__(self, *texts: str) -> None:
        super().__init__()
        self.texts = list(texts)
        self.asked = threading.Event()

    def __call__(self, audio: bytes, terms: list[str]) -> str:
        self.text = self.texts[len(self.given)]
        try:
            return super().__call__(audio, terms)
        finally:
            self.asked.set()


def test_the_engine_is_asked_once_the_silence_covers_the_pad():
    """The audio the engine hears ends with the pad of silence, so it is
    complete then: the engine starts there, not after the whole turn end."""
    engine = Engine()
    pad = windows(PAD_SECONDS)
    heard = hear(SegmentingEar(engine, lambda: probability), speech(10) + silence(pad))
    assert finals(heard) == []
    assert [len(audio) for audio, _ in engine.given] == [2 * WINDOW * (10 + pad)]
    assert windows(PAD_SECONDS) < windows(TURN_END_SECONDS)


def test_the_turn_end_hands_over_what_the_engine_heard_early():
    engine = Engine("die 23")
    heard = hear(SegmentingEar(engine, lambda: probability), speech(10) + silence(30))
    assert len(engine.given) == 1
    assert [(h.text, h.ended_at) for h in finals(heard)] == [("die 23", at(10))]


def test_speech_after_the_early_request_drops_its_text():
    """The guest goes on after a short pause: what the engine made of the
    first half is not the answer, the whole utterance is asked again."""
    engine = Texts("die 23", "die 23 und die 41")
    pad = windows(PAD_SECONDS)
    heard = hear(
        SegmentingEar(engine, lambda: probability),
        speech(10) + silence(pad) + speech(10) + silence(30),
    )
    assert [h.text for h in finals(heard)] == ["die 23 und die 41"]
    assert len(engine.given) == 2


def test_new_key_terms_after_the_early_request_ask_again():
    """The terms changed while the silence ran: the early text was heard
    without them."""
    engine = Texts("die Pho", "Pho Bo")
    ear = SegmentingEar(engine, lambda: probability)
    heard: list[Heard] = []
    ear.open(heard.append)
    ear.expect(["Pho Ga"])
    first = speech(10) + silence(windows(PAD_SECONDS))
    ear.feed(first, len(first) / 2 / SAMPLE_RATE)
    # The new terms come surely after the early request.
    assert engine.asked.wait(5)
    ear.expect(["Pho Bo"])
    ear.feed(silence(30), 5.0)
    end_of_audio(ear)
    assert [terms for _, terms in engine.given] == [["Pho Ga"], ["Pho Bo"]]
    assert [h.text for h in finals(heard)] == ["Pho Bo"]


def test_an_engine_that_fails_early_fails_the_next_feed():
    ear = SegmentingEar(Engine(fails=True), lambda: probability)
    hear(ear, speech(10) + silence(windows(PAD_SECONDS)))
    with pytest.raises(RuntimeError, match="speech-to-text failed"):
        ear.feed(silence(1), 2.0)


def test_a_pause_of_the_turn_end_ends_the_utterance():
    engine = Engine()
    pause = windows(TURN_END_SECONDS)
    heard = hear(
        SegmentingEar(engine, lambda: probability),
        speech(10) + silence(pause) + speech(10) + silence(30),
    )
    assert [h.ended_at for h in finals(heard)] == [at(10), at(10 + pause + 10)]
    # The second utterance starts with the silence before it, as the first did.
    second = engine.given[1][0]
    assert second.startswith(silence(windows(PAD_SECONDS)))


def test_a_click_is_no_speech_and_the_engine_is_not_asked():
    """The engine would make words of it; words without speech are no answer,
    least of all a yes (docs/20 §4)."""
    engine = Engine()
    short = windows(MIN_SPEECH_SECONDS) - 1
    heard = hear(
        SegmentingEar(engine, lambda: probability), speech(short) + silence(30)
    )
    assert finals(heard) == [heard[-1]]
    assert (heard[-1].text, heard[-1].speech) == ("", False)
    assert engine.given == []


def test_measuring_asks_the_engine_below_the_floor_and_the_caller_still_hears_no_speech():
    """#678: the windows, the floor and what the engine heard, for a final
    under the floor; the final itself is the one without measuring."""
    engine, measured = Engine("Ja."), list[Measure]()
    short = windows(MIN_SPEECH_SECONDS) - 1
    heard = hear(
        SegmentingEar(engine, lambda: probability, measured.append),
        speech(short) + silence(30),
    )
    assert measured == [Measure(short, windows(MIN_SPEECH_SECONDS), "Ja.")]
    assert measured[0].below
    assert (heard[-1].text, heard[-1].speech) == ("", False)


def test_measuring_a_final_over_the_floor_changes_nothing_for_the_caller():
    measured = list[Measure]()
    heard = hear(
        SegmentingEar(Engine("Ja."), lambda: probability, measured.append),
        speech(windows(MIN_SPEECH_SECONDS)) + silence(30),
    )
    assert [m.below for m in measured] == [False]
    assert (heard[-1].text, heard[-1].speech) == ("Ja.", True)


def test_a_measure_is_logged_as_one_line(caplog):
    with caplog.at_level("INFO"):
        log_measure(Measure(5, 8, "Nein."))
    assert "windows=5 floor=8 below=True heard='Nein.'" in caplog.text


def test_clicks_with_a_pause_between_are_no_speech():
    """Two clicks less than the turn end apart span more than the shortest
    speech, but hold 64 ms of it; the engine could make a "ja" of them
    (Codex PR #292, P1, hard rule 3)."""
    engine = Engine()
    heard = hear(
        SegmentingEar(engine, lambda: probability),
        speech(1) + silence(windows(MIN_SPEECH_SECONDS) + 2) + speech(1) + silence(30),
    )
    assert [(h.text, h.speech) for h in finals(heard)] == [("", False)]
    assert engine.given == []


def test_a_probability_in_between_continues_what_was_before():
    engine = Engine()
    # In between after speech: still speech.
    heard = hear(
        SegmentingEar(engine, lambda: probability),
        speech(10) + between(20) + silence(30),
    )
    assert finals(heard)[0].ended_at == at(30)
    # In between after silence began: still silence, the turn ends.
    heard = hear(
        SegmentingEar(engine, lambda: probability),
        speech(10) + silence(2) + between(30),
    )
    assert finals(heard)[0].ended_at == at(10)
    # In between alone starts nothing.
    assert (
        hear(SegmentingEar(engine, lambda: probability), between(30) + silence(30))
        == []
    )


def test_a_long_utterance_reports_speech_at_least_twice_a_second():
    heard = hear(
        SegmentingEar(Engine(), lambda: probability), speech(windows(3.0)) + silence(30)
    )
    times = [h.ended_at for h in heard if not h.final]
    gaps = [later - earlier for earlier, later in pairwise(times)]
    assert len(times) >= 6
    assert max(gaps) <= PARTIAL_SECONDS + SECONDS


def test_the_key_terms_go_to_the_engine_with_the_utterance():
    engine = Engine()
    hear(
        SegmentingEar(engine, lambda: probability),
        speech(10) + silence(30),
        terms=["Pho Bo", "Pho Ga"],
    )
    assert engine.given[0][1] == ["Pho Bo", "Pho Ga"]


def test_frames_of_any_size_are_judged_in_windows():
    engine = Engine()
    heard = hear(
        SegmentingEar(engine, lambda: probability),
        silence(10) + speech(31) + silence(30),
        frame=FRAME,
    )
    assert len(finals(heard)) == 1
    assert finals(heard)[0].ended_at == at(41)


def test_each_window_is_stamped_with_its_own_audio():
    """A frame can carry several windows. A "Ja" at its start with silence
    behind it ended before the frame arrived; stamped with the arrival of the
    frame, it would count as said after a read-back that ended in between
    (Codex PR #292, P1, hard rule 3)."""
    heard = hear(
        SegmentingEar(Engine(), lambda: probability),
        speech(10) + silence(30),
        frame=2 * WINDOW * 40,
    )
    assert heard[0].ended_at == at(1)
    assert finals(heard)[0].ended_at == at(10)


def test_a_window_keeps_the_time_of_audio_that_waited_for_the_next_frame():
    """The rest of a "Ja" waits in the ear until the next frame completes its
    window. If that frame comes late, after a read-back ended, the window must
    keep the time of the audio that waited (Codex PR #292, P1, hard rule 3)."""
    heard: list[Heard] = []
    ear = SegmentingEar(Engine(), lambda: probability)
    ear.open(heard.append)
    half = WINDOW  # bytes: half a window
    ear.feed(speech(9) + b"\x01" * half, 1.0)
    ear.feed(b"\x01" * half + silence(30), 5.0)
    end_of_audio(ear)
    began = 1.0 - half / 2 / SAMPLE_RATE  # where the tenth window began
    assert finals(heard)[0].ended_at == pytest.approx(began)


def test_a_closed_ear_drops_what_is_still_queued():
    """An engine that took long, a call that was handed to the team meanwhile:
    the audio queued behind it is not worked through, and nothing more is
    transcribed for a call that is gone (Codex PR #292, P2)."""
    working, release = threading.Event(), threading.Event()

    class Slow(Engine):
        def __call__(self, audio: bytes, terms: list[str]) -> str:
            working.set()
            release.wait(5)
            return super().__call__(audio, terms)

    engine = Slow()
    ear = SegmentingEar(engine, lambda: probability)
    ear.open(lambda heard: None)
    first = speech(10) + silence(30)
    ear.feed(first, len(first) / 2 / SAMPLE_RATE)
    assert working.wait(5)
    for n in range(5):
        ear.feed(speech(10) + silence(30), 2.0 + n)
    ear.close()
    release.set()
    assert ear.worker is not None
    ear.worker.join(5)
    assert len(engine.given) == 1


def test_an_engine_that_fails_fails_the_next_feed():
    """The session takes that as a failure of the ear and sends the call to
    the team (CLAUDE.md §2 rule 5)."""
    ear = SegmentingEar(Engine(fails=True), lambda: probability)
    hear(ear, speech(10) + silence(30))
    with pytest.raises(RuntimeError, match="speech-to-text failed"):
        ear.feed(silence(1), 2.0)


def test_what_is_being_said_when_the_line_closes_is_dropped():
    engine = Engine()
    heard = hear(SegmentingEar(engine, lambda: probability), speech(20))
    assert heard and finals(heard) == []
    assert engine.given == []


def test_silence_reports_nothing():
    assert hear(SegmentingEar(Engine(), lambda: probability), silence(100)) == []


# --- a fresh detector for the caller's answer (docs/20 §12) ------------------------------


class Detectors:
    """Makes detectors and keeps the windows each one heard."""

    def __init__(self) -> None:
        self.heard: list[list[bytes]] = []

    def __call__(self):
        mine: list[bytes] = []
        self.heard.append(mine)

        def judge(window: bytes) -> float:
            mine.append(window)
            return probability(window)

        return judge


def answered(ear, before: bytes, after: bytes) -> list[Heard]:
    """What the ear reports when the agent's sentence ends between the two."""
    heard: list[Heard] = []
    ear.open(heard.append)
    ear.feed(before, 0.0)
    ear.listen()
    ear.feed(after, 0.0)
    end_of_audio(ear)
    return heard


def test_an_answer_is_judged_by_a_fresh_detector_that_heard_the_last_second():
    made, on = Detectors(), windows(FRESH_ON_SECONDS)
    # Each window its own sound, so that the order is checked too.
    line = [b"\x00" + bytes([n]) * (2 * WINDOW - 1) for n in range(on + 20)]
    heard = answered(
        SegmentingEar(Engine("Ja."), made), b"".join(line), speech(10) + silence(30)
    )
    first, second = made.heard
    assert first == line
    assert second == line[-on:] + [speech(1)] * 10 + [silence(1)] * 30
    assert [h.text for h in finals(heard)] == ["Ja."]


def test_the_detector_stays_however_long_the_agent_speaks():
    """A fresh one would hear the agent's echo on the caller's line, and the
    echo carried a "Ja" said inside the read-back past its end (hard rule 3)."""
    made = Detectors()
    hear(SegmentingEar(Engine(), made), silence(windows(60.0)))
    assert len(made.heard) == 1


def test_speech_over_the_end_of_the_sentence_keeps_its_detector():
    made, engine = Detectors(), Engine()
    heard = answered(SegmentingEar(engine, made), speech(10), speech(10) + silence(30))
    assert len(made.heard) == 1
    assert len(finals(heard)) == 1
    assert len(engine.given[0][0]) == 2 * WINDOW * (20 + windows(PAD_SECONDS))


def test_a_fresh_detector_that_fails_is_a_failure_of_the_ear():
    detectors = iter([probability])
    ear = SegmentingEar(Engine(), lambda: next(detectors))
    answered(ear, silence(10), b"")
    with pytest.raises(RuntimeError, match="speech-to-text failed"):
        ear.feed(silence(1), 0.0)


# --- the mouth -------------------------------------------------------------------------


class Voice:
    """Stands in for a Piper voice: one piece of a second per sentence part."""

    def __init__(self, rate: int, parts: int = 2) -> None:
        self.rate = rate
        self.parts = parts

    def synthesize(self, text: str):
        for _ in range(self.parts):
            yield SimpleNamespace(
                audio_int16_bytes=b"\x00\x10" * self.rate, sample_rate=self.rate
            )


def test_the_mouth_speaks_at_the_rate_of_the_line():
    pieces = list(PiperMouth(Voice(22050)).speak("Guten Tag."))
    assert len(pieces) == 2
    # Two seconds of audio at 16 kHz, give or take a sample of the conversion.
    assert abs(sum(len(p) for p in pieces) / 2 - 2 * SAMPLE_RATE) <= 2


def test_a_voice_at_the_rate_of_the_line_passes_unchanged():
    pieces = list(PiperMouth(Voice(SAMPLE_RATE)).speak("Guten Tag."))
    assert b"".join(pieces) == b"\x00\x10" * SAMPLE_RATE * 2


def test_a_voice_that_fails_raises_to_the_session():
    class Broken:
        def synthesize(self, text: str):
            raise RuntimeError("voice failed")
            yield

    with pytest.raises(RuntimeError):
        list(PiperMouth(Broken()).speak("Guten Tag."))


def test_a_shorter_turn_end_answers_a_pause_the_default_waits_out():
    """L4 of #1104 (Maxi, 18.12.2026): the turn end is a setting. A pause of
    0.5 s keeps one utterance with the default 0.7 s and ends it with 0.5 s."""
    pause = windows(0.5)
    audio = speech(10) + silence(pause) + speech(10) + silence(30)
    assert len(finals(hear(SegmentingEar(Engine(), lambda: probability), audio))) == 1
    shorter = hear(SegmentingEar(Engine(), lambda: probability, turn_end=0.5), audio)
    assert [h.ended_at for h in finals(shorter)] == [at(10), at(10 + pause + 10)]


def test_the_shortest_turn_end_still_asks_the_engine_early_once():
    """0.4 s, the floor of `VOICE_TURN_END_SECONDS`, is longer than the pad:
    the engine is asked once, early, and the final carries that text."""
    engine = Engine("die 23")
    heard = hear(
        SegmentingEar(engine, lambda: probability, turn_end=0.4),
        speech(10) + silence(30),
    )
    assert len(engine.given) == 1
    assert [h.text for h in finals(heard)] == ["die 23"]


@pytest.mark.parametrize("turn_end", [0.0, 0.2, PAD_SECONDS])
def test_a_turn_end_within_the_pad_is_refused(turn_end):
    """The engine hears the pad of silence after the speech; a turn end that
    does not cover it would hand over the utterance with its last word cut."""
    with pytest.raises(ValueError, match="turn end"):
        SegmentingEar(Engine(), lambda: probability, turn_end=turn_end)
