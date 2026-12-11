"""Residency-first routing of Darkbloom jobs across the owner's Macs. Stdlib only.

The rule (route_darkbloom, PURE):
  1. a Mac where the job's model is already RESIDENT (this Mac first; else the less busy one);
  2. no Mac has it resident: THIS Mac, loading it on demand, when it is eligible here (the model is selected in this
     Mac's Autopilot list, its cold gate says it fits, and this Mac's lane is not busy past a bounded wait);
  3. only when this Mac cannot take it: another Mac where the model is selected (more free memory first).
Unknown or stale facts about THIS Mac never route a job off it, and a Mac whose facts are unknown or stale is never
a target. A model selected on no Mac gets an honest wait reason and no lane.

Facts per Mac (the `macs` argument, keyed by lane name):
  {"resident": [model ids], "selected": [model ids], "free_gb": number|None, "need_gb": {model: gb}|None,
   "load": number of jobs in flight (0 = idle), "age_s": age of these facts in seconds (None = unknown),
   "cold_gate": str|None (this Mac only: why a cold load cannot fit, None when it fits),
   "private_ok": bool (a remote Mac: may take rows that carry private documents)}

I/O helpers (all failure = unknown, none blocks the caller): parse_ledger (the ledger's status document), LedgerCache
(a background fetch with a short timeout), local_facts (this Mac's facts from the lane_plan snapshot the queue already
receives; this module reads no vendor file), resident_config (lane URLs and keys from queue_config; unset by default,
which keeps the router in shadow mode), facts_doc / facts_from_doc (the per-Mac ages `status` shows)."""
import json
import threading
import time
import urllib.request
from pathlib import Path

LOCAL_LANE = "studio-db"
REMOTE_LANES = ("mac2-db", "mac3-db")
DARKBLOOM_PREFS = ("auto", "studio", "studio-db", "darkbloom")
STALE_S = 120.0
BUSY_WAIT_S = 300.0
LEDGER_TTL_S = 15.0
LEDGER_TIMEOUT_S = 2.0
EVENT_CAP = 20


def _low(s):
    return str(s or "").strip().lower()


def _set(v):
    return {_low(x) for x in (v or ()) if _low(x)}


def _fresh(m, stale_s):
    """A Mac's facts count only with a known age in [0, stale_s]."""
    if not isinstance(m, dict):
        return False
    a = m.get("age_s")
    return isinstance(a, (int, float)) and not isinstance(a, bool) and 0 <= a <= stale_s


def _load(m):
    v = m.get("load")
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else 0


def _free(m):
    v = m.get("free_gb")
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _fits(m, model):
    """False only when both the model's need and the Mac's free memory are known and the need is larger."""
    need = (m.get("need_gb") or {})
    n = next((v for k, v in need.items() if _low(k) == model), None) if isinstance(need, dict) else None
    f = _free(m)
    return not (isinstance(n, (int, float)) and f is not None and n > f)


def is_darkbloom_job(job, bonsai_model=None):
    """True for a job the rule covers: a Darkbloom host_pref (auto, studio, studio-db, darkbloom), not the Bonsai model."""
    if not isinstance(job, dict):
        return False
    if bonsai_model and job.get("model") == bonsai_model:
        return False
    return _low(job.get("host_pref") or "auto") in DARKBLOOM_PREFS and bool(job.get("model"))


def route_darkbloom(job, macs, now, stale_s=STALE_S, busy_wait_s=BUSY_WAIT_S, bonsai_model=None):
    """PURE. (lane, reason). lane is LOCAL_LANE, a REMOTE_LANES name, or None (the job is not covered by the rule, or no
    Mac selects its model: nothing to route, the caller keeps today's behaviour). `job`: model (the Darkbloom model id),
    host_pref, private (bool), waited_s (seconds it has waited; or enqueued_epoch with `now`)."""
    if not is_darkbloom_job(job, bonsai_model):
        return None, "not a Darkbloom job: not routed"
    model = _low(job["model"])
    macs = macs if isinstance(macs, dict) else {}
    local = macs.get(LOCAL_LANE)
    if not _fresh(local, stale_s):
        return LOCAL_LANE, "this Mac's facts are unknown or stale: stays on this Mac"
    private = bool(job.get("private"))
    fresh = [n for n in REMOTE_LANES if _fresh(macs.get(n), stale_s)]
    remotes = [(n, macs[n]) for n in fresh if not private or macs[n].get("private_ok") is True]
    waited = job.get("waited_s")
    if waited is None and job.get("enqueued_epoch") is not None:
        waited = now - job["enqueued_epoch"]
    waited = waited if isinstance(waited, (int, float)) and not isinstance(waited, bool) else 0.0
    # 1. already resident. Owner rule 2026-12-10: never leave a Mac idle while a job waits, so a resident-but-busy local lane
    # hands the job to another Mac (resident or selected+fits there) once it has waited busy_wait_s, same as step 2.
    if model in _set(local.get("resident")):
        other = any(model in _set(m.get("resident")) or (model in _set(m.get("selected")) and _fits(m, model))
                    for _, m in remotes)
        if not (_load(local) > 0 and waited >= busy_wait_s and other):
            return LOCAL_LANE, "resident on this Mac"
    if private and fresh and not remotes:
        return LOCAL_LANE, "private row: stays on this Mac (no other Mac is cleared for private rows)"
    res = [(n, m) for n, m in remotes if model in _set(m.get("resident"))]
    if res:
        n, m = min(res, key=lambda x: (_load(x[1]), -(_free(x[1]) if _free(x[1]) is not None else -1.0)))
        return n, f"resident on {n}"
    # 2. this Mac, loading on demand
    sel_here = model in _set(local.get("selected"))
    why_not = None
    if not sel_here:
        why_not = "not selected on this Mac"
    elif local.get("cold_gate"):
        why_not = "does not fit here (" + str(local["cold_gate"])[:80] + ")"
    elif _load(local) > 0:
        what = "blocked" if local.get("blocked") else "busy"
        if waited < busy_wait_s:       # no seconds in the text: it must stay the same while the job waits
            return LOCAL_LANE, f"loads on this Mac on demand; waiting for its {what} lane (up to {busy_wait_s:.0f}s)"
        why_not = f"this Mac {what} past {busy_wait_s:.0f}s"
    else:
        return LOCAL_LANE, "not resident anywhere: loads on this Mac on demand"
    # 3. another Mac where it is selected
    sel = [(n, m) for n, m in remotes if model in _set(m.get("selected")) and _fits(m, model)]
    if sel:
        n, m = max(sel, key=lambda x: (_free(x[1]) if _free(x[1]) is not None else -1.0, -_load(x[1])))
        return n, f"{why_not}: loads on {n} (selected there, most free memory)"
    nofit = [n for n, m in remotes if model in _set(m.get("selected"))]       # selected there but too big for its free memory
    unknown = [n for n in REMOTE_LANES if not _fresh(macs.get(n), stale_s)]
    if sel_here:
        return LOCAL_LANE, f"{why_not}; no other Mac can take it: waits on this Mac"
    if unknown:
        return LOCAL_LANE, f"{why_not}; {', '.join(unknown)} facts unknown: stays on this Mac"
    if nofit:
        return None, f"{model} is selected on {', '.join(nofit)} but needs more memory than is free there: not loaded"
    return None, f"{model} is selected in no Mac's Autopilot list: nothing loads it (select it on a Mac to run it)"


def track_busy(book, job_id, busy, now):
    """PURE on `book` ({job id: epoch}, in memory only). Seconds this job has found this Mac's lane busy: it starts when the
    job is first seen launchable with the lane busy and resets as soon as the lane is free. -> 0.0 when not busy."""
    if not busy:
        book.pop(job_id, None)
        return 0.0
    return max(0.0, now - book.setdefault(job_id, now))


def forget_busy(book, live_ids):
    """Drop the book's entries for jobs that are no longer in `live_ids`."""
    for k in [k for k in book if k not in live_ids]:
        del book[k]


# ---- reasons/events carried on the job row (PURE) ---------------------------------------------------------------

def record_route(job, lane, reason, shadow, now):
    """Stamp the job's routing fields; append a line to job["route_events"] (capped) only when the decision changed.
    -> True when the row changed."""
    msg = reason if not shadow or lane in (None, LOCAL_LANE) else f"would route to {lane} ({_short_reason(reason)}); ran on this Mac"
    cur = job.get("route_reason")
    if cur == msg and job.get("route_lane") == lane:
        return False
    job["route_reason"], job["route_lane"] = msg, lane
    ev = list(job.get("route_events") or [])
    ev.append({"at": now, "lane": lane, "text": msg})
    job["route_events"] = ev[-EVENT_CAP:]
    return True


def _short_reason(reason):
    r = str(reason or "")
    for k in ("resident", "selected"):
        if k in r:
            return k
    return r[:40]


# ---- the ledger's status document -> facts (PURE) ----------------------------------------------------------------

def parse_ledger(doc, machine_ids, now, fetched_at, stale_s=STALE_S):
    """{lane: facts} for the lanes in `machine_ids` ({lane: machine_id}) from the ledger's GET /v1/status/now document.
    A machine missing from the document, marked stale, or without a darkbloom block gets age_s None (unknown). The
    age counts from when the Mac's snapshot was received plus the time since this document was fetched."""
    out = {}
    rows = {}
    for r in (doc.get("machines") if isinstance(doc, dict) else None) or []:
        if isinstance(r, dict) and isinstance(r.get("machine_id"), str):
            rows[r["machine_id"]] = r
    for lane, mid in (machine_ids or {}).items():
        r = rows.get(mid)
        facts = {"resident": [], "selected": [], "free_gb": None, "need_gb": None, "load": 0, "age_s": None}
        st = r.get("status") if isinstance(r, dict) else None
        db = st.get("darkbloom") if isinstance(st, dict) else None
        age = r.get("age_s") if isinstance(r, dict) else None
        if isinstance(db, dict) and isinstance(age, (int, float)) and not isinstance(age, bool) and not r.get("stale") \
                and db.get("state") not in ("off", "unknown"):
            facts["resident"] = [str(x) for x in (db.get("warm_models") or []) if isinstance(x, str)]
            sel = db.get("serving") or db.get("advertised") or []
            facts["selected"] = [str(x) for x in sel if isinstance(x, str)]
            facts["load"] = sum(int(m.get("running") or 0) for m in (db.get("models") or []) if isinstance(m, dict))
            mem = st.get("memory") if isinstance(st.get("memory"), dict) else {}
            f = mem.get("free_for_load_gb")
            facts["free_gb"] = f if isinstance(f, (int, float)) and not isinstance(f, bool) else None
            lm = {m.get("model"): m.get("need_gb") for m in (st.get("local_models") or [])
                  if isinstance(m, dict) and isinstance(m.get("model"), str)}
            facts["need_gb"] = lm or None
            facts["age_s"] = max(0.0, float(age)) + max(0.0, now - fetched_at)
        out[lane] = facts
    return out


class LedgerCache:
    """Cached GET of the ledger's status document. get() NEVER blocks: it returns the last document (with the time it was
    fetched) and, when it is older than ttl_s, starts one background fetch with a short timeout. Any failure keeps the
    old document, whose age keeps growing until the facts count as stale. `fetch` is injectable for tests."""
    def __init__(self, url, ttl_s=LEDGER_TTL_S, timeout_s=LEDGER_TIMEOUT_S, fetch=None, spawn=None):
        self.url, self.ttl_s, self.timeout_s = (url or "").rstrip("/"), ttl_s, timeout_s
        self._fetch = fetch or self._http
        self._spawn = spawn or self._thread
        self.doc, self.at, self.tried, self.busy, self.fails = None, None, None, False, 0

    def _http(self):
        req = urllib.request.Request(self.url + "/v1/status/now", headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout_s) as r:   # noqa: S310 - the owner's configured ledger
            return json.loads(r.read(2_000_000).decode("utf-8", "replace"))

    @staticmethod
    def _thread(fn):
        t = threading.Thread(target=fn, daemon=True)
        t.start()

    def _run(self, now):
        try:
            doc = self._fetch()
            if isinstance(doc, dict):
                self.doc, self.at, self.fails = doc, now, 0
            else:
                self.fails += 1
        except Exception:
            self.fails += 1
        finally:
            self.busy = False

    def get(self, now=None):
        """-> (doc | None, fetched_at | None)."""
        now = time.time() if now is None else now
        if self.url and not self.busy and (self.tried is None or now - self.tried >= self.ttl_s):
            self.busy, self.tried = True, now
            try:
                self._spawn(lambda: self._run(now))
            except Exception:
                self.busy = False
        return self.doc, self.at


# ---- this Mac's own facts (the lane_plan snapshot) -----------------------------------------------------------------

def local_facts(now, snap=None, loaded=None, cold_gate=None, load=0, blocked=False):
    """This Mac's facts from `snap`, the "darkbloom" block of the lane_plan snapshot's public() form (written_at,
    warm_models, serving_selection, advertised, free_for_load_gb). The queue gets that snapshot from lane_plan itself or,
    in the container, from the Mac's status service; this module reads no vendor file. The age is the time since the
    daemon wrote its state; unknown when there is no snapshot or no write time. `loaded`: the model ids Darkbloom lists as
    loaded (fresher; overrides warm_models when not None). `cold_gate`, `load`, `blocked`: from the queue. Never raises."""
    facts = {"resident": [], "selected": [], "free_gb": None, "need_gb": None, "load": load, "age_s": None,
             "cold_gate": cold_gate, "blocked": bool(blocked)}
    try:
        if not isinstance(snap, dict):
            return facts
        w = snap.get("written_at")
        if isinstance(w, (int, float)) and not isinstance(w, bool) and w > 0:
            facts["age_s"] = max(0.0, now - w)
        facts["resident"] = [str(x) for x in (snap.get("warm_models") or []) if isinstance(x, str)]
        sel = snap.get("serving_selection") or snap.get("advertised") or []
        facts["selected"] = [x for x in sel if isinstance(x, str)]
        f = snap.get("free_for_load_gb")
        facts["free_gb"] = f if isinstance(f, (int, float)) and not isinstance(f, bool) else None
    except Exception:
        return {**facts, "resident": [], "selected": [], "free_gb": None, "age_s": None}
    if loaded is not None:
        facts["resident"] = list(loaded)
    return facts


# ---- configuration (lane URLs and keys: unset by default = shadow mode) -----------------------------------------

def resident_config(get=None, file_get=None):
    """{enabled, ledger_url, stale_s, busy_wait_s, private_ok, lanes: {lane: {machine_id, url, key}}}. Keys of the
    queue config (queue_config; env QUEUE_ROUTING_*): routing.enabled, routing.ledger_url, routing.stale_s,
    routing.busy_wait_s, routing.private_ok, and per lane N in (mac2, mac3): routing.N_machine_id, routing.N_url,
    routing.N_key_file (a file holding the lane's key; read when a job launches, never logged). A lane without a URL is
    shadow only. routing.private_ok comes from the config FILE only (no environment override, like the peers' setting).
    `get` / `file_get` are injectable for tests (file_get defaults to `get` when only `get` is given)."""
    if get is None:
        import queue_config as qc
        get = qc.get
        file_get = file_get or qc.file_get
    file_get = file_get or get
    def s(k, d=""):
        v = get(k, d)
        return d if v is None else str(v).strip()
    def f(k, d):
        try:
            return float(get(k, d))
        except (TypeError, ValueError):
            return d
    lanes = {}
    for lane in REMOTE_LANES:
        n = lane.split("-")[0]
        lanes[lane] = {"machine_id": s(f"routing.{n}_machine_id"), "url": s(f"routing.{n}_url").rstrip("/"),
                       "key_file": s(f"routing.{n}_key_file")}
    en = get("routing.enabled", True)
    return {"enabled": str(en).strip().lower() not in ("0", "false", "no", "off"),
            "ledger_url": s("routing.ledger_url"), "stale_s": f("routing.stale_s", STALE_S),
            "busy_wait_s": f("routing.busy_wait_s", BUSY_WAIT_S),
            "private_ok": str(file_get("routing.private_ok", False)).strip().lower() in ("1", "true", "yes", "on"),
            "lanes": lanes}


def lane_key(path):
    """The key stored in `path` (first line), or "" . Never raises, never logs."""
    try:
        return Path(path).expanduser().read_text().strip().splitlines()[0].strip() if path else ""
    except Exception:
        return ""


def build_macs(local, ledger_doc, fetched_at, cfg, now):
    """{lane: facts} for route_darkbloom: this Mac's, plus each remote lane's from the ledger document."""
    macs = {LOCAL_LANE: local}
    ids = {l: v["machine_id"] for l, v in cfg["lanes"].items() if v.get("machine_id")}
    if ledger_doc is not None and fetched_at is not None:
        macs.update(parse_ledger(ledger_doc, ids, now, fetched_at, cfg["stale_s"]))
    for l, f in macs.items():
        if l != LOCAL_LANE:
            f["private_ok"] = cfg["private_ok"]
    return macs


def facts_doc(macs, fetched_at, now):
    """PURE. The small document the queue daemon persists for `status` (a separate process that has no ledger cache):
    when the ledger was last fetched and each Mac's facts age at `now`."""
    ages = {}
    for lane, m in (macs or {}).items():
        a = m.get("age_s") if isinstance(m, dict) else None
        ages[lane] = a if isinstance(a, (int, float)) and not isinstance(a, bool) else None
    return {"version": 1, "written_at": now, "ledger_fetched_at": fetched_at, "ages": ages}


def facts_from_doc(doc, now):
    """PURE. {lane: {"age_s"}} from a persisted facts_doc, each age grown by the time since it was written; every age
    None (unknown) when the document is missing or malformed."""
    out = {lane: {"age_s": None} for lane in (LOCAL_LANE,) + REMOTE_LANES}
    try:
        if not isinstance(doc, dict) or doc.get("version") != 1:
            return out
        w = doc["written_at"]
        if not isinstance(w, (int, float)) or isinstance(w, bool):
            return out
        for lane, a in (doc.get("ages") or {}).items():
            if lane in out and isinstance(a, (int, float)) and not isinstance(a, bool):
                out[lane] = {"age_s": max(0.0, a) + max(0.0, now - w)}
    except Exception:
        return {lane: {"age_s": None} for lane in out}
    return out


def status_lines(macs, cfg, now=None):
    """`status` header lines: each Mac's facts age and what is configured. PURE."""
    out = []
    for lane in (LOCAL_LANE,) + REMOTE_LANES:
        m = (macs or {}).get(lane)
        age = m.get("age_s") if isinstance(m, dict) else None
        a = "unknown" if age is None else f"{age:.0f}s old"
        live = "" if lane == LOCAL_LANE else (" (live)" if cfg["lanes"][lane]["url"] else " (shadow: no URL)")
        out.append(f"routing {lane}: facts {a}{live}")
    return out
