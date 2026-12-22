"""Contracts of the operations view (docs/06 §3). Display data, not tool contracts."""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel


class TodayReservation(BaseModel):
    """One row of the column "Heute"."""

    reservation_id: uuid.UUID
    status: Literal["confirmed"]
    reserved_for: datetime
    party_size: int
    guest_name: str
    phone: str
    note: str | None = None
