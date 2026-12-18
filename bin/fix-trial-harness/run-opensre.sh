#!/bin/bash
# diagnosis only: extra env LOG (failing CI log). Writes $OUT/diagnosis.md
. "$(dirname "$0")/lib.sh"
: "${LOG:?LOG required}"; LOG=$(readlink -f "$LOG")
export OPENSRE_NO_TELEMETRY=1 OPENSRE_ANALYTICS_DISABLED=1 OPENSRE_SENTRY_DISABLED=1 OPENSRE_PROMPT_LOG_DISABLED=1 NO_COLOR=1
export LLM_PROVIDER=custom-openai CUSTOM_OPENAI_BASE_URL=$LANE_URL CUSTOM_OPENAI_API_KEY=$LANE_TOKEN CUSTOM_OPENAI_MODEL=$MODEL
cd "$WT"
PROMPT="Diagnose the root cause of the failing CI run in the attached log. Reply in markdown: summary, root cause, suggested fix. Task context: $(cat "$BRIEF")"
"$FT/bin/confine.sh" "$FT/opensre/opensre/opensre" --yes ask --ephemeral -i "$LOG" "$PROMPT" > "$OUT/diagnosis.md" 2> "$OUT/transcript.err"
cp "$OUT/diagnosis.md" "$OUT/transcript.md"
finish_stats 1 0; exit 0
