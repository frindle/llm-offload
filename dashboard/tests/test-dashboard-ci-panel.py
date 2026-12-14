#!/usr/bin/env python3
"""CI panel on the queue dashboard. Runs the page's own JS (ciSummaryText / renderCiPanel / renderCpuQueue and the
helpers between cpuQueueRows and renderSummary) under node with a stub DOM and the page's real escapeHtml.
Proves: an old payload (no ci_vms / ci_active) hides the panel and throws nothing; queued + running rows show the right
times, summary line and links; a script string in branch is escaped; a bad repo gets no link; a queued row waiting
over 30 min is amber (class held); the Queue count line says "<n> CI waiting" and CI never becomes a GPU/CPU queue row.
Run: python3 test-dashboard-ci-panel.py [--src PATH]"""
import importlib.util, json, os, re, subprocess, sys, tempfile
from importlib.machinery import SourceFileLoader
from pathlib import Path

HERE = Path(__file__).resolve().parent
REAL_HOME = os.environ["HOME"]
FAILS = []
DEFAULT_SRC = Path(os.environ.get("DASHBOARD_SRC") or HERE.parent / "src") / "ollama-queue-api.py"
NOW = 1_800_000_000


def check(name, got, want):
    ok = got == want
    print(("ok  " if ok else "FAIL") + f": {name}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(name)


MOD = []


def html_of(src):
    home = tempfile.mkdtemp(prefix="ci-panel-")
    os.environ["HOME"] = home
    os.environ["CPU_LANE_DIR"] = os.path.join(home, "lane")
    os.symlink(os.environ.get("OLLAMA_PIPELINE_BIN", str(Path(REAL_HOME) / "bin")), os.path.join(home, "bin"))
    ld = SourceFileLoader("qapi_ci", str(src))
    m = importlib.util.module_from_spec(importlib.util.spec_from_loader("qapi_ci", ld))
    ld.exec_module(m)
    MOD.append(m)
    return m.FRONTEND_HTML


def node(js):
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True)
    return json.loads(out.stdout) if out.returncode == 0 else {"err": out.stderr[-600:]}


STUB = r"""
const els = {};
const mk = (id) => els[id] || (els[id] = {id, textContent: '', hidden: false, innerHTML: '', dataset: {},
  children: [], appendChild(c){ this.children.push(c); }, addEventListener(){}, querySelectorAll(){ return []; },
  querySelector(){ return mk(id + '>tbody'); }});
global.window = {};
global.document = {getElementById: mk, querySelectorAll: () => [], querySelector: () => null, createElement: () => ({dataset: {}, classList: {add(){}}})};
"""


def row(**kw):
    r = {"repo": "acme/widgets", "run_id": 111, "job_id": 222, "state": "queued", "started": NOW - 120, "ended": None,
         "vm_seconds": None, "reason": "", "runner": "ci-runner-1", "updated": NOW - 60,
         "branch": "main", "workflow": "build", "job": "unit"}
    r.update(kw)
    return r


def run(src):
    html = html_of(src)
    esc = re.search(r"function escapeHtml\(t\) \{.*?\n\}\n", html, re.S)
    m = re.search(r"const CI_WAIT_AMBER_S.*?\nfunction renderSummary\(", html, re.S)
    check("ci helpers + escapeHtml present", bool(esc and m), True)
    if not (esc and m):
        return
    cpu = re.search(r"function cpuQueueRows\(d\) \{.*?\nconst CI_WAIT_AMBER_S", html, re.S)
    code = STUB + esc.group(0) + (cpu.group(0).rsplit("const CI_WAIT_AMBER_S", 1)[0] if cpu else "") \
        + "const CI_WAIT_AMBER_S" + m.group(0).split("const CI_WAIT_AMBER_S", 1)[1].rsplit("function renderSummary(", 1)[0]
    # the page wires the poll and the tile
    for needle in ('id="ciPanel" hidden', "renderCiPanel(d);", "CI waiting"):
        check(f"page wires {needle}", needle in html, True)

    def go(d, extra="", now=NOW):
        return node(code + "window.cpuLaneData=" + json.dumps(d) + ";" + extra +
                    f"renderCiPanel(window.cpuLaneData, {now});"
                    "console.log(JSON.stringify({hidden: els.ciPanel.hidden, sum: els.ciSummary.textContent, body: els.ciBody.innerHTML,"
                    "rec: els.ciRecentBody.innerHTML, recHidden: els.ciRecent.hidden}));")

    # 1. old payloads
    for name, d in (("no CI fields", {"enabled": True, "running": []}), ("empty object", {}),
                    ("ci rows only, no ci_vms/ci_active", {"ci": [row(state="done")]}),
                    ("junk types", {"ci_active": "x", "ci_vms": None, "ci": 5})):
        r = go(d, "els.ciPanel = {hidden: false};els.ciSummary={};els.ciBody={};els.ciRecentBody={};els.ciRecent={};")
        check(f"old payload ({name}): panel hidden, no throw", r.get("hidden"), True)
    r = node(code + "renderCiPanel(undefined, 1); renderCiPanel(null); console.log(JSON.stringify({ok: 1}));")
    check("undefined/null data does not throw", r, {"ok": 1})
    r = node(code + "window.cpuLaneData={};const n=cpuQueueCounts(window.cpuLaneData);window.lastQueueQ={bundles:1,jobs:1};renderCpuQueue();"
             "console.log(JSON.stringify(els.activeCount.textContent));")
    check("old payload: queue line unchanged", r, "1 bundle · 1 job")

    # 2. queued + running
    d = {"ci_vms": {"max": 4, "running": 1, "queued": 2, "oldest_queued_s": 725, "stale": 3},
         "ci_active": [row(state="running", job_id=1, started=NOW - 3725, branch="feat/x", job="itest", runner="vm-a"),
                       row(state="queued", job_id=2, started=NOW - 725, branch="main"),
                       row(state="queued", job_id=3, started=None, updated=NOW - 45, branch="dev")],
         "ci": [row(state="done", job_id=9, vm_seconds=312, branch="main"), row(state="failed", job_id=8, vm_seconds=45),
                row(state="queued", job_id=7), row(state="running", job_id=6)]}
    r = go(d)
    check("panel shown", r.get("hidden"), False)
    check("summary line", r.get("sum"), "VMs 1/4 busy - 2 waiting (oldest 12 min) - 3 stale CI jobs (no update, not counted busy)")
    b = r.get("body") or ""
    check("three active rows", b.count('data-state="queued"') + b.count('data-state="running"'), 3)
    check("running time 1h 2m", "running 1h 2m" in b, True)
    check("queued waited 12m and 45s (fallback to updated)", ("waited 12m" in b, "waited 45s" in b), (True, True))
    # data-ci-key / data-ci-child (the bundle's collapse-state key, repo|sha) are attributes, not shown text, so they may carry the owner
    check("short repo name, no owner", ("<td>widgets</td>" in b, "acme" in re.sub(r'data-ci-(key|child)="[^"]*"', "", b).replace("https://github.com/acme/widgets", "")), (True, False))
    check("workflow / job and runner shown", ("build / unit" in b, "build / itest" in b or "itest" in b, "vm-a" in b), (True, True, True))
    check("job link", 'href="https://github.com/acme/widgets/actions/runs/111/job/2"' in b, True)
    check("recent list: only done/failed, collapsed details element present",
          ((r.get("rec") or "").count("<tr"), r.get("recHidden")), (2, False))
    check("recent row shows VM time", ("5m" in r["rec"], "45s" in r["rec"]), (True, True))
    check("nothing amber under 30 min", "held" in b, False)
    r = go({"ci_vms": {"max": 2, "running": 0, "queued": 0, "oldest_queued_s": None, "stale": 0}, "ci_active": []})
    check("ci_vms present, no rows: shown, no oldest part", (r.get("hidden"), r.get("sum")), (False, "VMs 0/2 busy - 0 waiting"))
    r = go({"ci_active": [row(state="running")]})
    check("ci_active without ci_vms: shown, counts from rows", (r.get("hidden"), r.get("sum")), (False, "VMs 1/? busy - 0 waiting"))

    # 2b. GitHub-hosted jobs (optional ci_hosted): listed, tagged, counted; ours are tagged self-hosted
    r = go({"ci_vms": {"max": 2, "running": 1, "queued": 0, "stale": 0}, "ci_active": [row(state="running", job_id=1)],
            "ci_hosted": [row(state="queued", job_id=5, runner="", branch="main"), row(state="running", job_id=6, runner="gh-1"),
                          row(state="done", job_id=7), "junk"]})
    b = r.get("body") or ""
    check("hosted rows listed next to ours, finished/junk ignored", b.count('class="ci-row'), 3)
    check("rows carry where they run", (b.count(">GitHub<"), b.count(">self-hosted<")), (2, 1))
    check("summary counts the GitHub-hosted jobs", (r.get("sum") or "").endswith("- 2 on GitHub-hosted runners"), True)
    r = go({"ci_hosted": [row(state="queued")]})
    check("only hosted jobs: panel shown", r.get("hidden"), False)

    # 2c. one bundle per push (repo + sha); rolled-up state; collapsed once all ended
    r = go({"ci_active": [row(state="running", job_id=1, sha="a" * 40), row(state="queued", job_id=2, sha="a" * 40),
                          row(state="queued", job_id=3, sha="b" * 40, run_id=999)],
            "ci_recent": [row(state="done", job_id=4, sha="c" * 40, run_id=5), row(state="failed", job_id=5, sha="c" * 40, run_id=5),
                          row(state="done", job_id=6, sha="d" * 40, run_id=6)]})
    b = r.get("body") or ""
    check("four pushes, four bundles", b.count('class="ci-group"'), 4)
    check("rollups: running / queued / failed / passed",
          [x for x in re.findall(r'data-rollup="(\w+)"', b)], ["running", "queued", "failed", "passed"])
    opens = re.findall(r'<tr class="ci-group" data-rollup="\w+" data-ci-key="[^"]*" data-dflt="[01]" tabindex="0" aria-expanded="(true|false)">', b)
    # a push GitHub cancelled (superseded by a later one) reads cancelled, not failed; a real failure still wins. One push still running: the panel renders only while something is active.
    cx = "GitHub: cancelled"
    r = go({"ci_active": [row(state="running", job_id=1, sha="a" * 40)], "ci_recent": [row(state="done", job_id=7, sha="e" * 40, run_id=7), row(state="failed", reason=cx, job_id=8, sha="e" * 40, run_id=7),
                          row(state="failed", reason=cx, job_id=9, sha="f" * 40, run_id=8), row(state="failed", reason="GitHub: failure", job_id=10, sha="f" * 40, run_id=8)]})
    cb = r.get("body") or ""
    check("cancelled push: rollup cancelled, real failure: rollup failed", re.findall(r'data-rollup="(\w+)"', cb), ["running", "cancelled", "failed"])
    check("cancelled job chip reads cancelled", cb.count('<span class="chip skipped">cancelled</span>'), 3)
    check("recent CI shows the cancel as cancelled", (r.get("rec") or "").count(">cancelled<"), 2)
    check("every bundle loads collapsed, running and queued ones too", (opens.count("true"), opens.count("false")), (0, 4))
    # job rows sit in the table's own columns (no nested table) and a collapsed bundle's job rows are hidden
    check("no nested table inside the CI table", "<table" in b, False)
    kids = re.findall(r'<tr class="ci-row[^"]*" data-state="\w+" data-ci-child="([^"]*)"( hidden)?>', b)
    check("every job row names its bundle; all 6 are hidden while their bundles are collapsed",
          (len(kids), sum(1 for _, h in kids if h)), (6, 6))
    # the operator's collapse/expand survives the 4s re-render (it used to snap back open)
    ka, kc = "acme/widgets|" + "a" * 40, "acme/widgets|" + "c" * 40
    r2 = go({"ci_active": [row(state="running", job_id=1, sha="a" * 40)], "ci_recent": [row(state="done", job_id=4, sha="c" * 40, run_id=5)]},
            f"ciGroupOpen[{json.dumps(ka)}]=false;ciGroupOpen[{json.dumps(kc)}]=true;")
    b2 = r2.get("body") or ""
    check("collapsed running bundle stays collapsed; expanded finished one stays open",
          re.findall(r'data-ci-key="acme/widgets\|(\w)\w*" data-dflt="([01])" tabindex="0" aria-expanded="(\w+)"', b2), [("a", "0", "false"), ("c", "0", "true")])
    tog = re.search(r"function ciToggle\(tr\) \{.*?\n\}\n", html, re.S)
    check("toggle function found, wired to click and keydown on bundle rows",
          (bool(tog), html.count("closest('tr.ci-group')")), (True, 2))
    if tog:
        r3 = node("const ciGroupOpen={};" + tog.group(0) +
                  "const other={dataset:{ciChild:'x'},hidden:false,nextElementSibling:null};"
                  "const kid={dataset:{ciChild:'r'},hidden:false,nextElementSibling:other};"
                  "const tr=(k,dflt,exp,next)=>({dataset:{ciKey:k,dflt},a:{'aria-expanded':exp},getAttribute(n){return this.a[n];},"
                  "setAttribute(n,v){this.a[n]=v;},querySelector:()=>null,nextElementSibling:next});"
                  "const t=tr('r','1','true',kid);"
                  "ciToggle(t);const a=[JSON.stringify(ciGroupOpen),t.a['aria-expanded'],kid.hidden,other.hidden];"  # collapse a running bundle
                  "ciToggle(t);const b=[JSON.stringify(ciGroupOpen),kid.hidden];"  # reopen: back to default, nothing stored
                  "ciToggle(tr('f','0','false',null));console.log(JSON.stringify([a,b,JSON.stringify(ciGroupOpen)]));")
        check("toggle hides/shows only its own job rows and stores only states that differ from the default", r3,
              [['{"r":false}', "false", True, False], ["{}", False], '{"f":true}'])
    check("bundle names the short sha and its job count",
          ('<span class="ci-sha">aaaaaaa</span>' in b, '<span class="ci-sha">ccccccc</span>' in b, b.count("<td>2 jobs")), (True, True, 2))
    # a collapsed bundle still says branch, jobs per state (failed ones named, in red) and the job running longest
    r = go({"ci_active": [row(state="running", job_id=1, sha="g" * 40, job="unit", started=NOW - 300),
                          row(state="running", job_id=2, sha="g" * 40, job="lint", started=NOW - 60),
                          row(state="queued", job_id=3, sha="g" * 40, job="e2e")],
            "ci_recent": [row(state="done", job_id=4, sha="g" * 40, job="types"), row(state="failed", job_id=5, sha="g" * 40, job="<b>x</b>"),
                          row(state="failed", reason="GitHub: cancelled", job_id=6, sha="g" * 40, job="docs")]})
    gr = re.search(r'<tr class="ci-group"[^>]*>(.*?)</tr>', r.get("body") or "", re.S)
    cells = re.findall(r"<td>(.*?)</td>", gr.group(1), re.S) if gr else []
    check("collapsed bundle row: one cell per column - state, repo + sha, branch, counts (failed named, escaped) + longest-running job, age, where",
          cells[1:], ['widgets <span class="ci-sha">ggggggg</span>', 'main',
          '6 jobs - 2 running, 1 waiting, 1 passed, '
          '<span class="ci-failed" style="color:var(--bad)">1 failed (build / &lt;b&gt;x&lt;/b&gt;)</span>, 1 cancelled'
          ' - now build / unit 5m', 'started 5m ago', '<button class="btn" data-ci-up data-repo="acme/widgets" data-sha="' + "g" * 40
          + '" title="Run this push\'s queued CI jobs before the others">&uarr; Move up</button> '
          '<span class="ci-where" style="color:var(--muted);font-size:.85em">6 self-hosted</span>'])
    check("bundle row state cell: caret + rollup chip", bool(cells) and '<span class="chip running">running</span>' in cells[0], True)
    check("without a sha, jobs of one run still group", go({"ci_active": [row(job_id=1), row(job_id=2)]})["body"].count('class="ci-group"'), 1)

    # 3. escaping
    evil = '<script>alert(1)</script>"\'&<img src=x onerror=1>'
    r = go({"ci_vms": {"max": 1}, "ci_active": [row(branch=evil, workflow=evil, job=evil, runner=evil, repo="acme/" + evil)],
            "ci": [row(state="done", branch=evil, job=evil)]})
    blob = (r.get("body") or "") + (r.get("rec") or "")
    check("no raw tag survives in branch/workflow/job/runner/repo", ("<script" in blob, "<img" in blob), (False, False))
    check("branch is escaped text", "&lt;script&gt;alert(1)&lt;/script&gt;" in r["body"], True)
    check("quotes escaped (no attribute breakout)", ('"\'' in blob, "&quot;" in blob), (False, True))

    # 4. link validation
    bad = ["acme", "acme/a/b", "acme/wid gets", 'acme/w"x', "<a>/b", "acme/w\nx", "", None, 7, "/x", "a/"]
    for repo in bad:
        r = go({"ci_vms": {}, "ci_active": [row(repo=repo)]})
        check(f"bad repo {repo!r}: no link", "href" in (r.get("body") or ""), False)
    for k, v in (("run_id", "12x"), ("job_id", "../9"), ("run_id", None), ("job_id", -1), ("job_id", 1.5), ("run_id", "1 2")):
        r = go({"ci_vms": {}, "ci_active": [row(**{k: v})]})
        check(f"non-numeric {k}={v!r}: no link", "href" in (r.get("body") or ""), False)
    r = go({"ci_vms": {}, "ci_active": [row(repo="Acme-Co/my_repo.v2", run_id="55", job_id=66)]})
    check("good repo + numeric string id: link", 'href="https://github.com/Acme-Co/my_repo.v2/actions/runs/55/job/66"' in r["body"], True)
    r = go({"ci_vms": {}, "ci_active": [row(repo="acme/x")], "ci": [row(state="failed")]})
    check("recent row links too", "href=" in r["rec"], True)

    # 5. amber after 30 min (queued only)
    r = go({"ci_vms": {}, "ci_active": [row(started=NOW - 1800), row(started=NOW - 1801, job_id=5),
                                         row(state="running", started=NOW - 7000, job_id=6), row(started=NOW - 3600, job_id=7)]})
    trs = re.findall(r'<tr class="ci-row[^>]*>', r["body"])
    check("amber only when queued > 30 min (running row first; then 1800 s no, 1801 s yes, 3600 s yes)",
          ["held" in t for t in trs], [False, False, True, True])

    # 5b. booting shows with the running chip and counts as busy
    r = go({"ci_vms": {}, "ci_active": [row(state="booting", started=NOW - 90, job_id=31)]})
    check("booting row: running chip, state text, 'running 1m'", ('chip running">booting' in r["body"], "running 1m" in r["body"]), (True, True))
    r = go({"ci_active": [row(state="booting"), row(state="running", job_id=3), row(job_id=4)]})
    check("ci_active without ci_vms: booting counts as busy", r["sum"], "VMs 2/? busy - 1 waiting")

    # 5c. a queued row waited since first_seen (not started / updated)
    r = go({"ci_vms": {}, "ci_active": [row(first_seen=NOW - 3 * 3600, started=NOW - 60, updated=NOW - 30)]})
    check("queued waited uses first_seen (3h 0m, amber)", ("waited 3h 0m" in r["body"], "held" in r["body"]), (True, True))
    r = go({"ci_vms": {}, "ci_active": [row(state="running", first_seen=NOW - 3 * 3600, started=NOW - 600)]})
    check("running time still counts from started", "running 10m" in r["body"], True)

    # 5e. ci_recent feeds Recent CI even when ci is full of queued rows; without it, ci is filtered
    qd = [row(state="queued", job_id=500 + i) for i in range(20)]
    fin = [row(state=s_, job_id=600 + i) for i, s_ in enumerate(["done", "failed", "timeout"])]
    r = go({"ci_vms": {}, "ci_active": qd[:1], "ci": qd, "ci_recent": fin})
    check("recent: finished rows from ci_recent with 20 queued rows in ci", (r["rec"].count("<tr"), r["recHidden"]), (3, False))
    r = go({"ci_vms": {}, "ci_active": qd[:1], "ci": qd + fin})
    check("recent: no ci_recent falls back to filtering ci", r["rec"].count("<tr"), 3)
    r = go({"ci_vms": {}, "ci_active": qd[:1], "ci": qd, "ci_recent": "x"})
    check("recent: junk ci_recent does not throw", r["rec"].count("<tr"), 0)
    evil = "<img src=x onerror=alert(1)>"
    r = go({"ci_vms": {}, "ci_active": [], "ci_recent": [row(state="failed", branch=evil, workflow=evil, job=evil)]})
    check("recent: ci_recent labels escaped", (evil in r["rec"], "&lt;img" in r["rec"]), (False, True))

    # 5d. recent CI lists every finished state, not the unfinished ones
    r = go({"ci_vms": {}, "ci_active": [], "ci": [row(state=s_, job_id=40 + i) for i, s_ in
                                                   enumerate(["done", "failed", "timeout", "refused", "queued", "running", "booting"])]})
    check("recent: done/failed/timeout/refused only", ((r["rec"]).count("<tr"), "timeout" in r["rec"], "refused" in r["rec"],
                                                       "booting" in r["rec"]), (4, True, True, False))

    # 5e. '.' and '..' are not an owner or a name
    for repo in ("../x", "./x", "x/..", "x/.", "../.."):
        r = go({"ci_vms": {}, "ci_active": [row(repo=repo)]})
        check(f"dot repo {repo!r}: no link", "href" in (r.get("body") or ""), False)
    r = go({"ci_vms": {}, "ci_active": [row(repo="a.b/c..d")]})
    check("dots inside a name are fine", "href=" in r["body"], True)

    # 6. queue line
    dq = {"ci_vms": {"max": 4, "running": 1, "queued": 2}, "ci_active": [row(), row(job_id=3)]}
    r = node(code + "window.lastQueueQ={bundles:1,jobs:2};window.cpuLaneData=" + json.dumps(dq) + ";renderCpuQueue();"
             "console.log(JSON.stringify({c: els.activeCount.textContent, e: els.activeEmpty.hidden, n: cpuQueueRows(window.cpuLaneData).length}));")
    check("queue line mentions 2 CI waiting", r.get("c"), "1 bundle · 2 jobs · 2 CI waiting")
    check("CI rows are not GPU/CPU queue rows", r.get("n"), 0)
    r = node(code + "window.lastQueueQ={bundles:0,jobs:0};window.cpuLaneData=" + json.dumps(dq) + ";renderCpuQueue();"
             "console.log(JSON.stringify({c: els.activeCount.textContent, e: els.activeEmpty.hidden}));")
    check("only CI waiting: GPU queue still reads empty (CI not mixed in)", r.get("e"), False)
    r = node(code + "window.lastQueueQ={bundles:1,jobs:1};window.cpuLaneData={ci_vms:{queued:0,running:2,max:4},ci_active:[]};renderCpuQueue();"
             "console.log(JSON.stringify(els.activeCount.textContent));")
    check("no queued CI: no CI text", r, "1 bundle · 1 job")
    r = node(code + "window.cpuLaneData={ci_active:[" + json.dumps(row()) + "," + json.dumps(row(state="running")) + "]};"
             "console.log(JSON.stringify(ciQueuedCount(window.cpuLaneData)));")
    check("ci_active only (no ci_vms): count from rows", r, 1)

    # 7. order: running bundles, then queued, then finished newest first
    d = {"ci_vms": {}, "ci_active": [row(state="queued", sha="cccccccc", job_id=1), row(state="running", sha="dddddddd", job_id=2)],
         "ci_recent": [row(state="done", sha="aaaaaaaa", job_id=3), row(state="done", sha="bbbbbbbb", job_id=4)]}
    r = go(d, "els.ciPanel = {hidden: false};els.ciSummary={};els.ciRecentBody={};els.ciRecent={};els.ciRecentSummary={};")
    check("CI order: running, queued, then finished newest first",
          [m for m in re.findall(r"widgets <span class=\"ci-sha\">([0-9a-f]{7})", r["body"])], ["ddddddd", "ccccccc", "aaaaaaa", "bbbbbbb"])

    # 8. "Move up": a button only on groups / rows with queued self-hosted jobs, and a click on it never toggles the group
    r = go({"ci_active": [row(state="running", job_id=1, sha="a" * 40), row(state="queued", job_id=2, sha="b" * 40, run_id=2),
                          row(state="running", job_id=3, sha="b" * 40, run_id=2)],
            "ci_hosted": [row(state="queued", job_id=4, sha="c" * 40, run_id=3)],
            "ci_recent": [row(state="done", job_id=5, sha="d" * 40, run_id=4)]})
    parts = re.split(r'(?=<tr class="ci-)', r["body"])
    ups = {(re.search(r'data-ci-key="[^"|]*\|(\w)', x) or re.search(r'data-ci-child="[^"|]*\|(\w)', x)).group(1) + ("G" if "ci-group" in x[:20] else "r")
           for x in parts if "data-ci-up" in x}
    check("move-up button: only the queued self-hosted push (group row + its queued job row)", ups, {"bG", "br"})
    check("move-up button carries repo + sha", 'data-repo="acme/widgets" data-sha="' + "b" * 40 + '"' in r["body"], True)
    q = [row(state="running", job_id=1, sha="b" * 40), row(state="queued", job_id=2, sha="b" * 40)]
    check("move-up button: none while a VM is free", "data-ci-up" in go({"ci_vms": {"max": 64, "running": 12, "queued": 1}, "ci_active": q})["body"], False)
    check("move-up button: shown when every VM is busy", "data-ci-up" in go({"ci_vms": {"max": 2, "running": 2, "queued": 1}, "ci_active": q})["body"], True)
    ev = re.search(r"async function ciMoveUp\(b\).*?(?=document\.addEventListener\('keydown')", html, re.S)
    check("click handler found", bool(ev), True)
    if ev:
        r = node("const calls=[],toggled=[];const ciToggle=t=>toggled.push(t.id);function refreshCpuLane(){calls.push('refresh')}"
                 "global.fetch=async(u,o)=>{calls.push(u+' '+o.body);return {ok:true}};let L;"
                 "global.document={addEventListener:(n,f)=>{if(n==='click')L=f}};" + ev.group(0) +
                 "const btn={dataset:{repo:'a/b',sha:'abcdef1'}};const tr={id:'T'};"
                 "const click=(hit)=>({target:{closest:s=>hit(s)}});"
                 "L(click(s=>s.includes('data-ci-up')?btn:s.includes('ci-group')?tr:null));"      # the button inside a group row
                 "L(click(s=>s==='tr.ci-group'?tr:null));"                                          # the row itself
                 "L(click(s=>s==='tr.ci-group'?tr:s==='a, button'?{}:null));"                       # a link/other button in the row
                 "setTimeout(()=>console.log(JSON.stringify({calls,toggled})),50);")
        check("button click posts and refreshes, does not toggle; a plain row click still toggles; a link/button inside does not",
              r, {"calls": ['/api/ci/move-up {"repo":"a/b","sha":"abcdef1"}', "refresh"], "toggled": ["T"]})
    check("keydown on the button does not toggle the group", "!e.target.closest('button') && (e.key" in html, True)

    # 9. POST /api/ci/move-up: validation, the real store, newest first, no other state touched
    class H:
        def __init__(self, body): self.body, self.out = body, None
        def _read_json_body(self):
            if isinstance(self.body, Exception): raise self.body
            return self.body
        def _json(self, o): self.out = (200, o)
        def _text(self, t, code=200): self.out = (code, t)
    def post(body):
        h = H(body); MOD[-1].Handler._ci_move_up(h); return h.out
    check("move-up route: good body", post({"repo": "acme/widgets", "sha": "ABCDEF1"}), (200, {"ok": True, "ci_priority": ["acme/widgets@abcdef1"]}))
    check("move-up route: newest first", post({"repo": "acme/other", "sha": "1234567"})[1]["ci_priority"], ["acme/other@1234567", "acme/widgets@abcdef1"])
    for name, b in (("bad repo", {"repo": "../x", "sha": "abcdef1"}), ("short sha", {"repo": "a/b", "sha": "abc12"}), ("non-hex sha", {"repo": "a/b", "sha": "xyzxyzx"}),
                    ("missing sha", {"repo": "a/b"}), ("not an object", ["a"]), ("bad json", ValueError("x"))):
        check("move-up route: %s refused with 400" % name, post(b)[0], 400)
    check("move-up route is wired to POST /api/ci/move-up", '"/api/ci/move-up"' in Path(MOD[-1].__file__).read_text(), True)


def main():
    src = Path(sys.argv[sys.argv.index("--src") + 1]) if "--src" in sys.argv else DEFAULT_SRC
    try:
        run(src)
    except Exception as e:
        import traceback; traceback.print_exc(); FAILS.append(f"crashed: {e}")
    print(f"\n{len(FAILS)} failure(s)" if FAILS else "\nALL PASSED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
