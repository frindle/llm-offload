#!/usr/bin/env python3
"""digest_stats: a "Last 24 hours" section for the daily error digest email (read-only InfluxDB, stdlib only).

Reads the last 24 h of a few measurements and posts up to 10 plain lines as app "stats" through digest_lines.handle
(in this process, like docker_update_watch.py). A line whose data is missing is left out; any Influx or post error
is logged as one line and the run still exits 0 (fail open: the digest must build without it).

Env (same names the queue's Influx writers use; the token is never printed or logged):
  BLOOM_INFLUX_URL, BLOOM_INFLUX_ORG (home), BLOOM_INFLUX_BUCKET (metrics)
  INFLUX_READ_TOKEN, else BLOOM_INFLUX_TOKEN, else (Mac only) Keychain service influxdb-home
Usage: digest_stats.py [--dry-run] [--day YYYY-MM-DD]     (--dry-run prints the lines, posts nothing)
"""
import csv
import datetime as dt
import io
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

APP = "stats"
TOK_ENVS = ("INFLUX_READ_TOKEN", "BLOOM_INFLUX_TOKEN")
NAMES = {"M4 Max 64GB": "Ingen", "Mac Studio M5 Ultra": "Isla Nublar", "Mac Studio (lease)": "Isla Sorna", "studio": "Ingen"}


def token(env=None):
    env = os.environ if env is None else env
    for k in TOK_ENVS:
        if (env.get(k) or "").strip():
            return env[k].strip()
    try:
        r = subprocess.run(["security", "find-generic-password", "-w", "-s", "influxdb-home"],
                           capture_output=True, text=True, timeout=10)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def query(flux, env=None, opener=None):
    """Flux -> [row dict]. Raises on any transport or HTTP error (callers catch)."""
    env = os.environ if env is None else env
    url = (env.get("BLOOM_INFLUX_URL") or "").rstrip("/")
    tok = token(env)
    if not url or not tok:
        raise RuntimeError("no influx url or token")
    req = urllib.request.Request("%s/api/v2/query?org=%s" % (url, env.get("BLOOM_INFLUX_ORG") or "home"),
                                data=flux.encode(), method="POST",
                                headers={"Authorization": "Token " + tok, "Content-Type": "application/vnd.flux",
                                         "Accept": "application/csv"})
    with (opener or urllib.request.urlopen)(req, timeout=30) as r:
        return parse_csv(r.read().decode())


def parse_csv(text):
    """Annotated Flux CSV (several tables, repeated headers) -> list of {column: value}."""
    rows, head = [], None
    for r in csv.reader(io.StringIO(text)):
        if not r or r[0].startswith("#"):
            continue
        if r[1:2] == ["result"]:
            head = r
        elif head and len(r) == len(head):
            rows.append(dict(zip(head, r)))
    return rows


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def bucket():
    return 'from(bucket:"%s")' % (os.environ.get("BLOOM_INFLUX_BUCKET") or "metrics")


def _sum_by(rows, tag):
    out = {}
    for r in rows:
        v = num(r.get("_value"))
        if v is not None:
            out[r.get(tag, "")] = out.get(r.get(tag, ""), 0.0) + v
    return out


def _mach(n):
    return NAMES.get(n, n)


def gb(b):
    return "%.1f GB" % (b / 1e9)


def money(x):
    return "$%.2f" % x


def tokens(n):
    return "%.1fM" % (n / 1e6) if n >= 1e6 else "%.0fk" % (n / 1e3) if n >= 1e3 else "%d" % n


def line_network(q):
    rows = q(bucket() + '|>range(start:-24h)|>filter(fn:(r)=>r._measurement=="unraid_net" and r.iface=="br0" '
             'and (r._field=="rx_bytes" or r._field=="tx_bytes"))|>group(columns:["_field","host"])'
             '|>difference(nonNegative:true)|>group(columns:["_field"])|>sum()')
    s = _sum_by(rows, "_field")
    if "rx_bytes" in s and "tx_bytes" in s:
        return "Unraid network traffic, home network and internet together: %s in, %s out" % (gb(s["rx_bytes"]), gb(s["tx_bytes"]))


def line_plex(q):
    rows = q(bucket() + '|>range(start:-24h)|>filter(fn:(r)=>r._measurement=="media_sync" and r._field=="landed")'
             '|>group(columns:["app"])|>sum()')
    s = _sum_by(rows, "app")
    if s.get("sonarr") is not None or s.get("radarr") is not None:
        return "Plex: %d new episodes, %d new movies" % (s.get("sonarr", 0), s.get("radarr", 0))


def _bloom(q):
    return q(bucket() + '|>range(start:-24h)|>filter(fn:(r)=>r._measurement=="bloom_earned" and '
             '(r._field=="usd" or r._field=="tokens" or r._field=="count"))'
             '|>group(columns:["_field","machine","kind"])|>sum()')


def line_bloom(rows):
    per = {}
    for r in rows:
        v = num(r.get("_value"))
        if v is not None and r.get("_field") == "usd":
            m = _mach(r.get("machine", ""))
            per[m] = per.get(m, 0.0) + v
    if not per:
        return []
    out = ["Darkbloom earned %s in 24 h: %s" % (money(sum(per.values())),
                                                 ", ".join("%s %s" % (m, money(v)) for m, v in sorted(per.items())))]
    tk = sum(num(r["_value"]) or 0 for r in rows if r.get("_field") == "tokens")
    if tk:
        out.append("Darkbloom generated %s tokens in 24 h" % tokens(tk))
    sb = [r for r in rows if r.get("kind") == "sandbox"]
    if sb:
        n = sum(num(r["_value"]) or 0 for r in sb if r.get("_field") == "count")
        d = sum(num(r["_value"]) or 0 for r in sb if r.get("_field") == "usd")
        out.append("Darkbloom Sandbox: %d runs, %s" % (n, money(d)))
    return out


def line_queue(q):
    rows = q(bucket() + '|>range(start:-24h)|>filter(fn:(r)=>r._measurement=="local_llm_job" and '
             '(r._field=="completion_tokens" or r._field=="ok"))|>group(columns:["_field"])|>count()')
    jobs = [num(r["_value"]) for r in rows if r.get("_field") == "ok"]
    if not jobs or not jobs[0]:
        return None
    t = q(bucket() + '|>range(start:-24h)|>filter(fn:(r)=>r._measurement=="local_llm_job" and '
          'r._field=="completion_tokens")|>group()|>sum()')
    tk = num(t[0]["_value"]) if t else None
    return "Local AI queue: %d jobs finished%s" % (jobs[0], ", %s tokens generated" % tokens(tk) if tk else "")


def line_array(q):
    rows = q(bucket() + '|>range(start:-1h)|>filter(fn:(r)=>r._measurement=="unraid_disk" and r.role=="data" '
             'and (r._field=="fs_free_kb" or r._field=="fs_size_kb"))|>last()|>group(columns:["_field"])|>sum()')
    s = _sum_by(rows, "_field")
    if s.get("fs_free_kb") and s.get("fs_size_kb"):
        return "Array free space: %.1f TB of %.1f TB" % (s["fs_free_kb"] / 1e9, s["fs_size_kb"] / 1e9)


POLLER_CFG = Path.home() / ".ollama-dispatch/issue-poller/config.json"
GH = subprocess.run


def line_fix_lane(q):
    """Open issues the local fix lane gave up on (label local-failed). None -> no line: the owner hears only when some are left."""
    owner = json.loads(POLLER_CFG.read_text())["owner"]
    r = GH(["gh", "search", "issues", "--owner", owner, "--label", "local-failed", "--state", "open", "--json", "number",
            "--limit", "100"], capture_output=True, text=True, timeout=30, check=True)
    n = len(json.loads(r.stdout or "[]"))
    if n:
        return "Fix lane: %d issue%s the local models could not fix" % (n, "" if n == 1 else "s")


def build(q=None, log=print):
    """-> up to 10 lines. Each source fails alone: an Influx error drops that line and logs its type."""
    q = q or query
    out = []

    def run(fn):
        try:
            r = fn(q)
        except Exception as e:  # noqa: BLE001 - fail open; the text of an error may carry a URL
            log("digest-stats: %s failed (%s)" % (fn.__name__, type(e).__name__))
            return
        out.extend(r if isinstance(r, list) else [r] if r else [])

    run(line_network)
    run(line_plex)
    try:
        bl = line_bloom(_bloom(q))
        out.extend(bl)
    except Exception as e:  # noqa: BLE001
        log("digest-stats: bloom failed (%s)" % type(e).__name__)
    run(line_queue)
    run(line_array)
    run(line_fix_lane)
    return out[:10]


def post(lines, day, handle=None, tok=None):
    import digest_lines
    tok = tok if tok is not None else digest_lines.token()
    handle = handle or digest_lines.handle
    body = json.dumps({"app": APP, "day": day, "lines": lines, "needs_you": False}).encode()
    return handle("POST", digest_lines.ROUTE, {"Authorization": "Bearer " + tok}, body)


def run_once(day=None, dry=False, q=None, handle=None, tok=None, log=print):
    """Never raises. -> 0 (lines built, or nothing to say) or 1 (post refused); callers that must not fail ignore it."""
    try:
        if q is None and not ((os.environ.get("BLOOM_INFLUX_URL") or "").strip() and token()):
            log("digest-stats: no influx url or token, skipped")
            return 0
        lines = build(q, log)
        if dry:
            for ln in lines:
                log("  " + ln)
            return 0
        if not lines:
            log("digest-stats: no data, nothing posted")
            return 0
        day = day or (dt.date.today() - dt.timedelta(days=1)).isoformat()
        status, obj = post(lines, day, handle, tok)
        log("digest-stats: %d lines, post %s" % (len(lines), status))
        return 0 if status == 200 else 1
    except Exception as e:  # noqa: BLE001
        log("digest-stats: failed (%s)" % type(e).__name__)
        return 1


def main(argv=None):
    a = list(sys.argv[1:] if argv is None else argv)
    day = a[a.index("--day") + 1] if "--day" in a and a.index("--day") + 1 < len(a) else None
    return run_once(day, "--dry-run" in a)


if __name__ == "__main__":
    sys.exit(main())
