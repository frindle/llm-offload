#!/bin/bash
. "$(dirname "$0")/lib.sh"
export MSWEA_CONFIGURED=true MSWEA_SILENT_STARTUP=1 MSWEA_COST_TRACKING=ignore_errors MSWEA_GLOBAL_CONFIG_DIR=$OUT/mswea-config
export OPENAI_API_KEY=$LANE_TOKEN
cd "$WT"
"$FT/bin/confine.sh" "$FT/venv/mini/bin/mini" --yolo -m "openai/$MODEL" -t "$(cat "$BRIEF")" \
  -c mini.yaml -c agent.step_limit="$MAX_TURNS" -c agent.cost_limit=0 \
  -c model.model_kwargs.api_base="$LANE_URL" -c model.model_kwargs.api_key="$LANE_TOKEN" \
  -o "$OUT/transcript.json" > "$OUT/transcript.log" 2>&1
python3 - "$OUT/transcript.json" > "$OUT/.n" <<'PY'
import json,sys
try: m=json.load(open(sys.argv[1]))["messages"]
except Exception: m=[]
a=[x for x in m if x.get("role")=="assistant"]
print(len(a), sum(len(x.get("tool_calls") or x.get("extra",{}).get("actions") or []) for x in a))
PY
finish_stats $(cat "$OUT/.n"); exit 0
