"""Immediate triggers from docs/05 §4, checked before the model (docs/11 §agent).

With these signals the reaction is already settled (immediate handover to the
team): a model call would only cost tokens to arrive at the same result
(CLAUDE.md §2 rule 6). Plain keyword detection on the raw customer text, no
language understanding — unambiguous signal words, no interpretation. Finer
cases (allergy without a DB value, large order, …) only come with stage 2/3,
once orders exist at all.
"""

from typing import Literal

EscalationReason = Literal["complaint", "human_requested", "cancellation"]

# The order is the order of checking: "storniert die Reklamation" would hit both
# complaint and cancellation words, checking complaint first is the safer
# reading (docs/05 §4 names complaint before cancellation).
_TRIGGERS: tuple[tuple[EscalationReason, tuple[str, ...]], ...] = (
    (
        "complaint",
        (
            "beschwerde",
            "beschweren",
            "reklamation",
            "reklamieren",
            "ärger",
            "ärgerlich",
            "geärgert",
            "unzufrieden",
            "schlechter service",
        ),
    ),
    (
        "human_requested",
        (
            "mit einem menschen",
            "menschen sprechen",
            "jemanden sprechen",
            "mitarbeiter sprechen",
            "kollegen sprechen",
            "eine person sprechen",
        ),
    ),
    (
        "cancellation",
        (
            # "storn" instead of individual forms: covers "Storno", "stornieren",
            # "Stornierung", "storniert" in one word, they only share the
            # first five letters, no more (Codex review PR #102, P2:
            # "Storno meiner Reservierung" hit no keyword before).
            "storn",
            "rückgängig machen",
            "absagen",
            "abbestellen",
        ),
    ),
)


def check(text: str) -> EscalationReason | None:
    """First matching trigger from docs/05 §4, or `None`. Checked on every raw
    customer turn before `loop.py` calls the model at all."""
    lowered = text.lower()
    for reason, keywords in _TRIGGERS:
        if any(keyword in lowered for keyword in keywords):
            return reason
    return None
