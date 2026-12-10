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
| open | Projects (beta) coordinator and threads, tests T0 to T9 | | Issue #1179 |
| open | Mod pane drawn in the desktop app | | Waiting for Maxi's look |
