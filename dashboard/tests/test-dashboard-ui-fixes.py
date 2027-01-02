#!/usr/bin/env python3
"""Dashboard UI fixes, run under node on the page's own JS: the Unraid card picks the Unraid host, the freshness
stamp does not go stale while a menu holds the refresh, a running tile carries its live-log hook, the Exit codes
legend sits in Finished work, and panel disclosures remember their state. Run: python3 tests/test-dashboard-ui-fixes.py"""
import importlib.util, json, os, re, subprocess, sys, tempfile
from importlib.machinery import SourceFileLoader
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = Path(os.environ.get("DASHBOARD_SRC") or HERE.parent / "src") / "ollama-queue-api.py"
home = tempfile.mkdtemp(prefix="ui-fixes-")
os.symlink(os.environ.get("OLLAMA_PIPELINE_BIN", str(Path(os.environ["HOME"]) / "bin")), os.path.join(home, "bin"))
os.environ["HOME"] = home
ld = SourceFileLoader("qapi_uif", str(SRC))
m = importlib.util.module_from_spec(importlib.util.spec_from_loader("qapi_uif", ld))
ld.exec_module(m)
H = m.FRONTEND_HTML
fails = []


def check(name, got, want):
    ok = got == want
    print(("ok  " if ok else "FAIL") + f": {name}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        fails.append(name)


def fn(name):
    return re.search(r"function %s\(.*?\n\}\n" % name, H, re.S).group(0)


def node(js):
    r = subprocess.run(["node", "-e", js], capture_output=True, text=True)
    return json.loads(r.stdout) if r.returncode == 0 else {"err": r.stderr[-500:]}


# 1. Unraid card: the first non-darkbloom host is NOT automatically Unraid
hosts = [{"name": "box-a", "engine": "ollama", "models": [{"name": "wrong"}], "used_gb": 1},
         {"name": "unraid", "engine": "ollama", "models": [{"name": "right"}], "used_gb": 2}]
r = node("global.window={hostsData:{hosts:%s}};" % json.dumps(hosts) + fn("hostFacts")
         + "console.log(JSON.stringify(hostFacts({lane:'unraid',idle:true,jobs:[]}).bits));")
check("Unraid card names the Unraid host's model", r, ["model right - 2 GB used", "jobs 0"])
r = node("global.window={hostsData:{macs:{'studio-db-sorna':{fresh:false,loaded:[],down:'job j1 has made no progress'}}}};" + fn("hostFacts")
         + "console.log(JSON.stringify(hostFacts({lane:'studio-db-sorna',idle:true,jobs:[]}).bits));")
check("a stalled Studio lane says paused and why, not 'not reporting'", r, ["Lane paused: job j1 has made no progress", "jobs 0"])
# exo window open: each Mac card shows its share of the cluster, never "Darkbloom down" (it is off on purpose)
exo = {"model": "GLM-5.3-Flash", "nodes": [{"label": "Nublar", "layers": [0, 18], "n_layers": 45, "status": "Running", "ram_free_gb": 70.1},
                                         {"label": "Ingen", "layers": [36, 45], "n_layers": 45, "status": "WarmingUp"}]}
pre = ("const LANE_LABELS={'studio-db':'Ingen','studio-db-nublar':'Nublar','studio-db-sorna':'Sorna'};global.window={clusterExo:%s,"
       "hostsData:{darkbloom:{cause:'the provider is restarting'}}};" % json.dumps(exo)) + fn("laneLabel") + fn("exoNodeFor") + fn("hostFacts")
r = node(pre + "console.log(JSON.stringify(['studio-db-nublar','studio-db','studio-db-sorna'].map(l => hostFacts({lane:l,idle:true,jobs:[]}))));")
check("exo window: Mac cards show their cluster share", r, [
    {"cls": "run", "bits": ["cluster: GLM-5.3-Flash", "18 of 45 layers", "running", "70.1 GB free", "Darkbloom off for the cluster", "jobs 0"]},
    {"cls": "warn", "bits": ["cluster: GLM-5.3-Flash", "9 of 45 layers", "warming up", "Darkbloom off for the cluster", "jobs 0"]},
    {"cls": "warn", "bits": ["cluster problem: this Mac is not in it", "Darkbloom off for the cluster", "jobs 0"]}])
# exo window as a Queue row: runner status is the busy signal (exo's task list is empty while it generates)
def exo_row(statuses, error=None):
    x = {"model": "GLM-5.3-Flash", "nodes": [{"label": f"m{i}", "layers": [0, 5], "status": s} for i, s in enumerate(statuses)]}
    if error:
        x["error"] = error
    return node(fn("exoQueueRow") + "const r=exoQueueRow(%s);console.log(JSON.stringify(r&&[r.status,r.where]));" % json.dumps(x))
check("exo row: generating reads running", exo_row(["Running", "Running"]), ["running", "m0 5 · m1 5 layers"])
check("exo row: idle runners read idle", exo_row(["Ready", "Ready"])[0], "idle")
check("exo row: a warming runner reads loading", exo_row(["Ready", "WarmingUp"])[0], "loading")
check("exo row: an error reads failed", exo_row([], "model not placed")[0], "failed")
r = node(fn("exoQueueRow") + "const r=exoQueueRow({model:'GLM',nodes:[],error:null,step:'waiting for work already running on Ingen',deadline:1});console.log(JSON.stringify([r.status,r.where,r.closes]));")
check("exo row: a starting window says what it waits for, no closing time", r, ["starting", "waiting for work already running on Ingen", ""])
st = json.dumps({"model": "GLM", "nodes": [], "error": None, "step": "waiting for work already running on Ingen", "left": ["Ingen"]})
r = node(pre.replace(json.dumps(exo), st) + "console.log(JSON.stringify(['studio-db','studio-db-sorna'].map(l => hostFacts({lane:l,idle:true,jobs:[]}).bits)));")
check("starting window: the Mac cards say which one is still busy", r, [["cluster starting", "finishing its own work first", "jobs 0"], ["cluster starting", "Darkbloom off for the cluster", "jobs 0"]])
# one Cluster card stands in for the Mac cards; a Mac shows only while it has work of its own, and a cluster job shows once
def cards(window, mine_ingen=()):
    rows = [{"lane": l, "name": n, "idle": False, "jobs": []} for l, n in (("studio-db", "Ingen"), ("studio-db-sorna", "Sorna"), ("studio-db-nublar", "Nublar"), ("unraid", "Unraid"))]
    job = {"id": "c1", "label": "glm-job", "model": "glm-5.3-flash", "host": "http://192.0.2.1:8801", "elapsed_s": 5, "line": "running"}
    rows[0]["jobs"] = ([job] if window.get("nodes") else []) + list(mine_ingen)
    jobs = [{"status": "pending", "model": "glm-5.3-flash"}] * 3 + [{"status": "pending", "model": "other"}]
    block = re.search(r"const NOW_LANES = .*?function laneNowHtml\(rows, jobs\) \{.*?\n\}\n", H, re.S).group(0)
    return node("global.window={clusterExo:%s};const escapeHtml=s=>String(s).replace(/</g,'&lt;');const formatElapsed=s=>s+'s';" % json.dumps(window)
                + block + fn("exoQueueRow")
                + "const h=laneNowHtml(%s,%s);console.log(JSON.stringify({hosts:[...h.matchAll(/data-host=\"([^\"]+)\"/g)].map(m=>m[1]),jobs:h.split('glm-job').length-1,own:h.includes('own-job'),waiting:h.includes('3 jobs waiting'),share:/Nublar 40%%/.test(h),step:h.includes('waiting for work')}));" % (json.dumps(rows), json.dumps(jobs)))
c = cards(exo)
check("cluster open: one Cluster card, no Mac cards", [h for h in c.get("hosts", [c]) if h != "unraid"], ["cluster"])
check("cluster open: its job shows once, with jobs waiting and each Mac's share", [c.get(k) for k in ("waiting", "share")], [True, True])
check("cluster open: the job is listed in one place only", c.get("jobs", 0) >= 1 and c.get("hosts", []).count("cluster") == 1, True)
c = cards(json.loads(st), [{"id": "o1", "label": "own-job", "model": "qwen", "host": "studio-db", "elapsed_s": 9, "line": "running"}])
check("cluster starting: a Mac still working keeps its card, and the card says what it waits for", [[h for h in c.get("hosts", [c]) if h != "unraid"], c.get("own"), c.get("step")], [["cluster", "studio-db"], True, True])
r = node("const formatElapsed=s=>s+'s';" + fn("livelogNowText") + "const card={querySelector:c=>({textContent:c==='.lane-line'?'iter 3 of 24':'75s'})};"
         "console.log(JSON.stringify([livelogNowText(card,12),livelogNowText(null,900),livelogNowText(null,null)]));")
check("live log says what the job is doing now and how long the log has been quiet", r, ["iter 3 of 24 \u00b7 75s \u00b7 last log line 12s ago", "not running now \u00b7 last log line 900s ago", "not running now"])
r = node("const CSS={escape:s=>s};" + fn("livelogNext") + "const page=run=>({querySelector:s=>run.find(j=>s.includes('livelog=\"')?s.includes('\"'+j.id+'\"'):s.includes('\"'+j.lane+'\"'))||null});"
         "const end={scrollHeight:900,scrollTop:400,clientHeight:500},up={scrollHeight:900,scrollTop:0,clientHeight:500},b=page([{id:'b',lane:'studio-db'}]);"
         "console.log(JSON.stringify([livelogNext('b','studio-db',b,end),(livelogNext('a','studio-db',b,end)||{}).id,livelogNext('a','studio-db',b,up),livelogNext('a',undefined,b,end),livelogNext('a','cpu',b,end)]));")
check("an open log window moves to the lane's next job, unless it still runs, the reader is scrolled up, or it is a history log", r, [None, "b", None, None, None])
check("exo row: no window, no row", node(fn("exoQueueRow") + "console.log(JSON.stringify(exoQueueRow(null)));"), None)

# 2. stamp: a held refresh (open menu) is not 'refresh failing'
r = node("const el={classList:{toggle(a,b){this.s=b}},textContent:''};global.document={getElementById:()=>el};global.window={_refreshOkAt:1};"
         "const _pageT0=0;let held=true;function menuHoldsRefresh(){return held}" + fn("stampUpdated")
         + "stampUpdated();const a=el.classList.s;held=false;stampUpdated();console.log(JSON.stringify([a,el.classList.s]));")
check("stamp stays fresh while a menu holds the refresh", r, [False, True])

# 3. running tile opens the live log
check("running lane tile carries a live-log hook", 'data-livelog="${escapeHtml(x.id)}"' in H and ".lane-card[data-livelog]" in H, True)

# 4. legend lives in Finished work, not the Queue head
q = re.search(r'id="activePanel">.*?</section>', H, re.S).group(0)
f = re.search(r'id="finishedPanel">.*?</section>', H, re.S).group(0)
check("Exit codes legend moved to Finished work", ("Exit codes" in q, "Exit codes" in f), (False, True))

# 5. disclosures remember their state
check("panel disclosures persist their open state", "'__d_' + d.id" in H, True)
# 6. cpu tiles have no live-log hook
src = SRC.read_text()
check("cpu tiles carry no live-log hook", "r.lane === 'cpu' ? ''" in src, True)

# 7. #stalledPanel is one scroll area, not a nested list cap
check("stalledPanel has a single scroll cap",
      (not re.search(r"#stalledPanel > \.list", src), bool(re.search(r"#stalledPanel \{[^}]*max-height: 60vh", src))), (True, True))

# 8. _job_summary emits pause_reason
body = src[src.index("def _job_summary"):]
check("_job_summary includes pause_reason", '"pause_reason"' in body[:body.index("gpu_exclusive")], True)
sys.exit(1 if fails else 0)
