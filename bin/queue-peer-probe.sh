#!/bin/bash
# queue-peer-probe.sh: the read-only probe the ollama queue runs on a peer Mac to learn about its Darkbloom.
# ONE copy: queue_lanes.PROBE_SCRIPT is read from this file, so the script the queue sends and the script installed on
# a Mac cannot drift. It prints five sections the queue parses (queue_lanes.parse_probe): @@local (local.json: port,
# api_key, base_url), @@loaded (loaded-models.json), @@ram (hw.memsize, bytes) @@status (`darkbloom status`) and @@autopilot (`darkbloom autopilot status --json`). It writes nothing.
#
# Restricted key: install this file on the peer and pin the queue's ssh key to it in ~/.ssh/authorized_keys with
#   from="<queue host>",restrict,command="/path/to/queue-peer-probe.sh" ssh-ed25519 AAAA... queue-probe
# (<queue host> is a placeholder: the address the queue connects from; the key is then useless from anywhere else.)
# The installed copy must live OUTSIDE any synced folder (iCloud, Dropbox, a git checkout others can write): whoever
# can edit that file runs commands as this user on every probe.
# (restrict = no port forwarding, no pty, no agent/X11). sshd then runs this file whatever command the client asks for
# and ignores the client's stdin; the queue still sends "bash -s" with this script on stdin, which an unrestricted
# key runs and a restricted key ignores. Either way the output is the same. This is enough only when the peer's
# Darkbloom listens on the LAN (the queue then calls the base_url in local.json directly, key-gated). A Darkbloom on
# 127.0.0.1 (BloomGauge needs that) is reached through ssh -L, which `restrict` blocks: also add, after restrict,
#   port-forwarding,permitopen="127.0.0.1:<Darkbloom port>"
# Without it the queue skips that Mac ("Darkbloom did not answer at the lane's address").
#
# The same key also carries the batch pin: sshd puts the client's command in $SSH_ORIGINAL_COMMAND and this wrapper
# accepts ONLY (1) the status probe (empty, or "bash -s"), (2) "autopilot pin <model>" where <model> is exactly one of
# .live.selected_models in `darkbloom autopilot status --json`, and (3) "autopilot unpin <model>" where <model> is exactly
# one of .live.selected_models, .live.pinned_models or .configured.pinned_models (so a pin whose model has since left the
# selection can still be released). Status failing or not JSON refuses. Anything else (other verbs, extra arguments, a
# model not listed, shell syntax) is refused with exit 2 and one line in ~/.darkbloom/queue-peer-refused.log.
main() {
  exec </dev/null      # nothing below (darkbloom status included) may read the client's stdin; inside a function so
                       # that `bash -s` has already parsed all of it before stdin goes away
  D="$HOME/.darkbloom"
  cmd="${SSH_ORIGINAL_COMMAND-}"
  case "$cmd" in
    ""|"bash -s") probe; return ;;
    "autopilot pin "*|"autopilot unpin "*) pin_cmd "$cmd"; return ;;
  esac
  refuse "$cmd"
}

refuse() {
  printf '%s refused: %.200s\n' "$(date +%Y-%m-%dT%H:%M:%S)" "$(printf '%s' "$1" | tr -c '[:print:]' '?')" >>"$D/queue-peer-refused.log" 2>/dev/null
  echo "refused" >&2
  exit 2
}

find_bin() {
  for b in "$D/bin/darkbloom" "$D/Darkbloom.app/Contents/MacOS/darkbloom" "/Applications/Darkbloom.app/Contents/MacOS/darkbloom"; do
    if [ -x "$b" ]; then echo "$b"; return 0; fi
  done
  return 1
}

pin_cmd() {
  # exactly: autopilot <pin|unpin> <model>, one space each, model = one safe token that is a selected model (unpin: or
  # a pinned one, live or configured)
  local verb model rest
  rest="${1#autopilot }"; verb="${rest%% *}"; model="${rest#* }"
  case "$model" in ""|*" "*|-*) refuse "$1" ;; esac
  case "$model" in *[!A-Za-z0-9._:/@+-]*) refuse "$1" ;; esac
  local b; b="$(find_bin)" || refuse "$1"
  local sel
  sel="$("$b" autopilot status --json 2>/dev/null | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
    live, conf = d.get("live") or {}, d.get("configured") or {}
    lists = [live.get("selected_models")]
    if sys.argv[1] == "unpin":
        lists += [live.get("pinned_models"), conf.get("pinned_models")]
    for lst in lists:
        for m in lst if isinstance(lst, list) else []:
            if isinstance(m, str) and "\n" not in m and "\r" not in m:
                print(m)
except Exception:
    pass
' "$verb" 2>/dev/null)"
  printf '%s\n' "$sel" | grep -Fxq -- "$model" || refuse "$1"
  exec "$b" autopilot "$verb" "$model"
}

probe() {
  echo "@@local"; cat "$D/local.json" 2>/dev/null
  printf "\n@@loaded\n"      # a leading newline: local.json is written without a final one
  cat "$D/loaded-models.json" 2>/dev/null
  printf "\n@@ram\n"; sysctl -n hw.memsize 2>/dev/null
  printf "\n@@status\n"      # a leading newline: the files above may lack a final one
  local b; b="$(find_bin)" && "$b" status 2>/dev/null
  printf "\n@@autopilot\n"   # `darkbloom autopilot status --json`: .live/.configured pinned_models (pins the queue did not make)
  [ -n "$b" ] && "$b" autopilot status --json 2>/dev/null
}
main
