#!/usr/bin/env bash
# Model and effort advice per prompt, from the "Model Routing" table in CLAUDE.md.
# Never blocks: it shows the user one line (systemMessage) and tells Claude to open its
# reply with the same line (additionalContext). A hook cannot switch the model itself.
#   SessionStart, PostModelSwitch -> remember the session's model
#   UserPromptSubmit              -> two modes:
#     a brief whose first line is "Route: <model-id> <effort>" (what a coordinating session
#       gives a thread) -> check the running model and effort against that line
#     otherwise -> classify the prompt by keyword and compare with the table
# The user-level model-router.sh stays out of this repo (it yields to CLAUDE.md), so this
# is the only router here. The keyword lists are a heuristic: tune them below.
# Umlauts fold and match as letters only in a UTF-8 locale; the hook's own may be empty.
export LC_ALL=C.UTF-8
# The exact IDs of the table; a new model release changes them here and in CLAUDE.md, in one PR.
opus_id=claude-opus-5-6 sonnet_id=claude-sonnet-5-6 haiku_id=claude-haiku-5-5 fable_id=claude-fable-5-2
# A stall is the only way to xhigh (Maxi, 2026-11-11): the same failure survived two fix attempts.
stall='(two|2|zwei) (fix.?)?(attempts|versuche)|still fail[a-z]* after|\b([3-9](rd|th)|[1-9][0-9]+(st|nd|rd|th)|[a-z]+(teenth|tieth)|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|dritte[nr]?|vierte[nr]?|fünfte[nr]?) (fix.?)?(attempt|try|versuch)'
# A security audit runs at xhigh (Maxi, 2026-12-22); a fix that came out of one does not.
audit='\b(run|do|start|perform|make|starte|mach) (the |a |an |ein |das )?((next|due|scoped|full|component) )?(security|sicherheits)[- ]?audit\b'
# Hard-rule code (the table's "xhigh triggers", name kept): Opus, and never Sonnet work.
hard='migration|alembic|\bprices?\b|\bpreis|\btotals?\b|delivery.?zone|liefer.?zone|opening.?hours|öffnungszeit|availability|verfügbar|allergen|menu_item_id|(speech|spoken|utterance|transcript)[- ]?to[- ]?(menu|item)|menu[- ]?item matching|match(ing|es)? (speech|what the caller says|a spoken)|confirm[a-z]* (the |an? )?(order|booking|reservation|draft)|(order|booking|reservation) confirm|draft.?to.?confirmed|\bconfirm(\(|`| step| tool| logic| function| handles)|bestätig[a-z]* (die |der )?(bestellung|reservierung)|escalat|eskal|transfer|outage|hang.?up|auflegen|callbacks?|rückruf|calls? (should |must |is |gets? )?(be )?(ended|terminated|dropped|hung up)|\b(end|terminate|drop)(s|ing)? (the |a |an )?([a-z]+ )?calls?\b|(call|phone|transfer) fallback|fallback (to|for) (the )?(team|phone|call|human)|drafts? (orders?|status|state|bookings?|reservations?|transactions?|expir[a-z]*|lifecycle|cleanup)|drafts? ?(->|→|to) ?confirmed|(order|booking|reservation)s? drafts?|delivery.?fees?|discounts?|rabatt|\btax(es)?\b|steuer|coupons?|gutschein|surcharges?|zuschlag|refunds?|erstattung|\btips?\b|gratuit|trinkgeld|reschedul|umbuch|liefer.?gebühr|\bfees?\b|(reservation|booking)s? (conflict|check|rule|logic|capacity|slot|overlap)|double.?book|(bookings?|reservations?) (should |must |can )?(be |are |is |gets? )?(accepted|rejected|cancell?ed|created|declined|rescheduled|moved)|\b(accept|reject|cancel|decline)(s|ing|ed)? (a |an |the )?(bookings?|reservations?)|(booking|reservation) (acceptance|cancell?ation|creation)|überbuch|\bcapacity\b|orders? (are |is |gets? |becomes? )?confirmed|(becomes?|turns?) confirmed'
# Hooks here are this project's hooks (.claude/hooks), never React or other framework hooks.
opus='\bdomain\b|\bagent/|\btools/|\bevents/|telephony|\bjobs/|\bprompts?/|deploy|printbridge|\bn8n\b|\.claude/hooks|hook scripts?|(project|routing|session|git|claude) hooks?\b|\bhooks? (and|in|of) (the )?(settings|project)|route_advice|model.?router|asterisk|\bvoice\b|\bllm\b|settings\.json|docker-compose'
# Imports here are the menu and data imports (scripts/import_menu.py), never a Python import.
dataimport='import_menu|kasse_to_csv|imports/|import(ing)? (the |a )?(menu|csv|register|data)|(menu|csv|data) import'
sonnet="\\bgui\\b|\\bdocs?\\b|readme|\\bseeds?\\b|$dataimport|"'status update|update (the )?(project |task |gate )?status\b|templates?\b|\bjinja|htmx|tests? for (the )?existing|existing tests?|review comments?|(address|fix|apply|resolve|handle) (the )?([a-z]+ )?(review|codex|feedback)|review (findings|feedback|changes|threads?)|(run|execute) (the )?([a-z]+ )?(tests?|test suite|suite)\b|\bpytest\b|make test\b'
# Docs-only: a Markdown file or docs/ path and no code path. Hard-rule words in such a
# prompt are the topic of the text, not code that decides.
# ponytail: "fix migration 007 and update docs/03" counts as docs-only; name the code path to avoid it.
docpath='\.md\b|\bdocs/|readme|\bdocs?\b|\bdocument(ation)?\b'
# Implementation work next to docs, GUI or an import: a code noun or verb, or a second
# action ("update README and fix authentication"); the mixed task takes the higher setting.
impl='\b(code|logic|matching|matcher|calculation|parser|handler|function|query|validation|refactor|implement|debug|migrate|deploy)[a-z]*\b|\b(and|then|plus|und) (also )?(fix|implement|refactor|debug|migrate|deploy)\b'
codepath='\.(py|sh|sql|js|ts|html|j2|json|ya?ml|toml)\b|\b(api|db|scripts|evals|prompts|deploy|n8n|sim|printbridge)/'
# A clause led by a code verb that names no GUI, docs or other Sonnet work is code work,
# whichever action comes first ("Fix authentication and update the GUI labels"). A bare verb
# ("fix and restyle the GUI"), a typo fix and a fix of the status or a test are not. A clause
# starts only where a verb follows the conjunction or comma: "header and footer" is one object.
# A closing "in the GUI" or "in the docs" also places an earlier clause whose object is a
# screen or text part ("Fix the header and update the footer in the GUI"), never a bare
# "Fix authentication": that one names no such part and stays code work.
uipart='(^|[^a-z])(headers?|footers?|labels?|buttons?|pages?|views?|cards?|layouts?|banners?|forms?|tabs?|titles?|headings?|icons?|badges?|colou?rs?|fonts?|styles?|styling|text|wording|sections?|links?|tables?|columns?|lists?)([^a-z]|$)'
code_clause() {
  local tail
  tail=$(grep -oE " (in|on|of) (the )?(gui|docs?|documentation|readme|templates?|[^ ]+\.md)[.!?]*$" <<<"$1")
  sed -E "s/( (and|then|plus|und)|[,;]) +(also )?($change)/\n\4/g" <<<"$1" \
    | awk -v t="$tail" -v re="$uipart" '$0 ~ re { $0 = $0 t } { print }' \
    | grep -E '^(please )?(fix|implement|refactor|debug|migrate|deploy) ' \
    | grep -qviE "$sonnet|$docpath|\b(typos?|wording|spelling|grammar|formatting|status|tests?)\b"
}
# Pure lookups go to Haiku: a search verb and no verb that changes anything.
search='^(please |(can|could|would) you (please )?)?(search|find|locate|grep|list|where (is|are|does)|look up|read (the )?([a-z]+ )?logs?|inspect|show|tail|suche|finde|wo (ist|sind|wird))\b'
change='\b(fix|change|update|add|build|write|implement|edit|refactor|remove|delete|rename|create|correct|modify|adjust|replace|move|patch|rewrite|migrate|repair|clean|improve|ändere|baue|schreibe|behebe|füge|lösche|erstelle|korrigiere|ersetze|run|execute|deploy|release|ship|optimi[sz]e|speed up|tune|harden|ausführen|starte|verschiebe|why|warum|debug|investigate|find out|figure out)\b'
# Work asked for in other words; the table's default needs one of these or a $change verb.
work='\b(work on|arbeite an|review|prüfe)\b'
# A question about the setting itself: Claude answers it, there is no task to place.
routeq='\?$|^(please )?(is|are|which|what|should|does|do|can|could|would|check|welche[rs]?|ist|soll)\b'
routeabout='\b(models?|modell|effort|routing)\b'
# Answers that carry no task.
ack='^(ja|yes|y|ok(ay)?|nein|no|n|weiter|continue|go( on| ahead( with it)?)?|proceed|sounds good|leg los|mach weiter|danke|thanks|passt|mach( das)?|do it|stop|fertig|done)[.! ]*$'

input=$(cat)
sid= event= model_in= to_model= agent= transcript= prompt= effort_in=
# One jq for every field: each process costs about 50 ms on Windows. @sh quotes the values.
eval "$(jq -rb '@sh "sid=\(.session_id // "") event=\(.hook_event_name // "") model_in=\(.model // "") to_model=\(.to_model // "") agent=\(.agent_id // "") transcript=\(.transcript_path // "") prompt=\(.prompt // "") effort_in=\((.effort | objects | .level) // (.effort | strings) // "")"' <<<"$input")"
prompt=${prompt//$'\r'/}
[ -n "$sid" ] || exit 0
state="$HOME/.claude/hook-state/route-advice"
mkdir -p "$state"

case "$event" in
  SessionStart)    [ -n "$model_in" ] && echo "$model_in" > "$state/$sid.model"; exit 0 ;;
  PostModelSwitch) if [ -n "$to_model" ]; then echo "$to_model" > "$state/$sid.model"; else rm -f "$state/$sid.model"; fi; exit 0 ;;
esac

[ -z "$agent" ] || exit 0

family() { case "$1" in *haiku*) echo 1 ;; *sonnet*) echo 2 ;; *opus*) echo 3 ;; *fable*) echo 4 ;; *) echo 0 ;; esac; }
level() { case "$1" in low) echo 1 ;; medium) echo 2 ;; high) echo 3 ;; xhigh) echo 4 ;; max) echo 5 ;; *) echo 0 ;; esac; }

# The Route line counts only as the brief's first non-empty line, or right after a
# wrapper tag (<brief>...), so a Route line quoted or pasted further down is just text.
# A thread the desktop app starts gets its brief behind the app's own lines: optional
# <system-reminder> blocks, "Background (from the session that started this one):", the
# background and a "Task:" line. The brief starts after that line.
# ponytail: a second "Task:" line (in the background or the brief) makes the boundary
# unknowable, so no Route line is read then: silent as before, never a wrong stop.
brief=$(awk 'BEGIN { lead = 1 }
  lead && /^<system-reminder>/ { skip = 1 }
  skip { if (/<\/system-reminder>/) skip = 0; next }
  lead && !NF { next }
  lead { lead = 0; if (!/^Background \(from the session that started this one\):/) exit; next }
  /^Task: *$/ { tasks++; next }
  tasks { out = out $0 "\n" }
  END { if (tasks == 1) printf "%s", out }' <<<"$prompt")
[ -n "$brief" ] || brief=$prompt
first=$(awk 'NF { print; exit }' <<<"$brief")
case "$first" in
  "<pasted_content"*|"<!--"*) head= ;;
  "<"*) head=${first#*>}; [ -n "${head// }" ] || head=$(awk 'NF { n++ } n == 2 { print; exit }' <<<"$brief") ;;
  *) head=$first ;;
esac
# A wrapper closed on the same line (<brief>Route: ...</brief>) leaves its closing tag.
head=${head%%</*}
# Model and a valid effort, nothing after: "xhgh" or a missing effort is no route at all.
route=$(grep -oiE '^ *Route: *claude-[a-z0-9.-]+ +(low|medium|high|xhigh|max) *$' <<<"$head" || true)
# Only the efforts the table gives each model family: Haiku medium, Sonnet medium, Opus high
# or xhigh (max when Maxi asks), Fable medium, high or xhigh. low is never used.
case "${route,,}" in
  *haiku*" medium"*|*sonnet*" medium"*|*opus*" high"*|*opus*" xhigh"*|*opus*" max"*|*fable*" medium"*|*fable*" high"*|*fable*" xhigh"*) ;;
  *) route= ;;
esac
# Only a model ID the routing table in CLAUDE.md names can be switched to; a typo is malformed.
root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
if [ -n "$route" ] && [ -f "$root/CLAUDE.md" ]; then
  id=$(grep -oiE 'claude-[a-z0-9.-]+' <<<"$route" | tr 'A-Z' 'a-z')
  grep -qF "\`$id\`" "$root/CLAUDE.md" || route=
fi
if [ -z "$route" ] && grep -qiE '^ *Route:' <<<"$head"; then
  msg="routing check: the brief's Route line is not \"Route: <model-id> <effort>\" with a model and effort from the CLAUDE.md routing table (Haiku medium, Sonnet medium, Opus high, xhigh or max, Fable medium, high or xhigh), so the setting of this thread cannot be checked."
  jq -n --arg m "$msg" '{systemMessage: $m, hookSpecificOutput: {hookEventName: "UserPromptSubmit",
    additionalContext: ("Carry on with the task and name this in your report to the session that started you: " + $m)}}'
  exit 0
fi
if [ -n "$route" ]; then
  # After the colon: "Route:claude-..." without a space is the same line.
  route=${route,,}
  read -r want effort <<<"${route#*:}"
else
  lower=${prompt,,}
  # /task and /start check the table themselves; a bare command carries no task of its own;
  # machine-delivered prompts have nobody to switch.
  case "$lower" in
    "<pasted_content"*|"<!--"*) ;;
    "/task"*|"/start"*|"<"*) exit 0 ;;
    /*) [[ "$lower" == *" "* ]] || exit 0 ;;
  esac
  # One line without paste wrappers, so ^ and $ below mean the start and end of the prompt.
  lower=$(sed -E 's#</?pasted_content[^>]*>##g' <<<"$lower" | tr '\n' ' ' | sed -E 's/^ +//; s/ +$//')
  grep -qiE "$ack" <<<"$lower" && exit 0
  # The table routes by task, not by words. A pasted handover or status block describes
  # state; a task id or a /task mention leaves the check to /task and the work package row.
  grep -qiE '^ *#+ *hand(over|off)\b' <<<"$prompt" && exit 0
  grep -qiE '\bt-[0-9]+\.[0-9]+\b|(^|[^a-z])/task\b' <<<"$lower" && exit 0
  # A question about model, effort or routing that asks for no work of its own.
  grep -qiE "$routeq" <<<"$lower" \
    && sed -E 's/model.?router|(data|domain).?models?//g' <<<"$lower" | grep -qiE "$routeabout" \
    && ! sed -E 's/\b(why|warum)\b//g' <<<"$lower" | grep -qiE "$change" && exit 0
  # What status, review or existing-test work is about is its subject, not work of its own:
  # "update the project status after the migration" is a status update.
  # ponytail: only a subject of up to three words that ends the prompt, so "... after the
  # migration and fix the downgrade" keeps the higher setting; a short "and" tail is lost.
  # Writing review findings is the review itself; only a fix of existing feedback counts.
  topic=$(sed -E 's/(status updates?|(project|task|gate) status|(address|fix|apply|resolve|handle) (the )?(review|codex) (comments?|feedback|findings|threads?)|existing tests?) (after|about|on|for|from|of|in|regarding|around|covering|touching)( [a-z0-9_#-]+){1,3}[.!?]*$/\1/' <<<"$lower")
  # Fable runs only when Maxi asks for it by name; the hook never recommends it (below).
  # Named and not withdrawn ("off Fable", "not on Fable", "ohne Fable").
  grep -qiE '\b(on|use|using|with|mit|via|switch(ed)? to|run|keep) (claude-)?fable\b|\bfable\b.{0,40}\b(gate review|debug)|\b(gate review|debug)[a-z]*\b.{0,40}\bfable\b' <<<"$lower" \
    && ! grep -qiE '\b(off|away from|without|not (on|with|use|using|run|switch to)|don.?t (use|run|switch to)|never (use|run)|ohne|nicht (mit|auf)|weg von) fable\b' <<<"$lower" \
    && fable_named=1
  # A pure lookup first: what it looks for (menu_item_id, a migration) is its subject, not its work.
  # A verb inside what is looked for ("find where we write X") changes nothing.
  if grep -qiE "$search" <<<"$lower" \
    && ! sed -E 's/\b(where|which|that|wherever) ([a-z_]+ ){1,3}(write|update|change|add|create|edit|remove|delete|build)s?\b//g' <<<"$lower" \
      | grep -qiE "$change"; then
    want=$haiku_id effort=medium
  # Before the docs: an audit is asked for by its docs section.
  elif grep -qiE "$audit" <<<"$lower"; then want=$opus_id effort=xhigh
  # Docs-only: no code path and no implementation area (domain, agent/, code, logic,
  # matching, ...); a mixed docs and code task takes the higher setting below.
  # The topic of a doc ("the telephony docs") and a typo fix in it are not code work.
  elif grep -qiE "$docpath" <<<"$lower" \
    && ! sed -E 's#[^ ]*\.md\b##g; s#\bdocs/[^ ]*##g; s#[a-z_-]+ (docs?|documentation)\b##g
        s#\bfix(es|ing)? (a |the )?(typos?|wording|spelling|links?|sections?|grammar|formatting)\b##g' <<<"$lower" \
      | grep -qiE "$codepath|$opus|alembic|migrations/|$impl" && ! code_clause "$lower"; then
    want=$sonnet_id effort=medium
  # A menu or data import is import work, also when it carries prices or allergens.
  elif grep -qiE "$dataimport" <<<"$lower" \
    && ! grep -qiE "$codepath|$opus|$impl" <<<"$lower" && ! code_clause "$lower"; then
    want=$sonnet_id effort=medium
  # A file or data transfer is not a call transfer, and how a price looks is not what it is,
  # whichever comes first ("price badge", "badge color for the price").
  elif sed -E 's/\b(file|data|byte|upload|download)[ -]?transfers?\b//g
      s/\b(prices?|fees?|totals?|allergens?|availability|capacity|opening.?hours|öffnungszeiten|delivery.?zones?|zones?|outages?) (typography|banners?|pages?|views?|forms?|filters?|selectors?|titles?|headings?|tabs?|buttons?|cards?|font|colou?r|layout|label|display|style|styling|alignment|badges?|icons?|column|text|pages?|views?|forms?|filters?|selectors?|titles?|headings?|tabs?|buttons?|cards?)\b//g
      s/\b(typography|banners?|pages?|views?|forms?|filters?|selectors?|titles?|headings?|tabs?|buttons?|cards?|font|colou?r|layout|label|display|style|styling|alignment|badges?|icons?|column|text|pages?|views?|forms?|filters?|selectors?|titles?|headings?|tabs?|buttons?|cards?)( [a-z]+){0,2} (for|of) (the |an? )?(prices?|fees?|totals?|allergens?|availability|capacity|opening.?hours|öffnungszeiten|delivery.?zones?|zones?|outages?)\b//g' \
      <<<"$topic" | grep -qiE "$hard|$stall"; then
    want=$opus_id effort=high
    grep -qiE "$stall" <<<"$topic" && effort=xhigh
  elif grep -qiE "$opus" <<<"$topic"; then want=$opus_id effort=high
  # Sonnet work only when no other code path or implementation work is named (api/gui/ and
  # templates are Sonnet's own).
  # Docs-only prompts were taken above, so a docs mention left here sits next to other work.
  elif sed -E 's#[^ ]*\.md\b##g; s#\bdocs/[^ ]*##g; s#\b(readme|docs?)\b##g' <<<"$topic" | grep -qiE "$sonnet" \
    && ! sed -E 's#\bapi/gui/[^ ]*##g; s#[^ ]*\.(html|j2|css|md)\b##g; s#tests? for (the )?existing code##g' <<<"$topic" \
      | grep -qiE "$codepath|$impl" && ! code_clause "$topic"; then
    want=$sonnet_id effort=medium
  else
    # No keyword: the table's default, only for a prompt that asks for work.
    grep -qiE "$change|$work" <<<"$lower" || exit 0
    want=$opus_id effort=high
  fi
fi

model=$model_in
[ -n "$model" ] || model=$(cat "$state/$sid.model" 2>/dev/null)
[ -n "$model" ] || model=$(cat "$HOME/.claude/hook-state/model-router/$sid.model" 2>/dev/null)
if [ -z "$model" ]; then
  [ -f "$transcript" ] && model=$(tac "$transcript" 2>/dev/null \
    | jq -r '(select(.type == "assistant" and (.isSidechain | not)) | .message.model),
             (select(.type == "attachment" and .attachment.type == "model") | .attachment.identity.modelId)
             | select(type == "string" and startswith("claude-"))' 2>/dev/null | head -n 1)
fi
# A brief resent after a mismatch usually follows a switch, and PostModelSwitch runs
# asynchronously: wait until the stored model is the routed one, at most 5 s (the hook
# timeout is 10 s). A thread that really stays on the wrong model (fork, cloud) pays the
# 5 s once, on that resend.
if [ -n "$route" ] && [ -z "$model_in" ] \
  && grep -qx "$(cksum <<<"$want $effort")" "$state/$sid.seen" 2>/dev/null; then
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    m=$(cat "$state/$sid.model" 2>/dev/null)
    [ -z "$m" ] || model=$m
    [[ "$model" == "$want"* ]] && break
    sleep 0.5
  done
  # A write that lands during the last wait still counts.
  m=$(cat "$state/$sid.model" 2>/dev/null)
  [ -z "$m" ] || model=$m
fi
# The live effort first: Claude Code hands the effective level to hooks as CLAUDE_EFFORT,
# and some events carry an effort object; CLAUDE_CODE_EFFORT_LEVEL is the launch value.
have_effort=${CLAUDE_EFFORT:-$effort_in}
have_effort=${have_effort:-$CLAUDE_CODE_EFFORT_LEVEL}
# No model known: the desktop app's SessionStart omits it, a prompt never carries it, and
# on a session's first prompt the transcript has no model entry yet. A thread's first
# prompt is its brief, so only the effort can be compared there. The app applies model
# and effort together at the start: a routed effort that took counts as a match.
if [ -z "$model" ]; then
  [ -n "$route" ] || exit 0
  [ "$have_effort" = "$effort" ] && { rm -f "$state/$sid.seen"; exit 0; }
  msg="routing check: the brief asks for $want at effort $effort, but this session's model is not known to the hook yet and its effort is ${have_effort:-unknown}, so the setting of this thread cannot be checked."
  jq -n --arg m "$msg" '{systemMessage: $m, hookSpecificOutput: {hookEventName: "UserPromptSubmit",
    additionalContext: ("Carry on with the task and name this in your report to the session that started you: " + $m)}}'
  exit 0
fi
# A Fable session asked for by name keeps Fable, at the table's effort for it.
[ -n "${fable_named-}" ] && [ "$(family "$model")" = 4 ] && want=$fable_id effort=high

want_f=$(family "$want") have_f=$(family "$model")
# The exact routed model, a suffix such as [1m] allowed. An unknown effort counts as a
# match except where xhigh is wanted: that one is asked about once.
if [[ "$model" == "$want"* ]]; then
  if [ "$have_effort" = "$effort" ]; then [ -z "$route" ] || rm -f "$state/$sid.seen"; exit 0; fi
  [ -n "$have_effort" ] || [ "$effort" = xhigh ] || exit 0
fi

now="session is on $model, effort ${have_effort:-unknown}"
if [ -n "$route" ]; then
  msg="routing check: the brief asks for $want at effort $effort, but this $now."
  # First time: stop before any work, so the starting session can switch this thread
  # (set_session_model / set_session_effort work on a thread it started, never on itself)
  # and send the brief again. Same mismatch after that resend: the switch did not take
  # (fork, cloud) or only half took, so carry on and report it. After that: silent, never
  # a loop. Counted per requested route, whatever setting the thread is on now.
  hash=$(cksum <<<"$want $effort")
  seen=$(grep -cx "$hash" "$state/$sid.seen" 2>/dev/null)
  echo "$hash" >> "$state/$sid.seen"
  case "${seen:-0}" in
    0) ctx="Routing mismatch: do not start the task and use no tools. Reply with exactly this one line, then end your turn: ROUTE-MISMATCH want=$want $effort have=$model ${have_effort:-unknown}. The session that started you switches your model and effort and sends the brief again." ;;
    1) ctx="The brief was sent again but this thread still runs on the wrong setting: carry on with the task and name the mismatch in your report. $msg" ;;
    *) exit 0 ;;
  esac
  jq -n --arg m "$msg" --arg c "$ctx" '{systemMessage: $m, hookSpecificOutput: {hookEventName: "UserPromptSubmit", additionalContext: $c}}'
  exit 0
elif [ "$have_f" -lt "$want_f" ] || { [ "$have_f" = "$want_f" ] && { [[ "$model" != "$want"* ]] || [ "$(level "$have_effort")" -lt "$(level "$effort")" ]; }; }; then
  msg="routing advice: this prompt fits $want at effort $effort (CLAUDE.md Model Routing); $now. Switch in the model menu if you want, no need to resend."
else
  msg="routing advice: this prompt fits $want at effort $effort (CLAUDE.md Model Routing); $now. A coordinating session hands it to a fresh thread with that model and effort and a Route line; otherwise switching down saves tokens."
fi
# The same advice once per session and state: a person who keeps the setting is not nagged.
hash=$(cksum <<<"$msg")
grep -qxF "$hash" "$state/$sid.advised" 2>/dev/null && exit 0
echo "$hash" >> "$state/$sid.advised"
jq -n --arg m "$msg" '{systemMessage: $m, hookSpecificOutput: {hookEventName: "UserPromptSubmit",
  additionalContext: ("Open your reply with this one line, then carry on with the work (the user may switch, do not wait): " + $m)}}'
