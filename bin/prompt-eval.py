#!/usr/bin/env python3
"""prompt-eval.py -- bake-off driver: can MODEL answer the queue's prompt jobs reliably?

Replays the newest N successful, image-free prompt jobs (prompt_jobs.base_dir()) through prompt-json-runner's own chat
call against --model and scores the replies against the stored results. Job dirs are only read, never written.
Scores (fractions 0..1): json_ok (reply parses to an object), keys_ok (every top-level key of the original result is
present), agree (mean share of the original's top-level scalar values matched case-insensitively, over parsed replies
whose original has scalars), p50_s/p95_s, errors {kind: count}. qualifies = json_ok >= .95 and keys_ok >= .95.
PRIVACY: the result file and stdout hold numbers, the model name and error kinds only.
Submit through the bake-off wrapper: prompt-eval.sh (bakeoff-runner.py DRIVER=). Queue lane/model arrive as env there.
"""
import argparse
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
THRESHOLD = 0.95


def _load_runner():
    spec = importlib.util.spec_from_file_location("prompt_json_runner_pe", os.path.join(HERE, "prompt-json-runner.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _read(p):
    try:
        d = json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def pick_jobs(base, n):
    """-> [(task, original_result_object)], newest first: result.json ok with an object result, task without images,
    JSON mode (a free-text job has no keys to score)."""
    rows = []
    try:
        dirs = [d for d in Path(base).iterdir() if d.is_dir()]
    except OSError:
        return []
    for d in dirs:
        try:
            rows.append((os.stat(d / "result.json").st_mtime, d))
        except OSError:
            continue
    out = []
    for _m, d in sorted(rows, key=lambda r: r[0], reverse=True):
        res, task = _read(d / "result.json"), _read(d / "task.json")
        if not res or not task or res.get("ok") is not True or not isinstance(res.get("result"), dict):
            continue
        if task.get("images") or task.get("json", True) is False or not str(task.get("text") or ""):
            continue
        out.append((task, res["result"]))
        if len(out) >= n:
            break
    return out


def _scalar(v):
    return v is None or isinstance(v, (str, int, float, bool))


def _norm(v):
    return json.dumps(v.strip().lower() if isinstance(v, str) else v)


def agree_share(orig, got):
    """Share of orig's top-level scalar values that got holds under the same key (strings case-insensitive), or None."""
    sc = {k: v for k, v in orig.items() if _scalar(v)}
    if not sc:
        return None
    return sum(1 for k, v in sc.items() if k in got and _scalar(got[k]) and _norm(got[k]) == _norm(v)) / len(sc)


def pct(xs, q):
    if not xs:
        return 0.0
    s = sorted(xs)
    return round(s[min(len(s) - 1, int(round(q * (len(s) - 1))))], 2)


def evaluate(jobs, model, chat, parse, hint, max_cap=4096):
    """chat(system, user, max_tokens) -> raw text (raises on a lane failure); parse = parse_object."""
    secs, errs, ok_n, keys_n, agrees = [], {}, 0, 0, []
    for task, orig in jobs:
        mt = max(64, min(int(task.get("max_tokens") or 2048), max_cap))
        t0 = time.time()
        try:
            raw = chat(str(task.get("system") or "") + hint, str(task["text"]), mt)
        except Exception as e:  # noqa: BLE001 -- only the exception class name is kept
            secs.append(time.time() - t0)
            errs["lane:" + type(e).__name__] = errs.get("lane:" + type(e).__name__, 0) + 1
            continue
        secs.append(time.time() - t0)
        got = parse(raw)
        if got is None:
            k = "empty" if not (raw or "").strip() else "not_json"
            errs[k] = errs.get(k, 0) + 1
            continue
        ok_n += 1
        keys_n += all(k in got for k in orig)
        a = agree_share(orig, got)
        if a is not None:
            agrees.append(a)
    n = len(jobs)
    r = lambda x: round(x / n, 4) if n else 0.0  # noqa: E731
    res = {"model": model, "n": n, "json_ok": r(ok_n), "keys_ok": r(keys_n),
           "agree": round(sum(agrees) / len(agrees), 4) if agrees else 0.0,
           "p50_s": pct(secs, .5), "p95_s": pct(secs, .95), "errors": errs}
    res["qualifies"] = bool(n) and res["json_ok"] >= THRESHOLD and res["keys_ok"] >= THRESHOLD
    return res


def write_out(path, rec):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name("." + p.name + ".tmp")
    tmp.write_text(json.dumps(rec, indent=1))
    os.replace(tmp, p)


def main(argv=None, chat=None):
    ap = argparse.ArgumentParser(description="replay recent prompt jobs against a model and score it")
    ap.add_argument("--model", required=True)
    ap.add_argument("--host", required=True)
    ap.add_argument("--num-ctx", type=int, default=6144)
    ap.add_argument("--n", type=int, default=30)
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    import prompt_jobs
    R = _load_runner()
    if chat is None:
        base = R.resolve_host(a.host)
        if not base:
            print("[prompt-eval] unknown host")
            return 2
        db = R.is_darkbloom(base)

        def chat(sy, us, mt):
            if db:
                return R.darkbloom_chat(base, a.model, sy, us, True, mt)
            return R.ollama_chat(base, a.model, a.num_ctx, sy, us, True, mt)
    jobs = pick_jobs(prompt_jobs.base_dir(), a.n)
    res = evaluate(jobs, a.model, chat, R.parse_object, R.JSON_HINT, R.MAX_TOKENS_CAP)
    safe = a.model.replace(":", "-").replace("/", "-")
    out = a.out or str(prompt_jobs.base_dir().parent / "prompt-eval" / (safe + ".json"))
    write_out(out, res)
    print("[prompt-eval] model=%s n=%d json_ok=%s keys_ok=%s agree=%s p50=%ss p95=%ss errors=%s qualifies=%s" % (
        a.model, res["n"], res["json_ok"], res["keys_ok"], res["agree"], res["p50_s"], res["p95_s"],
        json.dumps(res["errors"]), res["qualifies"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
