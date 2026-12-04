"""prompt_paid: the opt-in paid Sonnet fallback for prompt jobs (prompt_jobs.py / prompt-json-runner.py), 2026-12-02.

Every AI call goes through the queue; apps never hold an Anthropic key. A job may ask for "fallback": "sonnet". The
runner always tries the local model first and makes ONE paid Messages API call only when the local answer is unusable
(not ok, a "required" key missing, or an "escalate_if" value matched). Only apps the owner listed in PROMPT_PAID_APPS
(comma list, default empty) may ask. Privacy: the text leaves the house on an escalation, so the app must strip names,
street addresses and emails before it sends, exactly as for the local lane.

Safety rails
  model     the QUEUE picks it (apps only say "paid"): MODEL below by default; PROMPT_PAID_MODEL may only name an id in
            PRICES. PROMPT_PAID_SHADOW_MODEL (same rule, unset = off) is also called with the identical request
            after a paid answer was used, for comparison only: its answer is never returned, only its short enum value
            for the escalate_if key is kept (shadow-compare.tsv, result.json "shadow"). A name with "fable" or
            "opus" (or anything else) raises ModelRefused at import: the paid lane never runs a bigger model.
  key       the 0600 file PROMPT_PAID_KEY_FILE (default ~/.config/ollama-queue/anthropic-key, written by the container
            entrypoint from ANTHROPIC_API_KEY) or the ANTHROPIC_API_KEY env. Never logged, never in task.json/result.json.
            No key = no paid call, escalation "off".
  caps      PROMPT_PAID_DAILY_USD (default 2.00) and PROMPT_PAID_MONTHLY_USD (default 15.00), UTC days and months, from
            the ledger <QEL_DIR or ~/.ollama-dispatch>/paid-burn.tsv (0600): utc time, job id, app, in tokens, out tokens,
            usd. A cap that is set but not a finite number >= 0 is 0 (fail closed). Before a call, spent + worst case
            (input chars/3 tokens + max_tokens, at the list price) must stay under both caps, else no call ("capped").
            Every attempt is booked: the actual usage when the API answered (also a max_tokens cut-off, which is a
            failed answer; an answer without usage keeps the worst case, with an alert), the worst case for any attempt
            that may have been billed (any
            HTTP answer except 400/401/403, a timeout, a cut connection, an unreadable answer). A 400 books nothing and
            ends with reason bad_request (error type only, never the body) plus one operator alert. A file lock is held
            from the check to the booking, so two runners cannot both pass the check. A per-job "started" marker is
            written before the first attempt; a rerun that finds it never calls again (requeued_after_paid_call). Apart
            from a failed first booking (nothing sent), only the runner clears it, after result.json is written; a runner that finds a result.json whose paid step
            ran (used or failed) returns it without running again.
  models    exact ids only (PRICES); anything else raises ModelRefused. Request: no temperature, thinking per model.
  logs      ids, sizes, token counts, cost and codes only; never prompt text, answer text or the key.
"""
import fcntl
import http.client
import json
import math
import os
import re
import signal
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

try:    # the live settings file (QUEUE_ENV_FILE, written by the Settings page); without it the plain environment
    import queue_config as _QC
except ImportError:  # pragma: no cover - queue_config sits next to this file in every install
    _QC = None

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"
MODEL = "claude-sonnet-5-5"
TIMEOUT_S = 60
MAX_OUT = 1024
CHARS_PER_TOKEN = 3
# Exact-id table, from the claude-api reference (2026-12-02): (USD per million in, USD per million out, thinking setting).
# Sonnet 5.5 400s on thinking "disabled" (use between_tools), Sonnet 5 / Haiku 5.5 accept "disabled", the 4.x models think
# only when asked, so they get no field. Sonnet 5.5, Sonnet 5 and Haiku 5.5 400 on a non-default temperature: never sent.
PRICES = {
    "claude-sonnet-5-5": (2.0, 10.0, {"type": "between_tools"}),
    "claude-sonnet-5": (2.0, 10.0, {"type": "disabled"}),
    "claude-sonnet-4-6": (3.0, 15.0, None),
    "claude-haiku-5-5": (0.10, 0.50, {"type": "disabled"}),   # beyond 100K prompt tokens: 0.50 / 2.50 (see price())
    "claude-haiku-4-5": (1.0, 5.0, None),
}
HAIKU55_BIG = (0.50, 2.50)
HAIKU55_BIG_TOKENS = 100_000
DAILY_DEFAULT = 2.00
MONTHLY_DEFAULT = 15.00
LEDGER = "paid-burn.tsv"
KEY_FILE_DEFAULT = "~/.config/ollama-queue/anthropic-key"


class ModelRefused(ValueError):
    pass


def _check_model(name, var):
    if name not in PRICES:
        raise ModelRefused("%s must be one of the priced sonnet/haiku ids" % var)
    return name


def _setting(name, env=None):
    """A setting: from the given mapping, else the settings file (QUEUE_ENV_FILE) then the environment."""
    if env is not None:
        return env.get(name)
    return _QC.env_setting(name) if _QC else os.environ.get(name)


def pick_model(env=None):
    return _check_model((_setting("PROMPT_PAID_MODEL", env) or "").strip() or MODEL, "PROMPT_PAID_MODEL")


def pick_shadow(env=None):
    n = (_setting("PROMPT_PAID_SHADOW_MODEL", env) or "").strip()
    return _check_model(n, "PROMPT_PAID_SHADOW_MODEL") if n else ""


CONFIGURED_MODEL = pick_model()     # refuses at import
SHADOW_MODEL = pick_shadow()        # "" = off; refuses at import
COMPARE = "shadow-compare.tsv"
VALUE_MAX = 24
VALUE_RE = re.compile(r"[A-Za-z0-9_.-]{1,24}")
STARTED_DIR = "paid-started"


def price(model, tin=0):
    if model not in PRICES:
        raise ModelRefused("no price for model %r" % model)
    if model == "claude-haiku-5-5" and tin > HAIKU55_BIG_TOKENS:
        return HAIKU55_BIG
    return PRICES[model][:2]


def usd(model, tin, tout):
    pi, po = price(model, tin)
    return round((tin * pi + tout * po) / 1e6, 6)


def allowed_apps():
    return {a.strip() for a in (_setting("PROMPT_PAID_APPS") or "").split(",") if a.strip()}


def _float_env(name, default):
    """A cap from the env: unset or empty = default; set but unparsable, negative or not finite = 0 (fail closed: no
    paid call until the setting is fixed)."""
    raw = (_setting(name) or "").strip()
    if not raw:
        return default
    try:
        v = float(raw)
    except ValueError:
        return 0.0
    return v if math.isfinite(v) and v >= 0 else 0.0


def caps():
    return _float_env("PROMPT_PAID_DAILY_USD", DAILY_DEFAULT), _float_env("PROMPT_PAID_MONTHLY_USD", MONTHLY_DEFAULT)


def ledger_dir():
    return Path(os.environ.get("QEL_DIR") or Path.home() / ".ollama-dispatch").expanduser()


def read_key():
    """The API key, or "" (never raises, never logs). Order: an ANTHROPIC_API_KEY line in the settings file (QUEUE_ENV_FILE,
    what the Settings page writes; present but empty = no key, whatever the key file or the environment say), then the 0600
    key file, then the environment. A key file readable by group/other is refused."""
    try:
        d, unreadable = _QC.env_file_read() if _QC else ({}, False)
    except Exception:  # noqa: BLE001
        d, unreadable = {}, True
    if "ANTHROPIC_API_KEY" in d:
        return (d["ANTHROPIC_API_KEY"] or "").strip()
    if unreadable:   # the settings file exists but cannot be read: a Clear may be in it, fail closed
        return ""
    f = (os.environ.get("PROMPT_PAID_KEY_FILE") or "").strip() or KEY_FILE_DEFAULT
    try:
        p = Path(f).expanduser()
        if p.exists() and (p.stat().st_mode & 0o077) == 0:
            k = p.read_text().strip()
            if k:
                return k
        elif p.exists():
            return ""
    except OSError:
        pass
    return (os.environ.get("ANTHROPIC_API_KEY") or "").strip()


class LedgerError(Exception):
    """The ledger file exists but cannot be read or parsed: the cap cannot be checked, so no paid call is made."""


def _rows(path, strict=False):
    """The ledger rows. strict (the cap check): a missing file is no rows, but a file that exists and cannot be read or
    parsed raises LedgerError (fail closed). Not strict (reports): unreadable or bad rows are skipped."""
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as e:       # ValueError: undecodable bytes
        if strict:
            raise LedgerError(type(e).__name__) from None
        return []
    if strict and path_text_torn(path):
        raise LedgerError("torn tail")
    out = []
    for ln in lines:
        c = ln.split("\t")
        try:
            if len(c) < 6:
                raise ValueError("short row")
            datetime.strptime(c[0], "%Y-%m-%dT%H:%M:%SZ")
            v = float(c[5])
            if not math.isfinite(v) or v < 0:
                raise ValueError("bad cost")
            out.append((c[0], v, c[6] if len(c) > 6 else ""))
        except ValueError:
            if strict and ln.strip():
                raise LedgerError("bad row") from None
    return out


def path_text_torn(path):
    """True when the ledger is non-empty and does not end in a newline (a write was cut off inside the last row)."""
    try:
        with open(str(path), "rb") as f:
            f.seek(0, 2)
            if f.tell() == 0:
                return False
            f.seek(-1, 2)
            return f.read(1) != b"\n"
    except OSError:
        return False


def totals(path, now=None, strict=False):
    """-> (day_usd, month_usd, calls_today, calls_month) for the UTC day and month of `now`."""
    now = now or datetime.now(timezone.utc)
    day, month = now.strftime("%Y-%m-%d"), now.strftime("%Y-%m")
    d = m = 0.0
    cd = cm = 0
    for ts, v, _m in _rows(path, strict):
        if ts.startswith(month):
            m += v
            cm += 1
            if ts.startswith(day):
                d += v
                cd += 1
    return round(d, 6), round(m, 6), cd, cm


def burn(base_dir=None, now=None):
    d = Path(base_dir) if base_dir else ledger_dir()
    now = now or datetime.now(timezone.utc)
    dd, mm, cd, cm = totals(d / LEDGER, now)
    dc, mc = caps()
    month = now.strftime("%Y-%m")
    per = {}
    for ts, v, m in _rows(d / LEDGER):
        if ts.startswith(month):
            per[m or "unknown"] = round(per.get(m or "unknown", 0.0) + v, 6)
    agree = total = 0
    try:
        for ln in (d / COMPARE).read_text().splitlines():
            c = ln.split("\t")
            if len(c) >= 8 and c[0].startswith(month):
                total += 1
                agree += c[7] == "1"
    except OSError:
        pass
    return {"day_usd": dd, "month_usd": mm, "day_cap": dc, "month_cap": mc, "calls_today": cd, "calls_month": cm,
            "month_usd_by_model": per, "shadow_agree": agree, "shadow_total": total,
            "shadow_agree_rate": round(agree / total, 3) if total else None}


def short_value(v):
    """What may be kept of an answer value: a bool, number, null, or a token matching VALUE_RE; anything else "<text>"."""
    if v is None or isinstance(v, (bool, int, float)):
        return v
    return v if isinstance(v, str) and VALUE_RE.fullmatch(v) else "<text>"


def value_cell(v):
    return v if isinstance(v, str) else json.dumps(v)


def record_compare(jid, app, pmodel, pvalue, smodel, svalue, agrees, base_dir=None, now=None):
    d = Path(base_dir) if base_dir else ledger_dir()
    now = now or datetime.now(timezone.utc)
    fd = os.open(str(d / COMPARE), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write("%s\t%s\t%s\t%s\t%s\t%s\t%s\t%d\n" % (
            now.strftime("%Y-%m-%dT%H:%M:%SZ"), jid, app, pmodel, value_cell(pvalue), smodel, value_cell(svalue),
            1 if agrees else 0))


def _line(now, jid, app, tin, tout, cost, model, role, reserved=False):
    return "%s\t%s\t%s\t%d\t%d\t%.6f\t%s\t%s%s\n" % (
        now.strftime("%Y-%m-%dT%H:%M:%SZ"), jid, app, tin, tout, cost, model, role, "\tR" if reserved else "")


def _book(path, jid, app, tin, tout, cost, now, model="", role="primary", reserved=False):
    """Append one ledger row (raises OSError when it cannot be written durably). reserved: the worst-case row written
    BEFORE a call; _settle replaces it with the real cost afterwards."""
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write(_line(now, jid, app, tin, tout, cost, model, role, reserved))
        f.flush()
        os.fsync(f.fileno())
    os.chmod(str(path), 0o600)


def _settle(path, jid, role, new_line):
    """Replace the last reservation row of (jid, role) by new_line (None = drop it). The caller holds the lock. Any
    failure leaves the worst-case reservation in place (it only over-counts). -> True when settled."""
    try:
        lines = path.read_text().splitlines(keepends=True)
        for i in range(len(lines) - 1, -1, -1):
            c = lines[i].rstrip("\n").split("\t")
            if len(c) > 8 and c[8] == "R" and c[1] == jid and c[7] == role:
                if new_line is None:
                    del lines[i]
                else:
                    lines[i] = new_line
                break
        else:
            return False
        tmp = path.with_name(path.name + ".tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write("".join(lines))
            f.flush()
            os.fsync(f.fileno())
        os.replace(str(tmp), str(path))
        return True
    except (OSError, ValueError):
        return False


def _usage(d):
    """(input_tokens, output_tokens) from an answer, or (None, None) when the usage block is missing or not two
    non-negative ints: the caller then keeps the worst case booked."""
    u = d.get("usage")
    if isinstance(u, dict):
        ti, to = u.get("input_tokens"), u.get("output_tokens")
        if all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in (ti, to)):
            return ti, to
    return None, None


def _call(opener, key, model, system, text, max_tokens):
    """One Messages API request. -> (text, tin, tout, stop_reason); tin/tout None when the answer has no usable usage.
    Raises urllib.error.HTTPError / URLError / OSError / http.client.HTTPException / ValueError. No temperature (400 on
    the 5.x models); thinking per the PRICES table."""
    body = {"model": model, "max_tokens": max_tokens, "system": system, "messages": [{"role": "user", "content": text}]}
    if PRICES[model][2]:
        body["thinking"] = dict(PRICES[model][2])
    req = urllib.request.Request(API_URL, data=json.dumps(body).encode(), method="POST", headers={
        "content-type": "application/json", "x-api-key": key, "anthropic-version": API_VERSION})
    with opener(req, timeout=TIMEOUT_S) as r:
        d = json.loads(r.read())
    if not isinstance(d, dict):
        raise ValueError("bad response")
    parts = [b.get("text", "") for b in d.get("content") or [] if isinstance(b, dict) and b.get("type") == "text"]
    tin, tout = _usage(d)
    return "".join(parts), tin, tout, str(d.get("stop_reason") or "")


def _call_guarded(opener, key, model, system, text, mt):
    """_call, but a SIGTERM while the request is in flight exits 143 at once. The worst-case reservation row is already
    in the ledger and the started marker stays, so nothing is unbooked and a requeue makes no second call. The previous
    handler is always restored."""
    def on_term(signum, frame):
        raise SystemExit(143)
    try:
        old = signal.signal(signal.SIGTERM, on_term)
    except ValueError:                  # not the main thread: no handler
        return _call(opener, key, model, system, text, mt)
    try:
        return _call(opener, key, model, system, text, mt)
    finally:
        signal.signal(signal.SIGTERM, old)


def _error_type(e):
    """The API's error.type of an HTTPError (a short lowercase token), never the body. "unknown" if absent."""
    try:
        t = json.loads(e.read())["error"]["type"]
        return t if isinstance(t, str) and re.match(r"^[a-z_]{1,40}$", t) else "unknown"
    except Exception:  # noqa: BLE001 - any unreadable body is just "unknown"
        return "unknown"


def _notify(title, msg, key):
    """Best-effort operator alert through notify-operator.py (deduped by key); never raises."""
    try:
        script = Path(__file__).resolve().parent / "notify-operator.py"
        if script.exists():
            subprocess.run([sys.executable, str(script), title, msg, "--dedupe-key", key, "--dedupe-s", "3600"],
                           timeout=20, capture_output=True)
    except Exception:  # noqa: BLE001
        pass


def _one(opener, key, model, role, jid, app, system, text, mt, wc_in, led, now, log, alert, marker):
    """Cap check + call + booking for ONE model; the caller holds the lock. -> (state, answer_text, reason).
    Every attempt is booked: the actual usage when the API answered, the worst case when it may have billed us."""
    worst = usd(model, wc_in, mt)
    dcap, mcap = caps()

    def over():
        sd, sm, _, _ = totals(led, now, strict=True)
        return sd + worst > dcap or sm + worst > mcap, sd, sm

    def unreadable(e, what):
        log("%s: %s paid call %s (ledger unreadable: %s), failing closed" % (jid, role, what, e))
        alert("paid ledger unreadable", "%s: the paid-burn ledger cannot be read or parsed (%s); no paid calls until "
              "it is repaired" % (jid, e), "paid-ledger-unreadable")

    try:
        blocked, sd, sm = over()
    except LedgerError as e:
        unreadable(e, "capped")
        return "capped", None, "ledger_unreadable"
    if blocked:
        log("%s: %s paid call capped (worst %.4f usd, day %.4f/%.2f, month %.4f/%.2f)" % (
            jid, role, worst, sd, dcap, sm, mcap))
        return "capped", None, "capped"
    try:
        _mark_started(marker)
    except OSError as e:
        log("%s: %s no paid call: cannot write the started marker (%s)" % (jid, role, type(e).__name__))
        return "failed", None, "marker_failed"
    reason = "failed"
    for attempt in (1, 2):
        try:
            if attempt == 2 and over()[0]:
                log("%s: %s paid retry capped" % (jid, role))
                return "failed", None, reason
        except LedgerError as e:
            unreadable(e, "retry not made")
            return "failed", None, reason
        try:        # book the worst case BEFORE the call: no reservation row, no call
            _book(led, jid, app, wc_in, mt, worst, now, model, role, reserved=True)
        except OSError as e:
            log("%s: %s no paid call: cannot book the reservation (%s)" % (jid, role, type(e).__name__))
            alert("paid ledger not writable", "%s: the paid-burn ledger cannot be written (%s); no paid calls" % (
                jid, type(e).__name__), "paid-ledger-unwritable")
            # Only the primary's first attempt may clear the marker: then nothing was sent for this job. A retry (the
            # first attempt was sent) or the shadow (the primary was paid) must keep it until result.json is written,
            # or a requeue would pay again.
            if attempt == 1 and role == "primary":
                _clear_started(marker)      # nothing was sent
            return "failed", None, "ledger_write_failed"
        try:
            out, tin, tout, stop = _call_guarded(opener, key, model, system, text, mt)
        except urllib.error.HTTPError as e:
            if e.code == 400:
                et = _error_type(e)
                _settle(led, jid, role, None)       # a 400 is not billed
                log("%s: %s paid call refused (HTTP 400, %s)" % (jid, role, et))
                alert("paid call rejected", "%s: %s call to %s got bad_request (%s)" % (jid, role, model, et),
                      "paid-bad-request:" + model)
                return "failed", None, "bad_request"
            if e.code in (401, 403):
                _settle(led, jid, role, None)
                log("%s: %s paid call refused (HTTP %d)" % (jid, role, e.code))
                return "failed", None, "refused"
            log("%s: %s paid call %d failed (HTTP %d), booked worst case %.4f usd" % (jid, role, attempt, e.code, worst))
            reason = "http_%d" % e.code
            if e.code == 429 or e.code >= 500:
                continue
            break
        except (socket.timeout, TimeoutError, urllib.error.URLError, http.client.HTTPException, OSError) as e:
            log("%s: %s paid call %d failed (%s), booked worst case %.4f usd" % (jid, role, attempt, type(e).__name__, worst))
            reason = "network"
            continue
        except ValueError:
            log("%s: %s paid call %d: unreadable response, booked worst case %.4f usd" % (jid, role, attempt, worst))
            reason = "unreadable"
            break
        if tin is None:     # answered without usable usage: settle at the reserved worst case, never at $0
            tin, tout, cost = wc_in, mt, worst
            log("%s: %s paid answer has no usage, booked the worst case %.4f usd" % (jid, role, worst))
            alert("paid usage missing", "%s: the %s answer from %s had no usage; booked the worst case %.4f usd" % (
                jid, role, model, worst), "paid-usage-missing:" + model)
        else:
            cost = usd(model, tin, tout)
        if not _settle(led, jid, role, _line(now, jid, app, tin, tout, cost, model, role)):
            log("%s: %s could not settle the reservation, worst case stays booked" % (jid, role))
        log("%s: %s paid call ok (%s), %d tokens in, %d out, %.4f usd, stop %s" % (jid, role, model, tin, tout, cost, stop))
        if stop in ("max_tokens", "refusal"):
            return "failed", None, stop
        return "used", out, ""
    return "failed", None, reason


def _marker_path(d, jid):
    return d / STARTED_DIR / re.sub(r"[^A-Za-z0-9_.-]", "_", str(jid))[:80]


def _mark_started(marker):
    marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(str(marker), os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    dfd = os.open(str(marker.parent), os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _clear_started(marker):
    try:
        marker.unlink()
    except OSError:
        pass


def clear_started(base_dir, jid):
    """The caller's job: clear the job's started marker once its result is durably written."""
    _clear_started(_marker_path(Path(base_dir), jid))


def _shadow_ok(shadow_if, text):
    if shadow_if is None:
        return True
    try:
        return bool(shadow_if(text))
    except Exception:  # noqa: BLE001
        return False


def escalate(jid, app, system, text, max_tokens, base_dir=None, opener=None, now=None, log=None, shadow=True, alert=None,
             shadow_if=None):
    """One paid call (plus the optional shadow call after a used primary) under the cap lock.
    -> {"state": "used"|"capped"|"off"|"failed", "reason", "text", "model", "shadow_state", "shadow_text", "shadow_model"}.
    The texts are the models' answers; only "text" is ever returned to the app. A per-job "started" marker is written
    before the first attempt and left in place: the caller clears it (clear_started) only after result.json is written. A
    rerun that finds it makes no call and ends failed, reason requeued_after_paid_call. shadow_if(primary_text) -> bool
    is checked BEFORE the shadow call (None = always)."""
    r = {"state": "off", "reason": "", "text": None, "model": CONFIGURED_MODEL, "shadow_state": None, "shadow_text": None,
         "shadow_model": SHADOW_MODEL}
    log = log or (lambda m: None)
    alert = alert or _notify
    key = read_key()
    if not key:
        return r
    opener = opener or urllib.request.urlopen
    d = Path(base_dir) if base_dir else ledger_dir()
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    mt = max(64, min(int(max_tokens), MAX_OUT))
    wc_in = math.ceil(len((system + text).encode()) / CHARS_PER_TOKEN)
    led = d / LEDGER
    marker = _marker_path(d, jid)
    lockfd = os.open(str(d / (LEDGER + ".lock")), os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lockfd, fcntl.LOCK_EX)
        if marker.exists():
            log("%s: paid call already started before a requeue, not calling again" % jid)
            r["state"], r["reason"] = "failed", "requeued_after_paid_call"
            return r
        now = now or datetime.now(timezone.utc)
        r["state"], r["text"], r["reason"] = _one(
            opener, key, CONFIGURED_MODEL, "primary", jid, app, system, text, mt, wc_in, led, now, log, alert, marker)
        if r["state"] == "used" and shadow and SHADOW_MODEL and _shadow_ok(shadow_if, r["text"]):
            r["shadow_state"], r["shadow_text"], _ = _one(
                opener, key, SHADOW_MODEL, "shadow", jid, app, system, text, mt, wc_in, led, now, log, alert, marker)
        return r
    finally:
        os.close(lockfd)         # closing releases the flock
