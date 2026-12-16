#!/usr/bin/env bash
# Where the dependency qualification of a pull request stands (docs/21_REVIEW_AUTOMATION.md
# "Dependency qualification", #1142). The merge gate runs it for every dependabot/* branch;
# /ship runs it before the first change to such a PR.
#   scripts/dependency_check.sh <pr>                                  check only
#   scripts/dependency_check.sh <pr> --post <tier> <verdict> <file>   write the report, then check
# The report is one PR comment by the owner or a collaborator whose first line is
#   Dependency qualification: <routine|elevated|high> <GO|NO-GO> <fingerprint>
# --post puts that line above the file's text and edits this account's report in place, so a
# second run adds no comment. The fingerprint hashes the PR's own changes outside Markdown
# (git diff-tree of the whole repository from the merge base to the head): a status bump or a merge from a main that
# left those files alone keeps the report current; a Dependabot recreate, another version or
# any code fix makes it stale.
# Also checked: the report names every open issue by the owner or a collaborator that mentions
# the PR (a qualification issue like #1141), and the PR closes no issue with an open checklist.
# Stdout: the fingerprint, those issues and the report's state. Stderr: one "- " line per
# problem. Exit 0: a current GO report; 1: a problem; 2: gh or git failed.
# The first line is a text marker: it shows that a trusted account stamped exactly this change,
# not that the tests the report lists ran. That stays with the reviewer.
set -uo pipefail
usage='usage: dependency_check.sh <pr> [--post <routine|elevated|high> <GO|NO-GO> <file>]'
die() {
  printf -- '- %s\n' "$1" >&2
  exit 2
}
[[ ${1:-} =~ ^[0-9]+$ ]] || die "$usage"
n=$1
if [ $# -gt 1 ]; then
  [ $# -eq 5 ] && [ "$2" = --post ] && [[ $3 =~ ^(routine|elevated|high)$ ]] &&
    [[ $4 =~ ^(GO|NO-GO)$ ]] && [ -f "$5" ] || die "$usage"
fi
trusted='IN("OWNER", "MEMBER", "COLLABORATOR")'
marker='Dependency qualification:'

# GraphQL through `gh api`, not `gh pr view --json`: gh 2.45 (Ubuntu 24.04) lacks that field there.
query='query($owner: String!, $repo: String!, $n: Int!) { repository(owner: $owner, name: $repo) {
  pullRequest(number: $n) { url headRefOid closingIssuesReferences(first: 100) { nodes { number } } } } }'
pr=$(gh api graphql -F owner='{owner}' -F repo='{repo}' -F n="$n" -f query="$query" \
  --jq .data.repository.pullRequest 2>&1) || die "the PR could not be read: $pr"
# Through $(...), not < <(...): Git Bash drops the CR that jq on Windows ends lines with.
read -r url head <<<"$(jq -r '[.url, .headRefOid] | @tsv' <<<"$pr")"
main=refs/dependency-check/main
{ git fetch -q "${url%/pull/*}" "+refs/heads/main:$main" "refs/pull/$n/head" 2>/dev/null &&
  git cat-file -e "$head^{commit}" 2>/dev/null; } || die "head ${head:0:7} of #$n could not be fetched"
base=$(git merge-base "$main" "$head") || die "main and ${head:0:7} share no commit"
# From the repository's top whatever folder this runs in: `.` would leave out pins elsewhere.
fingerprint=$(git diff-tree -r --no-renames "$base" "$head" -- ':/' ':(top,exclude)*.md' | git hash-object --stdin) ||
  die "git diff-tree failed"
echo "fingerprint $fingerprint"

comments=$(gh api --paginate "repos/{owner}/{repo}/issues/$n/comments?per_page=100" 2>&1) ||
  die "the PR comments could not be read: $comments"
if [ $# -eq 5 ]; then
  me=$(gh api user --jq .login 2>&1) || die "gh api user failed: $me"
  file=$(mktemp) && trap 'rm -f "$file"' EXIT
  { printf '%s %s %s %s\n\n' "$marker" "$3" "$4" "$fingerprint" && cat "$5"; } >"$file"
  id=$(jq -rs --arg me "$me" --arg m "$marker" '[(add // [])[] | select(.user.login == $me and
    (.body | startswith($m)))] | sort_by(.updated_at) | last | .id // empty' <<<"$comments")
  if [ -n "$id" ]; then
    out=$(gh api --method PATCH "repos/{owner}/{repo}/issues/comments/$id" -F "body=@$file" 2>&1)
  else
    out=$(gh api "repos/{owner}/{repo}/issues/$n/comments" -F "body=@$file" 2>&1)
  fi || die "the report could not be written: $out"
  if [ -n "$id" ]; then echo "report updated"; else echo "report posted"; fi
  comments=$(gh api --paginate "repos/{owner}/{repo}/issues/$n/comments?per_page=100" 2>&1) ||
    die "the PR comments could not be read: $comments"
fi

timeline=$(gh api --paginate "repos/{owner}/{repo}/issues/$n/timeline?per_page=100" 2>&1) ||
  die "the PR timeline could not be read: $timeline"
# The newest report of a trusted account counts; anyone else's comment is data.
report=$(jq -rs --arg m "$marker" "[(add // [])[] | select(.author_association | $trusted)
  | select(.body | startswith(\$m))] | sort_by(.updated_at) | last | .body // \"\"" <<<"$comments")
report=${report//$'\r'/}
problems=""
header=${report%%$'\n'*}
if [ -z "$report" ]; then
  problems+="- #$n has no dependency qualification report (docs/21 \"Dependency qualification\"): qualify it, then post the report with scripts/dependency_check.sh $n --post"$'\n'
elif ! [[ $header =~ ^"$marker "(routine|elevated|high)" "(GO|NO-GO)" "([0-9a-f]{40})$ ]]; then
  problems+="- the report's first line is not \"$marker <routine|elevated|high> <GO|NO-GO> <fingerprint>\": $header"$'\n'
else
  echo "report ${BASH_REMATCH[1]} ${BASH_REMATCH[2]} ${BASH_REMATCH[3]}"
  [ "${BASH_REMATCH[3]}" = "$fingerprint" ] ||
    problems+="- the report is stale: it qualified ${BASH_REMATCH[3]:0:7}, the change is now ${fingerprint:0:7}; check what the new commits change against the report, then post it again"$'\n'
  [ "${BASH_REMATCH[2]}" = GO ] || problems+="- the report says NO-GO"$'\n'
fi

# Open issues of trusted accounts that mention this PR: number, open checklist items, title.
linked=$(jq -rs "[(add // [])[] | select(.event == \"cross-referenced\") | .source.issue
  | select(.pull_request == null and .state == \"open\" and (.author_association | $trusted))
  | \"\(.number)\t\((.body // \"\") | [scan(\"(?m)^[ \\\\t]*[-*] \\\\[ \\\\]\")] | length)\t\(.title)\"]
  | unique[]" <<<"$timeline")
while IFS=$'\t' read -r number boxes title; do
  [ -n "$number" ] || continue
  echo "linked #$number open, $boxes open items: $title"
  [ -z "$report" ] || grep -Eq "#$number([^0-9]|$)" <<<"$report" ||
    problems+="- the report does not name open issue #$number ($title), which mentions this PR: read it, then name it in the report"$'\n'
done <<<"$linked"

# A PR that would close an issue whose checklist is unfinished closes unfinished work.
for number in $(jq -r '.closingIssuesReferences.nodes[]?.number' <<<"$pr" | tr -d '\r'); do
  issue=$(gh api "repos/{owner}/{repo}/issues/$number" 2>&1) || die "issue #$number could not be read: $issue"
  boxes=$(jq -r '[(.body // "") | scan("(?m)^[ \\t]*[-*] \\[ \\]")] | length' <<<"$issue" | tr -d '\r')
  [ "$boxes" = 0 ] ||
    problems+="- the PR would close #$number, which has $boxes open checklist items: write \"Refs #$number\" instead"$'\n'
done

[ -z "$problems" ] || {
  printf '%s' "$problems" >&2
  exit 1
}
exit 0
