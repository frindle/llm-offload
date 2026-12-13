#!/usr/bin/env python3
"""review-promote.py VARIANT RUN_NAME [--verify-cap N] -- make a bench-winning variant the production default.

Writes review-config.json beside this script; gate-on-complete.py copies review_variant and verify_cap into
every review task.json. VARIANT is a comma-separated list of code-review-agent REVIEW_VARIANTS ('' = none).
RUN_NAME is the bench run that justified it (kept in the file, so the reason survives). The coordinator runs
this after pr_review_score.bar() says PASS; it does not read the bench itself."""
import argparse, json, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import importlib.util

spec = importlib.util.spec_from_file_location("cra", Path(__file__).resolve().parent / "code-review-agent.py")
cra = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cra)

ap = argparse.ArgumentParser()
ap.add_argument("variant")
ap.add_argument("run_name")
ap.add_argument("--verify-cap", type=int)
a = ap.parse_args()
flags = [v.strip() for v in a.variant.split(",") if v.strip()]
bad = [v for v in flags if v not in cra.REVIEW_VARIANTS]
if bad:
    sys.exit(f"unknown variant(s) {bad}; known: {list(cra.REVIEW_VARIANTS)}")
cfg = {"review_variant": ",".join(flags), "promoted_from": a.run_name}
if a.verify_cap:
    cfg["verify_cap"] = a.verify_cap
Path(__file__).resolve().with_name("review-config.json").write_text(json.dumps(cfg, indent=1) + "\n")
print(cfg)
