#!/bin/bash
. "$(dirname "$0")/lib.sh"
# the lane token reaches aider by env only, never argv (ps on the sandbox)
export AIDER_ANALYTICS_DISABLE=1 OPENAI_API_KEY=$LANE_TOKEN OPENAI_API_BASE=$LANE_URL
# pre-seed a fresh model-metadata cache so aider never fetches it from github
mkdir -p "$HOME/.aider/caches"; echo "{\"_\":{}}" > "$HOME/.aider/caches/model_prices_and_context_window.json"
START=$PWD; cd "$WT"; echo '.aider*' >> "$(git rev-parse --git-path info/exclude)" 2>/dev/null
# the files the brief names go in up front (editable ones as chat files, frozen tests read-only): no repo map;
# whole-file edits; the frozen check is aider's test command, re-run after every edit with its output fed back
ADD=(); while IFS= read -r f; do [ -n "$f" ] && ADD+=("$f"); done < <(python3 "$(dirname "$0")/agentless.py" --files)
while IFS= read -r f; do [ -n "$f" ] && ADD+=(--read "$f"); done < <(python3 "$(dirname "$0")/agentless.py" --read)
# whole-file edits only while every chat file is small: resell-tracker's emailParse.ts is ~1500 lines (~25k tokens), and a
# whole rewrite of it sat 10+ minutes in one answer (c7-G); bigger files get aider's search/replace format instead
FMT=whole; while IFS= read -r f; do [ -f "$f" ] && [ "$(wc -l < "$f")" -gt 400 ] && FMT=diff; done < <(python3 "$(dirname "$0")/agentless.py" --files)
# the wider regress suite joins aider's test command, less the failures the untouched copy already has: a fix that breaks
# other tests comes back to aider as a failed test run (c7-G passed the check by breaking 2 emailKind tests)
AL="$(dirname "$0")/agentless.py"; (cd "$START" && python3 "$AL" --regress-base) > "$OUT/regress.base"
TEST="cd '$START' && $CHECK && python3 '$AL' --regress-new '$OUT/regress.base'"
# room for a thinking model to finish reasoning and still write the edit (as H's 32k): with the lane's default, qwen3.6 on c1-G
# spent 5 minutes thinking and sent back an empty answer, which aider reads as a token limit and stops
printf -- '- name: aider/extra_params\n  extra_params:\n    max_tokens: 32768\n' > "$OUT/model-settings.yml"
# aider is a single-message run (--message-file); MAX_TURNS has no equivalent
"$FT/bin/confine.sh" "$FT/venv/aider/bin/aider" --yes-always --no-auto-commits --no-analytics --no-check-update \
  --no-show-release-notes --no-show-model-warnings --no-detect-urls --no-gitignore --no-pretty --no-stream \
  --model "openai/$MODEL" --model-settings-file "$OUT/model-settings.yml" \
  --edit-format "$FMT" --map-tokens 0 --test-cmd "$TEST" --auto-test \
  --chat-history-file "$OUT/transcript.md" --llm-history-file "$OUT/transcript.llm" --input-history-file "$OUT/.in" \
  --message-file "$BRIEF" "${ADD[@]}" > "$OUT/transcript.log" 2>&1
finish_stats "$(grep -c '^TO LLM' "$OUT/transcript.llm" 2>/dev/null)" "$(grep -c '^Applied edit to' "$OUT/transcript.log" 2>/dev/null)"; exit 0
