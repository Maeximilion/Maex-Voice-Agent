"""The text phone (docs/11 §sim): conversations without a phone and without a voice
platform.

`cli.py` holds a conversation in the terminal, `replay.py` plays back a
transcript from `evals/cases/`, `noise.py` garbles input on purpose. Both
entry points use `api/agent/` directly and write to the local database, so
the through-cut without a phone is testable: terminal -> agent -> domain
logic -> DB.
"""
