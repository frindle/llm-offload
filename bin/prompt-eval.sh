#!/bin/bash
# Bake-off driver shim: bakeoff-runner.py runs `bash <driver>`, so this hands the lane and model (ROSTER_ONLY) to prompt-eval.py.
set -eu
exec python3 "$(dirname "$0")/prompt-eval.py" --model "${ROSTER_ONLY%% *}" --host "${BAKEOFF_HOST:-${BAKEOFF_LANE:?no lane}}"
