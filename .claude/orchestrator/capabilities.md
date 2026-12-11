# Orchestrator capabilities

Platform facts the Orchestrator relies on, each from a deliberate live test. A rule in `.claude/orchestrator/` follows only a result written here. A refused call is a result to write down, never something to work around.

| Date | Call | Turn type | Result |
|---|---|---|---|
| 2026-12-10 | Mod: `$.tool.call` of `mcp__ccd_session_mgmt__get_usage` (session `self`) | mod timer, probe mod | Pass: fresh 5-hour, week and Fable week windows |
| 2026-12-10 | Mod: `$.mcp.call('ccd_session_mgmt', 'list_sessions')` | mod timer, probe mod | Pass |
| 2026-12-10 | Mod: `$.process.run(['gh', '--version'])` | mod timer, probe mod | Pass |
| 2026-12-10 | Mod: `$.clock.after` then `$.prompt.submit({ text })` | between turns | Pass: arrives as "The orchestrator plugin sent a message" and starts a turn |
| 2026-12-10 | Mod `orchestrator` 0.1.0: `/orch on <path>` typed by Maxi | composer | Pass: clock on; the first tick read usage through the `$.tool.check` helper (5-hour 28 percent, week 8 percent), ran `py -3.14 scripts/orch/pace.py tick` through `$.process.run` with stdin and returned the ORCH-STATUS line |
| 2026-12-10 | Mod `orchestrator`: `/orch on` without a path | composer | Refused with the usage line, as designed |
| 2026-12-10 | Mod `orchestrator`: wake with the ORCH-STATUS line | between turns | Pass: one wake after the first tick, framed as the plugin's message |
| 2026-12-10 | Mod: `start_session` from a mod or timer turn | none | Not tested and never used: it would bypass the app's start refusal |
| 2026-12-10 | Projects (beta) settings: coordinator model and effort (Project settings > General) | Maxi's settings page, set by the PC session | Model switched from Fable 5.2 to Opus 5.5. No effort control: "Der Koordinator arbeitet mit festem Aufwand". Thread default Opus 5.5 `high` |
| 2026-12-10 | Coordinator: GitHub through the attached repository | coordinator turn | Refused: API 403, no `add_repo` tool. It cannot read issues or PRs (T0, T8) |
| 2026-12-10 | T1 coordinator `start_thread` (cloud), next thread after a thread report | coordinator turn on its own post | Pass: b and c started with no user message. Model honoured (Sonnet 5.5); effort not: c reported `low` for `medium`, a and b could not read theirs |
| 2026-12-10 | T2, T9 coordinator `start_thread` with device mode `remote_control` on Maxi's PC | coordinator turn | Refused both times: "that thread already has its own session, so a Remote Control session cannot become it, nothing was started". PC folder shown as served, app open |
| 2026-12-10 | T3 local thread to coordinator and back | | Not run: no local thread exists (T2) |
| 2026-12-10 | Local session to project: `SendToProject` | local session | Only in a turn where Maxi ran `/send-to-project` himself, with Remote Control on; refused anywhere else (tool description). No automatic local-to-coordinator path |
| 2026-12-10 | T4 decision card, then a cloud thread start | coordinator turn | Pass for "a card does not block": the thread started 4 s after the card. Answer arrival not measured yet (card open) |
| 2026-12-10 | T5 `send_later` self-wake after 15 min | scheduled | Pass: fired 14:39:20 UTC, turn 14:39:24 with no user message. Shortest delay 1 min; routines at least 60 min apart |
| 2026-12-10 | T6 "at most 2 threads at once", 3 threads of `sleep 120` | coordinator turn | Pass, enforced by the coordinator itself; nothing in the platform enforces a count |
| 2026-12-10 | T7 change another thread's model or effort | | No tool: `switch_model` and `set_effort_level` change only the coordinator |
| 2026-12-10 | Coordinator reads usage | | Not possible (no tool); the local mod is the only usage reader |
| 2026-12-10 | Project memory | coordinator turn | Held the stale rule "Keine neuen Threads mehr" (19.10), which refused the run until overridden for this run |
| open | T4 answer arrival time | | Waits for Maxi's answer on the card |
| open | Mod pane drawn in the desktop app | | Waiting for Maxi's look |

Reading (2026-12-10): a Projects coordinator can start, count and wake on cloud threads by itself, but cannot start a thread on Maxi's PC, reach a local session, read GitHub, set a thread's effort or read usage. Cloud threads load no `settings.json` hooks (docs/19), so the merge gate, `route_advice.sh` and local Docker tests do not run there. The head choice of 2026-12-10 rested on these tests and went back to Maxi: he chose the local head plus the mod the same day (`.claude/commands/orchestrator.md`); Projects stays out of the loop.
