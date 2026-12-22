#!/bin/bash
# Matt code review of one pull request, posted by the GitHub App codex-reviewer.
# Usage: review.sh <owner/repo> <pr number> <head sha> <base branch>
# Runs in a checkout of the repository (the action's workflow on a self-hosted runner).
# Runner-side config in $MATT_REVIEWER_HOME (default ~/.codex-review):
#   app.env (APP_ID, APP_SLUG), app-key.pem (0600).
# The reviewers run through `claude -p` (claude_review.py) with the Matt runner's contracts.
set -euo pipefail

repo=$1 pr=$2 head=$3 base=$4
here=$(cd "$(dirname "$0")" && pwd)
conf=${MATT_REVIEWER_HOME:-$HOME/.codex-review}
conf=${conf/#\~/$HOME}
status_context=codex-review
umask 077

export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
# shellcheck source=/dev/null
. "$conf/app.env" # APP_ID, APP_SLUG; the private key is app-key.pem (0600) next to it

b64url() { openssl base64 -A | tr '+/' '-_' | tr -d '='; }

# Installation token of the app for this repository, valid for one hour.
app_token() {
  local now header payload unsigned jwt installation
  now=$(date +%s)
  header=$(printf '{"alg":"RS256","typ":"JWT"}' | b64url)
  payload=$(printf '{"iat":%d,"exp":%d,"iss":"%s"}' $((now - 60)) $((now + 540)) "$APP_ID" | b64url)
  unsigned="$header.$payload"
  jwt="$unsigned.$(printf '%s' "$unsigned" | openssl dgst -sha256 -sign "$conf/app-key.pem" | b64url)"
  installation=$(curl -fsS -H "Authorization: Bearer $jwt" -H "Accept: application/vnd.github+json" \
    "https://api.github.com/repos/$repo/installation" | jq -r .id)
  curl -fsS -X POST -H "Authorization: Bearer $jwt" -H "Accept: application/vnd.github+json" \
    "https://api.github.com/app/installations/$installation/access_tokens" | jq -r .token
}

GH_TOKEN=$(app_token)
export GH_TOKEN GH_PROMPT_DISABLED=1 GH_PAGER=cat

post_status() { # state description
  gh api -X POST "repos/$repo/statuses/$head" -f state="$1" -f context="$status_context" \
    -f description="$2" >/dev/null
}
final_status=
status() { # state description; any state but pending is the run's final word
  [ "$1" = pending ] || final_status=1
  post_status "$1" "$2"
}
reviews_of_head() { # reviews.json: how many reviews of this head the app has published
  jq --arg me "$app_login" --arg h "$head" '[.[] | select(.user.login == $me and .commit_id == $h)] | length' "$1"
}
fetch_reviews() { gh api --paginate "repos/$repo/pulls/$pr/reviews?per_page=100" | jq -s add; }
# Publishes $run/payload.json once. GitHub can store the review and still answer 5xx or drop the connection,
# so an unclear failure first checks whether the review is there. 0: published, 1: refused (422), 2: unknown.
publish_review() {
  local try
  for try in 1 2; do
    gh api -X POST "repos/$repo/pulls/$pr/reviews" --input "$run/payload.json" >/dev/null 2>"$run/post.err" && return 0
    cat "$run/post.err" >&2
    if grep -q 'HTTP 422' "$run/post.err"; then return 1; fi
    sleep "${PUBLISH_CHECK_SECONDS:-10}"
    fetch_reviews >"$meta/after.json" || return 2
    if [ "$(reviews_of_head "$meta/after.json")" -gt "$(reviews_of_head "$meta/reviews.json")" ]; then return 0; fi
  done
  return 2
}

# Earlier rounds: the app's reviews and inline findings, with the author's replies under them.
app_login="${APP_SLUG}[bot]"
meta=$(mktemp -d)
trap 'rm -rf "$meta"' EXIT
fetch_reviews >"$meta/reviews.json"
gh api --paginate "repos/$repo/pulls/$pr/comments?per_page=100" | jq -s add >"$meta/comments.json"
# First comments of the resolved threads; without them every earlier thread counts as open.
# shellcheck disable=SC2016
gh api graphql --paginate -f owner="${repo%%/*}" -f name="${repo#*/}" -F pr="$pr" -f query='
  query($owner: String!, $name: String!, $pr: Int!, $endCursor: String) {
    repository(owner: $owner, name: $name) { pullRequest(number: $pr) {
      reviewThreads(first: 100, after: $endCursor) {
        pageInfo { hasNextPage endCursor } nodes { isResolved comments(first: 1) { nodes { databaseId } } } } } } }' \
  | jq -s '[.[].data.repository.pullRequest.reviewThreads.nodes[] | select(.isResolved) | .comments.nodes[0].databaseId]' \
  >"$meta/resolved.json" || echo '[]' >"$meta/resolved.json"
pending_reply=$(python3 "$here/matt_review.py" previous --comments "$meta/comments.json" --reviews "$meta/reviews.json" \
  --app "$app_login" --head "$head" --out "$meta/previous.md" --threads-out "$meta/threads.json" --resolved "$meta/resolved.json")
# A reply in a review thread re-runs the review only when it came after the app's last review of this head.
if [ "${EVENT_NAME:-pull_request}" = pull_request_review_comment ] && [ "$pending_reply" != reply ]; then
  echo "No reply after the last review of $head; nothing to do."
  exit 0
fi
# The reviewer and the author may keep disagreeing on one head: after three reviews of it a human decides.
if [ "$(reviews_of_head "$meta/reviews.json")" -ge 3 ]; then
  status failure "Спор по находкам на этом коммите: нужно решение человека"
  exit 0
fi

status pending "Matt review проверяет PR"
trap 'status error "Сбой ревью, см. лог workflow Matt PR Review" || true' ERR

# Permanent run directory: request, runner log, review.json and the posted payload stay for audit.
run="$conf/runs/${repo//\//_}-$pr-$head"
[ -e "$run" ] && mv "$run" "$run.prev-$(date +%s)"
mkdir -p "$run"
wt="$run/worktree"
# A crash the ERR trap does not see (an unbound variable) left the status pending. bash 3.2 (the runner's
# /bin/bash) even ends it with the trap's status and shows $? = 0 inside it, so only finished=1 marks a clean end.
finished=
cleanup() {
  local rc=$?
  git worktree remove --force "$wt" 2>/dev/null || true; git worktree prune 2>/dev/null || true; rm -rf "$meta"
  if [ "$finished" != 1 ]; then
    [ -n "$final_status" ] || status error "Сбой ревью, см. лог workflow Matt PR Review" || true
    [ "$rc" != 0 ] || rc=1
  fi
  exit "$rc"
}
trap cleanup EXIT

# Non-interactive fetch with the app token (git would wait for a password otherwise).
fetch() { GIT_TERMINAL_PROMPT=0 git -c credential.helper= -c 'credential.helper=!gh auth git-credential' fetch -q origin "$@"; }
fetch "$base" "$head" 2>/dev/null || fetch "$base"

if git diff --quiet "$(git merge-base "origin/$base" "$head")" "$head"; then
  jq -n --arg sha "$head" '{commit_id: $sha, event: "APPROVE", body: "## 🧾 Что\nЗамечаний нет: изменений в коде нет.\n\n## ✅ Проверка\nDiff с базовой веткой пустой."}' >"$run/payload.json"
  publish_review
  status success "Замечаний нет"
  finished=1
  exit 0
fi

# Tracked-clean worktree pinned to the PR head.
git worktree add --detach -q "$wt" "$head"

# A repeat round: the commit of the app's last review; the same head means a round on the author's replies.
last=$(jq -r --arg me "$app_login" '[.[] | select(.user.login == $me and .commit_id != null)] | last | .commit_id // empty' "$meta/reviews.json")
same_head=()
if [ -n "$last" ] && [ "$last" = "$head" ]; then
  same_head=(--same-head)
elif [ -z "$last" ] || ! git merge-base --is-ancestor "$last" "$head" 2>/dev/null; then
  last=""
fi
cp "$meta/previous.md" "$run/previous.md"

# Spec: the orchestrator task named by the branch or the PR body; none means a -nospec review.
gh pr view "$pr" -R "$repo" --json headRefName,body >"$run/pr.json"
key=$(python3 -c 'import json,sys; sys.path.insert(0, sys.argv[1]); import matt_review as m
pr = json.load(open(sys.argv[2])); print(m.task_key(pr["headRefName"], pr["body"]) or "")' "$here" "$run/pr.json")
if [ -n "$key" ] && ! bb orchestrator task show "$key" >"$run/spec.txt" 2>"$run/spec.err"; then
  rm -f "$run/spec.txt"
fi

merge_base=$(git merge-base "origin/$base" "$head")
python3 "$here/matt_review.py" request --cwd "$wt" --base "$base" --base-ref "$merge_base" --repo "$repo" --pr "$pr" \
  --key "$key" --spec-file "$run/spec.txt" --previous-file "$run/previous.md" --threads-file "$meta/threads.json" --last "$last" \
  ${same_head[@]+"${same_head[@]}"} --out "$run/request.json"

python3 "$here/claude_review.py" --request-file "$run/request.json" --output-dir "$run" \
  >"$run/runner.log" 2>&1 || true
if [ ! -f "$run/review.json" ]; then
  status error "Matt review не выдал отчёт: $(tail -c 100 "$run/runner.log" | tr '\n' ' ')"
  exit 1
fi

# A run that finished after a newer push must not publish a review of the old head.
current=$(gh api "repos/$repo/pulls/$pr" --jq .head.sha)
if [ "$current" != "$head" ]; then
  status error "Ревью устарело: в PR уже новый push"
  finished=1
  exit 0
fi

read -r outcome count reason < <(python3 "$here/matt_review.py" publish --report "$run/review.json" \
  --head "$head" --out "$run/payload.json")
case "$outcome" in
  approve)
    publish_review
    status success "Замечаний нет"
    ;;
  changes)
    # GitHub refuses inline comments on lines outside the diff; then all findings go to the body.
    published=0
    publish_review || published=$?
    if [ "$published" = 1 ]; then
      python3 "$here/matt_review.py" publish --report "$run/review.json" --head "$head" \
        --out "$run/payload.json" --body-only >/dev/null
      publish_review
    elif [ "$published" != 0 ]; then
      status error "GitHub не подтвердил публикацию ревью"
      exit 1
    fi
    status failure "Замечаний: $count"
    ;;
  *)
    status error "Ревью не завершено: ${reason:0:120}"
    exit 1
    ;;
esac
finished=1
