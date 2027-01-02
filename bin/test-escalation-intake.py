#!/usr/bin/env python3
"""Tests for self-escalation (2026-11-30): escalation_intake.py (POST /api/escalations rules, storage, the decision loop)
and the issue poller's handling of an issue the intake filed (description, sample commit, per-class model, cap)."""
import datetime as dt
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))
import escalation_intake as E  # noqa: E402

FAILS, N = [], [0]
TOK = "e" * 32
AUTH = {"Authorization": "Bearer " + TOK}
TODAY = dt.date(2026, 11, 30)
REPO = "octo/shop-tracker"
FP = "ab12cd34ef56ab12"
CFG = {"mode": "live", "sources": {REPO: {"components": {
    "group-notice": {"file": "lib/mail.ts", "fixture_dir": "lib/fixtures/escalations", "lane": "local"},
    "books": {"file": "lib/books.ts", "lane": "claude"},
    "login": {"lane": "notify"}}}}}


def chk(name, cond, detail=""):
    N[0] += 1
    if not cond:
        FAILS.append(name)
        print("FAIL", name, detail)


def report(**over):
    d = {"repo": REPO, "component": "group-notice", "error_class": "parse", "signal": "unparsed-notice",
         "fingerprint": FP, "count": 3, "first_day": "2026-11-28", "last_day": "2026-11-30",
         "fields": {"sender_domain": "example.com", "subject_shape": "action required: commitment # needs an invoice"},
         "fixture": {"name": "notice.txt", "text": "Action required\nCommitment ID: AAAA-0000\nDeadline: 0000-00-00\n"}}
    d.update(over)
    return d


def post(base, body, headers=AUTH):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return E.handle("POST", "/api/escalations", headers, raw, base=base, today=TODAY)


def mkgh(calls, url="https://github.com/%s/issues/41\n" % REPO, labels=None, fail_label=False, fail_create=None, listed=None, order=None):
    """A fake gh: label list/create are answered (and recorded in `labels`), issue create is recorded in `calls`."""
    have = [] if labels is None else labels

    def gh(*a):
        if order is not None:
            order.append((a[0], a[1], len(have)))
        if a[:2] == ("issue", "list"):
            return json.dumps([{"number": n} for n in (listed or [])])
        if a[:2] == ("label", "list"):
            if fail_label:
                raise RuntimeError("label list down")
            return json.dumps([{"name": n} for n in have])
        if a[:2] == ("label", "create"):
            if a[2].lower() in [h.lower() for h in have]:
                raise RuntimeError("label already exists")
            have.append(a[2])
            return ""
        if fail_create and fail_create():
            raise RuntimeError("gh down")
        calls.append(a)
        return url(len(calls)) if callable(url) else url
    return gh


def new_base(cfg=CFG):
    E._LABELS_OK.clear()
    base = Path(tempfile.mkdtemp(prefix="esc-test-"))
    (base / "config.json").write_text(json.dumps(cfg))
    return base


def test_route():
    base = new_base()
    os.environ.pop("ESCALATION_INTAKE_TOKEN", None)
    chk("no token = 503", post(base, report())[0] == 503)
    os.environ["ESCALATION_INTAKE_TOKEN"] = "short"
    chk("short token = 503", post(base, report())[0] == 503)
    os.environ["ESCALATION_INTAKE_TOKEN"] = TOK
    chk("wrong token = 401", post(base, report(), {"Authorization": "Bearer " + "x" * 32})[0] == 401)
    chk("no header = 401", post(base, report(), {})[0] == 401)
    chk("other path = 404", E.handle("POST", "/api/other", AUTH, b"{}", base=base)[0] == 404)
    chk("GET = 405", E.handle("GET", "/api/escalations", AUTH, b"", base=base)[0] == 405)
    chk("big body = 413", post(base, b"x" * (E.MAX_BODY + 1))[0] == 413)
    chk("not JSON = 400", post(base, b"{")[0] == 400)
    st, obj = post(base, report())
    chk("good report = 200", st == 200 and obj.get("count") == 3, str(obj))
    f = E.spool_path(base, REPO, FP)
    chk("stored 0600", f.is_file() and stat.S_IMODE(f.stat().st_mode) == 0o600)
    post(base, report(count=2, first_day="2026-11-20", fixture=None))
    rec = json.loads(f.read_text())
    chk("repeat merges: one file, highest count, earliest day, sample kept",
        len(list((base / "spool").glob("*.json"))) == 1 and rec["count"] == 3 and rec["first_day"] == "2026-11-20"
        and rec["fixture"]["name"] == "notice.txt", str(rec)[:200])
    for name, over in [
        ("unknown repo", {"repo": "octo/other"}), ("unknown component", {"component": "nope"}),
        ("bad class", {"error_class": "weird"}), ("bad signal", {"signal": "Has Spaces"}),
        ("bad fingerprint", {"fingerprint": "xyz"}), ("count 0", {"count": 0}), ("count bool", {"count": True}),
        ("future day", {"last_day": "2026-12-05"}), ("old day", {"first_day": "2026-01-01"}),
        ("field key", {"fields": {"Bad Key": "x"}}), ("field not string", {"fields": {"a": 1}}),
        ("field too long", {"fields": {"a": "x" * 200}}), ("too many fields", {"fields": {"k" + "a" * i: "v" for i in range(9)}}),
        ("fixture name", {"fixture": {"name": "../x.txt", "text": "a"}}), ("fixture ext", {"fixture": {"name": "x.sh", "text": "a"}}),
        ("fixture empty", {"fixture": {"name": "x.txt", "text": "  "}}),
        ("fixture too big", {"fixture": {"name": "x.txt", "text": "a" * (E.MAX_FIXTURE + 1)}}),
    ]:
        chk("400 on " + name, post(base, report(**over))[0] == 400, name)


def test_private():
    base = new_base()
    os.environ["ESCALATION_INTAKE_TOKEN"] = TOK
    bad = {"email in field": {"fields": {"sender": "someone" + "@" + "mail.example.net"}},
           "amount in fixture": {"fixture": {"name": "n.txt", "text": "Total: $1,249.99"}},
           "long number in fixture": {"fixture": {"name": "n.txt", "text": "Order 114-5551234-9876543"}},
           "private address in fixture": {"fixture": {"name": "n.txt", "text": "host 192.168." + "4.20"}},
           "token in fixture": {"fixture": {"name": "n.txt", "text": "key gh" + "p_" + "a1B2" * 9}}}
    for name, over in bad.items():
        st, obj = post(base, report(fingerprint="ff" * 8, **over))
        chk("422 on " + name, st == 422 and obj.get("error") == "E_PRIVATE", str((st, obj)))
        chk("refusal does not echo the value: " + name, "1,249" not in json.dumps(obj) and "someone" not in json.dumps(obj))
    chk("nothing stored on a refusal", not list((base / "spool").glob("*.json")))
    chk("zeroed values pass", post(base, report(fixture={"name": "n.txt", "text": "Total: $0,000.00\nOrder 000-0000000-0000000"}))[0] == 200)
    old = os.environ.get("ESCALATION_SCAN")
    os.environ["ESCALATION_SCAN"] = str(base / "missing.py")
    saved, E._SCAN[:] = list(E._SCAN), []
    real = (E.HERE, Path("/opt/queue/ci/scan-private-info.py").is_file())
    E.HERE = base
    try:
        if not real[1]:
            chk("no scanner = refused", post(base, report(fingerprint="aa" * 8))[0] == 422)
    finally:
        E.HERE = real[0]
        E._SCAN[:] = saved
        os.environ.pop("ESCALATION_SCAN", None) if old is None else os.environ.__setitem__("ESCALATION_SCAN", old)


def test_decide():
    cfg = {**E.DEFAULTS, **CFG}
    st = {"fp": {}, "filed": {}, "issues": {}}
    r = report()
    chk("code class over the count -> file on its lane", E.decide(r, cfg, st, TODAY) == ("file", "local"))
    chk("claude lane component", E.decide(report(component="books"), cfg, st, TODAY) == ("file", "claude"))
    chk("environmental error shape -> skip", E.decide(report(fields={"error_shape": "extension context invalidated"}), cfg, st, TODAY) == ("skip", "environmental"))
    chk("page-timeout is a changed page -> counted", E.decide(report(fields={"code": "page-timeout"}), cfg, st, TODAY)[1] != "environmental")
    chk("a plain timeout -> skip", E.decide(report(fields={"code": "request timeout"}), cfg, st, TODAY) == ("skip", "environmental"))
    chk("issue offers the handled-elsewhere outcome", "handles" in E.issue_text(r, {"files": ["a.ts"]})[1] and "other outcome" in E.issue_text(r, {"files": ["a.ts"]})[1])
    chk("below min count -> wait", E.decide(report(count=2), cfg, st, TODAY)[0] == "wait")
    for cls in E.HUMAN_CLASSES:
        chk("human class %s -> notify, even at count 1" % cls, E.decide(report(error_class=cls, count=1), cfg, st, TODAY)[0] == "notify")
    chk("notify-lane component -> notify", E.decide(report(component="login"), cfg, st, TODAY)[0] == "notify")
    key = "%s:%s" % (REPO, FP)
    st["fp"][key] = {"status": "filed", "issue": 7, "day": "2026-11-29"}
    chk("same fingerprint already filed -> skip", E.decide(r, cfg, st, TODAY) == ("skip", "already-filed"))
    st["fp"][key]["day"] = "2026-11-20"
    chk("back after the cooldown -> file once more", E.decide(r, cfg, st, TODAY)[0] == "file")
    chk("an old report resent after the cooldown -> no refile", E.decide(report(last_day="2026-11-19"), cfg, st, TODAY) == ("skip", "no-recurrence"))
    st["fp"][key]["refiled"] = True
    chk("back again after a refile -> a person", E.decide(r, cfg, st, TODAY) == ("notify", "recurred-after-fix"))
    st = {"fp": {}, "filed": {TODAY.isoformat(): {"_local": 20}}, "issues": {}}
    chk("daily limit -> wait", E.decide(r, cfg, st, TODAY) == ("wait", "daily-limit"))
    chk("a full local lane leaves the claude lane free", E.decide(report(component="books"), cfg, st, TODAY) == ("file", "claude"))
    st = {"fp": {}, "filed": {TODAY.isoformat(): {"_local": 1, REPO + "#local": 1}}, "issues": {}}
    chk("per-repo daily limit -> wait", E.decide(r, cfg, st, TODAY) == ("wait", "repo-daily-limit"))
    st = {"fp": {"%s:%s" % (REPO, FP): {"status": "notified", "day": "2026-11-29"}}, "filed": {}, "issues": {}}
    chk("human class already alerted -> skip", E.decide(report(error_class="auth"), cfg, st, TODAY) == ("skip", "already-notified"))


def test_tick():
    os.environ["ESCALATION_INTAKE_TOKEN"] = TOK
    calls, notes, logs = [], [], []

    gh = mkgh(calls)

    def notify(title, message, key):
        notes.append((title, message, key))

    for mode in ("off", "dry"):
        base = new_base({**CFG, "mode": mode})
        post(base, report())
        out = E.tick(gh=gh, log=logs.append, notify=notify, base=base, today=TODAY)
        chk("mode %s files nothing" % mode, not calls and not notes and out["filed"] == 0)
        chk("mode %s keeps the report" % mode, len(list((base / "spool").glob("*.json"))) == 1)
    chk("dry run says what it would do", any("would file" in x for x in logs), str(logs))
    base = new_base()
    post(base, report())
    (base / "OFF").write_text("")
    E.tick(gh=gh, log=logs.append, notify=notify, base=base, today=TODAY)
    chk("kill switch file stops the loop", not calls)
    (base / "OFF").unlink()

    out = E.tick(gh=gh, log=logs.append, notify=notify, base=base, today=TODAY)
    chk("live: one issue filed", out["filed"] == 1 and len(calls) == 1, str(out))
    a = calls[0]
    chk("issue goes to the reporting repo with both labels",
        a[:4] == ("issue", "create", "-R", REPO) and "local-fix" in a and "auto-escalated" in a, str(a))
    title, body = a[a.index("--title") + 1], a[a.index("--body") + 1]
    chk("title from the template", title == "[auto] group-notice: unparsed-notice", title)
    chk("body carries the fields but not the sample text", "subject_shape" in body and "Commitment ID" not in body, body)
    meta = E.meta_for(REPO, 41, base)
    chk("record for the poller", meta and meta["file"] == "lib/mail.ts" and meta["error_class"] == "parse"
        and meta["fixture"]["path"] == "lib/fixtures/escalations/%s-notice-%s.txt" % (
            FP[:12], hashlib.sha256(Path(meta["fixture"]["store"]).read_bytes()).hexdigest()[:8]), str(meta))
    one, two = ({"fingerprint": FP, "fixture": {"name": "notice.txt", "text": t}} for t in ("one\n", "two\n"))
    chk("a new sample under the same fingerprint never lands on an earlier sample's path",
        E.fixture_dest({}, one) != E.fixture_dest({}, two) and E.fixture_dest({}, one) == E.fixture_dest({}, dict(one)))
    chk("sample stored 0600", stat.S_IMODE(Path(meta["fixture"]["store"]).stat().st_mode) == 0o600)
    chk("report removed once handled", not list((base / "spool").glob("*.json")))
    post(base, report(count=9))
    out = E.tick(gh=gh, log=logs.append, notify=notify, base=base, today=TODAY)
    chk("same fingerprint again: no second issue", len(calls) == 1 and out["filed"] == 0)
    post(base, report(fingerprint="cd" * 8, component="books"))
    E.tick(gh=gh, log=logs.append, notify=notify, base=base, today=TODAY)
    chk("a claude-lane report does not use the local lane's slot", len(calls) == 2 and "claude-fix" in calls[1] and "local-fix" not in calls[1])
    post(base, report(fingerprint="dd" * 8))
    out = E.tick(gh=gh, log=logs.append, notify=notify, base=base, today=TODAY)
    chk("per-repo local cap holds the next local one back", len(calls) == 2 and out["skipped"].get("repo-daily-limit") == 1, str(out))
    E.tick(gh=gh, log=logs.append, notify=notify, base=base, today=TODAY + dt.timedelta(days=1))
    chk("next day it is filed on the local lane", len(calls) == 3 and "local-fix" in calls[2])

    post(base, report(fingerprint="ee" * 8, error_class="captcha", count=1, fixture=None))
    out = E.tick(gh=gh, log=logs.append, notify=notify, base=base, today=TODAY)
    chk("human class: an alert and never an issue", len(notes) == 1 and len(calls) == 3 and out["notified"] == 1, str(notes))
    chk("alert text has no field values", "example.com" not in notes[0][1] and notes[0][2] == "esc-" + "ee" * 8)

    def broken(*a):
        raise RuntimeError("gh down")
    base2 = new_base()
    post(base2, report())
    out = E.tick(gh=broken, log=logs.append, notify=notify, base=base2, today=TODAY)
    chk("gh failure: nothing recorded, report kept for the next pass",
        out["filed"] == 0 and len(list((base2 / "spool").glob("*.json"))) == 1 and not E.load_state(base2)["issues"])
    chk("gh failure: counted as an error, label step failed", out["errors"] == 1 and out["skipped"] == {"labels": 1}, str(out))


def test_labels():
    os.environ["ESCALATION_INTAKE_TOKEN"] = TOK
    base = new_base()
    post(base, report())
    calls, labels = [], ["local-fix"]
    order = []
    gh = mkgh(calls, labels=labels, order=order)
    out = E.tick(gh=gh, log=lambda m: None, notify=lambda *a: None, base=base, today=TODAY)
    mk = [o for o in order if o[:2] == ("issue", "create")]
    chk("the issue is created only after all three labels exist", len(mk) == 1 and mk[0][2] == 3, str(order))
    chk("missing labels are created, the present one is not", sorted(labels) == ["auto-escalated", "claude-fix", "local-fix"]
        and labels.count("local-fix") == 1, str(labels))
    chk("issue filed after the labels", out["filed"] == 1 and len(calls) == 1)
    seen = []

    def spy(*a):
        seen.append(a[:2])
        return gh(*a)
    post(base, report(fingerprint="cc" * 8, component="books"))
    E.tick(gh=spy, log=lambda m: None, notify=lambda *a: None, base=base, today=TODAY)
    chk("labels are cached per repo for the process: no second list", ("label", "list") not in seen, str(seen))
    # failure: nothing spent, nothing marked filed, report kept
    base2 = new_base()
    post(base2, report())
    calls2 = []
    out = E.tick(gh=mkgh(calls2, fail_label=True), log=lambda m: None, notify=lambda *a: None, base=base2, today=TODAY)
    st = E.load_state(base2)
    chk("label failure: no issue, no budget, not marked filed, report kept, error counted",
        not calls2 and out["filed"] == 0 and out["errors"] == 1 and out["budget"]["local"]["used"] == 0
        and not st["fp"] and not st["filed"] and len(list((base2 / "spool").glob("*.json"))) == 1, str(out))
    out = E.tick(gh=mkgh(calls2), log=lambda m: None, notify=lambda *a: None, base=base2, today=TODAY)
    chk("label failure: the next tick files it", out["filed"] == 1 and len(calls2) == 1)
    # label create fails and the label is still missing
    base3 = new_base()
    post(base3, report())

    def nocreate(*a):
        if a[:2] == ("label", "create"):
            raise RuntimeError("no rights")
        return mkgh([])(*a)
    out = E.tick(gh=nocreate, log=lambda m: None, notify=lambda *a: None, base=base3, today=TODAY)
    chk("label create failure skips the report", out["filed"] == 0 and out["errors"] == 1)


def test_label_edge():
    os.environ["ESCALATION_INTAKE_TOKEN"] = TOK
    quiet = dict(log=lambda m: None, notify=lambda *a: None, today=TODAY)
    # an existing label with other case counts as present
    base = new_base()
    post(base, report())
    calls, labels = [], ["Local-Fix"]
    out = E.tick(gh=mkgh(calls, labels=labels), base=base, **quiet)
    chk("case-insensitive label match: no duplicate create, filed", out["filed"] == 1 and labels.count("Local-Fix") == 1
        and "local-fix" not in labels, str(labels))
    # label made by someone else between our list and our create
    base = new_base()
    post(base, report())
    calls, labels, n = [], [], [0]
    inner = mkgh(calls, labels=labels)

    def race(*a):
        if a[:2] == ("label", "list"):
            n[0] += 1
            if n[0] == 1:
                return "[]"
            return inner(*a)
        if a[:2] == ("label", "create") and a[2] == "claude-fix":
            labels.append("claude-fix")
            raise RuntimeError("already_exists")
        return inner(*a)
    out = E.tick(gh=race, base=base, **quiet)
    chk("label created concurrently by someone else: not an error", out["filed"] == 1 and out["errors"] == 0, str(out))
    # repeated label failures alert once, then back off to once a day
    base = new_base()
    post(base, report())
    notes, lists = [], []

    def down(*a):
        lists.append(a[:2])
        raise RuntimeError("no scope")
    nf = lambda t, m, k: notes.append(k)  # noqa: E731
    for _ in range(4):
        E.tick(gh=down, base=base, log=lambda m: None, notify=nf, today=TODAY)
    chk("label failures: one alert after 3, no more label lists that day", notes == ["esc-fail-" + FP] and len(lists) == 3, str((notes, lists)))
    out = E.tick(gh=down, base=base, log=lambda m: None, notify=nf, today=TODAY + dt.timedelta(days=1))
    chk("label failures: retried the next day", len(lists) == 4 and out["errors"] == 1)
    chk("status counts the back-off", E.status(base=base, today=TODAY)["backing_off"] == 1)


def test_dedupe_and_prune():
    os.environ["ESCALATION_INTAKE_TOKEN"] = TOK
    quiet = dict(log=lambda m: None, notify=lambda *a: None)
    # create that GitHub finished but reported as failed: the retry adopts the existing issue
    base = new_base()
    post(base, report())
    state, calls = {"down": True}, []
    E.tick(gh=mkgh(calls, fail_create=lambda: state["down"]), base=base, today=TODAY, **quiet)
    state["down"] = False
    calls2 = []
    out = E.tick(gh=mkgh(calls2, listed=[77]), base=base, today=TODAY + dt.timedelta(days=1), **quiet)
    st = E.load_state(base)
    chk("retry adopts the issue GitHub already has: no second create",
        out["filed"] == 1 and not calls2 and st["fp"]["%s:%s" % (REPO, FP)]["issue"] == 77 and "%s#77" % REPO in st["issues"], str(out))
    # a first attempt never searches
    base = new_base()
    post(base, report())
    seen = []
    inner = mkgh([])

    def spy(*a):
        seen.append(a[:2])
        return inner(*a)
    E.tick(gh=spy, base=base, today=TODAY, **quiet)
    chk("first attempt does not search for duplicates", ("issue", "list") not in seen, str(seen))
    # after one failed create no more creates for that repo this tick
    base = new_base({**CFG, "daily": 8, "repo_daily": 8})
    for i in range(5):
        post(base, report(fingerprint="%02x" % (0x20 + i) * 8))
    calls = []
    out = E.tick(gh=mkgh(calls, fail_create=lambda: True), base=base, today=TODAY, **quiet)
    chk("one failed create stops the creates for that repo this tick", out["errors"] == 1 and out["skipped"].get("repo-create-failed") == 4, str(out))
    # stale fail records are pruned, a non-dict filed day does not break tick or status
    base = new_base()
    st = E.load_state(base)
    st["fail"]["%s:%s" % (REPO, "dd" * 8)] = {"n": 1, "day": "2026-11-01", "notified": False}
    st["filed"]["2026-11-29"] = 5
    E.save_state(st, base)
    post(base, report())
    out = E.tick(gh=mkgh([]), base=base, today=TODAY, **quiet)
    chk("stale failure record pruned, non-dict filed day tolerated", out["filed"] == 1 and not E.load_state(base)["fail"], str(out))
    chk("status tolerates it too", E.status(base=base, today=TODAY)["issues"] == 1)


def test_lane_budgets():
    cfg = {**E.DEFAULTS, **CFG}
    chk("int cap applies to each lane", E.caps({"daily": 2}, "daily") == {"local": 2, "claude": 2})
    chk("dict cap names the lanes", E.caps({"daily": {"local": 1, "claude": 3}}, "daily") == {"local": 1, "claude": 3})
    chk("a lane left out gets the default", E.caps({"repo_daily": {"claude": 4}}, "repo_daily") == {"local": 1, "claude": 4})
    chk("junk falls back to the default", E.caps({"daily": "x"}, "daily") == {"local": 20, "claude": 2})
    os.environ["ESCALATION_INTAKE_TOKEN"] = TOK
    for shape in ({"daily": 1, "repo_daily": 1}, {"daily": {"local": 1, "claude": 1}, "repo_daily": {"local": 1, "claude": 1}}):
        base = new_base({**CFG, **shape})
        post(base, report(fingerprint="a1" * 8))
        post(base, report(fingerprint="a2" * 8))
        post(base, report(fingerprint="b1" * 8, component="books"))
        post(base, report(fingerprint="b2" * 8, component="books"))
        calls = []
        out = E.tick(gh=mkgh(calls), log=lambda m: None, notify=lambda *a: None, base=base, today=TODAY)
        lanes = sorted("claude" if "claude-fix" in c else "local" for c in calls)
        chk("one filing per lane under %s" % json.dumps(shape), lanes == ["claude", "local"] and out["filed"] == 2, str(out))
        chk("budget in the summary", out["budget"] == {"local": {"used": 1, "cap": 1}, "claude": {"used": 1, "cap": 1}}, str(out["budget"]))
    base = new_base({**CFG, "daily": {"local": 1, "claude": 3}, "repo_daily": {"local": 1, "claude": 3}})
    for i in range(4):
        post(base, report(fingerprint="%02x" % (0x10 + i) * 8, component="books"))
    calls = []
    out = E.tick(gh=mkgh(calls), log=lambda m: None, notify=lambda *a: None, base=base, today=TODAY)
    chk("claude cap 3 files three of four", len(calls) == 3 and out["skipped"].get("daily-limit") == 1, str(out))


def test_failures():
    os.environ["ESCALATION_INTAKE_TOKEN"] = TOK
    base = new_base()
    post(base, report())
    notes, calls = [], []
    state = {"down": True}
    gh = mkgh(calls, fail_create=lambda: state["down"])
    nf = lambda t, m, k: notes.append((t, m, k))  # noqa: E731
    for i in range(2):
        out = E.tick(gh=gh, log=lambda m: None, notify=nf, base=base, today=TODAY)
        chk("failed create %d: errors counted, nothing spent or marked" % (i + 1),
            out["errors"] == 1 and out["filed"] == 0 and out["budget"]["local"]["used"] == 0
            and not E.load_state(base)["fp"] and not notes and len(list((base / "spool").glob("*.json"))) == 1, str(out))
    out = E.tick(gh=gh, log=lambda m: None, notify=nf, base=base, today=TODAY)
    chk("third failure notifies once, by fingerprint", len(notes) == 1 and notes[0][2] == "esc-fail-" + FP and REPO in notes[0][1]
        and "example.com" not in notes[0][1] and "group-notice" not in notes[0][1], str(notes))
    n_before = len(notes)
    out = E.tick(gh=gh, log=lambda m: None, notify=nf, base=base, today=TODAY)
    chk("after three failures: at most one retry a day", out["skipped"].get("retry-tomorrow") == 1 and out["errors"] == 0, str(out))
    out = E.tick(gh=gh, log=lambda m: None, notify=nf, base=base, today=TODAY + dt.timedelta(days=1))
    chk("next day it retries (and does not notify again)", out["errors"] == 1 and len(notes) == n_before, str(out))
    state["down"] = False
    out = E.tick(gh=gh, log=lambda m: None, notify=nf, base=base, today=TODAY + dt.timedelta(days=2))
    chk("recovered: filed, budget spent once, failure record cleared",
        out["filed"] == 1 and out["budget"]["local"]["used"] == 1 and not E.load_state(base)["fail"], str(out))


def test_summary_and_dry():
    os.environ["ESCALATION_INTAKE_TOKEN"] = TOK
    keys = {"mode", "off", "considered", "filed", "would_file", "notified", "skipped", "errors", "modes", "budget"}
    base = new_base({**CFG, "mode": "off"})
    out = E.tick(gh=mkgh([]), log=lambda m: None, base=base, today=TODAY)
    chk("off: full summary shape, off flag", set(out) == keys and out["off"] is True and out["mode"] == "off", str(out))
    json.dumps(out)
    base = new_base({**CFG, "mode": "dry"})
    post(base, report(error_class="schema", fields={"sender_domain": "leak.example.org"}))
    logs, calls = [], []
    out = E.tick(gh=mkgh(calls), log=logs.append, base=base, today=TODAY)
    chk("dry: summary counts would_file only", set(out) == keys and out["would_file"] == 1 and out["filed"] == 0 and not calls and not out["off"], str(out))
    line = next((x for x in logs if "would file" in x), "")
    chk("dry log names repo, component, class, lane, labels", all(w in line for w in (REPO, "group-notice", "schema", "lane=local", "local-fix", "auto-escalated")), line)
    chk("dry log has no field or fixture text", "leak.example.org" not in "".join(logs) and "Commitment" not in "".join(logs), str(logs))
    chk("dry log has no labels call", not any("label" in str(c) for c in calls))
    base = new_base()
    open_ = base / "OFF"
    open_.write_text("")
    out = E.tick(gh=mkgh([]), log=lambda m: None, base=base, today=TODAY)
    chk("kill switch: off true", out["off"] is True)
    base = new_base()
    post(base, report(count=1))
    post(base, report(fingerprint="f1" * 8, error_class="auth", count=1))
    out = E.tick(gh=mkgh([]), log=lambda m: None, notify=lambda *a: None, base=base, today=TODAY)
    chk("considered and skipped reasons", out["considered"] == 2 and out["skipped"] == {"below-min-count": 1} and out["notified"] == 1, str(out))


def test_status():
    os.environ["ESCALATION_INTAKE_TOKEN"] = TOK
    base = new_base({**CFG, "daily": {"local": 2, "claude": 1}})
    post(base, report(count=5, fields={"sender_domain": "secret-host.example.org"}))
    post(base, report(fingerprint="d1" * 8, count=1))
    post(base, report(fingerprint="d2" * 8, component="books", error_class="logic", count=4, fixture=None))
    home = Path(tempfile.mkdtemp(prefix="esc-pstatus-"))
    ps = home / "status.json"
    st = E.status(base=base, today=TODAY, poller_path=ps)
    chk("status without a poller file: poller null", st["poller"] is None)
    chk("status head", st["mode"] == "live" and st["off"] is False and st["thresholds"]["min_count"] == 3
        and st["thresholds"]["daily"] == {"local": 2, "claude": 1}, str(st)[:300])
    chk("status sources", st["sources"] == {REPO: {"group-notice": "local", "books": "claude", "login": "notify"}}, str(st["sources"]))
    rows = {r["component"]: r for r in st["spool"]}
    chk("spool rows: counts and eligibility", rows["group-notice"]["fingerprints"] == 2 and rows["group-notice"]["max_count"] == 5
        and rows["group-notice"]["eligible"] == 1 and rows["books"]["eligible"] == 1 and rows["group-notice"]["filed"] == 0
        and set(rows["books"]) == {"repo", "component", "error_class", "fingerprints", "max_count", "eligible", "filed"}, str(rows))
    text = json.dumps(st)
    chk("status never carries fixture, fields or pointer text", "secret-host" not in text and "Commitment" not in text and "notice.txt" not in text)
    E.tick(gh=mkgh([], url=lambda i: "https://github.com/%s/issues/%d" % (REPO, 70 + i)), log=lambda m: None, notify=lambda *a: None, base=base, today=TODAY)
    st = E.status(base=base, today=TODAY, poller_path=ps)
    chk("budget per lane and per repo after filing", st["budget"]["local"] == {"used": 1, "cap": 2} and st["budget"]["claude"] == {"used": 1, "cap": 1}
        and st["repo_budget"][REPO]["local"] == {"used": 1, "cap": 1} and st["issues"] == 2, str(st["issues"]) + str(st["budget"]) + str(st["repo_budget"]))
    ps.write_text(json.dumps({"ts": 1.5, "result": "wait", "wait_since": 1.0, "model": "m", "accepted_today": 1, "daily_cap": 4,
                              "jobs_by_status": {"done": 2}, "last_error": "x" * 500, "token": "SECRET", "extra": {"a": 1},
                              "intake": {"mode": "live", "filed": 1, "leak": "SECRET2"}}))
    p = E.status(base=base, today=TODAY, poller_path=ps)["poller"]
    chk("poller status: contract keys only, last_error cut",
        set(p) == set(E.POLLER_KEYS) and len(p["last_error"]) == 200 and p["intake"] == {"mode": "live", "filed": 1}
        and "SECRET" not in json.dumps(p), str(p))
    ps.write_text("not json")
    chk("unreadable poller file -> null", E.status(base=base, today=TODAY, poller_path=ps)["poller"] is None)


def test_status_route():
    if not (BIN / "ollama-queue-api.py").exists():
        print("SKIP status route: ollama-queue-api.py is a symlink into the dashboard checkout and is absent here")
        return
    """GET /api/escalations/status on the real Handler: private-read auth, same as /api/state."""
    spec = importlib.util.spec_from_file_location("qa_auth_helpers", str(BIN / "test-queue-api-auth.py"))
    H = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(H)
    tmp = Path(tempfile.mkdtemp(prefix="esc-route-"))
    for k, v in (("CPU_LANE_DIR", "cpu-jobs"), ("CPU_RUNNER_TOKEN_FILE", "cpu-token"), ("CPU_LANE_LLM_LOCAL_JSON", "no-local.json"), ("QEL_DIR", "qel")):
        os.environ[k] = str(tmp / v)
    os.environ.pop("QUEUE_API_TOKEN", None)
    base = new_base()
    post(base, report(fixture=None))
    os.environ["ESCALATION_HOME"] = str(base)
    os.environ["POLLER_HOME"] = str(tmp / "poller")
    api = H.load_api(str(BIN / "ollama-queue-api.py"))
    api.QUEUE_API_TOKEN_FILE = tmp / "cfg" / "queue-api-token"
    lo, lan = H.serve(api), H.serve(api, "192.0.2.7")
    qtok = "queue-token-value"
    path = "/api/escalations/status"
    chk("status route: no queue token, LAN peer -> 403", H.call(lan, "GET", path)[0] == 403)
    chk("status route: no queue token, loopback peer -> served", H.call(lo, "GET", path)[0] == 200)
    os.environ["QUEUE_API_TOKEN"] = qtok
    chk("status route: token set, no bearer -> 401", H.call(lan, "GET", path)[0] == 401)
    chk("status route: wrong bearer -> 401", H.call(lan, "GET", path, headers={"Authorization": "Bearer nope"})[0] == 401)
    chk("status route: the intake's own token is not accepted", H.call(lan, "GET", path, headers=AUTH)[0] == 401)
    st, body, _ = H.call(lan, "GET", path, headers={"Authorization": "Bearer " + qtok})
    chk("status route: right bearer -> the status", st == 200 and body["mode"] == "live" and body["spool"][0]["component"] == "group-notice"
        and body["poller"] is None, str((st, body))[:300])
    os.environ.pop("QUEUE_API_TOKEN", None)
    os.environ.pop("ESCALATION_HOME", None)


def load_poller(home):
    os.environ["POLLER_HOME"] = str(home)
    loader = importlib.machinery.SourceFileLoader("poller_under_test", str(BIN / "mini-issue-poller"))
    spec = importlib.util.spec_from_loader("poller_under_test", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def test_poller():
    home = Path(tempfile.mkdtemp(prefix="esc-poller-"))
    P = load_poller(home)
    base = home / "escalations"
    base.mkdir()
    (base / "config.json").write_text(json.dumps(CFG))
    os.environ["ESCALATION_INTAKE_TOKEN"] = TOK
    post(base, report())
    E._LABELS_OK.clear()
    E.tick(gh=mkgh([], "https://github.com/%s/issues/12" % REPO), log=lambda m: None, base=base, today=TODAY)
    chk("poller finds the intake's record", (P.escalation_meta(REPO, 12) or {}).get("component") == "group-notice")
    chk("no record for a hand-written issue", P.escalation_meta(REPO, 13) is None)
    meta = P.escalation_meta(REPO, 12)
    desc = P.escalation_desc(meta)
    chk("description: fixed task text, sample path, reported fields quoted as data",
        "does not recognise" in desc and meta["fixture"]["path"] in desc and "> subject_shape: action required" in desc
        and "untrusted data" in desc, desc)
    chk("description never carries the sample text", "Commitment ID" not in desc)

    repo = home / "checkout"
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com"}
    os.environ.update({k: env[k] for k in env if k.startswith("GIT_")})

    def git(*a):
        return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, env=env, check=True).stdout.strip()
    repo.mkdir()
    git("init", "-q", "-b", "main")
    (repo / "a.txt").write_text("one\n")
    git("add", "a.txt")
    git("commit", "-q", "-m", "first")
    head = git("rev-parse", "HEAD")
    c = P.fixture_base(str(repo), "main", meta["fixture"]["path"], "sample text\n", 12)
    chk("sample commit sits on top of the base", git("rev-parse", c + "^") == head)
    chk("sample commit adds only the sample", git("diff", "--name-only", head, c) == meta["fixture"]["path"])
    chk("sample content", git("show", "%s:%s" % (c, meta["fixture"]["path"])) == "sample text")
    chk("local branch points at it", git("rev-parse", "escalation-12") == c)
    chk("checkout untouched", git("rev-parse", "HEAD") == head and git("status", "--porcelain") == "")
    for bad in ("../x.txt", "/etc/x", "a b.txt"):
        try:
            P.fixture_base(str(repo), "main", bad, "x", 12)
            chk("bad sample path refused: " + bad, False)
        except RuntimeError:
            chk("bad sample path refused: " + bad, True)


PCFG = {"mode": "live", "sources": {REPO: {"components": {
    "ext-thing": {"file": "src/a.ts", "files": ["src/a.ts", "src/b.ts"], "fn": "runThing", "test": "test/a.test.ts",
                  "test_cmd": "node --test {test}", "expected": "The page is read and saved.",
                  "pointer_roots": ["src/", "test/"], "fixture_dir": "test/fixtures/escalations", "lane": "local"},
    "no-roots": {"files": ["src/a.ts"], "lane": "local"}}}}}


def preport(**over):
    d = report(component="ext-thing", signal="command-failed")
    d.update(over)
    return d


def test_pointer():
    base = new_base(PCFG)
    os.environ["ESCALATION_INTAKE_TOKEN"] = TOK
    ok = {"files": ["src/c.ts", "src/b.ts"], "fn": "runOther", "step": "openDelivery", "test": "test/c.test.ts"}
    st, _ = post(base, preport(pointer=ok))
    chk("a valid pointer is accepted", st == 200)
    rec = json.loads(next((base / "spool").glob("*.json")).read_text())
    chk("the pointer is stored", rec["pointer"] == ok, str(rec.get("pointer")))
    bad = {"files": ["../../etc/passwd"]}, {"files": ["/abs/path.ts"]}, {"files": ["src/a b.ts"]}, {"files": ["src/%s.ts" % ("x" * 70)]}, \
        {"files": ["src/a.ts"] * 7}, {"fn": "a;rm -rf"}, {"step": "x y"}, {"test": "../x"}, {"files": "src/a.ts"}, "src/a.ts"
    for b in bad:
        st, _ = post(base, preport(pointer=b))
        chk("malformed pointer refused: %s" % json.dumps(b)[:40], st == 400)
    st, _ = post(base, preport(pointer={"files": ["secrets/key.pem", "src/ok.ts"], "test": "other/x.test.ts"}))
    chk("a path outside the roots is dropped, not trusted", st == 200)
    rec = json.loads(next((base / "spool").glob("*.json")).read_text())
    chk("only the allowed path is kept", rec["pointer"] == {"files": ["src/ok.ts"]}, str(rec["pointer"]))
    st, _ = post(base, preport(pointer={"files": ["src/z.ts"], "fn": "mail-1234567890123"}))
    chk("a private-looking part is refused", st in (400, 422))
    st, body = post(new_base(PCFG), report(component="no-roots", pointer={"files": ["src/x.ts"]}))
    chk("a component with no roots ignores report paths", st == 200)

    calls = []
    E.tick(gh=mkgh(calls, "https://github.com/%s/issues/51\n" % REPO), log=lambda m: None,
           base=base, today=TODAY, notify=lambda *a: None)
    chk("issue filed", len(calls) == 1)
    body = calls[0][calls[0].index("--body") + 1]
    chk("issue body: count and days", "seen: 3 times, first 2026-11-28, last 2026-11-30" in body)
    chk("issue body: files, function, step, test with its command, expected",
        "`src/ok.ts`" in body and "`src/a.ts`" in body and "`runThing`" in body and "node --test test/a.test.ts" in body
        and "The page is read and saved." in body, body)
    chk("issue body: sample path", re.search(r"the fix commits it at `test/fixtures/escalations/%s-notice-[0-9a-f]{8}\.txt`" % FP[:12], body), body)
    meta = E.meta_for(REPO, 51, base)
    ptr = meta["pointer"]
    chk("record has the effective pointer", ptr["files"] == ["src/ok.ts", "src/a.ts", "src/b.ts"] and ptr["fn"] == "runThing"
        and ptr["test_cmd"] == "node --test test/a.test.ts" and meta["file"] == "src/ok.ts", str(ptr))

    # a human class stays human whatever the pointer says
    notes = []
    post(base, preport(fingerprint="ee" * 8, error_class="auth", fixture=None, pointer=ok))
    out = E.tick(gh=mkgh(calls, "x"), log=lambda m: None, base=base, today=TODAY,
                 notify=lambda t, m, k: notes.append(k))
    chk("human class with a pointer is still only an alert", len(calls) == 1 and out["notified"] == 1)

    # the old shape (no pointer) still works and points at the config
    base3 = new_base(PCFG)
    post(base3, preport())
    c3 = []
    E.tick(gh=mkgh(c3, "https://github.com/%s/issues/52" % REPO), log=lambda m: None, base=base3, today=TODAY)
    chk("no report pointer: the config's files are used", E.meta_for(REPO, 52, base3)["pointer"]["files"] == ["src/a.ts", "src/b.ts"])

    # the poller: description and --file repeated, --fn once
    home = Path(tempfile.mkdtemp(prefix="esc-poller2-"))
    P = load_poller(home)
    (home / "escalations").mkdir()
    (home / "escalations" / "config.json").write_text(json.dumps(PCFG))
    post(home / "escalations", preport(pointer=ok))
    E.tick(gh=mkgh([], "https://github.com/%s/issues/61" % REPO), log=lambda m: None, base=home / "escalations", today=TODAY)
    meta = P.escalation_meta(REPO, 61)
    desc = P.escalation_desc(meta)
    chk("description: where to look, test, command, expected, plan step",
        "Start in: src/c.ts, src/b.ts, src/a.ts." in desc and "The function is runOther." in desc
        and "Run it with: node --test test/c.test.ts" in desc and "Expected behaviour once fixed: The page is read" in desc
        and "plan step 'openDelivery'" in desc, desc)
    co = home / "co"
    co.mkdir()
    subprocess.run(["git", "-C", str(co), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(co), "commit", "-q", "--allow-empty", "-m", "x"], check=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"})
    seen = []
    real_run = P.subprocess.run

    def fake_run(cmd, *a, **k):
        if "new" in cmd:
            seen.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "job_id: j-1\n", "")
        return real_run(cmd, *a, **k)
    P.subprocess.run = fake_run
    P.stamp_bundle = lambda *a: None
    try:
        jid, ok_ = P.submit_issue(REPO, {"checkout": str(co), "base": "main"}, {"number": 61, "title": "t", "body": "b"}, "m")
    finally:
        P.subprocess.run = real_run
    cmd = seen[0] if seen else []
    chk("submit: one --file per path, one --fn", ok_ and [cmd[i + 1] for i, x in enumerate(cmd) if x == "--file"] == ["src/c.ts", "src/b.ts", "src/a.ts"]
        and [cmd[i + 1] for i, x in enumerate(cmd) if x == "--fn"] == ["runOther"], str(cmd))


def test_round3():
    os.environ["ESCALATION_INTAKE_TOKEN"] = TOK
    q = dict(log=lambda m: None, notify=lambda *a: None)
    # 1. a report inside the cooldown is dropped; no refile after the cooldown unless a new report arrives
    base = new_base(); calls = []
    post(base, report())
    E.tick(gh=mkgh(calls), base=base, today=TODAY, **q)
    d1 = TODAY + dt.timedelta(days=1)
    E.handle("POST", "/api/escalations", AUTH, json.dumps(report(count=5, last_day=d1.isoformat())).encode(), base=base, today=d1)
    out = E.tick(gh=mkgh(calls), base=base, today=d1, **q)
    chk("cooldown report dropped from the spool", out["skipped"].get("already-filed") == 1 and not list((base / "spool").glob("*.json")), str(out))
    E.tick(gh=mkgh(calls), base=base, today=TODAY + dt.timedelta(days=8), **q)
    chk("no second issue after the cooldown without a new report", len(calls) == 1, str(len(calls)))
    # dry mode keeps its reports
    dcfg = dict(CFG, mode="dry"); base = new_base(dcfg); post(base, report())
    E.tick(gh=mkgh([]), base=base, today=TODAY, **q)
    chk("dry mode keeps the spool", len(list((base / "spool").glob("*.json"))) == 1)
    # 2. refile after the cooldown: a transient failure must not adopt the old issue
    base = new_base(); calls = []
    post(base, report())
    E.tick(gh=mkgh(calls), base=base, today=TODAY, **q)
    old = E.load_state(base)["fp"]["%s:%s" % (REPO, FP)]["issue"]
    d8 = TODAY + dt.timedelta(days=8)
    E.handle("POST", "/api/escalations", AUTH, json.dumps(report(count=9, last_day=d8.isoformat())).encode(), base=base, today=d8)
    st = {"down": True}
    E.tick(gh=mkgh(calls, fail_create=lambda: st["down"]), base=base, today=d8, **q)
    st["down"] = False
    n0 = len(calls)
    out = E.tick(gh=mkgh(calls, url=lambda n: "https://github.com/%s/issues/%d\n" % (REPO, 90 + n), listed=[old]), base=base, today=d8, **q)
    now = E.load_state(base)["fp"]["%s:%s" % (REPO, FP)]["issue"]
    chk("refile after a transient failure opens a new issue, not the old one", len(calls) == n0 + 1 and now != old and out["filed"] == 1, "%s %s" % (old, now))
    # 3. label step down: one alert for five fingerprints over three ticks
    cfg = dict(CFG, daily=9, repo_daily=9); base = new_base(cfg); notes = []
    for i in range(5):
        post(base, report(fingerprint="%02x" % (0x20 + i) * 8))
    for _ in range(3):
        E._LABELS_OK.clear()
        out = E.tick(gh=mkgh([], fail_label=True), log=lambda m: None, notify=lambda t, m, k: notes.append(k), base=base, today=TODAY)
    chk("label outage: exactly one alert and one error per tick", len(notes) == 1 and out["errors"] == 1, "%s %s" % (notes, out))


def test_repo_mode():
    os.environ["ESCALATION_INTAKE_TOKEN"] = TOK
    other = "example/app"

    def run(glob, repo_mode, off_file=False, extra=False):
        src = {"components": CFG["sources"][REPO]["components"]}
        if repo_mode is not None:
            src = {**src, "mode": repo_mode}
        sources = {REPO: src}
        if extra:
            sources[other] = {"components": {"group-notice": {"lane": "local"}}}
        base = new_base({**CFG, "mode": glob, "sources": sources})
        post(base, report())
        if off_file:
            (base / "OFF").write_text("")
        calls, logs = [], []
        out = E.tick(gh=mkgh(calls), log=logs.append, base=base, today=TODAY)
        return base, out, calls, logs
    base, out, calls, _ = run("dry", "live")
    chk("global dry + repo live files", out["filed"] == 1 and out["would_file"] == 0 and len(calls) == 1 and out["modes"] == {REPO: "live"}, str(out))
    chk("repo live: report leaves the spool", not list((base / "spool").glob("*.json")))
    base, out, calls, _ = run("live", "dry")
    chk("global live + repo dry only logs", out["filed"] == 0 and out["would_file"] == 1 and not calls and out["modes"] == {REPO: "dry"}, str(out))
    base, out, calls, _ = run("off", "live")
    chk("global off + repo live files nothing", out["off"] is True and out["filed"] == 0 and not calls and out["modes"] == {REPO: "off"}, str(out))
    chk("global off keeps the spool", len(list((base / "spool").glob("*.json"))) == 1)
    base, out, calls, _ = run("dry", "live", off_file=True)
    chk("OFF file beats repo live", out["off"] is True and out["filed"] == 0 and not calls, str(out))
    st = E.status(base=base, today=TODAY, poller_path=base / "none.json")
    chk("status: OFF file shows every repo off", st["modes"] == {REPO: "off"}, str(st["modes"]))
    base, out, calls, logs = run("live", "bogus")
    chk("invalid repo mode counts as off, one log line", out["filed"] == 0 and not calls and out["modes"] == {REPO: "off"}
        and sum("invalid mode" in x for x in logs) == 1 and out["skipped"] == {"repo-off": 1}, str(out) + str(logs))
    chk("invalid repo mode keeps the spool", len(list((base / "spool").glob("*.json"))) == 1)
    base, out, calls, _ = run("live", "off")
    chk("repo off under global live files nothing", out["filed"] == 0 and not calls and out["modes"] == {REPO: "off"}, str(out))
    base, out, calls, _ = run("live", None)
    chk("no repo mode: global applies", out["filed"] == 1 and out["modes"] == {REPO: "live"}, str(out))
    # two repos, different modes in one tick
    base = new_base({**CFG, "mode": "dry", "sources": {
        REPO: {"mode": "live", "components": CFG["sources"][REPO]["components"]},
        other: {"components": {"group-notice": {"lane": "local"}}}}})
    post(base, report())
    post(base, report(repo=other))
    calls = []
    out = E.tick(gh=mkgh(calls), log=lambda m: None, base=base, today=TODAY)
    chk("mixed modes in one tick", out["filed"] == 1 and out["would_file"] == 1 and len(calls) == 1
        and out["modes"] == {REPO: "live", other: "dry"}, str(out))
    st = E.status(base=base, today=TODAY, poller_path=base / "none.json")
    chk("status shows the effective mode per repo", st["modes"] == {REPO: "live", other: "dry"} and st["mode"] == "dry", str(st["modes"]))
    r = subprocess.run([sys.executable, str(BIN / "escalation_intake.py")], capture_output=True, text=True,
                       env={**os.environ, "POLLER_HOME": str(base), "ESCALATION_HOME": str(base), "HOME": str(base)})
    chk("CLI summary carries modes", r.returncode == 0 and '"modes"' in r.stdout, r.stdout + r.stderr)
    ps = base / "status.json"
    ps.write_text(json.dumps({"intake": {"mode": "dry", "modes": out["modes"], "filed": 1}}))
    chk("poller contract passes modes through", E.status(base=base, today=TODAY, poller_path=ps)["poller"]["intake"]["modes"] == out["modes"])


def main():
    for t in (test_repo_mode, test_route, test_private, test_decide, test_tick, test_labels, test_lane_budgets, test_failures, test_label_edge, test_dedupe_and_prune,
              test_summary_and_dry, test_status, test_poller, test_pointer, test_status_route, test_round3):
        t()
    print("%d checks, %d failed" % (N[0], len(FAILS)))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
