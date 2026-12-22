"""Speech-to-text with Whisper, the ear of the test phase (docs/20 §6, T-10.5).

Whisper transcribes a finished piece of audio. It reports neither that the
caller is speaking nor where an utterance ends, and the call session needs
both (`speech.Heard`). `SegmentingEar` adds them with a silence detector: it
judges the caller's audio in windows of 32 ms, reports a partial with an empty
text while there is speech, and hands the utterance to the engine once it is
followed by `TURN_END_SECONDS` of silence. The engine starts before that, once
the silence covers the pad the engine hears after the speech: the audio is
complete then, and the turn end only waits for the rest of the silence (#1104).
Engine and detector are passed in,
so the segmenting is tested without either, and another engine without an end
of utterance of its own can use it as well.

`Whisper` loads the model once per process and makes one ear per call. Its
packages (faster-whisper, which brings the detector, and numpy) are imported
where they are used: they live in the image of the voice service, not in the
API's. Audio is 16 kHz, as the media channel delivers it (docs/20 §10).
"""

import queue
import threading
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from api.core.logging import get_logger
from api.telephony.key_terms import terms_that_fit
from api.telephony.speech import Heard

logger = get_logger(__name__)

SAMPLE_RATE = 16000
# Samples the detector judges at once: 32 ms.
WINDOW = 512
_WINDOW_BYTES = WINDOW * 2
_WINDOW_SECONDS = WINDOW / SAMPLE_RATE
# Silence that ends an utterance. 500 ms cut one spoken order in ten in two,
# 700 ms one in thirty-five (docs/20 §11, run of 13.10.2026). The default of
# `VOICE_TURN_END_SECONDS`, which shortens it for a latency run (L4, #1104), and
# its floor outside dev and test (`telephony/app.py`).
TURN_END_SECONDS = 0.7
# Speech shorter than this is a click or a breath, reported as no speech: the
# engine is not asked, it would make words of it.
MIN_SPEECH_SECONDS = 0.25
# A partial at least this often while the caller speaks (the session wants one
# a second, `speech.Heard`).
PARTIAL_SECONDS = 0.5
# Audio kept before the first and after the last window of speech, so the
# engine hears the first and the last word whole.
PAD_SECONDS = 0.3
# From this speech probability a window is speech, below `SILENCE` it is
# silence, in between it continues what was before. The detector's defaults,
# with which the turn end was measured.
SPEECH = 0.5
SILENCE = 0.35
# What a fresh detector hears of the line before it judges the caller's answer
# (`SegmentingEar.listen`).
FRESH_ON_SECONDS = 1.0


class Measure(NamedTuple):
    """What the ear counted in one utterance, for measuring the floor
    `MIN_SPEECH_SECONDS` on test calls (#678): the windows of speech, the floor
    in windows, and what the engine made of it, also when it was not asked."""

    windows: int
    floor: int
    heard: str

    @property
    def below(self) -> bool:
        return self.windows < self.floor


def log_measure(measure: Measure) -> None:
    """One line per utterance for `VOICE_EAR_MEASURE`. Counts, plus the text
    the engine made of it: test calls with the team's own voices only, and
    refused outside ENV=dev and test (`voice_from_settings`)."""
    logger.info(
        "ear measure: windows=%d floor=%d below=%s heard=%r",
        *measure[:2],
        measure.below,
        measure.heard,
    )


# The engine: the audio of one utterance and the key terms, to its text.
Transcribe = Callable[[bytes, list[str]], str]
# A detector: the speech probability of the next window of one line.
Probability = Callable[[bytes], float]
# In the queue of the ear between the frames: the caller may answer from here.
_LISTEN = "listen"


def _windows(seconds: float) -> int:
    return round(seconds / _WINDOW_SECONDS)


class SegmentingEar:
    """Implements `speech.Ear` for an engine that only transcribes.

    `feed` hands the frame to a thread of the ear and returns; detector and
    engine run there, one utterance after another. An error of either is
    raised by the next `feed`, which the session takes as a failure of the
    ear. An engine that hangs is the session's to notice: it waits for the
    final no longer than `session.UTTERANCE_SECONDS` after the last partial.

    `fresh` makes a detector: one when the call begins and another for every
    answer of the caller (`listen`).
    """

    def __init__(
        self,
        transcribe: Transcribe,
        fresh: Callable[[], Probability],
        measure: Callable[[Measure], None] | None = None,
        *,
        turn_end: float = TURN_END_SECONDS,
    ):
        # The engine hears the pad of silence after the speech: a turn end
        # within it would hand over the utterance with its last word cut.
        if _windows(turn_end) <= _windows(PAD_SECONDS):
            raise ValueError(f"turn end {turn_end} s does not cover the pad")
        self._turn_end = _windows(turn_end)
        self._transcribe = transcribe
        self._measure = measure
        self._fresh = fresh
        self._probability = fresh()
        self._frames: queue.SimpleQueue[tuple[bytes, float] | str | None] = (
            queue.SimpleQueue()
        )
        self._terms: list[str] = []
        self._error: Exception | None = None
        self._sink: Callable[[Heard], None] = lambda heard: None
        self.worker: threading.Thread | None = None
        self._closed = False
        # Only the worker touches what follows. Audio short of a window, and
        # when it began.
        self._pending = b""
        self._pending_from = 0.0
        # The last windows before speech began, as the start of the next
        # utterance.
        self._before: deque[bytes] = deque(maxlen=_windows(PAD_SECONDS))
        # The end of the line so far, for a fresh detector.
        self._last: deque[bytes] = deque(maxlen=_windows(FRESH_ON_SECONDS))
        # The windows of the utterance that is being said, None outside one;
        # how many of them are speech; where its speech ends in them; when its
        # last speech ended; windows of silence since; the length at the last
        # partial.
        self._audio: list[bytes] | None = None
        self._spoken = 0
        self._end = 0
        self._ended_at = 0.0
        self._quiet = 0
        self._partial = 0
        # The key terms and the text of the engine's early request, None when
        # speech came after it.
        self._early: tuple[list[str], str] | None = None

    # -- speech.Ear -------------------------------------------------------------------

    def open(self, sink: Callable[[Heard], None]) -> None:
        self._sink = sink
        self.worker = threading.Thread(target=self._work, name="ear", daemon=True)
        self.worker.start()

    def feed(self, frame: bytes, at: float) -> None:
        if self._error is not None:
            raise RuntimeError("speech-to-text failed") from self._error
        self._frames.put((frame, at))

    def expect(self, terms: list[str]) -> None:
        # One assignment: the worker reads either the old list or the new one.
        self._terms = list(terms)

    def listen(self) -> None:
        # Behind the audio fed before it: the detector changes where the
        # agent's sentence ended on the line.
        self._frames.put(_LISTEN)

    def close(self) -> None:
        # What is still being said when the line is gone is nobody's turn, and
        # what is still queued is not worked through (Codex PR #292).
        self._closed = True
        self._frames.put(None)

    # -- the worker ---------------------------------------------------------------------

    def _work(self) -> None:
        while (item := self._frames.get()) is not None and not self._closed:
            try:
                if isinstance(item, str):
                    self._refresh()
                else:
                    self._take(*item)
            except Exception as exc:
                logger.exception("the ear failed")
                self._error = exc
                return

    def _refresh(self) -> None:
        """A fresh detector for the caller's answer.

        The longer a detector has heard a quiet line, the less of a short
        answer it takes for speech: behind a read-back about one in ten
        answers of one word instead of eight (docs/20 §12). The fresh one
        hears the last second of the line first; on an empty state it misses
        more of an answer that comes at once.

        Only here, never by the length of the quiet: a detector made fresh
        while the agent speaks hears the agent's faint echo on the caller's
        line, and the echo carried a "Ja" said inside the read-back past its
        end (hard rule 3). One that is hearing speech is awake and stays."""
        if self._audio is not None:
            return
        self._probability = self._fresh()
        for window in self._last:
            self._probability(window)

    def _take(self, frame: bytes, at: float) -> None:
        # `at` is when the end of the frame arrived. Each window is stamped
        # with when its audio began: speech in it ended then or later, so a
        # "Ja" stamped after the end of a read-back surely ended after it
        # (hard rule 3). Audio that waited for the next frame keeps its own
        # time, however late that frame comes (Codex PR #292).
        if not self._pending:
            self._pending_from = at - len(frame) / 2 / SAMPLE_RATE
        self._pending += frame
        while len(self._pending) >= _WINDOW_BYTES:
            window = self._pending[:_WINDOW_BYTES]
            self._pending = self._pending[_WINDOW_BYTES:]
            began = self._pending_from
            # What is left came with this frame: what waited was always
            # shorter than a window.
            self._pending_from = at - len(self._pending) / 2 / SAMPLE_RATE
            self._judge(window, began)

    def _judge(self, window: bytes, at: float) -> None:
        """One window, `at` being when its audio began. Durations are
        counted in audio, not in arrival times: frames can come in bursts."""
        probability = self._probability(window)
        self._last.append(window)
        if self._audio is None:
            if probability < SPEECH:
                self._before.append(window)
                return
            self._audio = [*self._before, window]
            self._before.clear()
            self._spoken = 0
            self._partial = len(self._audio)
            self._mark_speech(at)
            self._sink(Heard("", final=False, ended_at=at))
            return
        self._audio.append(window)
        if probability >= SPEECH or (probability >= SILENCE and not self._quiet):
            self._mark_speech(at)
        else:
            self._quiet += 1
        if self._quiet >= self._turn_end:
            self._finish()
        elif self._quiet == _windows(PAD_SECONDS):
            self._ask_early()
        elif not self._quiet and len(self._audio) - self._partial >= _windows(
            PARTIAL_SECONDS
        ):
            self._partial = len(self._audio)
            self._sink(Heard("", final=False, ended_at=at))

    def _mark_speech(self, at: float) -> None:
        assert self._audio is not None
        self._spoken += 1
        self._quiet = 0
        self._end = len(self._audio)
        self._ended_at = at
        self._early = None

    def _utterance(self) -> bytes:
        assert self._audio is not None
        return b"".join(self._audio[: self._end + _windows(PAD_SECONDS)])

    def _ask_early(self) -> None:
        """Asks the engine while the turn end still runs: the audio it hears
        is complete once the silence covers the pad (#1104). Its time no longer
        adds to the turn end's; speech before the turn end drops the text
        (`_mark_speech`), at the cost of one request in vain."""
        if self._spoken < _windows(MIN_SPEECH_SECONDS):
            return
        terms = self._terms
        self._early = (terms, self._transcribe(self._utterance(), terms).strip())

    def _finish(self) -> None:
        assert self._audio is not None
        audio = self._utterance()
        early, self._early = self._early, None
        self._before.extend(self._audio[self._end :])
        # Windows of speech, not the span from the first to the last: two
        # clicks with a pause between are no speech (Codex PR #292).
        floor = _windows(MIN_SPEECH_SECONDS)
        speech = self._spoken >= floor
        self._audio = None
        if not speech and not self._measure:
            self._sink(Heard("", ended_at=self._ended_at, speech=False))
            return
        # Measuring asks the engine below the floor too, to see what it would
        # have heard; the caller still gets no speech.
        terms = self._terms
        if early is not None and early[0] == terms:
            text = early[1]
        else:
            text = self._transcribe(audio, terms).strip()
        if self._measure:
            self._measure(Measure(self._spoken, floor, text))
        if not speech:
            self._sink(Heard("", ended_at=self._ended_at, speech=False))
            return
        self._sink(Heard(text, ended_at=self._ended_at))


class Whisper:
    """The engine, loaded once per process from `models` without a download;
    `ear()` makes the ear of one call. Whisper large-v3-turbo on the graphics
    card is the ear for orders (docs/20 §11, run of 13.10.2026)."""

    def __init__(
        self,
        model: str,
        models: Path,
        *,
        device: str = "cuda",
        compute_type: str = "float16",
    ):
        from faster_whisper import WhisperModel

        self._model = WhisperModel(
            model,
            device=device,
            compute_type=compute_type,
            download_root=str(models),
            local_files_only=True,
        )

    def transcribe(self, pcm: bytes, terms: list[str]) -> str:
        import numpy as np

        audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768
        segments, _ = self._model.transcribe(
            audio,
            language="de",
            condition_on_previous_text=False,
            hotwords=", ".join(self._fit(terms)) or None,
        )
        return " ".join(segment.text.strip() for segment in segments)

    def _fit(self, terms: list[str]) -> list[str]:
        # The engine keeps fewer than half its prompt for key terms and cuts a
        # longer list in the middle of a term (as in `speech_bench.load_ear`).
        tokenizer = self._model.hf_tokenizer

        def tokens(text: str) -> int:
            return len(tokenizer.encode(" " + text, add_special_tokens=False).ids)

        return terms_that_fit(tokens, terms, self._model.max_length // 2)


def silero() -> Probability:
    """The silence detector that ships with faster-whisper, on an empty state.

    It carries its state from window to window: judged one window at a time
    without it, the probabilities differ from those of the whole recording by
    up to 0.9 (checked on 14.10.2026), so the state is kept here. That reaches
    into the model's session, which `deploy/speech/` pins with the package."""
    import numpy as np
    from faster_whisper.vad import get_vad_model

    model = get_vad_model()
    h = np.zeros((1, 1, 128), dtype=np.float32)
    c = np.zeros((1, 1, 128), dtype=np.float32)
    context = np.zeros(64, dtype=np.float32)

    def probability(window: bytes) -> float:
        nonlocal h, c, context
        audio = np.frombuffer(window, dtype=np.int16).astype(np.float32) / 32768
        batch = np.concatenate([context, audio])[None, :]
        out, h, c = model.session.run(None, {"input": batch, "h": h, "c": c})
        context = audio[-64:]
        return float(out.reshape(-1)[-1])

    return probability
