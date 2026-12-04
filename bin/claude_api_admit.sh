# Sourced by claude-api: the blocking queue admission step (claude-api itself could not be edited here: it is not in
# this worktree). In claude-api, after the key is read and the id made:
#   . "$HOME/bin/claude_api_admit.sh"
#   claude_api_admission "$id" "$name" "$model" "$budget" "$CAP" "$spent" || exit $?
#   [ "$CLAUDE_API_ADMIT_OPEN" = 1 ] && report start "$id" "$name" "$model" "$budget" "$CAP" "$spent"
# (replacing the plain `report start`). To run claude with progress, replace the claude line with a fifo so $! stays
# claude's pid and the TERM trap keeps working:
#   fd=$(mktemp -d); mkfifo "$fd/s"
#   python3 "$HOME/bin/claude_api_stream.py" "$id" "$tmpout" < "$fd/s" & fpid=$!
#   ANTHROPIC_API_KEY="$key" ANTHROPIC_CUSTOM_HEADERS="..." claude --bare -p ... --output-format stream-json --verbose "$@" <&0 >"$fd/s" &
#   cpid=$!   ... and after the existing wait: wait "$fpid" 2>/dev/null || true; rm -rf "$fd"
#
# Slots and signals: the queue counts a run as holding a slot until its "end" report arrives, or until it has heard
# nothing from it for 10 minutes (claude_api_stream.py sends a numbers-only heartbeat at least every 60 s, so a quiet
# long run keeps its slot and a killed one frees it). So claude-api must trap INT and HUP as well as TERM and run the
# same cleanup (report "end" with the failure code, remove the fifo dir), e.g.:
#   trap 'cleanup_and_report_end; exit 130' INT ; trap 'cleanup_and_report_end; exit 129' HUP   (next to the TERM trap)
# Admission also sends any spooled report first (claude_api_report.py admit), so an "end" spooled while the queue
# was restarting is delivered before the next run asks for a slot.
#
#   claude_api_admission ID NAME MODEL BUDGET CAP SPENT
# returns 0 go (admitted, or the queue could not be asked: then CLAUDE_API_ADMIT_OPEN=1), 3 refused (reason on
# stderr), 75 no slot within CLAUDE_API_WAIT_S (default 1800). Asks every 30 s; one "waiting" line a minute at most.
claude_api_admission() {
  local limit="${CLAUDE_API_WAIT_S:-1800}" waited=0 lastmsg=-60 rc err slots
  CLAUDE_API_ADMIT_OPEN=0
  while :; do
    rc=0
    err=$(python3 "$HOME/bin/claude_api_report.py" admit "$@" 2>&1 >/dev/null) || rc=$?
    case $rc in
      0) if [ -n "$err" ]; then CLAUDE_API_ADMIT_OPEN=1; echo "$err" >&2; fi; return 0 ;;
      3) echo "claude-api: refused by the queue: $err" >&2; return 3 ;;
      75) ;;
      *) CLAUDE_API_ADMIT_OPEN=1; return 0 ;;
    esac
    if [ "$waited" -ge "$limit" ]; then echo "claude-api: no queue slot after ${limit}s" >&2; return 75; fi
    if [ $((waited - lastmsg)) -ge 60 ]; then
      slots=$(echo "$err" | sed 's/ slots in use.*//')
      echo "claude-api: waiting for a queue slot ($slots running)" >&2
      lastmsg=$waited
    fi
    sleep 30; waited=$((waited + 30))
  done
}
