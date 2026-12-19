#!/bin/bash
# Setup H (agentless-lite): no agent loop; agentless.py samples whole answers and lets the frozen check pick one.
. "$(dirname "$0")/lib.sh"
: "${CHECK:?CHECK required}"
"$FT/bin/confine.sh" python3 "$(dirname "$0")/agentless.py" > "$OUT/transcript.log"
finish_stats $(cat "$OUT/.n" 2>/dev/null || echo 0 0); exit 0
