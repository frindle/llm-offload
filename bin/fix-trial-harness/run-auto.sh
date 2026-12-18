#!/bin/bash
# Setup A: today's lane, unchanged. mini-auto writes its mode-auto spec from the ci-triage description ($BRIEF), then
# mini-swe-runner.py (a copy of ~/bin in $FT/ofbin) diagnoses, writes its own test and fixes, with the model on the held lane.
# The runner works in $OUT/work; its changes are applied back to $WT for the grader (which drops test/config files).
. "$(dirname "$0")/lib.sh"
ln -sfn "$FT/ofbin" "$HOME/bin"
export MINI_RUNS=$OUT/runs MINI_BIN=$FT/venv/mini/bin/mini DARKBLOOM_LANE_FROM_ENV=1 DARKBLOOM_BASE_URL=$LANE_URL DARKBLOOM_API_KEY=$LANE_TOKEN
export MSWEA_CONFIGURED=true MSWEA_SILENT_STARTUP=1 MSWEA_COST_TRACKING=ignore_errors MSWEA_GLOBAL_CONFIG_DIR=$OUT/mswea-config
PY=$REAL_HOME/venv314/bin/python
cp -a "$WT" "$OUT/base" && mkdir -p "$OUT/work"
"$PY" "$HOME/bin/mini-auto" new --worktree "$OUT/base" --name auto --desc-file "$BRIEF" > "$OUT/auto-new.log" 2>&1 || { tail -5 "$OUT/auto-new.log"; finish_stats 0 0; exit 0; }
WT=$OUT/work "$FT/bin/confine.sh" "$PY" "$HOME/bin/mini-swe-runner.py" --model "$MODEL" --host "$LANE_URL" --num-ctx 32768 \
  --cwd "$OUT/work" --task-file "$MINI_RUNS/auto/spec.json" > "$OUT/runner.log" 2>&1
echo "runner_rc=$?"; grep -a "^RESULT" "$OUT/runner.log" | tail -1 | cut -c1-400
D=$(ls "$MINI_RUNS"/auto/DIAGNOSIS.md "$OUT"/work/DIAGNOSIS.md 2>/dev/null | head -1)
[ -n "$D" ] && echo "DIAGNOSIS: $(grep -v '^\s*$' "$D" | grep -vi '^#' | head -3 | tr '\n' ' ' | cut -c1-400)"
if [ -d "$OUT/work/.git" ]; then
  git -C "$OUT/work" add -A -- . ':!node_modules' ':!.venv' ':!TASK*.md' ':!DIAGNOSIS.md' ':!REVIEW*.md' ':!verify.sh' 2>/dev/null
  git -C "$OUT/work" diff --cached --binary HEAD > "$OUT/auto.diff"
  [ -s "$OUT/auto.diff" ] && git -C "$WT" apply --whitespace=nowarn "$OUT/auto.diff" && echo "applied $(grep -c '^diff --git' "$OUT/auto.diff") file(s)"
fi
finish_stats "$(grep -ac 'mini-runner\] step' "$OUT/runner.log")" 0; exit 0
