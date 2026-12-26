#!/bin/bash
. "$(dirname "$0")/lib.sh"
PORT=$((30000 + RANDOM % 9000))
# THINK=off: the chat template's thinking switch (Darkbloom honours it for Qwen-family models); MAX_THINKING_TOKENS=0 so
# Claude Code asks for no thinking budget either
X=""; [ "$THINK" = off ] && X=", chat_template_kwargs: {enable_thinking: false}" && export MAX_THINKING_TOKENS=0
# GLM-5.3 and MiMo-V2 model cards (generation_config.json) sample at 1.0 / 0.95; exo's defaults are 0.7 / 1.0 when unsent
case "${MODEL,,}" in   # queue ids are lower case
  *glm-5.3*) X="$X, temperature: 1.0, top_p: 0.95" ;;
  *qwen3.8-flash-next*) [ "$THINK" = off ] || X="$X, temperature: 1.0, top_p: 0.95" ;;   # exo fills in its card's top_k 20, and its thinking-off values
  *mimo-v2*) X="$X, temperature: 0.6" ;;   # the exo REAP25 3-bit quant: its card's --temp 0.6; at 1.0 it broke 3/8 long-prompt tool calls (12-21)
esac
# GLM-5.3's template thinks at "max" (~2,750 tokens on a trivial prompt, ~80 s a turn) unless the body has a top-level
# reasoning_effort (low|high) or enable_thinking; exo ignores chat_template_kwargs
case "${MODEL,,}" in *mimo-v2*) [ "$THINK" = off ] && X="$X, extra_body: {enable_thinking: false}" ;; esac   # MiMo has no effort level, only on/off
case "${MODEL,,}" in *glm-5.3*) case "$THINK" in off) X="$X, extra_body: {enable_thinking: false}" ;; low) X="$X, extra_body: {reasoning_effort: low}" ;; *) X="$X, extra_body: {reasoning_effort: high}" ;; esac ;; esac
# Qwen3.8's template takes xhigh (its default, what the card recommends for agent work), medium or low
case "${MODEL,,}" in *qwen3.8-flash-next*) case "$THINK" in off) X="$X, extra_body: {enable_thinking: false}" ;; low) X="$X, extra_body: {reasoning_effort: low}" ;; esac ;; esac
cat > "$OUT/litellm.yaml" <<YAML
model_list:
  - model_name: "*"
    litellm_params: {model: "openai/$MODEL", api_base: "$LANE_URL", api_key: "os.environ/LANE_TOKEN"$X}
  - model_name: "$MODEL"
    litellm_params: {model: "openai/$MODEL", api_base: "$LANE_URL", api_key: "os.environ/LANE_TOKEN"$X}
  - model_name: "claude-*"
    litellm_params: {model: "openai/$MODEL", api_base: "$LANE_URL", api_key: "os.environ/LANE_TOKEN"$X}
litellm_settings: {telemetry: false, drop_params: true, num_retries: 0}
general_settings: {disable_spend_logs: true, disable_error_logs: true}
YAML
export LITELLM_USE_CHAT_COMPLETIONS_URL_FOR_ANTHROPIC_MESSAGES=1  # else litellm uses /v1/responses for openai/
export LITELLM_MASTER_KEY=sk-local-$RANDOM$RANDOM$RANDOM$RANDOM  # local-only proxy key
"$FT/venv/claude_lite/bin/litellm" --config "$OUT/litellm.yaml" --host 127.0.0.1 --port $PORT > "$OUT/litellm.log" 2>&1 &
LP=$!; trap 'kill $LP 2>/dev/null' EXIT
for i in $(seq 300); do curl -sf -o /dev/null http://127.0.0.1:$PORT/health/liveliness && OK=1 && break; sleep 1; done
[ "$OK" = 1 ] || { echo "litellm failed to start in 300s" >&2; finish_stats 0 0; exit 1; }
export ANTHROPIC_BASE_URL=http://127.0.0.1:$PORT ANTHROPIC_AUTH_TOKEN=$LITELLM_MASTER_KEY ANTHROPIC_API_KEY=$LITELLM_MASTER_KEY
export ANTHROPIC_MODEL=$MODEL ANTHROPIC_DEFAULT_HAIKU_MODEL=$MODEL ANTHROPIC_DEFAULT_SONNET_MODEL=$MODEL \
  ANTHROPIC_DEFAULT_OPUS_MODEL=$MODEL ANTHROPIC_SMALL_FAST_MODEL=$MODEL CLAUDE_CODE_SUBAGENT_MODEL=$MODEL
export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 DISABLE_TELEMETRY=1 DISABLE_ERROR_REPORTING=1 DISABLE_AUTOUPDATER=1 \
  DISABLE_BUG_COMMAND=1 CLAUDE_CONFIG_DIR=$OUT/cc TMPDIR=/tmp
# Darkbloom 502/503 capacity spells outlast the default retries (~3 min, then the run dies mid-fix); ride out ~10 min
export CLAUDE_CODE_MAX_RETRIES=20
mkdir -p "$CLAUDE_CONFIG_DIR"
cd "$WT"
# DIAG_ONLY=1 (fix-trial run --diagnose): read and run only; fix-trial still rejects any diff (a shell can write too)
TOOLS="Bash Edit Write Read Glob Grep"; DENY="WebFetch WebSearch"
[ "$DIAG_ONLY" = 1 ] && TOOLS="Bash Read Glob Grep" && DENY="WebFetch WebSearch Edit Write MultiEdit NotebookEdit"
# --bare: no CLAUDE.md/AGENTS.md discovery, hooks, keychain/OAuth. Writes confined by confine.sh (bwrap unusable here).
"$FT/bin/confine.sh" "$FT/npm/node_modules/.bin/claude" --bare -p "$(cat "$BRIEF")" --max-turns "$MAX_TURNS" \
  --output-format stream-json --verbose --no-session-persistence --permission-mode acceptEdits \
  --allowedTools $TOOLS --disallowedTools $DENY \
  > "$OUT/transcript.jsonl" 2> "$OUT/transcript.err"
python3 - "$OUT/transcript.jsonl" > "$OUT/.n" <<'PY'
import json,sys
a=t=0
for l in open(sys.argv[1]):
    try: e=json.loads(l)
    except Exception: continue
    if e.get("type")=="assistant":
        a+=1; t+=sum(1 for c in e["message"].get("content",[]) if c.get("type")=="tool_use")
    if e.get("type")=="result" and e.get("result"):
        sys.stderr.write(str(e["result"])[-3000:]+"\n")   # into harness.log, where fix-trial reads the DONE:/DIAGNOSIS: line
print(a,t)
PY
finish_stats $(cat "$OUT/.n"); exit 0
