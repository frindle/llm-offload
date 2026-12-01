#!/bin/bash
# Tests for darkbloom-boot-start with launchctl, sysctl, curl and sleep stubbed on PATH (runs anywhere: no launchd,
# no Darkbloom, nothing started). Usage: bash test-darkbloom-boot-start.sh [path/to/darkbloom-boot-start.sh]
set -u
SCRIPT=${1:-$(cd "$(dirname "$0")" && pwd)/darkbloom-boot-start.sh}
pass=0; fail=0
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
mkdir -p "$T/stub"

cat >"$T/stub/launchctl" <<'EOF'
#!/bin/bash
# state files in $STUB: state, last, prov_word, wd_word, loaded (0/1), kick_rc; cluster service: cl_state, cl_last,
# cl_word, cl_loaded, boot_rc
CL=io.darkbloom.cluster-service.abc123
case "$1" in
  print-disabled)
    printf 'disabled services = {\n\t\t"io.darkbloom.provider" => %s\n\t\t"io.darkbloom.watchdog" => %s\n' \
      "$(cat "$STUB/prov_word")" "$(cat "$STUB/wd_word")"
    printf '\t\t"%s" => %s\n\t}\n' "$CL" "$(cat "$STUB/cl_word")" ;;
  print)
    case "$2" in
      */$CL) p=cl_; job=$CL ;;
      */io.darkbloom.provider) p=; job=io.darkbloom.provider ;;
      *) echo "unexpected launchctl $*" >>"$STUB/unexpected"; exit 113 ;;
    esac
    [ "$(cat "$STUB/${p}loaded")" = 1 ] || { echo 'Bad request.' >&2; exit 113; }
    printf 'gui/501/%s = {\n\tactive count = 0\n\tstate = %s\n\tprogram = /x/darkbloom\n' "$job" "$(cat "$STUB/${p}state")"
    printf '\trequirements = {\n\t\tstate = active\n\t}\n'
    l=$(cat "$STUB/${p}last"); [ -n "$l" ] && printf '\tlast exit code = %s\n' "$l"
    printf '}\n' ;;
  kickstart) echo "$2" >>"$STUB/kicks"; exit "$(cat "$STUB/kick_rc")" ;;
  bootstrap) echo "$2 $3" >>"$STUB/boots"; exit "$(cat "$STUB/boot_rc")" ;;
  *) echo "unexpected launchctl $*" >>"$STUB/unexpected" ;;
esac
EOF
cat >"$T/stub/plutil" <<'EOF'
#!/bin/bash
# plutil -extract KEY raw -o - FILE (the only form the script uses)
[ "$1 $3 $4 $5" = "-extract raw -o -" ] || { echo "unexpected plutil $*" >>"$STUB/unexpected"; exit 1; }
python3 - "$2" "$6" <<'PY'
import json, sys
try:
    d = json.load(open(sys.argv[2]))
    for k in sys.argv[1].split('.'):
        d = d[k]
except Exception:
    sys.exit(1)
print(('true' if d else 'false') if isinstance(d, bool) else d)
PY
EOF
cat >"$T/stub/sysctl" <<'EOF'
#!/bin/bash
echo "{ sec = $(( $(date +%s) - $(cat "$STUB/uptime") )), usec = 1 } Mon Nov  9 13:49:24 2026"
EOF
cat >"$T/stub/curl" <<'EOF'
#!/bin/bash
for a in "$@"; do case "$a" in http://*) echo "$a" >>"$STUB/curls" ;; esac; done
printf '%s' "$(cat "$STUB/http")"
EOF
cat >"$T/stub/sleep" <<'EOF'
#!/bin/bash
n=$(( $(cat "$STUB/sleeps" 2>/dev/null || echo 0) + 1 )); echo "$n" >"$STUB/sleeps"
m=$(cat "$STUB/mount_after"); [ "$m" -ge 0 ] && [ "$n" -ge "$m" ] && mkdir -p "$STUB/cache" "$STUB/darkbloom-cluster-models"
a=$(cat "$STUB/status_after"); [ "$a" -ge 0 ] && [ "$n" -ge "$a" ] && cp "$STUB/status_late" "$STUB/status.json"
exit 0
EOF
chmod +x "$T/stub/"*

# setup NAME key=value ...: a fresh stub state with defaults (the 2026-11-09 boot), then the overrides
setup() {
  S="$T/$1"; shift; mkdir -p "$S"
  echo 'not running' >"$S/state"; echo 1 >"$S/last"; echo enabled >"$S/prov_word"; echo enabled >"$S/wd_word"
  echo 1 >"$S/loaded"; echo 0 >"$S/kick_rc"; echo 180 >"$S/uptime"; echo 401 >"$S/http"; echo -1 >"$S/mount_after"
  echo 'not running' >"$S/cl_state"; echo 1 >"$S/cl_last"; echo enabled >"$S/cl_word"; echo 1 >"$S/cl_loaded"
  echo 0 >"$S/boot_rc"; echo -1 >"$S/status_after"; mkdir -p "$S/agents"
  mkdir -p "$S/cache" "$S/darkbloom-cluster-models"; touch "$S/cache/models--x"
  printf "model_cache_directory = '%s'\nauto_restart = true\n" "$S/cache" >"$S/provider.toml"
  for kv in "$@"; do k=${kv%%=*}; v=${kv#*=}
    case "$k" in
      nocache) rm -rf "$S/cache" ;;
      nostore) rm -rf "$S/darkbloom-cluster-models" ;;
      cluster) touch "$S/agents/io.darkbloom.cluster-service.abc123.plist" ;;
      status) printf '%s\n' "$v" >"$S/status.json" ;;
      *) printf '%s\n' "$v" >"$S/$k" ;;
    esac
  done
}
run() {  # run [ENV=val ...]: runs the script against $S, output in $OUT
  OUT=$(env STUB="$S" PATH="$T/stub:$PATH" DARKBLOOM_TOML="$S/provider.toml" WAIT_S=60 GRACE_S=0 POLL_S=5 \
        PORT_WAIT_S=10 CLUSTER_WAIT_S=10 DARKBLOOM_AGENTS_DIR="$S/agents" CLUSTER_STATUS="$S/status.json" \
        DARKBLOOM_LOCAL_JSON="$S/local.json" \
        "$@" bash "$SCRIPT" 2>&1); RC=$?
}
kicks() { [ -f "$S/kicks" ] && wc -l <"$S/kicks" | tr -d ' ' || echo 0; }
boots() { [ -f "$S/boots" ] && wc -l <"$S/boots" | tr -d ' ' || echo 0; }
RUNNING='{"serving":true,"child":{"running":true,"pair":"serving (first request in 0.22 s)","lastEnd":"exit 0"}}'
DOWN='{"serving":true,"child":{"running":false,"lastEnd":"exit 1"}}'
IDLE='{"serving":false,"child":{"running":false,"lastEnd":"exit 0"}}'
CLK=io.darkbloom.cluster-service.abc123
check() { if eval "$2"; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: $1"; echo "  output: $OUT"; fi; }

setup boot_failed; run
check "failed boot start (exit 1, not running, cache readable): one kickstart" '[ "$(kicks)" = 1 ] && grep -qE "^gui/[0-9]+/io\.darkbloom\.provider$" "$S/kicks"'
check "  ...and it reports the port answering" 'printf "%s" "$OUT" | grep -q "answers on :8000 (http 401)"'
check "  ...exit 0" '[ "$RC" = 0 ]'

setup running state=running; run
check "provider already running: no kickstart" '[ "$(kicks)" = 0 ] && printf "%s" "$OUT" | grep -q "is running"'

setup disabled prov_word=disabled; run
check "provider disabled (a darkbloom stop): no kickstart" '[ "$(kicks)" = 0 ] && printf "%s" "$OUT" | grep -q "disabled (stopped on purpose)"'

setup disabled_old prov_word=true; run
check "provider disabled, older print-disabled wording (true): no kickstart" '[ "$(kicks)" = 0 ]'

setup clean last=0; run
check "last exit 0 (clean stop): no kickstart" '[ "$(kicks)" = 0 ] && printf "%s" "$OUT" | grep -q "clean stop"'

setup never last=; run
check "never exited (no last exit line), not running: kickstart" '[ "$(kicks)" = 1 ]'

setup late uptime=7200; run
check "booted 2 h ago (agent reloaded later): no kickstart, nothing waited" '[ "$(kicks)" = 0 ] && printf "%s" "$OUT" | grep -q "not a boot start" && [ ! -f "$S/sleeps" ]'

setup unloaded loaded=0; run
check "provider job not loaded: no kickstart" '[ "$(kicks)" = 0 ] && printf "%s" "$OUT" | grep -q "not loaded"'

setup nodrive nocache=1; run
check "drive never mounts: gives up after WAIT_S, no kickstart" '[ "$(kicks)" = 0 ] && printf "%s" "$OUT" | grep -q "still not readable after 60s" && [ "$RC" = 0 ]'

setup latemount nocache=1 mount_after=3; run
check "drive mounts after 3 polls: then one kickstart" '[ "$(kicks)" = 1 ] && printf "%s" "$OUT" | grep -q "readable after 15s"'

setup dry; run DRY_RUN=1
check "DRY_RUN: says it would, no kickstart" '[ "$(kicks)" = 0 ] && printf "%s" "$OUT" | grep -q "DRY_RUN: would kickstart"'

setup wdoff wd_word=disabled; run
check "watchdog disabled: logged as a note, provider still started, watchdog left alone" \
  '[ "$(kicks)" = 1 ] && printf "%s" "$OUT" | grep -q "watchdog (io.darkbloom.watchdog) is disabled" && [ ! -f "$S/unexpected" ]'

setup kickfail kick_rc=5; run
check "kickstart fails: logged, exit 0" 'printf "%s" "$OUT" | grep -q "kickstart failed rc=5" && [ "$RC" = 0 ]'

setup noport http=000; run
check "port never answers: says the watchdog and BloomGauge take over, exit 0" '[ "$(kicks)" = 1 ] && printf "%s" "$OUT" | grep -q "did not answer within 10s" && [ "$RC" = 0 ]'

setup port8001; printf '{"base_url": "http://127.0.0.1:8001/v1", "port": 8001}\n' >"$S/local.json"; run
check "local.json says port 8001 (the M5 Ultra): polls and reports :8001" \
  'grep -qx "http://127.0.0.1:8001/v1/models" "$S/curls" && printf "%s" "$OUT" | grep -q "answers on :8001 (http 401)"'

setup portenv; printf '{"port": 8001}\n' >"$S/local.json"; run DARKBLOOM_PORT=8123
check "DARKBLOOM_PORT overrides local.json" 'grep -qx "http://127.0.0.1:8123/v1/models" "$S/curls"'

setup portbad; printf '{"port": "x"}\n' >"$S/local.json"; run
check "garbled local.json port: falls back to 8000" 'grep -qx "http://127.0.0.1:8000/v1/models" "$S/curls"'

setup notoml; rm -f "$S/provider.toml"; run DARKBLOOM_TOML="$S/none.toml" HOME="$S/home"
check "no provider.toml: falls back to Darkbloom's default ~/.cache/huggingface/hub (absent here): no kickstart" \
  '[ "$(kicks)" = 0 ] && printf "%s" "$OUT" | grep -q "$S/home/.cache/huggingface/hub still not readable"'

setup nested; run
check "nested 'state = active' lines don't read as the job state" '[ "$(kicks)" = 1 ]'

# ---- cluster mode (an io.darkbloom.cluster-service.*.plist is installed) ----
setup cl_running cluster=1 cl_state=running status="$RUNNING"; run
check "cluster service running, part running: nothing started, part logged" \
  '[ "$(kicks)" = 0 ] && [ "$(boots)" = 0 ] && printf "%s" "$OUT" | grep -q "$CLK is running" && printf "%s" "$OUT" | grep -q "cluster part is running after 0s (pair: serving"'
check "  ...the solo provider (not running, last exit 1) is not started and no watchdog note" \
  '! printf "%s" "$OUT" | grep -q "io.darkbloom.provider" && ! printf "%s" "$OUT" | grep -q "watchdog"'

setup cl_failed cluster=1 status="$DOWN" status_after=2 status_late="$RUNNING"; run
check "cluster service failed at boot (exit 1): one kickstart of the cluster service, never the provider" \
  '[ "$(kicks)" = 1 ] && grep -qE "^gui/[0-9]+/$CLK$" "$S/kicks"'
check "  ...then waits for this boot's status to show the part running" 'printf "%s" "$OUT" | grep -q "cluster part is running after 5s"'

setup cl_clean_serving cluster=1 cl_last=0 status="$DOWN"; run
check "cluster service ended 0 but its status says serving: kickstart" '[ "$(kicks)" = 1 ]'

setup cl_clean_idle cluster=1 cl_last=0 status="$IDLE"; run
check "cluster service ended 0 and not serving (stopped on purpose): no kickstart" \
  '[ "$(kicks)" = 0 ] && printf "%s" "$OUT" | grep -q "not serving: not started"'

setup cl_clean_nostatus cluster=1 cl_last=0; run
check "cluster service ended 0, no status file: no kickstart" '[ "$(kicks)" = 0 ]'

setup cl_disabled cluster=1 cl_word=disabled status="$DOWN"; run
check "cluster service disabled: not started, not loaded" \
  '[ "$(kicks)" = 0 ] && [ "$(boots)" = 0 ] && printf "%s" "$OUT" | grep -q "$CLK is disabled (stopped on purpose)"'

setup cl_unloaded cluster=1 cl_loaded=0 status="$RUNNING"; run
check "cluster service enabled but not loaded: bootstrapped once from its plist" \
  '[ "$(boots)" = 1 ] && grep -q "$S/agents/$CLK.plist" "$S/boots" && [ "$(kicks)" = 0 ]'

setup cl_bootfail cluster=1 cl_loaded=0 boot_rc=5; run
check "bootstrap fails: logged, exit 0" 'printf "%s" "$OUT" | grep -q "bootstrap failed rc=5" && [ "$RC" = 0 ]'

setup cl_latestore cluster=1 nostore=1 mount_after=3 status="$RUNNING"; run
check "cluster store appears after 3 polls (drive mounts): then started" \
  '[ "$(kicks)" = 1 ] && printf "%s" "$OUT" | grep -q "cluster model store $S/darkbloom-cluster-models readable after 15s"'

setup cl_nostore cluster=1 nostore=1 status="$DOWN"; run
check "cluster store never readable: gives up after WAIT_S, nothing started" \
  '[ "$(kicks)" = 0 ] && [ "$(boots)" = 0 ] && printf "%s" "$OUT" | grep -q "still not readable after 60s (drive not mounted or locked): the cluster not started" && [ "$RC" = 0 ]'

setup cl_stale cluster=1 cl_state=running status="$RUNNING"; touch -t 202001010000 "$S/status.json"; run
check "a status file from before the boot does not count as running" \
  'printf "%s" "$OUT" | grep -q "no cluster status written since boot after 10s"'

setup cl_down cluster=1 cl_state=running status="$DOWN"; run
check "part still down after CLUSTER_WAIT_S: logged with its last end, nothing more done" \
  '[ "$(kicks)" = 0 ] && printf "%s" "$OUT" | grep -q "not running after 10s (serving=true, last end: exit 1)"'

setup cl_dry cluster=1 status="$DOWN"; run DRY_RUN=1
check "cluster DRY_RUN: says it would, nothing started, no status wait (only the grace sleep)" \
  '[ "$(kicks)" = 0 ] && printf "%s" "$OUT" | grep -q "DRY_RUN: would kickstart $CLK" && [ "$(cat "$S/sleeps")" = 1 ]'

setup cl_late cluster=1 uptime=7200 status="$DOWN"; run
check "cluster, booted 2 h ago: nothing done" '[ "$(kicks)" = 0 ] && printf "%s" "$OUT" | grep -q "not a boot start"'

setup cl_notoml cluster=1 status="$RUNNING"; rm -f "$S/provider.toml"; mkdir -p "$S/home/.cache/huggingface/darkbloom-cluster-models"
run DARKBLOOM_TOML="$S/none.toml" HOME="$S/home"
check "cluster with no model_cache_directory (the M5 Ultra): store under ~/.cache/huggingface, started" \
  '[ "$(kicks)" = 1 ] && ! printf "%s" "$OUT" | grep -q "not readable"'

check "no launchctl/plutil call other than the expected ones in any case" '! ls "$T"/*/unexpected >/dev/null 2>&1'

echo "darkbloom-boot-start: $pass passed, $fail failed"
[ "$fail" = 0 ]
