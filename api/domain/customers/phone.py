"""Normalize phone numbers to E.164 (CLAUDE.md §8), German notations first."""

import re

from api.core.errors import InvalidInput

DEFAULT_COUNTRY_CODE = "49"
E164 = re.compile(r"^\+[1-9]\d{6,14}$")
TRUNK_IN_BRACKETS = re.compile(r"\(\s*0\s*\)")
SAY_INVALID_PHONE = (
    "Die Rufnummer habe ich nicht verstanden. Können Sie sie noch einmal sagen?"
)


def normalize_phone(raw: str, country_code: str = DEFAULT_COUNTRY_CODE) -> str:
    """„0721 / 555-1234" → „+497215551234". Unbrauchbare Eingabe → InvalidInput."""
    text = raw.strip()
    # "(0)" is the national trunk prefix. If a country code precedes it, it is
    # dropped; otherwise it is the leading zero of the national form. Without this
    # distinction "+49 (0)7221 5551234" becomes a number with one digit too many,
    # and the team calls into the void.
    international = text.startswith("+") or text.startswith("00")
    text = TRUNK_IN_BRACKETS.sub("" if international else "0", text)
    digits = re.sub(r"[\s\-/().]", "", text)
    if digits.startswith("00"):
        digits = "+" + digits[2:]
    elif digits.startswith("0"):
        digits = f"+{country_code}{digits[1:]}"
    elif digits and not digits.startswith("+"):
        digits = f"+{digits}"
    if not E164.match(digits):
        raise InvalidInput(f"Rufnummer ungültig: {raw!r}", say=SAY_INVALID_PHONE)
    return digits
