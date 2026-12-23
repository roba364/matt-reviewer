#!/bin/bash
# Fails when a PR commit is not authored and committed by the repository owner:
# a squash merge turns every other author into a Co-authored-by trailer.
# Reads them through compare: the job token has contents: read, and pulls/N/commits needs more.
set -euo pipefail
repo=$1 base=$2 head=$3 owner=${1%%/*}
bad=$(gh api "repos/$repo/compare/$base...$head" --paginate --jq ".commits[]
  | select(.author.login != \"$owner\" or (.committer.login != \"$owner\" and .committer.login != \"web-flow\"))
  | \"\(.sha[0:7]) \(.commit.author.name) <\(.commit.author.email)>\"")
[ -z "$bad" ] && exit 0
echo "::error::Commits not authored by $owner; a squash merge would add Co-authored-by:"
echo "$bad"
echo "Rewrite them with the $owner identity (git commit --amend --reset-author, or a rebase with it) and force-push."
exit 1
