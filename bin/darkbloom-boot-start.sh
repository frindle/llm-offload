#!/bin/bash
# darkbloom-boot-start.sh: at login, start Darkbloom (the two-Mac cluster, or else the solo provider) once its model
# folder is readable.
#
# Why (2026-11-09): the provider's launch agent (io.darkbloom.provider: RunAtLoad, KeepAlive off) starts at login.
# After the 13:49 restart it started at 13:52:20, before the encrypted NVMe-Models drive had mounted, found no models
# ("Failed to read cache directory ... No models selected.") and quit with exit 1. Nothing retried it: Darkbloom's
# own watchdog (io.darkbloom.watchdog, restarts after 300 s down) had been left disabled in launchd since the
# 12:50 update.
#
# 2026-11-30: the M4 Max leads a two-Mac cluster with the M5 Ultra. The cluster service
# (io.darkbloom.cluster-service.<id>: RunAtLoad, KeepAlive on a failed exit) replaces the solo provider and its
# watchdog, which stay disabled. Its model store is darkbloom-cluster-models beside the model cache (same volume:
# /Volumes/NVMe-Models on the M4 Max, ~/.cache/huggingface on a Mac with no cache configured).
#
# What it does, once per login (its own launch agent com.example.darkbloom-boot-start, RunAtLoad, no KeepAlive), and
# only when the Mac booted under MAX_UPTIME_S ago (a later reload of this agent never starts Darkbloom by surprise):
#
# Cluster mode (an io.darkbloom.cluster-service.*.plist is installed):
#   1. waits for the cluster model store to be readable (the drive mounted and unlocked), up to WAIT_S;
#   2. gives the service GRACE_S to come up by itself;
#   3. leaves a disabled service alone (stopped on purpose); loads an enabled service launchd did not load; starts a
#      loaded one that is not running when it last failed or its last status says it should be serving
#      (a clean end with serving off is left alone);
#   4. waits up to CLUSTER_WAIT_S for this boot's status to show this Mac's part running and logs what it saw.
#      The service retries the part itself (every 30 s at most, up to 10 min while the other Mac is away).
# Solo mode (no cluster service):
#   1. waits for the model cache directory (provider.toml's model_cache_directory) to be readable, up to WAIT_S;
#   2. gives the provider GRACE_S to come up by itself;
#   3. kickstarts io.darkbloom.provider ONCE, and only when all of these hold:
#        - the provider's launch agent is loaded and enabled (a `darkbloom stop` disables it: that choice is kept),
#        - it is not running,
#        - its last exit was not 0 (it failed; a clean stop is left alone).
#   It also logs when Darkbloom's watchdog is disabled. It never changes that.
# It never runs a darkbloom command and never enables a disabled job.
# DRY_RUN=1 prints what it would do and changes nothing. Always exits 0 (a one-shot login job must not fail loud).
set -u
DOM=gui/$(id -u)
LABEL=io.darkbloom.provider
WATCHDOG=io.darkbloom.watchdog
TOML=${DARKBLOOM_TOML:-$HOME/.config/darkbloom/provider.toml}
AGENTS=${DARKBLOOM_AGENTS_DIR:-$HOME/Library/LaunchAgents}
CLUSTER_STATUS=${CLUSTER_STATUS:-$HOME/.darkbloom/cluster-setup/service-status.json}
WAIT_S=${WAIT_S:-900}
GRACE_S=${GRACE_S:-30}
POLL_S=${POLL_S:-5}
MAX_UPTIME_S=${MAX_UPTIME_S:-1800}
PORT_WAIT_S=${PORT_WAIT_S:-120}
CLUSTER_WAIT_S=${CLUSTER_WAIT_S:-600}
PORT=${DARKBLOOM_PORT:-}
LOCAL_JSON=${DARKBLOOM_LOCAL_JSON:-$HOME/.darkbloom/local.json}
DRY_RUN=${DRY_RUN:-0}

log() { printf '%s darkbloom-boot-start: %s\n' "$(date '+%F %T')" "$*"; }

# provider.toml's model_cache_directory, else Darkbloom's own default (~/.cache/huggingface/hub)
cache_dir() {
  local d=""
  [ -r "$TOML" ] && d=$(sed -n "s/^[[:space:]]*model_cache_directory[[:space:]]*=[[:space:]]*['\"]\([^'\"]*\)['\"].*/\1/p" "$TOML" | head -1)
  case "$d" in "~"/*) d="$HOME/${d#\~/}" ;; esac
  printf '%s\n' "${d:-$HOME/.cache/huggingface/hub}"
}

# the provider's local API port: DARKBLOOM_PORT when set, else the one Darkbloom wrote to local.json at start (it
# differs per Mac: 8000 on the M4 Max, 8001 on the M5 Ultra, 2026-11-30), else 8000. Re-read on every poll: the
# file is rewritten when the provider comes up.
api_port() {
  local p="$PORT"
  [ -z "$p" ] && [ -r "$LOCAL_JSON" ] && p=$(plutil -extract port raw -o - "$LOCAL_JSON" 2>/dev/null)
  case "$p" in ''|*[!0-9]*) p=8000 ;; esac
  printf '%s\n' "$p"
}

# the installed cluster service's label (io.darkbloom.cluster-service.<id>), empty when there is none
cluster_label() {
  local p
  for p in "$AGENTS"/io.darkbloom.cluster-service.*.plist; do
    [ -e "$p" ] || continue
    basename "$p" .plist; return 0
  done
}

# word from `launchctl print-disabled`: disabled|enabled (macOS 27) or true|false (older; true = disabled)
disabled_word() { launchctl print-disabled "$DOM" 2>/dev/null | sed -n "s/^[[:space:]]*\"$1\"[[:space:]]*=>[[:space:]]*\([A-Za-z]*\).*/\1/p" | head -1; }
is_disabled() { case "$(disabled_word "$1")" in disabled|true) return 0 ;; *) return 1 ;; esac; }

# top-level "state = ..." and "last exit code = ..." of the job (one tab of indent: nested blocks have more)
job_field() { printf '%s\n' "$1" | sed -n "s/^	$2 = \(.*\)$/\1/p" | head -1; }

# a key of the cluster status JSON ("serving", "child.running", "child.pair"), empty when absent
status_field() { plutil -extract "$1" raw -o - "$CLUSTER_STATUS" 2>/dev/null; }
# the status file was written after this boot (a status from before the restart says nothing about now)
status_fresh() { [ -f "$CLUSTER_STATUS" ] && [ "$(date -r "$CLUSTER_STATUS" +%s 2>/dev/null || echo 0)" -ge "$boot" ]; }

wait_readable() {  # wait_readable DIR WHAT: 0 once DIR lists, 1 after WAIT_S
  local waited=0
  until [ -d "$1" ] && ls "$1" >/dev/null 2>&1; do
    if [ "$waited" -ge "$WAIT_S" ]; then
      log "$2 $1 still not readable after ${WAIT_S}s (drive not mounted or locked): $3 not started"; return 1
    fi
    sleep "$POLL_S"; waited=$((waited + POLL_S))
  done
  [ "$waited" -gt 0 ] && log "$2 $1 readable after ${waited}s"
  return 0
}

boot=$(sysctl -n kern.boottime 2>/dev/null | sed -n 's/.*[{ ]sec = \([0-9][0-9]*\),.*/\1/p')  # "{ sec = N, usec = M } ...": not usec
now=$(date +%s)
if [ -z "$boot" ]; then log "cannot read the boot time: nothing done"; exit 0; fi
up=$((now - boot))
if [ "$up" -gt "$MAX_UPTIME_S" ]; then
  log "booted ${up}s ago (over ${MAX_UPTIME_S}s): not a boot start, nothing done"; exit 0
fi

CACHE=$(cache_dir)
CLABEL=$(cluster_label)

if [ -n "$CLABEL" ]; then
  STORE="$(dirname "$CACHE")/darkbloom-cluster-models"
  wait_readable "$STORE" "cluster model store" "the cluster" || exit 0
  sleep "$GRACE_S"
  info=$(launchctl print "$DOM/$CLABEL" 2>/dev/null)
  if is_disabled "$CLABEL"; then log "$CLABEL is disabled (stopped on purpose): not started"; exit 0; fi
  if [ -z "$info" ]; then
    if [ "$DRY_RUN" = 1 ]; then log "DRY_RUN: would load $CLABEL (enabled, not loaded)"; exit 0; fi
    log "$CLABEL is enabled but not loaded: loading it"
    launchctl bootstrap "$DOM" "$AGENTS/$CLABEL.plist"
    rc=$?; [ "$rc" -ne 0 ] && { log "bootstrap failed rc=$rc"; exit 0; }
  else
    state=$(job_field "$info" state)
    last=$(job_field "$info" "last exit code")
    if [ "$state" = running ]; then
      log "$CLABEL is running"
    else
      intent=$(status_field serving)
      if [ "$last" = 0 ] && [ "$intent" != true ]; then
        log "$CLABEL last exited 0 and its status is not serving: not started"; exit 0
      fi
      if [ "$DRY_RUN" = 1 ]; then
        log "DRY_RUN: would kickstart $CLABEL (state=${state:-?}, last exit=${last:-?}, serving=${intent:-?})"; exit 0
      fi
      log "starting $CLABEL (state=${state:-?}, last exit=${last:-?}, serving=${intent:-?}, model store readable)"
      launchctl kickstart "$DOM/$CLABEL"
      rc=$?; [ "$rc" -ne 0 ] && { log "kickstart failed rc=$rc"; exit 0; }
    fi
  fi
  [ "$DRY_RUN" = 1 ] && exit 0
  w=0
  while [ "$w" -lt "$CLUSTER_WAIT_S" ]; do
    if status_fresh && [ "$(status_field child.running)" = true ]; then
      log "this Mac's cluster part is running after ${w}s (pair: $(status_field child.pair || echo '?'))"; exit 0
    fi
    sleep "$POLL_S"; w=$((w + POLL_S))
  done
  if status_fresh; then
    log "this Mac's cluster part is not running after ${CLUSTER_WAIT_S}s (serving=$(status_field serving || echo '?'), last end: $(status_field child.lastEnd || echo '?')); the cluster service keeps retrying it"
  else
    log "no cluster status written since boot after ${CLUSTER_WAIT_S}s; the cluster service keeps retrying"
  fi
  exit 0
fi

if is_disabled "$WATCHDOG"; then
  log "note: Darkbloom's watchdog ($WATCHDOG) is disabled in launchd, so nothing restarts the provider if it stops; enable it with: launchctl enable $DOM/$WATCHDOG && launchctl bootstrap $DOM ~/Library/LaunchAgents/$WATCHDOG.plist"
fi

wait_readable "$CACHE" "model cache" "provider" || exit 0
sleep "$GRACE_S"

info=$(launchctl print "$DOM/$LABEL" 2>/dev/null)
if [ -z "$info" ]; then log "$LABEL is not loaded in $DOM: nothing done"; exit 0; fi
state=$(job_field "$info" state)
last=$(job_field "$info" "last exit code")
if [ "$state" = running ]; then log "$LABEL is running: nothing to do"; exit 0; fi
if is_disabled "$LABEL"; then log "$LABEL is disabled (stopped on purpose): not started"; exit 0; fi
if [ "$last" = 0 ]; then log "$LABEL last exited 0 (a clean stop): not started"; exit 0; fi

if [ "$DRY_RUN" = 1 ]; then
  log "DRY_RUN: would kickstart $LABEL (state=${state:-?}, last exit=${last:-?})"; exit 0
fi
log "starting $LABEL (state=${state:-?}, last exit=${last:-?}, model cache readable)"
launchctl kickstart "$DOM/$LABEL"
rc=$?
if [ "$rc" -ne 0 ]; then log "kickstart failed rc=$rc"; exit 0; fi
w=0
while [ "$w" -lt "$PORT_WAIT_S" ]; do
  p=$(api_port)
  code=$(curl -s -m 3 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$p/v1/models" 2>/dev/null)
  if [ -n "$code" ] && [ "$code" != 000 ]; then log "provider answers on :$p (http $code) after ${w}s"; exit 0; fi
  sleep "$POLL_S"; w=$((w + POLL_S))
done
log "provider started but :$(api_port) did not answer within ${PORT_WAIT_S}s (a model load can take longer; BloomGauge and the watchdog take it from here)"
exit 0
