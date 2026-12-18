#!/bin/bash
. "$(dirname "$0")/lib.sh"
# no CLI telemetry exists; LMNR/OTEL tracing is off unless LMNR_PROJECT_API_KEY/OTEL_* set -> unset them. Banner/update-check off.
unset LMNR_PROJECT_API_KEY LMNR_BASE_URL OTEL_EXPORTER_OTLP_ENDPOINT OTEL_EXPORTER_OTLP_TRACES_ENDPOINT
export OPENHANDS_SUPPRESS_BANNER=1 OPENHANDS_PERSISTENCE_DIR=$OUT/home/.openhands OH_DISABLE_TELEMETRY=1 PYTHONWARNINGS=ignore
export LLM_MODEL=openai/$MODEL LLM_BASE_URL=$LANE_URL LLM_API_KEY=$LANE_TOKEN
cd "$WT"
"$FT/bin/confine.sh" "$FT/venv/openhands/bin/python" "$FT/bin/oh_main.py" --headless --json --override-with-envs --always-approve \
  --exit-without-confirmation -f "$BRIEF" > "$OUT/transcript.jsonl" 2> "$OUT/transcript.err"
finish_stats "$(grep -c '"ActionEvent"' "$OUT/transcript.jsonl")" "$(grep -c '"kind": *"ActionEvent"' "$OUT/transcript.jsonl")"; exit 0
