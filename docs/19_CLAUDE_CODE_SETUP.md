# 19 – Claude Code Setup

> The personal Claude Code setup behind this repository: three user-level hooks, the usage gate, the settings that wire them, and how to restore both on Windows and in Ubuntu (WSL). It lives outside the repository in `~/.claude`, so this file is its only backup.
> Version 1.4 · 22.12.2026

---

## 1. What this covers

| Part | Where it lives | In the repository |
|---|---|---|
| Project hook `sync_main.sh` | `.claude/hooks/`, wired in `.claude/settings.json`. At session start it fetches, fast-forwards a clean `main` where it is checked out, moves the branch `main` itself where no folder has it checked out, and puts the main folder back on `main` when the branch it was left on is finished (nothing uncommitted, remote branch gone, and its work in `origin/main`: its commits, or after a squash merge its changes, or a merged pull request with exactly its head commit, which needs `gh`; since 12.10.2026). Where another folder has `main` checked out, or `gh` had to be asked and could not answer, it warns instead of switching. It reads the branch and the folder that has `main` again right before it switches or merges, so a branch started during the GitHub call is left alone, and it warns instead of switching or fast-forwarding where that would overwrite an ignored file such as a local `.env` (audit of 15.10.2026; since 28.10.2026). A warning names the files that block the sync, or git's reason where a clean folder could not be fast-forwarded, and a clean `main` that holds commits `origin/main` lacks (unpushed, so a branch started from it would carry them; Codex PR #278, since 24.11.2026) gets a warning of its own. Called with `--json`, as `.claude/settings.json` does, it goes out as a message the user sees (`systemMessage`) and as an instruction for Claude to raise it first (`additionalContext`); plain stdout of a SessionStart hook reaches Claude only (since 14.10.2026). Codex calls it without the flag and gets plain lines. `/done` runs it again after a merge | yes, versioned and tested |
| Project permission rule `"ask": ["Read(/**/.env)"]` | `.claude/settings.json`. Claude asks before its Read tool opens a file named `.env` at any depth; `.env.example` stays open. It guards the Read tool only: tested headless on 19.10.2026, the Grep tool and `cat .env` still read the file. A `deny` rule would block Read, Grep and `cat` too, but also every edit of `.env` by Claude; Maxi keeps it for after the next gates (`docs/01_STATUS.md`, D23). Not a protection against intent: scripts and `docker compose config` read `.env` on their own | yes, versioned |
| User hooks `sync-main.sh`, `model-router.sh`, `session-title.sh` | `~/.claude/hooks/` on each machine | `sync-main.sh` yes, as `scripts/claude_user_hooks/sync-main.sh`, tested (since 24.11.2026); the other two backed up in section 4 |
| Launcher `claude-rc` (Ubuntu only) | `~/.local/bin/claude-rc` | no, backed up in section 4 |
| Usage gate `gate.py`, `install.py` | `~/.claude/usage_gate/` on each machine (since 15.10.2026) | no, backed up in section 4 |
| User settings | `~/.claude/settings.json` on each machine | no, the shared part is backed up in section 3 |
| Hook state (stamps, notes already given) | `~/.claude/hook-state/` on each machine, under the home folder so no other local user can prepare it | no, rebuilt by the hooks |
| Memory notes | `~/.claude/projects/` on Windows, linked into Ubuntu | no |

Windows and Ubuntu each have their own copy of the hooks and of the settings. A change on one side has to be repeated on the other. Nothing in this file is secret: the scripts hold no keys, and the settings block below holds none either.

Not backed up here, because it is specific to one machine: the `env` block of the Ubuntu settings (it routes Claude Code through the local proxy; its keys are named in section 3, "The `env` block") and the `autoMode` allow list. The usage gate was left out until 21.10.2026 (#323) and is backed up in section 4 now; its settings entries are written by its `install.py`, so section 3 does not list them. Also not backed up: its state files `state.json` and `override.json`, which the gate rebuilds from the status line, and its `README.md`, which the gate does not need to run (the README text is summarised in section 4); `test_gate.py` is backed up in section 4 since #1193. While the Orchestrator mod runs, `state.json` is also written by `scripts/orch/pace.py` (below). `previous_statusline.json` is not disposable (the installer writes it owner-only, mode 0600, and tightens an older copy): it holds the status line from before the gate, so keep it in a machine backup together with the gate; without it `install.py remove` drops the status line, and it is then set again by hand from section 3.

## 2. The hooks

| Script | Event | What it does |
|---|---|---|
| `sync-main.sh --always` | SessionStart | Fetches and fast-forwards local `main`. Warns when `main` could not be fast-forwarded or has diverged. Never fast-forwards over an ignored file such as a local `.env`: where the move would add a file that already sits in the folder, it leaves `main` where it is and names the files (audit of 15.10.2026, rank 1; since 24.11.2026). Wired as an async hook so no session start waits for a fetch; the price is that the session may begin before the update lands and that its warning may not be shown. In this repository the project hook `sync_main.sh` does the same sync before the session starts, so here it yields to it on startup and resume, the events the project hook is registered for: two fetches at the same moment race for the same ref locks, and one fails (19.10.2026: 18 of 20 test starts warned "git fetch failed"). On `/clear` and compaction it still syncs. |
| `sync-main.sh` | PostToolUse on shell commands | The same, but only after a command that contains `gh pr merge`; the output of a command does not count. A refused fast-forward is reported to the user and to Claude, with the files that block it (since 14.10.2026). Known limit: `gh pr merge --auto` and a merge queue merge later, and nothing runs the hook at that moment; local `main` then follows at the next session start or the next merge command. |
| `sync-main.sh --branch` | UserPromptSubmit | Tells Claude when the session's branch is behind `origin/main`, once per branch and state of `main`, and again after 30 minutes while the branch is still behind. Claude then merges `main` in. The hook never merges. Silent on `main` and on a branch whose remote is gone. Fetches at most every 10 minutes. |
| `model-router.sh` | SessionStart, PostModelSwitch, UserPromptSubmit | Pauses a prompt that looks too big for the running model. Lets every machine-delivered prompt through (routines, background reports, CI events: anything that starts with a tag, except pasted text and a quoted reply, which come from a person), because nobody is there to switch the model and resend. The same goes for every prompt inside a subagent. Silent in any repository whose `CLAUDE.md` has a "Model Routing" heading, which includes this one. |
| `route_advice.sh` (project hook, `.claude/hooks/`) | SessionStart, PostModelSwitch, UserPromptSubmit | Compares the session's model and effort with the Model Routing table in `CLAUDE.md` (keyword heuristic: migration, price, zone, hours, allergen, confirm, escalation and similar go to Opus 5.6 `high`, and only a stall (the same failure after two fix attempts) or running a security audit (Maxi, 2026-12-22) raises to `xhigh` (Maxi, 2026-11-11); hooks, `domain/`, `agent/`, `deploy` and the rest to Opus 5.6 `high`; GUI, docs, seeds, imports to Sonnet 5.6 `medium`; a prompt that names only Markdown or `docs/` paths and no implementation area stays on Sonnet whatever its topic; a pure search or log read (also asked as "can you search ...") without a changing or debugging verb to Haiku 5.5, checked first so its subject does not count; doc file names such as `docs/13_DEPLOYMENT.md` do not count as code areas; a clause led by fix, implement, refactor or debug that names no GUI, docs or other Sonnet work keeps a mixed prompt off Sonnet in either order ("Fix authentication and update the GUI labels"); what a status update, review fix or run of existing tests is about stays its subject when it ends the prompt in up to three words ("Update the project status after the migration" stays on Sonnet); no keyword but a verb that asks for work (fix, add, run, review, "work on" and the like) to the default; a line without such a verb gets no advice). It compares the exact model ID (`claude-opus-5-6`, a suffix such as `[1m]` allowed; the four IDs stand in one line at the script's top, and a test holds them equal to the table) and the effort from `CLAUDE_EFFORT` (the live level Claude Code hands to hooks), else the hook input's `effort` where an event carries it, else `CLAUDE_CODE_EFFORT_LEVEL` (the launch value); an unknown effort is only asked about when `xhigh` is wanted. Never blocks: it shows the user one line and tells Claude to open its reply with it. A session stronger than the prompt needs is pointed at a thread instead of a switch. A line `Route: <model-id> <effort>` as the prompt's first line, right after a wrapper tag, or as the first line after the desktop app's `Task:` line (the brief of a thread, `CLAUDE.md` section 6, "Threads") replaces the keywords: the hook then only checks that the thread runs on what the brief asks for, and a Route line without a valid effort is reported as such. On the first mismatch it tells the thread to do no work and answer only `ROUTE-MISMATCH want=<model> <effort> have=<model> <effort>`, so the coordinating chat can switch the thread and send the brief again; on the same mismatch after that resend it lets the thread carry on and report it; after that it is silent; the count is per requested route, so a switch that only half took also carries on. When the hook does not know the model yet (the desktop app's `SessionStart` omits it, so on every session's first prompt), it does not stop the thread: it is silent when the effort is the routed one and otherwise carries on and reports that the setting could not be checked. It never recommends Fable 5.2 (the table uses it only when Maxi asks); a Fable session whose prompt names Fable is left alone unless the prompt withdraws it ("off Fable", "not on Fable"). Transfer counts as xhigh except as a file or data transfer. It runs in a UTF-8 locale, so German umlauts match without `LANG`. A hook cannot switch a model itself. Silent when model and effort match, for `/task` and `/start` (they check the table themselves), a slash command without arguments, a prompt with a pasted handover block (a `## Handover` heading) or a task id (`T-3.5`, a `/task` mention: `/task` and the work package row decide), a question about model, effort or routing that names no change of its own, subagents, machine-delivered prompts and plain answers such as "ja" or "weiter", and it repeats the same advice only once per session. The user-level `model-router.sh` yields in this repository because `CLAUDE.md` has its own table, so this is the only router here. Since it is a project hook it also runs in threads that do not use `~/.claude` (cloud, Projects) |
| `agent_limit.sh` (project hook, `.claude/hooks/`) | SessionStart (every kind) | Reads today's row of the "Agents per weekday" table in `CLAUDE.md` (Maxi, 2026-11-02; the day in `Europe/Berlin`) and names it to the user and to Claude: agents at once, a workflow's agents included, and when workflows, ultracode, review and audit agents are worth it. The numbers live only in that table. Never blocks, and silent when the table has no row for the day. A session that runs past midnight keeps the day it started on until it resumes or compacts. On Windows, Git Bash without the zone data falls back to UTC, so the day can be one hour off around midnight |
| `graphify_ready.sh` (project hook, `.claude/hooks/`) | SessionStart (`startup`, `resume`) | Starts `graphify update .` in the background where `graphify-out/graph.json` is missing: in the session's working folder and in the project folder (Maxi, 2026-11-15; section 5 "Graphify"). One line names the folder being built; silent when every graph exists. Without `graphify` on `PATH` it names the install steps. Never blocks |
| `graphify_guard.sh` (project hook, `.claude/hooks/`) | PreToolUse on Bash, Grep, Read, Glob | Passes the call to `graphify hook-guard` while the session has notes left, and is silent after them without starting it (section 5 "Graphify"). Never blocks |
| `usage_gate/gate.py hook` | none: taken out on 19.12.2026 (Maxi), only the status line is left | Was on SessionStart and UserPromptSubmit: exit 2 with a message when this week's usage has reached today's cap (Monday to Wednesday 80 percent, Thursday to Sunday 95; on the Ultra plan the Orchestrator's day budget plus 2, at most 97, #1193), so a new prompt never reaches Claude. Details in section 4. |
| `merge_gate.sh` (project hook, `.claude/hooks/`) | PreToolUse on shell commands | Guards against a forgotten step, not against a session that tries to get around it. Any command that names `gh pr merge` passes only as `gh pr merge <number> --merge --match-head-commit <full sha>`, with `--delete-branch` after it, checked in the folder the command runs in (the hook input's `cwd`, where gh resolves the PR too); a `cd` in front is refused, it could select another repository; the check for the words ignores case, since PowerShell runs `GH` as `gh`, sees flags on either side of `pr` (`gh -R owner/repo pr merge`, `gh pr -R owner/repo merge`) and joins Bash and PowerShell line continuations first; a wrapped call, another strategy, `--auto`, a branch name, and a commit message or search that names the command are blocked with that form (write such text to a file or as `gh pr merg[e]`). A `gh api` command that names a merge endpoint (`/merge`, `/merges`, `/merge-upstream`) or a GraphQL merge mutation (`mergePullRequest`, `mergeBranch`, auto-merge, `enqueuePullRequest`) passes only as the REST merge (since 13.12.2026, #1274, Maxi's option A on #1276), for sessions where GraphQL is refused: `gh api -X PUT repos/{owner}/{repo}/pulls/<number>/merge -f sha=<full sha> -f merge_method=merge`, its words in any order, `--method` for `-X` and `-F`, `--field` or `--raw-field` for `-f`, one line of plain words without quotes, no other flag or field; GitHub answers 409 when `sha` is no longer the head, as `--match-head-commit` does for gh. Then, for a PR into `main` whose head is that sha, all read over REST (`gh api`, page by page, as `scripts/pr_checks.py` reads, so a cloud session passes too): every check passed (a check run keyed by its workflow and job name, by its app outside Actions, counts by its newest run, the one with the highest id, a legacy commit status by its newest state, and the newest run of a workflow on the head that is not completed counts as pending even before its check runs exist; a CI summary jq cannot compute blocks), the branch contains the current `main`, the status version is higher than `main`'s (read from the `> Status:` header line only, exactly three numbers, compared as numbers, so `2.7.00` is no bump over `2.7.0`; `main` and the pull ref are fetched from the repository in the PR's URL, the one gh picked, which can differ from `origin`) (not for a `chore/readme-weekly-*` branch whose changes are all `README.md`, `.github/assets/*.svg` or `png-sources.json`, read with `git diff --no-renames` so a file moved onto `README.md` lists its old path; a diff that fails blocks), and a review is clean: Codex's newest state comment names that head without open findings, or a comment by the owner or a collaborator that opens with `Merge gate: <full head sha>` and came after Codex's newest state. `onFailure: "block"` makes a timeout or a crash block too; a missing script does not (the settings line checks for it), because a session whose `CLAUDE_PROJECT_DIR` points elsewhere, for example after a move to another folder, would otherwise have every shell command blocked (seen 21.10.2026). Other commands pass after one grep for `merge` (about 0.1 s on Windows). Needs `jq`, `git` and `gh`. Tests: `api/tests/test_hooks_merge_gate.py`. Known limits: gh aliases, quoting tricks and a GraphQL query read from a file are not caught; on a `dependabot/*` branch `scripts/dependency_check.sh` still reads the PR's closing issues over GraphQL, so a cloud session cannot merge a Dependabot PR yet. |
| `session-title.sh` | UserPromptSubmit | Keeps the session title in the form gate, task or topic, branch. Where the task ID follows from the branch it sets the title itself (`hookSpecificOutput.sessionTitle`); where only the topic is known it tells Claude to rename the session. It reads the current title from the input field `session_title`, falling back to the transcript (the desktop app records generated titles there too, a terminal session was not checked). |

A merge from `main` moves the head of an open pull request, so the review of the head commit has to be requested again (`CLAUDE.md` section 6 "Reviews", in full `docs/21_REVIEW_AUTOMATION.md` "Working rules in force").

## 3. The settings block

This is the shared part of `~/.claude/settings.json`. Merge it into the existing file; do not replace the file with it.

```json
{
  "hooks": {
    "SessionStart": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "bash ~/.claude/hooks/sync-main.sh --always",
            "timeout": 30,
            "async": true
          },
          {
            "type": "command",
            "command": "bash ~/.claude/hooks/model-router.sh",
            "timeout": 10
          }
        ]
      }
    ],
    "UserPromptSubmit": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "bash ~/.claude/hooks/model-router.sh",
            "timeout": 10
          },
          {
            "type": "command",
            "command": "bash ~/.claude/hooks/session-title.sh",
            "timeout": 10
          },
          {
            "type": "command",
            "command": "bash ~/.claude/hooks/sync-main.sh --branch",
            "timeout": 20
          }
        ]
      }
    ],
    "PostModelSwitch": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "bash ~/.claude/hooks/model-router.sh",
            "timeout": 10
          }
        ]
      }
    ],
    "PostToolUse": [
      {
        "matcher": "Bash|PowerShell",
        "hooks": [
          {
            "type": "command",
            "if": "Bash(gh pr merge *)",
            "command": "bash ~/.claude/hooks/sync-main.sh",
            "timeout": 30
          },
          {
            "type": "command",
            "if": "PowerShell(gh pr merge *)",
            "command": "bash ~/.claude/hooks/sync-main.sh",
            "timeout": 30
          }
        ]
      }
    ]
  },
  "enabledPlugins": {
    "ponytail@ponytail": true
  },
  "extraKnownMarketplaces": {
    "ponytail": {
      "source": {
        "source": "github",
        "repo": "DietrichGebert/ponytail"
      }
    }
  },
  "outputStyle": "Concise"
}
```

Claude writes this file only when Maxi asks for a settings change, with a backup first and one try: until December 2026 every such edit was blocked as a change to its own configuration, on 22.12.2026 the model keys, the `if` filters above and a plugin entry went through on Windows and in Ubuntu, while an edit of a permission allow list was blocked. Where it is blocked, Claude hands over one command for the entry; the hook scripts it edits itself.

### Auto-mode rules and the Opus default (both systems)

Two more keys of `~/.claude/settings.json`, set by Maxi, kept the same on Windows and Ubuntu:

- `autoMode.allow` holds, after `"$defaults"`, one rule for `Bash(gh pr merge:*)` and one for `Bash(gh stack merge:*)` (added 2026-11-03). Each lets Claude merge without asking only when CI is complete and green, the PR is cleanly mergeable and its exact head commit has a review (the rule text still says "Codex, Jules, or Claude's own in the session"; Maxi kept it on 2026-11-14, #207, because `merge_gate.sh` and `CLAUDE.md` §6 require an independent review of that head anyway, so a self-review never merges). The stack rule names the bottom PR of a stack, whose base is `main`, and the form `gh stack merge <number> --merge --yes`; the project hook `merge_gate.sh` checks the same before either command runs (CLAUDE.md §6). Copy the two rules from the Ubuntu file word for word; the backup before the stack rule is `~/.claude/settings.json.before-stack-merge-20261103.bak`. No rule names the REST merge over `gh api` (#1274): it is meant for cloud sessions, which do not read this file, and `merge_gate.sh` checks it the same way.
- `modelSettings.claude-opus-5-6` holds `effortLevel` `high` (the default of the routing table in CLAUDE.md; Claude Code's own default is `medium`) and `autoCompactWindow` 1000000. `modelSettings.claude-sonnet-5-6` holds `autoCompactWindow` 350000 on Windows and `effortLevel` `medium` on Ubuntu. **Every new model version needs its own keys**: Claude Code matches the exact model name, so on 22.12.2026 the first Opus 5.6 sessions ran without the values stored for 5.5. `/task` asks for `xhigh` only after a stall.
- `modelSettings.claude-fable-5-2.effortLevel` is `high` (set 2026-11-12, #695): a Fable session runs at `high` (section 6, "Fable 5.2"), and Claude Code's own default for Fable 5.2 is `medium`. It replaced a key for `claude-fable-5-1`, which no session used any more; the backup from before is `~/.claude/settings.json.before-fable-52-20261112.bak`. A later Fable version needs its own key.

### The `env` block (Ubuntu only)

The Ubuntu `~/.claude/settings.json` has an `env` block with three keys (live check of 2026-11-12, #695); the Windows file has no `env` block. The values are specific to that machine, so a restore sets them by hand:

- `ANTHROPIC_BASE_URL` points Claude Code at the local Headroom proxy (section 4, "claude-rc").
- `CLAUDE_CODE_SUBAGENT_MODEL` is `sonnet`, the alias of the current Sonnet (until 22.12.2026 `claude-sonnet-5-5`): a subagent started without a model of its own runs on it, not on the model of its session. A model named on the call wins (checked 2026-11-12: subagents started with `haiku` and `fable` ran on `claude-haiku-5-5` and `claude-fable-5-2`). The order in the Claude Code documentation (sub-agents, read 2026-11-12) is: the call, the agent's frontmatter, this variable, the session's model. So the rule "every subagent gets an explicit cheaper model" in a Fable session (CLAUDE.md "Fable 5.2") guards the machine without this key, which is Windows today.
- `ENABLE_TOOL_SEARCH` is `true`: tool definitions that are not needed at once are left out of the session start and loaded on demand through the tool search (seen in the session of 2026-11-12, which listed its connector tools as deferred).

### claude.ai connectors off in the Ubuntu terminal (Ubuntu only)

Since 2026-11-07 Maxi's Ubuntu `~/.bashrc` ends with `export ENABLE_CLAUDEAI_MCP_SERVERS=false` (with a comment line above it). Claude Code in the Ubuntu terminal then does not load the seven claude.ai connectors (Gmail, Google Calendar, Google Drive, Docs, Sheets, Slides, Claude Docs); local MCP servers such as Headroom are not affected (`claude mcp list` shows only `headroom`). Claude chat and Cowork keep the connectors. For one session with them: `ENABLE_CLAUDEAI_MCP_SERVERS=true claude`. The desktop app's Code tab does not read `~/.bashrc` and is not affected (#562).

Restore on a new machine: add the export line to the end of `~/.bashrc` and open a new terminal.

### Plugin sets in the desktop app (Windows)

Maxi switches off the plugin sets `data`, `productivity`, `pdf-viewer` and `engineering` in the desktop app himself (decision 2026-11-18, #562: their skill and tool listings are context every session pays for on every call). Claude does not change them. A new machine or a reset app brings them back: switch the four off again in the app's plugin settings. The `enabledPlugins` block above holds only `ponytail`, and the Windows file also enables `ui-ux-pro-max` (section 5); the sets are app-level and are not in `settings.json`.

### Auto compaction for an overnight round (both systems)

The handover thresholds of 300k and 450k stay for normal sessions (`CLAUDE.md` "Session End"). For an Orchestrator round (`.claude/commands/orchestrator.md` section 5: no handover in any of its sessions; first set 2026-11-18 as the option "no handover limit"), auto compaction at about 550k tokens takes over. Checked against the Claude Code docs on 2026-11-18:

- The key is `modelSettings."claude-opus-5-6".autoCompactWindow` in `~/.claude/settings.json` (tokens, 100000 to 1000000, or `"auto"`): 550000 for the round, 1000000 otherwise. It wins over a top-level `autoCompactWindow` in the same file, so the top-level key alone changes nothing for Opus (corrected 22.12.2026). The environment variable `CLAUDE_CODE_AUTO_COMPACT_WINDOW=550000` does the same, as does `--settings '{"autoCompactWindow": 550000}'` for one session started from a terminal. `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE` (1 to 100, percent of the window) also lowers the point but cannot raise it; the token value is the clearer one for a 1M window.
- With the per-model value 1000000 a session compacts at 97 percent (`get_usage` `autoCompactsAtPercent`, 2026-11-18). Without any value the current 1M models compact near 400k tokens, below the 450k handover point.
- It cannot be scoped to round sessions: sessions the desktop app starts take their settings from the files, not from flags; the project local file of a worktree session is read at the main checkout's root, so it reaches every session of the repository. So it is switched by hand: set the per-model value to 550000 before the round starts and back to 1000000 when it ends; never delete it, or the model falls back to about 400k.
- Whether a running session picks up the key without a restart is not verified; a session started after the change does. The head reads `get_usage` for itself and reports `autoCompactsAtPercent` (about 55 when it applies).
- The value is changed by hand (whether Claude may write the file: above). On Ubuntu Maxi runs, on: `jq '.modelSettings["claude-opus-5-6"].autoCompactWindow = 550000' ~/.claude/settings.json > /tmp/s.json && cp ~/.claude/settings.json ~/.claude/settings.json.bak && mv /tmp/s.json ~/.claude/settings.json`; off: the same with 1000000. On Windows he changes the one number by hand.

### The project's /ship over the built-in one (both systems)

Claude Code ships a built-in `/ship` (skill `ship-local`) and `/steward`. Both watch a pull request but are told never to merge it, and the built-in `/ship` shadows `.claude/commands/ship.md`: on 2026-12-07 `/done` handed PR #1161 to `/ship` and nothing started. Maxi decided the same day to keep the project's `/ship` and switch both built-ins off. The project file `.claude/settings.json` therefore holds `"skillOverrides": {"ship-local": "off", "steward": "off"}`, which reaches every checkout and worktree with the file; a session started before the change still has the built-ins until it is restarted. Fallback if a Claude Code version ignores the key in a project file: `CLAUDE_CODE_DISABLE_SHIP=1` in the environment of the process that starts Claude Code turns off both built-ins as well.

## 4. The scripts

All of them need `bash`, `git` and `jq` on the path. Git for Windows does not ship `jq`; it is installed separately.

### sync-main.sh

Lives in the repository as `scripts/claude_user_hooks/sync-main.sh`, tested by `api/tests/test_hooks_sync_main.py` (since 24.11.2026; until then a copy stood here, and `CLAUDE.md` section 8 keeps shell longer than one command in `scripts/`). Install or update it on Windows from a checkout of `main`, console: Git Bash, the repository folder:

```bash
install -b -S .bak -m 755 scripts/claude_user_hooks/sync-main.sh ~/.claude/hooks/sync-main.sh
```

`install` keeps the copy before the update as `sync-main.sh.bak`. Installed this way on Windows and on Ubuntu with #1021 (25.11.2026); Ubuntu takes later updates from the Windows copy with the restore loop of section 5. Undo: `mv ~/.claude/hooks/sync-main.sh.bak ~/.claude/hooks/sync-main.sh`.

### model-router.sh

```bash
#!/usr/bin/env bash
# Model router: pauses a prompt that looks too big for the session's model, so
# the model can be changed in the model menu before any work starts. A hook
# cannot switch models itself. Called by Claude Code hooks:
#   SessionStart, PostModelSwitch -> remember the session's model
#   UserPromptSubmit              -> block once when a bigger model fits,
#                                    one hint per session when a smaller one would do
# The patterns are a keyword heuristic and nothing more: tune them here.
complex='\b(architektur|architect|refactor|debug|multi-file|design|security|complex)'
simple='\b(rename|typo|format|lookup|simple|explain this line)'

input=$(cat)
sid= event= model_in= to_model= agent= cwd= transcript= prompt=
# One jq for every field: each process costs about 50 ms on Windows. @sh quotes the values.
eval "$(jq -rb '@sh "sid=\(.session_id // "") event=\(.hook_event_name // "") model_in=\(.model // "") to_model=\(.to_model // "") agent=\(.agent_id // "") cwd=\(.cwd // ".") transcript=\(.transcript_path // "") prompt=\(.prompt // "")"' <<<"$input")"
[ -n "$sid" ] || exit 0
# State lives under the home folder: a shared temp folder can be prepared by another local user.
state="$HOME/.claude/hook-state/model-router"
mkdir -p "$state"

case "$event" in
  # A start without a model (after /clear) keeps what is already remembered.
  SessionStart)    [ -n "$model_in" ] && echo "$model_in" > "$state/$sid.model"; exit 0 ;;
  PostModelSwitch) echo "$to_model" > "$state/$sid.model"; exit 0 ;;
esac

# Nobody can switch the model of a subagent and resend its task: let its prompts through.
[ -z "$agent" ] || exit 0
# Machine-delivered prompts (routines, background reports, messages from other sessions,
# CI events) arrive as a tagged block: nobody is there to switch the model and resend.
# Pasted text and a quoted reply also start with "<" and come from a person.
case "$prompt" in "<pasted_content"*|"<!--"*) ;; "<"*) exit 0 ;; esac
# A repo with its own "Model Routing" table in CLAUDE.md picks the model itself; stay out of its way.
root=$(git -C "$cwd" rev-parse --show-toplevel 2>/dev/null)
grep -qs '^#\+ Model Routing' "$root/CLAUDE.md" && exit 0
if grep -qiE "$complex" <<<"$prompt"; then
  want=opus
elif grep -qiE "$simple" <<<"$prompt"; then
  want=haiku
else
  exit 0
fi

# Current model: what the session hooks recorded, else the newest model entry in the transcript.
# ponytail: stale if a switch was not reported; sending the prompt again passes anyway.
model=$(cat "$state/$sid.model" 2>/dev/null)
if [ -z "$model" ]; then
  [ -f "$transcript" ] && model=$(tac "$transcript" 2>/dev/null \
    | jq -r 'select((.type == "assistant" and (.isSidechain | not)) or .attachment.type == "model")
             | (.message.model // .attachment.identity.modelId)
             | select(type == "string" and startswith("claude-"))' 2>/dev/null | head -n 1)
fi
case "$model" in
  *haiku*) have=1 ;; *sonnet*) have=2 ;; *opus*) have=3 ;; *fable*) have=4 ;; *) have=0 ;;
esac

if [ "$want" = haiku ]; then
  [ "$have" -gt 1 ] && [ ! -e "$state/$sid.hinted" ] || exit 0
  touch "$state/$sid.hinted"
  jq -n --arg m "model-router: this looks like a small task, Haiku would be enough (session is on $model)." \
    '{systemMessage: $m}'
  exit 0
fi

[ "$have" -lt 3 ] || exit 0
hash=$(cksum <<<"$prompt")
[ "$(cat "$state/$sid.blocked" 2>/dev/null)" != "$hash" ] || exit 0

if [ "$have" -eq 0 ]; then
  jq -n '{systemMessage: "model-router: this looks like an Opus-level task and the session model is unknown, check the model menu."}'
  exit 0
fi
echo "$hash" > "$state/$sid.blocked"
# Claude Code appends the prompt to a block message itself ("Original prompt:").
jq -n --arg m "$model" '{decision: "block", reason:
  ("model-router: this looks like an Opus-level task and the session is on \($m). "
   + "Switch in the model menu, then send the prompt again. "
   + "Sending it again unchanged continues on \($m).")}'
```

### session-title.sh

```bash
#!/usr/bin/env bash
# Session title: sets the session's title where it follows from the branch, and
# tells Claude when it should change where only Claude knows the topic. Called by
# Claude Code on UserPromptSubmit.
#   repo with a "Next gate" in docs/01_STATUS.md -> "<gate> · <task ID or topic> · <branch>"
#   task ID readable from the branch (task/9-3-x, task/T-2.4-x) -> sets that exact title itself
#   anywhere else -> one reminder if the first title is still there after $after prompts
# Acts once per wanted title and is silent everywhere else.
after=5

input=$(cat)
sid= cwd= transcript= prompt= current=
# One jq for every field: each process costs about 50 ms on Windows. @sh quotes the values.
eval "$(jq -rb '@sh "sid=\(.session_id // "") cwd=\(.cwd // "") transcript=\(.transcript_path // "") prompt=\(.prompt // "" | .[:20]) current=\(.session_title // "")"' <<<"$input")"
[ -n "$sid" ] || exit 0
case "$prompt" in "<scheduled-task"*) exit 0 ;; esac

# Every title the session has had, oldest first; the app records each one in the transcript.
# A new session has no transcript file at its first prompt.
titles() { grep -s '^{"type":"custom-title"' "$transcript" | jq -r '.customTitle // empty' 2>/dev/null | uniq; }
# The input names the current custom title; the transcript is the fallback where it does not.
[ -n "$current" ] || current=$(titles | tail -n 1)

# State lives under the home folder: a shared temp folder can be prepared by another local user.
state="$HOME/.claude/hook-state/session-title"
mkdir -p "$state"
how='Rename it with the mcp__ccd_session_mgmt__set_session_title tool (session_id "self"; load it with ToolSearch if it is deferred), then carry on with the request. If that tool does not exist in this session, ignore this note.'

branch=$(git -C "$cwd" branch --show-current 2>/dev/null)
root=$(git -C "$cwd" rev-parse --show-toplevel 2>/dev/null)
gate=
[[ -f "$root/docs/01_STATUS.md" && "$(head -n 10 "$root/docs/01_STATUS.md")" =~ Next\ gate:\ \**(G[0-9]+) ]] && gate=${BASH_REMATCH[1]}
task=
[[ "$branch" =~ ^task/[Tt]?-?([0-9]+)[.-]([0-9]+)(-|$) ]] && task="T-${BASH_REMATCH[1]}.${BASH_REMATCH[2]}"
# A task branch gives the whole title, so it needs no title to start from.
[ -n "$task$current" ] || exit 0

title=
if [ -n "$branch" ] && [ -n "$gate$task" ]; then
  if [ -n "$task" ]; then
    want="${gate:+$gate · }$task · $branch"
    [ "$current" != "$want" ] || exit 0
    title=$want
  else
    case "$current" in "$gate · "*" · $branch") exit 0 ;; esac
    want="$gate · <task ID or topic> · $branch"
    msg="Session title check: the title should have the form \"$want\", but it is \"$current\". Use the task ID (T-x.y) if this session works on a task from docs/07_WORKPACKAGES.md, otherwise two to four words for the topic. If the topic is not clear yet, do it as soon as it is. $how"
  fi
  [ "$(cat "$state/$sid.asked" 2>/dev/null)" != "$want" ] || exit 0
  echo "$want" > "$state/$sid.asked"
else
  # ponytail: one reminder per session; a later change of topic relies on Claude noticing it.
  n=$(($(cat "$state/$sid.count" 2>/dev/null || echo 0) + 1))
  echo "$n" > "$state/$sid.count"
  [ "$n" -eq "$after" ] && [ "$(wc -l <<<"$(titles)")" -eq 1 ] || exit 0
  msg="Session title check: after $after prompts this session still has its first title \"$current\". If that no longer says what the session is about, give it a short, specific title. $how"
fi
jq -n --arg m "$msg" --arg t "$title" '{hookSpecificOutput: ({hookEventName: "UserPromptSubmit"}
  + if $t != "" then {sessionTitle: $t} else {additionalContext: $m} end)}'
```

### claude-rc (Ubuntu only)

Remote Control refuses to start while `ANTHROPIC_BASE_URL` points anywhere but `api.anthropic.com`, and the `env` block of the Ubuntu settings points it at Headroom (`http://127.0.0.1:8787`). A shell variable does not help: the settings file wins over it (checked 15.10.2026), and `--settings` before `remote-control` is refused. So `claude-rc` runs Claude with its own config folder `~/.claude-rc`: login, hooks, plugins, skills, memory and history are links into `~/.claude`, `settings.json` is rebuilt from the Ubuntu settings without `ANTHROPIC_BASE_URL` and without an API key (Remote Control takes only the claude.ai login) at every start, and the daemon and caches stay apart. Session transcripts and memory live under the linked `projects` folder on purpose, so history and memory carry over between both launchers; each session writes its own transcript file. The launcher refuses to run when `~/.claude-rc` is a link or resolves to `~/.claude`, because its settings rewrite would then replace the real `~/.claude/settings.json`. Sessions started through it run without Headroom, so they cost the uncompressed tokens.

Since 06.11.2026 `~/.bashrc` also exports the proxy address, so tools started from a shell use Headroom too and the `shell env` check of `headroom doctor` passes. `claude-rc` unsets the variable before Claude starts, so Remote Control is unaffected. Restore by adding these lines after the Headroom telemetry opt-outs in `~/.bashrc`:

```bash
# Headroom: tools started from this shell use the local proxy too (claude-rc unsets it)
export ANTHROPIC_BASE_URL=http://127.0.0.1:8787
```

The three warnings `headroom doctor` still shows are expected: `codex` (no Codex CLI in Ubuntu, Codex reviews run as the hosted bot), `budget` (none, Maxi 06.11.2026: the subscription login already limits usage, and a proxy budget answers 429 in the middle of a session) and `claude remote control` (Claude Code's own gate, handled by this launcher).

```bash
#!/usr/bin/env bash
# Claude Code with Remote Control, without the Headroom proxy.
# Remote Control refuses a custom ANTHROPIC_BASE_URL, and ~/.claude/settings.json sets one
# (Headroom on 127.0.0.1:8787) that a shell variable cannot override. This launcher runs
# Claude with its own config folder ~/.claude-rc: login, hooks, plugins, skills, memory and
# history are links into ~/.claude, and settings.json is rebuilt from ~/.claude/settings.json
# without ANTHROPIC_BASE_URL and API keys at every start. The daemon and caches stay
# separate, so a Headroom session and this one never share a process; session transcripts
# and memory under projects/ are shared on purpose (each session has its own file).
# Usage, inside the checkout (cd ~/Maex-Voice-Agent):
#   claude-rc           interactive session, linked to claude.ai through Remote Control
#   claude-rc server    Remote Control server: claude.ai, the app and projects start sessions here
#   further arguments go to "claude remote-control" after "server", else to claude
set -euo pipefail
# Owner only while the settings are copied (they may hold a credential in their env block);
# Claude itself runs with the caller's usual mask.
old_umask=$(umask)
umask 077
src="$HOME/.claude" dst="$HOME/.claude-rc"
# A ~/.claude-rc that is a link, or the same folder as ~/.claude, would let the settings
# rewrite below replace the real ~/.claude/settings.json.
if [ -L "$dst" ] || { [ -d "$dst" ] && [ "$(cd "$dst" && pwd -P)" = "$(cd "$src" && pwd -P)" ]; }; then
  echo "claude-rc: $dst must be its own folder, not a link to or the same as $src; nothing changed." >&2
  exit 1
fi
mkdir -p "$dst"
chmod 700 "$dst"
# A login refresh replaces the linked .credentials.json with a file of its own. Hand a newer
# login back to ~/.claude and link again, at start and when Claude exits, so the normal
# launcher never keeps a stale token.
# ponytail: while both run at once, a refresh in one reaches the other when claude-rc exits.
sync_login() {
  local c=.credentials.json
  if [ -f "$dst/$c" ] && [ ! -L "$dst/$c" ]; then
    if [ ! -e "$src/$c" ] || [ "$dst/$c" -nt "$src/$c" ]; then cp -p "$dst/$c" "$src/$c"; fi
    rm -f "$dst/$c"
    [ ! -e "$src/$c" ] || ln -sfn "$src/$c" "$dst/$c"
  fi
}
sync_login
shared=(.credentials.json hooks hook-state plugins projects skills plans agents commands
        history.jsonl CLAUDE.md keybindings.json .ponytail-active ponytail-modes ponytail-statusline.sh)
for name in "${shared[@]}"; do
  # A real file in ~/.claude-rc (Claude replaced a link) is left alone.
  if [ -e "$src/$name" ] && { [ -L "$dst/$name" ] || [ ! -e "$dst/$name" ]; }; then
    ln -sfn "$src/$name" "$dst/$name"
  fi
done
if [ -L "$dst/.claude.json" ] || [ ! -e "$dst/.claude.json" ]; then
  ln -sfn "$HOME/.claude.json" "$dst/.claude.json"
fi
# Remote Control takes only the claude.ai login, no API key. A file of its own per start,
# so two launches at once never move each other's file.
tmp=$(mktemp "$dst/settings.json.XXXXXX")
jq 'del(.apiKeyHelper, .env.ANTHROPIC_BASE_URL, .env.ANTHROPIC_API_KEY, .env.ANTHROPIC_AUTH_TOKEN,
        .env.CLAUDE_CODE_OAUTH_TOKEN, .env.CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC,
        .env.DISABLE_GROWTHBOOK, .env.CLAUDE_CODE_USE_BEDROCK, .env.CLAUDE_CODE_USE_VERTEX,
        .env.CLAUDE_CODE_USE_FOUNDRY)' "$src/settings.json" > "$tmp"
mv "$tmp" "$dst/settings.json"
umask "$old_umask"

unset ANTHROPIC_BASE_URL ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN CLAUDE_CODE_OAUTH_TOKEN \
      CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC DISABLE_GROWTHBOOK \
      CLAUDE_CODE_USE_BEDROCK CLAUDE_CODE_USE_VERTEX CLAUDE_CODE_USE_FOUNDRY
# Telemetry opt-outs stay as they are (a privacy choice), but where the organization requires
# Trusted Devices they make Remote Control unavailable: say so instead of failing silently.
if [ -n "${DISABLE_TELEMETRY-}${DO_NOT_TRACK-}" ] \
  || jq -e '.env | has("DISABLE_TELEMETRY") or has("DO_NOT_TRACK")' "$dst/settings.json" > /dev/null 2>&1; then
  echo "claude-rc: DISABLE_TELEMETRY or DO_NOT_TRACK is set; if Remote Control does not start, Trusted Devices needs telemetry." >&2
fi
export CLAUDE_CONFIG_DIR="$dst"
# Not exec: the login is handed back once Claude exits, also on Ctrl+C, a closed terminal or
# a kill of this wrapper alone. Bash runs a trap only between commands, so Claude runs in the
# background and the traps forward the signal to it; the subshell undoes the INT and QUIT
# ignore bash gives a background command, and <&0 keeps the terminal as Claude's input.
if [ "${1-}" = server ]; then
  shift
  set -- remote-control "$@"
else
  set -- --remote-control "$@"
fi
( trap - INT QUIT; exec claude "$@" ) <&0 &
child=$!
trap sync_login EXIT
for sig in HUP INT TERM; do trap "kill -$sig $child 2>/dev/null || true" "$sig"; done
# A trap ends the wait early: wait again until Claude has ended, then exit with its status.
while kill -0 "$child" 2>/dev/null; do wait "$child" || true; done
wait "$child"
```

### usage_gate (Windows: status line only)

**The block is off for good (Maxi, 19.12.2026).** Both `gate.py hook` entries are out of the Windows `settings.json`; the status line stays, because it and the Orchestrator mod write the week's percent to `state.json`. Never run `install.py` without Maxi's word: it puts the hook back. The text below describes the gate as it was, so it can be restored.

Blocks new Claude Code prompts once this week's usage reaches today's cap, so the last share of the weekly limit stays for Claude chat and Cowork. Needs only Python 3 (`python` on Windows, `python3` on Ubuntu). Caps by local weekday: Monday to Wednesday 80 percent, Thursday to Sunday 95. While `state.json` names the plan profile `ultra` (Maxi's plan is Ultra until 2027-02-10, #1193), the cap is the Orchestrator's day budget instead: the cumulative share of the week target 95 through the end of today (Monday 50, Tuesday to Thursday 6.25, Friday 25, Saturday 6.25, Sunday 0 percent of it; the evening after the Sunday reset is Monday's) plus 2 points, at most 97; days turn at Berlin midnight whatever the host's time zone (`zoneinfo`; without time zone data it falls back to host time). Set aside while the plan is Ultra: the weekday caps above, which come back by themselves when the plan name changes. No network and no model calls.

- `gate.py statusline` is the status line: Claude Code hands it `rate_limits.seven_day`, it saves `used_percentage` and `resets_at` to `state.json` next to it and prints `week 41% / cap 80%`. A status line command that existed before is kept: `install.py` wraps it and `gate.py` prints its output instead.
- `gate.py hook` runs on `UserPromptSubmit` and `SessionStart`. At or above the cap it exits 2 with a message; a session start cannot be blocked, so there it only warns.
- Override: a prompt containing the sentence held in `OVERRIDE_SENTENCE` goes through and writes `override.json`, which keeps the gate open until the weekly reset.
- Since the desktop app runs no status line (its feed stopped on 2026-11-19), the Orchestrator mod feeds the gate: every tick `scripts/orch/pace.py` writes the week percent, the weekly reset and the plan profile into `state.json` (only where `~/.claude/usage_gate/` exists). The status line keeps the `plan` it finds there.
- It never blocks on missing data, a finished week, unreadable files or any error. The status line runs only in the terminal UI; the desktop app, Remote Control and `claude -p` sessions are gated by the hook but do not refresh `state.json`, so they use the last number a terminal session saw. Usage only grows within a week, so an older number can let a prompt through late and never blocks one too early.
- `install.py` backs up `settings.json` to `settings.json.<timestamp>.bak` (created exclusively with owner-only permissions, with a `-1`, `-2` suffix when the name is taken, so runs within one second keep every backup; read back and compared with the settings before anything changes), writes the new settings to a temporary file in the same folder and swaps it in with `os.replace` (a failed write leaves `settings.json` unchanged; the write is refused with "changed meanwhile" when the file differs from the snapshot the backup was taken from, apart from a small check-then-replace gap that the code marks; `previous_statusline.json` is deleted only after the write succeeded, also when an install makes a stale one obsolete because there is no status line any more). Any argument other than none or `remove` prints a usage line and exits without touching anything, and puts the hook command first in `SessionStart` and `UserPromptSubmit`, and sets the status line likewise. Both commands name the gate by its full path in the config folder (the folder of `CLAUDE_CONFIG_DIR` when set, else `~/.claude`), quoted and with forward slashes, for example `python3 '/home/user/.claude/usage_gate/gate.py' hook` (`python` on Windows), so PowerShell without Git Bash and a moved config folder work alike. The status line command is followed by `bash -c '<the old command>'` when there was one. Running it twice changes nothing; `install.py remove` takes it out again and restores the old status line. A hook entry written by an earlier version of the installer keeps its old command form until `install.py` is run again; a status line already set by the gate also keeps its old command, so remove it with `install.py remove` and install again to get the full-path form. A stale `previous_statusline.json` is also recognised when the current status line is the gate's own without a wrapped command, so a rerun after a failed delete removes it.
- Windows has it installed since 15.10.2026. The Ubuntu copy of the folder exists, but Ubuntu does not run the gate: its settings carry no gate entry, and the Ubuntu restore below leaves the entries out of the copied hooks.
- Checked 21.10.2026 (`install.py` as fixed that day: unique backups, atomic write, `CLAUDE_CONFIG_DIR`): the files below are the live copies on Windows and the Ubuntu folder is byte-identical for `gate.py`. They hold no key, token or personal path; the only user-specific text is the German override sentence, which is not secret. `gate.py` and `test_gate.py` below are the versions of #1193 (Ultra cap); they are installed into `~/.claude/usage_gate/` only after that PR is merged, with `python test_gate.py` green first, because a broken gate blocks every prompt.

`~/.claude/usage_gate/gate.py`:

```python
"""Usage gate for Claude Code: blocks new prompts once this week's usage cap is reached.

  gate.py statusline [command ...]  status line: save rate_limits.seven_day to state.json,
                                    then print the wrapped command's output (stdin passed on)
                                    or a short usage line when no command is given
  gate.py hook                      UserPromptSubmit / SessionStart hook: exit 2 with a
                                    message when this week's usage >= today's cap

Caps by local weekday: Mon-Wed 80, Thu-Sun 95. While state.json names the plan profile
"ultra" (the Orchestrator mod writes it, #1193), the cap is instead the weekly schedule
up to the end of today plus 2 points, at most 97: the share of the week target 95 for
each day from the one after the reset through today (Mon 50, Tue-Thu 6.25, Fri 25,
Sat 6.25, Sun 0 percent of it). The override sentence in a prompt lets it through and
keeps the gate open until the weekly reset. Missing or stale data and any error never
block. No network, no model calls.
"""

import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta

try:
    from zoneinfo import ZoneInfo

    BERLIN = ZoneInfo("Europe/Berlin")
except Exception:  # shortcut: no time zone data (Windows without tzdata), so host time; install tzdata if it shows
    BERLIN = None

DIR = os.environ.get("USAGE_GATE_DIR") or os.path.dirname(os.path.abspath(__file__))
OVERRIDE_SENTENCE = "Fahre fort, egal ob das Limit erreicht ist oder nicht."
CAPS = [80, 80, 80, 95, 95, 95, 95]  # Monday first, local time (any plan but Ultra)
WEEK = 7 * 86400
# Ultra (#1193): the Orchestrator's day budget, kept in step with scripts/orch/pace.py.
WEEK_TARGET = 95.0
DAY_SHARES = [50.0, 6.25, 6.25, 6.25, 25.0, 6.25, 0.0]  # percent of WEEK_TARGET, Monday first
ULTRA_MARGIN = 2.0
ULTRA_MAX = 97.0


def path(name):
    return os.path.join(DIR, name)


def load(name):
    try:
        with open(path(name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def save(name, data):
    tmp = f"{path(name)}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path(name))


def ultra_cap(resets, now):
    """The schedule through the end of today plus the margin; the evening after the reset is the next day's."""
    # Berlin days, as scripts/orch/pace.py counts them, whatever the host's time zone.
    start = datetime.fromtimestamp(resets - WEEK, BERLIN)
    day = start.date() + timedelta(days=0 if start.time() == datetime.min.time() else 1)
    today = max(datetime.fromtimestamp(now, BERLIN).date(), day)
    total = 0.0
    while day <= today:
        total += DAY_SHARES[day.weekday()]
        day += timedelta(days=1)
    return round(min(ULTRA_MAX, WEEK_TARGET * total / 100 + ULTRA_MARGIN), 1)


def cap_for(now, state=None):
    if isinstance(state, dict) and state.get("plan") == "ultra":
        try:
            return ultra_cap(float(state["resets_at"]), now)
        except (KeyError, TypeError, ValueError):
            pass
    return CAPS[datetime.fromtimestamp(now).weekday()]


def week(state, now):
    """(used, resets_at) while the saved window is still current, else None."""
    try:
        used, resets = float(state["used_percentage"]), float(state["resets_at"])
    except (KeyError, TypeError, ValueError):
        return None
    # Usage only grows inside a window, so an older number is a lower bound and still
    # valid; once resets_at passes it belongs to last week.
    return (used, resets) if now < resets else None


def override_active(override, now):
    try:
        return now < float(override["until"])
    except (KeyError, TypeError, ValueError):
        return False


def check(state, override, now):
    """Block message, or None to let the prompt through."""
    current = week(state, now)
    if not current or override_active(override, now):
        return None
    used, resets = current
    cap = cap_for(now, state)
    if used < cap:
        return None
    reset = datetime.fromtimestamp(resets).strftime("%a %d.%m. %H:%M")
    return (
        f"Usage gate: weekly usage {used:.0f}% >= today's cap {cap:g}%. Prompt blocked; "
        f"resets {reset}. To go on anyway, send: {OVERRIDE_SENTENCE}"
    )


def is_override(prompt):
    norm = " ".join(prompt.split()).casefold()
    return OVERRIDE_SENTENCE.rstrip(".").casefold() in norm


def override_until(state, now):
    try:
        until = float(state["resets_at"])
    except (KeyError, TypeError, ValueError):
        return now + WEEK
    while until <= now:  # saved window already over: roll on to the next reset
        until += WEEK
    return until


def hook(data, now):
    event = data.get("hook_event_name")
    state = load("state.json")
    if event == "UserPromptSubmit" and is_override(data.get("prompt") or ""):
        save("override.json", {"until": override_until(state, now), "set_at": now})
        return 0
    msg = check(state, load("override.json"), now)
    if not msg:
        return 0
    if event == "SessionStart":
        msg += " A session start cannot be blocked; its prompts will be."
    print(msg, file=sys.stderr)
    return 2


def statusline(raw, wrapped, now):
    try:
        w = json.loads(raw)["rate_limits"]["seven_day"]
        new = {
            "used_percentage": float(w["used_percentage"]),
            "resets_at": float(w["resets_at"]),
            "updated_at": now,
        }
        old = load("state.json")
        if isinstance(old, dict) and "plan" in old:
            new["plan"] = old["plan"]  # the status line knows no plan: keep the mod's
        save("state.json", new)
    except Exception:
        pass  # no rate_limits yet (first response, API key, non-Pro/Max): keep old state
    if wrapped:
        # PATH lookup, so "bash" on Windows is Git Bash and not System32's WSL launcher
        wrapped = [shutil.which(wrapped[0]) or wrapped[0], *wrapped[1:]]
        out = subprocess.run(wrapped, input=raw, capture_output=True, text=True, timeout=10)
        sys.stdout.write(out.stdout)
        return
    state = load("state.json")
    current = week(state, now)
    if current:
        flag = " override" if override_active(load("override.json"), now) else ""
        print(f"week {current[0]:.0f}% / cap {cap_for(now, state):g}%{flag}")


def main():
    now = time.time()
    raw = sys.stdin.buffer.read().decode("utf-8", "replace")
    if sys.argv[1:2] == ["statusline"]:
        statusline(raw, sys.argv[2:], now)
        return 0
    return hook(json.loads(raw), now)


if __name__ == "__main__":
    try:
        code = main()
    except Exception:
        code = 0  # any error lets the prompt through
    sys.exit(code)
```

`~/.claude/usage_gate/test_gate.py` (run it with `python test_gate.py` in that folder before every install of a changed `gate.py`):

```python
"""Tests for gate.py. Run: python test_gate.py"""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import gate  # noqa: E402

GATE = os.path.join(HERE, "gate.py")
# Local noon, Monday 12.10.2026 .. Sunday 18.10.2026
DAYS = {d: datetime(2026, 10, 12 + i, 12).timestamp() for i, d in enumerate("Mon Tue Wed Thu Fri Sat Sun".split())}
RESET = datetime(2026, 10, 18, 22).timestamp()  # Sunday evening
CAP = {"Mon": 80, "Tue": 80, "Wed": 80, "Thu": 95, "Fri": 95, "Sat": 95, "Sun": 95}


def state(used, resets=RESET):
    return {"used_percentage": used, "resets_at": resets, "updated_at": 0}


class Check(unittest.TestCase):
    def test_below_cap_passes(self):
        for day, now in DAYS.items():
            self.assertIsNone(gate.check(state(CAP[day] - 0.5), None, now), day)

    def test_at_cap_blocks_per_weekday(self):
        for day, now in DAYS.items():
            msg = gate.check(state(CAP[day]), None, now)
            self.assertIn(f"cap {CAP[day]}%", msg, day)

    def test_thursday_allows_what_wednesday_blocks(self):
        self.assertIsNotNone(gate.check(state(85), None, DAYS["Wed"]))
        self.assertIsNone(gate.check(state(85), None, DAYS["Thu"]))

    def test_override_lets_through(self):
        self.assertIsNone(gate.check(state(99), {"until": RESET}, DAYS["Fri"]))

    def test_override_expired_after_reset(self):
        after = RESET + 3600
        # new window already saved at 99%: the old override no longer helps
        self.assertIsNotNone(gate.check(state(99, RESET + gate.WEEK), {"until": RESET}, after))

    def test_missing_or_stale_state_passes(self):
        now = DAYS["Mon"]
        self.assertIsNone(gate.check(None, None, now))
        self.assertIsNone(gate.check({"used_percentage": "x"}, None, now))
        self.assertIsNone(gate.check(state(100, resets=now - 1), None, now))

    def test_override_sentence_matching(self):
        self.assertTrue(gate.is_override("ok.\nFahre fort,  egal ob das Limit erreicht ist oder nicht"))
        self.assertFalse(gate.is_override("Fahre fort"))

    def test_override_until(self):
        self.assertEqual(gate.override_until(state(90), DAYS["Fri"]), RESET)
        self.assertEqual(gate.override_until(state(90), RESET + 10), RESET + gate.WEEK)
        self.assertEqual(gate.override_until(None, 1000.0), 1000.0 + gate.WEEK)


class Script(unittest.TestCase):
    """End to end through the script, as Claude Code calls it."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.env = dict(os.environ, USAGE_GATE_DIR=self.dir)

    def run_gate(self, payload, *args):
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        return subprocess.run(
            [sys.executable, GATE, *args], input=raw.encode(), capture_output=True, env=self.env
        )

    def write_state(self, used):
        with open(os.path.join(self.dir, "state.json"), "w") as f:
            json.dump(state(used, time.time() + 86400), f)

    def prompt(self, text):
        return self.run_gate({"hook_event_name": "UserPromptSubmit", "prompt": text}, "hook")

    def test_blocks_then_override_opens(self):
        self.write_state(100)
        r = self.prompt("hello")
        self.assertEqual(r.returncode, 2)
        self.assertIn(b"Usage gate", r.stderr)
        self.assertEqual(self.prompt(gate.OVERRIDE_SENTENCE).returncode, 0)
        self.assertEqual(self.prompt("next").returncode, 0)

    def test_session_start_warns(self):
        self.write_state(100)
        r = self.run_gate({"hook_event_name": "SessionStart", "source": "startup"}, "hook")
        self.assertEqual(r.returncode, 2)
        self.assertIn(b"cannot be blocked", r.stderr)

    def test_missing_state_and_bad_input_pass(self):
        self.assertEqual(self.prompt("hello").returncode, 0)
        self.assertEqual(self.run_gate("not json", "hook").returncode, 0)
        self.assertEqual(self.run_gate("", "hook").returncode, 0)

    def test_statusline_saves_state_and_keeps_it_without_rate_limits(self):
        resets = time.time() + 86400
        data = {"rate_limits": {"seven_day": {"used_percentage": 41.2, "resets_at": resets}}}
        r = self.run_gate(data, "statusline")
        self.assertIn(b"week 41%", r.stdout)
        self.run_gate({"model": {"id": "x"}}, "statusline")
        with open(os.path.join(self.dir, "state.json")) as f:
            saved = json.load(f)
        self.assertEqual((saved["used_percentage"], saved["resets_at"]), (41.2, resets))

    def test_statusline_wraps_command(self):
        cmd = [sys.executable, "-c", "import sys; print('wrapped:' + sys.stdin.read())"]
        r = self.run_gate('{"a": 1}', "statusline", *cmd)
        self.assertEqual(r.stdout.decode().strip(), 'wrapped:{"a": 1}')



# Ultra (#1193): a week that reset on Sunday 06.12.2026 21:00 Berlin and resets 13.12. 21:00.
# Times in UTC, so the tests hold on a host in any time zone.
UTC = timezone.utc
U_RESET = datetime(2026, 12, 13, 20, tzinfo=UTC).timestamp()
U_DAY = {
    d: datetime(2026, 12, 7 + i, 11, tzinfo=UTC).timestamp()
    for i, d in enumerate("Mon Tue Wed Thu Fri Sat Sun".split())
}
U_CAP = {"Mon": 49.5, "Tue": 55.4, "Wed": 61.4, "Thu": 67.3, "Fri": 91.1, "Sat": 97.0, "Sun": 97.0}


def ultra(used, resets=U_RESET):
    return {"used_percentage": used, "resets_at": resets, "updated_at": 0, "plan": "ultra"}


class Ultra(unittest.TestCase):
    def test_cap_is_the_schedule_through_today_plus_two_at_most_97(self):
        for day, now in U_DAY.items():
            self.assertEqual(gate.cap_for(now, ultra(0)), U_CAP[day], day)

    def test_the_evening_after_the_reset_belongs_to_monday(self):
        sunday_evening = datetime(2026, 12, 6, 21, tzinfo=UTC).timestamp()
        self.assertEqual(gate.cap_for(sunday_evening, ultra(0)), U_CAP["Mon"])

    def test_days_turn_at_berlin_midnight_not_the_hosts(self):
        # Codex P1 on #1199: 23:30 UTC on Monday is 00:30 Tuesday in Berlin.
        late_monday_utc = datetime(2026, 12, 7, 23, 30, tzinfo=UTC).timestamp()
        self.assertEqual(gate.cap_for(late_monday_utc, ultra(0)), U_CAP["Tue"])
        self.assertIsNone(gate.check(ultra(50), None, late_monday_utc))

    def test_blocks_above_the_cap_and_passes_the_override(self):
        self.assertIsNone(gate.check(ultra(91.0), None, U_DAY["Fri"]))
        msg = gate.check(ultra(91.1), None, U_DAY["Fri"])
        self.assertIn("cap 91.1%", msg)
        self.assertIn(gate.OVERRIDE_SENTENCE, msg)
        self.assertIsNone(gate.check(ultra(99), {"until": U_RESET}, U_DAY["Fri"]))

    def test_a_tuesday_blocks_what_the_max_caps_would_pass(self):
        self.assertIsNotNone(gate.check(ultra(60), None, U_DAY["Tue"]))
        self.assertIsNone(gate.check(dict(ultra(60), plan="max"), None, U_DAY["Tue"]))

    def test_without_a_plan_the_weekday_caps_hold(self):
        self.assertEqual(gate.cap_for(U_DAY["Mon"], state(0)), 80)
        self.assertEqual(gate.cap_for(U_DAY["Mon"], {"plan": "ultra"}), 80)

    def test_statusline_keeps_the_plan_the_mod_wrote(self):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "state.json"), "w") as f:
            json.dump(ultra(10), f)
        data = {"rate_limits": {"seven_day": {"used_percentage": 12, "resets_at": U_RESET}}}
        subprocess.run(
            [sys.executable, GATE, "statusline"],
            input=json.dumps(data).encode(),
            capture_output=True,
            env={**os.environ, "USAGE_GATE_DIR": d},
            check=True,
        )
        with open(os.path.join(d, "state.json")) as f:
            saved = json.load(f)
        self.assertEqual((saved["used_percentage"], saved["plan"]), (12, "ultra"))

if __name__ == "__main__":
    unittest.main(verbosity=2)
```

`~/.claude/usage_gate/install.py`:

```python
"""Install or remove the usage gate in ~/.claude/settings.json.

  python install.py            install (Windows; on Ubuntu: python3 install.py)
  python install.py remove     remove again

Adds gate.py to SessionStart and UserPromptSubmit and makes it the status line. An
existing status line command is kept: gate.py runs it and prints its output. Everything
else in settings.json stays. A backup is written next to settings.json first.
"""

import json
import os
import shlex
import sys
import tempfile
import time

CLAUDE = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
SETTINGS = os.path.join(CLAUDE, "settings.json")
PREVIOUS = os.path.join(CLAUDE, "usage_gate", "previous_statusline.json")
PY = "python" if os.name == "nt" else "python3"
# The full path, quoted, with forward slashes: also a config folder moved by
# CLAUDE_CONFIG_DIR, and a Windows without Git Bash, where PowerShell runs the
# command and hands "~" to Python as it is.
GATE = f"{PY} " + shlex.quote(CLAUDE.replace("\\", "/") + "/usage_gate/gate.py")
EVENTS = ("SessionStart", "UserPromptSubmit")


def ours(hook):
    return "usage_gate/gate.py" in (hook or {}).get("command", "")


def strip(settings):
    """Remove every usage gate hook, drop groups that end up empty."""
    hooks = settings.get("hooks", {})
    for event in EVENTS:
        groups = []
        for group in hooks.get(event, []):
            group["hooks"] = [h for h in group.get("hooks", []) if not ours(h)]
            if group["hooks"]:
                groups.append(group)
        if groups:
            hooks[event] = groups
        else:
            hooks.pop(event, None)


def install(settings):
    strip(settings)
    hooks = settings.setdefault("hooks", {})
    for event in EVENTS:
        entry = {"type": "command", "command": f"{GATE} hook", "timeout": 10}
        hooks.setdefault(event, []).insert(0, {"hooks": [entry]})
    old = settings.get("statusLine")
    line = dict(old or {"type": "command"})
    line["command"] = f"{GATE} statusline"
    if old and not ours(old):
        # Owner only: the old status line command may carry a credential.
        fd = os.open(PREVIOUS, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.chmod(PREVIOUS, 0o600)  # a file left from before keeps its mode
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(old, f, indent=2)
        line["command"] += " bash -c " + shlex.quote(old["command"])
    elif ours(old):
        line["command"] = old["command"]  # reinstall keeps the wrapped command
    settings["statusLine"] = line
    # No status line before the gate (none now, or the gate's own without a wrapped
    # command): a restoration file left from an earlier install is stale; main deletes
    # it after the write, and a rerun after a failed delete finds it again.
    unwrapped = not old or (ours(old) and " bash -c " not in old["command"])
    return unwrapped and os.path.exists(PREVIOUS)


def remove(settings):
    """Returns True when PREVIOUS was used; main deletes it only after the write,
    so a failed write leaves it for the next try."""
    strip(settings)
    if ours(settings.get("statusLine")):
        if os.path.exists(PREVIOUS):
            with open(PREVIOUS, encoding="utf-8") as f:
                settings["statusLine"] = json.load(f)
            return True
        settings.pop("statusLine")
    return False


def backup(data):
    """Copy the settings.json that was read to a name no earlier run has taken (an
    install and a remove in the same second each keep their own), readable by the
    owner only, as it may hold a credential, and read back before it counts."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for n in range(100):
        path = f"{SETTINGS}.{stamp}{f'-{n}' if n else ''}.bak"
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(fd, "wb") as dst:
            dst.write(data)
        with open(path, "rb") as f:
            if f.read() != data:
                sys.exit(f"backup {path} does not match {SETTINGS}; nothing changed")
        return path
    sys.exit(f"no free backup name for {SETTINGS}")


def write(settings, data):
    """Write next to settings.json and swap it in: a failed write leaves the old file.
    A settings.json changed since it was read is left alone, not overwritten."""
    # ponytail: check, then replace; a write in the gap still wins. A lock if two
    # writers ever race here.
    with open(SETTINGS, "rb") as f:
        if f.read() != data:
            sys.exit(f"{SETTINGS} changed meanwhile; nothing changed, run again")
    fd, tmp = tempfile.mkstemp(dir=CLAUDE, prefix="settings.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, SETTINGS)
    except BaseException:
        os.remove(tmp)
        raise


def main():
    args = sys.argv[1:]
    if args not in ([], ["remove"]):
        sys.exit(__doc__)
    with open(SETTINGS, "rb") as f:
        data = f.read()
    settings = json.loads(data)
    saved = backup(data)
    drop_previous = (remove if args else install)(settings)
    write(settings, data)
    if drop_previous:
        os.remove(PREVIOUS)
    print(f"done; backup at {saved}")


if __name__ == "__main__":
    main()
```

## 5. Restore

### Windows

1. Install `sync-main.sh` with the command in section 4, then save the other two scripts from section 4 into `~/.claude/hooks/` under their names.
2. Merge the block from section 3 into `~/.claude/settings.json` in an editor.
2a. Usage gate, off since 19.12.2026, only on Maxi's word: save `gate.py` and `install.py` from section 4 into `~/.claude/usage_gate/`, then run `python ~/.claude/usage_gate/install.py` in Git Bash, any folder (in PowerShell write `python "$HOME\.claude\usage_gate\install.py"`, because PowerShell 5.1 passes `~` to a program literally). It writes the hook and status line entries itself and prints the path of the backup it made. Check with the command below: the output then also shows the gate's `gate.py hook` command (full path) as the first command of `SessionStart` and `UserPromptSubmit`, and `jq -c .statusLine ~/.claude/settings.json` shows the gate command. Remove it again with `python ~/.claude/usage_gate/install.py remove` in Git Bash, or `python "$HOME\.claude\usage_gate\install.py" remove` in PowerShell.
3. Check the result. Console: Git Bash, any folder.

```bash
for f in sync-main.sh model-router.sh session-title.sh; do bash -n ~/.claude/hooks/$f || echo "broken: $f"; done; jq -c '.hooks | map_values(map(.hooks | map(.command)))' ~/.claude/settings.json
```

The check passed when it prints the four hook groups and no `broken:` line. A settings file with broken JSON switches off everything in it without a message, so this check is not optional.

### Ubuntu

Ubuntu takes the scripts and the shared settings keys of section 3 from the Windows copy and keeps everything else in its own file, the `env` block included. Console: Ubuntu terminal, any folder. The first line finds the Windows user folder by itself. The commands must not be prefixed with `wsl`; that program only exists on the Windows side.

```bash
WIN_CLAUDE="$(wslpath "$(cmd.exe /c 'echo %USERPROFILE%' 2>/dev/null | tr -d '\r')")/.claude"
mkdir -p ~/.claude/hooks
[ -f ~/.claude/settings.json ] || (umask 077; echo '{}' > ~/.claude/settings.json)
for f in sync-main.sh model-router.sh session-title.sh; do t="$(mktemp ~/.claude/hooks/$f.new.XXXXXX)" && tr -d '\r' < "$WIN_CLAUDE/hooks/$f" > "$t" && bash -n "$t" && chmod 755 "$t" && { [ ! -f ~/.claude/hooks/$f ] || [ -f ~/.claude/hooks/$f.bak ] || cp -p ~/.claude/hooks/$f ~/.claude/hooks/$f.bak; } && mv "$t" ~/.claude/hooks/$f || { rm -f "$t"; echo "broken, kept the old copy: $f"; }; done
tmp=; bak="$(mktemp ~/.claude/settings.json.bak.XXXXXX)" \
  && jq '{hooks, enabledPlugins, extraKnownMarketplaces, outputStyle} | with_entries(select(.value != null))' ~/.claude/settings.json > "$bak" \
  && jq -e . "$bak" > /dev/null \
  && tmp="$(mktemp ~/.claude/settings.json.new.XXXXXX)" \
  && jq --slurpfile win "$WIN_CLAUDE/settings.json" '. + ($win[0] | .hooks |= (if . then map_values(map(.hooks |= map(select(.command // "" | contains("usage_gate") | not))) | map(select(.hooks != []))) | with_entries(select(.value != [])) else . end) | {hooks, enabledPlugins, extraKnownMarketplaces, outputStyle} | with_entries(select(.value != null)))' ~/.claude/settings.json > "$tmp" \
  && jq -e . "$tmp" > /dev/null \
  && chmod --reference="$HOME/.claude/settings.json" "$tmp" \
  && mv "$tmp" ~/.claude/settings.json \
  || { rm -f "$bak" "$tmp"; echo "restore stopped, the settings are unchanged"; }
jq -c '{env: has("env"), plugins: ((.enabledPlugins // {}) | keys), hooks: ((.hooks // {}) | keys)}' ~/.claude/settings.json
```

The last line has to show the plugin, the four hook groups and no `broken` line before it, and `"env":true` on a machine that had an `env` block before. Each script is copied to a new file, checked for syntax and only then moved over the old one, so a damaged Windows copy never replaces a working hook; the script as it was before the first run stays as `<name>.bak`, and a later run keeps that copy instead of overwriting it. Before it rewrites the settings, every run saves the previous values of the four shared keys to a new, uniquely named `settings.json.bak.*` file and reads it back. The backup leaves out everything else, the `env` block included, so nothing sensitive is copied, and it never overwrites an older backup; the oldest holds the state before the first run. The new settings are written to an owner-only file next to the old one, read back, given the permissions of the old file and then moved over it in one step, so the settings file is never half written. A settings file the block has to create is readable by its owner only. When any step of the settings part fails, that part stops, removes what it created and says that the settings are unchanged; a broken script only skips that script.

Undo, same console: put the values of the oldest backup back, written in one step like the restore, and the scripts from their `.bak` copies. Keys and scripts that did not exist before the restore stay: on a machine that had none, delete the three scripts and remove the keys from `~/.claude/settings.json` by hand.

```bash
old="$(ls -tr ~/.claude/settings.json.bak.* | head -n 1)"
tmp="$(mktemp ~/.claude/settings.json.new.XXXXXX)" \
  && jq --slurpfile old "$old" '. + $old[0]' ~/.claude/settings.json > "$tmp" \
  && jq -e . "$tmp" > /dev/null \
  && chmod --reference="$HOME/.claude/settings.json" "$tmp" \
  && mv "$tmp" ~/.claude/settings.json \
  || { rm -f "$tmp"; echo "undo stopped, the settings are unchanged"; }
for f in sync-main.sh model-router.sh session-title.sh; do [ ! -f ~/.claude/hooks/$f.bak ] || mv ~/.claude/hooks/$f.bak ~/.claude/hooks/$f; done
```

Delete the backups once the check passed.

Usage gate on Ubuntu, only on Maxi's word (it never ran there and is off on Windows since 19.12.2026). Console: Ubuntu terminal, any folder; `WIN_CLAUDE` as in the block above.

```bash
mkdir -p ~/.claude/usage_gate && cp "$WIN_CLAUDE/usage_gate/gate.py" "$WIN_CLAUDE/usage_gate/install.py" ~/.claude/usage_gate/ && python3 ~/.claude/usage_gate/install.py
```

If the Windows copy is gone too, save the two files from section 4 into `~/.claude/usage_gate/` instead of the `cp`. `install.py` backs up the settings first, as on Windows. Remove it with `python3 ~/.claude/usage_gate/install.py remove`.

`claude-rc`, same console: `mkdir -p ~/.local/bin`, save the script above as `~/.local/bin/claude-rc`, then `chmod 755 ~/.local/bin/claude-rc`. Ubuntu's `~/.profile` puts `~/.local/bin` on `PATH` at the next login once the folder exists; until then call it as `~/.local/bin/claude-rc`.

### GitHub stacks (both systems)

Chained pull requests are linked as native stacks (CLAUDE.md §6), which needs the official extension once per machine (Maxi, 2026-11-02):

```bash
gh extension install github/gh-stack
```

### Graphify (both systems)

Graphify maps the code into a graph that Claude queries (the MCP connector below first, the local `graphify query`, `path`, `explain` as fallback) before it greps or reads files (Maxi, 2026-11-14). The repository carries what `graphify install --project` wrote (version 0.9.132 since 22.12.2026, with the skill copied by hand): the skill in `.claude/skills/graphify/`, `.claude/CLAUDE.md`, the `## graphify` section of `CLAUDE.md` and three hooks in `.claude/settings.json` (`graphify hook-guard search`, `read`, `compact`). `search` and `read` run through `.claude/hooks/graphify_guard.sh` (22.12.2026), which starts graphify only while the session still has some of its five notes left: its Python start took about 0.3 to 0.4 s on Windows for every Bash, Grep, Read and Glob call, the wrapper takes about 0.05 s. **Do not run `graphify install --platform claude`** without a copy of `~/.claude/CLAUDE.md`: on 22.12.2026 it deleted the section that follows its own there, on both systems. For the repository, copy only the skill folder, since `install --project` would put the slow hooks back. The CLI itself is installed once per machine. The PyPI package is `graphifyy` with two y; other `graphify*` packages are not the official one.

Windows, PowerShell; restart the desktop app afterwards so it sees the new `PATH`:

```powershell
uv tool install graphifyy
```

```powershell
uv tool update-shell
```

Ubuntu, any folder:

```bash
pipx install graphifyy
```

The graph is built without anyone asking (Maxi, 2026-11-15): the SessionStart hook `.claude/hooks/graphify_ready.sh` starts `graphify update .` in the background wherever `graphify-out/graph.json` is missing, in the session's working folder and in the project folder, and says so in one line; a second session starting meanwhile leaves the build to the first (lock `graphify-out/.building`, taken over after ten minutes). Building costs no tokens: tree-sitter reads the code on the machine, about 30 seconds for 17,700 nodes. Tokens are spent only on what `graphify query` prints (2,000 by default, `--budget N`) and on the hook notes (at most five per session).

The background build can die unseen in a desktop app session (seen once on 2026-11-15 in a fresh worktree: `build.log` stopped after "AST extraction: 825/825", `.building` was gone and no `graph.json` was written). It could not be reproduced: run by hand, from the Bash tool and from a console window that closes at once, the same hook finished every time in about 30 seconds. So the hook note and `CLAUDE.md` tell the session to run `graphify update .` as a background command itself when the CLI finds no graph; a build started from the Bash tool finished in every test.

**Graphify MCP connector, the first choice** (Maxi, 2026-11-15). The claude.ai account has the Graphify connector, which indexes `Maeximilion/Maex-Voice-Agent` on `main` on Graphify's servers (free plan: 3 repositories, 25,000 nodes per graph; this repository had 16,000 on 2026-11-15, no query limit). It needs no local build, answers in every checkout and worktree, and is the only use the Graphify dashboard counts: its "Context tokens saved" tile measures connector queries, never a local `graphify query`. Its tools are deferred in a session; `CLAUDE.md` section "graphify" names the `ToolSearch` query that loads them and which tool answers which question. Each answer carries the `commitSha` of its index; files changed on a branch since that commit are read directly or asked through the local CLI. Terminal sessions see the connector only where claude.ai connectors are switched on for them; elsewhere the local graph is the only one.

Use in a session (the short rule is `CLAUDE.md` section "graphify"; this detail moved here on 11.12.2026, #1205): raw files are read only for lines the graph or an earlier read already located. Which connector tool answers what: where a symbol is defined `graphify_find`, how something works `query_graph`, who calls it `graphify_callers`, a symbol with its neighbours `graphify_node`, what a change touches `graphify_impact`, linked tests `graphify_tests_for`, a file's imports and dependents `graphify_file_neighbors`. A result whose `commitSha` equals `git rev-parse HEAD` needs no grep re-check. Until a local graph exists, the connector answers. The local CLI (`graphify query "<question>"`, `graphify path "<A>" "<B>"` for relationships, `graphify explain "<concept>"` for focused concepts) returns a scoped subgraph, usually much smaller than `graphify-out/GRAPH_REPORT.md` or raw grep output; read `GRAPH_REPORT.md` only for a broad architecture review or when query, path and explain do not surface enough context. `graphify update .` after a code change is AST-only and costs no API call.

Once per clone, in its folder: build the graph by hand if no session has done it yet (code only through tree-sitter, no model call, nothing leaves the machine, about 30 seconds), then install the git hooks that rebuild it in the background after a commit, checkout, merge or rebase. The hooks live in the clone's `.git/hooks`, so all worktrees of a clone share them, but they only rebuild where `graphify-out/` exists. `hook install` also adds a merge driver line to `.gitattributes`; the graph is not committed (`graphify-out/` is in `.gitignore`), so that line is undone at once.

```bash
graphify update .
```

```bash
graphify hook install && git checkout .gitattributes
```

The three Claude hooks fire in a terminal `claude` session (checked 2026-11-15 on Windows with `claude -p`: a marker file `graphify-out/cache/hook_sessions/<session_id>.nudges` appears and the model sees the "graphify: this project has a knowledge graph" note). In a desktop app session that works in a worktree they fire too, but from the main checkout: the app loads `.claude/settings.json` and runs its hooks in the project folder, not in the session's worktree (checked 2026-11-15: an edit to the worktree's settings file changed nothing, and the marker file appeared under the main checkout's `graphify-out/`). The guard looks for `graphify-out/graph.json` relative to the folder it runs in, so without a graph in the main checkout it stays silent, with no error. Two things follow: the main checkout needs a graph of its own, which `graphify_ready.sh` builds, and a hook or settings change is live in app sessions only after it is merged and the main checkout is pulled. To check a guard by hand, send it a payload with a `session_id`; without one it prints nothing once a `graphify query` ran in the last 30 minutes.

Without `graphify` on `PATH` the three Claude hooks fail with "command not found", which Claude Code treats as a non-blocking error: the tool call goes through. Remove: `graphify hook uninstall` per clone, `uv tool uninstall graphifyy` or `pipx uninstall graphifyy` per machine; `graphify uninstall` removes the repository files and belongs in a pull request.

### UI UX Pro Max (both systems)

UI UX Pro Max is a design skill (styles, colors, fonts, UX and accessibility rules, chart advice) that Claude loads on its own for interface work (Maxi, 2026-11-15). Source: `github.com/nextlevelbuilder/ui-ux-pro-max-skill`, MIT. The repository carries the skill in `.claude/skills/ui-ux-pro-max/` as `npx -y ui-ux-pro-max-cli@2.15.0 init --ai claude` wrote it, so every checkout has it: the Windows app sessions, the Ubuntu app sessions and a terminal `claude` in `~/Maex-Voice-Agent`. A session sees the skill once its checkout has it, an app session from the main checkout after the merge and the pull.

The skill's search script needs only a Python 3 standard library, makes no network calls and writes nothing unless `--persist` is passed (then `design-system/<project>/` under `--output-dir`, by default the current folder). Checked 2026-11-15 with Python 3.10 on Windows and 3.12 in Ubuntu:

```bash
python3 .claude/skills/ui-ux-pro-max/scripts/search.py "touch target" --domain ux -n 2
```

The CLI also writes six companion skills (`banner-design`, `brand`, `design`, `design-system`, `slides`, `ui-styling`). They are left out of the repository copy: logos, banners, slides and brand kits are not work this project does, `design` calls the Gemini API with a key of its own, and each extra skill puts its description into every session. Maxi's rule of 2026-11-20 (`CLAUDE.md` section 6) asks for the fitting sub-skill in UI work; those come only with the plugin `ui-ux-pro-max@ui-ux-pro-max-skill`, enabled in the Windows user settings and not on Ubuntu (22.12.2026), where a session uses the repository copy and says so. Its advice is general web design: the tablet GUI keeps its own rules (`docs/06_GUI.md`, `.claude/rules/gui.md`), and those win where they differ, for example Tailwind or React suggestions against Jinja2, HTMX and TypeScript in `api/gui/ts/`.

Update: run the CLI in an empty folder, copy only `.claude/skills/ui-ux-pro-max/` over the repository copy, run the check above, and bump the version here, all in one pull request. npm 2.15.0 (2026-08-13) is behind the upstream README, which already names flags such as `--dry-run` that this version refuses.

### Orchestrator mod (Windows desktop app)

The mod `orchestrator` is the clock of an Orchestrator round (`.claude/commands/orchestrator.md` section 1): it reads plan usage every minute, runs `scripts/orch/pace.py`, draws a pane and wakes the head session with the `ORCH-STATUS` line. Its source lives in the repository (`.claude/orchestrator/mod`), so Codex reviews it; it is never installed at user scope, and it loads only in the head session, for that session (Maxi, 2026-12-10). Load it before a round, in the head session, in this order:

1. Claude loads the skill `plugin-authoring` in the head session. That starts the app's watch on the session's mods folder `C:\Users\Maxi\.claude\dev-mods\<session id>\`; the skill names the exact folder.
2. Claude copies `.claude/orchestrator/mod` from the main folder at `origin/main` into `<that folder>\orchestrator\`. Never a copy from an unmerged branch for a round Maxi is away from.
3. The app asks once "Turn on the mods Claude writes in this session?" in default or plan mode: Maxi answers `Turn them on`. In bypass mode it turns them on by itself. The mod loads when the turn ends.
4. Maxi types `/orch on C:/Users/Maxi/Documents/GitHub/Maex-Voice-Agent` (absolute, forward slashes, no trailing slash). Only a command he types starts the clock; `/orch status` shows the line, `/orch off` stops it.

Checks after a change to the mod (Git Bash, in the checkout; `claude.exe` of the desktop app, for example `C:/Users/Maxi/AppData/Roaming/Claude/claude-code/2.1.341/<hash>/claude.exe`): `claude.exe plugin validate .claude/orchestrator/mod` (the warnings for a missing author and icon are expected) and `claude.exe plugin test .claude/orchestrator/mod`; the pace core: `py -3.14 -m pytest -q -p no:cacheprovider --noconftest api/tests/test_scripts_orch_pace.py`. Live results of the mod and of the Projects (beta) tests: `.claude/orchestrator/capabilities.md`. Every tick also appends one row to `~/.claude/orchestrator/burn.csv` (UTC time, week percent, plan, mode, working Opus and Sonnet lanes, ship lane working, heavy step granted; #1194 reads it) and feeds the usage gate's `state.json`; a failed write shows as an error in the pane. Tests point both elsewhere with `ORCH_BURN_LOG` and `USAGE_GATE_DIR`. A copy that is already loaded changes only after `/reload-plugins` or a new session.

### Ubuntu threads for projects and claude.ai

A project in the desktop app (or claude.ai/code) can only start a session inside Ubuntu when a Remote Control server runs there. Console: Ubuntu terminal.

```bash
cd ~/Maex-Voice-Agent && ~/.local/bin/claude-rc server --spawn worktree --no-create-session-in-dir --name ubuntu-workbench
```

The first start asks `Enable Remote Control? (y/n)` once; answer `y`. Each session it starts gets its own git worktree, so two sessions never write in the main folder. The server runs as long as the terminal stays open and the PC is on; `Ctrl+C` stops it. A plain interactive session that can also be followed from claude.ai is `claude-rc` without `server`.

## 6. Check that a hook fires

A hook that runs without anything to report leaves no visible trace. For `sync-main.sh --branch`, feed it by hand from a branch that is behind `main`. Console: Git Bash or Ubuntu terminal, inside the checkout.

```bash
jq -n --arg cwd "$PWD" '{cwd: $cwd}' | bash ~/.claude/hooks/sync-main.sh --branch
```

It prints a JSON object with a "Branch sync check" text when the branch is behind and nothing when it is not. The note is given once per branch and state of `main` and repeats after 30 minutes: a second run right away prints nothing, and a run by hand uses up the note the session would have got in that time. Inside a session the sign that it ran is a fresh `.fetched` stamp file for the checkout in `~/.claude/hook-state/branch-sync/`; the hook keeps its own stamp because any other fetch also refreshes `FETCH_HEAD`. A session that was already open when the settings changed may not load the new entry; a new session does.

### Projects (beta): do hooks load, and do threads get their model

The test plan and its run of 2026-10-20 moved to `docs/HISTORY.md` "CLAUDE.md and session-flow text (archive, replaced 11.12.2026)"; the later tests of #1179 that set Projects aside are in `.claude/orchestrator/capabilities.md`.

### Fable 5.2: the uses, effort, the policy for other projects, two open checks

Rules: `CLAUDE.md` section 6, "Fable 5.2" (the four uses at `high`, use 1 in full, "Never on Fable", the subagent model) and "Usage check" (Maxi, 2026-11-11 trial). The detail below moved here from `CLAUDE.md` on 11.12.2026 (#1205):

- Use 2: design of an epic or new subsystem Maxi names: a fresh plan-only session, the design into the issue or spec, the build per the table.
- Use 3: a gate review: the verdict stage only.
- Use 4: a deep read-only review of one hard-rule path, or a long build that cannot be cut into independent PRs and ends in tests or evals: only on Maxi's word.
- Maxi starts uses 2 to 4; `/start` names at most one candidate in one line.
- In a Fable session: no optional follow-up steps (Definition of Done items stay); it ends with a handover when its PR opens, `/ship` runs in a fresh Sonnet session, a P1 fix on Opus; every subagent gets an explicit cheaper `model`, else it can inherit Fable. `/advisor` stays off (the second check below).

- Effort: a Fable session runs at `high`. Claude Code's own default for Fable 5.2 is `medium`, and the session of 2026-11-11 ran at `xhigh` until Maxi set `/effort high`. The Claude Code documentation (model-config, read 2026-11-11) says `/effort` stores the level per model under `modelSettings` in the user settings; on the Windows desktop app no such key was found in `~/.claude/settings.json` that day, so after a restore check the effort of the first Fable session by hand (`printenv CLAUDE_EFFORT` in the session).
- Other projects: the same policy stands as one paragraph "Fable 5.2 (Maxi, 11.11.2026)" in `~/.claude/CLAUDE.md` (German, like that file). Restore: copy the paragraph below into that file on a new machine. A repository with its own Model Routing table wins.

  > Fable 5.2 (Maxi, 11.11.2026): nur fuer vier Faelle und auf Effort high: Rat nach einem Stall (derselbe Fehler nach zwei Fix-Versuchen auf Opus xhigh), Design eines Epics oder neuen Teilsystems, Urteil eines Gate-Reviews, tiefes Read-only-Review oder langer unteilbarer Build nur auf Maxis Wort. Sonst Opus high; xhigh gilt bei Opus wie bei Fable nur nach einem Stall. Nie Fable fuer Warten, Shippen, Docs, GUI, Suche oder Security-Reviews. Vor jeder Fable-Nutzung und vor jeder Aufgabe das Nutzungslimit lesen (5 Stunden, Woche, Fable-Woche), wo ein Werkzeug dafuer da ist. Ein Repo mit eigener Model-Routing-Tabelle geht vor.

- Checks, each from a session on Opus 5.5 (a Fable session cannot run them), both closed on 2026-11-11 from an Opus 5.5 `high` session in the Windows desktop app (Pro plan, extra usage off):

| Check | What to send | Passes when | Result 2026-11-11 |
|---|---|---|---|
| A session below Fable spawns a Fable subagent | `Start one read-only subagent with model fable and effort high that only reports its model ID and effort, and change nothing.` | The subagent reports `claude-fable-5-2` at `high`. If it is refused or reports another model, use 1 of "Fable 5.2" always goes through a handover to a fresh Fable session; write that into `CLAUDE.md`. | Passed. The Agent tool with `model: fable`, `effort: high` started; the subagent quoted `claude-fable-5-2` from its system prompt and `printenv CLAUDE_EFFORT` printed `high`. About 120k subagent tokens for the bare check (its system prompt and tools). Use 1 runs as that subagent. |
| `/advisor` with Fable inside plan usage | `/advisor`, pick Fable, then one question about the code | The answer arrives and the usage card shows no usage credits. If it passes, the advisor replaces the consult subagent (no file is read twice); if it asks for credits, it stays off. | Closed on the documentation, not run live (Maxi). code.claude.com/docs/en/advisor, "Cost": on a subscription advisor usage counts toward the plan limits, a Fable advisor bills to usage credits only on plans where Fable usage does (this account shows its own "Weekly · Fable" window). Each advisor call, however, rereads the whole conversation uncached at the advisor's rates, Claude decides when to call it, there is no cap, and `/advisor` saves to the user settings for every later session. That costs more than a consult subagent that reads only the named files, so the advisor stays off. |

### Model routing: costs, trial bookkeeping and the thread switch

Moved from `CLAUDE.md` section 6 "Model Routing" by Loop D PR 3 of #695; the rules themselves stay there.

- Fable cost: Fable costs twice Opus on input, output and cache writes (cache reads cost the same) and has a weekly limit of its own.
- Fable and security work: Fable's classifiers decline most security work; Claude Code then falls back to an older Opus by itself, with a cold cache.
- Fable trial: runs until 31.01.2027 with a comparison run per use, "Trial data until 31.01.2027" below.
- Routing table: Revisit this table with real numbers (P2 findings per PR and model, `docs/08_EVALS.md`); the first check of `high` on the trigger rows is the P1 findings per PR on those rows after ten PRs, against the PRs before 2026-11-11. Since 2026-12-22 the table names Opus 5.6 and Sonnet 5.6 with the effort levels of 5.5, carried over and not measured. On Opus 5.6 a level is not the same amount of thinking as on 5.5, so count PRs on 5.6 separately; `medium` for Opus rows without a trigger is the first candidate to test, on Maxi's word. `/review-load-audit` is due early in January 2027. The handover thresholds stay: window and prices are those of 5.5.
- Usage check: compare the numbers with the usage card after five tasks. The terminal file `~/.claude/usage_gate/state.json` holds the week only, as fresh as the last terminal status line; on Ubuntu it did not exist on 2026-11-12 (#695 Loop A).
- Thread switch (`set_session_model`, `set_session_effort`): the tools work on a thread the coordinating chat started, never on itself, and need no approval at its own level or lower. On the start call a session hands down only its own level or lower, and a fork or a cloud thread ignores `model` and `effort`, so the Route line check is what catches it.
- Effort of subagents (live run in Ubuntu, 2026-11-12, #695 Loop C): a Haiku subagent started without an effort runs on `claude-haiku-5-5` and prints `CLAUDE_EFFORT=medium`; a subagent started with model `fable` runs on `claude-fable-5-2` at `high`. So the Haiku row says `medium`, and `route_advice.sh` accepts only `Route: claude-haiku-5-5 medium` for Haiku. The Agent tool took aliases only (`sonnet`, `opus`, `haiku`, `fable`) in that session.
- Effort variables: sessions and subagents carry `CLAUDE_EFFORT`, the level in effect (named in the hooks page of the Claude Code documentation, read 2026-12-22); the launch variable is `CLAUDE_CODE_EFFORT_LEVEL`. `/task` reads `printenv CLAUDE_EFFORT`, which works today, and `route_advice.sh` falls back to `CLAUDE_CODE_EFFORT_LEVEL` where it is empty. If a release drops `CLAUDE_EFFORT`, `/task` asks its effort question every time: switch both to the launch variable then.

### Trial data until 31.01.2027

Maxi, 2026-12-22: both trials go on, and sessions work for the comparison data instead of waiting for it. The 27 recorded Fable uses up to that day say nothing about the outcome, and only three split chunks had run on Sonnet. Aim: 5 Fable pairs and 10 split lines. The review is asked by `/start` from 31.01.2027 on, in #1171; until then every use leaves one comment there (`gh issue comment 1171`), without real names or call data.

- **Fable 5.2, a pair per use.** The brief of a consult, a design, a gate verdict or a deep read-only review goes word for word to one Opus 5.6 agent as well (`xhigh` for the consult, `high` otherwise), started at the same time, read-only, neither seeing the other's answer. The session checks both against the code or the failing test before it writes the line. A long build gets no twin. The uses themselves do not change: uses 2 to 4 still need Maxi's word, and a round's head grants the pair as one heavy step. Where a stall or a use of 2 to 4 fits, name it: `/start` and the stall step of `/task` are the places.
  `fable | <date> | use <1-4> | <topic, PR or issue> | fable: <solved, partly, no> | opus <effort>: <solved, partly, no> | only one of them found: <what> | weighted <fable> / <opus>`
- **Split routing, every candidate counts.** `/task` step 3a looks for a chunk in every task. One that passes the break-even is handed off without a question; every third one stays in the session as the comparison: `gh issue view 1171 --comments | grep -c '^split |'` counts the lines so far, and a count that leaves 2 when divided by 3 means this one stays.
  `split | <date> | <task> | <handed off or kept> | context <k> | calls expected <n>, real <n> | weighted <n> | fix rounds on the chunk <n>`
- The weighted numbers come from `python3 scripts/session_usage.py record` (rows of `docs/metrics/routing_history.csv`) or, for a single agent, from its transcript; write "not measured" instead of an estimate.

## 7. Keeping this file true

The scripts in section 4 are copies, `sync-main.sh` excepted: it lives in `scripts/claude_user_hooks/`, and a change to it goes there through a pull request with its test. Whoever changes another hook in `~/.claude/hooks/` updates this file in the same session and repeats the change on the other machine. State of the copies: 22.12.2026 (`model-router.sh` and `session-title.sh` read all fields with one `jq` call, about half the time on Windows, same answers in 17 compared cases; originals in `~/.claude/archive-2026-12-22/hooks/`), 22.12.2026 (settings only: the 5.6 keys, the `if` filters of the sync hook and the public visibility of the repository in `autoMode.environment` on Windows and Ubuntu; older backups and the dead mods lie in `~/.claude/archive-2026-12-22/` on each machine), 24.11.2026 (`sync-main.sh` moved into the repository with the ignored-file check; installed on Windows and Ubuntu only once Maxi has run the command of section 4), 21.10.2026 (`claude-rc`, hands a refreshed login back when Claude exits; `usage_gate`, backed up with the fixed installer), 13.11.2026 (`model-router.sh` no longer repeats the prompt in its block message; `session-title.sh` sets the title itself, Ubuntu and Windows, #695 Loop B), 06.10.2026 (the others).
