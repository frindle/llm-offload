#!/bin/bash
. "$(dirname "$0")/lib.sh"
export AIDER_ANALYTICS_DISABLE=1 OPENAI_API_KEY=$LANE_TOKEN OPENAI_API_BASE=$LANE_URL
# pre-seed a fresh model-metadata cache so aider never fetches it from github
mkdir -p "$HOME/.aider/caches"; echo "{\"_\":{}}" > "$HOME/.aider/caches/model_prices_and_context_window.json"
cd "$WT"; echo '.aider*' >> "$(git rev-parse --git-path info/exclude)" 2>/dev/null
# aider is a single-message run (--message-file); MAX_TURNS has no equivalent
"$FT/bin/confine.sh" "$FT/venv/aider/bin/aider" --yes-always --no-auto-commits --no-analytics --no-check-update \
  --no-show-release-notes --no-show-model-warnings --no-detect-urls --no-gitignore --no-pretty --no-stream \
  --model "openai/$MODEL" --openai-api-base "$LANE_URL" --openai-api-key "$LANE_TOKEN" \
  --chat-history-file "$OUT/transcript.md" --llm-history-file "$OUT/transcript.llm" --input-history-file "$OUT/.in" \
  --message-file "$BRIEF" > "$OUT/transcript.log" 2>&1
finish_stats "$(grep -c '^TO LLM' "$OUT/transcript.llm" 2>/dev/null)" "$(grep -c '^<<<<<<< SEARCH' "$OUT/transcript.md" 2>/dev/null)"; exit 0
