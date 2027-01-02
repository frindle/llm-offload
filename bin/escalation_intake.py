"""escalation_intake: programs report their own repeated failures; the queue turns them into fix issues (2026-11-30).

A running program (a scraper, an API client, a mail parser) that keeps failing the same way posts one small report here.
The route only validates and stores it. tick() (called from the issue poller's loop) then decides, per report:
  - a class a person must handle (auth, captcha, money, account, policy, rate-limit) -> one operator alert, never an issue;
  - a code-fixable class (selector, parse, schema, logic) seen often enough -> ONE issue on the program's own repo,
    written from the fixed templates below, labelled local-fix (the poller picks it up) or claude-fix (areas the local
    model must not touch), plus auto-escalated.
  POST /api/escalations
    {"repo": "owner/name", "component": "email-group-notice", "error_class": "parse", "signal": "unparsed-notice",
     "fingerprint": "<12-64 hex>", "count": 4, "first_day": "YYYY-MM-DD", "last_day": "YYYY-MM-DD",
     "fields": {"sender_domain": "example.com", "subject_shape": "action required: # ..."},
     "fixture": {"name": "notice.txt", "text": "<sanitized sample>"}}
    -> 200 {"ok": true, "fingerprint", "count"}; a repeat for the same repo + fingerprint is merged (dedup).
Rules: repo and component must be in the config's "sources" (anything else -> 400); every string has a fixed shape and
length; fields and the fixture are scanned with the queue's private-info scanner plus the money / long-number shapes
below, and one hit -> 422 with NOTHING stored. The sender sanitizes; this check is a backstop, not a filter.
Auth: "Authorization: Bearer <ESCALATION_INTAKE_TOKEN>" (env, or the file named by ESCALATION_INTAKE_TOKEN_FILE); the
token works on this route only. No token configured = 503 (never open). Nothing from a request is logged.
State: ~/.ollama-dispatch/issue-poller/escalations/ {config.json, state.json, spool/, fixtures/}, 0600 files in 0700 dirs.
config.json: {"mode": "off" | "dry" | "live" (default off), "min_count": 3, "daily": {"local": 20, "claude": 2}, "repo_daily": 1,
  "cooldown_days": 7, "sources": {"owner/name": {"components": {"<name>": {"file": "lib/x.ts",
  "fixture_dir": "lib/fixtures/escalations", "lane": "local" | "claude" | "notify", "min_count": 3,
  "files": ["lib/x.ts", "lib/y.ts"], "fn": "parseX", "test": "lib/x.test.ts", "test_cmd": "node --test {test}",
  "expected": "one sentence: what works once fixed", "pointer_roots": ["lib/", "app/api/"]}}}}}
Code pointers: the config's files / fn / test / test_cmd / expected are TRUSTED (the operator wrote them). A report may
also carry "pointer": {"files": [...], "fn": "name", "step": "planStep", "test": "path"}: that is DATA. Each part has a fixed
shape, every path must sit under one of the component's "pointer_roots" (a component with none ignores report pointers),
and it is scanned like the rest. test_cmd comes only from the config, with {test} filled from a validated path.
"daily" and "repo_daily" are caps per lane: an int applies to EACH lane (local and claude), or {"local": n, "claude": m}
(a lane left out gets the default), so a claude-lane report never uses the local lane's slot.
A file named OFF in that directory stops tick() at once (kill switch).
Per-repo mode: sources[repo] may carry "mode": "off" | "dry" | "live". When set it decides that repo's reports, else the
global mode applies. It only narrows or widens within dry/live: a global "off" (or the OFF file) still stops everything,
a repo set live under a global dry files, a repo set dry under a global live only logs, a repo set off is left alone (its
spool stays untouched). An invalid value counts as "off" for that repo, with one log line per tick. Budgets, caps,
cooldown and min_count are unchanged.
Filing (live mode): the three labels (local-fix, claude-fix, auto-escalated) are ensured on the repo first (created if
missing, remembered per repo for the life of the process); if that fails, the report is skipped this tick with no budget
spent and nothing marked filed. A failed `gh issue create` spends nothing and marks nothing: the report stays in the spool
and is tried again next tick; after 3 failures in a row for one fingerprint the operator gets ONE alert (key
esc-fail-<fingerprint>) and the retries slow to one a day (label failures count the same way). Before retrying a create, issues already labelled
auto-escalated are searched for the fingerprint and a hit is adopted, so a create GitHub finished but reported as failed is
not filed twice; after one failed create a repo gets no more creates that tick. Failure records of reports no longer in the
spool are dropped (live mode).
tick() returns {"mode", "off", "considered", "filed", "would_file", "notified", "skipped": {reason: n}, "errors": n,
"modes": {repo: effective mode}, "budget": {"local": {"used", "cap"}, "claude": {"used", "cap"}}}; the poller stores it in its status.json.
status() is the body of GET /api/escalations/status (served by the queue API behind its private-read token): the mode,
thresholds, sources {repo: {component: lane}}, a spool summary (counts only), today's budget per lane and per repo, the
issue count and the poller's status.json (contract keys only). It never carries fixtures, fields or pointers.
"""
import datetime as dt
import hashlib
import hmac
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(os.path.realpath(__file__)).parent
ROUTE = "/api/escalations"
MAX_BODY = 32 * 1024
MAX_FIXTURE = 16 * 1024
MAX_FIELDS = 8
MAX_FIELD = 160
MIN_TOKEN_LEN = 24
CODE_CLASSES = ("selector", "parse", "schema", "logic")
HUMAN_CLASSES = ("auth", "captcha", "money", "account", "policy", "rate-limit")
LANES = {"local": "local-fix", "claude": "claude-fix"}
AUTO_LABEL = "auto-escalated"
LABEL_META = {"local-fix": ("0e8a16", "a small local model may fix this"),
              "claude-fix": ("5319e7", "needs a Claude-class fix"),
              "auto-escalated": ("fbca04", "filed by a running program's own report")}
FAIL_NOTIFY_AT = 3
_LABELS_OK = set()          # repos whose three labels are known to exist (per process)
DEFAULTS = {"mode": "off", "min_count": 3, "daily": {"local": 20, "claude": 2}, "repo_daily": 1, "cooldown_days": 7,
            "sources": {}}   # local 20 = a runaway ceiling, not pacing
REPO_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}\Z")
NAME_RE = re.compile(r"\A[a-z0-9][a-z0-9-]{0,47}\Z")
FP_RE = re.compile(r"\A[0-9a-f]{12,64}\Z")
KEY_RE = re.compile(r"\A[a-z][a-z_]{0,23}\Z")
PATH_RE = re.compile(r"\A[A-Za-z0-9_][A-Za-z0-9._\[\]-]{0,59}(?:/[A-Za-z0-9_\[\]][A-Za-z0-9._\[\]-]{0,59}){0,8}\Z")
FN_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_.]{0,59}\Z")
STEP_RE = re.compile(r"\A[A-Za-z][A-Za-z-]{0,23}\Z")
MAX_POINTER_FILES = 6
EXPECTED_DEFAULT = "The sample is handled correctly, and every input that already worked behaves the same."
# Failures of the environment, not the code (extension reloaded mid-run, host or network down): never a fix issue.
# "page-timeout" is our own code for "the page opened but never showed what we look for": a changed page, not the environment.
ENV_RE = re.compile(r"extension context invalidated|receiving end does not exist|no tab with id|econnrefused|econnreset|enotfound|"
                    r"fetch failed|network error|failed to fetch|(?<!page-)timed? ?out|connection (?:refused|reset|closed)|host (?:is )?(?:down|unreachable)|"
                    r"\b50[234]\b|service unavailable", re.I)
OTHER_OUTCOME = ("- other outcome: if the sample is mail another ingest path already handles (for example Amazon gift-card delivery mail), "
                 "or the failure came from the environment (a host off, an extension reloaded mid-run), do not change the parser. "
                 "Say so in the PR and add a test that this input is recognized as handled elsewhere.\n")
FIXTURE_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,47}\.(?:txt|html|json|xml)\Z")
DAY_RE = re.compile(r"\A\d{4}-\d{2}-\d{2}\Z")
CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# Shapes the scanner does not know: a money amount that is not all zeros, and a long number that is not all zeros
# (order, card, account and phone numbers). A sender replaces every digit with 0, so a clean sample never trips these.
MONEY_RE = re.compile(r"[$¢-¥€]\s*\d*[1-9]|\b\d*[1-9]\d*[.,]\d{2}\b")
LONGNUM_RE = re.compile(r"(?<!\d)(?=\d{0,40}[1-9])\d(?:[ -]?\d){5,}(?!\d)")

TITLE = "[auto] {component}: {signal}"
BODY = ("Automatic report from the running program. Nobody wrote this text by hand.\n\n"
        "- component: {component}\n- error class: {error_class}\n- signal: {signal}\n"
        "- seen: {count} times, first {first_day}, last {last_day}\n- fingerprint: {fingerprint}\n{fields}{fixture}")
FAIL_NOTIFY = "{repo}: a fix issue could not be filed {n} times in a row. Retrying once a day."
NOTIFY = "{repo} {component}: {error_class} ({signal}), seen {count} times. A person has to handle this one."


def home():
    base = os.environ.get("POLLER_HOME") or str(Path.home() / ".ollama-dispatch" / "issue-poller")
    return Path(os.environ.get("ESCALATION_HOME") or Path(base) / "escalations")


def token():
    t = (os.environ.get("ESCALATION_INTAKE_TOKEN") or "").strip()
    if not t:
        f = (os.environ.get("ESCALATION_INTAKE_TOKEN_FILE") or "").strip()
        if f:
            try:
                t = Path(f).expanduser().read_text().strip()
            except OSError:
                t = ""
    return t if len(t) >= MIN_TOKEN_LEN else ""


def load_config(base=None):
    cfg = dict(DEFAULTS)
    try:
        d = json.loads((Path(base or home()) / "config.json").read_text())
        if isinstance(d, dict):
            cfg.update(d)
    except (OSError, ValueError):
        pass
    return cfg


def load_state(base=None):
    st = {"fp": {}, "filed": {}, "issues": {}, "fail": {}}
    try:
        d = json.loads((Path(base or home()) / "state.json").read_text())
        if isinstance(d, dict):
            st.update({k: v for k, v in d.items() if k in st and isinstance(v, dict)})
            st["filed"] = {k: v for k, v in st["filed"].items() if isinstance(v, dict)}
    except (OSError, ValueError):
        pass
    return st


def _write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_name("." + path.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def save_state(st, base=None):
    _write(Path(base or home()) / "state.json", json.dumps(st, indent=1, sort_keys=True))


def component_of(cfg, repo, component):
    src = (cfg.get("sources") or {}).get(repo)
    comp = ((src or {}).get("components") or {}).get(component) if isinstance(src, dict) else None
    return comp if isinstance(comp, dict) else None


def _path_ok(p, roots):
    if not isinstance(p, str) or not PATH_RE.match(p) or ".." in p.split("/"):
        return False
    return any(p == r or (r.endswith("/") and p.startswith(r)) for r in roots)


def _roots(comp):
    r = comp.get("pointer_roots")
    return [x for x in r if isinstance(x, str) and x] if isinstance(r, list) else []


def _pointer(d, comp):
    """Validate a report's pointer. -> (clean dict or None, error detail or None). Paths outside the component's
    pointer_roots are dropped, not trusted; a malformed part is refused."""
    if d is None:
        return None, None
    if not isinstance(d, dict):
        return None, "pointer: an object"
    roots = _roots(comp)
    out = {}
    files = d.get("files", [])
    if not isinstance(files, list) or len(files) > MAX_POINTER_FILES or not all(isinstance(f, str) for f in files):
        return None, "pointer.files: a list of at most %d paths" % MAX_POINTER_FILES
    if any(not PATH_RE.match(f) or ".." in f.split("/") for f in files):
        return None, "pointer.files: relative paths of plain characters"
    keep = [f for f in files if _path_ok(f, roots)]
    if keep:
        out["files"] = keep
    for key, rx, what in (("fn", FN_RE, "a function name"), ("step", STEP_RE, "a plan step name")):
        v = d.get(key)
        if v is None:
            continue
        if not isinstance(v, str) or not rx.match(v):
            return None, "pointer.%s: %s" % (key, what)
        out[key] = v
    t = d.get("test")
    if t is not None:
        if not isinstance(t, str) or not PATH_RE.match(t) or ".." in t.split("/"):
            return None, "pointer.test: a relative path"
        if _path_ok(t, roots):
            out["test"] = t
    return (out or None), None


def effective_pointer(comp, rec):
    """What the fix job is told: the config's trusted pointer, refined by the report's validated one."""
    rp = rec.get("pointer") or {}
    cf = [f for f in (comp.get("files") or []) if isinstance(f, str)] if isinstance(comp.get("files"), list) else []
    if not cf and comp.get("file"):
        cf = [comp["file"]]
    files = list(dict.fromkeys((rp.get("files") or []) + cf))[:MAX_POINTER_FILES + 4]
    out = {"files": files, "expected": str(comp.get("expected") or EXPECTED_DEFAULT)[:300]}
    fn = rp.get("fn") or comp.get("fn")
    if isinstance(fn, str) and FN_RE.match(fn):
        out["fn"] = fn
    if rp.get("step"):
        out["step"] = rp["step"]
    test = rp.get("test") or comp.get("test")
    if isinstance(test, str) and PATH_RE.match(test):
        out["test"] = test
        cmd = comp.get("test_cmd")
        if isinstance(cmd, str) and cmd.strip() and len(cmd) <= 200:
            out["test_cmd"] = cmd.replace("{test}", test)
    return out


def sample_name(rec):
    """The sample's name with a hash of its text. One fingerprint can come back with another sample (a report sent again
    after a fix), and that sample must never land on the fixture an earlier fix committed."""
    stem, _, ext = rec["fixture"]["name"].rpartition(".")
    return "%s-%s.%s" % (stem, hashlib.sha256(rec["fixture"]["text"].encode()).hexdigest()[:8], ext)


def fixture_dest(comp, rec):
    if not rec.get("fixture"):
        return ""
    rel = (comp.get("fixture_dir") or "tests/fixtures/escalations").strip("/")
    return "%s/%s-%s" % (rel, rec["fingerprint"][:12], sample_name(rec))


# ------------------------------------------------------------------------------------------------ private-info check
_SCAN = []


def _scanner():
    if not _SCAN:
        named = (os.environ.get("ESCALATION_SCAN") or os.environ.get("POLLER_SCAN") or "").split()
        places = [Path(named[-1])] if named else []
        places += [HERE / "queue-image" / "scan-private-info.py", Path("/opt/queue/ci/scan-private-info.py")]
        p = next(x for x in places if x.is_file())       # none found -> StopIteration -> the report is refused
        spec = importlib.util.spec_from_file_location("scan_private_info", str(p))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        pats = os.environ.get("QUEUE_PRIVATE_PATTERNS") or str(Path.home() / ".config" / "ollama-queue" / "private-patterns.txt")
        _SCAN.append((mod, mod.load_patterns(pats)))
    return _SCAN[0]


def looks_private(text):
    """The kind of the first private-looking thing in `text`, else "". Never returns the text itself."""
    if MONEY_RE.search(text):
        return "money"
    if LONGNUM_RE.search(text):
        return "long number"
    try:
        mod, pats = _scanner()
    except Exception:  # noqa: BLE001 - no scanner, no report: fail closed
        return "scanner unavailable"
    for line in text.splitlines():
        hits = mod.scan_line(line, pats)
        if hits:
            return str(hits[0][0])
    return ""


# ------------------------------------------------------------------------------------------------ the route
def auth(headers, tok=None):
    tok = token() if tok is None else tok
    if not tok:
        return 503, {"error": "E_OFF", "detail": "escalations are off (no ESCALATION_INTAKE_TOKEN on the queue)"}
    got = (headers.get("Authorization") or "") if headers is not None else ""
    if got[:7].lower() != "bearer " or not hmac.compare_digest(got[7:].strip().encode(), tok.encode()):
        return 401, {"error": "E_AUTH"}
    return None


def _bad(detail):
    return None, (400, {"error": "E_BODY", "detail": detail})


def _day(s):
    try:
        return dt.date.fromisoformat(s) if isinstance(s, str) and DAY_RE.match(s) else None
    except ValueError:
        return None


def _body(raw, cfg, today):
    try:
        d = json.loads(raw or b"{}")
    except ValueError:
        return _bad("body is not JSON")
    if not isinstance(d, dict):
        return _bad("body must be a JSON object")
    repo, comp = d.get("repo"), d.get("component")
    if not isinstance(repo, str) or not REPO_RE.match(repo) or not isinstance(comp, str) or not NAME_RE.match(comp):
        return _bad("repo: owner/name; component: a short lowercase name")
    if component_of(cfg, repo, comp) is None:
        return _bad("unknown repo or component")
    cls, sig, fp = d.get("error_class"), d.get("signal"), d.get("fingerprint")
    if cls not in CODE_CLASSES + HUMAN_CLASSES:
        return _bad("error_class: one of " + ", ".join(CODE_CLASSES + HUMAN_CLASSES))
    if not isinstance(sig, str) or not NAME_RE.match(sig):
        return _bad("signal: a short lowercase name")
    if not isinstance(fp, str) or not FP_RE.match(fp):
        return _bad("fingerprint: 12 to 64 hex characters")
    count = d.get("count", 1)
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 100000:
        return _bad("count: a whole number from 1")
    last = _day(d.get("last_day")) or today
    first = _day(d.get("first_day")) or last
    if not (today - dt.timedelta(days=60) <= first <= last <= today):
        return _bad("first_day / last_day: within the last 60 days, in order")
    fields = d.get("fields") or {}
    if not isinstance(fields, dict) or len(fields) > MAX_FIELDS:
        return _bad("fields: an object with at most %d entries" % MAX_FIELDS)
    clean = {}
    for k, v in fields.items():
        if not isinstance(k, str) or not KEY_RE.match(k) or not isinstance(v, str):
            return _bad("fields: lowercase keys, string values")
        v = CTRL_RE.sub(" ", v).replace("\n", " ").strip()
        if len(v) > MAX_FIELD:
            return _bad("field %s is over %d characters" % (k, MAX_FIELD))
        clean[k] = v
    pointer, perr = _pointer(d.get("pointer"), component_of(cfg, repo, comp))
    if perr:
        return _bad(perr)
    fx = d.get("fixture")
    fixture = None
    if fx is not None:
        if (not isinstance(fx, dict) or not isinstance(fx.get("name"), str) or not FIXTURE_RE.match(fx["name"])
                or not isinstance(fx.get("text"), str)):
            return _bad("fixture: {name: <name>.txt|html|json|xml, text: <string>}")
        text = CTRL_RE.sub("", fx["text"]).replace("\r\n", "\n").replace("\r", "\n")
        if not text.strip() or len(text.encode()) > MAX_FIXTURE:
            return _bad("fixture text: 1 to %d bytes" % MAX_FIXTURE)
        fixture = {"name": fx["name"], "text": text}
    ptext = " ".join(str(x) for x in ((pointer or {}).get("files") or []) + [(pointer or {}).get("fn", ""), (pointer or {}).get("step", ""), (pointer or {}).get("test", "")])
    for where, text in ([("field " + k, v) for k, v in clean.items()] + ([("fixture", fixture["text"])] if fixture else [])
                        + ([("pointer", ptext)] if pointer else [])):
        kind = looks_private(text)
        if kind:
            return None, (422, {"error": "E_PRIVATE", "detail": "%s looks private (%s); nothing was stored" % (where, kind)})
    return {"repo": repo, "component": comp, "error_class": cls, "signal": sig, "fingerprint": fp, "count": count,
            "first_day": first.isoformat(), "last_day": last.isoformat(), "fields": clean, "fixture": fixture, "pointer": pointer}, None


def spool_path(base, repo, fp):
    return Path(base) / "spool" / ("%s--%s.json" % (re.sub(r"[^A-Za-z0-9]+", "-", repo).strip("-").lower(), fp))


def save(base, req):
    """Store one report, merged with an earlier one for the same repo + fingerprint (the dedup)."""
    path = spool_path(base, req["repo"], req["fingerprint"])
    try:
        old = json.loads(path.read_text())
    except (OSError, ValueError):
        old = None
    rec = dict(req)
    if isinstance(old, dict):
        rec["count"] = max(int(old.get("count") or 0), req["count"])
        rec["first_day"] = min(str(old.get("first_day") or req["first_day"]), req["first_day"])
        rec["fixture"] = req["fixture"] or old.get("fixture")
        rec["pointer"] = req.get("pointer") or old.get("pointer")
    _write(path, json.dumps(rec))
    return rec


def handle(method, path, headers, body=b"", base=None, today=None):
    """The whole route: -> (status, obj)."""
    denied = auth(headers)
    if denied:
        return denied
    if path.split("?", 1)[0].rstrip("/") != ROUTE:
        return 404, {"error": "E_NOT_FOUND"}
    if method != "POST":
        return 405, {"error": "E_METHOD"}
    if len(body or b"") > MAX_BODY:
        return 413, {"error": "E_SIZE", "detail": "body over %d bytes" % MAX_BODY}
    base = Path(base or home())
    req, err = _body(body, load_config(base), today or dt.date.today())
    if err:
        return err
    rec = save(base, req)
    return 200, {"ok": True, "fingerprint": rec["fingerprint"], "count": rec["count"]}


# ------------------------------------------------------------------------------------------------ the decision loop
def issue_text(rec, comp=None):
    """(title, body) from the fixed templates. Only validated, scanned values and the operator's config go in."""
    fields = "".join("- %s: `%s`\n" % (k, v.replace("`", "'")) for k, v in sorted((rec.get("fields") or {}).items()))
    fixture = ""
    if rec.get("fixture"):
        dest = fixture_dest(comp or {}, rec)
        # The sample stays on the queue host: the local lane commits it into its fix branch, the claude lane fetches it.
        fixture = "- sample: a sanitized one is stored with the report on the queue host (synthetic values only)%s\n" % (
            "; the fix commits it at `%s`" % dest if dest else "")
    where = ""
    if comp is not None:
        p = effective_pointer(comp, rec)
        if p["files"]:
            where += "- code: %s\n" % ", ".join("`%s`" % f for f in p["files"])
        if p.get("fn"):
            where += "- function: `%s`\n" % p["fn"]
        if p.get("step"):
            where += "- plan step: `%s` (fix the step's data in the plan file, not code)\n" % p["step"]
        if p.get("test"):
            where += "- test to add or extend: `%s`%s\n" % (p["test"], (", run with `%s`" % p["test_cmd"]) if p.get("test_cmd") else "")
        where += "- expected after the fix: %s\n" % p["expected"]
        where += OTHER_OUTCOME
    return TITLE.format(**rec), BODY.format(**{**rec, "fields": fields, "fixture": fixture + where})


def _notify(title, message, key):
    try:
        subprocess.run([sys.executable, str(HERE / "notify-operator.py"), "--dedupe-key", key, "--dedupe-s", "86400", title, message],
                       capture_output=True, timeout=60)
        return True
    except Exception:  # noqa: BLE001
        return False


def caps(cfg, name):
    """The per-lane caps for "daily" / "repo_daily": an int applies to each lane, a dict names them. -> {lane: int}"""
    v, dflt = cfg.get(name), DEFAULTS[name]
    out = {}
    for lane in LANES:
        default = dflt.get(lane, 0) if isinstance(dflt, dict) else dflt
        x = v.get(lane, default) if isinstance(v, dict) else v
        try:
            out[lane] = max(0, int(x))
        except (TypeError, ValueError):
            out[lane] = default
    return out


def _used(st, today, lane, repo=None):
    day = st["filed"].get(today.isoformat()) or {}
    return int(day.get("%s#%s" % (repo, lane) if repo else "_" + lane) or 0)


def _spend(st, today, lane, repo):
    day = st["filed"].setdefault(today.isoformat(), {})
    for k in ("_" + lane, "%s#%s" % (repo, lane)):
        day[k] = int(day.get(k) or 0) + 1


def decide(rec, cfg, st, today):
    """-> (action, why): notify | file | wait | skip. Pure."""
    comp = component_of(cfg, rec["repo"], rec["component"])
    if comp is None:
        return "skip", "unknown-component"
    key = "%s:%s" % (rec["repo"], rec["fingerprint"])
    seen = st["fp"].get(key) or {}
    lane = comp.get("lane") or "notify"
    cooled = True
    if seen.get("day"):
        cooled = (today - dt.date.fromisoformat(seen["day"])).days >= int(cfg["cooldown_days"])
    if rec["error_class"] in HUMAN_CLASSES or lane not in LANES:
        return ("notify", "human-class") if cooled else ("skip", "already-notified")
    if any(ENV_RE.search(str(v)) for v in list((rec.get("fields") or {}).values()) + [rec.get("signal", "")]):
        return "skip", "environmental"
    if rec["count"] < int(comp.get("min_count") or cfg["min_count"]):
        return "wait", "below-min-count"
    if seen.get("status") == "filed":
        if not cooled:
            return "skip", "already-filed"
        if str(rec.get("last_day") or "") <= str(seen.get("day") or ""):
            return "skip", "no-recurrence"  # an old report sent again, not a sighting since the issue was filed
        if seen.get("refiled"):
            return "notify", "recurred-after-fix"
    if _used(st, today, lane) >= caps(cfg, "daily")[lane]:
        return "wait", "daily-limit"
    if _used(st, today, lane, rec["repo"]) >= caps(cfg, "repo_daily")[lane]:
        return "wait", "repo-daily-limit"
    return "file", lane


def ensure_labels(repo, gh):
    """Make sure the three labels exist on `repo` (create the missing ones). Remembered per repo per process.
    Raises when it cannot be sure; the caller then skips the report without spending anything."""
    if repo in _LABELS_OK:
        return
    def listed():  # GitHub label names are case-insensitive
        return {str(x.get("name")).lower() for x in json.loads(gh("label", "list", "-R", repo, "--limit", "200", "--json", "name") or "[]")}
    have = listed()
    for name, (color, desc) in LABEL_META.items():
        if name in have:
            continue
        try:
            gh("label", "create", name, "-R", repo, "--color", color, "--description", desc)
        except Exception as e:  # noqa: BLE001 - made by someone else a moment ago is fine
            if "already exists" not in str(e).lower() and name not in listed():
                raise
    _LABELS_OK.add(repo)


def find_filed(repo, fp, gh, exclude=()):
    """The number of an issue this intake already created for fingerprint `fp` (a create that succeeded but was reported
    as failed), else None. Looks only at issues labelled auto-escalated; the fingerprint is in the body."""
    rows = json.loads(gh("issue", "list", "-R", repo, "--label", AUTO_LABEL, "--state", "all", "--search", "%s in:body" % fp,
                         "--json", "number", "--limit", "5") or "[]")
    nums = [int(x["number"]) for x in rows if isinstance(x, dict) and str(x.get("number", "")).isdigit()]
    nums = [x for x in nums if x not in exclude]  # an issue from an earlier cycle of this fingerprint is not this attempt's
    return min(nums) if nums else None


def _budget(cfg, st, today):
    c = caps(cfg, "daily")
    return {lane: {"used": _used(st, today, lane), "cap": c[lane]} for lane in LANES}


def repo_modes(cfg, log=None):
    """{repo: effective mode} for every configured source: the repo's own "mode" when set, else the global one. A global
    mode that is not dry/live makes every repo "off"; an invalid repo value is "off" (one log line when log is given)."""
    g = cfg.get("mode")
    g = g if g in ("dry", "live") else "off"
    out = {}
    for repo, src in (cfg.get("sources") or {}).items():
        m = src.get("mode") if isinstance(src, dict) else None
        if g == "off" or m is None:
            out[repo] = g
        elif m in ("off", "dry", "live"):
            out[repo] = m
        else:
            out[repo] = "off"
            if log:
                log("escalation: invalid mode for %s, treated as off" % repo)
    return out


def tick(gh=None, log=print, notify=_notify, base=None, today=None):
    """One pass over the stored reports. gh(*args) runs the GitHub CLI and returns its stdout (the poller's wrapper).
    -> the summary dict described in the module docstring."""
    base = Path(base or home())
    cfg = load_config(base)
    today = today or dt.date.today()
    st = load_state(base)
    out = {"mode": cfg.get("mode"), "off": False, "considered": 0, "filed": 0, "would_file": 0, "notified": 0,
           "skipped": {}, "errors": 0, "modes": {}, "budget": _budget(cfg, st, today)}

    seen_keys, broken = set(), set()

    def skip(why):
        out["skipped"][why] = out["skipped"].get(why, 0) + 1

    def failed(key, rec, what, e):
        """Count one failed attempt for this report (labels or create): alert once at 3, then retry once a day."""
        fail = st["fail"].get(key) or {}
        fail = {"n": int(fail.get("n") or 0) + 1, "day": today.isoformat(), "notified": bool(fail.get("notified"))}
        log("escalation: %s failed for %s (%s), failure %d" % (what, rec["repo"], type(e).__name__, fail["n"]))
        if fail["n"] >= FAIL_NOTIFY_AT and not fail["notified"]:
            notify("Fix issue filing is failing", FAIL_NOTIFY.format(n=fail["n"], **rec), "esc-fail-" + rec["fingerprint"])
            fail["notified"] = True
        st["fail"][key] = fail
        save_state(st, base)
        out["errors"] += 1
    if cfg.get("mode") not in ("dry", "live") or (base / "OFF").exists():
        out["off"] = True
        out["modes"] = repo_modes(cfg)
        return out
    modes = out["modes"] = repo_modes(cfg, log)
    for path in sorted((base / "spool").glob("*.json")):
        try:
            rec = json.loads(path.read_text())
            action, why = decide(rec, cfg, st, today)
        except Exception as e:  # noqa: BLE001 - one bad file never stops the others
            log("escalation: unreadable report skipped (%s)" % type(e).__name__)
            out["errors"] += 1
            continue
        out["considered"] += 1
        key = "%s:%s" % (rec["repo"], rec["fingerprint"])
        seen_keys.add(key)
        mode = modes.get(rec["repo"], cfg["mode"])
        if mode == "off":
            skip("repo-off")
            continue
        if action == "wait" or (action == "skip" and mode == "dry"):
            skip(why)
            continue
        if action == "skip":  # live: already handled (cooldown, unknown component); the report is dropped, a new one restarts it
            skip(why)
        if mode == "dry":
            if action == "file":
                out["would_file"] += 1
                log("escalation: would file %s %s class=%s lane=%s labels=%s,%s" % (
                    rec["repo"], rec["component"], rec["error_class"], why, LANES[why], AUTO_LABEL))
            else:
                skip("dry-" + action)
                log("escalation: would %s %s %s class=%s (%s)" % (action, rec["repo"], rec["component"], rec["error_class"], why))
            continue
        if action == "notify":
            notify("Needs you: " + rec["component"], NOTIFY.format(**rec), "esc-" + rec["fingerprint"])
            st["fp"][key] = {**(st["fp"].get(key) or {}), "status": "notified", "day": today.isoformat()}
            out["notified"] += 1
        elif action == "file":
            comp = component_of(cfg, rec["repo"], rec["component"])
            fail = st["fail"].get(key) or {}
            if int(fail.get("n") or 0) >= FAIL_NOTIFY_AT and fail.get("day") == today.isoformat():
                skip("retry-tomorrow")
                continue
            if rec["repo"] in broken:  # one create failed for this repo this tick: do not hammer it
                skip("repo-create-failed")
                continue
            try:
                ensure_labels(rec["repo"], gh)
            except Exception as e:  # noqa: BLE001
                failed(key, rec, "label check", e)
                broken.add(rec["repo"])  # the repo's other reports wait without counting their own failure or alert
                skip("labels")
                continue
            title, body = issue_text(rec, comp)
            n = None
            try:
                if fail.get("n"):  # a create that GitHub finished but reported as failed must not be filed twice
                    old = set()
                    prev = (st["fp"].get(key) or {}).get("issue")
                    if isinstance(prev, int):
                        old.add(prev)
                    old |= {int(k.rsplit("#", 1)[1]) for k, m in st["issues"].items()
                            if k.startswith(rec["repo"] + "#") and isinstance(m, dict) and m.get("fingerprint") == rec["fingerprint"]}
                    n = find_filed(rec["repo"], rec["fingerprint"], gh, old)
                if n is None:
                    url = gh("issue", "create", "-R", rec["repo"], "--title", title, "--body", body,
                             "--label", LANES[why], "--label", AUTO_LABEL)
                    n = int(re.search(r"/issues/(\d+)\s*$", str(url).strip()).group(1))
            except Exception as e:  # noqa: BLE001 - nothing spent, nothing marked: the report stays for the next pass
                failed(key, rec, "issue create", e)
                broken.add(rec["repo"])
                skip("create-failed")
                continue
            st["fail"].pop(key, None)
            meta = {k: rec[k] for k in ("fingerprint", "component", "error_class", "signal", "fields", "count")}
            ptr = effective_pointer(comp, rec)
            meta.update({"lane": why, "file": (ptr["files"][0] if ptr["files"] else comp.get("file") or ""), "pointer": ptr})
            if rec.get("fixture"):
                store = base / "fixtures" / ("%s--%s" % (rec["fingerprint"], sample_name(rec)))
                try:
                    _write(store, rec["fixture"]["text"])
                    meta["fixture"] = {"store": str(store), "path": fixture_dest(comp, rec)}
                except OSError as e:  # the issue exists: record it anyway so the next tick does not file it again
                    log("escalation: fixture not stored (%s)" % type(e).__name__)
                    out["errors"] += 1
            st["issues"]["%s#%d" % (rec["repo"], n)] = meta
            was = st["fp"].get(key) or {}
            st["fp"][key] = {"status": "filed", "issue": n, "day": today.isoformat(), "refiled": was.get("status") == "filed"}
            _spend(st, today, why, rec["repo"])
            out["filed"] += 1
            log("escalation: filed %s#%d (%s)" % (rec["repo"], n, why))
        save_state(st, base)
        try:
            path.unlink()
        except OSError:
            pass
    if "live" in modes.values():
        gone = [k for k in st["fail"] if k not in seen_keys and modes.get(k.rsplit(":", 1)[0]) == "live"]
        for k in gone:
            del st["fail"][k]
        if gone:
            save_state(st, base)
    out["budget"] = _budget(cfg, st, today)
    return out


POLLER_KEYS = ("ts", "result", "wait_since", "model", "accepted_today", "daily_cap", "jobs_by_status", "last_error", "intake")
TICK_KEYS = ("mode", "off", "considered", "filed", "would_file", "notified", "skipped", "errors", "modes", "budget")


def _num(x):
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def poller_status(path=None):
    """The poller's status.json reduced to the contract keys, else None (missing or unreadable)."""
    p = Path(path) if path else Path(os.environ.get("POLLER_HOME") or Path.home() / ".ollama-dispatch" / "issue-poller") / "status.json"
    try:
        d = json.loads(p.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict):
        return None
    out = {k: d.get(k) for k in POLLER_KEYS}
    for k in ("model", "result"):
        out[k] = str(out[k])[:80] if isinstance(out[k], str) else None
    out["last_error"] = str(out["last_error"])[:200] if isinstance(out["last_error"], str) else None
    for k in ("ts", "wait_since", "accepted_today", "daily_cap"):
        out[k] = _num(out[k])
    jb = out["jobs_by_status"]
    out["jobs_by_status"] = ({str(k)[:40]: v for k, v in jb.items() if _num(v) is not None} if isinstance(jb, dict) else None)
    it = out["intake"]
    out["intake"] = {k: it.get(k) for k in TICK_KEYS if k in it} if isinstance(it, dict) else None
    return out


def status(base=None, today=None, poller_path=None):
    """Body of GET /api/escalations/status. Counts and names from the config only; never fixtures, fields or pointers."""
    base = Path(base or home())
    cfg = load_config(base)
    today = today or dt.date.today()
    st = load_state(base)
    sources = {}
    for repo, src in (cfg.get("sources") or {}).items():
        comps = (src or {}).get("components") if isinstance(src, dict) else None
        if isinstance(comps, dict):
            sources[repo] = {c: (v.get("lane") or "notify") for c, v in comps.items() if isinstance(v, dict)}
    modes = repo_modes(cfg)
    if (base / "OFF").exists():
        modes = {r: "off" for r in modes}
    rows = {}
    for path in sorted((base / "spool").glob("*.json")):
        try:
            rec = json.loads(path.read_text())
            comp = component_of(cfg, rec["repo"], rec["component"]) or {}
            k = (rec["repo"], rec["component"], rec["error_class"])
            row = rows.setdefault(k, {"repo": k[0], "component": k[1], "error_class": k[2], "fingerprints": 0,
                                      "max_count": 0, "eligible": 0, "filed": 0})
            n = int(rec["count"])
            row["fingerprints"] += 1
            row["max_count"] = max(row["max_count"], n)
            row["eligible"] += n >= int(comp.get("min_count") or cfg["min_count"])
            row["filed"] += (st["fp"].get("%s:%s" % (rec["repo"], rec["fingerprint"])) or {}).get("status") == "filed"
        except Exception:  # noqa: BLE001
            continue
    day = st["filed"].get(today.isoformat()) or {}
    rcaps = caps(cfg, "repo_daily")
    repos = {r: {lane: {"used": int(day.get("%s#%s" % (r, lane)) or 0), "cap": rcaps[lane]} for lane in LANES} for r in sources}
    return {"mode": cfg.get("mode"), "off": cfg.get("mode") not in ("dry", "live") or (base / "OFF").exists(),
            "modes": modes,
            "thresholds": {"min_count": cfg["min_count"], "cooldown_days": cfg["cooldown_days"],
                           "daily": caps(cfg, "daily"), "repo_daily": rcaps},
            "sources": sources, "spool": list(rows.values()),
            "budget": _budget(cfg, st, today), "repo_budget": repos, "issues": len(st["issues"]),
            "tracked": len(st["fp"]), "backing_off": len(st["fail"]), "poller": poller_status(poller_path)}


def meta_for(repo, n, base=None):
    """What the intake recorded when it filed repo#n, else None. The poller reads THIS, never the issue's text."""
    m = load_state(base)["issues"].get("%s#%d" % (repo, int(n)))
    return m if isinstance(m, dict) else None


if __name__ == "__main__":
    st = load_state()
    print(json.dumps({"mode": load_config().get("mode"), "modes": repo_modes(load_config()), "issues": len(st["issues"]), "fingerprints": len(st["fp"]),
                      "waiting": len(list((home() / "spool").glob("*.json")))}))
