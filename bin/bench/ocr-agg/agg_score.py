#!/usr/bin/env python3
"""agg_score.py -- turn a run of N repeats per item into two single-repeat runs pr_review_score.py scores unchanged.

  agg_score.py --run RUN [--window 5] [--min-agree 2]   ->  runs/RUN-union, RUN-agree2 and RUN-single (jobs.json + results/<item>/run.json)
RUN-single is the first usable repeat alone: the plain base prompt, so the same jobs give the baseline.

Findings of the repeats are placed with the scorer's own locate() and clustered per file: findings whose lines are within
--window of the previous one join its cluster. union = one finding per cluster (plus every unplaced finding, deduped by path+quote);
agree = only clusters holding findings from >= --min-agree distinct repeats (unplaced findings cannot agree). The scorer's rules
are untouched; elapsed_s of an aggregate item is the sum over its repeats (the GPU cost). PRR_SCORE = dir holding pr_review_score.py.
"""
import argparse, json, os, sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(os.environ.get("PRR_SCORE", "~/bin/bench/pr-review")).expanduser()))
import pr_review_score as S


def cluster(per_repeat, diff, window, min_agree):
    """per_repeat: {repeat: [finding]}. Returns (union_findings, agree_findings)."""
    dl = S.diff_lines(diff)
    placed, unplaced = [], {}
    for rep, fs in per_repeat.items():
        for f in fs:
            if f.get("verdict") not in S.FLAG:
                continue
            p, ln = S.locate(f, dl)
            if ln is None:
                unplaced.setdefault((p, (f.get("quote") or "").strip()), f)
            else:
                placed.append((p, ln, rep, f))
    placed.sort(key=lambda x: (x[0], x[1]))
    groups = []
    for p, ln, rep, f in placed:
        if groups and groups[-1][0] == p and ln - groups[-1][2] <= window:
            groups[-1][2] = ln
            groups[-1][3].append((rep, f))
        else:
            groups.append([p, ln, ln, [(rep, f)]])
    union = [g[3][0][1] for g in groups] + list(unplaced.values())
    agree = [g[3][0][1] for g in groups if len({r for r, _ in g[3]}) >= min_agree]
    return union, agree


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", required=True)
    ap.add_argument("--corpus", default=os.environ.get("PRR_CORPUS", "~/bench/pr-review-corpus"))
    ap.add_argument("--window", type=int, default=5)
    ap.add_argument("--min-agree", type=int, default=2)
    a = ap.parse_args(argv)
    corpus = Path(a.corpus).expanduser()
    _, _, rows = S.load([corpus / "runs" / a.run], corpus)
    by = defaultdict(list)
    for r in rows:
        by[(r["model"], r["item"])].append(r)
    out = {"union": [], "agree2": [], "single": []}
    for (model, item), rs in sorted(by.items()):
        diff = (corpus / "items" / item / "diff.patch").read_text()
        ok = [r for r in rs if r["state"] == "ok"]
        if not ok:
            continue      # no usable repeat: left out of the aggregate runs (scored "missing" nowhere), counted in the printed gap
        u, g = cluster({r["repeat"]: r["run"].get("findings") or [] for r in ok}, diff, a.window, a.min_agree)
        el = round(sum(r["run"].get("elapsed_s", 0) for r in ok), 1)
        one = min(ok, key=lambda r: r["repeat"])["run"]
        for name, fs, e in (("union", u, el), ("agree2", g, el), ("single", one.get("findings") or [], one.get("elapsed_s", 0))):
            out[name].append({"item": item, "model": model, "repeat": 1, "job_id": item, "findings": fs, "elapsed_s": e,
                              "n_ok": len(ok), "n_jobs": len(rs)})
    for name, rows_ in out.items():
        rd = corpus / "runs" / f"{a.run}-{name}"
        for r in rows_:
            d = rd / "results" / r["job_id"]
            d.mkdir(parents=True, exist_ok=True)
            (d / "run.json").write_text(json.dumps({"findings": r["findings"], "elapsed_s": r["elapsed_s"]}))
        (rd / "jobs.json").write_text(json.dumps([{k: r[k] for k in ("item", "model", "repeat", "job_id")} for r in rows_], indent=1))
        short = sum(1 for r in rows_ if r["n_ok"] < r["n_jobs"])
        print(f"{rd.name}: {len(rows_)} items, {sum(len(r['findings']) for r in rows_)} findings, {short} items with failed repeats")
    return 0


if __name__ == "__main__":
    sys.exit(main())
