#!/usr/bin/env python3
"""Tests for the paid prompt-job fallback (prompt_paid.py + prompt_jobs.py fields + prompt-json-runner.py).
Fake opener / local fake HTTP server, temp dirs; no real network or key.   python3 test-prompt-paid.py"""
import argparse
import contextlib
import importlib
import importlib.util
import io
import json
import http.client
import os
import stat
import sys
import tempfile
import threading
import urllib.error
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.machinery import SourceFileLoader
from pathlib import Path

BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))
FAILS, N = [], [0, 0]
TOK = "t" * 32
AUTH = {"Authorization": "Bearer " + TOK}
KEY = "FAKEKEY-0123456789-not-real"
SECRET = "Order 4471 for ZEBRA-MARKER-9"
os.environ["QUEUE_PROMPT_TOKEN"] = TOK
TMP = Path(tempfile.mkdtemp(prefix="ppaid-"))
os.environ["QEL_DIR"] = str(TMP / "qel")
kf = TMP / "key"
kf.write_text(KEY)
kf.chmod(0o600)
os.environ["PROMPT_PAID_KEY_FILE"] = str(kf)
os.environ["PROMPT_PAID_APPS"] = "good-app"
os.environ["PROMPT_JOB_RETRY_S"] = "0"
for v in ("PROMPT_PAID_MODEL", "PROMPT_PAID_SHADOW_MODEL", "ANTHROPIC_API_KEY"):
    os.environ.pop(v, None)
import prompt_jobs as PJ  # noqa: E402
import prompt_paid as PP  # noqa: E402


def chk(name, cond, detail=""):
    N[0] += 1
    if not cond:
        FAILS.append(name)
        print("FAIL", name, detail)


def load(name, file):
    loader = SourceFileLoader(name, str(BIN / file))
    spec = importlib.util.spec_from_loader(name, loader)
    m = importlib.util.module_from_spec(spec)
    loader.exec_module(m)
    return m


R = load("pp_runner", "prompt-json-runner.py")


class Resp:
    def __init__(self, d):
        self.b = json.dumps(d).encode()

    def read(self):
        return self.b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeAPI:
    """Injected opener: answers in order; records (model, key header) per call."""

    def __init__(self, answers, tin=100, tout=20, delay=0):
        self.answers, self.calls, self.tin, self.tout, self.delay = list(answers), [], tin, tout, delay
        self.bodies = []
        self.lock = threading.Lock()

    def __call__(self, req, timeout=None):
        body = json.loads(req.data)
        with self.lock:
            self.calls.append((body["model"], req.get_header("X-api-key"), body["max_tokens"]))
            self.bodies.append(body)
            a = self.answers.pop(0) if self.answers else "{}"
        if self.delay:
            import time
            time.sleep(self.delay)
        if isinstance(a, Exception):
            raise a
        if isinstance(a, dict):     # a full response override
            return Resp(a)
        return Resp({"content": [{"type": "text", "text": a}], "stop_reason": "end_turn",
                     "usage": {"input_tokens": self.tin, "output_tokens": self.tout}})


def http_err(code, body=None):
    import io as _io
    return urllib.error.HTTPError("u", code, "x", {}, _io.BytesIO(body) if body is not None else None)


ALERTS = []


def alert_rec(title, msg, key):
    ALERTS.append((title, msg, key))


def set_models(primary="claude-sonnet-5-5", shadow=""):
    PP.CONFIGURED_MODEL, PP.SHADOW_MODEL = primary, shadow


def job(task, local_answers, opener, name=None, paid_app="good-app"):
    """Run the runner in <qel>/prompt-jobs/<name>; -> (rec, disk, stdout, task_text, local_calls)."""
    base = TMP / "qel" / "prompt-jobs"
    N[1] += 1
    name = name or "%012x" % (0xa00000 + N[1])
    d = base / name
    d.mkdir(parents=True, exist_ok=True)
    t = {"system": "s", "text": SECRET, "json": True, "max_tokens": 512}
    t.update(task)
    if t.get("fallback"):
        t.setdefault("app", paid_app)
    (d / "task.json").write_text(json.dumps(t))
    it, seen = iter(local_answers), []

    def call(sy, us):
        seen.append(1)
        a = next(it)
        if isinstance(a, Exception):
            raise a
        return a
    a = argparse.Namespace(model="m", host="h", num_ctx=1, cwd=str(d), task_file=str(d / "task.json"))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rec = R.run(a, call=call, paid_opener=opener, paid_alert=alert_rec)
    disk = json.loads((d / "result.json").read_text())
    return rec, disk, buf.getvalue(), (d / "task.json").read_text(), seen


def fresh():
    for f in (TMP / "qel").glob("paid-burn.tsv*"):
        f.unlink()
    for f in (TMP / "qel").glob("shadow-compare.tsv"):
        f.unlink()
    for f in (TMP / "qel" / getattr(PP, "STARTED_DIR", "paid-started")).glob("*"):
        f.unlink()
    del ALERTS[:]
    os.environ["PROMPT_PAID_APPS"] = "good-app"
    os.environ["PROMPT_PAID_KEY_FILE"] = str(kf)
    for v in ("PROMPT_PAID_DAILY_USD", "PROMPT_PAID_MONTHLY_USD"):
        os.environ.pop(v, None)
    set_models()


def ledger():
    p = TMP / "qel" / "paid-burn.tsv"
    return [ln.split("\t") for ln in p.read_text().splitlines()] if p.exists() else []


class FakeQ:
    def __init__(self):
        self.state = {"jobs": []}

    def _Locked(self):
        outer = self

        class L:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def load(self):
                return outer.state

            def save(self, s):
                outer.state = s
        return L()


def post(app, **kw):
    d = {"app": app, "ref": "r" + str(N[0]), "system": "s", "text": "hello"}
    d.update(kw)
    post.q = FakeQ()
    return PJ.handle(post.q, "POST", "/api/prompt-jobs", AUTH, json.dumps(d).encode(), base=TMP / "qel" / "prompt-jobs")


def t_api():
    fresh()
    chk("unlisted app -> 403", post("other-app", fallback="paid")[0] == 403 and post("other-app", fallback="sonnet")[1]["error"] == "paid_not_allowed")
    chk("bad fallback value -> 400", post("good-app", fallback="gpt")[1] == {"error": "bad_fallback", "detail": 'fallback must be "paid" (or "sonnet")'})
    chk("bad value beats the allow-list", post("other-app", fallback="opus")[0] == 400)
    st, out = post("good-app", fallback="paid", required=["a"], escalate_if={"key": "k", "in": ["x"]})
    chk('fallback "paid" accepted', st == 202, (st, out))
    chk('"sonnet" alias accepted', post("good-app", fallback="sonnet")[0] == 202)
    tj = json.loads((TMP / "qel" / "prompt-jobs" / out["id"] / "task.json").read_text())
    chk("fields saved in task.json", tj["fallback"] == "paid" and tj["required"] == ["a"] and tj["escalate_if"]["in"] == ["x"] and KEY not in json.dumps(tj))
    chk("required > 12 -> 400", post("good-app", fallback="paid", required=["k"] * 13)[0] == 400)
    chk("escalate_if > 8 values -> 400", post("good-app", fallback="paid", escalate_if={"key": "k", "in": ["v"] * 9})[0] == 400)
    chk("required not strings -> 400", post("good-app", fallback="paid", required=[1])[0] == 400)
    chk("paid_now needs fallback", post("good-app", paid_now=True)[0] == 400)
    chk("paid_now allowed with fallback", post("good-app", fallback="paid", paid_now=True)[0] == 202)
    chk("no fallback from unlisted app is fine", post("other-app")[0] == 202)
    for kw, want in (({"fallback": "paid"}, True), ({"fallback": "sonnet"}, True), ({"fallback": "paid", "paid_now": True}, False), ({}, False)):
        post("good-app", **kw)
        chk("the row lets the queue switch a Mac only before a paid call: %s" % kw, post.q.state["jobs"][-1]["paid_fallback"] is want)
    st, out = PJ.handle(FakeQ(), "GET", "/api/prompt-jobs/paid-burn", AUTH, base=TMP / "qel" / "prompt-jobs")
    chk("paid-burn route", st == 200 and set(out) >= {"day_usd", "month_usd", "day_cap", "month_cap", "calls_today", "calls_month",
                                                      "month_usd_by_model", "shadow_agree_rate"} and out["day_cap"] == 2.0 and out["month_cap"] == 15.0, out)
    chk("paid-burn needs the token", PJ.handle(FakeQ(), "GET", "/api/prompt-jobs/paid-burn", {})[0] == 401)
    v = PJ.view("a" * 12, {}, None, {"ok": True, "result": {}, "model": "m", "lane": "anthropic", "escalated": True, "escalation": "used"})
    chk("view passes escalation + lane anthropic", v["lane"] == "anthropic" and v["escalated"] is True and v["escalation"] == "used")


def t_runner():
    fresh()
    fb = {"fallback": "paid", "escalate_if": {"key": "act", "in": ["review"]}, "required": ["act"]}
    api = FakeAPI([])
    rec, disk, out, tj, seen = job(fb, ['{"act": "ingest"}'], api)
    chk("local ok -> no paid call", not api.calls and rec["escalation"] == "not_needed" and rec["escalated"] is False and rec["result"] == {"act": "ingest"})
    chk("local record present, no answer text", disk["local"] == {"ok": True, "model": "m", "lane": None, "error": None} or disk["local"]["ok"])
    api = FakeAPI(['{"act": "ingest", "why": "paid"}'])
    rec, disk, out, tj, _ = job(fb, ["nope", "still nope"], api)
    chk("local not JSON -> paid used", rec["escalation"] == "used" and rec["escalated"] and rec["lane"] == "anthropic"
        and rec["model"] == "claude-sonnet-5-5" and rec["ok"] and rec["result"]["why"] == "paid" and rec["local"]["error"] == "E_NOT_JSON", rec)
    chk("call params", api.calls[0][2:] == (512,) and api.calls[0][1] == KEY)
    chk("ledger books actual usage", ledger() and ledger()[0][3:6] == ["100", "20", "%.6f" % (100 * 2e-6 + 20 * 10e-6)]
        and ledger()[0][6:] == ["claude-sonnet-5-5", "primary"] and ledger()[0][2] == "good-app", ledger())
    chk("ledger 0600", stat.S_IMODE((TMP / "qel" / "paid-burn.tsv").stat().st_mode) == 0o600)
    chk("key not in result/task/stdout", KEY not in json.dumps(disk) and KEY not in tj and KEY not in out and SECRET not in out)
    api = FakeAPI(['{"act": "ingest"}'])
    rec = job(fb, ['{"other": 1}'], api)[0]
    chk("required key missing -> paid used", rec["escalation"] == "used" and len(api.calls) == 1)
    api = FakeAPI(['{"act": "ignore"}'])
    rec = job(fb, ['{"act": "review"}'], api)[0]
    chk("escalate_if match -> paid used", rec["escalation"] == "used" and rec["result"] == {"act": "ignore"})
    fresh()
    os.environ["PROMPT_PAID_KEY_FILE"] = str(TMP / "nokey")
    api = FakeAPI([])
    rec = job(fb, ["x", "y"], api)[0]
    chk("no key -> off, local outcome kept", rec["escalation"] == "off" and not api.calls and rec["error"] == "E_NOT_JSON" and not rec["ok"])
    os.environ["PROMPT_PAID_KEY_FILE"] = str(kf)
    os.environ["PROMPT_PAID_DAILY_USD"] = "0.0001"
    api = FakeAPI([])
    rec = job(fb, ["x", "y"], api)[0]
    chk("cap reached -> capped, no call", rec["escalation"] == "capped" and not api.calls and not rec["ok"])
    fresh()
    api = FakeAPI([http_err(500), http_err(502)])
    rec = job(fb, ["x", "y"], api)[0]
    chk("failed paid call keeps local outcome", rec["escalation"] == "failed" and rec["error"] == "E_NOT_JSON" and not rec["ok"] and len(api.calls) == 2)
    chk("each failed attempt books worst case", len(ledger()) == 2 and all(float(r[5]) > 0.005 for r in ledger()), ledger())
    fresh()
    api = FakeAPI([http_err(401)])
    rec = job(fb, ["x", "y"], api)[0]
    chk("401 books nothing, no retry", rec["escalation"] == "failed" and not ledger() and len(api.calls) == 1)
    api = FakeAPI(["not json at all"])
    rec = job(fb, ["x", "y"], api)[0]
    chk("paid answer not JSON -> failed, local kept", rec["escalation"] == "failed" and rec["error"] == "E_NOT_JSON")
    fresh()
    api = FakeAPI([http_err(429), '{"act": "ingest"}'])
    rec = job(fb, ["x", "y"], api)[0]
    chk("one retry on 429", rec["escalation"] == "used" and len(api.calls) == 2 and len(ledger()) == 2)
    os.environ["PROMPT_PAID_APPS"] = ""
    api = FakeAPI([])
    rec = job(fb, ["x", "y"], api)[0]
    chk("runner re-checks the allow-list -> not_allowed", rec["escalation"] == "not_allowed" and not api.calls)
    api = FakeAPI([])
    rec = job({}, ["x", "y"], api)[0]
    chk("no fallback in task -> never paid", rec["escalation"] == "not_needed" and not api.calls)


def t_models():
    for var, other in (("PROMPT_PAID_MODEL", "PROMPT_PAID_SHADOW_MODEL"), ("PROMPT_PAID_SHADOW_MODEL", "PROMPT_PAID_MODEL")):
        for bad in ("claude-fable-5", "claude-opus-4", "gpt-5", "x-sonnet-fable"):
            try:
                PP.pick_model({var: bad}) if var == "PROMPT_PAID_MODEL" else PP.pick_shadow({var: bad})
                chk("refused %s=%s" % (var, bad), False)
            except PP.ModelRefused:
                chk("refused %s=%s" % (var, bad), True)
    chk("sonnet/haiku accepted", PP.pick_model({"PROMPT_PAID_MODEL": "claude-haiku-5-5"}) == "claude-haiku-5-5"
        and PP.pick_shadow({}) == "" and PP.pick_model({}) == "claude-sonnet-5-5")
    for var in ("PROMPT_PAID_MODEL", "PROMPT_PAID_SHADOW_MODEL"):
        os.environ[var] = "claude-opus-4"
        try:
            importlib.reload(PP)
            chk("import refuses %s" % var, False)
        except PP.ModelRefused:
            chk("import refuses %s" % var, True)
        finally:
            os.environ.pop(var)
    os.environ["PROMPT_PAID_MODEL"] = "claude-haiku-5-5"
    importlib.reload(PP)
    chk("model from env", PP.CONFIGURED_MODEL == "claude-haiku-5-5" and PP.usd(PP.CONFIGURED_MODEL, 100_000, 100_000) == 0.06)
    os.environ.pop("PROMPT_PAID_MODEL")
    importlib.reload(PP)
    chk("default model is the hard-coded one", PP.CONFIGURED_MODEL == "claude-sonnet-5-5" and PP.usd(PP.CONFIGURED_MODEL, 1_000_000, 1_000_000) == 12.0)
    R2 = load("pp_runner2", "prompt-json-runner.py")
    chk("runner imports the fresh module", R2 is not None)


def t_shadow():
    global PP
    fresh()
    fb = {"fallback": "paid", "escalate_if": {"key": "act", "in": ["review"]}}
    set_models(shadow="claude-haiku-5-5")
    api = FakeAPI(['{"act": "ingest", "x": 1}', '{"act": "ingest", "note": "SHADOW-TEXT-LEAK"}'])
    rec, disk, out, tj, _ = job(fb, ['{"act": "review"}'], api)
    chk("shadow called after primary", [c[0] for c in api.calls] == ["claude-sonnet-5-5", "claude-haiku-5-5"])
    chk("shadow record", rec["shadow"] == {"model": "claude-haiku-5-5", "ok": True, "value": "ingest", "agrees": True}, rec.get("shadow"))
    chk("shadow text never stored", "SHADOW-TEXT-LEAK" not in json.dumps(disk) and "SHADOW-TEXT-LEAK" not in out)
    cmp = (TMP / "qel" / "shadow-compare.tsv").read_text().split("\t")
    chk("compare row written", cmp[3:] == ["claude-sonnet-5-5", "ingest", "claude-haiku-5-5", "ingest", "1\n"] or cmp[3:8] == ["claude-sonnet-5-5", "ingest", "claude-haiku-5-5", "ingest", "1\n"][:5], cmp)
    chk("compare 0600", stat.S_IMODE((TMP / "qel" / "shadow-compare.tsv").stat().st_mode) == 0o600)
    roles = [r[7] for r in ledger()]
    chk("ledger has model + role for both", roles == ["primary", "shadow"] and ledger()[1][6] == "claude-haiku-5-5")
    b = PP.burn(TMP / "qel")
    chk("burn per-model and agreement", set(b["month_usd_by_model"]) == {"claude-sonnet-5-5", "claude-haiku-5-5"} and b["shadow_agree_rate"] == 1.0 and b["shadow_total"] == 1, b)
    api = FakeAPI(['{"act": "ingest"}', '{"act": "ignore"}'])
    rec = job(fb, ['{"act": "review"}'], api, name="bbbbbbbbbbbb")[0]
    chk("disagreement recorded", rec["shadow"]["agrees"] is False and rec["shadow"]["value"] == "ignore")
    api = FakeAPI(['{"act": "ingest"}', '{"act": "' + "z" * 40 + '"}'])
    rec = job(fb, ['{"act": "review"}'], api, name="cccccccccccc")[0]
    chk("long value stored as <text>", rec["shadow"]["value"] == "<text>" and rec["shadow"]["agrees"] is False)
    api = FakeAPI([])
    rec = job(fb, ['{"act": "ingest"}'], api)[0]
    chk("shadow not called when primary not used", not api.calls and "shadow" not in rec)
    api = FakeAPI([http_err(401)])
    rec = job(fb, ["x", "y"], api)[0]
    chk("shadow not called when primary failed", len(api.calls) == 1 and "shadow" not in rec)
    # cap would block the shadow but not the primary: worst case ~ (300+..)/ ... use a cap between the two
    fresh()
    set_models(shadow="claude-sonnet-5-5")
    worst = PP.usd("claude-sonnet-5-5", -(-len(("s" + R.JSON_HINT + SECRET).encode()) // 3), 512)
    os.environ["PROMPT_PAID_DAILY_USD"] = str(round(worst + 0.0002, 6))
    api = FakeAPI(['{"act": "ingest"}', '{"act": "ingest"}'])
    rec = job(fb, ['{"act": "review"}'], api)[0]
    chk("primary runs, shadow skipped when the cap would block it", rec["escalation"] == "used" and len(api.calls) == 1
        and rec["shadow"]["ok"] is False and rec["shadow"]["value"] is None, (rec.get("shadow"), len(api.calls)))
    fresh()
    set_models(shadow="claude-haiku-5-5")
    api = FakeAPI(['{"act": "ingest"}', '{"act": "ingest"}'])
    rec, disk, _, _, seen = job(dict(fb, paid_now=True), [], api, name="dddddddddddd")
    chk("paid_now skips the local call, calls primary + shadow", not seen and len(api.calls) == 2 and rec["escalation"] == "used"
        and rec["local"] == {"ok": False, "model": "m", "lane": None, "error": "skipped"} and rec["shadow"]["agrees"], rec)
    fresh()
    api = FakeAPI([])
    os.environ["PROMPT_PAID_KEY_FILE"] = str(TMP / "nokey")
    rec = job(dict(fb, paid_now=True), [], api, name="eeeeeeeeeeee")[0]
    chk("paid_now without key -> off", rec["escalation"] == "off" and not rec["ok"])
    os.environ["PROMPT_PAID_KEY_FILE"] = str(kf)
    set_models()


def t_concurrency():
    fresh()
    set_models()
    # cap fits exactly one worst case: two threads race; only one may call
    worst = PP.usd("claude-sonnet-5-5", -(-len(("s" + SECRET).encode()) // 3), 512)
    os.environ["PROMPT_PAID_DAILY_USD"] = str(round(worst * 1.5, 6))
    api = FakeAPI(['{"a": 1}', '{"a": 1}'], tin=len(SECRET), tout=300, delay=0.4)
    res = []

    def go(i):
        res.append(PP.escalate("job%d" % i, "good-app", "s", SECRET, 512, base_dir=TMP / "qel", opener=api)["state"])
    ts = [threading.Thread(target=go, args=(i,)) for i in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    chk("exactly one call passes the cap under the lock", sorted(res) == ["capped", "used"] and len(api.calls) == 1, (res, len(api.calls)))
    os.environ.pop("PROMPT_PAID_DAILY_USD")
    # a second process also sees the booked row
    chk("burn reflects the booking", PP.burn(TMP / "qel")["calls_today"] == 1)
    # real HTTP through urlopen against a local fake server
    got = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            got.append((self.headers.get("x-api-key"), self.headers.get("anthropic-version"), self.path))
            self.rfile.read(int(self.headers["Content-Length"]))
            b = json.dumps({"content": [{"type": "text", "text": '{"a": 2}'}], "usage": {"input_tokens": 5, "output_tokens": 6}}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def log_message(self, *a):
            pass
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    old = PP.API_URL
    PP.API_URL = "http://127.0.0.1:%d/v1/messages" % srv.server_port
    fresh()
    r = PP.escalate("job9", "good-app", "s", "t", 100, base_dir=TMP / "qel")
    PP.API_URL = old
    srv.shutdown()
    chk("real HTTP request shape", r["state"] == "used" and got and got[0][0] == KEY and got[0][1] == PP.API_VERSION and got[0][2] == "/v1/messages", (r, got))
    chk("loose key file refused", (kf.chmod(0o644), PP.read_key())[1] == "" and (kf.chmod(0o600), PP.read_key())[1] == KEY)


class Crash(BaseException):
    pass


def compare_rows():
    p = TMP / "qel" / "shadow-compare.tsv"
    return p.read_text().splitlines() if p.exists() else []


def t_review2():
    fb = {"fallback": "paid", "escalate_if": {"key": "act", "in": ["review"]}}
    # 1. request shape, cut-off answers, 400 handling, clamp
    fresh()
    api = FakeAPI(['{"act": "ok"}'])
    job(fb, ["x", "y"], api)
    b = api.bodies[0]
    chk("sonnet-5-5 request: no temperature, thinking between_tools", "temperature" not in b and b["thinking"] == {"type": "between_tools"}, b)
    fresh()
    set_models(primary="claude-haiku-5-5")
    api = FakeAPI(['{"act": "ok"}'])
    job(fb, ["x", "y"], api)
    chk("haiku-5-5 request: no temperature, thinking disabled", "temperature" not in api.bodies[0] and api.bodies[0]["thinking"] == {"type": "disabled"})
    fresh()
    api = FakeAPI([{"content": [{"type": "text", "text": '{"act": "ok"'}], "stop_reason": "max_tokens", "usage": {"input_tokens": 50, "output_tokens": 512}}])
    rec = job(fb, ["x", "y"], api)[0]
    chk("max_tokens answer is failed, still booked", rec["escalation"] == "failed" and rec["escalation_reason"] == "max_tokens" and not rec["ok"]
        and len(ledger()) == 1 and ledger()[0][3:5] == ["50", "512"], (rec, ledger()))
    fresh()
    secret_body = json.dumps({"error": {"type": "invalid_request_error", "message": "BODY-LEAK " + SECRET}}).encode()
    api = FakeAPI([http_err(400, secret_body)])
    rec, disk, out, tj, _ = job(fb, ["x", "y"], api)
    chk("400: own reason, one call, nothing booked", rec["escalation"] == "failed" and rec["escalation_reason"] == "bad_request"
        and len(api.calls) == 1 and not ledger(), (rec, ledger()))
    chk("400: exactly one alert with the error type, never the body", len(ALERTS) == 1 and "invalid_request_error" in ALERTS[0][1]
        and "BODY-LEAK" not in json.dumps(ALERTS) + out + json.dumps(disk) and SECRET not in json.dumps(ALERTS), ALERTS)
    fresh()
    api = FakeAPI(['{"act": "ok"}'])
    PP.escalate("clampA", "good-app", "s", "t", 5000, base_dir=TMP / "qel", opener=api, alert=alert_rec)
    PP.escalate("clampB", "good-app", "s", "t", 10, base_dir=TMP / "qel", opener=api, alert=alert_rec)
    chk("max_tokens clamped to [64, 1024]", [c[2] for c in api.calls] == [1024, 64], api.calls)
    # 2. exact price table
    chk("exact prices", PP.usd("claude-haiku-4-5", 10**6, 10**6) == 6.0 and PP.usd("claude-sonnet-4-6", 10**6, 10**6) == 18.0
        and PP.usd("claude-sonnet-5-5", 10**6, 10**6) == 12.0 and PP.usd("claude-haiku-5-5", 100_000, 100_000) == 0.06 and PP.usd("claude-haiku-5-5", 10**6, 10**6) == 3.0)
    for var, f in (("PROMPT_PAID_MODEL", PP.pick_model), ("PROMPT_PAID_SHADOW_MODEL", PP.pick_shadow)):
        for bad in ("claude-sonnet-9", "claude-haiku-5-5-20260101", "sonnet"):
            try:
                f({var: bad})
                chk("unlisted id refused %s=%r" % (var, bad), False)
            except PP.ModelRefused:
                chk("unlisted id refused %s=%r" % (var, bad), True)
    try:
        PP.usd("claude-sonnet-9", 1, 1)
        chk("usd refuses unknown model", False)
    except PP.ModelRefused:
        chk("usd refuses unknown model", True)
    # 3. cut connections still produce a result and a ledger row
    for exc in (http.client.IncompleteRead(b"ab", 10), http.client.RemoteDisconnected("x"), ConnectionResetError("x")):
        fresh()
        api = FakeAPI([exc, exc])
        rec, disk, _, _, _ = job(fb, ["x", "y"], api)
        chk("%s: result written, worst case booked" % type(exc).__name__, disk["escalation"] == "failed" and len(ledger()) == 2
            and all(float(r[5]) > 0 for r in ledger()), (disk, ledger()))
    # 4. every attempt booked; started marker
    fresh()
    api = FakeAPI([TimeoutError("t"), '{"act": "ok"}'])
    rec = job(fb, ["x", "y"], api)[0]
    chk("timeout then success books both", rec["escalation"] == "used" and len(ledger()) == 2 and float(ledger()[0][5]) > float(ledger()[1][5]), ledger())
    fresh()
    api = FakeAPI([http_err(500), http_err(400, b"{}")])
    rec = job(fb, ["x", "y"], api)[0]
    chk("500 then 400 books the 500", rec["escalation_reason"] == "bad_request" and len(ledger()) == 1 and float(ledger()[0][5]) > 0.005, ledger())
    fresh()
    api = FakeAPI([])

    def boom(req, timeout=None):
        raise Crash()
    try:
        PP.escalate("crashjob", "good-app", "s", "t", 100, base_dir=TMP / "qel", opener=boom, alert=alert_rec)
    except Crash:
        pass
    r = PP.escalate("crashjob", "good-app", "s", "t", 100, base_dir=TMP / "qel", opener=api, alert=alert_rec)
    chk("rerun after a started call makes no call", not api.calls and r["state"] == "failed" and r["reason"] == "requeued_after_paid_call", (r, api.calls))
    fresh()
    PP._mark_started(PP._marker_path(TMP / "qel", "ffffffffffff"))
    api = FakeAPI(['{"act": "ok"}'])
    rec = job(fb, ["x", "y"], api, name="ffffffffffff")[0]
    chk("runner: requeued job ends failed, reason recorded", not api.calls and rec["escalation"] == "failed"
        and rec["escalation_reason"] == "requeued_after_paid_call" and not ledger(), rec)
    fresh()
    api = FakeAPI([])
    os.environ["PROMPT_PAID_DAILY_USD"] = "0.0001"
    job(fb, ["x", "y"], api)
    chk("a capped job leaves no marker", not list((TMP / "qel" / getattr(PP, "STARTED_DIR", "paid-started")).glob("*")))
    # 5. shadow-compare rows
    fresh()
    set_models(shadow="claude-haiku-5-5")
    api = FakeAPI(['{"act": "a"}', '{"act": "a"}'])
    job({"fallback": "paid"}, ["x", "y"], api)
    chk("no escalate_if -> no shadow call, no compare row", len(api.calls) == 1 and not compare_rows(), (api.calls, compare_rows()))
    api = FakeAPI(['{"act": "a"}', "not json"])
    rec = job(fb, ["x", "y"], api)[0]
    chk("shadow failed -> no compare row, no agrees=0", not compare_rows() and rec["shadow"]["ok"] is False, compare_rows())
    free = "hello world this is text"
    chk("free text is 24 chars", len(free) == 24)
    api = FakeAPI(['{"act": "%s"}' % free, '{"act": "%s"}' % free])
    rec = job(fb, ["x", "y"], api)[0]
    rows = compare_rows()
    chk("free text becomes <text>", len(rows) == 1 and free not in rows[0] and "<text>" in rows[0] and "hello" not in json.dumps(rec["shadow"]), rows)
    api = FakeAPI(['{"act": true}', '{"act": true}'])
    job(fb, ["x", "y"], api)
    api = FakeAPI(['{"act": 3}', '{"act": null}'])
    rec = job(fb, ["x", "y"], api)[0]
    cols = [r.split("\t") for r in compare_rows()]
    chk("bool/number/null kept", cols[1][4] == "true" and cols[1][6] == "true" and cols[1][7] == "1" and cols[2][4] == "3"
        and cols[2][6] == "null" and cols[2][7] == "0", cols)
    chk("short_value rules", PP.short_value("ok_1.x-y") == "ok_1.x-y" and PP.short_value("a b") == "<text>" and PP.short_value("x" * 25) == "<text>"
        and PP.short_value("") == "<text>" and PP.short_value([1]) == "<text>" and PP.short_value({"a": 1}) == "<text>"
        and PP.short_value(None) is None and PP.short_value(True) is True and PP.short_value(2.5) == 2.5)
    set_models()


def t_review3():
    fb = {"fallback": "paid", "escalate_if": {"key": "act", "in": ["review"]}}
    qel = TMP / "qel"
    # 1. ledger that exists but cannot be read/parsed: fail closed (a directory fails even as root)
    fresh()
    os.environ["PROMPT_PAID_DAILY_USD"] = "0.05"
    (qel / "paid-burn.tsv").mkdir()
    api = FakeAPI(['{"act": "ok"}'])
    rec = job(fb, ['{"act": "review"}'], api)[0]
    chk("unreadable ledger: no paid call, local answer kept, capped", not api.calls and rec["escalation"] == "capped"
        and rec["escalation_reason"] == "ledger_unreadable" and rec["result"] is not None, rec)
    (qel / "paid-burn.tsv").rmdir()
    (qel / "paid-burn.tsv").write_bytes(b"\xff\xfe\x00garbage")
    api = FakeAPI(['{"act": "ok"}'])
    rec = job(fb, ["x", "y"], api)[0]
    chk("undecodable ledger: no paid call", not api.calls and rec["escalation"] == "capped", rec)
    (qel / "paid-burn.tsv").write_text("2026-12-02T00:00:00Z\tj\ta\t1\t1\tNOTANUMBER\tm\tprimary\n")
    api = FakeAPI(['{"act": "ok"}'])
    rec = job(fb, ["x", "y"], api)[0]
    chk("unparsable ledger row: no paid call", not api.calls and rec["escalation"] == "capped", rec)
    fresh()
    api = FakeAPI(['{"act": "ok"}'])
    rec = job(fb, ["x", "y"], api)[0]
    chk("missing ledger is $0 spent", rec["escalation"] == "used" and len(api.calls) == 1, rec)
    # 2. markers cleared after the outcome; sweep removes old ones; a live marker still blocks
    mdir = qel / PP.STARTED_DIR
    fresh()
    job(fb, ["x", "y"], FakeAPI(['{"act": "ok"}']), name="aaaaaaaaaa01")
    chk("used job leaves no marker", not list(mdir.glob("*")), list(mdir.glob("*")))
    first = json.loads((qel / "prompt-jobs" / "aaaaaaaaaa01" / "result.json").read_text())
    api = FakeAPI(['{"act": "ok"}'])
    rec = job(fb, ["x", "y"], api, name="aaaaaaaaaa01")
    chk("a finished paid job run again returns its result.json: no local run, no second call, one ledger row",
        rec[0] == first and not rec[4] and not api.calls and len(ledger()) == 1, (rec[0], api.calls, ledger()))
    for code in (400, 401):
        fresh()
        job(fb, ["x", "y"], FakeAPI([http_err(code, b"{}")]), name="aaaaaaaa0%d" % code)
        chk("HTTP %d leaves no marker" % code, not list(mdir.glob("*")), list(mdir.glob("*")))
    fresh()
    mdir.mkdir(exist_ok=True)
    old, new_ = mdir / "oldjob", mdir / "newjob"
    old.touch()
    new_.touch()
    os.utime(old, (1000, 1000))
    PJ.sweep(qel / "prompt-jobs", now=new_.stat().st_mtime + 86400)
    chk("sweep drops markers past retention only", not old.exists() and new_.exists())
    PJ.sweep(qel / "prompt-jobs", now=new_.stat().st_mtime + 30 * 86400)
    chk("sweep at +30 days drops the rest", not new_.exists())
    fresh()
    PP._mark_started(PP._marker_path(qel, "bbbbbbbbbb01"))
    api = FakeAPI(['{"act": "ok"}'])
    rec = job(fb, ["x", "y"], api, name="bbbbbbbbbb01")[0]
    chk("live marker still blocks a requeued job", not api.calls and rec["escalation_reason"] == "requeued_after_paid_call", rec)
    chk("a requeue block keeps the marker after result.json", (mdir / "bbbbbbbbbb01").exists())
    # 3. marker write error keeps the local answer
    fresh()
    shutil_rm = list(mdir.glob("*"))
    for f in shutil_rm:
        f.unlink()
    mdir.rmdir()
    mdir.write_text("not a dir")
    api = FakeAPI(['{"act": "ok"}'])
    rec, disk = job(fb, ['{"act": "review"}'], api)[:2]
    chk("marker write error: no call, local answer written, failed", not api.calls and disk["escalation"] == "failed"
        and disk["result"] is not None and disk["ok"] is True, disk)
    mdir.unlink()
    # 4. shadow only when a compare row can be written
    fresh()
    set_models(shadow="claude-haiku-5-5")
    api = FakeAPI(['{"act": "a"}', '{"act": "a"}'])
    job({"fallback": "paid"}, ["x", "y"], api)
    chk("no escalate_if: shadow not called", len(api.calls) == 1, api.calls)
    api = FakeAPI(['plain', 'plain'])
    job({"fallback": "paid", "json": False, "escalate_if": {"key": "act", "in": ["review"]}}, ["", ""], api)
    chk("text-mode job: shadow not called", len(api.calls) <= 1, api.calls)
    api = FakeAPI(['{"act": "a"}', '{"act": "a"}'])
    job(fb, ["x", "y"], api)
    chk("escalate_if set: shadow called, row written", len(api.calls) == 2 and len(compare_rows()) == 1)
    set_models()
    # 5. SIGTERM mid-call books the worst case; value match anchored
    fresh()
    import signal as _sig

    def term(req, timeout=None):
        os.kill(os.getpid(), _sig.SIGTERM)
        raise AssertionError("not reached")
    try:
        PP.escalate("termjob", "good-app", "s", "t", 100, base_dir=qel, opener=term, alert=alert_rec)
        chk("SIGTERM exits", False)
    except SystemExit as e:
        chk("SIGTERM exits 143", e.code == 143, e.code)
    chk("SIGTERM mid-call books the worst case", len(ledger()) == 1 and float(ledger()[0][5]) > 0, ledger())
    chk("short_value rejects a trailing newline", PP.short_value("abc\n") == "<text>" and PP.short_value("abc") == "abc")
    fresh()


def t_review4():
    """Round-3 defects: reservation before the call, fail-closed ledger parse, shadow pre-check, marker timing, signals."""
    import signal as _sig
    qel = TMP / "qel"
    fb = {"fallback": "paid", "escalate_if": {"key": "act", "in": ["review"]}}
    mdir = qel / PP.STARTED_DIR
    worst = PP.usd("claude-sonnet-5-5", -(-len(("s" + SECRET).encode()) // 3), 512)

    def esc(jid, opener, **kw):
        return PP.escalate(jid, "good-app", "s", SECRET, 512, base_dir=qel, opener=opener, alert=alert_rec, **kw)

    # 1. reservation: a write failure means no call, for 5 jobs
    fresh()
    os.environ["PROMPT_PAID_DAILY_USD"] = str(round(worst * 1.5, 6))
    real_book = PP._book

    def full_disk(*a, **k):
        raise OSError(28, "No space left on device")
    PP._book = full_disk
    try:
        api = FakeAPI(['{"act": "ok"}'] * 5)
        res = [job(fb, ["x", "y"], api)[0] for _ in range(5)]
    finally:
        PP._book = real_book
    chk("booking fails: zero paid calls for 5 jobs", not api.calls and all(r["escalation"] == "failed"
        and r["escalation_reason"] == "ledger_write_failed" for r in res) and not ledger(), (api.calls, res[0]))
    chk("booking fails: one alert, no marker left", ALERTS and not list(mdir.glob("*")), (ALERTS, list(mdir.glob("*"))))
    chk("booking fails: one dedupe key for every job (not per job)", {a[2] for a in ALERTS} == {"paid-ledger-unwritable"},
        [a[2] for a in ALERTS])
    if os.geteuid() != 0:
        fresh()
        (qel / "paid-burn.tsv").write_text("")
        (qel / "paid-burn.tsv").chmod(0o444)
        api = FakeAPI(['{"act": "ok"}'] * 5)
        for _ in range(5):
            job(fb, ["x", "y"], api)
        (qel / "paid-burn.tsv").chmod(0o600)
        chk("ledger 0444: no paid call", not api.calls, api.calls)
    # reservation is in the ledger while the call is in flight, then settled to the real cost
    fresh()
    seen_rows = []

    def peek(req, timeout=None):
        seen_rows.append(ledger())
        return Resp({"content": [{"type": "text", "text": '{"act": "ok"}'}], "stop_reason": "end_turn",
                     "usage": {"input_tokens": 10, "output_tokens": 5}})
    r = esc("resv1", peek)
    chk("reservation row booked before the call", len(seen_rows[0]) == 1 and float(seen_rows[0][0][5]) > 0.005
        and seen_rows[0][0][8] == "R", seen_rows)
    chk("settled to the real cost, one row", r["state"] == "used" and len(ledger()) == 1 and ledger()[0][3:6] == ["10", "5", "%.6f" % (10 * 2e-6 + 5 * 10e-6)]
        and len(ledger()[0]) == 8, ledger())
    # ledger becomes unwritable mid-call (settle fails): the answer is kept, the reservation stays at the worst case
    fresh()
    state = {"fail": False}

    def flaky_settle(*a, **k):
        return False
    real_settle = PP._settle
    PP._settle = flaky_settle
    try:
        r = esc("resv2", FakeAPI(['{"act": "ok"}']))
    finally:
        PP._settle = real_settle
    chk("settle failure: answer kept, worst case stays booked", r["state"] == "used" and len(ledger()) == 1
        and abs(float(ledger()[0][5]) - worst) < 1e-6, (r, ledger()))
    fresh()
    api = FakeAPI([http_err(400, b"{}")])
    esc("resv3", api)
    chk("400 drops the reservation", not ledger())
    # retry cap re-check (cap fits one call, not two)
    fresh()
    os.environ["PROMPT_PAID_DAILY_USD"] = str(round(worst * 1.5, 6))
    api = FakeAPI([http_err(500), '{"act": "ok"}'])
    r = esc("retrycap", api)
    chk("retry capped: only one call, worst case booked", len(api.calls) == 1 and r["state"] == "failed" and len(ledger()) == 1, (r, api.calls))
    # retry meets an unreadable ledger: handled, alert, no second call
    fresh()
    led = qel / "paid-burn.tsv"

    def break_ledger(req, timeout=None):
        led.unlink()
        led.mkdir()
        raise http_err(500)
    r = esc("retryled", break_ledger)
    chk("retry LedgerError handled: failed, no raise, alert", r["state"] == "failed" and any(a[2] == "paid-ledger-unreadable" for a in ALERTS), (r, ALERTS))
    led.rmdir()

    # 2. strict ledger parse
    now_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    good = "%s\tj\ta\t1\t1\t0.010000\tm\tprimary\n" % now_ts
    bad_rows = {"nan": "%s\tj\ta\t1\t1\tnan\tm\tprimary\n" % now_ts, "inf": "%s\tj\ta\t1\t1\tinf\tm\tprimary\n" % now_ts,
                "negative": "%s\tj\ta\t1\t1\t-5\tm\tprimary\n" % now_ts, "bad ts": "garbage\tj\ta\t1\t1\t0.01\tm\tprimary\n",
                "short row": "%s\tj\ta\t1\t1\n" % now_ts, "torn tail": good + good.rstrip("\n")[:-12]}
    for name, row in bad_rows.items():
        fresh()
        os.environ["PROMPT_PAID_DAILY_USD"] = "100"
        os.environ["PROMPT_PAID_MONTHLY_USD"] = "1000"
        led.write_text("%s\tj\ta\t1\t1\t100.000000\tm\tprimary\n" % now_ts + row)
        api = FakeAPI(['{"act": "ok"}'])
        r = esc("strict-" + name.replace(" ", ""), api)
        chk("ledger with a %s row: no call, capped, alert" % name, not api.calls and r["reason"] == "ledger_unreadable"
            and len(ALERTS) == 1 and ALERTS[0][2] == "paid-ledger-unreadable", (r, ALERTS))
        try:
            PP.totals(led, strict=True)
            chk("strict totals raise for %s" % name, False)
        except PP.LedgerError:
            chk("strict totals raise for %s" % name, True)
        chk("report path skips the bad %s row" % name, isinstance(PP.totals(led)[0], float))
    fresh()
    led.write_text(good + good)
    chk("good rows still parse", PP.totals(led, strict=True)[2] == 2)

    # 3. shadow pre-check: no shadow call unless the primary answer is a JSON object with the key
    for name, ans in (("no key", '{"other": 1}'), ("not an object", '[1, 2]'), ("not json", "plain words")):
        fresh()
        set_models(shadow="claude-haiku-5-5")
        api = FakeAPI([ans, '{"act": "ok"}'])
        job(fb, ["x", "y"], api)
        chk("shadow not billed when primary is %s" % name, len(api.calls) <= 1 and not compare_rows() and
            all(r[7] == "primary" for r in ledger()), (api.calls, ledger()))
    fresh()
    set_models(shadow="claude-haiku-5-5")
    api = FakeAPI(['{"act": "ok"}', '{"act": "ok"}'])
    job(fb, ["x", "y"], api)
    chk("shadow still called when the key is there", len(api.calls) == 2 and len(compare_rows()) == 1)
    set_models()

    # 4. marker: present during the shadow call and while result.json is written; cleared only afterwards
    fresh()
    set_models(shadow="claude-haiku-5-5")
    marks = []
    ans = iter(['{"act": "ok"}', '{"act": "ok"}'])

    def watch(req, timeout=None):
        marks.append(len(list(mdir.glob("*"))))
        return Resp({"content": [{"type": "text", "text": next(ans)}], "stop_reason": "end_turn", "usage": {"input_tokens": 1, "output_tokens": 1}})
    job(fb, ["x", "y"], watch)
    chk("marker present for primary and shadow calls, gone after the job", marks == [1, 1] and not list(mdir.glob("*")), marks)
    set_models()
    fresh()
    seen_w = []
    real_w = R.write_result

    def spy_write(cwd, rec):
        seen_w.append(len(list(mdir.glob("*"))))
        real_w(cwd, rec)
    R.write_result = spy_write
    try:
        job(fb, ["x", "y"], FakeAPI(['{"act": "ok"}']))
    finally:
        R.write_result = real_w
    chk("marker still there when result.json is written", seen_w == [1] and not list(mdir.glob("*")), seen_w)
    fresh()

    def kill_write(cwd, rec):
        raise OSError(5, "killed")
    R.write_result = kill_write
    try:
        try:
            job(fb, ["x", "y"], FakeAPI(['{"act": "ok"}']), name="killwrite0001")
        except Exception:  # noqa: BLE001
            pass
    finally:
        R.write_result = real_w
    chk("result.json not written: marker kept (requeue pays no second time)", len(list(mdir.glob("*"))) == 1, list(mdir.glob("*")))
    fresh()

    # runner OSError catch: escalate raising OSError keeps the local answer and still writes result.json
    real_esc = PP.escalate

    def io_boom(*a, **k):       # the marker may already be written when the I/O error hits
        PP._mark_started(PP._marker_path(qel, "ioboom000001"))
        raise OSError(5, "lock")
    PP.escalate = io_boom
    try:
        rec, disk = job(fb, ['{"act": "review"}'], FakeAPI([]), name="ioboom000001")[:2]
    finally:
        PP.escalate = real_esc
    chk("runner catches OSError from escalate", disk["escalation"] == "failed" and disk["escalation_reason"] == "paid_io_error"
        and disk["result"] == {"act": "review"}, disk)
    chk("paid_io_error keeps the marker after result.json", (mdir / "ioboom000001").exists())

    # _mark_started guarded inside escalate (not only by the runner catch)
    fresh()
    mdir.mkdir(exist_ok=True)
    for f in list(mdir.glob("*")):
        f.unlink()
    mdir.rmdir()
    mdir.write_text("not a dir")
    api = FakeAPI(['{"act": "ok"}'])
    try:
        r = esc("markfail", api)
        chk("escalate returns marker_failed without raising", r["state"] == "failed" and r["reason"] == "marker_failed" and not api.calls, r)
    except OSError as e:
        chk("escalate returns marker_failed without raising", False, repr(e))
    mdir.unlink()

    # 5. SIGTERM: marker stays, exactly the worst case booked once, handler restored on every path
    fresh()

    def sentinel(signum, frame):
        pass
    prev = _sig.signal(_sig.SIGTERM, sentinel)
    try:
        def term(req, timeout=None):
            os.kill(os.getpid(), _sig.SIGTERM)
            raise AssertionError("not reached")
        try:
            esc("term2", term)
            chk("SIGTERM exits", False)
        except SystemExit as e:
            chk("SIGTERM exits 143", e.code == 143, e.code)
        chk("SIGTERM books exactly the worst case, once", len(ledger()) == 1 and abs(float(ledger()[0][5]) - worst) < 1e-6, (ledger(), worst))
        chk("SIGTERM leaves the started marker", len(list(mdir.glob("*"))) == 1)
        chk("handler restored after SIGTERM exit", _sig.getsignal(_sig.SIGTERM) is sentinel)
        fresh()
        esc("ok2", FakeAPI(['{"act": "ok"}']))
        chk("handler restored after a normal call", _sig.getsignal(_sig.SIGTERM) is sentinel)
        fresh()
        esc("err2", FakeAPI([http_err(401)]))
        chk("handler restored after an HTTP error", _sig.getsignal(_sig.SIGTERM) is sentinel)

        def other_boom(req, timeout=None):
            raise KeyError("x")
        try:
            esc("kerr2", other_boom)
        except KeyError:
            pass
        chk("handler restored after an unexpected exception", _sig.getsignal(_sig.SIGTERM) is sentinel)
        chk("unexpected exception: reservation row stays", len(ledger()) >= 1 and float(ledger()[-1][5]) > 0)
    finally:
        _sig.signal(_sig.SIGTERM, prev)
    fresh()


def fdpath(fd):
    """The path behind an open fd (Linux /proc, macOS F_GETPATH), or None."""
    try:
        return os.readlink("/proc/self/fd/%d" % fd)
    except OSError:
        pass
    try:
        import fcntl
        return fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0].decode()
    except (AttributeError, OSError, ValueError):
        return None


class RawResp(Resp):
    def __init__(self, raw):
        self.b = raw


def t_review5():
    """Round-4 defects: a requeued finished job, shadow booking failure, durability, usage, caps, alerts, daemon."""
    import inspect
    import signal as _sig
    import urllib.request as _ur
    qel = TMP / "qel"
    fb = {"fallback": "paid", "escalate_if": {"key": "act", "in": ["review"]}}
    mdir = qel / PP.STARTED_DIR
    worst = PP.usd("claude-sonnet-5-5", -(-len(("s" + SECRET).encode()) // 3), 512)
    real_book, real_w, real_fsync = PP._book, R.write_result, os.fsync

    def esc(jid, opener, **kw):
        return PP.escalate(jid, "good-app", "s", SECRET, 512, base_dir=qel, opener=opener, alert=alert_rec, **kw)

    def ok_resp(req=None, timeout=None):
        return Resp({"content": [{"type": "text", "text": '{"act": "ok"}'}], "stop_reason": "end_turn",
                     "usage": {"input_tokens": 10, "output_tokens": 5}})

    def at_worst(row):
        return abs(float(row[5]) - worst) < 1e-6

    def full_disk(*a, **k):
        raise OSError(28, "No space left on device")

    # 1. a finished job that is requeued never pays again (the plain path is in t_review3)
    fresh()
    api = FakeAPI(['{"act": "ok"}'] * 3)
    job(dict(fb, paid_now=True), [], api, name="requeue00001")
    rec = job(dict(fb, paid_now=True), [], api, name="requeue00001")[0]
    chk("paid_now job requeued after finishing: one call, one ledger row", rec["escalation"] == "used"
        and len(api.calls) == 1 and len(ledger()) == 1, (api.calls, ledger()))
    fresh()
    api = FakeAPI([http_err(500), http_err(500), '{"act": "ok"}'])
    job(fb, ["x", "y"], api, name="requeue00002")
    rec, _, _, _, seen = job(fb, ["x", "y"], api, name="requeue00002")
    chk("failed paid job requeued: its result kept, no local run, no new call", rec["escalation"] == "failed"
        and len(api.calls) == 2 and not seen and len(ledger()) == 2, (rec, api.calls))

    # 2. booking failures after something was sent keep the marker
    fresh()
    set_models(shadow="claude-haiku-5-5")

    def book_no_shadow(path, jid, app, tin, tout, cost, now, model="", role="primary", reserved=False):
        if role == "shadow":
            raise OSError(28, "No space left on device")
        return real_book(path, jid, app, tin, tout, cost, now, model, role, reserved)
    PP._book = book_no_shadow
    try:
        api = FakeAPI(['{"act": "ok"}', '{"act": "ok"}'])
        r = esc("shadowbook01", api)
    finally:
        PP._book = real_book
    chk("shadow booking fails after a paid primary: used, marker stays", r["state"] == "used" and len(api.calls) == 1
        and (mdir / "shadowbook01").exists(), (r, api.calls))
    fresh()
    set_models(shadow="claude-haiku-5-5")

    def kill_write(cwd, rec):
        raise OSError(28, "No space left on device")
    PP._book, R.write_result = book_no_shadow, kill_write
    api = FakeAPI(['{"act": "ok"}'] * 4)
    try:
        try:
            job(fb, ['{"act": "review"}'], api, name="shadowbook02")
        except OSError:
            pass
    finally:
        PP._book, R.write_result = real_book, real_w
    rec = job(fb, ['{"act": "review"}'], api, name="shadowbook02")[0]
    chk("shadow booking fails, result.json lost, rerun: the primary is paid once", [c[0] for c in api.calls] == ["claude-sonnet-5-5"]
        and rec["escalation_reason"] == "requeued_after_paid_call", (api.calls, rec))
    set_models()
    fresh()
    n = [0]

    def book_second_fails(*a, **k):
        n[0] += 1
        if n[0] == 2:
            raise OSError(28, "No space left on device")
        return real_book(*a, **k)
    PP._book = book_second_fails
    try:
        api = FakeAPI([http_err(500), '{"act": "ok"}'])
        r = esc("bookretry01", api)
    finally:
        PP._book = real_book
    chk("retry booking fails after a sent attempt: marker stays", r["reason"] == "ledger_write_failed" and len(api.calls) == 1
        and (mdir / "bookretry01").exists(), (r, api.calls))
    fresh()
    PP._book = full_disk
    try:
        api = FakeAPI(['{"act": "ok"}'])
        r = esc("bookfirst01", api)
    finally:
        PP._book = real_book
    chk("first booking fails: nothing sent, escalate clears the marker itself", r["reason"] == "ledger_write_failed"
        and not api.calls and not (mdir / "bookfirst01").exists(), r)

    # 3. durability: ledger row, marker (+ dir), settled ledger and result.json (+ dir) are fsynced; settle is atomic
    fresh()
    synced, at_call = [], {}

    def rec_fsync(fd):
        synced.append(fdpath(fd))
        return real_fsync(fd)

    def rp(p):
        return os.path.realpath(str(p))

    def look(req, timeout=None):
        m = PP._marker_path(qel, "fsync00001")
        at_call.update(ledger=rp(qel / "paid-burn.tsv") in synced, marker=rp(m) in synced, mdir=rp(mdir) in synced)
        return ok_resp()
    cwd = qel / "prompt-jobs" / "fsync00002"
    os.fsync = rec_fsync
    try:
        r = esc("fsync00001", look)
        settle_synced = rp(qel / "paid-burn.tsv.tmp") in synced
        del synced[:]
        job(fb, ["x", "y"], FakeAPI(['{"act": "ok"}']), name="fsync00002")
        result_synced = (rp(cwd / ".result.json.tmp") in synced, rp(cwd) in synced)
    finally:
        os.fsync = real_fsync
    chk("reservation row, marker and marker dir fsynced before the call", r["state"] == "used"
        and at_call == {"ledger": True, "marker": True, "mdir": True}, at_call)
    chk("settled ledger fsynced before its rename", settle_synced)
    chk("result.json fsynced before its rename, then its dir", result_synced == (True, True), result_synced)
    fresh()
    armed = [False]

    def fsync_fails_after_call(fd):      # one transient I/O error, on the first fsync after the call
        if armed[0]:
            armed[0] = False
            raise OSError(5, "Input/output error")
        return real_fsync(fd)

    def arm(req, timeout=None):
        armed[0] = True
        return ok_resp()
    os.fsync = fsync_fails_after_call
    try:
        r = esc("settlefail01", arm)
    finally:
        os.fsync = real_fsync
    chk("settle cut before its rename: the reservation row stays as it was", r["state"] == "used" and len(ledger()) == 1
        and ledger()[0][8:] == ["R"] and at_worst(ledger()[0]), ledger())
    fresh()
    led = qel / "paid-burn.tsv"
    now = datetime.now(timezone.utc)
    for jid, role in (("jobA", "primary"), ("jobB", "primary"), ("jobA", "shadow")):
        PP._book(led, jid, "good-app", 1, 1, 0.5, now, "m", role, reserved=True)
    PP._settle(led, "jobA", "primary", None)
    chk("settle touches only its own (job, role) reservation", [(c[1], c[7]) for c in ledger()]
        == [("jobB", "primary"), ("jobA", "shadow")], ledger())
    fresh()

    # 4. answers without usable usage keep the worst case, with an alert
    for name, u in (("no usage", None), ("negative/str usage", {"input_tokens": -5, "output_tokens": "9"}),
                    ("half usage", {"input_tokens": 10})):
        fresh()
        body = {"content": [{"type": "text", "text": '{"act": "ok"}'}], "stop_reason": "end_turn"}
        if u is not None:
            body["usage"] = u
        r = esc("nousage0001", FakeAPI([body]))
        chk("200 with %s: used, settled at the worst case as a final row, one alert" % name, r["state"] == "used"
            and len(ledger()) == 1 and len(ledger()[0]) == 8 and at_worst(ledger()[0])
            and [a[2] for a in ALERTS] == ["paid-usage-missing:claude-sonnet-5-5"], (ledger(), ALERTS))

    # 5. maybe-billed answers keep the worst case: a 200 with a garbage body, 402/404/413
    fresh()
    r = esc("garbage0001", lambda req, timeout=None: RawResp(b"<html>bad gateway</html>"))
    chk("200 with an unreadable body: failed, worst case stays booked", r["state"] == "failed" and r["reason"] == "unreadable"
        and len(ledger()) == 1 and at_worst(ledger()[0]), (r, ledger()))
    for code in (402, 404, 413):
        fresh()
        api = FakeAPI([http_err(code, b"{}")])
        r = esc("http%d" % code, api)
        chk("HTTP %d: failed, no retry, worst case stays booked" % code, r["reason"] == "http_%d" % code
            and len(api.calls) == 1 and len(ledger()) == 1 and at_worst(ledger()[0]), (r, ledger()))

    # 6. caps: the monthly cap alone blocks; a set but unreadable cap fails closed
    fresh()
    os.environ["PROMPT_PAID_DAILY_USD"] = "100"
    os.environ["PROMPT_PAID_MONTHLY_USD"] = str(round(worst * 0.5, 6))
    api = FakeAPI(['{"act": "ok"}'])
    r = esc("monthcap001", api)
    chk("the monthly cap alone blocks a call", r["state"] == "capped" and not api.calls, r)
    for var in ("PROMPT_PAID_DAILY_USD", "PROMPT_PAID_MONTHLY_USD"):
        for bad in ("abc", "1,50", "inf", "nan", "-1", "1e999"):
            fresh()
            os.environ[var] = bad
            api = FakeAPI(['{"act": "ok"}'])
            r = esc("badcap00001", api)
            chk("%s=%r fails closed: no call" % (var, bad), r["state"] == "capped" and not api.calls, r)
    fresh()
    os.environ["PROMPT_PAID_DAILY_USD"] = " "
    chk("blank cap env = the default", PP.caps() == (PP.DAILY_DEFAULT, PP.MONTHLY_DEFAULT), PP.caps())
    fresh()

    # 7. a shadow_if that raises means no shadow call
    set_models(shadow="claude-haiku-5-5")
    api = FakeAPI(['{"act": "ok"}', '{"act": "ok"}'])

    def broken_if(t):
        raise RuntimeError("x")
    r = esc("shadowerr01", api, shadow_if=broken_if)
    chk("shadow_if raising: no shadow call", r["state"] == "used" and len(api.calls) == 1 and r["shadow_state"] is None, (r, api.calls))
    set_models()

    # 8. paid_now path: the marker is cleared only after result.json is written
    fresh()
    seen_w = []

    def spy_write(cwd, rec):
        seen_w.append((mdir / Path(cwd).name).exists())
        real_w(cwd, rec)
    R.write_result = spy_write
    try:
        job(dict(fb, paid_now=True), [], FakeAPI(['{"act": "ok"}']), name="paidnow0001")
    finally:
        R.write_result = real_w
    chk("paid_now: marker still there when result.json is written, gone after", seen_w == [True]
        and not (mdir / "paidnow0001").exists(), seen_w)

    # 9. SIGTERM mid-call through the runner's main: exit 143, marker and worst-case row stay, the requeue pays nothing
    fresh()
    d = qel / "prompt-jobs" / "termmain0001"
    d.mkdir(parents=True, exist_ok=True)
    (d / "task.json").write_text(json.dumps(dict(fb, system="s", text=SECRET, json=True, max_tokens=512, app="good-app",
                                                 paid_now=True)))

    def term_open(req, timeout=None):
        os.kill(os.getpid(), _sig.SIGTERM)
        raise AssertionError("not reached")
    real_open, code = _ur.urlopen, None
    _ur.urlopen = term_open
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            R.main(["--model", "m", "--host", "h", "--cwd", str(d), "--task-file", str(d / "task.json")])
    except SystemExit as e:
        code = e.code
    finally:
        _ur.urlopen = real_open
    chk("runner main: SIGTERM mid-call exits 143, marker and worst-case row stay, no result.json", code == 143
        and (mdir / "termmain0001").exists() and len(ledger()) == 1 and ledger()[0][8:] == ["R"]
        and not (d / "result.json").exists(), (code, ledger()))
    api = FakeAPI(['{"act": "ok"}'])
    rec = job(dict(fb, paid_now=True), [], api, name="termmain0001")[0]
    chk("runner main: the requeue after SIGTERM makes no call", not api.calls
        and rec["escalation_reason"] == "requeued_after_paid_call", rec)

    # 10. alerts through the real notify-operator.py (standby: nothing is sent anywhere)
    fresh()
    sent = []
    real_run = PP.subprocess.run

    def rec_run(cmd, **kw):
        res = real_run(cmd, **kw)
        sent.append((res.stdout or b"").decode().strip())
        return res
    keys = ("HOME", "QUEUE_STANDBY", "QUEUE_STATE_DIR")
    saved = {k: os.environ.get(k) for k in keys}
    home = TMP / "nhome"
    os.environ.update(HOME=str(home), QUEUE_STANDBY="1", QUEUE_STATE_DIR=str(TMP / "nstate"))
    PP.subprocess.run = rec_run
    try:
        for _ in range(3):
            PP._notify("t", "m", "pp-test-key")
        ok_seq = sent[:]
        del sent[:]
        dj = home / ".ollama-dispatch" / "notify-dedupe.json"
        dj.unlink()
        dj.mkdir()         # the dedupe JSON cannot be saved, as on a full disk
        for _ in range(3):
            PP._notify("t", "m", "pp-test-key-2")
        full_seq = sent[:]
    finally:
        PP.subprocess.run = real_run
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    chk("real notify-operator: one alert, the repeats deduped", ok_seq == ["standby", "deduped", "deduped"], ok_seq)
    chk("dedupe JSON unsavable: the stamp still dedupes", full_seq == ["standby", "deduped", "deduped"], full_seq)

    # 11. daemon orphan recovery: a prompt row whose result.json is written is settled done, never requeued
    q = load("pp_q", "ollama-queue.py")
    d = qel / "prompt-jobs" / "daemon000001"
    d.mkdir(parents=True, exist_ok=True)
    row = {"id": "daemon000001", "label": "prompt-good-app-daemon000001", "host_pref": "prompt",
           "runner": str(BIN / "prompt-json-runner.py"), "status": "running", "pid": 4242, "lane": "http://x",
           "cwd": str(d), "task_file": str(d / "task.json")}
    chk("daemon: a prompt row", q._is_prompt_job(row))
    j = dict(row)
    chk("daemon: no result.json -> not settled (requeued as before)", q._settle_orphaned_prompt_job(j, 4242) is False
        and j["status"] == "running", j)
    (d / "result.json").write_text(json.dumps({"ok": True, "escalation": "used"}))
    with contextlib.redirect_stdout(io.StringIO()):
        settled = q._settle_orphaned_prompt_job(j, 4242)
    chk("daemon: result.json written -> settled done, never re-run", settled is True
        and (j["status"], j["exit_code"], j["pid"], j["lane"]) == ("done", 0, None, None), j)
    chk("daemon: both orphan recovery sites settle prompt rows with a result first",
        inspect.getsource(q.cmd_run).count("_settle_orphaned_prompt_job(") == 2)
    fresh()


for t in (t_api, t_runner, t_models, t_shadow, t_concurrency, t_review2, t_review3, t_review4, t_review5):
    try:
        t()
    except Exception as e:  # noqa: BLE001
        FAILS.append(t.__name__)
        import traceback
        traceback.print_exc()
        print("FAIL", t.__name__, "raised", type(e).__name__, e)
print("ALL PASS (%d checks)" % N[0] if not FAILS else "%d FAILED of %d" % (len(FAILS), N[0]))
sys.exit(1 if FAILS else 0)
