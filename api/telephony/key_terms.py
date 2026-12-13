"""Dish names as key terms for an ear: what the service `voice` needs of the
spike T-10.3's kit, kept apart so the phone does not load the kit (repo audit
13.12.2026). Standard library only."""

import re
from typing import Any


def terms_that_fit(tokens: Any, terms: list[str], limit: int) -> list[str]:
    """The leading key terms whose list stays under an ear's limit of tokens;
    `tokens` counts them for a text. The engine cuts a prompt that is too long
    without a word, in the middle of a term; cut at a whole term, the run knows
    which dishes were heard with theirs (`speech_bench.load_ear`)."""
    kept: list[str] = []
    for term in terms:
        if tokens(", ".join([*kept, term])) >= limit:
            break
        kept.append(term)
    return kept


_PIECES = re.compile(
    r"\s*\(\s*\d+\s*(?:stück|stueck|stk\.?|st\.?)\s*\)\s*$", re.IGNORECASE
)


def spoken_name(name: str) -> str:
    """A dish name as a guest says it: without the number of pieces at its end
    ("Gyoza (6 Stück)"). Any other bracket says something about the dish
    ("Nudeln (glutenfrei)") and stays, and so does a name that is nothing but
    the pieces: an empty name would be found in every transcript (Codex PR
    #268)."""
    return _PIECES.sub("", name) or name
