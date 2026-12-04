"""Settings: where the providers shown on the Providers page get configured. Saves a short allowlist of keys into the
queue's own settings file, settings.env, in a folder of its own that is mounted read-write into the container
(QUEUE_ENV_FILE names the file; the compose project's .env is never mounted and never touched).

  GET  /settings        the page
  GET  /api/settings    {"ok", "env_file": {"state", "writable", "message"}, "settings": [...]}
  POST /api/settings    {"key", "value"} or {"key", "clear": true}; one key per request, body at most MAX_BODY bytes,
                        Content-Type application/json, no cross-site Origin (see refuse_reason)

Rules that hold everywhere in this module:
  * Only the keys in ORDER can be read or changed. Every other line of settings.env is kept byte for byte and never shown.
  * A secret (ANTHROPIC_API_KEY, DARKBLOOM_API_KEY) is only ever "set" or "not set" plus where it came from. It is not in
    any response, page, log line, audit line, backup name, error or exception text. Error messages name the key and the
    rule, never the value.
  * The file is written as a temp file in the same folder (0600, fsync) and renamed over settings.env (atomic). Nothing
    pins its inode, so replacing it by hand is fine. Before each change the old bytes go to a 0600 backup in the state
    dir (last BACKUPS_KEEP kept); each change appends "UTC time, key, set|cleared" to the audit file. One write at a time.
  * Clear writes `KEY=` (an empty value), it does not delete the line: a line that is present wins over the container's
    environment, so an empty value is an explicit "off" that survives a restart.
  * The queue reads these keys through queue_config.env_setting in every process, so a save is live without a restart.
Pure functions take their paths as arguments; the routes in ollama-queue-api.py pass the real ones."""
import errno
import fcntl
import json
import os
import re
import stat
import tempfile
import threading
import ipaddress
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

MAX_BODY = 4096
BACKUPS_KEEP = 5
BACKUP_DIR = "settings-backups"
AUDIT_FILE = "settings-audit.log"
LOCK_FILE = ".settings.lock"
KEY_FILE_DEFAULT = "~/.config/ollama-queue/anthropic-key"

SECRETS = ("ANTHROPIC_API_KEY", "DARKBLOOM_API_KEY")
PLAIN = ("DARKBLOOM_BASE_URL", "PROMPT_PAID_APPS", "PROMPT_PAID_DAILY_USD", "PROMPT_PAID_MONTHLY_USD",
         "CLAUDE_API_MAX_RUNNING")
ORDER = ("ANTHROPIC_API_KEY", "PROMPT_PAID_APPS", "PROMPT_PAID_DAILY_USD", "PROMPT_PAID_MONTHLY_USD",
         "DARKBLOOM_API_KEY", "DARKBLOOM_BASE_URL", "CLAUDE_API_MAX_RUNNING")
assert set(ORDER) == set(SECRETS) | set(PLAIN)

_META = {
    "ANTHROPIC_API_KEY": ("Anthropic API key", "Paid Sonnet fallback for prompt jobs. Also written to the 0600 key file.", ""),
    "PROMPT_PAID_APPS": ("Paid fallback apps", "Comma list of app names (a-z, 0-9, _ and -) allowed to use the paid fallback. Empty = none.", ""),
    "PROMPT_PAID_DAILY_USD": ("Paid fallback daily cap (USD)", "0 to 1000. UTC day.", "2.00"),
    "PROMPT_PAID_MONTHLY_USD": ("Paid fallback monthly cap (USD)", "0 to 1000. UTC month.", "15.00"),
    "DARKBLOOM_API_KEY": ("Darkbloom API key", "Key for the Darkbloom local API.", ""),
    "DARKBLOOM_BASE_URL": ("Darkbloom base URL", "http or https URL of the Darkbloom local API, no credentials.", ""),
    "CLAUDE_API_MAX_RUNNING": ("Claude API runs at once", "0 to 20. Most Claude API runs from the Mac that may run together.", "3"),
}
# What a save changes, and when. Every reader in the queue (API, daemon, worker, lane chooser, CPU lane, Plex bypass,
# prompt jobs) reads settings.env through queue_config.env_setting on each use, so every key is "now".
EFFECT = {k: ("now", "") for k in ORDER}

_SECRET_RE = re.compile(r"[A-Za-z0-9_-]{20,400}")
_APP_RE = re.compile(r"[a-z0-9_-]{1,40}")
_USD_RE = re.compile(r"[0-9]{1,4}(\.[0-9]{1,4})?")
_INT_RE = re.compile(r"[0-9]{1,2}")
_URL_CHARS = re.compile(r"[A-Za-z0-9._~:/?&=%+-]+")
_BAD_CHARS = ("\n", "\r", "\x00", '"', "'", "$", " ", "\t")
_LOCK = threading.Lock()


def _err(key, rule):
    return "%s: %s" % (key, rule)


def validate(key, value):
    """-> (normalized value, None) or (None, error). The error names the key and the rule, never the value."""
    if key not in ORDER:
        return None, "that key cannot be changed here"
    if not isinstance(value, str):
        return None, _err(key, "the value must be a string")
    if any(c in value for c in _BAD_CHARS) or any(ord(c) < 32 or ord(c) == 127 for c in value):
        return None, _err(key, "no newline, NUL, quote, $, space or control character is allowed")
    if key in SECRETS:
        if not _SECRET_RE.fullmatch(value):
            return None, _err(key, "must be 20 to 400 characters from A-Z, a-z, 0-9, _ and -")
        return value, None
    if key == "DARKBLOOM_BASE_URL":
        if len(value) > 300 or not _URL_CHARS.fullmatch(value):
            return None, _err(key, "must be an http or https URL of at most 300 plain characters, no credentials")
        try:
            u = urllib.parse.urlsplit(value)
            port = u.port
        except ValueError:
            return None, _err(key, "must be an http or https URL")
        if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or (port is not None and port == 0):
            return None, _err(key, "must be an http or https URL with a host and no credentials")
        return value, None
    if key == "PROMPT_PAID_APPS":
        names = value.split(",")
        if len(names) > 50 or not all(_APP_RE.fullmatch(n) for n in names):
            return None, _err(key, "must be a comma list of 1 to 50 names made of a-z, 0-9, _ and - (no empty names)")
        return ",".join(names), None
    if key in ("PROMPT_PAID_DAILY_USD", "PROMPT_PAID_MONTHLY_USD"):
        if not _USD_RE.fullmatch(value) or not 0 <= float(value) <= 1000:
            return None, _err(key, "must be a plain number from 0 to 1000")
        return value, None
    if not _INT_RE.fullmatch(value) or not 0 <= int(value) <= 20:     # CLAUDE_API_MAX_RUNNING
        return None, _err(key, "must be a whole number from 0 to 20")
    return str(int(value)), None


def parse_post(raw):
    """The POST body -> (key, value, clear, None) or (None, None, None, error). One key per request."""
    if len(raw) > MAX_BODY:
        return None, None, None, "body too large (max %d bytes)" % MAX_BODY
    try:
        body = json.loads(raw or b"{}")
    except Exception:  # noqa: BLE001 -- ValueError, UnicodeDecodeError, RecursionError (deep nesting under the size cap)...
        return None, None, None, "the body is not JSON"
    if not isinstance(body, dict):
        return None, None, None, "the body must be a JSON object"
    if set(body) - {"key", "value", "clear"}:
        return None, None, None, "only key, value and clear are allowed in the body"
    key = body.get("key")
    if not isinstance(key, str) or key not in ORDER:
        return None, None, None, "that key cannot be changed here"
    clear = body.get("clear")
    if clear is not None and clear is not True:
        return None, None, None, _err(key, "clear must be true")
    if clear and "value" in body:
        return None, None, None, _err(key, "send either value or clear, not both")
    if not clear and "value" not in body:
        return None, None, None, _err(key, "send a value, or clear: true")
    return key, body.get("value"), bool(clear), None


def host_refusal(host, environ=None):
    """None when the Host header names this server in a way a DNS-rebinding page cannot use, else (403, message).
    Allowed: an IP address (any, v4 or v6), localhost, or a name listed in QUEUE_ALLOWED_HOSTS (comma list). A rebound
    page is served from the attacker's own name, so its Host (and Origin) never pass this."""
    environ = os.environ if environ is None else environ
    h = (host or "").strip().lower()
    if h.startswith("["):
        name = h[1:].split("]", 1)[0]
    else:
        name = h.rsplit(":", 1)[0] if h.count(":") == 1 else h
    name = name.rstrip(".")
    ok = False
    if name:
        if name == "localhost":
            ok = True
        else:
            try:
                ipaddress.ip_address(name)
                ok = True
            except ValueError:
                allowed = {x.strip().lower().rstrip(".") for x in (environ.get("QUEUE_ALLOWED_HOSTS") or "").split(",")}
                ok = name in allowed
    if ok:
        return None
    return 403, "Host must be an IP address, localhost, or a name listed in QUEUE_ALLOWED_HOSTS"


def refuse_reason(content_type, origin, host, environ=None):
    """None when the POST may go on, else (status, message). The Host must pass host_refusal (DNS rebinding), the body must
    be application/json (a cross-site form or a text/plain fetch cannot send that without a preflight), and an Origin header
    that is present must name the Host this request was sent to."""
    bad = host_refusal(host, environ)
    if bad:
        return bad
    if (content_type or "").split(";")[0].strip().lower() != "application/json":
        return 415, "Content-Type must be application/json"
    if origin is not None:
        try:
            o = urllib.parse.urlsplit(origin)
            same = bool(o.netloc) and o.scheme in ("http", "https") and o.netloc.lower() == (host or "").strip().lower()
        except ValueError:
            same = False
        if not same:
            return 403, "cross-site request refused (Origin does not match Host)"
    return None


# ---- the settings file text ---------------------------------------------------------------------------------------------

def _line_matches(line, key):
    """True for a KEY=... line (optional leading whitespace and "export "); comments never match."""
    b = line.lstrip(b" \t")
    if b.startswith(b"export") and b[6:7] in (b" ", b"\t"):
        b = b[6:].lstrip(b" \t")
    k = key.encode()
    return b.startswith(k) and b[len(k):].lstrip(b" \t").startswith(b"=")


def edit_env_bytes(data, key, value):
    """The file's bytes with `key` set to value (str; "" = an explicit off) or removed (None). Replaces the LAST line of the key in place and drops
    the earlier repeats; appends when there is none; every other byte is kept. A clear removes every line of the key."""
    lines = data.split(b"\n")                # a final "" element stands for the trailing newline (or its absence)
    hits = [i for i, ln in enumerate(lines) if _line_matches(ln.rstrip(b"\r"), key)]
    new_line = (key + "=" + value).encode() if value is not None else None
    if not hits:
        if new_line is None:
            return data
        if data and not data.endswith(b"\n"):
            return data + b"\n" + new_line + b"\n"
        return data + new_line + b"\n"
    out = []
    for i, ln in enumerate(lines):
        if i in hits[:-1]:
            continue
        if i == hits[-1]:
            if new_line is None:
                continue
            ln = new_line
        out.append(ln)
    return b"\n".join(out)


# ---- state -----------------------------------------------------------------------------------------------------

def env_file_state(path):
    """-> (state, writable, message). path None = QUEUE_ENV_FILE not set. The file may be missing (it is created by the
    first save); the folder must be a real directory the queue user can write."""
    if path is None:
        return "not_configured", False, "QUEUE_ENV_FILE is not set: this container has no settings folder mounted."
    p = str(path)
    d = os.path.dirname(p) or "."
    if not os.path.isdir(d):
        return "missing", False, ("The settings folder is not mounted. Run ./update.sh on the server: it adds the mount "
                                  "and recreates the container.")
    if os.path.islink(p):
        return "symlink", False, "The settings file is a symlink; it is not used. Replace it with a regular file."
    if os.path.isdir(p):
        return "directory", False, "The settings file is a directory. Remove it on the host and run ./update.sh."
    if not (os.access(d, os.W_OK) and os.access(d, os.X_OK)):
        return "not_writable", False, ("The settings folder is read-only for the queue user (needs owner 99:100, mode 0700). "
                                       "Run ./update.sh on the server.")
    if os.path.exists(p) and not os.access(p, os.R_OK):
        return "unreadable", False, "The settings file is not readable by the queue user (needs owner 99:100, mode 0600)."
    if not os.path.exists(p):
        return "ok", True, "The settings folder is writable; settings.env is created by the first save."
    return "ok", True, "The settings file is writable."


def _read_regular(path):
    """The bytes of `path`, opened without following a symlink and without blocking on a FIFO. FileNotFoundError when it
    does not exist; another OSError for a symlink, anything that is not a regular file, or a read error."""
    fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                 | getattr(os, "O_CLOEXEC", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not a regular file")
        chunks = []
        while True:
            b = os.read(fd, 65536)
            if not b:
                return b"".join(chunks)
            chunks.append(b)
    finally:
        os.close(fd)


def _file_read(path):
    """(values, unreadable) from one read of the settings file. Missing = ({}, False); anything else that fails = ({}, True),
    the same rule queue_config.env_file_read() uses, so the page shows what the queue's code sees."""
    try:
        import queue_config as QC
        return QC.parse_env_text(_read_regular(path).decode("utf-8", "replace")), False
    except FileNotFoundError:
        return {}, False
    except (OSError, ImportError, TypeError):
        return {}, True


def key_file_path(environ=None):
    environ = os.environ if environ is None else environ
    return Path((environ.get("PROMPT_PAID_KEY_FILE") or "").strip() or KEY_FILE_DEFAULT).expanduser()


def _off_text(key):
    return "off (cleared here)" if key in SECRETS or key == "PROMPT_PAID_APPS" else "default (cleared here)"


def read_state(env_path, environ=None, key_file=None):
    """The GET /api/settings payload. Secrets: set or not and where from (settings, env, key file). Plain keys: their
    current value (an invalid stored value is not shown, only flagged). A key line that is present in settings.env wins
    over the environment and the key file, even when empty: that row is "cleared here"."""
    environ = os.environ if environ is None else environ
    st, writable, msg = env_file_state(env_path)
    if env_path is None or st == "missing":
        vals, unreadable = {}, False
    else:
        vals, unreadable = _file_read(env_path)
    if unreadable and st in ("ok", "not_writable"):
        st, writable, msg = "unreadable", False, ("The settings file cannot be read as a regular file by the queue user "
                                                  "(needs a plain file, owner 99:100, mode 0600).")
    kf = key_file if key_file is not None else key_file_path(environ)
    rows = []
    for key in ORDER:
        label, help_, default = _META[key]
        present = key in vals
        fv = (vals.get(key) or "").strip()
        ev = (environ.get(key) or "").strip()
        source, cur, cleared = "", "", False
        if unreadable and key in SECRETS:
            pass                            # the queue's code treats it as not set; the page says it cannot tell
        elif present and fv:
            source, cur = "settings", fv
        elif present:
            cleared = True                  # an empty line: off, whatever the environment or the key file hold
        elif key == "ANTHROPIC_API_KEY":
            try:
                if os.path.isfile(str(kf)) and os.stat(str(kf)).st_size > 0:
                    source, cur = "key file", "x"
            except OSError:
                pass
        if not source and not cleared and ev and not (unreadable and key in SECRETS):
            source, cur = "env", ev
        row = {"key": key, "label": label, "help": help_, "kind": "secret" if key in SECRETS else "plain",
               "set": bool(source), "source": source, "cleared": cleared, "default": default,
               "effect": EFFECT[key][0], "effect_note": EFFECT[key][1]}
        if unreadable and key in SECRETS:
            row["unknown"] = True
        row["state_text"] = ("unknown (settings file unreadable)" if row.get("unknown") else
                             ("set (%s)" % source) if source else
                             _off_text(key) if cleared else
                             ("not set" if key in SECRETS else "default" + (" " + default if default else "")))
        if key in PLAIN:
            ok = bool(cur) and validate(key, cur)[1] is None
            row["value"] = cur if ok else ""
            row["value_ok"] = ok or not cur
        rows.append(row)
    return {"ok": True, "env_file": {"state": st, "writable": writable, "message": msg}, "settings": rows}


# ---- writing ---------------------------------------------------------------------------------------------------

def _utc(now=None):
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc)


def _backup(state_dir, data, now):
    d = Path(state_dir) / BACKUP_DIR
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = _utc(now).strftime("%Y%m%dT%H%M%S%fZ")
    for n in range(100):                         # a clock that repeats a microsecond must not lose a backup
        name = "env-%s%s.bak" % (stamp, "" if n == 0 else "-%d" % n)
        try:
            fd = os.open(str(d / name), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            break
        except FileExistsError:
            continue
    else:
        raise FileExistsError("backup name")
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    old = sorted(p for p in d.iterdir() if p.name.startswith("env-") and p.name.endswith(".bak"))
    for p in old[:-BACKUPS_KEEP]:
        try:
            p.unlink()
        except OSError:
            pass


def _scrub_backups(state_dir, key):
    """After a Clear of a secret: drop that key's lines from every backup, so the old value is not kept (the rest stays)."""
    d = Path(state_dir) / BACKUP_DIR
    try:
        files = [p for p in d.iterdir() if p.name.startswith("env-") and p.name.endswith(".bak")]
    except OSError:
        return
    for p in files:
        try:
            data = p.read_bytes()
            kept = b"".join(l for l in data.splitlines(keepends=True) if not _line_matches(l, key))
            if kept != data:
                tmp = p.with_name(p.name + ".tmp")
                fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(kept)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(str(tmp), str(p))
        except OSError:
            pass


def _audit(state_dir, key, action, now):
    p = Path(state_dir) / AUDIT_FILE
    fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write("%s\t%s\t%s\n" % (_utc(now).strftime("%Y-%m-%dT%H:%M:%SZ"), key, action))


def _write_atomic(path, new):
    """Temp file in the same folder (0600, fsync), then rename over the settings file; the folder is synced after. A failure
    leaves the old file as it was and removes the temp file."""
    p = Path(path)
    if p.is_symlink():
        raise OSError("settings file is a symlink")
    fd, tmp = tempfile.mkstemp(prefix=".settings-", suffix=".tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(new)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, str(p))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        dfd = os.open(str(p.parent), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def _write_key_file(kf, value):
    """What entrypoint.sh does for ANTHROPIC_API_KEY: a 0600 file in a 0700 directory. value None removes it."""
    kf = Path(kf)
    if value is None:
        try:
            kf.unlink()
        except FileNotFoundError:
            pass
        return
    kf.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(str(kf.parent), 0o700)
    fd, tmp = tempfile.mkstemp(prefix=kf.name + ".", dir=str(kf.parent))
    try:
        with os.fdopen(fd, "w") as f:
            f.write(value)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, str(kf))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save(env_path, state_dir, key, value, clear=False, now=None, environ=None, key_file=None):
    """Apply one change. -> (http status, payload). value is ignored when clear. Never raises; never carries the value."""
    environ = os.environ if environ is None else environ
    if clear:
        norm = ""                       # an empty line is an explicit "off"; the line stays, so it beats the environment
    else:
        norm, why = validate(key, value)
        if why:
            return 400, {"ok": False, "key": key if key in ORDER else None, "error": why}
    if key not in ORDER:
        return 400, {"ok": False, "key": None, "error": "that key cannot be changed here"}
    st, writable, msg = env_file_state(env_path)
    if not writable:
        return 409, {"ok": False, "key": key, "error": _err(key, "cannot save: " + msg)}
    kf = key_file if key_file is not None else key_file_path(environ)
    action = "cleared" if clear else "set"
    warnings = []
    with _LOCK:
        try:
            Path(state_dir).mkdir(mode=0o700, parents=True, exist_ok=True)
            lockfd = os.open(str(Path(state_dir) / LOCK_FILE), os.O_WRONLY | os.O_CREAT, 0o600)
        except OSError as e:
            return 500, {"ok": False, "key": key, "error": _err(key, "no state directory (%s)" % type(e).__name__)}
        try:
            fcntl.flock(lockfd, fcntl.LOCK_EX)
            try:
                try:
                    old = _read_regular(env_path)
                except FileNotFoundError:
                    old = b""
            except OSError as e:
                return 500, {"ok": False, "key": key, "error": _err(key, "cannot read the settings file (%s)" % type(e).__name__)}
            new = edit_env_bytes(old, key, norm)
            if new != old:
                try:
                    _backup(state_dir, old, now)
                except OSError as e:
                    return 500, {"ok": False, "key": key,
                                 "error": _err(key, "not saved: cannot write the backup (%s)" % type(e).__name__)}
                try:
                    _write_atomic(env_path, new)
                except OSError as e:
                    return 500, {"ok": False, "key": key,
                                 "error": _err(key, "cannot write the settings file (%s)" % type(e).__name__)}
            if clear and key in SECRETS:
                _scrub_backups(state_dir, key)
            if key == "ANTHROPIC_API_KEY":
                try:
                    _write_key_file(kf, norm or None)
                except OSError as e:
                    warnings.append("the key file was not updated (%s); the settings value is used first anyway" % type(e).__name__)
            try:
                _audit(state_dir, key, action, now)
            except OSError as e:
                warnings.append("the audit line was not written (%s)" % type(e).__name__)
        finally:
            os.close(lockfd)            # releases the flock
    row = next(r for r in read_state(env_path, environ, kf)["settings"] if r["key"] == key)
    effect, note = EFFECT[key]
    return 200, {"ok": True, "key": key, "action": action, "effect": effect, "effect_note": note,
                 "changed": new != old, "warnings": warnings, "setting": row}


PAGE_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Settings</title>
<style>
  :root {
    --bg: #f5f6f8; --surface: #ffffff; --surface-2: #eef1f4; --line: #dde2e8;
    --fg: #17202b; --muted: #5b6676; --accent: #0e6a75;
    --run: #18794a; --run-bg: #e2f3e9; --warn: #8f5600; --warn-bg: #fcefd8;
    --bad: #b42318; --bad-bg: #fde7e4; --info: #38598a; --info-bg: #e6edf7;
    --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
    --mono: ui-monospace, "SF Mono", Menlo, Consolas, monospace;
    color-scheme: light;
  }
  @media (prefers-color-scheme: dark) { :root:not([data-theme="light"]) {
    --bg: #0f1318; --surface: #161b22; --surface-2: #1c232c; --line: #2a323d;
    --fg: #e5e9ef; --muted: #97a2b0; --accent: #5bbcc8;
    --run: #56c690; --run-bg: #11301f; --warn: #f0b452; --warn-bg: #33260e;
    --bad: #ff8172; --bad-bg: #3b1714; --info: #93b2e8; --info-bg: #1a2639;
    color-scheme: dark; } }
  :root[data-theme="dark"] {
    --bg: #0f1318; --surface: #161b22; --surface-2: #1c232c; --line: #2a323d;
    --fg: #e5e9ef; --muted: #97a2b0; --accent: #5bbcc8;
    --run: #56c690; --run-bg: #11301f; --warn: #f0b452; --warn-bg: #33260e;
    --bad: #ff8172; --bad-bg: #3b1714; --info: #93b2e8; --info-bg: #1a2639;
    color-scheme: dark; }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--fg); font: 15px/1.45 var(--sans); }
  .wrap { max-width: 900px; margin: 0 auto; padding: 20px 16px 56px; display: grid; gap: 18px; }
  header { display: flex; align-items: baseline; gap: 14px; flex-wrap: wrap; }
  h1 { font-size: 1.25rem; margin: 0; }
  a { color: var(--accent); }
  .banner { border-radius: 10px; padding: 10px 14px; font-size: .9rem; }
  .b-warn { background: var(--warn-bg); color: var(--warn); border: 1px solid var(--warn); }
  .b-info { background: var(--info-bg); color: var(--info); }
  .b-bad { background: var(--bad-bg); color: var(--bad); }
  .card { background: var(--surface); border: 1px solid var(--line); border-radius: 10px; padding: 12px 14px;
          display: grid; gap: 8px; min-width: 0; }
  .top { display: flex; gap: 8px; align-items: baseline; flex-wrap: wrap; }
  .name { font-weight: 600; }
  .pill { font-size: .72rem; padding: 1px 8px; border-radius: 999px; white-space: nowrap; }
  .s-ready { background: var(--run-bg); color: var(--run); }
  .s-off { background: var(--surface-2); color: var(--muted); }
  .s-error { background: var(--bad-bg); color: var(--bad); }
  .help { color: var(--muted); font-size: .85rem; }
  .row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
  input { flex: 1 1 260px; min-width: 0; padding: 6px 8px; border: 1px solid var(--line); border-radius: 6px;
          background: var(--surface-2); color: var(--fg); font: .9rem var(--mono); }
  button { padding: 6px 12px; border: 1px solid var(--line); border-radius: 6px; background: var(--surface-2);
           color: var(--fg); font: inherit; cursor: pointer; }
  button:disabled { opacity: .5; cursor: default; }
  .status { font-size: .85rem; color: var(--muted); min-height: 1.2em; }
  .status.ok { color: var(--run); }
  .status.err { color: var(--bad); }
  .status.warn { color: var(--warn); }
</style></head>
<body>
<div class="wrap">
<header>
  <h1>Settings</h1>
  <a href="/providers">Providers &rarr;</a>
  <a href="/">Queue &rarr;</a>
</header>
<div class="banner b-warn" id="httpwarn" hidden>This page is open over plain http from another machine. A key pasted here crosses the network unencrypted. Use it only on a network you trust, or open it over https or from the server itself.</div>
<div class="banner b-info" id="envstate">loading&hellip;</div>
<div id="rows" class="wrap" style="padding:0"></div>
</div>
<script>
const $ = id => document.getElementById(id);
function el(tag, cls, text) { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
const LOCAL = ['localhost', '127.0.0.1', '[::1]', '::1'];
if (location.protocol === 'http:' && !LOCAL.includes(location.hostname)) $('httpwarn').hidden = false;
let writable = false;
const rows = {};
function setPill(r, s) {
  r.pill.className = 'pill ' + (s.set ? 's-ready' : 's-off');
  r.pill.textContent = s.state_text;
}
function say(r, text, cls) { r.status.textContent = text; r.status.className = 'status ' + (cls || ''); }
function build(s) {
  const card = el('div', 'card');
  const top = el('div', 'top');
  const pill = el('span', 'pill');
  top.append(el('span', 'name', s.label), el('span', 'help', s.key), pill);
  const input = el('input');
  input.type = s.kind === 'secret' ? 'password' : 'text';
  input.autocomplete = s.kind === 'secret' ? 'new-password' : 'off';
  input.spellcheck = false; input.autocapitalize = 'off';
  input.placeholder = s.kind === 'secret' ? (s.set ? 'paste a new key to replace it' : 'paste the key') : (s.default || '');
  if (s.kind === 'plain' && s.value) input.value = s.value;
  const save = el('button', null, 'Save'), clear = el('button', null, 'Clear');
  const status = el('div', 'status');
  const row = el('div', 'row'); row.append(input, save, clear);
  card.append(top, el('div', 'help', s.help), row, status);
  const r = {key: s.key, kind: s.kind, input, save, clear, pill, status, card};
  rows[s.key] = r;
  setPill(r, s);
  if (s.kind === 'plain' && s.set && s.value === '') say(r, 'the stored value is not valid and is not shown; save a new one', 'warn');
  const send = async body => {
    save.disabled = clear.disabled = true; say(r, 'saving...');
    try {
      const res = await fetch('/api/settings', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
      let j = {};
      try { j = await res.json(); } catch (e) { /* not JSON */ }
      if (!res.ok || !j.ok) { say(r, j.error || (res.status === 401 ? 'not authorised (the write token is needed)' : 'error ' + res.status), 'err'); return; }
      setPill(r, j.setting);
      if (r.kind === 'plain') input.value = j.setting.value || '';
      let t = (j.action === 'cleared' ? 'cleared' : 'saved') + (j.changed ? '' : ' (no change)');
      t += j.effect === 'now' ? ': in effect now' : ': ' + (j.effect_note || 'see the note');
      if ((j.warnings || []).length) t += ' ' + j.warnings.join('; ');
      say(r, t, j.effect === 'now' ? 'ok' : 'warn');
    } catch (e) { say(r, 'request failed', 'err'); }
    finally { if (r.kind === 'secret') input.value = ''; save.disabled = clear.disabled = !writable; }
  };
  save.onclick = () => { if (!input.value) { say(r, 'enter a value, or use Clear to remove it', 'err'); return; } send({key: s.key, value: input.value}); };
  clear.onclick = () => send({key: s.key, clear: true});
  return card;
}
async function load() {
  try {
    const res = await fetch('/api/settings', {cache: 'no-store'});
    const j = await res.json();
    if (!j.ok) throw new Error(j.error || 'error');
    writable = !!j.env_file.writable;
    const b = $('envstate');
    b.textContent = j.env_file.message;
    b.className = 'banner ' + (writable ? 'b-info' : 'b-bad');
    const g = $('rows'); g.replaceChildren();
    for (const s of j.settings) { const c = build(s); g.append(c); }
    for (const k in rows) rows[k].save.disabled = rows[k].clear.disabled = !writable;
  } catch (e) {
    const b = $('envstate'); b.textContent = 'could not load: ' + e.message; b.className = 'banner b-bad';
  }
}
load();
</script>
</body></html>
"""
