#!/usr/bin/env python3
"""Report a claude-api run to the queue (POST /api/api-calls) so it shows on the queue page. Never blocks or fails the
run: a short timeout, and an event that cannot be sent goes to a spool that the next successful report sends first.
Only ids, names, model, money and token counts are sent -- never prompt or reply text (the wrapper hands over a
jq-reduced metadata object, not the run's output).
  claude_api_report.py start ID NAME MODEL BUDGET CAP MONTH_SPENT
  claude_api_report.py end   ID NAME MODEL BUDGET CAP MONTH_SPENT RC META_JSON
  claude_api_report.py admit ID NAME MODEL BUDGET CAP MONTH_SPENT   exit 0 admit, 75 wait, 3 refuse (why on stderr);
                             exit 0 with a note when the queue is down or answers an error (fail open)
  claude_api_report.py progress ID TURNS TOKENS TOOL_USES ELAPSED_S   numbers only, sent once, never spooled"""
import fcntl
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

TIMEOUT = 4
SPOOL_MAX = 500          # events kept while the queue is unreachable (oldest dropped)
FLUSH_MAX = 50           # spooled events sent per report
FLUSH_BUDGET_S = 6       # most an admission spends sending the spool first (best effort, never holds a run up)


def spool_path():
    return Path(os.environ.get("CLAUDE_API_STATE", str(Path.home() / ".local/state/claude-api"))) / "queue-spool.jsonl"


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and 0 <= f < 1e12 else None


def build_event(argv):
    """The event for argv (without the program name), or None when argv is malformed."""
    if len(argv) < 7 or argv[0] not in ("start", "end"):
        return None
    kind, cid, name, model, budget, cap, spent = argv[:7]
    ev = {"id": cid, "name": name, "model": model, "source": "claude-api", "state": "running"}
    for k, v in (("budget_usd", budget), ("cap_usd", cap), ("month_spent_usd", spent)):
        n = _num(v)
        if n is not None:
            ev[k] = n
    if kind == "start":
        return ev
    rc = argv[7] if len(argv) > 7 else "0"
    try:
        meta = json.loads(argv[8]) if len(argv) > 8 and argv[8] else {}
    except ValueError:
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    usage = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}
    for k, v in (("cost_usd", meta.get("cost")), ("duration_ms", meta.get("duration_ms")), ("turns", meta.get("num_turns")),
                 ("input_tokens", usage.get("input_tokens")), ("output_tokens", usage.get("output_tokens")),
                 ("cache_read_tokens", usage.get("cache_read_input_tokens")),
                 ("cache_write_tokens", usage.get("cache_creation_input_tokens"))):
        n = _num(v)
        if n is not None and not isinstance(v, bool):
            ev[k] = n
    n = _num(rc)
    if n is not None:
        ev["exit_code"] = n
    failed = str(rc) != "0" or meta.get("is_error") is True
    ev["state"] = "failed" if failed else "done"
    if failed:
        ev["error"] = str(meta.get("subtype") or "") if meta.get("is_error") else "exit code %s" % rc
        ev["error"] = ev["error"] or "the run reported an error"
    return ev


def _post(ev, base, headers):
    req = urllib.request.Request(base.rstrip("/") + "/api/api-calls", data=json.dumps(ev).encode(), method="POST",
                                 headers=dict(headers, **{"Content-Type": "application/json"}))
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return 200 <= r.status < 300


def _post_ok(ev, base, headers):
    """True when the queue took the event, or refused it for good (a 4xx other than auth/timeout/rate: resending can
    never succeed, so it must not hold up the spool). False when it should be tried again later."""
    try:
        return _post(ev, base, headers)
    except urllib.error.HTTPError as e:
        return 400 <= e.code < 500 and e.code not in (401, 403, 408, 429)
    except Exception:
        return False


def report(ev, base, headers, path=None):
    """Send the spool (oldest first, up to FLUSH_MAX) then ev. Whatever is not sent stays spooled. Returns sent count."""
    path = path or spool_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            pending = [json.loads(x) for x in path.read_text().splitlines() if x.strip()]
        except (OSError, ValueError):
            pending = []
        pending.append(ev)
        sent = 0
        for i, e in enumerate(pending):
            if sent >= FLUSH_MAX + 1 or not _post_ok(e, base, headers):
                break
            sent = i + 1
        rest = pending[sent:][-SPOOL_MAX:]
        tmp = path.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(e) + "\n" for e in rest))
        os.replace(tmp, path)
        return sent


def flush_spool(base, headers, path=None, budget_s=FLUSH_BUDGET_S):
    """Send what is spooled (oldest first) without adding an event; stops at the first failure or after budget_s.
    Best effort: a busy lock, an unreadable spool or an unreachable queue just means nothing is sent. Returns the
    sent count. Without this a spooled "end" (queue restarting when the run ended) would leave its run "running"
    on the queue, holding a slot, until some later report happened to flush it."""
    path = path or spool_path()
    end = time.monotonic() + budget_s
    try:
        if not path.exists() or not path.read_text().strip():
            return 0
        with open(path.with_suffix(".lock"), "a") as lk:
            while True:
                try:
                    fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= end:
                        return 0
                    time.sleep(0.2)
            try:
                pending = [json.loads(x) for x in path.read_text().splitlines() if x.strip()]
            except (OSError, ValueError):
                return 0
            sent = 0
            for e in pending[:FLUSH_MAX]:
                if time.monotonic() >= end or not _post_ok(e, base, headers):
                    break
                sent += 1
            if sent:
                tmp = path.with_suffix(".tmp")
                tmp.write_text("".join(json.dumps(e) + "\n" for e in pending[sent:][-SPOOL_MAX:]))
                os.replace(tmp, path)
            return sent
    except Exception:  # noqa: BLE001
        return 0


EXIT_WAIT, EXIT_REFUSE = 75, 3


def _target():
    try:
        import queue_config
        base, _ = queue_config.queue_api()
        return base, queue_config.queue_api_headers()
    except Exception:
        return os.environ.get("QUEUE_API") or "http://127.0.0.1:7684", {}


def admit(argv, base=None, headers=None):
    """Ask the queue whether this run may start. Exit code: 0 admit (or the queue cannot be asked: fail open),
    75 wait, 3 refuse. The reason goes to stderr."""
    if len(argv) < 6:
        print("claude_api_report admit: missing arguments (admitting anyway)", file=sys.stderr)
        return 0
    cid, name, model, budget, cap, spent = argv[:6]
    body = {"event": "admit", "id": cid, "name": name, "model": model}
    for k, v in (("budget_usd", budget), ("cap_usd", cap), ("month_spent_usd", spent)):
        n = _num(v)
        if n is not None:
            body[k] = n
    if base is None:
        base, headers = _target()
    flush_spool(base, headers or {})          # an "end" spooled while the queue was down must free its slot first
    try:
        req = urllib.request.Request(base.rstrip("/") + "/api/api-calls", data=json.dumps(body).encode(), method="POST",
                                     headers=dict(headers or {}, **{"Content-Type": "application/json"}))
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            ans = json.loads(r.read(65536).decode("utf-8", "replace"))
        decision = ans.get("decision") if isinstance(ans, dict) else None
        why = " ".join(str(ans.get("why") or "").split())[:200] if isinstance(ans, dict) else ""
    except Exception as e:  # noqa: BLE001 -- unreachable, HTTP error, bad JSON: the queue being down never stops work
        print("claude_api_report: queue admission unavailable (%s); going ahead" % type(e).__name__, file=sys.stderr)
        return 0
    if decision == "admit":
        return 0
    if decision == "wait":
        if why:
            print(why, file=sys.stderr)
        return EXIT_WAIT
    if decision == "refuse":
        print(why or "refused by the queue", file=sys.stderr)
        return EXIT_REFUSE
    print("claude_api_report: unexpected admission answer; going ahead", file=sys.stderr)
    return 0


def progress(argv, base=None, headers=None):
    """One progress event, numbers only. Sent once with a short timeout; a failure is dropped (never spooled)."""
    if len(argv) < 5:
        return 0
    ev = {"event": "progress", "id": argv[0]}
    for k, v in zip(("turns", "tokens", "tool_uses", "elapsed_s"), argv[1:5]):
        n = _num(v)
        if n is not None:
            ev[k] = n
    if base is None:
        base, headers = _target()
    try:
        _post(ev, base, headers or {})
    except Exception:  # noqa: BLE001
        pass
    return 0


def main(argv):
    if argv and argv[0] == "admit":
        return admit(argv[1:])
    if argv and argv[0] == "progress":
        return progress(argv[1:])
    ev = build_event(argv)
    if ev is None:
        print(__doc__, file=sys.stderr)
        return 0                      # a reporting mistake never fails the run
    try:
        import queue_config
        base, _ = queue_config.queue_api()
        headers = queue_config.queue_api_headers()
    except Exception:
        base, headers = os.environ.get("QUEUE_API") or "http://127.0.0.1:7684", {}
    try:
        report(ev, base, headers)
    except Exception as e:
        print("claude_api_report: %s" % type(e).__name__, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
