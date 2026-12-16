#!/usr/bin/env bash
# Runs one paper bot tick every INTERVAL seconds for about 5h45m, committing state after each tick.
# Usage: loop.sh <folder> <interval_seconds> <command...>
set -u
DIR="$1"; INTERVAL="$2"; shift 2
BRANCH="${GITHUB_REF_NAME:-main}"
RUN_SECONDS=${LOOP_RUN_SECONDS:-20700}
START=$(date +%s)
END=$((START + RUN_SECONDS))
git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"

sync_remote() {
  for i in 1 2 3 4 5; do
    git fetch -q origin "$BRANCH" || { sleep 5; continue; }
    if git rebase -q "origin/$BRANCH"; then return 0; fi
    git rebase --abort 2>/dev/null || true
    sleep 5
  done
  echo "sync_remote: could not sync with origin/$BRANCH"
  return 1
}

commit_state() {
  git add -A -- "$DIR"
  if git diff --cached --quiet; then echo "no state change to commit"; return 0; fi
  git commit -q -m "$DIR tick $(date -u +%Y-%m-%dT%H:%M:%SZ)" || return 1
  for i in 1 2 3 4 5 6; do
    if git pull -q --rebase origin "$BRANCH" && git push -q origin "HEAD:$BRANCH"; then
      echo "committed $(git rev-parse --short HEAD)"
      return 0
    fi
    git rebase --abort 2>/dev/null || true
    sleep $((i * 3))
  done
  echo "commit_state: push failed after retries; will retry next tick"
  return 1
}

tick=0; ok=0
while :; do
  tick=$((tick + 1))
  t0=$(date +%s)
  echo "::group::tick $tick at $(date -u +%H:%M:%SZ)"
  sync_remote || true
  ( cd "$DIR" && timeout 600 "$@" )
  rc=$?
  if [ $rc -eq 0 ]; then
    ok=$((ok + 1))
    commit_state || true
  else
    # throw away partial writes from the failed tick
    git checkout -q HEAD -- "$DIR" 2>/dev/null || true
    git clean -fdq -- "$DIR" 2>/dev/null || true
    echo "tick $tick failed (exit $rc); loop continues"
  fi
  echo "::endgroup::"
  now=$(date +%s)
  next=$((t0 + INTERVAL))
  # stop if the next tick would start after the run window
  if [ $next -ge $END ]; then break; fi
  if [ $next -gt $now ]; then sleep $((next - now)); fi
done
echo "done: $ok/$tick ticks succeeded"
[ "$ok" -gt 0 ]
