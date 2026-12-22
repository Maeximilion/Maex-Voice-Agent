---
description: Work off several tasks or issues as one Orchestrator round - this local session is the head, lane sessions build one pull request each, one ship lane merges, the orchestrator mod keeps the clock, until the plan is done or Maxi says stop.
argument-hint: "[plan link, issue numbers or task IDs]"
---

Run $ARGUMENTS as an Orchestrator round. This session is the head: it plans, starts lane sessions in Maxi's turn, hands out items, checks merges and reports. It builds nothing itself and runs on Opus 5.6 `high`, Remote Control off, bypass mode (Maxi, 25.11), started by Maxi in the main folder.

The Orchestrator succeeded the chain command (Maxi, 2026-12-10; removed 2026-12-11). A round is Maxi saying `/orchestrator`, or naming two or more tasks, issues or plan pull requests; it runs until every item is merged or Maxi says stop, there or away. Why a local head and not the Projects (beta) coordinator: `.claude/orchestrator/capabilities.md` (tests of #1179: a project coordinator cannot start a session on the PC, reach a local session, read GitHub, read usage or set a thread's effort). Projects stays out of the loop.

Newest rule wins; a real doubt goes to the round's decisions issue as a question. Lane sessions follow `.claude/orchestrator/orchestration.md`. `~/.claude/orchestrator/` is runtime state only: `round.txt` (this round's head and ship lane ids, plan link, decisions issue, weekly stop, reserve item, and when set the night end time `until` and the session to tell after a drain `drain_notify`), `next-lane.txt` (baton for paused lanes), `notes.txt` (log and news), decision write-ups.

## 1. The clock

The mod `orchestrator` (repo copy `.claude/orchestrator/mod`, loaded per `docs/19_CLAUDE_CODE_SETUP.md` section 5 "Orchestrator mod") runs in this session only. Maxi types `/orch on <absolute path of the main folder>` once; the head never types it for him. Every minute it reads `get_usage`, runs `py -3.14 scripts/orch/pace.py tick` and, when the result changed, wakes this session with one line:

```
ORCH-STATUS mode=<SUPER_SLOW|SLOW|NORMAL|TURBO|ULTRA> ahead=<+n> today=<week pct>/<today's cap> day_end=<HH:MM>Z release=<yes|no> reason=<why> lanes=<working>/<allowed> heavy=<yes|no> week=<pct>/<stop> agents=<per-session cap> [5h=<pct>/<HH:MM>Z] profile=ultra
ORCH-STATUS mode=<SUPER_SLOW|SLOW|NORMAL|TURBO> ahead=<+n> used=<n> reset=<HH:MM>Z release=<yes|no> reason=<why> lanes=<working>/<allowed> heavy=<yes|no> week=<pct>/<stop> agents=<per-session cap>
```

The first form is the `ultra` profile, the second the `max` profile (section 4). It comes framed as "The orchestrator plugin sent a message". Such a turn is never Maxi's turn: it starts no session. The mod wakes at most every 3 minutes. Heartbeat: in `ultra` after every 50 quiet minutes while the clock is on, holds included (a cached wake costs about 0.1 of the head's context, a cold cache write about 2); in `max` only while lanes work. In `ultra` Turbo and Ultra also wake whenever `ahead` moved 2 points since the last wake, and a pinned fast mode that ended wakes with the line plus "<mode> over: the pin is cleared and Auto runs".

The head keeps the mod's inputs true: after every brief, pause, resume, merge and stop it calls `mcp__orchestrator__report` with the working build lanes on Opus and on Sonnet, the time of the last release, the next item's route and trigger flag, and the week points reserved (6 for each released trigger item whose deep review has not ended). The answer is the new ORCH-STATUS line. `mcp__orchestrator__status` reads it without changing anything. With it go `ship_working` (default true) and `heavy_granted` (true from "go heavy" to the end of that step) for the burn log. `/orch hold`, `/orch release`, `/orch pin <mode>`, `/orch auto`, `/orch stop <n>` and `/orch profile <ultra|max|plan>` are Maxi's buttons; the pane beside the chat shows the same. Each tick also appends a row to `~/.claude/orchestrator/burn.csv` (#1194 measures the burn per lane-hour from it) and feeds the usage gate's state file (`docs/19` section 4).

The mod is dead when no ORCH-STATUS has arrived for 10 minutes while lanes work, or `mcp__orchestrator__status` reports a failed tick: compute the line yourself with `get_usage` and `py -3.14 scripts/orch/pace.py tick` (stdin as its docstring says), say so once in the chat with one push, and treat `heavy` as `no` until the mod ticks again.

## 2. The loop

1. **Lanes** (27.11, "Lane sessions"): the build sessions are the lanes. In a turn Maxi's message begins, the head starts as many build lanes as the mode allows, at most 3 (Maxi, 2026-12-10: at most 3 build threads plus the ship lane), plus the ship lane. In the `ultra` profile it also starts the extra lanes the fast mode allows (lane 4 in Turbo, lanes 4 and 5 in Ultra): when the round starts in Turbo or Ultra, when Maxi pins one of them, or at his next message while Auto runs one; they are archived when the fast mode ends (section 4). Only such a turn can start a session: the app refused `start_session` in a turn begun by a child's message, by an event and by a timer (27.11), and the mod denies the session-starting tools outside a turn of Maxi's own origin. Order in that turn: scouts for the items about to start (section 3, in the foreground: the note of a background scout opens a turn in which the app refuses `start_session`), the starts, the ship lane if none runs, the open decisions as popups (section 5); nothing waits for an answer.
2. **Release gate.** A brief goes to a free lane only while the newest ORCH-STATUS says `release=yes`, at most one release per line: report the release (`last_release` now, the real clock time from `date -u`: a time in the future holds the next releases back), read the new line, then the next. `release=no` names the reason: `lanes` (count full), `gap` (staggered start, 5 to 30 minutes by mode), `hold-budget` (today's share of the week is used), `hold-wall`, `hold-stale`, `stale-reading`, `wall`, `week-stop`, `week-reserve` (a trigger item needs more free week points). The item waits; nothing else is needed, the next line comes by itself.
3. **On every lane message or note:** check the PR with `gh pr view`, add a line to `notes.txt`, report to the mod if counts changed, then answer in one or two lines. A note is a report, not proof.
4. **On a "waiting" note, or a lane turn that ended on a wait:** run `py -3.14 scripts/codex_review.py <N>` and `gh pr checks <N>`. Both done on the same head: nudge "CI and Codex are done on <sha>, go on". Codex not started 10 minutes after a push: tell the lane to post one scoped `@codex review`.
5. **On "PR #N ready, first review clean":** verify it the same way, then send the ship lane "ship #N" and free the lane (step 6). Orchestrator-changing PRs ship first, then plan order.
6. **A lane frees** when its PR goes to the ship lane, or its item stops without a PR. Before every refill read the ORCH-STATUS line (step 2). The lane goes, in this order: (a) a planned item that changes the Orchestrator itself (this command, `.claude/orchestrator/orchestration.md`, the mod, `scripts/orch/`, its memories); (b) a heavy step a running item waits for: "go heavy" when `heavy=yes` (section 4); (c) a paused lane, else the next planned item, or the reserve item. A paused lane gets it by the baton: `item N` into `next-lane.txt` and "go on item N"; on "lane taken item N" write `none` back.
   **A new item goes into a free lane** in this order (27.11): (1) tell it to call `unbind_pr` for its PR once (none: skip), stop every background task and agent, leave the worktree clean and answer "lane free"; (2) `set_session_title` to the item; (3) `clear_session`, unless done at the merge (step 7); (4) `set_session_model` and `set_session_effort` to the item's route; (5) `SendMessage` the full brief (section 3). `clear_session` is refused for a session that is pinned, open on Maxi's screen, serving Remote Control, or holding a queued message or live work: retry after a 2 minute background `sleep`, at most five times; still refused: brief without the clear, say so once, clear at the next hand-over.
   **No shutdown unasked** (Maxi, 2026-12-11: "Why did you shutdown? I didn't say anything about shutdown. Just put a shutdown in order when I tell you to do that like i go afk / sleep work for x amount of hours or work until X o Clock."): the PC is shut down only when Maxi ordered a shutdown for that absence, and never before the time he named. Without that order, a round where no lane works and none can be filled writes its state files (section 5), posts the shift report and idles until his next message. With the order and its time reached: state files first, then `shutdown /s /f /t 60`.
7. **On "merged #N":** report to the mod, rewrite the state memory, fill a free lane (step 6). The lane that built it, if no item has taken it, is cleared now: unbind as in step 6 (1), `clear_session`, title "Lane N: free". Until the merge an idle lane keeps its conversation: the ship lane may need the builder for a P1.
8. **While lanes run:** nothing to arm: the mod's wakes and the lanes' messages carry the loop. On every wake, mod wakes included, act on the newest ORCH-STATUS line: pause, resume, release (section 4).
9. **Plan runs empty:** plan about 20 new items on the plan issue in the order of "Priorities" (section 5) and go on; they get lanes as lanes free. **Last item merged:** section 6.

## 3. Sessions and briefs

**Build lane:** one item at a time, cleared between items. Started with `start_session`, `context` "fresh", its own worktree, no Remote Control, the item's `model` and `effort` from `CLAUDE.md` "Model Routing" (Fable only on Maxi's word for that round, until its week is used up). Title: the item. It builds through `/done` until CI is green and the first independent review is clean, fixes every finding of that round itself (P0 and P1 too), sends "PR #N ready, first review clean" and stops. Its rules: `.claude/orchestrator/orchestration.md`.

**Brief,** the lane's only context, in this order (to a lane that had an item before: say that the conversation was cleared on purpose, and name a new branch from the base of point 7):

1. `Route: <model-id> <effort>` as the first line (hook `.claude/hooks/route_advice.sh`).
2. "Read `.claude/orchestrator/orchestration.md` and `~/.claude/orchestrator/round.txt` first."
3. Background, two sentences or more: the round, the plan link, what is merged, what runs in parallel in which folder.
4. The task: item with issue and finding ids; "a finding is a claim, check it against the code"; the `xhigh` triggers it touches. No brief waives, softens or skips their deep review, however small the diff.
5. Where the code lives: the scout's map, caveats kept. Scout: one Explore agent per item, `model` haiku, foreground, all in parallel, before the briefs; Graphify connector first; at most 300 words: file and line of each named function, callers, linked tests, graph `commitSha` against `HEAD`, caveats.
6. GUI work: skill `ui-ux-pro-max`; `docs/06_GUI.md` and the GUI path rule win.
7. Base: `origin/main`, or the branch of an unmerged item that touches the same files (stack, `/done` step 7c). Whoever merges second merges `origin/main` first; check `gh pr view` before naming a base.
8. The round's weekly stop and exceptions to `CLAUDE.md` in Maxi's words with date; a lane refuses a rule change relayed without them.

**Ship lane:** one fresh Sonnet `medium` session, started with the first build lanes, not counted as a build lane. Brief: `Route: claude-sonnet-5-6 medium`, round and plan link, "merge only on ship #N, one at a time", the merge gate of `CLAUDE.md` "Merging a PR into `main`", its milestones, the Sonnet usage row, no handover.

- Per "ship #N": merge `origin/main` in, get CI, Codex and evals on the new head, fix that round, merge, message "merged #N" first, nothing in between.
- Before the merge: a diff with an `xhigh` trigger names its completed `/code-review max` (deep review of `/done`) with the findings fixed or filed in the PR, else it is not taken; a review ledger line is never enough in a round. `gh pr view <N> --json closingIssuesReferences` lists only issues the PR really finishes.
- Owns the branch of every PR it ships; never ends a turn on a pending wait (`.claude/commands/ship.md` step 2). A finding it would fix in an `xhigh` path, a P2 too: back to the builder while that lane is not cleared, else the head switches the ship lane to Opus `high` and back.
- After "merged #N" one `unbind_pr` call for that PR; refused: one line in its next message, no retry.
- Idle: open Dependabot PRs go to its queue. Context over 300k: a fresh ship lane in Maxi's next turn; the old one finishes its PR.

## 4. Pacing

The ORCH-STATUS line decides; the head does not compute `ahead` itself while the mod lives. `scripts/orch/pace.py` holds the tables, thresholds at its top; a tuning PR changes numbers there only (#1194 tunes the `ultra` start values from the burn log).

**Profiles** (#1193, Maxi 2026-12-11: when the plan changes back, the Orchestrator changes back; nothing is deleted): the mod picks the profile from `get_usage`'s plan name, `ultra` for the Ultra plan (until 2027-02-10), `max` for any other; `/orch profile <name>` pins one, `/orch profile plan` hands it back. The line of the `ultra` profile ends in `profile=ultra`.

**`ultra`: a daily budget of the weekly limit.** Each Berlin weekday gets a share of the week target 95: Monday 50, Tuesday to Thursday 6.25, Friday 25, Saturday 6.25, Sunday 0 percent of it; the week runs from the weekly reset, and the evening after the Sunday reset is Monday's. `line(t)` is the cumulative target, each day's share spread evenly over that day's hours; `ahead = week percent - line(now)` in week points; negative is unused budget and carries into the next day by itself. Today's cap (`today=<used>/<cap>`) is the line at the end of today.

| Mode | On at `ahead` | Back at | Build lanes working | Gap between releases |
|---|---|---|---|---|
| Super slow | over +6 | +3 or below, to Slow | 1 | 30 min |
| Slow | over +3 | 0 or below, to Normal | 2 | 20 min |
| Normal | -5 to +3 | | 3 | 20 min |
| Turbo | under -5 | -2 or above, to Normal | 4 | 10 min |
| Ultra | under -15 | -10 or above, to Turbo | 5 | 5 min |

- **Budget hold** (`release=no reason=hold-budget`, week percent at today's cap): every working lane gets "wall: commit now" and sleeps to two minutes after `day_end`; the mod also denies the session-starting tools while it holds, and while the weekly stop is on.
- **Lanes 4 and 5** exist only for Turbo and Ultra (Claude's reading of Maxi's "extra lanes for Ultra and also Turbo"). When the mode drops below their count, each gets "fast mode over: finish your item, then free": it finishes its item (no pause mid-item), answers "lane free", and the head archives it (Maxi, 2026-12-11: "Archive them"). While Auto runs a fast mode whose extra lane is not open yet, the round goes on with the lanes it has until Maxi's next message opens it (section 2, step 1). Lanes 1 to 3 keep the "pause" rule below.
- **A pinned Turbo or Ultra ends by itself** at its back border (-2, -10): the mod clears the pin and wakes the head with "<mode> over"; the head tells the extra lanes "fast mode over" and sends one push notice. A pinned Slow or Super slow stays until Maxi sets Auto.
- **5-hour window:** only while `get_usage` lists it (`5h=` in the line), its wall below still holds.
- **Heavy step** fits while today's cap leaves 1.0 week points, plus the other lanes' burn over 45 minutes, plus 0.5; otherwise it waits for the next day.
- **Weekly stop for rounds: 97.** The schedule ends at 95; two points absorb work in flight, three stay for Maxi. No hook enforces it since 2026-12-19 (the usage gate is out, `docs/19` section 4): the head stops the round itself.

**`max`: the 5-hour window. Set aside while the plan is Ultra** (it comes back by itself with the plan name):

| Mode | On at `ahead` | Back at | Build lanes working | Gap between releases |
|---|---|---|---|---|
| Super slow | over +15 | +5 or below, to Slow | 1 | 30 min |
| Slow | over +6 | 0 or below, to Normal | 2 | 30 min |
| Normal | between | | 3 | 20 min |
| Turbo | under -20, 45 min or more to the reset, 8 week points free | -8 or above, or 30 min before the reset | 3 | 10 min |

`ahead = 5-hour percent + minutes to reset / 3 - 97`. Turbo adds no lanes; a pinned Ultra runs as Turbo. Weekly stop 90. A fresh window that `get_usage` does not list yet counts as unused from the first tick that saw it, with that assumed reset kept until a real one appears.

Both profiles: model and effort always come from the routing table; modes change count, gap and order only. In Slow and Super slow, Sonnet-routed items go first.

- **Over the count** (a mode drop, or a side session of Maxi's working): the lowest-order working lane gets "pause": it finishes its step, commits, pushes and sleeps in background chunks of 50 minutes until "resume". Resume only while ORCH-STATUS shows room, one lane per line, 5 minutes apart.
- **Wall** (`release=no reason=hold-wall`): `wall = 96 - 1.5 per working Opus lane - 0.5 per working Sonnet lane`. Every working lane gets "wall: commit now": it commits at the next tool boundary, pushes only when its branch has no open PR, and sleeps to two minutes after the reset. A granted heavy step runs on. After the reset the lanes resume staggered, one per line.
- **Heavy step** (the deep review of `/done`, `/code-review max`, a ledger batch, a workflow, three or more agents at once): the lane asks "need heavy for <step>". The head sends "go heavy" only while `heavy=yes`, one heavy step at a time; from "go heavy" to its end nothing is released and no paused lane resumes. `heavy=no`: the step is deferred, never skipped: the lane keeps its item paused and the head sends "go heavy" on the first line with `heavy=yes`, at the latest two minutes after the reset (`ultra`: after `day_end`). A workflow needs Maxi's opt-in.
- **Deep review in a round** (Maxi, 2026-12-10: "never skipped, only deferred"): every diff with an `xhigh` trigger gets `/code-review max` in `/done` before its PR opens, whether Maxi is there or away. The auto-mode skip and the review ledger line of `.claude/commands/done.md` do not apply in a round.
- **Agents** (Maxi, 2026-12-10): the weekday row of `CLAUDE.md` "Agents per weekday" is per session: each session, the head and every lane, may run up to `agents=` subagents at once; sessions themselves do not count. On top, at most 3 build lanes plus the ship lane work at once, so Maxi keeps track.
- **Week:** stop at 97 percent in `ultra`, 90 in `max`, 100 only for a round Maxi names; the value goes into `round.txt`, every brief and `/orch` (the mod's weekly stop). `release=no reason=week-stop`: lanes holding a trigger item build on through their review, the others finish their item or step and idle; the ship lane keeps shipping.
- **Pinned mode** stays until Maxi sets Auto, except a fast mode in `ultra` (above); at `ahead` +30 or -30 remind him once, large heading plus push.
- **Hold** (`/orch hold`): lanes finish the step, push, sleep 50, renewed; no release, no heavy step; the ship lane may finish a merge.

## 5. Rules

**Decisions**
- **Maxi back** (Maxi, 2026-12-11: his first message after he was away, or "resume" or "go on"): first the shift report, then the popups. It reads like a status note from a busy colleague to the boss: at most 15 lines, no prose around it, in this order: (1) one line with the round, how long it ran, usage now, and issues closed against issues opened; (2) **Merged**: one line per PR, its number and what changed in plain words; over eight, the eight that matter most and "and N more" with the plan issue link; (3) **Stuck**: each parked or failed item in one line with what unblocks it; (4) **Decisions waiting**: their count and the decisions issue link; (5) **Next**: what the round does when he says go on. The same text goes as one comment on the plan issue. Its style follows the `i-have-adhd` skill (short lines, wins visible, no tangents); the skill itself is not loaded, because it stays on for the whole session.
- Maxi there: in the first turn his message begins, ask the choices of merged and open PRs and the newest open decisions issue as closed popups, recommendation first, at most four per popup.
- **Apply earlier decisions, never re-ask** (Maxi, 2026-12-12: "Why do you ask me again after asking me that yesterday. I think we are in a loop where you always ask me the same questions ... We need progress of the project so don't come to me when we already worked on it yesterday."): before a popup or a line under "Decisions waiting", check the round's decisions issue, the earlier rounds' decisions issues, the memories and `docs/24_OPEN_REVIEW_POINTS.md`. A choice an earlier decision covers is decided by it, cited with its date, and built; only a genuinely new choice is asked. Unsure: take the reading closest to his words and list it as Claude's choice instead of asking. A choice only a real-model run can settle goes onto the measurement batch issue #1119 instead of to Maxi (Maxi, 2026-12-11: "gather them for the llm run so it tests it and clarify it so we can decide after the results"). The same rule binds the lanes (`.claude/orchestrator/orchestration.md`).
- Maxi away (as 25.11, confirmed 2026-12-10): every choice takes the best option and is listed in the PR under "Claude's choice, awaiting Maxi". A big one (money, law, security design, production data, a product behaviour he has not decided) also goes into the round's decisions issue as it happens. Away changes only the decisions: planned items start and run as if he were here.
- Never ask Maxi whether to start the next item.
- **Maxi goes away or to sleep** (Maxi, 2026-12-11, "I'm going to bed, work on until 07:00"): write the end time, if he named one, into `round.txt` as `until`, load the `pc-control` skill (his rule for any desktop action) and run only its blackout: `pwsh -NoProfile -File ~/.claude/scripts/oled_afk_guard.ps1 -Action Enable`. Both screens turn black, other sessions keep working through it, ESC twice ends it, and it ends by itself after 12 hours. The rest of that skill's AFK flow (Remote Control, monitor mode, workspace layout) is not the head's. At the end time the head drains the round (below).

**Sessions**
- No handover for context size in any round session, the head included: auto compaction carries; commit and push at every step.
- Milestone messages only: a lane's own message wakes the head at once; turn-end notes wait until all lanes idle.
- An item stopped without a PR: its lane takes the reserve item or the next planned one; the head then names a new reserve.
- Nobody calls `set_monitor`. New sessions start without Remote Control.

**Priorities** (Maxi, 2026-12-11: a round works issues off and opens as few as it can)
- At the round start and whenever the plan runs empty, the head orders the work and writes that order on the plan issue: (1) **open PRs**: a PR with no commit, review reply or comment for 24 hours and no session working on it (`list_sessions`) is adopted, by the ship lane when only shipping is left, by a build lane when findings are open; a PR with newer activity stays with its session; (2) **Security and Quality**: open code scanning alerts (critical and high first), Dependabot alerts and PRs, secret scanning alerts; (3) items Maxi answered on the decisions issue; (4) **issues**: a `priority:` label first, then the oldest; one whose work is already done is closed with the evidence instead of planned.
- A lane fixes what it finds in its item's PR. A finding it cannot fix there goes as a checklist line onto its item's issue or into `docs/24_OPEN_REVIEW_POINTS.md`; a new issue only for a choice Maxi must make or a design of its own.

**Queue and drain** (Maxi, 2026-12-11)
- **Queue:** work planned while a round runs goes into the plan issue under the heading "Queue", one line per item: issue, route, trigger flag, base and its goal in one sentence. The session that plans it builds nothing; it messages the head "queued #N" (`SendMessage` to the head id in `round.txt`), and the head answers "queued #N, position P". The head takes queue items after the planned items, in queue order, through the release gate like any item; an item that changes the Orchestrator itself goes first (section 2, step 6 (a)).
- **Drain** (Maxi says "finish these, then stop", or the end time of the night is reached): the head releases only the items it names and those already working, starts nothing else, and the ship lane merges as usual. When the last of them is merged or stopped: section 6, or, only if Maxi ordered a shutdown for this absence and its time is reached, the shutdown of section 2 step 6 (otherwise the round idles); before that one `PushNotification` and, when another session asked for the drain, one message to it (its id in `round.txt` as `drain_notify`), both with the shift report.

**Head**
- Lane sessions stay until the round ends, then the head archives them without asking; lanes 4 and 5 already when their fast mode ends (section 4); other sessions only on Maxi's word.
- Keeps the state outside its context: a `notes.txt` line at every start, merge, mode change and rule; a memory state file rewritten after every merge; after a compaction it rereads that file, `notes.txt`, this command and the Orchestrator memories before acting.
- Its own cost counts: in Slow and Super slow no helper agents, one-line answers.

## 6. The end of a round

When the last item is merged: the reviews the plan asks for (security audit, UI review) as read-only lanes, one issue each; a triage of the issues left open; Maxi's decisions in one record on the plan issue. A merged migration: the workbench migration last, backup first (`.claude/rules/migrations.md`). Archive the lanes, `/orch off` is Maxi's. Close the finished issues, report merged PRs, open decisions, usage.

Ending while Maxi is away: the open decisions go into one issue "Decisions for Maxi after Orchestrator round ..." (choice, PR, option taken, alternative, recommendation), linked on the plan issue; the next round and `/start` ask it as popups first.
