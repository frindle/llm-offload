"""Darkbloom Autopilot enrollment, as the ~/bin tools need to see it (Darkbloom 0.10.21).

Once a Mac is enrolled, Autopilot decides which models it loads: `darkbloom switch` is refused (rc 64),
`darkbloom start --model` rewrites Autopilot's selection, every request answers 503 while an Autopilot command
runs, and a load request on the local endpoint bypasses Autopilot. So no tool here may change what an enrolled
Mac serves or loads. This module is the one shared check (enrolled) plus the pause / resume wrappers the queue
lease uses (`darkbloom autopilot pause|resume`). Python 3.9 safe, stdlib only, no side effects on import.

enrolled(toml_path, state_path, now) -> True / False / None
  provider.toml: `[backend.model_autopilot] enabled = true` (a `private_only = true` there disables it).
  ~/.darkbloom/daemon-state.json: `autopilot_state.enabled`, `autopilot_phase` (off, waiting, shadow, active,
  transitioning, recovering, paused). Either one saying enrolled -> True. A file that exists but cannot be read or
  understood -> None (unknown). Both files missing -> False (no Darkbloom config on this Mac: nothing is enrolled).
  FAIL CLOSED: callers treat `enrolled(...) is not False` as enrolled for any action that changes models.
  A daemon-state.json older than STATE_STALE_S only counts as evidence FOR enrollment (a stopped daemon cannot say
  "not enrolled"); the toml then decides. An empty autopilot_state, `enabled: 1` or a stale "off" is no evidence of
  "not enrolled": with no usable provider.toml either, the answer is None.

Pause ownership: `pause` / `resume` only run the CLI; whoever calls them records whether the pause was theirs
(bloomgauge_control.autopilot_hold / autopilot_release) and never resumes a pause it did not make. Their detail is a
fixed code (scrub), never the CLI output.
"""
import json
import os
import re
import subprocess
import time
from pathlib import Path

try:  # Python 3.11+
    import tomllib as _tomllib
except ImportError:  # 3.9 / 3.10: the small line parser below
    _tomllib = None

REASON = "autopilot"          # the logged reason every skipped model change carries
STATE_STALE_S = 24 * 3600.0
LIVE_PHASES = ("waiting", "shadow", "active", "transitioning", "recovering", "paused")
PAUSE_TIMEOUT_S = 60

_MISSING = object()      # no such file
_NOEVID = object()       # a file that exists but holds no usable answer (empty, stale, no flag)


def default_toml_path():
    return Path(os.environ.get("DARKBLOOM_TOML") or Path.home() / ".config" / "darkbloom" / "provider.toml")


def default_state_path():
    return Path(os.environ.get("DARKBLOOM_DAEMON_JSON") or Path.home() / ".darkbloom" / "daemon-state.json")


def default_bin():
    return os.environ.get("DARKBLOOM_BIN") or str(Path.home() / ".darkbloom" / "bin" / "darkbloom")


_TRUE_WORDS = ("true", "1", "yes", "on")
_FALSE_WORDS = ("false", "0", "no", "off")


def _truthy(v):
    return v is True or (isinstance(v, str) and v.strip().lower() in _TRUE_WORDS)


def _falsy(v):
    return v is False or (isinstance(v, str) and v.strip().lower() in _FALSE_WORDS)


def _bool_word(s):
    s = s.strip().lower()
    if s == "true":
        return True
    if s == "false":
        return False
    return None


def _strip_comment(line):
    out, q = [], None
    for ch in line:
        if q:
            if ch == q:
                q = None
        elif ch in ("'", '"'):
            q = ch
        elif ch == "#":
            break
        out.append(ch)
    return "".join(out).strip()


def _norm_name(s):
    return re.sub(r"\s*\.\s*", ".", s.replace('"', "").replace("'", "").strip())


def _join_value(val, lines, i):
    """The full value of a key whose value may continue on later lines (an array or a triple-quoted string):
    -> (value text, next line index), or None when it is never closed (truncated file)."""
    for tq in ('"""', "\'\'\'"):
        if val.startswith(tq):
            rest = val[3:]
            if tq in rest:
                return val, i
            buf = [val]
            while i < len(lines):
                buf.append(lines[i])
                i += 1
                if tq in buf[-1]:
                    return "\n".join(buf), i
            return None
    if val.startswith("[") or val.startswith("{"):
        depth, q = 0, None
        buf = []
        cur = val
        while True:
            c = _strip_comment(cur)
            buf.append(c)
            for ch in c:
                if q:
                    if ch == q:
                        q = None
                elif ch in ("'", '"'):
                    q = ch
                elif ch in "[{":
                    depth += 1
                elif ch in "]}":
                    depth -= 1
            if depth <= 0 and q is None:
                return " ".join(buf), i
            if i >= len(lines):
                return None
            cur = lines[i]
            i += 1
    if val[:1] == '"' and not re.fullmatch(r'"(?:[^"\\]|\\.)*"', val):
        return None                                  # an unclosed or trailing-junk basic string
    if val[:1] == "'" and not re.fullmatch(r"'[^']*'", val):
        return None
    return val, i


def _inline_bools(val):
    """`{ enabled = true, private_only = false, ... }` -> {'enabled': bool|None, 'private_only': bool|None}, or None
    when a key we need is there but not exactly true/false, repeated, or the table is not a flat one-liner."""
    if not (val.startswith("{") and val.endswith("}")):
        return None
    out, seen = {"enabled": None, "private_only": None}, set()
    for part in re.split(r",(?![^\[{(]*[\]})])", val[1:-1]):
        part = part.strip()
        if not part:
            continue
        m = re.match(r"^([A-Za-z0-9_\"' -]+?)\s*=\s*(.*)$", part)
        if not m:
            return None
        k = _norm_name(m.group(1))
        if k in out:
            if k in seen:
                return None
            seen.add(k)
            b = _bool_word(m.group(2))
            if b is None:
                return None
            out[k] = b
    return out


_TARGET = "backend.model_autopilot"


def _parse_fallback(text):
    """-> {'enabled': bool|None, 'private_only': bool|None} for [backend.model_autopilot], without tomllib (Python
    3.9 / 3.10), or None when that cannot be told with certainty: a header or line that does not parse (a corrupt or
    truncated file), a value for either key that is not exactly true / false, a key or table given twice, a
    multi-line value that never closes, an array-of-tables or a root inline table that could hide the table.
    None is "unknown" to enrolled(), never "not enrolled"."""
    vals = {"enabled": None, "private_only": None}
    seen, tables = set(), set()
    section = ""
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        ln = _strip_comment(lines[i])
        i += 1
        if not ln:
            continue
        if ln.startswith("[["):
            m = re.match(r"^\[\[\s*([^\[\]]+?)\s*\]\]$", ln)
            if not m:
                return None
            name = _norm_name(m.group(1))
            if name == "backend" or name == _TARGET or name.startswith(_TARGET + "."):
                return None
            section = "[[" + name + "]]"
            continue
        if ln.startswith("["):
            m = re.match(r"^\[\s*([^\[\]]+?)\s*\]$", ln)
            if not m:
                return None
            section = _norm_name(m.group(1))
            if section in tables:
                return None
            tables.add(section)
            continue
        kv = re.match(r"^([A-Za-z0-9_.\"' -]+?)\s*=\s*(.*)$", ln)
        if not kv:
            return None
        key = _norm_name(kv.group(1))
        joined = _join_value(kv.group(2).strip(), lines, i)
        if joined is None:
            return None
        val, i = joined
        full = (section + "." + key) if section else key
        if full in (_TARGET + ".enabled", _TARGET + ".private_only"):
            name = full.rsplit(".", 1)[1]
            b = _bool_word(val)
            if b is None or name in seen:
                return None
            seen.add(name)
            vals[name] = b
        elif full == _TARGET:                       # backend.model_autopilot = { ... }
            if _TARGET in tables or seen:
                return None
            tables.add(_TARGET)
            ib = _inline_bools(val)
            if ib is None:
                return None
            for name, b in ib.items():
                if b is not None:
                    seen.add(name)
                    vals[name] = b
        elif full == "backend" and "model_autopilot" in val:
            return None                              # a root inline table that holds the table: not read here
    return vals


def _toml_enrolled(path):
    """-> True / False / None (unreadable or not understood) / _MISSING (no such file)."""
    p = Path(path)
    if not p.exists():
        return _MISSING
    try:
        text = p.read_text()
    except (OSError, UnicodeError):
        return None
    try:
        if _tomllib is not None:
            ap = ((_tomllib.loads(text).get("backend") or {}).get("model_autopilot")) or {}
            if not isinstance(ap, dict):
                return None
            enabled, private = ap.get("enabled"), ap.get("private_only")
        else:
            v = _parse_fallback(text)
            if v is None:
                return None
            enabled, private = v["enabled"], v["private_only"]
    except Exception:  # noqa: BLE001 - a toml we cannot parse is unknown, never "not enrolled"
        return None
    if private is not None and not isinstance(private, bool):
        return None
    if enabled is not None and not isinstance(enabled, bool):
        return None
    return bool(enabled) and not bool(private)


def _load_state(path):
    """-> (dict | _MISSING | None) of daemon-state.json."""
    p = Path(path)
    if not p.exists():
        return _MISSING
    try:
        d = json.loads(p.read_text())
    except (OSError, UnicodeError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def _phase_of(d):
    ap = d.get("autopilot_state") if isinstance(d.get("autopilot_state"), dict) else {}
    for src, key in ((d, "autopilot_phase"), (ap, "autopilot_phase"), (ap, "phase")):
        v = src.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip().lower()
    return None


def phase(state_path=None):
    """The Autopilot phase from daemon-state.json (off, waiting, shadow, active, transitioning, recovering,
    paused), or None when unreadable / absent."""
    d = _load_state(state_path or default_state_path())
    if d is _MISSING or d is None:
        return None
    return _phase_of(d)


def _state_enrolled(path, now, stale_s):
    """-> True / False / None (unknown) / _MISSING (no file) / _NOEVID (a file with no usable answer) from
    daemon-state.json. False only on explicit "off" evidence (phase off, or enabled a real false) in a file that is
    not stale; an empty autopilot_state, a stale file or no flag at all is _NOEVID, never False."""
    d = _load_state(path)
    if d is _MISSING or d is None:
        return d
    ap = d.get("autopilot_state")
    if ap is not None and not isinstance(ap, dict):
        return None
    ph = _phase_of(d)
    enabled = ap.get("enabled") if isinstance(ap, dict) else None
    if enabled is not None and not (_truthy(enabled) or _falsy(enabled)):
        return None                                  # enabled: 1, "maybe", [] ...: not a flag we can trust either way
    if _truthy(enabled) or ph in LIVE_PHASES:
        return True
    if ph is not None and ph != "off":
        return None                                  # a phase we do not know: unknown, not "off"
    if ph != "off" and not _falsy(enabled):
        return _NOEVID                               # nothing says off: no evidence either way
    try:
        stale = now - os.stat(str(path)).st_mtime > stale_s
    except OSError:
        stale = True
    return _NOEVID if stale else False               # a stopped daemon cannot say "not enrolled"


def enrolled(toml_path=None, state_path=None, now=None, stale_s=STATE_STALE_S):
    """True when this Mac is enrolled in Autopilot, False when it is not, None when that cannot be told.
    Treat anything but False as enrolled for an action that changes models (fail closed)."""
    now = time.time() if now is None else now
    t = _toml_enrolled(toml_path or default_toml_path())
    s = _state_enrolled(state_path or default_state_path(), now, stale_s)
    if t is True or s is True:
        return True
    if t is None or s is None:
        return None
    if t is _MISSING and s is _NOEVID:
        return None                                  # no toml and a state file that cannot say "off": unknown
    return False


def blocks_model_changes(toml_path=None, state_path=None, now=None):
    """True when a tool must not change what Darkbloom serves or loads (enrolled or unknown)."""
    return enrolled(toml_path, state_path, now) is not False


def scrub(detail):
    """A short fixed code for a CLI outcome, safe to store or log (no output text, no paths, no names): one of
    ok, timeout, exit <n>, oserror, error. Anything else becomes error."""
    d = str(detail or "").strip()
    if d in ("ok", "timeout", "oserror", "error"):
        return d
    m = re.fullmatch(r"exit (-?\d{1,3})", d)
    return d if m else "error"


def _run_cli(sub, run=None, darkbloom=None, timeout=PAUSE_TIMEOUT_S):
    """-> (ok, code): code is scrub()'s fixed vocabulary only; the CLI's own output is never kept."""
    argv = [darkbloom or default_bin(), "autopilot", sub]     # an argv list; never --force, never a shell
    try:
        p = (run or subprocess.run)(argv, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "timeout"
    except (OSError, ValueError):
        return False, "oserror"
    except Exception:  # noqa: BLE001
        return False, "error"
    rc = getattr(p, "returncode", None)
    if rc == 0:
        return True, "ok"
    return False, scrub("exit %s" % rc) if isinstance(rc, int) else "error"


def pause(run=None, darkbloom=None, timeout=PAUSE_TIMEOUT_S):
    """`darkbloom autopilot pause` -> (ok, code). Blocks new demand-based changes, keeps ready models."""
    return _run_cli("pause", run, darkbloom, timeout)


def resume(run=None, darkbloom=None, timeout=PAUSE_TIMEOUT_S):
    """`darkbloom autopilot resume` -> (ok, code). Undoes pause."""
    return _run_cli("resume", run, darkbloom, timeout)
