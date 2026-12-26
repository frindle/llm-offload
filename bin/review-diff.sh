#!/bin/bash
# First-pass review of a real change, dispatched to a local model via the queue.
#
#   review-diff.sh                     # working tree vs HEAD
#   review-diff.sh HEAD~3              # against a ref
#   review-diff.sh main...feature      # a branch's changes
#   review-diff.sh --commit <sha>      # ONE commit's own change
#   review-diff.sh --pr 42             # a GitHub PR
#   review-diff.sh --pr 42 --post      # ... then wait, and post ONE summary comment + a 'local-review' status
#                                      # (run it in a checkout of the PR's repo; GH_REPO overrides the repo)
#
# Env: MODEL (default qwen3-coder-30b-ctx64k:latest), HOST (default: darkbloom, the queue's Darkbloom lane), REVIEW_WAIT
# (seconds --post waits for the review, default 3600).
#
# Claude review before GitHub remains the gate -- this is triage that runs first
# and costs nothing, not a replacement for it (standing policy, Review-Bench-v5).
set -uo pipefail
MODEL="${MODEL:-qwen3-coder-30b-ctx64k:latest}"
# The lane keyword, not Ingen's URL: the queue (in the container) maps it to its Darkbloom lane, primes the model and
# counts the row for the BloomGauge control. A loopback URL from local.json meant the container itself (2026-12-23).
HOST="${HOST:-darkbloom}"
POST=0
[ "${*: -1}" = "--post" ] && { POST=1; set -- "${@:1:$#-1}"; }
OUT="${OUT:-$(mktemp -d /tmp/review-XXXXXX)}"
mkdir -p "$OUT"
# BASE/SEND_REPO: the runner reads the checkout as "after this change", so hand it over only when it IS that code
BASE=""; SEND_REPO=0; PR_SHA=""

if [ "${1:-}" = "--pr" ]; then
  PR="${2:?--pr needs a number}"
  # a repo can opt out in .local-review.json ({"enabled": false})
  [ "$(python3 -c 'import json,os,sys; p=sys.argv[1]; print(json.load(open(p)).get("enabled", True) if os.path.exists(p) else True)' \
    "$(git rev-parse --show-toplevel)/.local-review.json" 2>/dev/null)" = "False" ] && { echo "local review disabled for this repo"; exit 0; }
  # pin the head sha now: the review can run for an hour and a later push must not inherit its verdict
  read -r PR_SHA BASE < <(gh pr view "$PR" --json headRefOid,baseRefOid -q '.headRefOid + " " + .baseRefOid') || { echo "gh pr view failed"; exit 1; }
  gh pr diff "$PR" > "$OUT/change.diff" || { echo "gh pr diff failed"; exit 1; }
  [ "$(git rev-parse HEAD 2>/dev/null)" = "$PR_SHA" ] && SEND_REPO=1
  INTENT="$(gh pr view "$PR" --json title,body -q '.title + "\n\n" + .body' 2>/dev/null | head -c 1500)"
elif [ "${1:-}" = "--commit" ]; then
  # Review ONE commit's own change. Added 2026-08-31 after this script silently
  # produced 12 useless dispatches: a bare `review-diff.sh <sha>` runs
  # `git diff <sha>`, which is the WORKING TREE vs that sha -- a huge cumulative
  # diff, not that commit -- and every job got HEAD's commit message as its
  # intent regardless of what was being reviewed. Both bugs were invisible until
  # I dumped the enqueued task.json files and saw all 12 share one intent line.
  SHA="${2:?--commit needs a sha}"
  git diff "${SHA}^" "$SHA" > "$OUT/change.diff" || { echo "bad sha $SHA"; exit 1; }
  BASE="${SHA}^"; [ "$(git rev-parse HEAD)" = "$(git rev-parse "$SHA")" ] && SEND_REPO=1
  INTENT="$(git log -1 --pretty=%B "$SHA" 2>/dev/null | head -c 1500)"
else
  REF="${1:-}"
  if [ -n "$REF" ]; then
    git diff "$REF" > "$OUT/change.diff"
    SEND_REPO=1; git rev-parse --verify -q "$REF^{commit}" >/dev/null && BASE="$REF"
    # the intent must describe the diff being reviewed, not whatever HEAD says
    INTENT="$(git log --pretty=%B "$REF"..HEAD 2>/dev/null | head -c 1500)"
    [ -n "$INTENT" ] || INTENT="Cumulative changes since $REF."
  else
    git diff HEAD > "$OUT/change.diff"
    SEND_REPO=1; BASE=HEAD
    INTENT="$(git log -1 --pretty=%B 2>/dev/null | head -c 1500)"
  fi
fi

[ -s "$OUT/change.diff" ] || { echo "empty diff -- nothing to review"; exit 0; }
LINES=$(grep -cE '^[+-][^+-]' "$OUT/change.diff" || true)
echo "reviewing $LINES changed line(s) -> $OUT"

# repo lets the reviewer read definitions outside the hunks; the repo's own rules and the promoted config come with it
python3 - "$OUT" "$INTENT" "$(git rev-parse --show-toplevel 2>/dev/null)" "$SEND_REPO" "$BASE" <<'PY'
import json,sys,pathlib,importlib.util
out,intent,repo,send,base=sys.argv[1:6]
g=importlib.util.spec_from_file_location("g",pathlib.Path.home()/"bin"/"gate-on-complete.py")
x=importlib.util.module_from_spec(g); g.loader.exec_module(x)   # review_extras only; main() is not run
extra=x.review_extras(repo)   # rules/config come from the repo either way
rules=extra.pop("_rules","")
pathlib.Path(out,"task.json").write_text(json.dumps({
  "mode":"review","diff":str(pathlib.Path(out,"change.diff")),
  "intent":intent.strip() or "No stated intent.",
  "context":"Real change under review. Report only defects this change introduces."+(f"\n\nRepo rules:\n{rules}" if rules else ""),
  **({"repo":repo,"base":base} if send=="1" else {}),**extra},indent=2))
PY

if python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import queue_config as q; sys.exit(0 if q.queue_is_remote() else 1)' "$HOME/bin"; then
  # remote queue: upload the task (its diff ships with it), then wait for and unpack the result into $OUT
  python3 ~/bin/review_remote.py "$OUT" "$MODEL" "$HOST" "review-$(basename "$OUT")" "$([ "$POST" = 1 ] && echo "${REVIEW_WAIT:-3600}" || echo 0)" \
    || { echo "remote review failed; nothing to wait for"; exit 1; }
else
  python3 ~/bin/ollama-queue.py enqueue --model "$MODEL" --host "$HOST" \
    --num-ctx 32768 --cwd "$OUT" --task-file "$OUT/task.json" \
    --runner ~/bin/code-review-agent.py --label "review:$(basename "$OUT")" || { echo "enqueue failed; nothing to wait for"; exit 1; }
fi

if [ "$POST" = 1 ] && [ -n "${PR:-}" ]; then
  # bounded wait for run.json (written last); report.md or skipped.json alone = the runner exited early
  for _ in $(seq 1 $(( ${REVIEW_WAIT:-3600} / 10 ))); do
    [ -s "$OUT/run.json" ] || [ -s "$OUT/skipped.json" ] && break
    [ -s "$OUT/report.md" ] && { sleep 30; break; }   # grace: report.md lands just before run.json
    sleep 10
  done
  [ -s "$OUT/run.json" ] || { echo "no run.json (see $OUT/report.md or skipped.json); nothing posted"; [ -s "$OUT/report.md" ] || [ -s "$OUT/skipped.json" ]; exit $?; }
  REPO="${GH_REPO:-$(gh repo view --json nameWithOwner -q .nameWithOwner)}"
  python3 ~/bin/review-post.py "$OUT" "$REPO" "$PR" "$PR_SHA"
  exit $?
fi
echo
echo "when it completes:  cat $OUT/report.md"
