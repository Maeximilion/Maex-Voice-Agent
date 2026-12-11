# 12 – Claude-Code-Playbooks

> Two playbooks that the commands and specs cite: S7 (a media adapter of the own voice layer) and S10 (a work package on the workbench in Ubuntu WSL).
> The slash commands in `.claude/commands/` hold the session flow: `/start`, `/task`, `/done`, `/ship`, `/fix-bug`, `/eval`, `/gate`, `/handover`. The other playbooks of this file (the session rules, S1 to S6, S8, S8b, S9, when Claude asks, parallel work) moved on 11.12.2026 to `docs/HISTORY.md` "CLAUDE.md and session-flow text (archive, replaced 11.12.2026)".

---

## S7 – Media adapter of the own voice layer (T-1.11)
```text
1. Read telephony/port.py and docs/20_VOICE_LAYER.md §2 to §5 – port and session rules are set
2. Put recorded frame sequences of the Asterisk media channel into telephony/fixtures/
3. adapters/asterisk.py: frames → call session, call session → frames
4. Tests against the fixtures, without network
5. Token check on the media connection
6. First test call on the workbench with a softphone, then at the pilot's router (S10)
7. Latency, caller number, keys, transfer, interruption → measurement log in docs/20_VOICE_LAYER.md §11
```

---

## S10 – Work package on the workbench (Ubuntu in WSL)

For every package whose row in `docs/07_WORKPACKAGES.md` carries `Environment: Ubuntu (WSL) on the workbench`: installations, folder setup, anything that hosts or places test calls on Maxi's PC. Claude Code does this work in Ubuntu; Maxi does not type the steps by hand (Maxi, 07.10.2026).

```text
1. Start the session in Ubuntu, one of two equal ways:
   - Claude Code app on Windows: new session, environment "WSL Ubuntu",
     folder /home/<user>/Maex-Voice-Agent, then /task T-x.y
   - Ubuntu terminal: cd ~/Maex-Voice-Agent, run claude, then /task T-x.y
   "Local" in the app is NOT the same: it works on Windows in a separate checkout with its
   own .env and branches, and the setup scripts are written for Linux. /task stops there.
2. The package leaves a kit behind and runs it itself:
   - a setup script under scripts/, repeatable, with --dry-run, that checks the environment
     and puts everything into the right folders (model: scripts/setup_local_llm.sh)
   - a handover section in the package's spec: start folder, the one command, what Maxi
     has to have ready, what the result looks like
   The same script later sets up the server.
3. What Claude cannot do there:
   - sudo asks for a password: kits use Docker, which runs without it. Where sudo cannot be
     avoided, the script stops and prints the one command, with console and folder
   - clicks in a router's web interface and changes on Windows (.wslconfig, wsl --shutdown)
     are Maxi's
   - credentials never go into the chat: they live in one file, the .env of the main checkout
     (the repository folder in the Ubuntu home directory). A kit started from a worktree reads
     that file; nothing creates a second .env in a worktree
4. Only invented data and own test calls on the workbench. A real customer call runs on the
   EU server only (docs/13_DEPLOYMENT.md §0)
```
