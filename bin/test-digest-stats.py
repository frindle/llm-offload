#!/usr/bin/env python3
"""Tests for digest_stats.py: fake Flux CSV in, expected lines out; a missing measurement and an Influx error fail open.
Fake data only (192.0.2.x, example.com)."""
import json
import sys
from pathlib import Path

BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))
import digest_lines as L  # noqa: E402
import digest_stats as S  # noqa: E402

FAILS, N = [], [0]


def chk(name, cond, detail=""):
    N[0] += 1
    if not cond:
        FAILS.append(name)
        print("FAIL", name, detail)


HEAD = "#datatype,string,long,%s\n#group,false,false,%s\n#default,_result,,%s\n,result,table,%s\n"


def csv_(cols, rows):
    n = len(cols)
    return (HEAD % tuple([",".join(["string"] * n)] + [",".join(["false"] * n)] + [",".join([""] * n)] + [",".join(cols)])
            + "".join(",_result,%d,%s\n" % (i, ",".join(str(x) for x in r)) for i, r in enumerate(rows)) + "\n")


FAKE = {
    "unraid_net": csv_(["_field", "_value"], [("rx_bytes", 2_500_000_000), ("tx_bytes", 12_300_000_000)]),
    "media_sync": csv_(["app", "_value"], [("sonarr", 8), ("radarr", 2)]),
    "bloom_earned": csv_(["_field", "machine", "kind", "_value"], [
        ("usd", "Host A", "job", 3.5), ("usd", "Host B", "job", 1.25), ("usd", "Host B", "sandbox", 0.4),
        ("tokens", "Host A", "job", 2_000_000), ("tokens", "Host B", "job", 500_000),
        ("count", "Host B", "sandbox", 3), ("count", "Host A", "job", 90)]),
    "local_llm_job": None,        # filled per query below
    "unraid_disk": csv_(["_field", "_value"], [("fs_free_kb", 25e9), ("fs_size_kb", 60e9)]),
    "media_plex": csv_(["_value"], [("2",)]),
}


def fake_q(missing=(), boom=()):
    def q(flux):
        for m in boom:
            if m in flux:
                raise OSError("http://192.0.2.9:8086 refused")
        for m in missing:
            if m in flux:
                return []
        if "local_llm_job" in flux:
            if '"ok"' in flux:
                return S.parse_csv(csv_(["_field", "_value"], [("ok", 41), ("completion_tokens", 41)]))
            return S.parse_csv(csv_(["_value"], [("1200000",)]))
        for k, v in FAKE.items():
            if '"%s"' % k in flux:
                return S.parse_csv(v)
        return []
    return q


def main():
    import tempfile
    cfg = Path(tempfile.mkdtemp()) / "config.json"
    cfg.write_text('{"owner": "example"}')
    S.POLLER_CFG = cfg
    gh_calls = []

    class R:
        stdout = '[{"number": 1}, {"number": 2}]'

    S.GH = lambda argv, **kw: gh_calls.append(argv) or R()
    rows = S.parse_csv(csv_(["_field", "_value"], [("a", 1)]) + csv_(["x", "_value"], [("y", 2)]))
    rows = S.parse_csv(csv_(["_field", "_value"], [("a", 1)]) + csv_(["x", "_value"], [("y", 2)]))
    chk("parse_csv handles two tables with their own headers", [r["_value"] for r in rows] == ["1", "2"], rows)
    logs = []
    lines = S.build(fake_q(), logs.append)
    want = ["Unraid network traffic, home network and internet together: 2.5 GB in, 12.3 GB out",
            "Plex: 8 new episodes, 2 new movies",
            "Darkbloom earned $5.15 in 24 h: Host A $3.50, Host B $1.65",
            "Darkbloom generated 2.5M tokens in 24 h",
            "Darkbloom Sandbox: 3 runs, $0.40",
            "Local AI queue: 41 jobs finished, 1.2M tokens generated",
            "Array free space: 25.0 TB of 60.0 TB",
            "Fix lane: 2 issues the local models could not fix"]
    chk("all lines", lines == want, lines)
    chk("no log noise on success", logs == [], logs)
    chk("fix lane asks GitHub for open local-failed issues of the poller's owner",
        gh_calls and gh_calls[0][:4] == ["gh", "search", "issues", "--owner"] and "example" in gh_calls[0]
        and "local-failed" in gh_calls[0], gh_calls)
    R.stdout = "[]"
    chk("no failed issues -> no fix lane line", not any(x.startswith("Fix lane") for x in S.build(fake_q(), logs.append)))
    R.stdout = '[{"number": 1}, {"number": 2}]'
    lines = S.build(fake_q(missing=("media_sync", "local_llm_job")), logs.append)
    chk("missing measurements drop only their lines", len(lines) == 6 and not any("episodes" in x or "Local AI" in x for x in lines), lines)
    logs.clear()
    lines = S.build(fake_q(boom=("bloom_earned", "unraid_net")), logs.append)
    chk("an Influx error drops its lines, logs the type only, keeps the rest",
        len(lines) == 4 and logs == ["digest-stats: line_network failed (OSError)", "digest-stats: bloom failed (OSError)"]
        and not any("192.0.2" in x for x in logs), (lines, logs))
    gh_ok, S.GH = S.GH, lambda *a, **k: (_ for _ in ()).throw(OSError("x"))
    chk("everything down -> []", S.build(lambda f: (_ for _ in ()).throw(OSError("x")), lambda m: None) == [])
    S.GH = gh_ok

    posted = []

    def handle(method, path, headers, body):
        posted.append(json.loads(body))
        return 200, {"ok": True}

    chk("posts app stats", S.run_once("2026-12-10", q=fake_q(), handle=handle, tok="t" * 32, log=logs.append) == 0
        and posted[0]["app"] == "stats" and len(posted[0]["lines"]) == 8 and posted[0]["day"] == "2026-12-10", posted)
    posted.clear()
    chk("dry run posts nothing", S.run_once("2026-12-10", True, q=fake_q(), handle=handle, log=lambda m: None) == 0 and not posted)
    posted.clear()
    R.stdout = "[]"
    chk("no data: nothing posted (an earlier post is not wiped)",
        S.run_once("2026-12-10", q=lambda f: [], handle=handle, tok="t" * 32, log=lambda m: None) == 0 and not posted)
    chk("post refused: returns 1, never raises",
        S.run_once("2026-12-10", q=fake_q(), handle=lambda *a: (503, {"error": "E_OFF"}), tok="t" * 32, log=lambda m: None) == 1)
    chk("handle blows up: returns 1, never raises",
        S.run_once("2026-12-10", q=fake_q(), handle=lambda *a: 1 / 0, tok="t" * 32, log=lambda m: None) == 1)

    # through the real store: stats is allowed, its dollar line is kept; other apps still refuse money
    import datetime as dt
    if True:
        body = lambda app: json.dumps({"app": app, "day": dt.date.today().isoformat(), "lines": ["Darkbloom earned $5.15"]}).encode()
        req, err = L._body(body("stats"), dt.date.today())
        chk("digest_lines accepts stats with dollars", err is None and req["app"] == "stats", err)
        req, err = L._body(body("bloom"), dt.date.today())
        chk("other apps still refuse dollars", err and err[0] == 400, err)
        chk("title", L.TITLES["stats"] == "Last 24 hours")
    # the build stores the stats lines BEFORE it reads the extra lines (else they miss the email)
    src = (Path(__file__).resolve().parent / "error_digest.py").read_text()
    run = src[src.index("def cmd_run("):]
    chk("cmd_run posts stats before it reads the extra lines",
        0 <= run.find("digest_stats.run_once(") < run.find("digest_lines.read_day(day, ddir)"))
    print("%d checks, %d failed" % (N[0], len(FAILS)))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
