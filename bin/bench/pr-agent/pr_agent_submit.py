#!/usr/bin/env python3
"""pr_agent_submit.py -- queue the PR-review backtest through PR-Agent: one pr-agent-runner.py job per item.

  submit : pr_agent_submit.py submit --run NAME [--model M] [--like RUN | --items FILE|N] [--repeats 1] [--ctx 65536] [--dry-run]
  fetch  : pr_agent_submit.py fetch  --run NAME            (downloads finished jobs' result dirs; safe to repeat)
  status : pr_agent_submit.py status --run NAME

Same corpus, same job layout (runs/NAME/jobs.json + results/<job_id>/), same model and context as pr_review_submit.py, so
pr_review_score.py reads the run unchanged. --like RUN takes the item list from that run's jobs.json (a like-for-like set).
Every model call goes through the ollama queue; nothing here talks to a model. Only diff.patch and the title are sent.
"""
import argparse, json, os, re, sys, tarfile, tempfile, time
from pathlib import Path

sys.path.insert(0, os.path.expanduser("~/bin"))
CORPUS = Path(os.environ.get("PRR_CORPUS", "~/bench/pr-review-corpus")).expanduser()
RUNNER = "pr-agent-runner.py"


def plan(items, model, repeats, ctx, host):
    slug = re.sub(r"[^a-z0-9]+", "", model.lower())[:14]
    return [{"item": i, "model": model, "repeat": r, "host": host, "num_ctx": ctx,
             "label": f"bakeoff-prr-bench-s1-pragent-{slug}-{i}-r{r}"[:60]}
            for r in range(1, repeats + 1) for i in items]


def build(job, intent, dest):
    import queue_remote as QR
    with tempfile.TemporaryDirectory(prefix="pra-") as td:
        tree, stage = Path(td) / "tree", Path(td) / "stage"
        tree.mkdir(); stage.mkdir()
        (tree / "diff.patch").write_text((CORPUS / "items" / job["item"] / "diff.patch").read_text())
        ent = QR.stage_tree("d", str(tree), str(stage))
        (stage / "manifest.json").write_text(json.dumps({
            "version": 1, "runner": RUNNER, "trees": [ent], "refs": [{"path": ["diff"], "tree": "d", "rel": "diff.patch"}],
            "job": {"model": job["model"], "label": job["label"], "host": job["host"], "task_kind": "coding",
                    "num_ctx": job["num_ctx"], "allow_duplicate_label": True}}))
        spec = {"mode": "review", "diff": "diff.patch", "intent": intent}
        if job.get("effort"):
            spec["review_reasoning_effort"] = job["effort"]   # code-review-agent sends it to Darkbloom as reasoning_effort
        if job.get("variant"):
            spec["review_variant"] = job["variant"]
        (stage / "spec.json").write_text(json.dumps(spec))
        with tarfile.open(dest, "w") as tf:
            for n in ("manifest.json", "spec.json", "trees"):
                tf.add(stage / n, arcname=n)


def rdir(run):
    d = CORPUS / "runs" / run
    d.mkdir(parents=True, exist_ok=True)
    return d


def cmd_submit(a):
    meta = json.loads((CORPUS / "items.json").read_text())
    ids = sorted(meta)
    if a.like:
        ids = sorted({j["item"] for j in json.loads((CORPUS / "runs" / a.like / "jobs.json").read_text())} & set(meta))
    elif a.items:
        ids = sorted(__import__("random").Random(7).sample(ids, int(a.items))) if a.items.isdigit() else \
            [l for l in Path(a.items).read_text().split() if l in meta]
    jobs = [dict(j, effort=a.effort) if getattr(a, "effort", None) else j for j in plan(ids, a.model, a.repeats, a.ctx, a.host)]
    if getattr(a, "variant", None):
        jobs = [dict(j, variant=a.variant) for j in jobs]
    jf = CORPUS / "runs" / a.run / "jobs.json"
    done = json.loads(jf.read_text()) if jf.exists() else []
    have = {j["label"] for j in done}
    todo = [j for j in jobs if j["label"] not in have]
    print(f"{len(jobs)} planned, {len(todo)} to submit; runner {RUNNER}, model {a.model}, ctx {a.ctx}, host {a.host}")
    if a.dry_run:
        for j in todo[:5] + ([{"label": "..."}] if len(todo) > 10 else []) + todo[-5:] * (len(todo) > 5):
            print(" ", j["label"], j.get("num_ctx", ""))
        return 0
    import queue_remote as QR, queue_config
    rdir(a.run)
    base, _ = queue_config.queue_api()
    headers = queue_config.queue_api_headers()
    for j in todo:
        with tempfile.TemporaryDirectory() as td:
            pkg = Path(td) / "p.tar"
            build(j, meta[j["item"]]["intent"], pkg)
            j["job_id"] = str(QR.upload(base, headers, pkg).get("id") or "")
        j["submitted"] = int(time.time())
        done.append(j)
        jf.write_text(json.dumps(done, indent=1))
    print("submitted", len(todo), "jobs")
    return 0


def cmd_status(a):
    import urllib.request, queue_config
    from collections import Counter
    jobs = json.loads((rdir(a.run) / "jobs.json").read_text())
    base, _ = queue_config.queue_api()
    st = json.loads(urllib.request.urlopen(urllib.request.Request(base + "/api/state", headers=queue_config.queue_api_headers()), timeout=60).read())
    rows = {str(j.get("id")): j for j in st["jobs"]} if isinstance(st.get("jobs"), list) else {}
    print(dict(Counter((rows.get(j["job_id"]) or {}).get("status", "gone/done") for j in jobs)))
    return 0


def cmd_fetch(a):
    import queue_remote as QR, queue_config
    rd = rdir(a.run)
    base, _ = queue_config.queue_api()
    headers = queue_config.queue_api_headers()
    got = miss = 0
    for j in json.loads((rd / "jobs.json").read_text()):
        dest = rd / "results" / j["job_id"]
        if not (dest / "done.json").exists():
            try:
                QR.fetch_result(base, headers, j["job_id"], dest)
            except Exception:
                pass
        got, miss = (got + 1, miss) if (dest / "done.json").exists() else (got, miss + 1)
    print(f"fetched/have {got}, not ready {miss}")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("submit")
    s.add_argument("--run", required=True)
    s.add_argument("--model", default="gemma-4-26b-qat-4bit")
    s.add_argument("--like")
    s.add_argument("--items")
    s.add_argument("--repeats", type=int, default=1)
    s.add_argument("--ctx", type=int, default=65536)
    s.add_argument("--host", default="studio-db")
    s.add_argument("--effort", choices=("low", "medium", "high"))
    s.add_argument("--variant", help="review_variant flags, e.g. once")
    s.add_argument("--dry-run", action="store_true")
    for n in ("fetch", "status"):
        sp.add_parser(n).add_argument("--run", required=True)
    a = ap.parse_args(argv)
    return {"submit": cmd_submit, "fetch": cmd_fetch, "status": cmd_status}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
