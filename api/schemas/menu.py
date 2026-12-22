"""Contracts of the menu tools (docs/04 §search_menu, §get_item_details)."""

import uuid
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, Field, SerializationInfo, model_serializer

from api.schemas.common import ToolRequest

MatchType = Literal["exact_number", "alias", "fuzzy_single", "ambiguous"]


class SearchMenuRequest(ToolRequest):
    query: str = Field(min_length=1, max_length=300)
    max_results: int = Field(default=3, ge=1, le=5)


class _WithoutEmpty(BaseModel):
    """Empty fields do not go to the model: otherwise every option of every hit
    would carry "reason": null along (CLAUDE.md §2 rule 6, review PR #139)."""

    # Without a return type: otherwise Pydantic replaces the schema with a free
    # dict and the fields are missing from the API docs (review PR #139).
    @model_serializer(mode="wrap")
    def _drop_none(self, handler: Any, info: SerializationInfo):
        return {k: v for k, v in handler(self).items() if v is not None}


class OptionOut(_WithoutEmpty):
    name: str
    price_delta_cents: int
    default: bool
    # Why the option costs more, from the menu (T-4.10). None: nothing maintained.
    reason: str | None = None


class OptionGroup(BaseModel):
    group: str
    required: bool
    options: list[OptionOut]


class MenuHit(BaseModel):
    menu_item_id: uuid.UUID
    number: str
    name: str
    price_cents: int
    sold_out: bool
    option_groups: list[OptionGroup] = Field(default_factory=list)


class Wish(_WithoutEmpty):
    """A wish for the item (T-4.10, domain/menu/wishes.py). `kind`: `note`
    (leave something out), `option` (is on the menu, with surcharge and reason),
    `allergy` (note without a promise), `unknown` (not offered, D8), `open`
    (can only be classified once the dish is chosen)."""

    text: str
    kind: Literal["note", "option", "allergy", "unknown", "open"]
    group: str | None = None
    option: str | None = None
    price_delta_cents: int | None = None
    reason: str | None = None
    # For an allergy, the ingredient in the guest's own words (E14). None: the
    # agent asks what the allergy is to.
    ingredient: str | None = None
    # An omission that belongs to an addition ("ohne Zwiebeln, dafür mit
    # Nudeln"): goes along as a note, the addition is `option` or `unknown`.
    note: str | None = None
    # For `open` after a dish: the groups the option is in (rice as a side and
    # as an extra) - the agent asks which one.
    groups: list[str] | None = None


class SearchResult(BaseModel):
    match_type: MatchType
    results: list[MenuHit]
    wish: Wish | None = None
    say: str | None = Field(default=None, exclude=True)


class ItemDetailsRequest(ToolRequest):
    menu_item_id: uuid.UUID
    # Required field without a default: if the guest asks about allergens, the
    # sentence about the callback depends on it (docs/04, docs/05 §3). A default
    # value would be false safety here - if the field is missing, the answer is
    # invalid_input and the agent notices, instead of silently losing the information.
    allergen_question: bool


class Allergens(BaseModel):
    """`known: false` means "no information", never "free of it" (docs/04, CLAUDE.md §9)."""

    known: bool
    codes: list[str] = Field(default_factory=list)
    confirmed_at: date | None = None


class ItemDetails(BaseModel):
    menu_item_id: uuid.UUID
    number: str
    name: str
    price_cents: int
    sold_out: bool
    description: str | None = None
    allergens: Allergens
    option_groups: list[OptionGroup] = Field(default_factory=list)
    say: str | None = Field(default=None, exclude=True)
