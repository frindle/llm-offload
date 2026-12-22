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
                                         {"label": "controller", "layers": [36, 45], "n_layers": 45, "status": "WarmingUp"}]}
pre = ("const LANE_LABELS={'studio-db':'Ingen','studio-db-nublar':'Nublar','studio-db-sorna':'Sorna'};global.window={clusterExo:%s,"
       "hostsData:{darkbloom:{cause:'the provider is restarting'}}};" % json.dumps(exo)) + fn("laneLabel") + fn("exoNodeFor") + fn("hostFacts")
r = node(pre + "console.log(JSON.stringify(['studio-db-nublar','studio-db','studio-db-sorna'].map(l => hostFacts({lane:l,idle:true,jobs:[]}))));")
check("exo window: Mac cards show their cluster share", r, [
    {"cls": "run", "bits": ["exo cluster: GLM-5.3-Flash", "18 of 45 layers", "running", "70.1 GB free", "Darkbloom off", "jobs 0"]},
    {"cls": "warn", "bits": ["exo cluster: GLM-5.3-Flash", "9 of 45 layers", "warming up", "Darkbloom off", "jobs 0"]},
    {"cls": "warn", "bits": ["exo cluster: not in the placement", "Darkbloom off", "jobs 0"]}])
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
