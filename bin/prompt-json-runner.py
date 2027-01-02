#!/usr/bin/env python3
"""prompt-json-runner.py -- ollama-queue --runner for prompt jobs (prompt_jobs.py, POST /api/prompt-jobs), 2026-11-16.

One app request = one queue row = this runner: a system prompt + a text go to the lane's model, and the model's JSON
object comes back in result.json. First user: resell-tracker's backup parser for order emails/pages it could not parse.

Queue contract (same five flags as the other runners): --model --host --num-ctx --cwd --task-file.
  --host   the lane the queue picked: the Darkbloom endpoint (OpenAI protocol, via darkbloom_chat) or an Ollama URL
  --model  the model the queue picked for that lane (Darkbloom: the model it has loaded; Ollama: PROMPT_JOB_MODEL)
  --cwd    the job's private dir (0700); --task-file is <cwd>/task.json: {"system", "text", "json", "max_tokens"}
Writes <cwd>/result.json (0600, atomic, fsynced): {"ok", "result", "error", "model", "lane", "seconds", "attempts"}.
error codes: E_TASK (task unreadable), E_LANE (the model could not be reached twice), E_NOT_JSON (no JSON object
after one retry), E_EMPTY (empty answer).
Always exits 0 once result.json is written, so a failed parse is an ordinary finished row: nothing retries it.
Opt-in paid fallback (prompt_paid.py): only when task.json carries "fallback": "paid" (the API accepts that only from
apps the owner listed in PROMPT_PAID_APPS, re-checked here), the local run happens exactly as above, and then ONE paid
call is made if the local answer is unusable (not ok, a "required" key missing, or an "escalate_if" value matched), within
the daily/monthly caps. result.json then also has "escalation" (not_needed|used|capped|off|failed|not_allowed),
"escalated" (bool) and "local": {"ok", "model", "lane", "error"} (no answer text); when the paid answer is used the
result is that answer with lane "anthropic". A failed paid call keeps the local outcome. With PROMPT_PAID_SHADOW_MODEL
the shadow model is also asked after a used paid answer and only "shadow": {"model", "ok", "value", "agrees"} is kept.
"paid_now": true skips the local run (local = {"ok": false, "error": "skipped"}) for back-tests.
A rerun of a job whose result.json already shows a paid step (escalation used or failed) returns that result unchanged:
a requeued finished job never pays twice.
MODEL LADDER: --hold-paid (from the queue, when another model is untried) means no paid call after an unusable
answer: the model is added to <cwd>/tried.json (0600, with the last readable answer) and the runner exits NEXT_MODEL_EXIT
without a result.json; the queue runs the row again on another model. "all" = whatever went wrong, "lane" = only when the
lane did not answer (the same model may answer on another Mac). "skip" = the queue's ladder is used up or out of time: no
local call, the paid step now. A run on a model that tried.json already names does the same.
Prints only ids, sizes, timing and codes, never the text, the answer or the key.
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)

JSON_HINT = "\n\nAnswer with one JSON object only, no other text."
RETRY_HINT = "\n\n(Your last answer was not a valid JSON object. Reply with the JSON object only.)"
MAX_TOKENS_CAP = 4096
NEXT_MODEL_EXIT = 75          # ollama-queue.py PROMPT_NEXT_MODEL_EXIT


def emit(msg):
    print("[prompt-json-runner] " + msg, flush=True)


def resolve_host(host):
    """The queue passes a URL; an alias ("unraid") is mapped through the worker's host table like the other runners."""
    h = (host or "").strip().rstrip("/")
    if "://" in h:
        return h
    try:
        import importlib.util as ilu
        spec = ilu.spec_from_file_location("ollama_worker_pj", os.path.join(HERE, "ollama-worker.py"))
        w = ilu.module_from_spec(spec)
        spec.loader.exec_module(w)
        url = w.host_url(h)
        if url:
            return url.rstrip("/")
    except Exception:
        pass
    return None


def is_darkbloom(host):
    try:
        import darkbloom_chat as dbk
        return dbk.is_darkbloom(host)
    except Exception:
        return False


MAX_IMAGES = 5
IMAGE_MIMES = ("image/png", "image/jpeg", "image/gif", "image/webp")


def clean_images(raw):
    """task["images"] -> [{"mime", "b64"}] with an allowed type, at most MAX_IMAGES; anything else is dropped."""
    out = []
    for i in raw if isinstance(raw, list) else []:
        if isinstance(i, dict) and i.get("mime") in IMAGE_MIMES and isinstance(i.get("b64"), str) and i["b64"]:
            out.append({"mime": i["mime"], "b64": i["b64"]})
    return out[:MAX_IMAGES]


# Totals of this process's model calls, printed once as the worker-style USAGE SUMMARY line the queue's speed guard reads.
USAGE = {"pt": 0, "ct": 0, "secs": 0.0, "dec": 0.0, "calls": 0}


def usage_line():
    """The final 'USAGE SUMMARY' line (same fields as the worker's), or None when no call was timed. n/a = unknown."""
    u = USAGE
    if not u["calls"] or u["secs"] <= 0:
        return None
    tok = "%.1f" % (u["ct"] / u["secs"]) if u["ct"] > 0 else "n/a"
    dec = "%.1f" % (u["ct"] / u["dec"]) if u["ct"] > 0 and u["dec"] > 0 else "n/a"
    return ("[worker] USAGE SUMMARY: prompt_tokens=%s completion_tokens=%s tok_s=%s decode_tok_s=%s calls=%s"
            % (u["pt"] if u["pt"] > 0 else "n/a", u["ct"] if u["ct"] > 0 else "n/a", tok, dec, u["calls"]))


def ollama_chat(base, model, num_ctx, system, user, want_json, max_tokens, timeout=600, images=None):
    body = {"model": model, "stream": False, "keep_alive": "5m", "think": False,
            "options": {"temperature": 0, "num_ctx": num_ctx, "num_predict": max_tokens},
            "messages": [{"role": "system", "content": system},
                         dict({"role": "user", "content": user}, **({"images": [i["b64"] for i in images]} if images else {}))]}
    if want_json:
        body["format"] = "json"
    for attempt in (1, 2):
        req = urllib.request.Request(base + "/api/chat", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            t1 = time.time()
            with urllib.request.urlopen(req, timeout=timeout) as r:
                d = json.loads(r.read())
            USAGE["calls"] += 1
            USAGE["secs"] += time.time() - t1
            USAGE["pt"] += int(d.get("prompt_eval_count") or 0)
            USAGE["ct"] += int(d.get("eval_count") or 0)
            USAGE["dec"] += float(d.get("eval_duration") or 0) / 1e9
            try:      # one local_llm_request point; TTFT = Ollama's load + prompt-eval time. Never raises, bounded.
                import local_llm_influx as _lli
                _ld = (d.get("load_duration") or 0) + (d.get("prompt_eval_duration") or 0)
                _lli.record_request(base, model, "other", ttft_ms=_ld / 1e6 if _ld else None,
                                    duration_ms=(time.time() - t1) * 1000.0, prompt_tokens=d.get("prompt_eval_count"),
                                    completion_tokens=d.get("eval_count"), ok=True)
            except BaseException:   # noqa: BLE001
                pass
            return (d.get("message") or {}).get("content") or ""
        except urllib.error.HTTPError as e:
            # a model without thinking support refuses the field: once more without it
            if attempt == 1 and e.code == 400 and "think" in body:
                body.pop("think")
                continue
            raise


def darkbloom_chat(host, model, system, user, want_json, max_tokens, images=None, effort=None):
    import darkbloom_chat as dbk
    if images:     # OpenAI image parts: the model must be vision-capable
        user = [{"type": "text", "text": user}] + [
            {"type": "image_url", "image_url": {"url": "data:%s;base64,%s" % (i["mime"], i["b64"])}} for i in images]
    content, _finish = dbk.chat(host, model, system, user, schema=({"type": "object"} if want_json else None),
                                temperature=0, max_tokens=max_tokens, role="review",
                                **({"reasoning_effort": effort} if effort in ("low", "medium", "high") else {}))
    st = dbk.stats()      # per-process totals (this runner is its own process)
    USAGE.update(pt=st["prompt_tokens"], ct=st["completion_tokens"], secs=st["seconds"], calls=st["calls"])
    return content or ""


_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.S)


def parse_object(raw):
    """The model's answer as a JSON object (dict), or None. Takes a ```json fence or the outermost {...}."""
    s = (raw or "").strip()
    s = re.sub(r"(?s)<think>.*?</think>", "", s).strip()
    m = _FENCE.match(s)
    if m:
        s = m.group(1)
    for cand in (s, s[s.find("{"):s.rfind("}") + 1] if "{" in s and "}" in s else ""):
        if not cand:
            continue
        try:
            d = json.loads(cand)
        except ValueError:
            continue
        if isinstance(d, dict):
            return d
    return None


def write_result(cwd, rec, name="result.json"):
    """Durable and atomic: temp file, fsync, rename, fsync the dir. Raises OSError (then the paid marker stays)."""
    p = Path(cwd) / name
    tmp = p.with_name(".%s.tmp" % name)
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(rec, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)
    dfd = os.open(str(p.parent), os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def finished_paid(cwd):
    """result.json of an earlier run of this job whose paid step ran (escalation used or failed), else None. A requeue
    of a finished job (a daemon restart lost its exit code) gets that record back as it is: running again could pay
    twice, and the started marker is already cleared once result.json is written."""
    try:
        d = json.loads((Path(cwd) / "result.json").read_text())
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) and d.get("escalation") in ("used", "failed") else None


def read_tried(cwd):
    """{"models": [{"model", "host", "error"}], "best": the last readable local record or None} of the earlier attempts."""
    try:
        d = json.loads((Path(cwd) / "tried.json").read_text())
        return {"models": [x for x in d["models"] if isinstance(x, dict)], "best": d.get("best")}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {"models": [], "best": None}


def needs_escalation(task, rec):
    """True when the local outcome is unusable for a task that asked for the paid fallback."""
    if not rec["ok"]:
        return True
    res = rec["result"] if isinstance(rec["result"], dict) else {}
    if any(k not in res for k in task.get("required") or []):
        return True
    esc = task.get("escalate_if")
    return bool(isinstance(esc, dict) and isinstance(res.get(esc.get("key")), str) and res[esc["key"]] in (esc.get("in") or []))


def paid_step(task, rec, jid, cwd, system_full, text, max_tokens, want_json, paid_opener, paid_alert=None):
    """Run the paid fallback on `rec` in place (the local rec is kept on any failure)."""
    local = {"ok": rec["ok"], "model": rec["model"], "lane": rec["lane"], "error": rec["error"]}
    rec.update(escalation="not_needed", escalated=False, local=local)
    if task.get("fallback") != "paid":
        return
    if not needs_escalation(task, rec):
        return
    try:
        import prompt_paid as PP
    except Exception:       # missing module or a refused model name: no paid lane
        rec["escalation"] = "off"
        return
    app = str(task.get("app") or "")
    if app not in PP.allowed_apps():
        rec["escalation"] = "not_allowed"
        return
    base = Path(cwd).parent.parent
    esc = task.get("escalate_if")
    # the shadow is billed only when a compare row can result: a key to compare and a JSON answer to read it from
    shadow = bool(want_json and isinstance(esc, dict) and esc.get("key"))
    skey = esc.get("key") if shadow else None

    def shadow_if(t):       # the primary answer must be a JSON object holding the compare key, or the shadow row is wasted
        o = parse_object(t)
        return o is not None and skey in o
    try:
        r = PP.escalate(jid, app, system_full, text, max_tokens, base_dir=base, opener=paid_opener, log=lambda m: emit(m),
                        alert=paid_alert, shadow=shadow, shadow_if=shadow_if)
    except OSError as e:     # lock/ledger dir trouble: keep the local answer
        emit("%s: paid step failed (%s), local answer kept" % (jid, type(e).__name__))
        rec["escalation"], rec["escalation_reason"] = "failed", "paid_io_error"
        return
    rec["escalation"] = r["state"]
    if r.get("reason"):
        rec["escalation_reason"] = r["reason"]
    obj = None
    if r["state"] == "used":
        if want_json:
            obj = parse_object(r["text"])
        elif (r["text"] or "").strip():
            obj = {"text": r["text"].strip()}
        if obj is None:
            rec["escalation"] = "failed"
            return
        rec.update(ok=True, result=obj, error=None, model=r["model"], lane="anthropic", escalated=True)
        if r["shadow_state"] is not None:
            esc = task.get("escalate_if") or {}
            key = esc.get("key") if isinstance(esc, dict) else None
            sobj = parse_object(r["shadow_text"]) if (want_json and r["shadow_state"] == "used") else None
            both = bool(key) and sobj is not None and key in obj and key in sobj
            pv = PP.short_value(obj[key]) if both else None
            sv = PP.short_value(sobj[key]) if both else None
            agrees = both and obj[key] == sobj[key] and type(obj[key]) is type(sobj[key])
            rec["shadow"] = {"model": r["shadow_model"], "ok": sobj is not None, "value": sv, "agrees": agrees}
            if both:        # a compare row only when both answers exist and the job names the key to compare
                try:
                    PP.record_compare(jid, app, r["model"], pv, r["shadow_model"], sv, agrees, base_dir=base)
                except OSError:
                    pass


def paid_marker_done(cwd, jid, rec):
    """After result.json is durably written: clear the paid-call started marker (never after a requeue block or an I/O error)."""
    if rec.get("escalation") in (None, "not_needed", "off", "not_allowed") or rec.get("escalation_reason") in (
            "requeued_after_paid_call", "paid_io_error"):
        return
    try:
        import prompt_paid as PP
        PP.clear_started(Path(cwd).parent.parent, jid)
    except Exception:  # noqa: BLE001
        pass


def run(a, call=None, paid_opener=None, paid_alert=None):
    """-> the result record (also written). `call(system, user)` and `paid_opener(req, timeout=)` are injectable."""
    t0 = time.time()
    USAGE.update(pt=0, ct=0, secs=0.0, dec=0.0, calls=0)
    jid = Path(a.cwd).name
    prev = finished_paid(a.cwd)
    if prev is not None:
        emit("%s: already finished (escalation %s), result kept, not run again" % (jid, prev["escalation"]))
        return prev
    rec = {"ok": False, "result": None, "error": None, "model": a.model, "lane": None, "seconds": 0, "attempts": 0}
    try:
        task = json.loads(Path(a.task_file).read_text())
        system, text = str(task.get("system") or ""), str(task.get("text") or "")
        want_json = task.get("json", True) is not False
        max_tokens = max(64, min(int(task.get("max_tokens") or 2048), MAX_TOKENS_CAP))
        images = clean_images(task.get("images"))
        if not text:
            raise ValueError("no text")
    except (OSError, ValueError, TypeError, AttributeError):
        rec["error"] = "E_TASK"
        write_result(a.cwd, rec)
        emit("%s: E_TASK" % jid)
        return rec
    if task.get("paid_now") and task.get("fallback") == "paid":      # back-test: no local run, straight to the paid call
        rec["error"] = "skipped"
        paid_step(task, rec, jid, a.cwd, system + (JSON_HINT if want_json else ""), text, max_tokens, want_json,
                  paid_opener, paid_alert)
        if not rec["ok"]:
            rec["error"] = "E_SKIPPED" if rec["escalation"] != "failed" else "E_PAID_FAILED"
        rec["seconds"] = round(time.time() - t0, 1)
        write_result(a.cwd, rec)
        paid_marker_done(a.cwd, jid, rec)
        emit("%s: paid_now %s" % (jid, rec["escalation"]))
        return rec
    if call is None:
        base = resolve_host(a.host)
        db = bool(base) and is_darkbloom(base)
        rec["lane"] = "darkbloom" if db else "ollama"
        if not base:
            rec["error"] = "E_LANE"
            write_result(a.cwd, rec)
            emit("%s: E_LANE (unknown host)" % jid)
            return rec

        def call(sy, us):
            if db:
                return darkbloom_chat(base, a.model, sy, us, want_json, max_tokens, images, task.get("reasoning_effort"))
            return ollama_chat(base, a.model, a.num_ctx, sy, us, want_json, max_tokens, images=images)
    sys_full = system + (JSON_HINT if want_json else "")
    user = text
    raw, lane_fail = None, 0
    past = read_tried(a.cwd)
    before = next((x for x in past["models"] if x.get("model") == a.model and x.get("error") != "E_LANE"), None)
    hold = getattr(a, "hold_paid", None)
    if hold == "skip":
        before = past["models"][-1] if past["models"] else {"error": "E_LANE"}      # no Mac ever took it
        rec["model"] = before.get("model") or a.model
    hold = None if before else hold
    for attempt in () if before else (1, 2):
        rec["attempts"] = attempt
        try:
            raw = call(sys_full, user)
        except (urllib.error.URLError, OSError, ValueError, RuntimeError) as e:
            lane_fail += 1
            emit("%s: call %d failed (%s)" % (jid, attempt, type(e).__name__))
            if attempt == 1:
                time.sleep(float(os.environ.get("PROMPT_JOB_RETRY_S", "20")))
            continue
        if not want_json:
            break
        obj = parse_object(raw)
        if obj is not None:
            rec["result"] = obj
            break
        user = text + RETRY_HINT
    if before:
        rec["error"] = before.get("error")
    elif lane_fail == 2:
        rec["error"] = "E_LANE"
    elif not want_json:
        if raw and raw.strip():
            rec["result"] = {"text": raw.strip()}
        else:
            rec["error"] = "E_EMPTY"
    elif rec["result"] is None:
        rec["error"] = "E_EMPTY" if not (raw or "").strip() else "E_NOT_JSON"
    rec["ok"] = rec["error"] is None
    if task.get("fallback") == "paid" and needs_escalation(task, rec):
        if rec["ok"]:
            past["best"] = dict(rec)
        if hold == "all" or (hold == "lane" and rec["error"] == "E_LANE"):
            past["models"].append({"model": a.model, "host": a.host, "error": rec["error"] or "unusable"})
            write_result(a.cwd, past, "tried.json")
            emit("%s: %s on %s, next model" % (jid, rec["error"] or "unusable", a.model))
            return dict(rec, next_model=True)
        if not rec["ok"] and past["best"]:            # a model before this one did answer: that is the local answer
            rec = dict(past["best"])
        if past["models"]:
            emit("%s: paid step after %s" % (jid, ", ".join("%s (%s)" % (x.get("model"), x.get("error"))
                                                            for x in past["models"])))
    paid_step(task, rec, jid, a.cwd, sys_full, text, max_tokens, want_json, paid_opener, paid_alert)
    rec["seconds"] = round(time.time() - t0, 1)
    write_result(a.cwd, rec)
    paid_marker_done(a.cwd, jid, rec)
    ul = usage_line()
    if ul:
        print(ul, flush=True)
    emit("%s: %s, %d chars in, %d chars out, %d attempt(s), %.0fs" % (
        jid, "ok" if rec["ok"] else rec["error"], len(system) + len(text), len(raw or ""), rec["attempts"],
        rec["seconds"]))
    return rec


def main(argv=None):
    ap = argparse.ArgumentParser(description="prompt job (queue runner): one prompt, JSON back")
    ap.add_argument("--model", required=True)
    ap.add_argument("--host", required=True)
    ap.add_argument("--num-ctx", type=int, default=6144)
    ap.add_argument("--cwd", required=True)
    ap.add_argument("--task-file", required=True)
    ap.add_argument("--hold-paid", choices=("all", "lane", "skip"))
    a = ap.parse_args(argv)
    try:
        if run(a).get("next_model"):
            return NEXT_MODEL_EXIT
    except OSError as e:          # could not even write result.json: the row fails, the API says E_QUEUE
        emit("cannot write result (%s)" % type(e).__name__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
