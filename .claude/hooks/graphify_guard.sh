#!/usr/bin/env bash
# Runs `graphify hook-guard <search|read>` only while it can still say something: after its
# five notes per session it stays silent, but its Python start costs about 0.3 s on Windows
# for every Bash, Grep, Read and Glob call. Same answers, without that start (no process of
# its own here either). Subagents have counters of their own and always go to graphify.
IFS= read -r -d '' payload
if [ -z "${GRAPHIFY_HOOK_NUDGE_CAP:-}" ] && [[ ! $payload =~ \"agent_id\"[[:space:]]*: ]] \
  && [[ $payload =~ \"session_id\"[[:space:]]*:[[:space:]]*\"([A-Za-z0-9_-]{1,64})\" ]]; then
  count=
  { read -r count <"${GRAPHIFY_OUT:-graphify-out}/cache/hook_sessions/${BASH_REMATCH[1]}.nudges"; } 2>/dev/null
  [[ $count =~ ^[0-9]+$ ]] && [ "$count" -ge 5 ] && exit 0
fi
printf '%s' "$payload" | graphify hook-guard "$1"
