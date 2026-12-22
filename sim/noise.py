"""Garble input on purpose (docs/11 §sim) to test the understanding ladder.

The goal is not realism but repeatability: the same seed yields the same
garbled sentence. Without that a failure of the ladder (docs/05 §2) would not
be reproducible and thus not a test case but an anecdote.
"""

import random

# Short words stay untouched: a swap does not turn "ja" into a
# misunderstood word but into nonsense no human pronounces like that.
MIN_WORD_LENGTH = 4


def swap(word: str, rng: random.Random) -> str:
    """Letter swap: the most frequent error of the speech recognition with names."""
    i = rng.randrange(len(word) - 1)
    return word[:i] + word[i + 1] + word[i] + word[i + 2 :]


def truncate(word: str, rng: random.Random) -> str:
    """Cut-off word: happens when the recognition stops too early."""
    return word[: rng.randrange(2, len(word))]


def drop(word: str, rng: random.Random) -> str:
    """Ganz verschlucktes Wort."""
    return ""


OPERATIONS = (swap, truncate, drop)


def noisy_text(text: str, level: float, rng: random.Random | None = None) -> str:
    """Garbles on average `level` of the long words (0.0 to 1.0).

    Never returns an empty string: a turn without any content would no longer be
    a garbled customer turn but none at all.
    """
    if level <= 0:
        return text
    rng = rng or random.Random()
    level = min(level, 1.0)
    words = [
        rng.choice(OPERATIONS)(word, rng)
        if len(word) >= MIN_WORD_LENGTH and rng.random() < level
        else word
        for word in text.split()
    ]
    return " ".join(word for word in words if word) or text
