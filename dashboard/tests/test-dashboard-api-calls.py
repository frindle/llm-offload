#!/usr/bin/env python3
"""Claude API runs on the queue page (2026-12-01): ~/bin/claude-api reports each run to POST /api/api-calls; the
queue shows them (a Claude API lane row and a panel) and never dispatches them. Checks the event validation, the
fold (a finished run never goes back to running, a run with no end turns "lost"), the month/today numbers, the
file trim, the routes, and the page's lane row and panel under node. Made-up names and numbers only.
Run: python3 tests/test-dashboard-api-calls.py [--src PATH] [--mutants]
  --mutants applies each revert mutant to the source and expects this test to FAIL on each."""
import importlib.util, json, os, re, subprocess, sys, tempfile, time
from importlib.machinery import SourceFileLoader
from pathlib import Path

HERE = Path(__file__).resolve().parent
REAL_HOME = os.environ["HOME"]
FAILS = []

MUTANTS = [
    ("a late start event reopens a finished run",
     "            if not ended or k not in c:\n                c[k] = v\n        if ev[\"state\"] != \"running\" and not ended:",
     "            c[k] = v\n        if ev[\"state\"] != \"running\":"),
    ("a run with no end stays running forever",
     "        if c[\"state\"] == \"running\" and now - c[\"seen_t\"] > _API_CALL_STALE_S:",
     "        if False:"),
    ("unknown fields are kept",
     "    for k, n in _API_CALL_TEXT:\n        v = body.get(k)",
     "    ev.update({k: v for k, v in body.items() if k not in ev})\n    for k, n in _API_CALL_TEXT:\n        v = body.get(k)"),
    ("the ledger's month spend is ignored",
     "\"spent_usd\": newest[\"month_spent_usd\"] if newest else summed,", "\"spent_usd\": summed,"),
    ("the lane row is never added",
     "  if (api && api.enabled) out.push(apiLaneRow(api));\n", ""),
    ("the POST route is not wired",
     "        if self.path == \"/api/api-calls\":\n            return self._api_call_post()\n", ""),
    ("the file is never trimmed",
     "            if path.stat().st_size > _API_CALL_MAX_BYTES:", "            if False:"),
]


def check(name, got, want):
    ok = got == want
    print(("ok  " if ok else "FAIL") + f": {name}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(name)


def load(src):
    home = tempfile.mkdtemp(prefix="api-calls-")
    os.environ["HOME"] = home
    os.symlink(os.environ.get("OLLAMA_PIPELINE_BIN", str(Path(REAL_HOME) / "bin")), os.path.join(home, "bin"))
    ld = SourceFileLoader("qapi_apicalls", str(src))
    m = importlib.util.module_from_spec(importlib.util.spec_from_loader("qapi_apicalls", ld))
    ld.exec_module(m)
    return m


def node(js):
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True)
    return json.loads(out.stdout) if out.returncode == 0 else {"err": out.stderr[-400:]}


def run(src):
    m = load(src)
    text = Path(src).read_text()
    T = time.mktime((2026, 12, 15, 12, 0, 0, 0, 0, -1))      # local noon, mid-month

    # --- event validation
    ev, why = m._api_call_event({"id": "ca-20261215-1", "state": "running", "name": "review  plex\nqualify",
                                 "model": "claude-sonnet-5-5", "budget_usd": 2, "prompt": "never kept",
                                 "cost_usd": True, "turns": float("nan"), "input_tokens": -4}, now=T)
    check("valid start event: text squeezed, unknown and bad fields dropped", ev,
          {"id": "ca-20261215-1", "state": "running", "t": T, "name": "review plex qualify",
           "model": "claude-sonnet-5-5", "budget_usd": 2})
    check("bad id refused", m._api_call_event({"id": "x", "state": "done"})[0], None)
    check("bad id characters refused", m._api_call_event({"id": "ab/../cd", "state": "done"})[0], None)
    check("unknown state refused", m._api_call_event({"id": "abcdef", "state": "queued"})[0], None)
    check("non-object body refused", m._api_call_event(["abcdef"])[0], None)
    check("long text bounded", len(m._api_call_event({"id": "abcdef", "state": "failed", "error": "e" * 999})[0]["error"]), 200)

    def line(**kw):
        return json.dumps(kw)

    # --- fold and summary
    lines = [
        line(id="run-a1", state="running", t=T - 600, name="plex-review", model="claude-sonnet-5-5", budget_usd=3, cap_usd=200),
        line(id="run-a1", state="done", t=T - 300, cost_usd=1.25, input_tokens=40000, output_tokens=2100, turns=4,
             month_spent_usd=31.5, cap_usd=200),
        line(id="run-b2", state="done", t=T - 200, name="ledger-triage", model="claude-haiku-5-5", cost_usd=0.05),
        line(id="run-b2", state="running", t=T - 199, name="renamed-late", budget_usd=1),   # replayed start
        line(id="run-c3", state="running", t=T - 30, name="dash-fix", model="claude-opus-5-5", budget_usd=5),
        line(id="run-d4", state="running", t=T - 5 * 3600, name="hung", model="m"),
        line(id="run-e5", state="failed", t=T - 100, name="queue-x", model="m", error="budget exceeded", cost_usd=0.4),
        "not json", json.dumps(["list"]), line(id="run-f6", state="weird", t=T), line(id="run-g7", state="done", t="x"),
    ]
    calls = m._api_calls_fold(lines, now=T)
    check("bad lines skipped", sorted(calls), ["run-a1", "run-b2", "run-c3", "run-d4", "run-e5"])
    check("a replayed start keeps a finished run finished, fills only what it lacked",
          (calls["run-b2"]["state"], calls["run-b2"]["name"], calls["run-b2"].get("budget_usd")), ("done", "ledger-triage", 1))
    check("a start with no end after hours is lost", calls["run-d4"]["state"], "lost")
    check("a fresh start is running", calls["run-c3"]["state"], "running")
    s = m._api_calls_summary(lines, now=T)
    check("running list", [(c["id"], c["elapsed_s"], c["budget_usd"]) for c in s["running"]], [("run-c3", 30, 5)])
    check("recent: newest end first, lost included",
          [(c["id"], c["state"]) for c in s["recent"]],
          [("run-e5", "failed"), ("run-b2", "done"), ("run-a1", "done"), ("run-d4", "lost")])
    a1 = next(c for c in s["recent"] if c["id"] == "run-a1")
    check("a finished run's numbers and duration", (a1["cost_usd"], a1["input_tokens"], a1["output_tokens"], a1["elapsed_s"]),
          (1.25, 40000, 2100, 300))
    check("month spend comes from claude-api's ledger when reported",
          (s["month"]["spent_usd"], s["month"]["spent_basis"], s["month"]["cap_usd"], s["month"]["calls"]),
          (31.5, "claude-api ledger", 200, 5))
    check("today", s["today"], {"calls": 5, "cost_usd": 1.7})
    s2 = m._api_calls_summary(lines[2:3], now=T)
    check("with no ledger figure the month is the sum of reported costs",
          (s2["month"]["spent_usd"], s2["month"]["spent_basis"], s2["month"]["cap_usd"]), (0.05, "reported calls", None))
    last_month = [line(id="old-1x", state="done", t=T - 40 * 86400, cost_usd=9, month_spent_usd=99)]
    s3 = m._api_calls_summary(last_month, now=T)
    check("last month's runs do not count this month", (s3["month"]["spent_usd"], s3["month"]["calls"], s3["today"]["calls"]), (0, 0, 0))
    check("nothing reported: disabled", m._api_calls_summary([], now=T)["enabled"], False)

    # --- append and trim
    d = Path(tempfile.mkdtemp(prefix="api-calls-f-"))
    f = d / "api-calls.jsonl"
    old_max = m._API_CALL_MAX_BYTES
    m._API_CALL_MAX_BYTES = 2000
    try:
        for i in range(200):
            m._api_calls_append({"id": "trim-%03d" % i, "state": "done", "t": T + i, "cost_usd": 0.01}, path=f)
    finally:
        m._API_CALL_MAX_BYTES = old_max
    kept = f.read_text().splitlines()
    check("the file stays bounded and keeps the newest whole lines",
          (f.stat().st_size < 4000, all(json.loads(x)["id"].startswith("trim-") for x in kept), json.loads(kept[-1])["id"]),
          (True, True, "trim-199"))

    # --- routes
    check("GET route wired", '        elif self.path == "/api/api-calls":\n            self._json(_cached_response("api-calls", _api_calls_view' in text, True)
    post = text.find('        if self.path == "/api/api-calls":\n            return self._api_call_post()')
    check("POST route sits behind the queue's write auth",
          post > 0 and text.rfind("if not self.path.startswith(\"/api/cpu/\") and not self._require_write_auth():", 0, post)
          > text.rfind("    def do_POST(self):", 0, post), True)

    # --- page: lane row and panel under node
    html = m.FRONTEND_HTML
    lm = re.search(r"const NOW_LANES = .*?function laneNowHtml\(rows\) \{.*?\n\}\n", html, re.S)
    pm = re.search(r"function apiCallRowsHtml\(d\) \{.*?\n\}\n", html, re.S)
    check("page helpers present", (bool(lm), bool(pm)), (True, True))
    check("panel and poller on the page",
          ('id="apiCallsPanel" hidden' in html, "fetch('/api/api-calls')" in html, "window.apiCalls = await r.json();" in html),
          (True, True, True))
    if not (lm and pm):
        return
    pre = ("const escapeHtml=s=>String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/\"/g,'&quot;');"
           "const formatElapsed=s=>s==null?'?':Math.round(s)+'s';\n"
           + lm.group(0) + "\n" + pm.group(0) + "\n")
    api = {"enabled": True, "running": [{"id": "run-c3", "name": "dash-fix", "model": "claude-opus-5-5", "budget_usd": 5,
                                         "elapsed_s": 30, "state": "running", "started": T - 30}],
           "recent": [{"id": "run-a1", "name": "<b>x", "model": "claude-sonnet-5-5", "state": "done", "cost_usd": 1.25,
                       "input_tokens": 40000, "output_tokens": 2100, "elapsed_s": 300, "started": T - 600}],
           "month": {"spent_usd": 31.5, "cap_usd": 200, "calls": 5}, "today": {"calls": 2, "cost_usd": 1.3}}
    r = node(pre + "const api=" + json.dumps(api) + ";const rows=laneNowRows([],[],[],[],null,api);"
             "const idle=laneNowRows([],[],[],[],null,Object.assign({},api,{running:[]}));"
             "const off=laneNowRows([],[],[],[],null,{enabled:false});const none=laneNowRows([],[],[],[],null);"
             "console.log(JSON.stringify({rows, html: laneNowHtml(rows), idle: laneNowHtml(idle), off: off.length, none: none.length,"
             "table: apiCallRowsHtml(api)}));")
    rows = r.get("rows") or []
    check("node ran the page's code", r.get("err"), None)
    check("the Claude API lane follows the three queue lanes", [x["lane"] for x in rows], ["studio-db", "unraid", "cpu", "api"])
    run_row = rows[3]["jobs"][0] if len(rows) > 3 and rows[3]["jobs"] else {}
    check("running API call row", (run_row.get("label"), run_row.get("model"), run_row.get("host"), run_row.get("elapsed_s"), run_row.get("line")),
          ("dash-fix", "claude-opus-5-5", "Anthropic API (credits)", 30, "budget $5.00 - $31.50 of $200 this month"))
    check("idle API lane shows the month against the cap", "Claude API</span>: <span class=\"lane-wait\">idle - $31.50 of $200 this month" in r.get("idle", ""), True)
    check("no API lane when nothing was reported or no data", (r.get("off"), r.get("none")), (3, 3))
    t = r.get("table", "")
    check("panel rows: running shows its budget, done shows cost and tokens",
          ("budget $5.00" in t, "$1.25" in t, "40.0k / 2.1k" in t, "5m" in t or "300s" in t), (True, True, True, True))
    check("panel escapes names", "<b>x" in t, False)
    many = dict(api, running=[], recent=[dict(api["recent"][0], id="r%d" % i, name="job%d" % i) for i in range(12)])
    r2 = node(pre + "const d=" + json.dumps(many) + ";console.log(JSON.stringify({head: apiCallRowsHtml(Object.assign({}, d, {skip:0,take:5})),"
              "rest: apiCallRowsHtml(Object.assign({}, d, {skip:5}))}));")
    check("panel shows 5 runs, the other 7 go to the collapsed list",
          (r2.get("head", "").count("<tr "), r2.get("rest", "").count("<tr ")), (5, 7))
    check("panel page has the collapsed older-runs details", 'id="apiCallsOlder" hidden' in html, True)

    cm = re.search(r"function splitStaleRunners\(runners\) \{.*?\n\}\n// Back-to-back.*?function collapseRepeats\(rows\) \{.*?\n\}\n", html, re.S)
    check("cpu lane helpers present", bool(cm), True)
    if cm:
        rr = node(cm.group(0) + "console.log(JSON.stringify({sp: splitStaleRunners([{id:'a',seen_s_ago:5},{id:'b',seen_s_ago:3146387},{id:'c'}]),"
                  "cr: collapseRepeats([['done','graphify','fake-label','b1','r1','3s'],['done','graphify','fake-label','b1','r1','4s'],"
                  "['done','graphify','fake-label','b1','r1','5s'],['done','other','fake-label','b1','r1','1s'],"
                  "['done','graphify','fake-label','b1','r1','2s']])}));")
        check("runners silent over 24h are counted, not listed",
              ([x["id"] for x in rr["sp"]["live"]], rr["sp"]["stale"]), (["a", "c"], 1))
        check("back-to-back identical rows collapse into one with a count",
              ([(x[1], x[2], x[5]) for x in rr["cr"]]),
              [("graphify", "fake-label x3", "3s"), ("other", "fake-label", "1s"), ("graphify", "fake-label", "2s")])


def main():
    src = Path(sys.argv[sys.argv.index("--src") + 1]) if "--src" in sys.argv else HERE.parent / "src" / "ollama-queue-api.py"
    if "--mutants" in sys.argv:
        text = src.read_text()
        bad = 0
        for name, old, new in MUTANTS:
            if old not in text:
                print(f"FAIL: mutant anchor missing: {name}"); bad += 1; continue
            tmp = src.parent / ".mutant-ollama-queue-api.py"     # next to its sibling modules
            tmp.write_text(text.replace(old, new, 1))
            try:
                r = subprocess.run([sys.executable, __file__, "--src", str(tmp)], capture_output=True, text=True)
            finally:
                tmp.unlink(missing_ok=True)
            red = r.returncode != 0 and "FAIL:" in r.stdout and "crashed" not in r.stdout
            print(("ok  " if red else "FAIL") + f": mutant goes red -- {name}")
            bad += 0 if red else 1
        return 1 if bad else 0
    try:
        run(src)
    except Exception as e:
        import traceback; traceback.print_exc(); FAILS.append(f"crashed: {e}")
    print(f"\n{len(FAILS)} failure(s)" if FAILS else "\nALL PASSED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
