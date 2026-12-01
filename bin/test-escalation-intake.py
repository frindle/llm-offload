#!/usr/bin/env python3
"""Tests for self-escalation (2026-11-30): escalation_intake.py (POST /api/escalations rules, storage, the decision loop)
and the issue poller's handling of an issue the intake filed (description, sample commit, per-class model, cap)."""
import datetime as dt
import importlib.machinery
import importlib.util
import json
import os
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


def new_base(cfg=CFG):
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
    chk("below min count -> wait", E.decide(report(count=2), cfg, st, TODAY)[0] == "wait")
    for cls in E.HUMAN_CLASSES:
        chk("human class %s -> notify, even at count 1" % cls, E.decide(report(error_class=cls, count=1), cfg, st, TODAY)[0] == "notify")
    chk("notify-lane component -> notify", E.decide(report(component="login"), cfg, st, TODAY)[0] == "notify")
    key = "%s:%s" % (REPO, FP)
    st["fp"][key] = {"status": "filed", "issue": 7, "day": "2026-11-29"}
    chk("same fingerprint already filed -> skip", E.decide(r, cfg, st, TODAY) == ("skip", "already-filed"))
    st["fp"][key]["day"] = "2026-11-20"
    chk("back after the cooldown -> file once more", E.decide(r, cfg, st, TODAY)[0] == "file")
    st["fp"][key]["refiled"] = True
    chk("back again after a refile -> a person", E.decide(r, cfg, st, TODAY) == ("notify", "recurred-after-fix"))
    st = {"fp": {}, "filed": {TODAY.isoformat(): {"_all": 2}}, "issues": {}}
    chk("daily limit -> wait", E.decide(r, cfg, st, TODAY) == ("wait", "daily-limit"))
    st = {"fp": {}, "filed": {TODAY.isoformat(): {"_all": 1, REPO: 1}}, "issues": {}}
    chk("per-repo daily limit -> wait", E.decide(r, cfg, st, TODAY) == ("wait", "repo-daily-limit"))
    st = {"fp": {"%s:%s" % (REPO, FP): {"status": "notified", "day": "2026-11-29"}}, "filed": {}, "issues": {}}
    chk("human class already alerted -> skip", E.decide(report(error_class="auth"), cfg, st, TODAY) == ("skip", "already-notified"))


def test_tick():
    os.environ["ESCALATION_INTAKE_TOKEN"] = TOK
    calls, notes, logs = [], [], []

    def gh(*a):
        calls.append(a)
        return "https://github.com/%s/issues/41\n" % REPO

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
        and meta["fixture"]["path"] == "lib/fixtures/escalations/%s-notice.txt" % FP[:12], str(meta))
    chk("sample stored 0600", stat.S_IMODE(Path(meta["fixture"]["store"]).stat().st_mode) == 0o600)
    chk("report removed once handled", not list((base / "spool").glob("*.json")))
    post(base, report(count=9))
    out = E.tick(gh=gh, log=logs.append, notify=notify, base=base, today=TODAY)
    chk("same fingerprint again: no second issue", len(calls) == 1 and out["filed"] == 0)
    post(base, report(fingerprint="cd" * 8, component="books"))
    E.tick(gh=gh, log=logs.append, notify=notify, base=base, today=TODAY)
    chk("per-repo daily limit holds the next one back", len(calls) == 1)
    E.tick(gh=gh, log=logs.append, notify=notify, base=base, today=TODAY + dt.timedelta(days=1))
    chk("next day it is filed on the claude lane", len(calls) == 2 and "claude-fix" in calls[1] and "local-fix" not in calls[1])

    post(base, report(fingerprint="ee" * 8, error_class="captcha", count=1, fixture=None))
    out = E.tick(gh=gh, log=logs.append, notify=notify, base=base, today=TODAY)
    chk("human class: an alert and never an issue", len(notes) == 1 and len(calls) == 2 and out["notified"] == 1, str(notes))
    chk("alert text has no field values", "example.com" not in notes[0][1] and notes[0][2] == "esc-" + "ee" * 8)

    def broken(*a):
        raise RuntimeError("gh down")
    base2 = new_base()
    post(base2, report())
    out = E.tick(gh=broken, log=logs.append, notify=notify, base=base2, today=TODAY)
    chk("gh failure: nothing recorded, report kept for the next pass",
        out["filed"] == 0 and len(list((base2 / "spool").glob("*.json"))) == 1 and not E.load_state(base2)["issues"])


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
    E.tick(gh=lambda *a: "https://github.com/%s/issues/12" % REPO, log=lambda m: None, base=base, today=TODAY)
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
    E.tick(gh=lambda *a: calls.append(a) or "https://github.com/%s/issues/51\n" % REPO, log=lambda m: None,
           base=base, today=TODAY, notify=lambda *a: None)
    chk("issue filed", len(calls) == 1)
    body = calls[0][calls[0].index("--body") + 1]
    chk("issue body: count and days", "seen: 3 times, first 2026-11-28, last 2026-11-30" in body)
    chk("issue body: files, function, step, test with its command, expected",
        "`src/ok.ts`" in body and "`src/a.ts`" in body and "`runThing`" in body and "node --test test/a.test.ts" in body
        and "The page is read and saved." in body, body)
    chk("issue body: sample path", "committed at `test/fixtures/escalations/%s-notice.txt`" % FP[:12] in body, body)
    meta = E.meta_for(REPO, 51, base)
    ptr = meta["pointer"]
    chk("record has the effective pointer", ptr["files"] == ["src/ok.ts", "src/a.ts", "src/b.ts"] and ptr["fn"] == "runThing"
        and ptr["test_cmd"] == "node --test test/a.test.ts" and meta["file"] == "src/ok.ts", str(ptr))

    # a human class stays human whatever the pointer says
    notes = []
    post(base, preport(fingerprint="ee" * 8, error_class="auth", fixture=None, pointer=ok))
    out = E.tick(gh=lambda *a: calls.append(a) or "x", log=lambda m: None, base=base, today=TODAY,
                 notify=lambda t, m, k: notes.append(k))
    chk("human class with a pointer is still only an alert", len(calls) == 1 and out["notified"] == 1)

    # the old shape (no pointer) still works and points at the config
    base3 = new_base(PCFG)
    post(base3, preport())
    c3 = []
    E.tick(gh=lambda *a: c3.append(a) or "https://github.com/%s/issues/52" % REPO, log=lambda m: None, base=base3, today=TODAY)
    chk("no report pointer: the config's files are used", E.meta_for(REPO, 52, base3)["pointer"]["files"] == ["src/a.ts", "src/b.ts"])

    # the poller: description and --file repeated, --fn once
    home = Path(tempfile.mkdtemp(prefix="esc-poller2-"))
    P = load_poller(home)
    (home / "escalations").mkdir()
    (home / "escalations" / "config.json").write_text(json.dumps(PCFG))
    post(home / "escalations", preport(pointer=ok))
    E.tick(gh=lambda *a: "https://github.com/%s/issues/61" % REPO, log=lambda m: None, base=home / "escalations", today=TODAY)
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


def main():
    for t in (test_route, test_private, test_decide, test_tick, test_poller, test_pointer):
        t()
    print("%d checks, %d failed" % (N[0], len(FAILS)))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
