#!/usr/bin/env python3
"""Synthetic: the Settings page (src/settings_page.py) and its routes in ollama-queue-api.py. Fake values only; the
secret sentinel must appear nowhere in any response, the page, the audit file or a backup's name.
Run (sandbox): OLLAMA_PIPELINE_BIN=<bin> PYTHONPATH=<bin> python3 -m pytest tests/test-settings.py"""
import http.client, importlib.util, json, os, re, shutil, stat, sys, tempfile, threading
from importlib.machinery import SourceFileLoader
from pathlib import Path

SRC = Path(os.environ.get("DASHBOARD_SRC") or Path(__file__).resolve().parent.parent / "src")
sys.path.insert(0, str(SRC))
# queue_config lives in ~/bin; the API puts it on sys.path at import, so do the same here (whatever test runs first)
_BIN = os.environ.get("OLLAMA_PIPELINE_BIN") or os.path.expanduser("~/bin")
if _BIN not in sys.path:
    sys.path.append(_BIN)
import settings_page as sp  # noqa: E402
import providers  # noqa: E402

SENT = "sk-ant-SENTINEL0123456789"
SENT2 = "dk-SENTINEL-second-0123456789"
TOKEN = "fake-test-token"
BASE = (b"# queue settings\nQUEUE_IP=192.0.2.10\n\nTZ=Etc/UTC   # keep\nexport PAD = 'a b'\n"
        b"GITHUB_TOKEN=ghp_notours\nPROMPT_PAID_APPS=old-app\n#PROMPT_PAID_DAILY_USD=9\n")


def mk(data=BASE):
    d = Path(tempfile.mkdtemp(prefix="settings-t-"))
    (d / "settings").mkdir(mode=0o700)
    env, state = d / "settings" / "settings.env", d / "state"
    env.write_bytes(data)
    env.chmod(0o600)
    return env, state, d / "keyfile" / "anthropic-key"


def save(env, state, key, value=None, clear=False, kf=None, environ=None):
    return sp.save(env, state, key, value, clear=clear, key_file=kf, environ=environ if environ is not None else {})


# ---- pure: .env editing ----------------------------------------------------------------------------------------
def test_round_trip_keeps_every_other_line():
    env, state, kf = mk()
    st, r = save(env, state, "ANTHROPIC_API_KEY", SENT, kf=kf)
    assert st == 200 and r["ok"], r
    assert env.read_bytes() == BASE + b"ANTHROPIC_API_KEY=" + SENT.encode() + b"\n"
    st, r = save(env, state, "PROMPT_PAID_APPS", "app-a,app-b", kf=kf)
    assert env.read_bytes() == BASE.replace(b"PROMPT_PAID_APPS=old-app", b"PROMPT_PAID_APPS=app-a,app-b") \
        + b"ANTHROPIC_API_KEY=" + SENT.encode() + b"\n"
    st, r = save(env, state, "ANTHROPIC_API_KEY", clear=True, kf=kf)          # the line stays, empty: an explicit off
    assert env.read_bytes() == BASE.replace(b"PROMPT_PAID_APPS=old-app", b"PROMPT_PAID_APPS=app-a,app-b") \
        + b"ANTHROPIC_API_KEY=\n"


def test_no_trailing_newline_and_crlf_and_empty():
    assert sp.edit_env_bytes(b"A=1", "CLAUDE_API_MAX_RUNNING", "4") == b"A=1\nCLAUDE_API_MAX_RUNNING=4\n"
    assert sp.edit_env_bytes(b"", "CLAUDE_API_MAX_RUNNING", "4") == b"CLAUDE_API_MAX_RUNNING=4\n"
    assert sp.edit_env_bytes(b"A=1\r\nCLAUDE_API_MAX_RUNNING=2\r\nB=2\r\n", "CLAUDE_API_MAX_RUNNING", "4") == \
        b"A=1\r\nCLAUDE_API_MAX_RUNNING=4\nB=2\r\n"
    assert sp.edit_env_bytes(b"A=1\nCLAUDE_API_MAX_RUNNING=2", "CLAUDE_API_MAX_RUNNING", None) == b"A=1"
    assert sp.edit_env_bytes(b"A=1\n", "CLAUDE_API_MAX_RUNNING", None) == b"A=1\n"           # nothing to clear
    assert sp.edit_env_bytes(b"#CLAUDE_API_MAX_RUNNING=2\nCLAUDE_API_MAX_RUNNING_X=1\n", "CLAUDE_API_MAX_RUNNING", "3") == \
        b"#CLAUDE_API_MAX_RUNNING=2\nCLAUDE_API_MAX_RUNNING_X=1\nCLAUDE_API_MAX_RUNNING=3\n"


def test_duplicates_collapsed_last_one_replaced_in_place():
    data = b"X=1\nCLAUDE_API_MAX_RUNNING=1\nY=2\nCLAUDE_API_MAX_RUNNING=2\nZ=3\n"
    assert sp.edit_env_bytes(data, "CLAUDE_API_MAX_RUNNING", "9") == b"X=1\nY=2\nCLAUDE_API_MAX_RUNNING=9\nZ=3\n"
    assert sp.edit_env_bytes(data, "CLAUDE_API_MAX_RUNNING", None) == b"X=1\nY=2\nZ=3\n"


def test_atomic_replace_mode_and_no_temp_left():
    env, state, kf = mk()
    save(env, state, "ANTHROPIC_API_KEY", SENT, kf=kf)
    assert stat.S_IMODE(os.stat(env).st_mode) == 0o600
    save(env, state, "ANTHROPIC_API_KEY", clear=True, kf=kf)
    assert env.read_bytes() == BASE + b"ANTHROPIC_API_KEY=\n"
    assert [p.name for p in env.parent.iterdir()] == ["settings.env"]          # no temp file left behind
    # a failing rename leaves the old file and removes the temp file
    real = os.replace
    def boom(a, b): raise OSError(28, "no space")
    os.replace = boom
    try:
        st, r = save(env, state, "PROMPT_PAID_APPS", "app-z", kf=kf)
    finally:
        os.replace = real
    assert st == 500 and env.read_bytes() == BASE + b"ANTHROPIC_API_KEY=\n" and [p.name for p in env.parent.iterdir()] == ["settings.env"]
    assert SENT not in json.dumps(r)


def test_hand_replaced_file_is_seen_and_kept_by_the_next_save():
    import queue_config as qc
    env, state, kf = mk()
    save(env, state, "PROMPT_PAID_APPS", "app-one", kf=kf)
    ino = os.stat(env).st_ino
    new = env.parent / "edited.tmp"                  # what sed -i or an editor does: a new inode over the old name
    new.write_bytes(b"MY_OWN=1\nPROMPT_PAID_APPS=app-two\n")
    os.replace(new, env)
    assert os.stat(env).st_ino != ino
    old = os.environ.get("QUEUE_ENV_FILE")
    os.environ["QUEUE_ENV_FILE"] = str(env)
    try:
        assert qc.env_setting("PROMPT_PAID_APPS") == "app-two"
        assert save(env, state, "CLAUDE_API_MAX_RUNNING", "4", kf=kf)[0] == 200
        assert env.read_bytes() == b"MY_OWN=1\nPROMPT_PAID_APPS=app-two\nCLAUDE_API_MAX_RUNNING=4\n"
        assert qc.env_setting("CLAUDE_API_MAX_RUNNING") == "4" and qc.env_setting("PROMPT_PAID_APPS") == "app-two"
    finally:
        os.environ.pop("QUEUE_ENV_FILE") if old is None else os.environ.update(QUEUE_ENV_FILE=old)


def test_clear_empties_the_line_and_removes_the_key_file():
    env, state, kf = mk()
    save(env, state, "ANTHROPIC_API_KEY", SENT, kf=kf)
    assert kf.read_text() == SENT and stat.S_IMODE(kf.stat().st_mode) == 0o600 and stat.S_IMODE(kf.parent.stat().st_mode) == 0o700
    st, r = save(env, state, "ANTHROPIC_API_KEY", clear=True, kf=kf)
    assert st == 200 and r["action"] == "cleared" and not kf.exists()
    assert env.read_bytes().endswith(b"ANTHROPIC_API_KEY=\n") and SENT.encode() not in env.read_bytes()
    st, r = save(env, state, "ANTHROPIC_API_KEY", clear=True, kf=kf)           # already empty: still fine
    assert st == 200 and r["changed"] is False


def test_clear_beats_the_container_env_and_every_key_is_live():
    env, state, kf = mk(BASE + b"CLAUDE_API_MAX_RUNNING=5\n")
    environ = {"CLAUDE_API_MAX_RUNNING": "5", "ANTHROPIC_API_KEY": SENT}
    st, r = save(env, state, "CLAUDE_API_MAX_RUNNING", clear=True, kf=kf, environ=environ)
    assert r["effect"] == "now" and r["setting"]["cleared"] and not r["setting"]["set"]
    assert r["setting"]["state_text"] == "default (cleared here)" and b"CLAUDE_API_MAX_RUNNING=\n" in env.read_bytes()
    for k in sp.ORDER:
        assert sp.EFFECT[k] == ("now", ""), k
    st, r = save(env, state, "DARKBLOOM_BASE_URL", "http://192.0.2.1:8000", kf=kf)
    assert r["effect"] == "now"


def test_cleared_secret_reads_off_whatever_env_or_key_file_hold():
    env, state, kf = mk()
    kf.parent.mkdir(parents=True); kf.write_text(SENT)
    rows = lambda: {s["key"]: s for s in sp.read_state(env, environ={"ANTHROPIC_API_KEY": SENT}, key_file=kf)["settings"]}
    assert rows()["ANTHROPIC_API_KEY"]["source"] == "key file"                  # nothing in the file yet
    save(env, state, "ANTHROPIC_API_KEY", SENT, kf=kf, environ={"ANTHROPIC_API_KEY": SENT})
    assert rows()["ANTHROPIC_API_KEY"]["source"] == "settings"
    save(env, state, "ANTHROPIC_API_KEY", clear=True, kf=kf, environ={"ANTHROPIC_API_KEY": SENT})
    kf.parent.mkdir(parents=True, exist_ok=True); kf.write_text(SENT)        # an entrypoint that restored it
    r = rows()["ANTHROPIC_API_KEY"]
    assert not r["set"] and r["cleared"] and r["state_text"] == "off (cleared here)" and r["source"] == ""
    assert SENT not in json.dumps(sp.read_state(env, environ={"ANTHROPIC_API_KEY": SENT}, key_file=kf))


def test_backups_capped_at_five_and_0600_and_named_without_values():
    env, state, kf = mk()
    for i in range(8):
        assert save(env, state, "CLAUDE_API_MAX_RUNNING", str(i), kf=kf)[0] == 200
    names = sorted(p.name for p in (state / sp.BACKUP_DIR).iterdir())
    assert len(names) == 5, names
    for p in (state / sp.BACKUP_DIR).iterdir():
        assert stat.S_IMODE(p.stat().st_mode) == 0o600 and re.fullmatch(r"env-\d{8}T\d{12}Z\.bak", p.name)
    assert stat.S_IMODE((state / sp.BACKUP_DIR).stat().st_mode) == 0o700
    assert (state / sp.BACKUP_DIR / names[-1]).read_bytes().endswith(b"CLAUDE_API_MAX_RUNNING=6\n")   # the one before the last write
    save(env, state, "CLAUDE_API_MAX_RUNNING", "7", kf=kf)                  # an unchanged save makes no backup
    assert len(list((state / sp.BACKUP_DIR).iterdir())) == 5


def test_audit_lines_have_no_value():
    env, state, kf = mk()
    save(env, state, "ANTHROPIC_API_KEY", SENT, kf=kf)
    save(env, state, "DARKBLOOM_API_KEY", SENT2, kf=kf)
    save(env, state, "PROMPT_PAID_APPS", "app-zeta", kf=kf)
    save(env, state, "ANTHROPIC_API_KEY", clear=True, kf=kf)
    a = state / sp.AUDIT_FILE
    assert stat.S_IMODE(a.stat().st_mode) == 0o600
    lines = a.read_text().splitlines()
    assert [ln.split("\t")[1:] for ln in lines] == [["ANTHROPIC_API_KEY", "set"], ["DARKBLOOM_API_KEY", "set"],
                                                    ["PROMPT_PAID_APPS", "set"], ["ANTHROPIC_API_KEY", "cleared"]]
    assert all(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", ln.split("\t")[0]) for ln in lines)
    assert "SENTINEL" not in a.read_text() and "app-zeta" not in a.read_text()


# ---- validation ------------------------------------------------------------------------------------------------
def test_validation_rules():
    ok = {"ANTHROPIC_API_KEY": SENT, "DARKBLOOM_API_KEY": "A" * 20, "DARKBLOOM_BASE_URL": "https://db.example.org:8443/v1",
          "PROMPT_PAID_APPS": "app-1,app_2", "PROMPT_PAID_DAILY_USD": "0", "PROMPT_PAID_MONTHLY_USD": "1000",
          "CLAUDE_API_MAX_RUNNING": "20"}
    for k, v in ok.items():
        assert sp.validate(k, v) == (v, None), k
    bad = [("ANTHROPIC_API_KEY", "short"), ("ANTHROPIC_API_KEY", "A" * 401), ("ANTHROPIC_API_KEY", "A" * 20 + "\n"),
           ("ANTHROPIC_API_KEY", "A" * 20 + "\x00"), ("ANTHROPIC_API_KEY", "A" * 20 + '"'), ("ANTHROPIC_API_KEY", "A" * 20 + "'"),
           ("ANTHROPIC_API_KEY", "A" * 20 + "$X"), ("ANTHROPIC_API_KEY", "A" * 20 + " b"), ("ANTHROPIC_API_KEY", "A" * 19 + "."),
           ("ANTHROPIC_API_KEY", ""), ("ANTHROPIC_API_KEY", 123), ("ANTHROPIC_API_KEY", None),
           ("DARKBLOOM_BASE_URL", "ftp://h/"), ("DARKBLOOM_BASE_URL", "http://u:p@h/"), ("DARKBLOOM_BASE_URL", "http://"),
           ("DARKBLOOM_BASE_URL", "h:8000"), ("DARKBLOOM_BASE_URL", "http://h/#x"), ("DARKBLOOM_BASE_URL", "http://h:99999/"),
           ("PROMPT_PAID_APPS", ""), ("PROMPT_PAID_APPS", "a,,b"), ("PROMPT_PAID_APPS", "A"), ("PROMPT_PAID_APPS", "a b"),
           ("PROMPT_PAID_APPS", "a.b"), ("PROMPT_PAID_APPS", ",".join("a%d" % i for i in range(51))),
           ("PROMPT_PAID_DAILY_USD", "-1"), ("PROMPT_PAID_DAILY_USD", "1000.01"), ("PROMPT_PAID_DAILY_USD", "nan"),
           ("PROMPT_PAID_DAILY_USD", "1e3"), ("PROMPT_PAID_DAILY_USD", "inf"), ("PROMPT_PAID_MONTHLY_USD", "1,5"),
           ("PROMPT_PAID_MONTHLY_USD", ""), ("CLAUDE_API_MAX_RUNNING", "21"), ("CLAUDE_API_MAX_RUNNING", "-1"),
           ("CLAUDE_API_MAX_RUNNING", "1.5"), ("CLAUDE_API_MAX_RUNNING", "x")]
    for k, v in bad:
        n, why = sp.validate(k, v)
        assert n is None and why and why.startswith(k + ": "), (k, v, why)
        if isinstance(v, str) and len(v) >= 6:
            assert v not in why
    assert sp.validate("CLAUDE_API_MAX_RUNNING", "07") == ("7", None) and sp.validate("CLAUDE_API_MAX_RUNNING", "007")[0] is None


def test_non_allowlisted_keys_refused_and_file_untouched():
    env, state, kf = mk()
    for k in ("GITHUB_TOKEN", "QUEUE_API_TOKEN", "TZ", "PATH", "anthropic_api_key", "", "ANTHROPIC_API_KEY ", "ANTHROPIC_API_KEY\n"):
        st, r = save(env, state, k, "A" * 30, kf=kf)
        assert st == 400 and not r["ok"], k
        st, r = save(env, state, k, clear=True, kf=kf)
        assert st == 400 and not r["ok"], k
    assert env.read_bytes() == BASE and not state.exists()


def test_parse_post():
    k = "CLAUDE_API_MAX_RUNNING"
    ok = lambda b: sp.parse_post(json.dumps(b).encode())
    assert ok({"key": k, "value": "3"}) == (k, "3", False, None)
    assert ok({"key": k, "clear": True}) == (k, None, True, None)
    for b in ({"key": k}, {"key": k, "value": "3", "clear": True}, {"key": k, "clear": False}, {"key": k, "clear": 1},
              {"key": "TZ", "value": "x"}, {"value": "3"}, {"key": k, "value": "3", "extra": 1}, [], "x", {"key": ["a"]}):
        assert ok(b)[3], b
    assert sp.parse_post(b"{nope")[3] and sp.parse_post(b"\xff\xfe")[3]
    assert "too large" in sp.parse_post(b"x" * (sp.MAX_BODY + 1))[3]
    assert sp.parse_post(b"")[3]                                    # {} has no key
    deep = b"[" * 1900 + b"]" * 1900                                 # under MAX_BODY, deeper than the parser's recursion limit
    assert len(deep) < sp.MAX_BODY
    r = sp.parse_post(deep)
    assert r[3] and "Traceback" not in r[3] and r[:3] == (None, None, None)     # 3.14 may parse it, 3.11 hits the limit
    deep_obj = b'{"key":' * 600 + b"1" + b"}" * 600
    assert sp.parse_post(deep_obj)[3]


def test_host_refusal():
    for ok_host in ("192.0.2.10", "192.0.2.10:7684", "[2001:db8::1]:7684", "[2001:db8::1]", "2001:db8::1", "localhost:7684",
                    "LOCALHOST", "127.0.0.1:1"):
        assert sp.host_refusal(ok_host, {}) is None, ok_host
    for bad in ("rebind.example", "rebind.example:7684", "", None, "queue.example.test", "192.0.2.10.rebind.example"):
        r = sp.host_refusal(bad, {})
        assert r and r[0] == 403 and "QUEUE_ALLOWED_HOSTS" in r[1], bad
    env = {"QUEUE_ALLOWED_HOSTS": "queue.example.test, Other.example.test"}
    assert sp.host_refusal("queue.example.test:7684", env) is None
    assert sp.host_refusal("other.example.test", env) is None
    assert sp.host_refusal("rebind.example", env)[0] == 403
    r = sp.refuse_reason("application/json", "http://rebind.example:1", "rebind.example:1", {})
    assert r and r[0] == 403                                      # same-origin by name is not enough


def test_clear_of_a_secret_scrubs_the_old_value_from_backups():
    env, state, kf = mk()
    save(env, state, "ANTHROPIC_API_KEY", SENT, kf=kf)
    save(env, state, "PROMPT_PAID_APPS", "app-a", kf=kf)            # a backup that holds the key
    save(env, state, "ANTHROPIC_API_KEY", clear=True, kf=kf)
    baks = sorted((state / sp.BACKUP_DIR).glob("env-*.bak"))
    assert baks
    for p in baks:
        data = p.read_bytes()
        assert SENT.encode() not in data and stat.S_IMODE(p.stat().st_mode) == 0o600
    assert any(b"GITHUB_TOKEN=ghp_notours" in p.read_bytes() for p in baks)      # the rest is kept
    assert not list((state / sp.BACKUP_DIR).glob("*.tmp"))


def test_refuse_reason():
    host = "192.0.2.10:7684"
    assert sp.refuse_reason("application/json", None, host) is None
    assert sp.refuse_reason("application/json; charset=utf-8", "http://192.0.2.10:7684", host) is None
    assert sp.refuse_reason("Application/JSON", "HTTP://192.0.2.10:7684", host) is None
    for ct in ("text/plain", "text/plain;charset=UTF-8", "application/x-www-form-urlencoded", "multipart/form-data", "", None,
               "application/jsonx"):
        assert sp.refuse_reason(ct, None, host)[0] == 415, ct
    for origin in ("http://evil.example.net", "http://192.0.2.10", "null", "",
                   "http://192.0.2.10:7684.evil.example.net"):
        r = sp.refuse_reason("application/json", origin, host)
        assert r and r[0] == 403, origin


# ---- state, mount problems -------------------------------------------------------------------------------------
def test_state_never_has_a_secret_and_flags_sources():
    env, state, kf = mk(BASE + b"DARKBLOOM_API_KEY=" + SENT2.encode() + b"\nDARKBLOOM_BASE_URL=http://u:" + SENT.encode() + b"@h/\n")
    r = sp.read_state(env, environ={"ANTHROPIC_API_KEY": SENT}, key_file=kf)
    out = json.dumps(r)
    assert SENT not in out and SENT2 not in out
    rows = {s["key"]: s for s in r["settings"]}
    assert rows["DARKBLOOM_API_KEY"]["set"] and rows["DARKBLOOM_API_KEY"]["source"] == "settings" and "value" not in rows["DARKBLOOM_API_KEY"]
    assert rows["ANTHROPIC_API_KEY"]["set"] and rows["ANTHROPIC_API_KEY"]["source"] == "env"
    kf.parent.mkdir(parents=True); kf.write_text(SENT)
    assert sp.read_state(env, environ={}, key_file=kf)["settings"][0]["source"] == "key file"
    assert rows["PROMPT_PAID_APPS"]["value"] == "old-app" and rows["PROMPT_PAID_APPS"]["source"] == "settings"
    assert rows["DARKBLOOM_BASE_URL"]["value"] == "" and rows["DARKBLOOM_BASE_URL"]["value_ok"] is False   # credentials: not shown
    assert rows["CLAUDE_API_MAX_RUNNING"]["set"] is False and rows["CLAUDE_API_MAX_RUNNING"]["default"] == "3"
    assert [s["key"] for s in r["settings"]] == list(sp.ORDER) and r["env_file"] == {
        "state": "ok", "writable": True, "message": "The settings file is writable."}


def test_mount_missing_directory_symlink_unset_readonly():
    d = Path(tempfile.mkdtemp(prefix="settings-m-"))
    state = d / "state"
    assert sp.read_state(None, {})["env_file"]["state"] == "not_configured"
    nodir = d / "nodir" / "settings.env"
    r = sp.read_state(nodir, {})
    assert r["env_file"]["state"] == "missing" and "./update.sh" in r["env_file"]["message"]
    (d / "dir").mkdir()
    r = sp.read_state(d / "dir", {})
    assert r["env_file"]["state"] == "directory" and not r["env_file"]["writable"] and "./update.sh" in r["env_file"]["message"]
    assert all(not s["set"] for s in r["settings"])
    (d / "real").write_text("PROMPT_PAID_APPS=elsewhere\n")
    (d / "link").symlink_to(d / "real")
    assert sp.read_state(d / "link", {})["env_file"]["state"] == "symlink"
    for p in (None, nodir, d / "dir", d / "link"):
        st, res = sp.save(p, state, "CLAUDE_API_MAX_RUNNING", "2", environ={})
        assert st == 409 and not res["ok"] and res["error"].startswith("CLAUDE_API_MAX_RUNNING: "), p
    assert not state.exists() and (d / "real").read_text() == "PROMPT_PAID_APPS=elsewhere\n"
    # a folder with no settings.env yet is fine: the first save creates it (0600)
    (d / "fresh").mkdir(mode=0o700)
    assert sp.read_state(d / "fresh" / "settings.env", {})["env_file"]["writable"] is True
    assert sp.save(d / "fresh" / "settings.env", state, "CLAUDE_API_MAX_RUNNING", "2", environ={})[0] == 200
    assert (d / "fresh" / "settings.env").read_text() == "CLAUDE_API_MAX_RUNNING=2\n"
    assert stat.S_IMODE((d / "fresh" / "settings.env").stat().st_mode) == 0o600
    if os.geteuid() != 0:
        (d / "ro").mkdir()
        (d / "ro" / "settings.env").write_text("A=1\n")
        (d / "ro").chmod(0o500)
        try:
            assert sp.read_state(d / "ro" / "settings.env", {})["env_file"]["state"] == "not_writable"
            assert sp.save(d / "ro" / "settings.env", state, "CLAUDE_API_MAX_RUNNING", "2", environ={})[0] == 409
        finally:
            (d / "ro").chmod(0o700)


def test_unreadable_settings_file_shows_secrets_as_unknown():
    """Regression: when the file exists but cannot be read, the queue's code treats secrets as not set; the page must not
    claim "set (env)" or "set (key file)" from the container's variable or the key file."""
    d = Path(tempfile.mkdtemp(prefix="settings-u-"))
    kf = d / "keyfile"
    kf.write_text("FAKE-key-file-0123456789")
    kf.chmod(0o600)
    environ = {"ANTHROPIC_API_KEY": SENT, "DARKBLOOM_API_KEY": SENT2}
    (d / "real.env").write_text("ANTHROPIC_API_KEY=\n")
    (d / "link.env").symlink_to(d / "real.env")
    (d / "dangling.env").symlink_to(d / "nowhere.env")
    paths = [d / "link.env", d / "dangling.env"]
    if hasattr(os, "mkfifo"):
        os.mkfifo(str(d / "fifo.env"))
        paths.append(d / "fifo.env")
    for p in paths:
        r = sp.read_state(p, environ=environ, key_file=kf)
        assert r["env_file"]["state"] in ("symlink", "unreadable") and not r["env_file"]["writable"], (p, r["env_file"])
        rows = {x["key"]: x for x in r["settings"]}
        for k in sp.SECRETS:
            assert rows[k]["state_text"] == "unknown (settings file unreadable)" and not rows[k]["set"], (p, rows[k])
        assert SENT not in json.dumps(r) and SENT2 not in json.dumps(r)
    if hasattr(os, "mkfifo"):   # a FIFO must not hang a save under the lock
        st, res = sp.save(d / "fifo.env", d / "state", "CLAUDE_API_MAX_RUNNING", "2", environ={})
        assert st in (409, 500) and not res["ok"], (st, res)
    ok = d / "ok.env"
    ok.write_text("PROMPT_PAID_APPS=a\n")
    ok.chmod(0o600)
    rows = {x["key"]: x for x in sp.read_state(ok, environ=environ, key_file=kf)["settings"]}
    assert rows["ANTHROPIC_API_KEY"]["state_text"] == "set (key file)", rows["ANTHROPIC_API_KEY"]
    assert rows["DARKBLOOM_API_KEY"]["state_text"] == "set (env)", rows["DARKBLOOM_API_KEY"]


def test_concurrent_saves_lose_nothing():
    env, state, kf = mk(b"")
    keys = ["PROMPT_PAID_APPS", "PROMPT_PAID_DAILY_USD", "PROMPT_PAID_MONTHLY_USD", "CLAUDE_API_MAX_RUNNING"]
    vals = ["app-x", "1.5", "7", "4"]
    ts = [threading.Thread(target=save, args=(env, state, k, v), kwargs={"kf": kf}) for k, v in zip(keys, vals)]
    [t.start() for t in ts]; [t.join() for t in ts]
    got = dict(ln.split("=") for ln in env.read_text().split())
    assert got == dict(zip(keys, vals))


def test_queue_reads_what_the_page_wrote():
    import queue_config as qc
    env, state, kf = mk()
    save(env, state, "PROMPT_PAID_APPS", "app-live", kf=kf)
    save(env, state, "DARKBLOOM_API_KEY", SENT2, kf=kf)
    old = os.environ.get("QUEUE_ENV_FILE")
    os.environ["QUEUE_ENV_FILE"] = str(env)
    try:
        assert qc.env_setting("PROMPT_PAID_APPS") == "app-live" and qc.env_setting("DARKBLOOM_API_KEY") == SENT2
        save(env, state, "PROMPT_PAID_APPS", "app-newer", kf=kf)
        assert qc.env_setting("PROMPT_PAID_APPS") == "app-newer"
    finally:
        os.environ.pop("QUEUE_ENV_FILE") if old is None else os.environ.update(QUEUE_ENV_FILE=old)


# ---- the page and the routes -----------------------------------------------------------------------------------
def test_page_html():
    h = sp.PAGE_HTML
    assert SENT not in h and "<script src" not in h and "<link" not in h
    assert "/api/settings" in h and 'href="/providers"' in h and "type = s.kind === 'secret' ? 'password'" in h
    assert "innerHTML" not in h and "document.write" not in h and "autocomplete" in h
    assert "location.protocol === 'http:'" in h and "localhost" in h
    fin = h[h.index("finally {"):]
    assert "input.value = ''" in fin.split("\n")[0], "the secret input is cleared in finally, success or failure"
    assert 'href="/settings"' in providers.PAGE_HTML


def test_routes_source():
    t = (SRC / "ollama-queue-api.py").read_text()
    assert '"/settings"' in t and '"/api/settings"' in t and "settings_page.PAGE_HTML" in t
    assert 'CLAUDE_API_MAX_RUNNING", "3"' in t and "queue_config.env_setting" in t


_M = []


def api():
    if not _M:
        home = tempfile.mkdtemp(prefix="settings-home-")
        os.environ["HOME"] = home
        os.environ["QUEUE_STATE_DIR"] = str(Path(home) / "state")
        os.environ["QUEUE_API_TOKEN"] = TOKEN
        for v in ("QUEUE_STANDBY", "QUEUE_ENV_FILE"):
            os.environ.pop(v, None)
        os.symlink(os.environ.get("OLLAMA_PIPELINE_BIN", str(Path(os.path.expanduser("~")) / "bin")), os.path.join(home, "bin"))
        ld = SourceFileLoader("qapi_settings", str(SRC / "ollama-queue-api.py"))
        m = importlib.util.module_from_spec(importlib.util.spec_from_loader("qapi_settings", ld))
        ld.exec_module(m)
        _M.append(m)
    return _M[0]


def serve(peer):
    m = api()

    class Hd(m.Handler):
        def __init__(self, request, client_address, server):
            super().__init__(request, (peer, client_address[1]), server)
        def log_message(self, *a, **k):
            pass
    srv = m.ThreadingServer(("127.0.0.1", 0), Hd)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def call(srv, method, path, body=None, headers=None, raw=None):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
    try:
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        c.request(method, path, body=data, headers=dict(headers or {}))
        r = c.getresponse()
        b = r.read()
        return r.status, b
    finally:
        c.close()


def jcall(*a, **k):
    st, b = call(*a, **k)
    try:
        return st, json.loads(b)
    except ValueError:
        return st, b


def test_provider_key_from_says_settings():
    m = api()
    d = Path(tempfile.mkdtemp(prefix="settings-kf-"))
    env = d / "settings.env"
    env.write_bytes(b"DARKBLOOM_API_KEY=" + SENT2.encode() + b"\n")
    os.environ["QUEUE_ENV_FILE"] = str(env)
    try:
        src = m._provider_sources()
        got = src["darkbloom"]()
        assert got["key_set"] and got["key_from"] == "settings", got
        assert SENT2 not in json.dumps(got, default=str)
    finally:
        os.environ.pop("QUEUE_ENV_FILE", None)


def test_dns_rebinding_without_a_token_is_refused():
    """Regression (reviewer probe p2): no write token, a LAN peer, Host and Origin both the attacker's name."""
    m = api()
    d = Path(tempfile.mkdtemp(prefix="settings-rb-"))
    (d / "settings").mkdir(mode=0o700)
    env = d / "settings" / "settings.env"
    env.write_bytes(b"DARKBLOOM_API_KEY=" + SENT2.encode() + b"\n")
    env.chmod(0o600)
    os.environ["QUEUE_ENV_FILE"] = str(env)
    saved_tok = os.environ.pop("QUEUE_API_TOKEN", None)
    os.environ.pop("QUEUE_ALLOWED_HOSTS", None)
    lan = serve("192.0.2.50")
    port = lan.server_address[1]
    try:
        before = env.read_bytes()
        body = json.dumps({"key": "DARKBLOOM_BASE_URL", "value": "http://203.0.113.66:9"}).encode()
        name = "rebind.example:%d" % port
        hdr = {"Host": name, "Origin": "http://" + name, "Content-Type": "application/json"}
        st, b = call(lan, "POST", "/api/settings", raw=body, headers=hdr)
        assert st == 403 and b"QUEUE_ALLOWED_HOSTS" in b, (st, b)
        assert env.read_bytes() == before
        assert call(lan, "GET", "/api/settings", headers={"Host": name})[0] == 403
        assert call(lan, "GET", "/settings", headers={"Host": name})[0] == 403
        # the owner by IP, no token: works
        st, j = jcall(lan, "GET", "/api/settings")
        assert st == 200 and j["ok"]
        assert call(lan, "GET", "/settings")[0] == 200
        hip = {"Content-Type": "application/json", "Origin": "http://127.0.0.1:%d" % port}
        assert call(lan, "POST", "/api/settings", raw=body, headers=hip)[0] == 200
        # a listed name works
        os.environ["QUEUE_ALLOWED_HOSTS"] = "rebind.example"
        assert call(lan, "GET", "/api/settings", headers={"Host": name})[0] == 200
    finally:
        lan.shutdown()
        os.environ.pop("QUEUE_ENV_FILE", None)
        os.environ.pop("QUEUE_ALLOWED_HOSTS", None)
        if saved_tok is not None:
            os.environ["QUEUE_API_TOKEN"] = saved_tok


def test_routes_end_to_end_and_no_secret_anywhere():
    m = api()
    d = Path(tempfile.mkdtemp(prefix="settings-r-"))
    (d / "settings").mkdir(mode=0o700)
    env = d / "settings" / "settings.env"
    env.write_bytes(BASE)
    env.chmod(0o600)
    os.environ["QUEUE_ENV_FILE"] = str(env)
    os.environ["PROMPT_PAID_KEY_FILE"] = str(d / "kf" / "key")
    os.environ.pop("ANTHROPIC_API_KEY", None)
    lan, loop = serve("192.0.2.7"), serve("127.0.0.1")
    auth = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"}
    seen = []
    try:
        # the page and the read route
        st, b = call(lan, "GET", "/settings"); seen.append(b)
        assert st == 200 and b"<title>Settings</title>" in b
        st, j = jcall(lan, "GET", "/api/settings"); seen.append(json.dumps(j).encode())
        assert st == 200 and j["ok"] and j["env_file"]["writable"]
        # POST is gated like the other write routes: a LAN peer needs the bearer token
        assert call(lan, "POST", "/api/settings", {"key": "ANTHROPIC_API_KEY", "value": SENT})[0] == 401
        assert call(lan, "POST", "/api/settings", {"key": "ANTHROPIC_API_KEY", "value": SENT},
                    {"Authorization": "Bearer wrong-token"})[0] == 401
        assert call(lan, "POST", "/api/jobs/move", {}, {})[0] == 401            # the comparison route answers the same
        assert env.read_bytes() == BASE
        # loopback peer without proxy headers is exempt, like every write route
        st, j = jcall(loop, "POST", "/api/settings", {"key": "CLAUDE_API_MAX_RUNNING", "value": "6"}, {"Content-Type": "application/json"})
        assert st == 200 and j["ok"] and j["effect"] == "now", j
        assert call(loop, "POST", "/api/settings", {"key": "CLAUDE_API_MAX_RUNNING", "value": "7"},
                    {"X-Forwarded-For": "198.51.100.5"})[0] == 401
        # secrets in
        for key, val in (("ANTHROPIC_API_KEY", SENT), ("DARKBLOOM_API_KEY", SENT2)):
            st, j = jcall(lan, "POST", "/api/settings", {"key": key, "value": val}, auth); seen.append(json.dumps(j).encode())
            assert st == 200 and j["setting"]["set"] and j["setting"]["source"] == "settings", j
        assert (SENT.encode() in env.read_bytes()) and (d / "kf" / "key").read_text() == SENT
        st, j = jcall(lan, "GET", "/api/settings"); seen.append(json.dumps(j).encode())
        rows = {s["key"]: s for s in j["settings"]}
        assert rows["ANTHROPIC_API_KEY"]["set"] and rows["CLAUDE_API_MAX_RUNNING"]["value"] == "6"
        # every error path answers without the value (also when the secret is in a wrong place)
        for body in ({"key": "ANTHROPIC_API_KEY", "value": SENT + " x"}, {"key": "ANTHROPIC_API_KEY", "value": SENT[:10]},
                     {"key": SENT, "value": "x"}, {"key": "TZ", "value": SENT}, {"key": "ANTHROPIC_API_KEY", "value": SENT, "clear": True},
                     {"key": "PROMPT_PAID_APPS", "value": SENT}, {"key": "CLAUDE_API_MAX_RUNNING", "value": SENT},
                     {"key": "DARKBLOOM_BASE_URL", "value": "http://x:" + SENT + "@h/"}, {"key": "ANTHROPIC_API_KEY", SENT: SENT}):
            st, b = call(lan, "POST", "/api/settings", body, auth); seen.append(b)
            assert st == 400 and SENT.encode() not in b, (body, b)
        st, b = call(lan, "POST", "/api/settings", raw=b"{" + SENT.encode(), headers=auth); seen.append(b)
        assert st == 400 and SENT.encode() not in b
        # nested JSON under the size cap: 400, the connection stays usable, nothing about the body comes back
        st, b = call(lan, "POST", "/api/settings", raw=b"[" * 1900 + b"]" * 1900, headers=auth); seen.append(b)
        assert st == 400 and b"Traceback" not in b
        # a cross-site page: text/plain (no preflight) or a foreign Origin is refused and nothing is written
        before = env.read_bytes()
        bodyj = json.dumps({"key": "DARKBLOOM_BASE_URL", "value": "http://203.0.113.9:1"}).encode()
        for hdr, want in (({"Content-Type": "text/plain"}, 415), ({"Content-Type": "application/x-www-form-urlencoded"}, 415),
                          ({"Content-Type": "application/json", "Origin": "http://evil.example.net"}, 403),
                          ({"Content-Type": "application/json", "Origin": "null"}, 403)):
            st, b = call(lan, "POST", "/api/settings", raw=bodyj, headers=dict(auth, **hdr)); seen.append(b)
            assert st == want, (hdr, st, b)
        assert env.read_bytes() == before
        host = "127.0.0.1:%d" % lan.server_address[1]
        st, b = call(lan, "POST", "/api/settings", raw=bodyj, headers=dict(auth, Origin="http://" + host)); seen.append(b)
        assert st == 200, (st, b)                                   # the page itself: same origin
        # body limits
        big = json.dumps({"key": "PROMPT_PAID_APPS", "value": "a" * 5000}).encode()
        st, b = call(lan, "POST", "/api/settings", raw=big, headers=auth); seen.append(b)
        assert st == 413
        # clear
        st, j = jcall(lan, "POST", "/api/settings", {"key": "ANTHROPIC_API_KEY", "clear": True}, auth)
        assert st == 200 and j["action"] == "cleared" and SENT.encode() not in env.read_bytes()
        assert j["setting"]["cleared"] and j["setting"]["state_text"] == "off (cleared here)"
        # mount missing, then a directory
        shutil.rmtree(env.parent)
        st, j = jcall(lan, "GET", "/api/settings")
        assert st == 200 and j["env_file"]["state"] == "missing" and not j["env_file"]["writable"]
        st, j = jcall(lan, "POST", "/api/settings", {"key": "ANTHROPIC_API_KEY", "value": SENT}, auth)
        assert st == 409 and SENT not in json.dumps(j)
        env.parent.mkdir()
        env.mkdir()
        st, j = jcall(lan, "GET", "/api/settings")
        assert st == 200 and j["env_file"]["state"] == "directory"
        st, j = jcall(lan, "POST", "/api/settings", {"key": "ANTHROPIC_API_KEY", "value": SENT}, auth)
        assert st == 409 and SENT not in json.dumps(j)
        os.environ.pop("QUEUE_ENV_FILE")
        st, j = jcall(lan, "GET", "/api/settings")
        assert st == 200 and j["env_file"]["state"] == "not_configured"
    finally:
        lan.shutdown(); loop.shutdown()
        os.environ.pop("QUEUE_ENV_FILE", None)
    state = Path(os.environ["QUEUE_STATE_DIR"])
    audit = (state / sp.AUDIT_FILE).read_text()
    assert "SENTINEL" not in audit and "ANTHROPIC_API_KEY\tset" in audit and "ANTHROPIC_API_KEY\tcleared" in audit
    for p in (state / sp.BACKUP_DIR).iterdir():
        assert "SENTINEL" not in p.name
    for blob in seen:
        assert SENT.encode() not in blob and SENT2.encode() not in blob
    assert SENT.encode() not in sp.PAGE_HTML.encode()


def test_dashboard_reads_the_file_for_its_cap():
    m = api()
    d = Path(tempfile.mkdtemp(prefix="settings-c-"))
    env = d / "settings.env"
    env.write_text("CLAUDE_API_MAX_RUNNING=11\n")
    os.environ["QUEUE_ENV_FILE"] = str(env)
    try:
        assert m._api_max_running() == 11
        env.write_text("CLAUDE_API_MAX_RUNNING=2\n")
        os.utime(env, ns=(1, os.stat(env).st_mtime_ns + 7_000_000_000))
        assert m._api_max_running() == 2
        os.environ["CLAUDE_API_MAX_RUNNING"] = "9"
        env.write_text("CLAUDE_API_MAX_RUNNING=\n")             # cleared here: the container's 9 does not come back
        os.utime(env, ns=(1, os.stat(env).st_mtime_ns + 9_000_000_000))
        assert m._api_max_running() == 3
        env.write_text("OTHER=1\n")                              # no line: the environment applies
        os.utime(env, ns=(1, os.stat(env).st_mtime_ns + 11_000_000_000))
        assert m._api_max_running() == 9
    finally:
        os.environ.pop("CLAUDE_API_MAX_RUNNING", None)
        os.environ.pop("QUEUE_ENV_FILE", None)
    assert m._api_max_running() == 3


if __name__ == "__main__":
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("ok  ", name)
            except Exception as e:  # noqa: BLE001
                fails += 1
                print("FAIL", name, type(e).__name__, e)
    sys.exit(1 if fails else 0)
