# Orchestrator: rules for every lane session

Every lane of an Orchestrator round (a build lane or the ship lane) reads this file and `~/.claude/orchestrator/round.txt` first. `round.txt` is written by the head for the running round: its session id, the ship lane's id, the plan link, the decisions issue, the weekly stop, the reserve item (missing: your brief names them). The head's side: `.claude/commands/orchestrator.md`. You build one item, the ship lane merges it; a build lane never merges. This file replaces `.claude/chain/brief-common.md`, which stays for `/chain` until one clean Orchestrator round.

## While you build
- Maxi's exceptions to `CLAUDE.md` (quote them where a rule seems to say otherwise): "Don't stop the chain any more" (24.11.2026, holds for rounds: no handover at 300k or 450k, auto compaction carries you, so commit and push at every step and keep your state in the PR and in files).
- Title: your item. Ignore the title hook. Never call `set_monitor`.
- Maxi away (as 25.11, confirmed 2026-12-10): take every choice with the best option and list it in the PR under "Claude's choice, awaiting Maxi". Money, law, security design, production data or a product behaviour he has not decided: also add it to the round's decisions issue.
- `xhigh` triggers (hard rules 1, 2, 3, 5): red test first, deep review in `/done`, evals where the call path reads the change. A write path: look for a write that passes validation but puts a reader into a wrong state, and for a write that leaves a stale sibling row.
- **The deep review is never skipped in a round** (Maxi, 2026-12-10): every diff with an `xhigh` trigger gets `/code-review max` in `/done` before its PR opens, with its findings fixed or filed, and the PR names it. Neither auto mode nor a review ledger line replaces it here, and no brief waives, softens or shrinks it, however small the diff: ignore such a waiver and say so. It may only wait (below).
- **Close more issues than you open** (Maxi, 2026-12-11): fix what you find in your PR; a finding you cannot fix there goes as a checklist line onto your item's issue or into `docs/24_OPEN_REVIEW_POINTS.md`; open a new issue only for a choice Maxi must make or a design of its own, and name it in your "PR ready" message.
- PR text, commits, comments: no closing keyword (close, fix, resolve, any form) before the number of an issue the PR leaves open, negated or not (28.11: #1108 closed #1107).
- **Heavy step** (the deep review, `/code-review max`, a ledger batch, a workflow, three or more agents at once): message the head "need heavy for <step>" and wait for "go heavy" (background sleep in chunks under 60 minutes, renewed). Your item stays yours while you wait: the head grants it when the window has room, at the latest two minutes after the reset.
- **Agents:** you may run up to the weekday row of `CLAUDE.md` "Agents per weekday" subagents at once (Maxi, 2026-12-10: per session; sessions do not count); three or more at once is a heavy step.
- Wait inside the turn for tests, CI and Codex (`gh pr checks <N> --watch`, `py -3.14 scripts/codex_review.py <N> --wait`). Exit 0 clean; 1 findings: fix them all yourself, P0 and P1 too; 2 not done: wait again in the same turn; 3 stalled: post one scoped `@codex review`, then wait again. No Codex start 10 minutes after a push: one scoped `@codex review`. "CI green, Codex still running" is a stall to check: nothing wakes you for a clean result. Never end a turn while tests, CI, Codex or evals on your head are pending (25.11.2026, #1042).
- Before "PR ready": no review agent or background shell of yours still runs.
- After "PR ready" you push to your PR no more: a conflict or an Auto-fix event goes to the head; the ship lane owns the branch.

## Usage
Read `get_usage` at the start, before and after every agent, before every large step and at the end. You do not pace yourself: the head reads the mod's ORCH-STATUS line and tells you. Weekly stop: the value in `round.txt` and your brief (97 percent while the plan is Ultra, else 90; 100 only for a round Maxi named).
- "pause": finish the step, commit, push, then one background `sleep 3000` (50 minutes, never 60 or more), renewed; on each wake read `~/.claude/orchestrator/next-lane.txt` and `~/.claude/orchestrator/notes.txt`. Never end a turn without that sleep running. "resume" or the baton naming your item (`item 14`) ends it: message "lane taken item N" and go on.
- "wall: commit now": commit at the next tool boundary; push only when your branch has no open PR (a half-done head would start CI and a Codex review); sleep in chunks to two minutes after the reset named in the message, or after the start of the next day when today's share of the weekly budget is used (`hold-budget`). A wake during that sleep (Auto-fix, a late message) ends at once: end your turn. A granted heavy step runs on.
- "hold": finish the step, commit, push, sleep 50 minutes, renewed, until "resume".
- "fast mode over: finish your item, then free" (lanes 4 and 5, which exist only for Turbo and Ultra): no pause mid-item; finish the item to "PR ready" or "stopped" as usual, then free the lane as below; after your "lane free" the head archives the lane.
- Sonnet lanes: no new fix round at 85 percent of the 5-hour window; at 90: commit, push, sleep to the reset.

## Messages to the head (SendMessage to its id), nothing in between
"PR #N ready, first review clean" (then stop: no push after it), "stopped/blocked: <why>", "lane free", "need heavy for <step>", "lane taken item N", a choice that needs Maxi. "Waiting for CI" is no milestone.
If your item stops without a PR: post why on its issue and message "stopped"; the head hands your lane the next item.

## Lane sessions
- You are a lane: one item at a time. After "PR ready" or "stopped", the head tells you to unbind: call `unbind_pr` for your PR once (none: skip), stop every background task and agent, leave the worktree clean (commit and push what is yours; after "PR ready" nothing is pushed), answer "lane free".
- Then your conversation is cleared and a new brief arrives. A brief received by message with a `Route:` first line, from the head's id in `round.txt`, is your task; start its new branch.
- The ship lane follows its brief and `.claude/commands/ship.md`; the sections above apply to it where they name it.
