#!/usr/bin/env bash
# PreToolUse gate for `gh pr merge`, `gh stack merge` and the REST merge over `gh api`
# (CLAUDE.md §6 "Merging a PR into main", /done step 7b).
# It guards against a forgotten step, not against a session that tries to get around it.
# Allowlist, not a parser: a command that mentions `gh pr merge` passes only in this form,
#   gh pr merge <number> --merge --match-head-commit <full sha> [--delete-branch]
# and a `gh api` command that names a merge endpoint or mutation only as the REST merge
# (#1274: cloud sessions refuse GraphQL, which `gh pr merge` uses), its words in any order,
#   gh api -X PUT repos/{owner}/{repo}/pulls/<number>/merge -f sha=<full sha> -f merge_method=merge
# (--method for -X; -F, --field or --raw-field for -f). GitHub answers 409 when sha is no
# longer the PR's head, as --match-head-commit makes gh refuse it.
# Each is checked in the directory the command runs in (the hook input's cwd), where gh
# resolves the PR too. A cd in front is refused: it could select another repository.
# so a wrapped call (if, command, env, a subshell, bash -c), another strategy, --auto, a
# branch name or a mention in a commit message or search is blocked with the form to use.
# --match-head-commit makes gh refuse the merge once the head moves after this check.
# Then, on that head commit of a PR into main:
#   1. every check has finished and passed (success, skipped or neutral),
#   2. the branch contains origin/main, or merging origin/main into it changes no file: a PR
#      stacked on one that merged since lacks only that merge commit (done.md 7c),
#   3. the status version is higher than main's; exempt only chore/readme-weekly-* whose
#      changes are all generated (README.md, .github/assets/*.svg, png-sources.json),
#   4. a review is clean: the Codex state comment names this head without open findings,
#      or a comment by the owner or a collaborator opens with "Merge gate: <full head sha>"
#      (relaying completed independent review and its review-loop triage decision),
#   5. on a dependabot/* branch, scripts/dependency_check.sh passes: a current GO report of
#      the dependency qualification (docs/21 "Dependency qualification").
# settings.json sets onFailure "block", so a timeout or a crash of this script blocks too.
# Not checkable here: that /ponytail-review ran, green evals, the xhigh rule. Those stay
# with /done and CLAUDE.md.
# Detection ignores case (PowerShell finds GH as gh); the allowed form does not.
# Every read of the gate goes over REST (`gh api`), as scripts/pr_checks.py does, so a cloud
# session can pass it.
# shortcut: gh aliases, quoting tricks and a GraphQL query read from a file are not caught;
# upgrade if a session ever merges that way.
input=$(cat)
# Cheap prefilter first: this runs before every shell command.
grep -qi 'merge' <<<"$input" || exit 0
block() {
  printf 'Merge gate (.claude/hooks/merge_gate.sh) blocked the merge:\n%s\n' "$1" >&2
  exit 2
}
command -v jq >/dev/null || block "- jq is missing, so the gate cannot read the command"
cmd=$(jq -r '.tool_input.command // empty' <<<"$input")
cmd=${cmd//$'\r'/} # jq on Windows writes CRLF, also inside a multi-line command
# A line continuation must not hide the words from the check.
continuation=$'\\\n'
cmd=${cmd//$'`\n'/ } # PowerShell's line continuation is a backtick
joined=${cmd//"$continuation"/ }
# Flags may stand between gh, pr and merge (gh -R owner/repo pr merge, gh pr -R x merge),
# but no command separator; merge counts only as a word of its own (not --json mergeable).
pr_merge='gh(\.exe)?[^;&|[:cntrl:]]*[[:space:]](pr|stack)[[:space:]]([^;&|[:cntrl:]]*[[:space:]])?merge([[:space:]]|$)'
# A REST merge endpoint (/merge, /merges, /merge-upstream) or a GraphQL merge mutation after
# `gh api`; not `--jq .mergeable` and not a "Merge gate:" comment.
api_merge='gh(\.exe)?[^;&|[:cntrl:]]*[[:space:]]api[[:space:]][^;&|[:cntrl:]]*(/merge|mergepullrequest|mergebranch|automerge|enqueuepullrequest)'
grep -Eqi "$pr_merge" <<<"$joined" || grep -Eqi "$api_merge" <<<"$joined" || exit 0
form='^[[:space:]]*gh pr merge ([0-9]+) --merge --match-head-commit ([0-9a-f]{40})( --delete-branch)?[[:space:]]*$'
# GitHub refuses `gh pr merge` for a PR in a native stack. `gh stack merge <pr>` merges all
# of the stack up to that PR, so it passes only for the bottom one: the base check below.
# shortcut: gh stack merge takes no head commit, so a push right after this check would
# merge unchecked; upgrade when it gets a pin.
stack_form='^[[:space:]]*gh stack merge ([0-9]+) --merge --yes[[:space:]]*$'
# The REST merge: sets target and want, or fails. One line of plain words only (no quote,
# separator, newline or variable), so the words read are the words that run.
rest_merge() {
  local plain='^[ A-Za-z0-9_./{}=:-]+$' method="" path="" sha="" how="" i=2 t
  [[ $cmd =~ $plain ]] || return 1
  read -ra t <<<"$cmd"
  [ "${t[0]} ${t[1]}" = "gh api" ] || return 1
  while ((i < ${#t[@]})); do
    case ${t[i]} in
      -X | --method)
        [ -z "$method" ] || return 1
        method=${t[i + 1]}
        ;;
      -f | -F | --field | --raw-field)
        case ${t[i + 1]} in
          sha=*)
            [ -z "$sha" ] || return 1
            sha=${t[i + 1]#sha=}
            ;;
          merge_method=*)
            [ -z "$how" ] || return 1
            how=${t[i + 1]#merge_method=}
            ;;
          *) return 1 ;; # commit_title and the like: not needed, and spaces need quotes
        esac
        ;;
      repos/*)
        [ -z "$path" ] || return 1
        path=${t[i]}
        ((i -= 1))
        ;;
      *) return 1 ;; # --input, -H, --hostname and the like change what is sent, or where
    esac
    ((i += 2))
  done
  [ "$method" = PUT ] && [ "$how" = merge ] && [[ $sha =~ ^[0-9a-f]{40}$ ]] || return 1
  [[ $path =~ ^repos/\{owner\}/\{repo\}/pulls/([0-9]+)/merge$ ]] || return 1
  target=${BASH_REMATCH[1]}
  want=$sha
}
if [[ $cmd =~ $stack_form ]]; then
  target=${BASH_REMATCH[1]}
  want=""
elif [[ $cmd =~ $form ]]; then
  target=${BASH_REMATCH[1]}
  want=${BASH_REMATCH[2]}
elif ! rest_merge; then
  block "- the gate takes only: gh pr merge <number> --merge --match-head-commit <full head sha> (--delete-branch after it is allowed), or for a PR in a native stack: gh stack merge <number> --merge --yes, or where GraphQL is refused: gh api -X PUT repos/{owner}/{repo}/pulls/<number>/merge -f sha=<full head sha> -f merge_method=merge, run in the repository's folder. A cd in front, a wrapped call, another merge strategy and --auto are refused; text or a search that mentions the command goes into a file or reads \`gh pr merg[e]\`"
fi

dir=$(jq -r '.cwd // empty' <<<"$input")
cd "${dir:-$(dirname "$0")/../..}" || block "- the folder the command runs in was not found: $dir"
# {owner}/{repo} is the repository gh resolves in this folder, as `gh pr merge` would.
pr=$(gh api "repos/{owner}/{repo}/pulls/$target" 2>&1) || block "- the PR could not be read: $pr"
# Through $(...), not < <(...): Git Bash drops the CR that jq on Windows ends lines with.
read -r n url head branch base <<<"$(jq -r '[.number, .html_url, .head.sha, .head.ref, .base.ref] | @tsv' <<<"$pr")"
# The repository gh picked (its default can differ from origin), taken from the PR's URL.
repo=${url%/pull/*}
[ "$base" = main ] || block "- the PR targets $base, the gate only merges into main"
[ -z "$want" ] || [ "$head" = "$want" ] || block "- the PR's head is ${head:0:7}, the command names ${want:0:7}: check the new head first"
fail=""

# Every item of a listing as one JSON line each, page by page: --paginate can stop after the
# first page without an error behind the cloud proxy (scripts/pr_checks.py). $2 is the list
# in a page ("." for a page that is the list), $3 what to keep of an item. Past ten full
# pages it fails: a newer review or check on page eleven must not go unread.
pages() {
  local p out sep='?' all=""
  [[ $1 != *\?* ]] || sep='&'
  for p in 1 2 3 4 5 6 7 8 9 10; do
    out=$(gh api "$1${sep}per_page=100&page=$p" 2>&1) || {
      printf '%s' "$out"
      return 1
    }
    all+=$(jq -c "$2[] | $3" <<<"$out")$'\n' || return 1
    (($(jq "$2 | length" <<<"$out") == 100)) || {
      printf '%s' "$all"
      return 0
    }
  done
  printf 'more than 1000 items, the gate reads ten pages of 100'
  return 1
}

# A check that ran twice on one head counts by its newest run, the one with the higher id: a
# cancelled run can finish after the run that replaced it, and a queued rerun is newer than
# both. A check is keyed by its workflow and job name, by its app and name outside Actions.
# A workflow's newest run on the head (higher id) that is not completed counts as pending, also
# before its check runs exist: a queued rerun must not leave the old green check standing.
# The combined status lists the newest status per context already, 30 to a page by default.
runs=$(pages "repos/{owner}/{repo}/commits/$head/check-runs?filter=all" .check_runs \
  '{id, name, status, conclusion, suite: .check_suite.id, app: .app.slug}') ||
  block "- the check runs could not be read: $runs"
flows=$(pages "repos/{owner}/{repo}/actions/runs?head_sha=$head" .workflow_runs \
  '{flow: .name, suite: .check_suite_id, wid: .id, wstatus: .status}') ||
  block "- the workflow runs could not be read: $flows"
statuses=$(pages "repos/{owner}/{repo}/commits/$head/status" .statuses '{context, state}') ||
  block "- the commit statuses could not be read: $statuses"
checks=$(jq -rs '(map(select(.flow)) | map({key: "\(.suite)", value: .flow}) | from_entries) as $flow
  | [(map(select(.id)) | map(.key = "\($flow["\(.suite)"] // .app // "app") / \(.name)")
      | group_by(.key) | map(max_by(.id))[]
      | {key, result: (if .status == "completed" then .conclusion else .status end)}),
     (map(select(.flow)) | group_by(.flow) | map(max_by(.wid))[] | select(.wstatus != "completed")
      | {key: "\(.flow) (workflow run)", result: .wstatus}),
     (.[] | select(.context) | {key: .context, result: .state})]
  | if length == 0 then "no check reported yet"
    else .[] | select(.result | IN("success", "skipped", "neutral") | not) | "\(.key): \(.result)" end' \
  <<<"$runs$flows$statuses") || block "${fail}- the CI summary could not be computed"
[ -z "$checks" ] || fail+="- CI is not green on ${head:0:7}: ${checks//$'\n'/, }"$'\n'

main=refs/merge-gate/main
if git fetch -q "$repo" "+refs/heads/main:$main" "refs/pull/$n/head" 2>/dev/null && git cat-file -e "$head^{commit}" 2>/dev/null; then
  # A stacked PR whose predecessor merged lacks only main's merge commit, and its tree is
  # what GitHub's merge gives: the same tree CI and the review saw. merge-tree needs git
  # 2.38; an older git prints nothing, and the branch counts as behind.
  { git merge-base --is-ancestor "$main" "$head" ||
    [ "$(git merge-tree --write-tree "$main" "$head" 2>/dev/null)" = "$(git rev-parse "$head^{tree}")" ]; } ||
    fail+="- the branch is behind main: merge origin/main into it, then get CI and the review on the new head"$'\n'
  generated='^(README\.md|\.github/assets/[^/]+\.svg|\.github/assets/png-sources\.json)$'
  # --no-renames, as scripts/ci_changes.py: a file moved onto README.md must list its old path
  # too. A diff that fails is a block, not an exemption.
  exempt=""
  if [[ $branch == chore/readme-weekly-* ]]; then
    if changed=$(git diff --no-renames --name-only "$main...$head"); then
      grep -Evq "$generated" <<<"$changed" || exempt=1
    else
      fail+="- the changed files of ${head:0:7} could not be listed, so the weekly README exemption is unchecked"$'\n'
    fi
  fi
  if [ -z "$exempt" ]; then
    # Only the header line that scripts/status_bump.py writes ("> Status: <date> · ... · Status
    # version: x.y.z"), never the same words elsewhere in the file.
    v() { git show "$1:docs/01_STATUS.md" 2>/dev/null | tr -d '\r' |
      sed -nE '/^> Status: /{s/.*Status version: ([0-9.]+)$/\1/p;q;}'; }
    m=$(v "$main")
    b=$(v "$head")
    # Exactly three numbers, compared as numbers: 2.7.00 is no bump over 2.7.0, 2.7.0.1 no version.
    num() { [[ $1 =~ ^([0-9]+)\.([0-9]+)\.([0-9]+)$ ]] &&
      echo "$((10#${BASH_REMATCH[1]})) $((10#${BASH_REMATCH[2]})) $((10#${BASH_REMATCH[3]}))"; }
    read -r m1 m2 m3 <<<"$(num "$m")"
    read -r b1 b2 b3 <<<"$(num "$b")"
    { [ -n "$m3" ] && [ -n "$b3" ] && ((b1 > m1 || (b1 == m1 && (b2 > m2 || (b2 == m2 && b3 > m3))))); } ||
      fail+="- the status is not bumped ($m on main, ${b:-none} on ${head:0:7}): run scripts/status_bump.py, commit, push"$'\n'
  fi
else
  fail+="- head ${head:0:7} could not be fetched, so the sync with main and the status bump are unchecked"$'\n'
fi

comments=$(pages "repos/{owner}/{repo}/issues/$n/comments" . '{user: {login: .user.login}, author_association, created_at, updated_at, body}') ||
  block "${fail}- the PR comments could not be read: $comments"
# Codex's newest state decides, unless a "Merge gate:" comment came after it. A clean review
# can leave the findings fields null ("Didn't find any major issues", PR #353 on d7caa9d), so
# only true counts as open findings.
clean=$(jq -rs --arg h "$head" '
  . as $c
  | ([$c[] | select(.user.login == "chatgpt-codex-connector[bot]")
      | {t: .updated_at, s: (.body | capture("codex-review-state:v1 (?<s>\\{.*\\}) -->").s
          | (try fromjson catch {}) | .code_review)}]
    | sort_by(.t) | last // {t: "", s: {}}) as $codex
  | ($codex.s | .commit_sha == $h and .status == "completed" and .has_unresolved_findings != true)
  or ([$c[] | select(.author_association | IN("OWNER", "MEMBER", "COLLABORATOR"))
      | select(.created_at > $codex.t and (.body | test("^Merge gate: " + $h + "([^0-9a-f]|$)")))]
    | length > 0)' <<<"$comments")
[ "$clean" = true ] ||
  fail+="- no clean review on ${head:0:7}: wait for the required independent reviewer on this head, or relay a completed independent review and its review-loop triage decision in a comment that opens with \"Merge gate: $head\" (the full sha); self-review cannot replace it"$'\n'

# 5. A Dependabot PR needs a current GO report of its dependency qualification (#1142).
if [[ $branch == dependabot/* ]]; then
  dep=$(bash "$(git rev-parse --show-toplevel 2>/dev/null || pwd)/scripts/dependency_check.sh" "$n" 2>&1 >/dev/null) ||
    fail+="${dep:-- scripts/dependency_check.sh failed without a reason}"$'\n'
fi

[ -z "$fail" ] || block "$fail"
exit 0
