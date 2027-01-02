#!/usr/bin/env bash
# Push the data commit at HEAD, even if the branch moved while we were fetching.
#
# Usage: push-data-commit.sh <pathspec>...   (the paths this refresh owns)
#
# The dev refreshes run for 30-60 minutes, and the hourly "Sync dev with main"
# rewrites the same PNGs in that window. `git pull --rebase` cannot merge two
# binary files, so the refresh used to fail and throw its data away. Instead,
# put our owned paths, whole, on top of the new branch tip. Whole matters: a
# manifest from one run with PNGs from another is the #137 desync.
set -euo pipefail

[ $# -gt 0 ] || { echo "usage: $0 <pathspec>..." >&2; exit 2; }

branch=$(git rev-parse --abbrev-ref HEAD)
ours=$(git rev-parse HEAD)
message=$(git log -1 --format=%B "$ours")

for attempt in 1 2 3 4 5; do
  if git push origin "HEAD:refs/heads/$branch"; then exit 0; fi
  echo "push failed (attempt $attempt): re-applying our data on the new $branch"
  git fetch origin "$branch"
  git reset --hard FETCH_HEAD
  git restore --source="$ours" --staged --worktree -- "$@"
  if git diff --staged --quiet; then
    echo "$branch already has this data."
    exit 0
  fi
  git commit -m "$message"
done

echo "::error::could not push the data commit to $branch after 5 attempts"
exit 1
