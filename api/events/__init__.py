"""The cold path: events in the outbox and their delivery to n8n (docs/11 §events)."""

from api.events.outbox import enqueue

__all__ = ["enqueue"]
