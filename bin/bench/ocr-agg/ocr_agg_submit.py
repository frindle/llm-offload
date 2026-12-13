#!/usr/bin/env python3
"""ocr_agg_submit.py -- queue the two PR-review bench trials that reuse pr_agent_submit.py's job layout (same corpus, same
runs/NAME/jobs.json + results/<job_id>/, so pr_review_score.py reads them unchanged).

  ocr : one open-code-review-runner.py job per item   (Open Code Review, native review mode)
  agg : the in-house code-review-agent.py reviewer, --repeats 5 per item (default), for agg_score.py to aggregate

  ocr_agg_submit.py submit --trial ocr|agg --run NAME --like rr-hold-base [--repeats N] [--ctx 65536] [--dry-run]
  ocr_agg_submit.py fetch|status --run NAME
"""
import argparse, os, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pr-agent"))
import pr_agent_submit as P

TRIALS = {"ocr": ("open-code-review-runner.py", "ocr", 1), "agg": ("code-review-agent.py", "agg", 5)}


def main(argv=None):
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("submit")
    s.add_argument("--trial", choices=TRIALS, required=True)
    s.add_argument("--run", required=True)
    s.add_argument("--model", default="gemma-4-26b-qat-4bit")
    s.add_argument("--like", required=True)
    s.add_argument("--items")
    s.add_argument("--repeats", type=int)
    s.add_argument("--ctx", type=int, default=65536)
    s.add_argument("--host", default="studio-db")
    s.add_argument("--effort", choices=("low", "medium", "high"))   # agg only: reasoning_effort for always-reasoning models
    s.add_argument("--dry-run", action="store_true")
    for n in ("fetch", "status"):
        sp.add_parser(n).add_argument("--run", required=True)
    a = ap.parse_args(argv)
    if a.cmd != "submit":
        return {"fetch": P.cmd_fetch, "status": P.cmd_status}[a.cmd](a)
    P.RUNNER, tag, reps = TRIALS[a.trial]
    a.repeats = a.repeats or reps
    plan = P.plan
    P.plan = lambda *x: [dict(j, label=j["label"].replace("-pragent-", f"-{tag}-")[:60]) for j in plan(*x)]
    return P.cmd_submit(a)


if __name__ == "__main__":
    sys.exit(main())
