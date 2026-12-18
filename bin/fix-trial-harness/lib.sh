# common prelude; source from run-*.sh
export PATH=$HOME/fixtrial/sys/usr/bin:$HOME/fixtrial/sys/bin:$HOME/.local/bin:$HOME/.local/node22/bin:$PATH
export REAL_HOME=$HOME; FT=$HOME/fixtrial
: "${WT:?WT required}" "${BRIEF:?BRIEF required}" "${LANE_URL:?}" "${LANE_TOKEN:?}" "${OUT:?}"
MODEL=${MODEL:-lane}; MAX_TURNS=${MAX_TURNS:-40}
mkdir -p "$OUT"; OUT=$(cd "$OUT" && pwd); WT=$(cd "$WT" && pwd); BRIEF=$(readlink -f "$BRIEF")
export WT OUT BRIEF LANE_URL LANE_TOKEN MODEL MAX_TURNS
T0=$(date +%s)
# telemetry/network-hygiene common to all
export DO_NOT_TRACK=1 LITELLM_LOCAL_MODEL_COST_MAP=True LITELLM_TELEMETRY=False
export HOME=$OUT/home; mkdir -p "$HOME" "$OUT/tmp"
finish_stats() { # $1=turns $2=tool_calls
  printf '{"turns":%s,"tool_calls":%s,"wall_s":%s}\n' "${1:-0}" "${2:-0}" "$(( $(date +%s) - T0 ))" > "$OUT/stats.json"; }
