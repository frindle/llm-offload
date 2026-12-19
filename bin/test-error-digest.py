#!/usr/bin/env python3
"""Tests for the nightly container error digest (error_digest.py + error-digest-runner.py), 2026-11-15.

Fake Loki and fake Ollama on 127.0.0.1 (http.server threads); synthetic log lines only. No queue, no network.
  python3 test-error-digest.py      prints ALL PASS / N FAILED (rc 0 / 1)
"""
import contextlib
import datetime as dt
import http.client
import http.server
import io
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import types
import urllib.parse
import urllib.request
from importlib.machinery import SourceFileLoader
from pathlib import Path

BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))
os.environ.pop("LOKI_TOKEN", None)
import error_digest as ED  # noqa: E402
sys.modules["digest_local_fix"] = types.SimpleNamespace(section=lambda: None)   # never reads GitHub here

RUN = SourceFileLoader("ed_runner", str(BIN / "error-digest-runner.py")).load_module()
FAILS, N = [], [0]


def chk(name, cond, detail=""):
    N[0] += 1
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else "\n     " + str(detail)[-1500:]))
    if not cond:
        FAILS.append(name)


def eq(name, got, want, detail=""):
    chk(name, got == want, "got %r, want %r %s" % (got, want, detail))


# ------------------------------------------------------------------------------------------------ fake servers
class FakeLoki(http.server.BaseHTTPRequestHandler):
    logs = {}          # container -> [(ns, line)]
    seen_auth = []
    calls = []
    images = {}        # container -> image label, served for the "sum by (container, image)" query

    def log_message(self, *a):
        pass

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        q = dict(urllib.parse.parse_qsl(u.query))
        FakeLoki.seen_auth.append(self.headers.get("Authorization"))
        FakeLoki.calls.append((u.path, q))
        if self.headers.get("Authorization") != "Bearer tok-test":
            self.send_response(401)
            self.end_headers()
            return
        if u.path == "/loki/api/v1/query" and "by (container, image)" in q["query"]:
            body = {"status": "success", "data": {"resultType": "vector", "result": [
                {"metric": {"container": c, "image": i}, "value": [int(q["time"]) / 1e9, "1"]}
                for c, i in FakeLoki.images.items()]}}
        elif u.path == "/loki/api/v1/query":
            t = int(q["time"])
            res = []
            for c, rows in FakeLoki.logs.items():
                n = sum(1 for ns, line in rows if ns <= t and ED.LOGQL_ERR and _errish(line))
                if n:
                    res.append({"metric": {"container": c}, "value": [t / 1e9, str(n)]})
            body = {"status": "success", "data": {"resultType": "vector", "result": res}}
        elif u.path == "/loki/api/v1/query_range":
            c = q["query"].split('container="', 1)[1].split('"', 1)[0]
            lo, hi, lim = int(q["start"]), int(q["end"]), int(q["limit"])
            rows = sorted((ns, l) for ns, l in FakeLoki.logs.get(c, []) if lo <= ns < hi and _errish(l))[:lim]
            body = {"status": "success", "data": {"resultType": "streams", "result": [
                {"stream": {"container": c}, "values": [[str(ns), l] for ns, l in rows]}]}}
        else:
            self.send_response(404)
            self.end_headers()
            return
        b = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b)


def _errish(line):
    import re
    return re.search(ED.LOGQL_ERR.replace("(?i)", ""), line, re.I) is not None


class FakeOllama(http.server.BaseHTTPRequestHandler):
    answer = None      # callable(body) -> (code, dict)
    bodies = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n))
        FakeOllama.bodies.append(body)
        code, d = FakeOllama.answer(body)
        b = json.dumps(d).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b)


def serve(handler):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:%d" % srv.server_address[1]


def ns_at(day, hh, mm=0):
    d = dt.date.fromisoformat(day)
    return int(dt.datetime(d.year, d.month, d.day, hh, mm).astimezone().timestamp() * 1e9)


def quiet(fn, *a, **k):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = fn(*a, **k)
    return rc, out.getvalue(), err.getvalue()


def guarded(fn, *a, **k):
    """quiet(), but an exception (other than a test's own KeyboardInterrupt) comes back as the rc: a check fails
    instead of the whole run stopping."""
    try:
        return quiet(fn, *a, **k)
    except Exception as e:  # noqa: BLE001
        return "raised %s" % type(e).__name__, "", ""


# ------------------------------------------------------------------------------------------------ tests
def test_one_unraid_model():
    src = (Path(ED.HERE) / "error_digest.py").read_text()
    chk("the digest asks the one Unraid model (qwen3:14b) in its 6144 window",
        ED.MODEL_DEFAULT == "qwen3:14b" and '"--num-ctx", "6144"' in src)


def test_signature_and_level():
    sig = ED.signature
    chk("numbers, times and addresses fold into one kind",
        sig("2026-11-13 10:00:01 db connect to 192.0.2.5:5432 failed after 3 tries")
        == sig("2026-11-14 22:13:59 db connect to 192.0.2.9:5432 failed after 17 tries"))
    chk("the leading timestamp is dropped from the kind", not sig("2026-11-13 10:00:01 boom failed").startswith("<time>"),
        sig("2026-11-13 10:00:01 boom failed"))
    s = sig("request failed token=abc123secretvalue api_key: xyz789 password=hunter2 for bob@example.com")
    chk("secrets and emails never reach the kind", all(x not in s for x in ("abc123", "xyz789", "hunter2", "bob@")), s)
    s = ED.shape("GET https://host.example/api/v1/items/123?apikey=SECRET1&x=2 failed")
    chk("a URL keeps its host and path shape, never its query string", "SECRET1" not in s and "?…" in s
        and "host.example" in s, s)
    chk("words with double letters survive the number collapse", "CPU_RUNNER_TOKEN" in sig("WARNING: CPU_RUNNER_TOKEN is not set"),
        sig("WARNING: CPU_RUNNER_TOKEN is not set"))
    chk("plain error codes are not blobs", "ERR_INTERNET_DISCONNECTED" in sig("load failed: net::ERR_INTERNET_DISCONNECTED"))
    chk("long random tokens are blobs", "<blob>" in sig("bad payload aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3z failed"))
    chk("short quoted names fold ('libx.so' / 'liby.so' one kind)",
        sig("[WARN] Plugin 'libx.so' has been disabled") == sig("[WARN] Plugin 'liby_long.so' has been disabled"))
    j = sig('{"level":"warn","ts":1731500000.1,"logger":"http","msg":"HTTP/2 skipped","addr":":80"}')
    chk("a JSON log line reads as level logger: msg", j.startswith("warn http: HTTP/N skipped"), j)
    chk("short hashes fold ('8a3f1b2c' / '1234b567' one kind)",
        sig("history lookup for 8a3f1b2c failed") == sig("history lookup for 1234b567 failed"),
        (sig("history lookup for 8a3f1b2c failed"), sig("history lookup for 1234b567 failed")))
    chk("plain words and codec names are not short hashes", "decade" in sig("decade check for h264 failed"))
    chk("request paths on one host are one kind",
        sig('ERR Request failed error="context canceled" dest=https://storage.example.com/plugins/gpustat?x=1 type=http')
        == sig('ERR Request failed error="context canceled" dest=https://storage.example.com/Plugins type=http'))
    chk("different hosts stay different kinds",
        sig("ERR dest=https://a.example.com/x failed") != sig("ERR dest=https://b.example.com/x failed"))
    s = sig("[Warn] HTTP Error [GET] http://192.0.2.9:9117/api/v2.0/x/api?t=s&apikey=SECRET2&q=Some%20Show&season=2 failed")
    chk("a redacted key does not cut the URL short (the query after it goes too)",
        "SECRET2" not in s and "Some" not in s and "season" not in s, s)
    chk("quoted titles with spaces and apostrophes fold",
        sig("Couldn't add release 'Lincoln Rhyme S01 1080p WEBRip' from Indexer to download queue.")
        == sig("Couldn't add release 'Grey's Anatomy S20 720p' from Indexer to download queue."))
    chk("an apostrophe inside a word is not a quote", "add release" in sig("Couldn't add release now, failed"))
    chk("id=value fields fold", sig('lvl=warn msg="deprecated" log_id=0aBcDeFgHi') == sig('lvl=warn msg="deprecated" log_id=0ZzYyXxWw1'))
    lv = ED.level
    cases = [("[Warn] HttpClient: HTTP Error 503", "warn"), ("2026-11-13 10:00:00,1 INFO waiting for critical-exit to die", None),
             ("[Info] Rss sync failed 0 times", None), ("Sync done: 0 errors, failed=0", None),
             ("rebroadcast error Error: timeout", "error"), ("level=ERROR msg=\"server terminated\"", "error"),
             ("time=x level=WARN msg=\"OOM detected; error clearing\"", "warn"), ("[supervisor] x is non-critical", None),
             ("app - ERROR - db failed", "error"), ("WARNING:root:odd", "warn"), ("[error] Error in process", "error"),
             ("status fetch failed, keeping provided info", "error"),
             ("2026-11-12T10:00:00Z INF | ERROR: Allow outbound TCP on port 7844. |", None),
             ("2026-11-12T10:00:00Z WRN Serve tunnel error error=\"timeout\"", "warn"),
             ("2026-11-12T10:00:00Z ERR Request failed error=\"unexpected EOF\"", "error"),
             ("[Doorbell] Socket closed, hadError=false", None), ("[Doorbell] Socket closed, hadError=true", "error"),
             ("[critical-exit] watching for FATAL on: app, xvfb", None),
             ("[critical-exit] app entered FATAL, stopping the container", "error")]
    bad = [(l, lv(l), w) for l, w in cases if lv(l) != w]
    chk("levels: the logger's tag wins, then the words; '0 errors' is not an error", not bad, bad)


def test_fragments():
    """Stack frames, traceback headers, echoed source lines and HTML page markup are counted, not made into kinds;
    the line carrying the message is the kind (11-15 back-fill: the model explained such fragments and made things up)."""
    rows = [
        "----------------------------------------",
        "Exception occurred during processing of request from ('192.0.2.7', 52848)",
        "Exception occurred during processing of request from----------------------------------------",
        "Traceback (most recent call last):",
        "ConnectionResetError: [Errno 104] Connection reset by peer",
        '----------------------------------------  File "/usr/local/lib/python3.12/socketserver.py", line 362, in finish_request',
        "Exception occurred during processing of request frominternal error: BrokenPipeError: [Errno 32] Broken pipe",
        "internal error: BrokenPipeError: [Errno 32] Broken pipe",
        '    self._err(ShimError(500, "internal error"))',
        "    warnings.warn(warning_message)",
        "   at System.Net.Sockets.Socket.AwaitableSocketAsyncEventArgs.ThrowException(SocketError error, CancellationToken t)",
        "   at Object.<anonymous> (/app/server.js:10:5)",
        "--- End of inner exception stack trace ---",
        "C++ Traceback (most recent call last):",
        '<span class="cf-error-code">502</span>',
        "<P>https&#58;&#47;&#47;errors",
        '<error code="100" description="Jackett.Common.IndexerException: Exception (torrentleech): Login failed">',
        "db.connect(): failed (timeout)",
        "at 10:00 the backup failed",
        "ERROR(5): disk failed (sda)",
        '{"job": "ab12", "http": 200, "exit_code": 0, "timings": {"llm": {"calls": 3, "errors": 0}}, "event": "result_posted"}',
    ]
    info = ED.summarize_lines("app", [(i, r) for i, r in enumerate(rows)], [])
    texts = [x["text"] for x in info["sigs"]]
    chk("fragments are counted, not made into kinds", info["fragments"] == 13, (info["fragments"], texts))
    want = ["ConnectionResetError: [Errno N] Connection reset by peer", "internal error: BrokenPipeError: [Errno N] Broken pipe",
            '<error code="N" description="Jackett.Common.IndexerException: Exception (torrentleech): Login failed">',
            "db.connect(): failed (timeout)", "at N the backup failed", "ERROR(N): disk failed (sda)"]
    chk("the lines that carry the message are the kinds", sorted(texts) == sorted(want), texts)
    chk("socketserver's header and dash rules don't split one error into two kinds",
        [x["count"] for x in info["sigs"] if "BrokenPipeError" in x["text"]] == [2], info["sigs"])
    chk("'\"errors\": 0' in a JSON line is not an error", info["benign"] == 1, info["benign"])
    rp = ED.shape('{"job": "ab12", "http": 200, "timings": {"llm": {"calls": 1238, "errors": 1}}, "event": "result_posted"}')
    chk("a nonzero nested error count is kept in a JSON line's shape", rp == "result_posted (llm errors N)", rp)
    chk("an exception class line is fetched from Loki and is an error",
        _errish("ConnectionResetError: [Errno 104] Connection reset by peer") and
        ED.level("ConnectionResetError: [Errno 104] Connection reset by peer") == "error")
    chk("plain words are still not fetched", not _errish("Connection reset by peer, retrying"))
    md = ED.render({"day": "2026-11-14", "containers": {"app": dict(info, sigs=[])}, "model": {}})
    chk("the digest says how many fragment lines it left out", "13 stack-trace or page-markup lines" in md, md[-600:])
    chk("the model prompt names the placeholders and allows 'unclear'",
        "<ip> is just whichever address" in RUN.SYSTEM and "answer exactly: unclear" in RUN.SYSTEM)


def test_render_caps():
    mk = lambda i, lvl, n: {"id": "%s%02d" % (lvl[0], i), "level": lvl, "count": n, "text": "%s kind %d" % (lvl, i),
                            "first_ns": 0, "last_ns": 0, "new": True}
    sigs = [mk(i, "error", 100 - i) for i in range(15)] + [mk(i, "warn", 50 - i) for i in range(8)]
    md = ED.render({"day": "2026-11-14", "containers": {"app": {"sigs": sigs}}, "model": {}})
    chk("new kinds per container are capped (10 errors, 5 warnings) with the rest counted",
        md.count("`error kind") == 10 + 1 and md.count("`warn kind") == 5
        and "plus 5 rarer new error kinds and 3 rarer new warning kinds" in md, md[:1500])
    chk("the most frequent new kinds are the ones shown", "error kind 0`" in md and "error kind 14`" not in md)


def test_noise():
    rules = ED.load_noise(BIN / "error_digest_noise.json")
    chk("the shipped noise rules load", len(rules) >= 9, len(rules))
    chk("routine rule: plex seed floor", ED.noise_action(rules, "arr-webhook", "WARNING Seed floor 3d: removal deferred") == "routine")
    chk("skip rule: arr health is alerted elsewhere",
        ED.noise_action(rules, "sonarr", "[Warn] HealthCheckService: Indexers unavailable due to failures") == "skip")
    chk("rules are per container", ED.noise_action(rules, "radarr", "Seed floor 3d: removal deferred") is None)
    for c, line in [
            ("ollama", 'time=2026-11-20T10:36:26.647Z level=WARN source=runner.go:584 msg="llama-server GPU discovery watchdog timed out"'),
            ("ollama", 'level=WARN source=runner.go:364 msg="unable to refresh free memory, using old values"'),
            ("ollama", 'level=WARN msg="model is missing tokenizer.chat_template and Go TEMPLATE support is unavailable"'),
            ("Plex-Media-Server", "decoder error: 254"), ("Plex-Media-Server", "TrueHD processing failed with 254"),
            ("scrypted", "[Backyard Pool] creating error image with background Snapshot Timed Out true"),
            ("AdGuard-Home", "2026/11/20 00:00:35.376312 [error] closing query log: flushing log buffer: nothing to write to a file"),
            ("reselling-app-1", "[walmart/page:error] Failed to load resource: net::ERR_FAILED"),
            ("arr-webhook", "ERROR [stuck] scheduler tick failed: HTTPConnectionPool(host='h', port=1): Read timed out. (read timeout=45)")]:
        chk("2026-11-20 noise is routine: " + line[:50], ED.noise_action(rules, c, line) == "routine", line)
    for c, line in [
            ("radarr", "[Error] DownloadedMovieImportService: Import failed, path does not exist or is not accessible by Radarr: /data/Downloads/Complete/seedbox/Some.Movie.2024.2160p-GRP/"),
            ("sonarr", "[Error] DownloadedEpisodesImportService: Import failed, path does not exist or is not accessible by Sonarr: /data/Downloads/Complete/seedbox/Show.S01-GRP"),
            ("vault", "2026-11-22T10:26:04 committer: cycle error: TimeoutExpired: Command '['git', '-c', 'core.filemode=false', '-C', '/vault', 'status', '--porcelain', '-z', '--untracked-files=all']' timed out after 120.0 seconds")]:
        chk("2026-11-22 noise is routine: " + line[:50], ED.noise_action(rules, c, line) == "routine", line)
    for c, line in [
            ("CloudflaredTunnel", '2026-12-13T10:00:00Z ERR Failed to send session 0a1b2c3d-1111 from destination to transport error="origin UDP payload has 1350 bytes, which exceeds transport MTU 1200"'),
            ("reselling-app-1", "[walmart/page:pageerror] Minified React error #418; visit https://react.dev/errors/418 for the full message"),
            ("ev-dashboard-ev-dashboard-1", "[weather] fetch error: DOMException [TimeoutError]: The operation was aborted due to timeout"),
            ("altmount", 'time=2026-12-13T10:00:00Z level=ERROR msg="Skipping RAR archive group after failed analysis" error="failed to iterate RAR archive: bad header"'),
            ("scrypted", "unhandledRejection Error: getaddrinfo ENOTFOUND undefined"),
            ("scrypted", "e ONVIF Camera Plugin unhandledRejection Error: getaddrinfo ENOTFOUND undefined"),
            ("scrypted", "error occurred retrieving device from plugin PluginError: getDevice not implemented")]:
        chk("2026-12-14 noise is routine: " + line[:50], ED.noise_action(rules, c, line) == "routine", line)
    chk("2026-12-14 unrelated lines from the same containers still count",
        all(ED.noise_action(rules, c, l) is None for c, l in [
            ("CloudflaredTunnel", "ERR Unable to reach the origin service"),
            ("reselling-app-1", "sync FAILED: order 123"),
            ("ev-dashboard-ev-dashboard-1", "[weather] fetch error: HTTP 500"),
            ("altmount", 'level=ERROR msg="database is locked"'),
            ("scrypted", "connect ECONNREFUSED 192.0.2.9:80")]))
    chk("a missing path outside the seedbox folder still counts",
        ED.noise_action(rules, "radarr", "Import failed, path does not exist or is not accessible by Radarr: /data/Downloads/Complete/radarr/X") is None)
    chk("a vault commit or push failure still counts",
        ED.noise_action(rules, "vault", "committer: cycle error: CalledProcessError: Command '['git', 'commit']' returned non-zero exit status 128") is None)
    chk("a real Ollama failure is not noise", ED.noise_action(rules, "ollama", "level=ERROR msg=\"CUDA error: out of memory\"") is None)
    chk("a scheduler tick failing for another reason is not noise",
        ED.noise_action(rules, "arr-webhook", "ERROR [stuck] scheduler tick failed: KeyError('x')") is None)
    d = Path(tempfile.mkdtemp())
    (d / "n.json").write_text(json.dumps([{"match": "(", "action": "routine"}, {"match": "x", "action": "explode"},
                                          {"container": "a*", "match": "boom", "action": "skip"}]))
    r2 = ED.load_noise(d / "n.json")
    chk("bad rules are dropped, good ones kept", len(r2) == 1 and ED.noise_action(r2, "abc", "BOOM") == "skip", r2)
    chk("a missing noise file is no rules", ED.load_noise(d / "nope.json") == [])


def test_noise_local_adds():
    d = Path(tempfile.mkdtemp())
    (d / "noise.json").write_text(json.dumps([{"container": "app", "match": "local only", "action": "skip"},
                                              {"container": "arr-webhook", "match": "Seed floor", "action": "skip"}]))
    rules = ED.noise_rules(d)
    chk("a local noise.json adds rules to the shipped ones", ED.noise_action(rules, "app", "x local only x") == "skip"
        and ED.noise_action(rules, "sonarr", "[Warn] HealthCheckService: Indexers unavailable") == "skip")
    chk("the local file is checked first", ED.noise_action(rules, "arr-webhook", "Seed floor 3d") == "skip")
    n_shipped = len(ED.load_noise(BIN / "error_digest_noise.json"))
    (d / "noise.json").write_text((BIN / "error_digest_noise.json").read_text())
    chk("an old copy of the shipped file counts once", len(ED.noise_rules(d)) == n_shipped, len(ED.noise_rules(d)))
    chk("cameras dropping off is routine (the operator already gets camera notifications)",
        ED.noise_action(ED.noise_rules(d), "scrypted", "connect EHOSTUNREACH 192.0.2.3:554") == "routine")


def test_alerts():
    shipped = json.loads((BIN / "error_digest_alerts.json").read_text())
    rules = ED.load_alerts(BIN / "error_digest_alerts.json")
    chk("every shipped alert rule loads", len(rules) == len(shipped) and len(rules) >= 20, (len(rules), len(shipped)))
    chk("shipped rules route only to owner or claude", {r["route"] for r in rules} == {"owner", "claude"})
    chk("a bracketed component before the level reads as that level",
        ED.level("[queue] WARNING: couldn't query http://h/api/ps (<urlopen error [Errno 111] Connection refused>)")
        == "warn" and ED.level("[entrypoint] WARNING: GITHUB_TOKEN is not set") == "warn", ED.level("[queue] WARNING: x"))

    def route(c, line):
        hits = ED.match_alerts(c, [(1, line)], rules)
        return rules[next(iter(hits))]["route"] if hits else None
    cases = [("arr-webhook", "[rar] unpack of /dl/x.rar failed: CRC error", "owner"),
             ("autobrr", "irc: banned from network", "owner"),
             ("sonarr", "[Warn] Deluge: Unable to connect to Deluge", "owner"),
             ("unpackerr", "Extraction Failed: /dl/x: no compressed files found", None),
             ("unpackerr", "Extraction Failed: /dl/x: crc error", "owner"),
             ("homebridge", "[11/7/2026, 4:00:10 AM] [Lutron] Failed to re-subscribe to events", "owner"),
             ("ollama", "error: out of memory", "claude"),
             ("ollama", 'time=2026-11-17T11:54:28.000Z level=WARN source=llama_server.go:1406 msg="client connection '
                        'closed before llama-server finished loading, aborting load"', "claude"),
             ("vault", "committer: git push timed out", "claude"),
             ("radarr", "[Warn] Unable to send notification to Webhook", "claude"),
             ("binhex-jackett", "Error: Login failed", "owner"),
             # planned stops are not for Claude: supervisord's stop/start lines, Postgres closing on shutdown
             ("ollama-queue", "WARN stopped: queue-api (terminated by SIGTERM)", None),
             ("ollama-queue", "WARN stopped: queue-daemon (exit status 143)", None),
             ("ollama-queue", "WARN received SIGTERM indicating exit request", None),
             ("ollama-queue", "CRIT Server 'unix_http_server' running without any HTTP authentication checking", None),
             ("ollama-queue", "WARN exited: queue-daemon (exit status 1; not expected)", "claude"),
             ("ollama-queue", "[queue] ERROR: dispatch failed: database is locked", "claude"),
             # a catch-all rule sees only the lines the digest counts (supervisord names the error-digest program)
             ("ollama-queue", "2026-11-16 00:03:18,984 INFO spawned: 'error-digest' with pid 74", None),
             ("ollama-queue", "2026-11-16 00:01:47,658 INFO waiting for cpu-prefetch, error-digest, queue-api to die", None),
             ("ollama", "time=2026-11-16T05:07:00.000Z level=INFO msg=\"no errors\"", None),
             ("nominatim", "UTC [88] nominatim@nominatim FATAL:  terminating connection due to administrator command", None),
             ("nominatim", "UTC [90] nominatim@nominatim FATAL:  the database system is in recovery mode", "claude")]
    bad = [(c, l, route(c, l), want) for c, l, want in cases if route(c, l) != want]
    chk("shipped rules route sample lines as graded", not bad, bad)
    chk("the catch-all Claude rules only see counted lines", all(r["counted_only"] for r in rules if r["rx"].pattern == "."),
        [r["globs"] for r in rules if r["rx"].pattern == "." and not r["counted_only"]])
    loose = ED.load_alerts(BIN / "error_digest_alerts.json")
    loose[0] = dict(loose[0], globs=["autobrr"], rx=re.compile("banned", re.I))
    chk("a rule without counted_only still matches an INFO-tagged line",
        bool(ED.match_alerts("autobrr", [(1, "INF irc: banned from network")], loose[:1])))
    nz = ED.load_noise(BIN / "error_digest_noise.json")
    chk("planned-stop lines count as routine, a crash does not",
        ED.noise_action(nz, "ollama-queue", "WARN stopped: queue-api (terminated by SIGTERM)") == "routine"
        and ED.noise_action(nz, "ollama-queue", "CRIT Server 'unix_http_server' running without any HTTP authentication checking") == "routine"
        and ED.noise_action(nz, "nominatim", "UTC [88] nominatim@nominatim FATAL:  terminating connection due to administrator command") == "routine"
        and ED.noise_action(nz, "ollama-queue", "WARN exited: queue-daemon (exit status 1; not expected)") is None
        and ED.noise_action(nz, "nominatim", "UTC [90] nominatim@nominatim FATAL:  the database system is in recovery mode") is None)
    # 11-17 review of the 11-16 digest: an aborted model load is its own item, not "GPU memory, crashes"; the runner
    # losing the queue while it restarts and Loki's cancelled queries are routine
    ab = 'time=2026-11-17T11:54:28.000Z level=WARN msg="client connection closed before llama-server finished loading, aborting load"'
    hit = ED.match_alerts("ollama", [(1, ab)], rules)
    chk("an aborted Ollama model load is its own Claude item",
        bool(hit) and rules[next(iter(hit))]["what"].startswith("A client gave up"), hit)
    oom = ED.match_alerts("ollama", [(1, "time=x level=ERROR msg=\"out of memory\"")], rules)
    chk("other Ollama errors stay under the catch-all", bool(oom) and rules[next(iter(oom))]["rx"].pattern == ".", oom)
    chk("the runner's lost-queue lines and Loki's cancelled queries are routine; other errors are not",
        ED.noise_action(nz, "dispatch-cpu-runner",
                        '{"error": "<urlopen error [Errno 111] Connection refused>", "ts": 1.5, "event": "claim_error"}') == "routine"
        and ED.noise_action(nz, "dispatch-cpu-runner",
                            '{"error": "<urlopen error [Errno 113] No route to host>", "ts": 1.5, "event": "config_pull_failed"}') == "routine"
        and ED.noise_action(nz, "dispatch-cpu-runner", '{"api": "http://h:1", "error": "<urlopen error [Errno 111] Connection '
                            'refused>", "hint": "check CPU_RUNNER_API", "ts": 1.5, "event": "api_unreachable"}') == "routine"
        and ED.noise_action(nz, "dispatch-cpu-runner",
                            '{"error": "HTTP Error 500: Internal Server Error", "ts": 1.5, "event": "claim_error"}') is None
        and ED.noise_action(nz, "dispatch-cpu-runner", '{"error": "timed out", "ts": 1.5, "event": "job_failed"}') is None
        and ED.noise_action(nz, "logstack", 'level=error caller=scheduler_processor.go:304 component=querier msg="error health '
                            'checking" err="rpc error: code = Canceled desc = context canceled"') == "routine"
        and ED.noise_action(nz, "logstack", 'level=error msg="error running query" err="out of memory"') is None)

    d = Path(tempfile.mkdtemp())
    (d / "a.json").write_text(json.dumps([
        {"route": "owner", "container": "web*", "match": "fatal thing", "what": "Fatal"},
        {"route": "owner", "container": "web*", "match": "bad login", "what": "Logins", "min_count": 3},
        {"route": "owner", "container": "web*", "match": "backend down", "what": "Backend", "sustain_min": 30, "gap_min": 10},
        {"route": "owner", "container": "web*", "match": "held thing", "what": "Held", "hold": "not yet"},
        {"route": "claude", "container": ["db", "cache"], "match": ".", "what": "DB"},
        {"route": "owner", "match": "fatal", "what": "never: the first rule wins"},
        {"route": "nobody", "match": "x", "what": "bad route"}, {"route": "owner", "match": "(", "what": "bad regex"},
        {"route": "owner", "match": "x"}]))
    ar = ED.load_alerts(d / "a.json")
    chk("bad alert rules are dropped", len(ar) == 6, len(ar))
    m = 60 * 10**9
    rows = [(1 * m, "fatal thing happened"), (2 * m, "bad login for x"), (3 * m, "bad login for y"),
            (4 * m, "held thing")] + [(k * 5 * m, "backend down") for k in range(0, 6)]   # one run of 25 min
    acc = {}
    for i, h in ED.match_alerts("web1", rows, ar).items():
        acc.setdefault(i, []).append(("web1", h))
    for i, h in ED.match_alerts("db", [(9 * m, "slow query")], ar).items():
        acc.setdefault(i, []).append(("db", h))
    sig_cov = ED.sig_id("web1", ED.signature("fatal thing happened"))
    cs = {"web1": {"sigs": [{"id": sig_cov, "new": True, "level": "error", "count": 1, "text": "fatal thing happened"}]},
          "other": {"sigs": [{"id": "n1", "new": True, "level": "error", "count": 4, "text": "brand new error"},
                             {"id": "n2", "new": True, "level": "warn", "count": 9, "text": "a new warning"},
                             {"id": "n3", "new": False, "level": "error", "count": 9, "text": "old error"}]}}
    al = ED.decide_alerts(acc, ar, cs)
    chk("a matched owner rule is for the owner, once per rule", [i["what"] for i in al["owner"]] == ["Fatal"], al["owner"])
    held = {i["what"]: i["held"] for i in al["held"]}
    chk("under min_count, under sustain_min and hold are held back with the reason",
        set(held) == {"Logins", "Backend", "Held"} and "2× today, 3 needed" in held["Logins"]
        and "longest run 25 min, 30 needed" in held["Backend"] and held["Held"] == "not yet", held)
    chk("claude rules go to claude", [i["what"] for i in al["claude"]] == ["DB"], al["claude"])
    chk("new unrouted error kinds go to claude; covered, warning and old kinds do not",
        [n["id"] for n in al["new_for_claude"]] == ["n1"], al["new_for_claude"])
    rows2 = [(k * 5 * m, "backend down") for k in range(0, 6)] + [(200 * m + k * 5 * m, "backend down") for k in range(8)]
    acc2 = {i: [("web1", h)] for i, h in ED.match_alerts("web1", rows2, ar).items()}
    al2 = ED.decide_alerts(acc2, ar, {})
    chk("a run of 35 min (lines 5 min apart) passes sustain_min 30", [i["what"] for i in al2["owner"]] == ["Backend"]
        and al2["owner"][0]["longest_min"] == 35.0, al2)
    start = 1000 * m
    today = [(start + k * 5 * m, "backend down") for k in range(3)]            # 00:00 to 00:10: 10 min today
    acc3 = {i: [("web1", h)] for i, h in ED.match_alerts("web1", today, ar).items()}
    bi = next(iter(acc3))
    eq("a run that began before midnight: held on its own (10 min today)",
       [i["what"] for i in ED.decide_alerts(acc3, ar, {})["held"]], ["Backend"])
    al3 = ED.decide_alerts(acc3, ar, {}, before={bi: [start - k * 5 * m for k in range(5, 0, -1)]})
    chk("... measured whole with the 25 min before midnight it is 35 min and sent; the count stays today's",
        [i["what"] for i in al3["owner"]] == ["Backend"] and al3["owner"][0]["longest_min"] == 35.0
        and al3["owner"][0]["count"] == 3, al3)
    al4 = ED.decide_alerts(acc3, ar, {}, before={bi: [start - k * 5 * m for k in range(9, 3, -1)]})
    chk("... lines before midnight that ended more than the gap before it are not joined to today's run",
        [i["what"] for i in al4["held"]] == ["Backend"], al4)
    (d / "n.json").write_text(json.dumps([{"route": "owner", "match": "unpack", "what": "Unpack", "names": True},
                                          {"route": "owner", "match": "other", "what": "Other"}]))
    an = ED.load_alerts(d / "n.json")
    accn = {i: [("c", h)] for i, h in ED.match_alerts("c", [(m, "unpack of Secret.Name.Here.x failed"),
                                                             (2 * m, "other 'Quoted Name' at /data/Some Dir/f")],
                                                     an).items()}
    aln = ED.decide_alerts(accn, an, {})
    _, ntn = ED.notify_text({"day": "2026-11-02", "alerts": aln, "containers": {}})
    chk("the message leaves out the sample of a names rule, and folds quoted names and paths in the others",
        "Secret" not in ntn and "Quoted" not in ntn and "Some Dir" not in ntn and "* Unpack [new]\n  c; " in ntn
        and "Log line: other '<q>' at <path>" in ntn and [i.get("names") for i in aln["owner"]] == [True, None], ntn)
    md = "".join(ED.render_alerts(al))
    chk("render: owner, held and claude sections",
        "## For you" in md and "**Fatal**" in md and "## Held back" in md and "## For Claude" in md
        and "new kind no rule covers yet (see New today)" in md and "brand new error" not in md.split("## For Claude")[1], md)
    chk("render: an empty owner list says so", "Nothing needs you today." in "\n".join(ED.render_alerts(al2 | {"owner": []})))


# 11-29's real "Probably" lines, with the log line and container each was written for
P1129 = [
    ("CloudflaredTunnel", 'ERR Failed to dial a quic connection error="failed to dial to edge with quic: timeout: no recent network activity" connIndex=N event=N ip=<ip>', "CloudflaredTunnel failed to connect to edge with QUIC timeout."),
    ("CloudflaredTunnel", 'ERR Connection terminated error="failed to dial to edge with quic: timeout: no recent network activity" connIndex=N', "CloudflaredTunnel connection ended with QUIC timeout."),
    ("CloudflaredTunnel", 'ERR Connection terminated error="datagram manager error: timeout: no recent network activity" connIndex=N', "CloudflaredTunnel connection ended with datagram timeout."),
    ("CloudflaredTunnel", 'ERR Serve tunnel error error="accept stream listener error: failed to accept QUIC stream: timeout: no recent network activity" connIndex=N event=N ip…', "CloudflaredTunnel failed to accept QUIC stream with timeout."),
    ("scrypted", "[Backyard Camera] Snapshot failed, but recovered from cache r [Error]: Operation Timed Out", "Snapshot failed but recovered from cache due to timeout."),
    ("scrypted", "[Backyard Pool] RTSP hNPreview_N_main prebuffer session <redacted> with error Error: connect ECONNREFUSED <ip>", "RTSP connection refused to the specified IP address."),
    ("scrypted", "[Loft Camera] RTMP main.bcs prebuffer session <redacted> with error RPCResultError: Operation Timed Out", "RTMP connection timed out during prebuffer session."),
    ("scrypted", "[Backyard Pool] Socket error: Error: connect ECONNREFUSED <ip>", "Connection refused to the specified IP address."),
    ("scrypted", "[Garage] RTMP main.bcs prebuffer session <redacted> with error Error: connect ECONNREFUSED <ip>", "RTMP connection refused to the specified IP address."),
    ("scrypted", "[Garage] Socket error: Error: connect ECONNREFUSED <ip>", "Connection refused to the specified IP address."),
    ("scrypted", "[Garage] Socket closed, hadError=true", "Socket closed unexpectedly with an error."),
    ("(one-off containers)", "N <time> CRITICAL: Source doesn't exist or is a directory and destination is a file", "Source is missing or is a folder but destination is a file"),
]


def test_cleanup_1129():
    # 4: restating lines are dropped, a cause plus a check is kept
    chk("every 11-29 'Probably' line that only restates the log line is dropped",
        not any(ED.useful_meaning(m, line, c) for c, line, m in P1129), [m for c, line, m in P1129 if ED.useful_meaning(m, line, c)])
    chk("a cause and a thing to check is kept",
        ED.useful_meaning("Likely the internet link dropped briefly. Check whether the router was down then.",
                          P1129[0][1], "CloudflaredTunnel")
        and ED.useful_meaning("Likely the disk is full. Check free space on the cache pool.", "No space left on device", "sonarr"))
    chk("an empty meaning is not useful", not ED.useful_meaning("", "x failed", "c"))
    sig = lambda i, text: {"id": i, "level": "error", "count": 3, "text": text, "first_ns": 0, "last_ns": 0, "new": True}
    rec = {"day": "2026-11-29", "containers": {"CloudflaredTunnel": {"sigs": [sig("a", P1129[0][1]), sig("b", P1129[1][1])]}},
           "model": {"status": "done", "lines": {"a": P1129[0][2], "b": "Likely the router dropped the link. Check the WAN light."}}}
    md = ED.render(rec)
    chk("render: the restating line is dropped, the useful one shown",
        "Probably: CloudflaredTunnel failed" not in md and "Probably: Likely the router dropped the link." in md, md)
    # 3: For Claude counts, never lists, the new kinds
    al = {"owner": [], "held": [], "claude": [{"what": "Camera hiccup", "containers": ["scrypted"], "count": 2, "first_ns": 0,
                                                "last_ns": 0}],
          "new_for_claude": [{"container": "c", "id": "x", "count": 9, "text": "SECRET-KIND"}] * 3, "new_for_claude_more": 2}
    out = "\n".join(ED.render_alerts(al))
    chk("render: new kinds are one line, not a second list", "- 5 new kinds no rule covers yet (see New today)" in out
        and "SECRET-KIND" not in out and "new kinds no rule covers yet:" not in out, out)
    one = "\n".join(ED.render_alerts(dict(al, new_for_claude=al["new_for_claude"][:1], new_for_claude_more=0)))
    chk("render: singular", "- 1 new kind no rule covers yet (see New today)" in one, one)
    # 5: heading counts runs
    chk("heading: a count, no random names", ED._heading(ED.ONE_OFF, {"names": ["a_b", "c_d", "e_f"], "runs": 3})
        == "(one-off containers, 3 runs)")
    chk("heading: one run, with its image", ED._heading(ED.ONE_OFF, {"names": ["a_b"], "runs": 1, "images": ["rclone/rclone"]})
        == "(one-off containers, 1 run, image rclone/rclone)")
    chk("heading: a normal container is its name", ED._heading("scrypted", {"names": None}) == "scrypted")
    # 6: zero-only Plex sections are omitted
    import plex_glacier_watch as PG
    import plex_playback as PB
    zero = {"play_min": 0, "buf": 0, "buf_moving": 0, "moving_min": 0, "yield_min": 0, "status_seen": True, "ignored": 0,
            "notices": 0, "contention": 0, "unloads": 0, "job_min": 0, "loki_errors": 0, "samples": 4}
    chk("Plex and Glacier: all zeros -> no section", PG.render_section(zero) == [])
    chk("Plex and Glacier: any activity -> section", "Plex playing" in "\n".join(PG.render_section(dict(zero, play_min=12))))
    chk("Plex and Glacier: no status file is still said", PG.render_section(dict(zero, status_seen=False)) != [])
    dev = {"plays": 0, "play_min": 0, "stalls": 0, "stall_s": 0, "seeks": 0, "slow_seeks": 0, "slow_starts": 0}
    chk("Playback: only 0-play clients -> no section", PB.render_section({"devices": {"198.51.100.107": dev}, "spells": []}) == [])
    pb = "\n".join(PB.render_section({"devices": {"198.51.100.107": dev, "203.0.113.96": dict(dev, plays=2, play_min=80)}, "spells": []}))
    chk("Playback: the 0-play client line is dropped, the other kept", "198.51.100.107" not in pb and "203.0.113.96: 2 plays" in pb, pb)
    md = ED.render({"day": "2026-11-29", "containers": {}, "model": {}, "plex_glacier": zero,
                    "playback": {"devices": {"198.51.100.107": dev}, "spells": []}})
    chk("render: no Plex or Playback heading on a zero day", "## Plex and Glacier" not in md and "## Playback" not in md, md)
    chk("the model prompt asks for a cause and one thing to check, never a paraphrase",
        "ONE thing to check" in RUN.SYSTEM and "Never restate" in RUN.SYSTEM and "answer exactly: unclear" in RUN.SYSTEM)


def test_headline_and_sections():
    day = "2026-11-29"
    extra = [{"app": "resell", "title": "Resell", "needs_you": True, "lines": [
        "Dispute with the group: 6 orders", "ALERT BG payout: 1 request voided.", "2 new orders",
        "ALERT BG payout: 2 requests still REQUESTED after 5 days."]}]
    base = {"day": day, "containers": {}, "alerts": {"owner": [], "held": [], "claude": [], "new_for_claude": []}}
    rec = dict(base, extra=extra)
    subj, t = ED.notify_text(rec)
    h = ED.notify_html(rec)
    chk("app needs you: the subject counts and names it, the headline counts it",
        subj == "Unraid Sun Nov 29: 1 thing needs you: Resell" and ">1 thing needs you<" in h, (subj, h[:900]))
    chk("its ALERT lines are shown as actions, prefix stripped; its routine lines follow under its title",
        "Needs you\n\n* Resell [new]\n  BG payout: 1 request voided.\n  BG payout: 2 requests still REQUESTED after 5 days.\n"
        in t and "\nResell\n\n* Dispute with the group: 6 orders\n* 2 new orders\n" in t
        and "Dispute with the group: 6 orders" in h and "ALERT" not in t + h and "routine line" not in t + h, t)
    order = ("Needs you", "1 request voided", "2 requests still REQUESTED", "Dispute with the group", "Not for you",
             "Full digest")
    chk("text and HTML list the same facts in the same order",
        [t.index(x) for x in order] == sorted(t.index(x) for x in order)
        and [h.index(x) for x in order] == sorted(h.index(x) for x in order))
    mine = [{"what": "Fatal thing", "route": "owner", "containers": ["c"], "count": 1, "first_ns": 1, "last_ns": 1,
             "sample": "boom", "do": "Restart it.", "cmd": "docker restart c"}]
    rec2 = dict(rec, alerts=dict(base["alerts"], owner=mine))
    s2, t2 = ED.notify_text(rec2)
    h2 = ED.notify_html(rec2)
    chk("an owner item and an app: both counted and named, the log item first, with its next step and command",
        s2 == "Unraid Sun Nov 29: 2 things need you: Fatal thing; Resell" and ">2 things need you<" in h2
        and t2.index("* Fatal thing [new]") < t2.index("* Resell [new]")
        and "  Next: Restart it.\n  Run: docker restart c\n" in t2 and "<b>Next:</b> Restart it." in h2
        and ">docker restart c</div>" in h2, (s2, t2))
    two = dict(rec, extra=extra + [dict(extra[0], app="plex", title="Plex box")])
    chk("two apps", ED.notify_text(two)[0] == "Unraid Sun Nov 29: 2 things need you: Resell; Plex box")
    quiet = dict(rec, extra=[dict(extra[0], needs_you=False, lines=["3 orders synced"])])
    sq, tq = ED.notify_text(quiet)
    hq = ED.notify_html(quiet)
    chk("a quiet day: 'nothing needs you' in the subject, the app's routine line under its title",
        sq == "Unraid Sun Nov 29: nothing needs you" and tq.startswith("Nothing needs you.") and "* 3 orders synced" in tq
        and "routine line" not in tq and len([x for x in tq.splitlines() if x.strip()]) == 5
        and ">Nothing needs you<" in hq and ED._C["calm"] in hq, (sq, tq))
    chk("status pill: N need you vs All clear", ">1 need you</span>" in h and ">All clear</span>" in hq
        and ">All clear</span>" not in h, (h[:900], hq[:900]))
    st = {"app": "stats", "title": "Last 24 hours", "needs_you": False, "lines": [
        "Darkbloom earned $4.20 in 24 h: Ingen $4.20", "Plex: 3 new episodes, 2 new movies"]}
    hs = ED.notify_html(dict(rec, extra=[st]))
    chk("stat tiles: a stat with data is a tile, a missing stat (tokens, network, sandbox) is left out, not 0",
        ">$4.20<" in hs and ">5<" in hs and "Tokens generated" not in hs and "Network down" not in hs
        and "Sandbox runs" not in hs and ">0<" not in hs, hs[:2500])
    allact = dict(rec, extra=[dict(extra[0], lines=["ALERT one", "ALERT two"])])
    chk("only ALERT lines: no routine count", "routine" not in ED.notify_text(allact)[1])
    hint = dict(rec, extra=[{"app": "bloom", "title": "Darkbloom", "needs_you": True, "lines": [
        "All Macs: 51 paid h of 71 h logged", "Studio: SSD spare 99% close to its 99% threshold (check AppleCare)"]}])
    _, th = ED.notify_text(hint)
    chk("needs_you without ALERT lines: the lines that ask for something are its actions, the rest are listed",
        "* Darkbloom [new]\n  Studio: SSD spare 99% close" in th and "\nDarkbloom\n\n* All Macs: 51 paid h" in th
        and th.count("SSD spare") == 1, th)
    md = "\n".join(ED.render_extra(extra))
    chk("markdown: bold action lines, then Routine", md.index("**BG payout: 1 request voided.**") < md.index("_Routine_")
        < md.index("- Dispute with the group: 6 orders") and "ALERT" not in md, md)
    chk("markdown: no ALERT lines -> plain list", "\n".join(ED.render_extra([dict(extra[0], lines=["a", "b"])]))
        == "## Resell (needs you)\n\n- a\n- b\n")


class FakeNotify:
    calls = []
    code = 202
    exc = None              # raised (after the call is recorded) instead of answering
    refuse_html = False     # answer 502 to a body that carries html (Cloudflare refusing the HTML send)

    def __init__(self, real):
        self.real = real

    def __call__(self, req, timeout=None):
        if not getattr(req, "full_url", "").startswith(("https://notify.test", "http://notify.test")):
            return self.real(req, timeout=timeout)     # Loki
        FakeNotify.calls.append((req.full_url, req.get_header("Authorization"), json.loads(req.data),
                                 "Authorization" in req.headers))     # req.headers is what a redirect copies
        FakeNotify.last = req
        if FakeNotify.exc is not None:
            raise FakeNotify.exc
        code = 502 if FakeNotify.refuse_html and "html" in json.loads(req.data) else FakeNotify.code
        if code >= 300:
            raise urllib.error.HTTPError(req.full_url, code, "no", {}, io.BytesIO(b"{}"))

        class R:
            status = FakeNotify.code

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        return R()


def test_notify(base):
    tmp = Path(tempfile.mkdtemp(prefix="ed-notify-"))
    y = ED._yesterday()
    os.environ.update(LOKI_URL=base, LOKI_TOKEN="tok-test", ERROR_DIGEST_DIR=str(tmp))
    FakeLoki.logs = {"homebridge": [(ns_at(y, 4), "[Lutron] Failed to re-subscribe to events, error ECONNRESET")],
                     "ollama": [(ns_at(y, 5), "error: CUDA out of memory")],
                     "vaultwarden": [(ns_at(y, 6), "[ERROR] Username or password is incorrect. Try again. IP: 192.0.2.9")]}
    real, waits = ED.urllib.request.urlopen, ED.NOTIFY_WAITS
    ED.urllib.request.urlopen = FakeNotify(real)
    ED.NOTIFY_WAITS = (0, 0)
    try:
        for k in ("ERROR_DIGEST_NOTIFY_URL", "ERROR_DIGEST_NOTIFY_TOKEN", "ERROR_DIGEST_NOTIFY_TOKEN_FILE"):
            os.environ.pop(k, None)
        rc, out, err = quiet(ED.main, ["run", "--no-model"])
        r = json.loads((tmp / "digests" / (y + ".json")).read_text())
        nt = (tmp / "digests" / (y + ".notify.txt")).read_text()
        chk("no notify URL: shadow, nothing sent, the message is written", rc == 0 and r["notify"]["status"] == "shadow"
            and not FakeNotify.calls and nt.startswith("Subject: Unraid ") and "1 thing needs you" in nt, (out, err, nt))
        chk("the message: owner item and its sample; vaultwarden under 3 held back but of a security class: named "
            "with its reason, no example line; claude items only counted", "Lutron Pico buttons went silent" in nt
            and "Log line: [Lutron] Failed to re-subscribe" in nt and "* Below its alert bar: Failed Vaultwarden logins" in nt
            and "Failed Vaultwarden logins" in nt and "3 needed" in nt and "incorrect" not in nt
            and "192.0.2.9" not in nt and "CUDA" not in nt and "Claude: 1 waiting" in nt, nt)
        hrec = dict(r)
        hrec["alerts"] = dict(r["alerts"], owner=[dict(r["alerts"]["owner"][0], do="Restart <the> bridge")])
        hrec["extra"] = [{"app": "resell", "title": "Resell", "lines": ["ALERT 2 new <orders>"], "needs_you": True}]
        hm = ED.notify_html(hrec)
        _, ht = ED.notify_text(hrec)
        chk("the HTML twin: the verdict, the item, its escaped do line and app lines; held named without its line; "
            "nothing from a claude item", "2 things need you" in hm and "Lutron Pico buttons went silent" in hm
            and "<b>Next:</b> Restart &lt;the&gt; bridge" in hm and "2 new &lt;orders&gt;" in hm
            and "Failed Vaultwarden logins" in hm and "incorrect" not in hm and "192.0.2.9" not in hm
            and "CUDA" not in hm and hm.startswith("<!doctype html>") and "  Next: Restart <the> bridge" in ht, hm)
        chk("the HTML twin of a quiet day says nothing needs you", "Nothing needs you" in ED.notify_html(
            {"day": y, "alerts": {"owner": [], "held": []}, "containers": {}}))
        tf = tmp / "tok"
        tf.write_text("notify-secret\n")
        os.environ.update(ERROR_DIGEST_NOTIFY_URL="http://notify.test/send", ERROR_DIGEST_NOTIFY_TOKEN_FILE=str(tf))
        quiet(ED.main, ["run", "--no-model"])
        r = json.loads((tmp / "digests" / (y + ".json")).read_text())
        chk("a plain-http notify URL is refused", r["notify"]["status"] == "failed" and not FakeNotify.calls, r["notify"])
        os.environ["ERROR_DIGEST_NOTIFY_URL"] = "https://notify.test/send"
        FakeNotify.code = 500
        quiet(ED.main, ["run", "--no-model"])
        r = json.loads((tmp / "digests" / (y + ".json")).read_text())
        chk("a 500 is tried 3 times, then recorded as failed and marked for a later resend (see test_tick)",
            r["notify"] == {**r["notify"], "status": "failed", "http": 500, "tries": 3, "retry_later": True}
            and len(FakeNotify.calls) == 3,
            (r["notify"], len(FakeNotify.calls)))
        FakeNotify.code, FakeNotify.calls = 400, []
        quiet(ED.main, ["run", "--no-model"])
        r = json.loads((tmp / "digests" / (y + ".json")).read_text())
        chk("a 400 is not tried again in the same run", r["notify"]["status"] == "failed" and len(FakeNotify.calls) == 1
            and "tries" not in r["notify"], (r["notify"], len(FakeNotify.calls)))
        FakeNotify.code, FakeNotify.calls, FakeNotify.refuse_html = 202, [], True
        quiet(ED.main, ["run", "--no-model"])
        r = json.loads((tmp / "digests" / (y + ".json")).read_text())
        c = FakeNotify.calls
        chk("a refused HTML send (502 every try) goes out once more as plain text and counts as sent",
            r["notify"]["status"] == "sent" and "plain text" in r["notify"].get("why", "") and len(c) == 4
            and all("html" in x[2] for x in c[:3]) and "html" not in c[3][2] and c[3][2]["text"] == c[0][2]["text"]
            and "retry_later" not in r["notify"], (r["notify"], len(c)))
        FakeNotify.code, FakeNotify.calls, FakeNotify.refuse_html = 202, [], False
        (tmp / "digests" / (y + ".json")).unlink()       # forget that day's send, so the next case sends again
        rc, out, err = quiet(ED.main, ["run", "--no-model"])
        r = json.loads((tmp / "digests" / (y + ".json")).read_text())
        c = FakeNotify.calls
        chk("sent once with the bearer token from the file; subject and text in the body",
            r["notify"]["status"] == "sent" and len(c) == 1 and c[0][1] == "Bearer notify-secret"
            and c[0][2]["app"] == "error-digest" and c[0][2]["ref"] == y and "needs you" in c[0][2]["subject"]
            and c[0][2].get("html", "").startswith("<!doctype html>")
            and "Lutron" in c[0][2]["text"], (r.get("notify"), c))
        chk("the bearer is an unredirected header (never passed on to a redirect's target)", c and not c[0][3], c)
        nxt = urllib.request.HTTPRedirectHandler().redirect_request(FakeNotify.last, None, 302, "Found", {},
                                                                    "https://elsewhere.test/x")
        chk("urllib's own redirect of the send carries no bearer", nxt is not None
            and nxt.full_url == "https://elsewhere.test/x" and not nxt.has_header("Authorization")
            and FakeNotify.last.has_header("Authorization"), nxt and nxt.header_items())
        chk("the token is never printed", "notify-secret" not in out + err)
        quiet(ED.main, ["run", "--no-model"])
        quiet(ED.main, ["run", "--no-model", "--day", y])
        yy = (dt.date.fromisoformat(y) - dt.timedelta(days=1)).isoformat()
        (tmp / "digests" / (yy + ".json")).write_text(json.dumps({"day": yy, "containers": {}, "alerts": {
            "owner": [{"what": "Lutron Pico buttons went silent (re-subscribe failed)", "containers": ["homebridge"],
                       "count": 1, "first_ns": 1, "last_ns": 1, "sample": "x"}], "held": []}}))
        rec = ED.build_day(ED.Loki(base, "tok-test"), y, tmp, ED.noise_rules(tmp), say=lambda *a: None,
                           arules=ED.alert_rules(tmp))
        rec["before"] = ED.day_keys(ED._read_day(tmp, yy))      # as cmd_run sets it
        subj, text = ED.notify_text(rec)
        chk("an owner item also in the day before's mail is marked ongoing, with the day it first came",
            rec["alerts"]["owner"][0]["seen_days"] == 1 and "1 thing needs you: Lutron Pico" in subj
            and "[ongoing]" in text and "also on 1 of the last 7 days; in the mail since %s" % ED._md(yy) in text
            and "Nothing new or changed" not in text, (subj, text))
        chk("a rerun of a sent day sends nothing and keeps the sent record", len(FakeNotify.calls) == 1
            and json.loads((tmp / "digests" / (y + ".json")).read_text())["notify"]["status"] == "sent")
        (tmp / "digests" / (y + ".json")).unlink()
        quiet(ED.main, ["run", "--no-model", "--no-send"])
        quiet(ED.main, ["backfill", "--days", "2", "--no-model"])
        old = (dt.date.today() - dt.timedelta(days=3)).isoformat()
        quiet(ED.main, ["run", "--no-model", "--day", old])
        chk("--no-send, backfill and an older --day never send", len(FakeNotify.calls) == 1, FakeNotify.calls[1:])
        (tmp / "digests" / (y + ".json")).unlink()
        FakeNotify.code, FakeNotify.calls = 409, []
        quiet(ED.main, ["run", "--no-model"])
        r = json.loads((tmp / "digests" / (y + ".json")).read_text())
        chk("a 409 (the mail Worker already mailed this day) is recorded as sent, not tried again",
            r["notify"]["status"] == "sent" and r["notify"]["http"] == 409 and len(FakeNotify.calls) == 1, r["notify"])
        chk("the send holds a lock file in the digest dir, private", (tmp / ".notify.lock").exists()
            and (tmp / ".notify.lock").stat().st_mode & 0o077 == 0)
        (tmp / "digests" / (y + ".json")).unlink()
        FakeNotify.code, FakeNotify.calls, FakeNotify.exc = 202, [], http.client.InvalidURL("nonnumeric port")
        rc, out, err = guarded(ED.main, ["run", "--no-model"])
        r = json.loads((tmp / "digests" / (y + ".json")).read_text())
        chk("a bad notify setting (a malformed port: http.client.InvalidURL) is tried once and never marked for a resend",
            rc == 0 and r["notify"]["status"] == "failed" and not r["notify"].get("retry_later")
            and len(FakeNotify.calls) == 1, (rc, r["notify"], len(FakeNotify.calls)))
        (tmp / "digests" / (y + ".json")).unlink()
        FakeNotify.calls, FakeNotify.exc = [], ValueError("unknown url type")
        rc, out, err = guarded(ED.main, ["run", "--no-model"])
        r = json.loads((tmp / "digests" / (y + ".json")).read_text())
        chk("a bad notify setting (a ValueError: an unknown URL type) is tried once and never marked for a resend",
            rc == 0 and r["notify"]["status"] == "failed" and not r["notify"].get("retry_later")
            and len(FakeNotify.calls) == 1, (rc, r["notify"], len(FakeNotify.calls)))
        (tmp / "digests" / (y + ".json")).unlink()
        FakeNotify.calls, FakeNotify.exc = [], http.client.BadStatusLine("garbled")
        rc, out, err = guarded(ED.main, ["run", "--no-model"])
        r = json.loads((tmp / "digests" / (y + ".json")).read_text())
        chk("a garbled HTTP answer (an http.client error) is retried like a network error, not a crash", rc == 0
            and r["notify"]["status"] == "failed" and r["notify"].get("retry_later") and len(FakeNotify.calls) == 3,
            (rc, r.get("notify"), len(FakeNotify.calls)))
        FakeNotify.code, FakeNotify.exc = 202, None
    finally:
        FakeNotify.exc = None
        ED.urllib.request.urlopen, ED.NOTIFY_WAITS = real, waits
        for k in ("ERROR_DIGEST_NOTIFY_URL", "ERROR_DIGEST_NOTIFY_TOKEN_FILE"):
            os.environ.pop(k, None)
    shutil.rmtree(tmp, ignore_errors=True)


def test_tick(base):
    """The container's tick: one build and send a day, catch-up after a stop or an outage, never a second email."""
    tmp = Path(tempfile.mkdtemp(prefix="ed-tick-"))
    y = ED._yesterday()
    dj, ts = tmp / "digests" / (y + ".json"), tmp / ".tick.json"
    tf = tmp / "tok"
    tf.write_text("notify-secret\n")
    os.environ.update(LOKI_URL=base, LOKI_TOKEN="tok-test", ERROR_DIGEST_DIR=str(tmp),
                      ERROR_DIGEST_NOTIFY_URL="https://notify.test/send", ERROR_DIGEST_NOTIFY_TOKEN_FILE=str(tf))
    FakeLoki.logs = {"homebridge": [(ns_at(y, 4), "[Lutron] Failed to re-subscribe to events, error ECONNRESET")]}
    saved = (ED.urllib.request.urlopen, ED.NOTIFY_WAITS, ED.TICK_AT, ED.RESEND_EVERY_S, ED.BUILD_EVERY_S,
             ED.send_notify)
    ED.urllib.request.urlopen = FakeNotify(saved[0])
    ED.NOTIFY_WAITS = (0,)
    FakeNotify.code, FakeNotify.calls = 202, []

    def tick():
        return quiet(ED.main, ["tick", "--no-model"])

    def fresh():
        dj.unlink(missing_ok=True)
        ts.unlink(missing_ok=True)
        FakeNotify.calls = []
    try:
        ED.TICK_AT = (24, 0)
        rc, out, err = tick()
        chk("tick: before 05:07 nothing is built or sent", rc == 0 and not dj.exists() and not FakeNotify.calls)
        ED.TICK_AT = (0, 0)
        rc, out, err = tick()
        r = json.loads(dj.read_text())
        chk("tick: the first tick from 05:07 builds yesterday and sends it once", rc == 0
            and r["notify"]["status"] == "sent" and len(FakeNotify.calls) == 1, (rc, r.get("notify"), err))
        before = dj.read_text()
        for _ in range(3):
            tick()
        chk("tick: later ticks on a finished day build and send nothing", len(FakeNotify.calls) == 1
            and dj.read_text() == before and json.loads(ts.read_text()).get("builds") == 1)

        # stopped during the send (supervisord TERM between the send and the write): the digest is already on disk
        # as pending, and the next tick sends it from there without rebuilding
        fresh()

        def killed(rec, waits=None):
            raise KeyboardInterrupt
        ED.send_notify = killed
        try:
            tick()
        except KeyboardInterrupt:
            pass
        ED.send_notify = saved[5]
        r = json.loads(dj.read_text())
        chk("a run stopped during its send leaves the digest written, the send pending",
            r["notify"]["status"] == "pending" and not FakeNotify.calls, r.get("notify"))
        r["containers"]["marker"] = {"sigs": []}
        dj.write_text(json.dumps(r))
        rc, out, err = tick()
        r = json.loads(dj.read_text())
        chk("the next tick sends the pending message once, from the stored digest (not rebuilt)",
            r["notify"]["status"] == "sent" and r["notify"].get("resent") and len(FakeNotify.calls) == 1
            and "marker" in r["containers"], r.get("notify"))
        tick()
        chk("...and not again", len(FakeNotify.calls) == 1)

        # a send that failed for a reason worth retrying is sent again later, one try per tick, until it goes
        fresh()
        FakeNotify.code = 500
        tick()
        r = json.loads(dj.read_text())
        chk("a 5xx after the in-run retry: failed, marked retry_later", r["notify"]["status"] == "failed"
            and r["notify"].get("retry_later") and len(FakeNotify.calls) == 2, (r.get("notify"), FakeNotify.calls))
        ED.RESEND_EVERY_S = 3600
        tick()
        chk("not sent again before RESEND_EVERY_S", len(FakeNotify.calls) == 2)
        ED.RESEND_EVERY_S = 0
        tick()
        chk("sent again after it, one try", len(FakeNotify.calls) == 3)
        FakeNotify.code = 202
        tick()
        tick()
        r = json.loads(dj.read_text())
        chk("once the mail service is back: sent, and not again", r["notify"]["status"] == "sent"
            and len(FakeNotify.calls) == 4, (r.get("notify"), len(FakeNotify.calls)))
        fresh()
        FakeNotify.code = 400
        tick()
        tick()
        r = json.loads(dj.read_text())
        chk("a 400 (the request is wrong) is never resent", r["notify"]["status"] == "failed"
            and not r["notify"].get("retry_later") and len(FakeNotify.calls) == 1, (r.get("notify"), FakeNotify.calls))
        FakeNotify.code = 202
        ED.RESEND_EVERY_S = saved[3]

        # Loki down: the build is tried again every BUILD_EVERY_S, at most TICK_MAX_BUILDS times
        fresh()
        os.environ["LOKI_URL"] = "http://127.0.0.1:9"
        ED.BUILD_EVERY_S = 3600
        rcs = [tick()[0] for _ in range(3)]
        chk("Loki down: one try, then nothing until BUILD_EVERY_S", rcs == [1, 0, 0]
            and json.loads(ts.read_text())["builds"] == 1, (rcs, ts.read_text()))
        ED.BUILD_EVERY_S = 0
        rcs = [tick()[0] for _ in range(ED.TICK_MAX_BUILDS + 2)]
        chk("Loki down: at most TICK_MAX_BUILDS builds a day", rcs.count(1) == ED.TICK_MAX_BUILDS - 1
            and json.loads(ts.read_text())["builds"] == ED.TICK_MAX_BUILDS and not dj.exists(), (rcs, ts.read_text()))
        ts.unlink()
        os.environ["LOKI_URL"] = base
        tick()
        chk("Loki back: the next try builds and sends", json.loads(dj.read_text())["notify"]["status"] == "sent"
            and len(FakeNotify.calls) == 1)
        fresh()
        os.environ.pop("LOKI_URL")
        outs = [tick() for _ in range(3)]
        chk("no LOKI_URL: one line a day, then quiet", outs[0][0] == 2 and outs[1][0] == 0 and outs[2][0] == 0
            and not (outs[1][2] + outs[2][2]).strip() and not dj.exists(), outs)
        os.environ["LOKI_URL"] = base

        # an older image's 05:07 run already sent (or failed without retry_later): the new tick sends nothing
        fresh()
        quiet(ED.main, ["run", "--no-model"])
        r = json.loads(dj.read_text())
        r["notify"] = {"status": "failed", "http": 500, "at": r["notify"]["at"]}
        dj.write_text(json.dumps(r))
        FakeNotify.calls = []
        ED.RESEND_EVERY_S = 0
        tick()
        chk("a day built before the tick existed is neither rebuilt nor sent again", not FakeNotify.calls
            and json.loads(dj.read_text())["notify"]["status"] == "failed")
        chk("the tick state file is private", ts.stat().st_mode & 0o077 == 0)
    finally:
        (ED.urllib.request.urlopen, ED.NOTIFY_WAITS, ED.TICK_AT, ED.RESEND_EVERY_S, ED.BUILD_EVERY_S,
         ED.send_notify) = saved
        FakeNotify.code = 202
        for k in ("ERROR_DIGEST_NOTIFY_URL", "ERROR_DIGEST_NOTIFY_TOKEN_FILE"):
            os.environ.pop(k, None)
        os.environ["LOKI_URL"] = base
    shutil.rmtree(tmp, ignore_errors=True)


def test_send_past_midnight(base):
    """A run started before midnight whose build finishes after it still sends the day it built (round 4 F3)."""
    tmp = Path(tempfile.mkdtemp(prefix="ed-pastmid-"))
    y = ED._yesterday()
    nxt = (dt.date.fromisoformat(y) + dt.timedelta(days=1)).isoformat()
    tf = tmp / "tok"
    tf.write_text("notify-secret\n")
    os.environ.update(LOKI_URL=base, LOKI_TOKEN="tok-test", ERROR_DIGEST_DIR=str(tmp),
                      ERROR_DIGEST_NOTIFY_URL="https://notify.test/send", ERROR_DIGEST_NOTIFY_TOKEN_FILE=str(tf))
    FakeLoki.logs = {"homebridge": [(ns_at(y, 4), "[Lutron] Failed to re-subscribe to events, error ECONNRESET")]}
    seq = [y]
    saved = (ED._yesterday, ED.urllib.request.urlopen, ED.NOTIFY_WAITS)
    ED._yesterday = lambda: seq.pop(0) if seq else nxt      # the first look is before midnight, every later one after
    ED.urllib.request.urlopen = FakeNotify(saved[1])
    ED.NOTIFY_WAITS = (0,)
    FakeNotify.code, FakeNotify.calls = 202, []
    try:
        rc, out, err = guarded(ED.main, ["run", "--no-model"])
        r = json.loads((tmp / "digests" / (y + ".json")).read_text())
        chk("a run that crosses midnight while it builds still sends the day it built", rc == 0
            and (r.get("notify") or {}).get("status") == "sent" and len(FakeNotify.calls) == 1
            and FakeNotify.calls[0][2]["ref"] == y, (rc, r.get("notify"), len(FakeNotify.calls)))
    finally:
        ED._yesterday, ED.urllib.request.urlopen, ED.NOTIFY_WAITS = saved
        for k in ("ERROR_DIGEST_NOTIFY_URL", "ERROR_DIGEST_NOTIFY_TOKEN_FILE"):
            os.environ.pop(k, None)
    shutil.rmtree(tmp, ignore_errors=True)


def test_model_order(base):
    """The model job is queued before the daily message is sent, and wherever a run is stopped, a tick finishes what
    is left: the job at most once, the message once (round 4 F6). The queue is faked at error_digest's subprocess."""
    tmp = Path(tempfile.mkdtemp(prefix="ed-order-"))
    y = ED._yesterday()
    dj, ts, mk = tmp / "digests" / (y + ".json"), tmp / ".tick.json", tmp / "jobs" / (y + ".queued")
    tf = tmp / "tok"
    tf.write_text("notify-secret\n")
    os.environ.update(LOKI_URL=base, LOKI_TOKEN="tok-test", ERROR_DIGEST_DIR=str(tmp),
                      ERROR_DIGEST_NOTIFY_URL="https://notify.test/send", ERROR_DIGEST_NOTIFY_TOKEN_FILE=str(tf))
    FakeLoki.logs = {"homebridge": [(ns_at(y, 4), "[Lutron] Failed to re-subscribe to events, error ECONNRESET")]}
    yy = (dt.date.fromisoformat(y) - dt.timedelta(days=1)).isoformat()
    (tmp / "digests").mkdir(parents=True, exist_ok=True)     # a day before: the line is a NEW kind (no baseline), so
    (tmp / "digests" / (yy + ".json")).write_text(json.dumps({"day": yy, "containers": {}}))   # the model is asked
    order, stop_send = [], [False]

    class Sub:                    # ollama-queue.py enqueue: ok | fail (rc 1) | stop (TERM while it runs) | instant
        SubprocessError = ED.subprocess.SubprocessError
        mode, calls = "ok", 0

        @staticmethod
        def run(cmd, **kw):
            Sub.calls += 1
            order.append("queue")
            if Sub.mode == "stop":
                raise KeyboardInterrupt
            if Sub.mode == "instant":           # the job runs at once and the runner writes its lines
                rec = json.loads(dj.read_text())
                rec["model"] = {"status": "done", "model": "m-test", "lines": {"k": "probably fine"}}
                ED.write_day(tmp, rec)
            ok = Sub.mode != "fail"
            return types.SimpleNamespace(returncode=0 if ok else 1, stdout="enqueued 0123456789ab\n" if ok else "",
                                         stderr="")

    saved = (ED.subprocess, ED.urllib.request.urlopen, ED.NOTIFY_WAITS, ED.TICK_AT, ED.send_notify)

    def send(rec, waits=None):
        order.append("send")
        if stop_send[0]:
            raise KeyboardInterrupt
        return saved[4](rec, waits=waits)
    ED.subprocess, ED.send_notify = Sub, send
    ED.urllib.request.urlopen = FakeNotify(saved[1])
    ED.NOTIFY_WAITS, ED.TICK_AT = (0,), (0, 0)

    def fresh():
        for f in (dj, ts, mk):
            f.unlink(missing_ok=True)
        order.clear()
        Sub.mode, Sub.calls, stop_send[0] = "ok", 0, False
        FakeNotify.code, FakeNotify.calls = 202, []

    def stopped(argv):
        try:
            return guarded(ED.main, argv)
        except KeyboardInterrupt:
            return "stopped"

    def tick():
        return guarded(ED.main, ["tick", "--model", "m-test"])
    try:
        fresh()
        rc, out, err = guarded(ED.main, ["run", "--model", "m-test"])
        r = json.loads(dj.read_text())
        chk("model order: the job is queued before the daily message is sent", rc == 0 and order == ["queue", "send"]
            and (r.get("notify") or {}).get("status") == "sent" and (r.get("model") or {}).get("status") == "pending" and mk.exists(),
            (rc, order, r.get("notify"), r.get("model")))

        fresh()
        stop_send[0] = True
        res = stopped(["tick", "--model", "m-test"])
        stop_send[0] = False
        r = json.loads(dj.read_text())
        chk("model order: a tick's run stopped during its send has already queued the job", res == "stopped"
            and Sub.calls == 1 and mk.exists() and (r.get("notify") or {}).get("status") == "pending", (res, order, r.get("notify")))
        tick()
        tick()
        r = json.loads(dj.read_text())
        chk("...the next tick sends the message once and queues no second job", Sub.calls == 1
            and len(FakeNotify.calls) == 1 and (r.get("notify") or {}).get("status") == "sent", (order, r.get("notify")))

        fresh()
        Sub.mode = "stop"
        res = stopped(["tick", "--model", "m-test"])
        Sub.mode = "ok"
        r = json.loads(dj.read_text())
        chk("model order: a run stopped while it queues the job has sent nothing; the digest says both are to do",
            res == "stopped" and not mk.exists() and (r.get("model") or {}).get("status") == "pending"
            and (r.get("notify") or {}).get("status") == "pending" and not FakeNotify.calls, (res, order, r.get("notify")))
        for _ in range(3):
            tick()
        r = json.loads(dj.read_text())
        chk("...the next tick queues the job once, then sends the message once", Sub.calls == 2 and mk.exists()
            and order[-2:] == ["queue", "send"] and len(FakeNotify.calls) == 1 and (r.get("notify") or {}).get("status") == "sent"
            and json.loads(ts.read_text()).get("model_requeued"), (order, r.get("notify")))

        fresh()
        Sub.mode = "stop"
        stopped(["tick", "--model", "m-test"])
        Sub.mode = "fail"
        tick()
        tick()
        r = json.loads(dj.read_text())
        chk("...a requeue that fails is recorded (model failed), tried once, and the message still goes",
            Sub.calls == 2 and (r.get("model") or {}).get("status") == "failed" and (r.get("notify") or {}).get("status") == "sent", (order, r))

        fresh()
        Sub.mode = "stop"
        stopped(["run", "--model", "m-test"])
        Sub.mode = "ok"
        tick()
        chk("model order: a stopped run the tick did not start is not requeued (its job may be queued elsewhere)",
            Sub.calls == 1 and not mk.exists(), order)

        fresh()
        Sub.mode = "fail"
        guarded(ED.main, ["run", "--model", "m-test"])
        r = json.loads(dj.read_text())
        chk("model order: a job that cannot be queued is recorded as failed, and the message still goes",
            (r.get("model") or {}).get("status") == "failed" and (r.get("notify") or {}).get("status") == "sent" and not mk.exists(),
            (r.get("model"), r.get("notify")))

        fresh()
        Sub.mode = "instant"
        guarded(ED.main, ["run", "--model", "m-test"])
        r = json.loads(dj.read_text())
        chk("model order: lines the job writes before the send are kept by the send's write",
            (r.get("model") or {}).get("status") == "done" and (r.get("notify") or {}).get("status") == "sent", (r.get("model"), r.get("notify")))
    finally:
        ED.subprocess, ED.urllib.request.urlopen, ED.NOTIFY_WAITS, ED.TICK_AT, ED.send_notify = saved
        FakeNotify.code = 202
        for k in ("ERROR_DIGEST_NOTIFY_URL", "ERROR_DIGEST_NOTIFY_TOKEN_FILE"):
            os.environ.pop(k, None)
    shutil.rmtree(tmp, ignore_errors=True)


def test_notify_lock():
    """The lock really excludes: a resend waits for a holder (a run mid-send), then sees its result."""
    import fcntl
    tmp = Path(tempfile.mkdtemp(prefix="ed-lock-"))
    (tmp / "digests").mkdir()
    y = ED._yesterday()
    dj = tmp / "digests" / (y + ".json")
    dj.write_text(json.dumps({"day": y, "containers": {}, "alerts": {"owner": [{"what": "x"}], "held": []},
                              "notify": {"status": "pending"}}))
    fd = os.open(str(tmp / ".notify.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    calls, done = [], threading.Event()
    real = ED.send_notify
    ED.send_notify = lambda rec, waits=None: calls.append(1) or {"status": "sent"}
    try:
        th = threading.Thread(target=lambda: (ED._resend(tmp, y), done.set()), daemon=True)
        th.start()
        time.sleep(0.4)
        chk("a resend blocks while another holder has the lock", not done.is_set() and not calls)
        r = json.loads(dj.read_text())
        r["notify"] = {"status": "sent"}       # the holder (a run) finished its send
        dj.write_text(json.dumps(r))
        os.close(fd)
        th.join(5)
        chk("...and once it is released, re-reads under the lock and sends nothing", done.is_set() and not calls)
    finally:
        ED.send_notify = real
    shutil.rmtree(tmp, ignore_errors=True)


def test_mail_sample():
    cases = [("Import failed for 'A Title (2019)'", "'<q>'", "Title"),
             ('Album "Some Album" not found', '"<q>"', "Some Album"),
             ("could not move /data/media/Some Folder/x.mkv: denied", "move <path>", "Some Folder"),
             ("cannot open C:\\Downloads\\x.mkv", "open <path>", "Downloads"),
             ("grab Some.Show.S01E02.1080p.WEB-GRP failed", "grab <name> failed", "Show"),
             ("GET https://api.example.test/v2/users/77/orders failed", "https://api.example.test/…", "users"),
             ("GET http://192.0.2.7:8080/api/v1/items/77 failed, will retry", "<ip>/… failed, will retry", "api"),
             ('Album "Some \\"Live\\" Album" not found', '"<q>" not found', "Live"),
             ("could not open:/data/media/Some Folder/x.mkv", "open:<path>", "Some"),
             ("missing ./media/Some Folder/x.mkv", "missing <path>", "Some"),
             ("could not move media/Movies/Some Folder/x.mkv: denied", "move <path>", "Movies"),
             ("cannot open \\\\nas\\media\\Some Folder\\x.mkv", "open <path>", "Some"),
             ("bad link file:///data/media/Some Folder/x.mkv", "link <path>", "Some"),
             ("import failed (path=/data/media/Some Folder/x.mkv)", "(path=<path>", "Some"),
             ('copy "C:\\dir\\" "Some Name" failed', '"<q>" failed', "Some"),
             ("cannot open //nas/media/Some Folder/x.mkv", "open <path>", "Some"),
             ('cannot map "One Name" to "Two Name"', '"<q>" to "<q>"', "Name")]
    for line, want, gone in cases:
        got = ED.mail_sample(ED.shape(line))
        chk("mail sample folds %r" % want, want in got and gone not in got, got)
    keep = "[Lutron] Failed to re-subscribe to events, error ECONNRESET; N/N tries"
    eq("mail sample leaves a plain error line alone", ED.mail_sample(keep), keep)


def test_midnight(base):
    """A Deluge outage from 23:35 to 00:10: the shipped rule (sustain 30) holds it on day 1 (20 min) and sends it on
    day 2, measured whole (35 min), with Loki asked for the lines before midnight."""
    tmp = Path(tempfile.mkdtemp(prefix="ed-midnight-"))
    d1, d2 = "2026-11-05", "2026-11-06"
    line = "[Warn] Deluge: Unable to connect to Deluge, please check your settings"
    FakeLoki.logs = {"sonarr": [(ns_at(d1, 23, mm), line) for mm in range(35, 60, 5)] +
                               [(ns_at(d2, 0, mm), line) for mm in range(0, 15, 5)]}
    lk, ar = ED.Loki(base, "tok-test"), ED.alert_rules(tmp)
    r1 = ED.build_day(lk, d1, tmp, ED.noise_rules(tmp), say=lambda *a: None, arules=ar)
    r2 = ED.build_day(lk, d2, tmp, ED.noise_rules(tmp), say=lambda *a: None, arules=ar)
    what = "Sonarr/Radarr/Lidarr could not reach Deluge"
    chk("midnight: day 1 holds the 20 min it saw", [i["what"] for i in r1["alerts"]["held"]] == [what], r1["alerts"])
    o2 = r2["alerts"]["owner"]
    chk("midnight: day 2 sends it, the run measured whole (35 min), today's 3 lines counted",
        [i["what"] for i in o2] == [what] and o2[0]["longest_min"] == 35.0 and o2[0]["count"] == 3, r2["alerts"])
    FakeLoki.logs = {"sonarr": [(ns_at(d2, 0, 30), line)]}
    FakeLoki.calls = []
    ED.build_day(lk, d2, tmp, ED.noise_rules(tmp), say=lambda *a: None, arules=ar)
    chk("midnight: no look back when the first line is more than the gap after midnight",
        sum(1 for pth, q in FakeLoki.calls if pth.endswith("query_range")) == 1, FakeLoki.calls)
    shutil.rmtree(tmp, ignore_errors=True)


def test_build_and_new(base, tmp):
    os.environ.update(LOKI_URL=base, LOKI_TOKEN="tok-test", ERROR_DIGEST_DIR=str(tmp))
    d1, d2, d3 = "2026-11-01", "2026-11-02", "2026-11-03"
    FakeLoki.images = {"priceless_brattain": "rclone/rclone", "sharp_visvesvaraya": "rclone/rclone"}
    FakeLoki.logs = {
        "app": [(ns_at(d1, 1), "db connect failed after 3 tries"), (ns_at(d1, 2), "db connect failed after 9 tries"),
                (ns_at(d1, 3), "INFO all good, 0 errors"),
                (ns_at(d2, 1), "db connect failed after 4 tries"), (ns_at(d2, 5), "disk full: write error on /data"),
                (ns_at(d3, 1), "db connect failed after 1 tries")],
        "arr-webhook": [(ns_at(d2, 4), "WARNING Seed floor 2d: removal deferred"),
                        (ns_at(d2, 6), "sync to deluge failed: timeout")],
        "sonarr": [(ns_at(d2, 3), "[Warn] HealthCheckService: Indexers unavailable due to failures")],
        "quiet": [(ns_at(d2, 3), "all fine")],
        "priceless_brattain": [(ns_at(d3, 2), "[ERROR] tile build failed: no admin table")],
        "sharp_visvesvaraya": [(ns_at(d3, 7), "[ERROR] tile build failed: no admin table")],
    }
    ED.PAGE = 2   # forces paging through query_range
    rc, out, err = quiet(ED.main, ["backfill", "--days", "0"])
    chk("backfill --days 0 does nothing", rc == 0, out + err)
    for d in (d1, d2, d3):
        rc, out, err = quiet(ED.main, ["run", "--day", d, "--no-model"])
        chk("run %s rc 0" % d, rc == 0, out + err)
    r1 = json.loads((tmp / "digests" / (d1 + ".json")).read_text())
    r2 = json.loads((tmp / "digests" / (d2 + ".json")).read_text())
    r3 = json.loads((tmp / "digests" / (d3 + ".json")).read_text())
    chk("the shipped noise rules apply with no noise.json in the digest dir", not (tmp / "noise.json").exists())
    a1 = r1["containers"]["app"]
    chk("day 1: two lines, one kind, the '0 errors' INFO line is not an error",
        a1["sigs"][0]["count"] == 2 and len(a1["sigs"]) == 1 and a1["benign"] == 1, a1)
    chk("day 1 is the baseline: nothing marked new", r1["baseline"] and not any(s["new"] for s in a1["sigs"]))
    a2 = r2["containers"]["app"]
    new2 = {s["text"]: s["new"] for s in a2["sigs"]}
    chk("day 2: the repeated kind is not new, the new one is",
        new2.get("db connect failed after N tries") is False and new2.get("disk full: write error on /data") is True, new2)
    w = r2["containers"]["arr-webhook"]
    chk("routine lines are folded (counted, never a kind)", w["routine"] == 1 and len(w["sigs"]) == 1 and w["sigs"][0]["new"], w)
    chk("skip lines are left out (counted as skipped)", r2["containers"]["sonarr"]["skipped"] == 1
        and not r2["containers"]["sonarr"]["sigs"], r2["containers"].get("sonarr"))
    chk("a container with no error lines is not in the digest", "quiet" not in r2["containers"])
    chk("day 3: history covers both earlier days", r3["history_days"] == [d1, d2] and not r3["baseline"], r3["history_days"])
    oo = r3["containers"].get(ED.ONE_OFF) or {}
    chk("docker-named one-off containers share one heading and one kind",
        oo.get("names") == ["priceless_brattain", "sharp_visvesvaraya"] and len(oo.get("sigs") or []) == 1
        and oo["sigs"][0]["count"] == 2 and "priceless_brattain" not in r3["containers"], r3["containers"].keys())
    md3 = (tmp / "digests" / (d3 + ".md")).read_text()
    chk("the one-off heading counts its runs and names the image, not the random names",
        "### (one-off containers, 2 runs, image rclone/rclone)" in md3 and "priceless_brattain" not in md3
        and oo.get("runs") == 2 and oo.get("images") == ["rclone/rclone"], md3)
    chk("only docker's own adjective_name pattern is one-off",
        [ED.group_of(x) for x in ("home_assistant", "ollama-queue", "sharp_visvesvaraya", "zen_lovelace2")]
        == ["home_assistant", "ollama-queue", ED.ONE_OFF, ED.ONE_OFF])
    md = (tmp / "digests" / (d2 + ".md")).read_text()
    chk("markdown: headline counts new kinds, the new error is listed under its container",
        "2 new kinds of error" in md and "### app" in md and "disk full" in md and "## Known noise" in md, md)
    chk("markdown: routine and left-out counts are shown", "arr-webhook: 1 routine line" in md and "sonarr: 1 left out" in md, md)
    chk("files are private (0600)", oct((tmp / "digests" / (d2 + ".json")).stat().st_mode & 0o777) == "0o600")
    chk("the bearer token was sent on every Loki call", set(FakeLoki.seen_auth) == {"Bearer tok-test"}, set(FakeLoki.seen_auth))
    pages = [q for p, q in FakeLoki.calls if p.endswith("query_range") and 'container="app"' in q["query"]]
    chk("query_range paged (limit 2) and asked forward", len(pages) >= 2 and all(q["direction"] == "forward" for q in pages))
    ED.PAGE = 5000
    old_cap = ED.LINE_CAP
    ED.LINE_CAP = 1
    FakeLoki.logs["app"].append((ns_at(d1, 4), "db connect failed after 5 tries"))
    rows, capped = ED.Loki(base, "tok-test").lines("app", *ED.day_bounds(d1))
    chk("per-container cap: stops and says capped", len(rows) == 1 and capped, (rows, capped))
    ED.LINE_CAP = old_cap
    os.environ["LOKI_TOKEN"] = "wrong"
    rc, out, err = quiet(ED.main, ["run", "--day", d1, "--no-model"])
    chk("a 401 from Loki: rc 1, says so, prints no token", rc == 1 and "401" in err and "wrong" not in out + err, out + err)
    os.environ["LOKI_TOKEN"] = "tok-test"
    os.environ.pop("LOKI_URL")
    os.environ.pop("LOGQ_URL", None)
    rc, out, err = quiet(ED.main, ["run", "--day", d1, "--no-model"])
    chk("no Loki URL: rc 2 with the setting to fix", rc == 2 and "LOKI_URL" in err, err)
    os.environ["LOKI_URL"] = base
    rc, out, err = quiet(ED.main, ["run", "--day", "11/03/2026", "--no-model"])
    chk("a bad --day is refused", rc == 2 and "bad --day" in err, err)
    rc, out, err = quiet(ED.main, ["show", "--day", d2])
    chk("show prints the digest", rc == 0 and out == md)
    rc, out, err = quiet(ED.main, ["grading", "--days", "3"])
    return r2


def test_model_step(tmp, r2, obase):
    day = r2["day"]
    items = ED.model_items(r2)
    chk("the model is asked only about NEW kinds", sorted(items) == ["app", "arr-webhook"]
        and [s["text"] for s in items["app"]] == ["disk full: write error on /data"], items)
    asked = []

    def ans(body):
        asked.append(body)
        user = body["messages"][1]["content"]
        ids = [l.split("id ", 1)[1].split(" ", 1)[0] for l in user.splitlines() if l.startswith("- id ")]
        lines = [{"id": i, "meaning": "Likely the cache pool filled up. Check free space on it." if "disk" in user else "unclear"}
                 for i in ids]
        lines.append({"id": "deadbeef00", "meaning": "invented"})
        return 200, {"message": {"role": "assistant", "content": json.dumps({"lines": lines})}}

    FakeOllama.answer = ans
    task = tmp / "t.json"
    task.write_text(json.dumps({"day_json": str(tmp / "digests" / (day + ".json"))}))
    rc, out, err = quiet(RUN.main, ["--model", "m:8b", "--host", obase, "--task-file", str(task)])
    rec = json.loads((tmp / "digests" / (day + ".json")).read_text())
    m = rec.get("model") or {}
    disk = [s for s in rec["containers"]["app"]["sigs"] if "disk" in s["text"]][0]
    chk("runner: one call per container with new kinds", rc == 0 and len(asked) == 2, (rc, len(asked), out, err))
    chk("runner: the meaning lands on the right kind; 'unclear' and unknown ids are dropped",
        m.get("status") == "done" and m.get("lines") == {disk["id"]: "Likely the cache pool filled up. Check free space on it."},
        m)
    chk("runner: asks for JSON with thinking off and a low temperature",
        asked[0].get("format", {}).get("type") == "object" and asked[0].get("think") is False
        and asked[0]["options"]["temperature"] <= 0.2)
    chk("runner: prints counts only, never log text", "disk" not in out and "kinds asked" in out, out)
    md = (tmp / "digests" / (day + ".md")).read_text()
    chk("the digest shows the model line under the new kind", "Probably: Likely the cache pool filled up" in md, md)
    chk("the model prompt has no secrets or raw times (only signatures)",
        all("2026" not in b["messages"][1]["content"] for b in asked))

    # a model that refuses `think` gets one retry without it
    seen = []

    def no_think(body):
        seen.append("think" in body)
        if "think" in body:
            return 400, {"error": "model does not support thinking"}
        return 200, {"message": {"content": json.dumps({"lines": []})}}

    FakeOllama.answer = no_think
    rc, out, err = quiet(RUN.main, ["--model", "m", "--host", obase, "--task-file", str(task)])
    chk("a 400 about thinking: retried once without think", seen[:2] == [True, False] and rc == 0, (seen, rc, out))

    FakeOllama.answer = lambda b: (500, {"error": "boom"})
    naps = []
    RUN.SLEEP = naps.append
    rc, out, err = quiet(RUN.main, ["--model", "m", "--host", obase, "--task-file", str(task)])
    rec = json.loads((tmp / "digests" / (day + ".json")).read_text())
    chk("every call failing: rc 1, digest says the model failed, plain counts kept",
        rc == 1 and rec["model"]["status"] == "failed" and "No model notes today" in
        (tmp / "digests" / (day + ".md")).read_text() and rec["containers"]["app"]["sigs"], (rc, rec.get("model")))
    chk("a 500 is retried once after a (fake) pause, never a real 10 s sleep", naps and set(naps) == {10}, naps)

    # a Darkbloom endpoint: the call goes through darkbloom_chat; its RuntimeError is a failed call, not a crash
    import darkbloom_chat as dbk
    old, sent = (dbk.is_darkbloom, dbk.chat), []
    try:
        dbk.is_darkbloom = lambda h: h == "http://db.test"

        def dchat(host, model, system, user, schema=None, temperature=None, timeout=None, **k):
            sent.append((host, schema is RUN.SCHEMA, temperature))
            return json.dumps({"lines": []}), "stop"
        dbk.chat = dchat
        rc, out, err = quiet(RUN.main, ["--model", "m", "--host", "http://db.test", "--task-file", str(task)])
        chk("Darkbloom host: calls go through darkbloom_chat with the schema",
            rc == 0 and sent and sent[0] == ("http://db.test", True, 0.1), (rc, sent, out))

        def down(*a, **k):
            raise RuntimeError("endpoint down")
        dbk.chat = down
        rc, out, err = quiet(RUN.main, ["--model", "m", "--host", "http://db.test", "--task-file", str(task)])
        chk("Darkbloom down: every call failed, rc 1, no crash", rc == 1, (rc, out, err))
    finally:
        dbk.is_darkbloom, dbk.chat = old
    chk("runner parse: prose around JSON still parses; overlong lines are cut",
        RUN.parse('sure: {"lines":[{"id":"a","meaning":"' + "w " * 40 + '"}]}', {"a"})["a"].endswith("…"))

    # enqueue: the command and the write order
    calls = []

    class R:
        returncode, stdout = 0, "enqueued 0123456789ab  error-digest-20261102  model=m host=unraid\n"

    real = ED.subprocess.run
    ED.subprocess.run = lambda cmd, **k: calls.append(cmd) or R
    try:
        rc, out, err = quiet(ED.main, ["run", "--day", day, "--model", "m:8b"])
    finally:
        ED.subprocess.run = real
    cmd = calls[0] if calls else []
    chk("run with a model queues ONE job: allowlisted runner, Darkbloom lane, research kind, label per day",
        rc == 0 and len(calls) == 1 and cmd[cmd.index("--runner") + 1].endswith("error-digest-runner.py")
        and cmd[cmd.index("--host") + 1] == "darkbloom" and cmd[cmd.index("--task-kind") + 1] == "research"
        and cmd[cmd.index("--label") + 1] == "error-digest-20261102" and "model job 0123456789ab queued" in out, (cmd, out))
    rec = json.loads((tmp / "digests" / (day + ".json")).read_text())
    chk("the digest is written (model pending) BEFORE the job is queued and left alone after",
        rec["model"] == {"status": "pending", "model": "m:8b"}, rec["model"])

    class Bad:
        returncode, stdout = 3, "[queue] REFUSED\n"

    ED.subprocess.run = lambda cmd, **k: Bad
    try:
        rc, out, err = quiet(ED.main, ["run", "--day", day, "--model", "m:8b"])
    finally:
        ED.subprocess.run = real
    rec = json.loads((tmp / "digests" / (day + ".json")).read_text())
    chk("a refused enqueue leaves plain counts and says so", rc == 0 and rec["model"]["status"] == "failed", rec["model"])


def test_supervisor_and_allowlist():
    q = (BIN / "ollama-queue.py").read_text()
    chk("the runner is allowlisted in the queue", 'str(Path.home() / "bin" / "error-digest-runner.py")' in q)
    sup = (BIN / "queue-image" / "supervisord.conf").read_text()
    chk("the container runs the digest tick (daily build plus catch-up)", "[program:error-digest]" in sup
        and "every.sh 300 nice -n 10 python3 %(ENV_HOME)s/bin/error_digest.py tick" in sup)
    man = (BIN / "queue-image" / "MANIFEST").read_text().split()
    chk("the image ships the digest files", all(f in man for f in ("error_digest.py", "error-digest-runner.py",
                                                                    "error_digest_noise.json")), man[:5])


class FakeQueueApi(http.server.BaseHTTPRequestHandler):
    reply = None       # callable(path, query) -> (code, body bytes)
    seen = []          # (path, query, Authorization)

    def log_message(self, *a):
        pass

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        FakeQueueApi.seen.append((u.path, u.query, self.headers.get("Authorization")))
        code, b = FakeQueueApi.reply(u.path, u.query)
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b)


def test_api_read():
    tmp = Path(tempfile.mkdtemp(prefix="ed-api-"))
    eq("api: no digests dir -> an empty list, not an error", ED.api_read("", tmp), (200, {"days": []}))
    d = tmp / "digests"
    d.mkdir()
    al = {"owner": [{"what": "a"}], "claude": [{"what": "b"}], "held": [{"what": "c"}, {"what": "d"}],
          "new_for_claude": [{"container": "x", "id": "1", "count": 2, "text": "t"}], "new_for_claude_more": 3}
    (d / "2026-11-10.json").write_text(json.dumps({"day": "2026-11-10", "alerts": al, "model": {"status": "done", "model": "m"},
                                                   "notify": {"status": "failed", "why": "https://hook.example/SECRET"}}))
    (d / "2026-11-10.md").write_text("# digest 10\n")
    (d / "2026-11-11.json").write_text(json.dumps({"day": "2026-11-11"}))
    (d / "2026-11-12.json").write_text("[1, 2]")
    (d / "2026-11-13.json").write_text("{not json")
    (d / "notes.json").write_text("{}")
    (d / "2026-11-1x.json").write_text("{}")
    (d / "2026-11-10.json.tmp").write_text("{}")
    st, obj = ED.api_read("", tmp)
    eq("api: list is newest first, only real day files", (st, [r["day"] for r in obj["days"]]),
        (200, ["2026-11-13", "2026-11-12", "2026-11-11", "2026-11-10"]), obj)
    r10 = obj["days"][-1]
    eq("api: list counts (for Claude = claude + new + more)", (r10["owner"], r10["claude"], r10["held"]), (1, 5, 2), r10)
    eq("api: only the send and model statuses are passed on", (r10["notify"], r10["model"]), ("failed", "done"), r10)
    chk("api: nothing else of the send record leaks", "SECRET" not in json.dumps(obj), obj)
    eq("api: damaged or non-object records count as empty", [(r["owner"], r["notify"]) for r in obj["days"][:2]],
        [(0, None), (0, None)], obj)
    st, obj = ED.api_read("day=2026-11-10", tmp)
    eq("api: a day -> its Markdown and routed items", (st, obj["md"], obj["alerts"]["claude"], obj["md_truncated"]),
        (200, "# digest 10\n", [{"what": "b"}], False), obj)
    eq("api: a day keeps the send record private too", ("SECRET" not in json.dumps(obj), obj["notify"]), (True, "failed"))
    eq("api: a day with JSON but no Markdown -> empty md",
        (lambda r: (r[0], r[1]["md"]))(ED.api_read("day=2026-11-11", tmp)), (200, ""))
    eq("api: a day with nothing -> 404", ED.api_read("day=2026-11-20", tmp)[0], 404)
    bad = ["day=..%2F..%2Fetc%2Fpasswd", "day=2026-11-10%0A", "day=2026-13-40", "day=2026-11-10%2F..%2F..%2Fx",
           "day=20261110", "day=2026-11-1x", "day=%2Ftmp%2Fx"]
    eq("api: anything but a real YYYY-MM-DD -> 400", [ED.api_read(q, tmp)[0] for q in bad], [400] * len(bad))
    (d / "2026-11-14.md").write_text("x" * (ED.API_MAX_MD + 10))
    st, obj = ED.api_read("day=2026-11-14", tmp)
    eq("api: Markdown is capped", (st, len(obj["md"]), obj["md_truncated"]), (200, ED.API_MAX_MD, True))
    for k in range(20):
        (d / ("2026-10-%02d.json" % (k + 1))).write_text("{}")
    eq("api: the list stops at API_DAYS", len(ED.api_read("", tmp)[1]["days"]), ED.API_DAYS)
    old = ED.digest_dir
    ED.digest_dir = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    try:
        eq("api: an unexpected error -> 500 with the type only", ED.api_read(""), (500, {"error": "RuntimeError"}))
    finally:
        ED.digest_dir = old
    shutil.rmtree(tmp, ignore_errors=True)


def test_remote_show():
    import types
    srv, base = serve(FakeQueueApi)
    fake = types.ModuleType("queue_config")
    fake.queue_api = lambda: (base, "tok-remote")
    fake.queue_api_headers = lambda: {"Authorization": "Bearer tok-remote"}
    fake.queue_is_remote = lambda: True
    saved_mod, saved_dir = sys.modules.get("queue_config"), os.environ.pop("ERROR_DIGEST_DIR", None)
    sys.modules["queue_config"] = fake
    try:
        eq("remote: used when the queue is on another machine", ED._use_remote(), True)
        os.environ["ERROR_DIGEST_DIR"] = "/nonexistent"
        eq("remote: never when ERROR_DIGEST_DIR is set (the container, the tests)", ED._use_remote(), False)
        os.environ.pop("ERROR_DIGEST_DIR")
        FakeQueueApi.reply = lambda path, q: (200, json.dumps(
            {"day": "2026-11-10", "md": "# remote digest\n", "md_truncated": False}).encode())
        rc, out, err = quiet(ED.main, ["show", "--day", "2026-11-10"])
        eq("remote show prints the served Markdown", (rc, out), (0, "# remote digest\n"), err)
        eq("remote show asks for that day with the queue token",
            FakeQueueApi.seen[-1], ("/api/error-digest", "day=2026-11-10", "Bearer tok-remote"))
        chk("remote show never prints the token", "tok-remote" not in out + err)
        FakeQueueApi.reply = lambda path, q: (200, json.dumps({"days": [
            {"day": "2026-11-10", "owner": 1, "claude": 5, "held": 2, "notify": "sent", "model": "done"}]}).encode())
        rc, out, err = quiet(ED.main, ["days"])
        eq("remote days lists the counts", (rc, out.strip()),
            (0, "2026-11-10  for you 1, for Claude 5, held 2, message sent, model done"), err)
        eq("remote days asks without a day", FakeQueueApi.seen[-1][:2], ("/api/error-digest", ""))
        FakeQueueApi.reply = lambda path, q: (404, b"not found")
        rc, out, err = quiet(ED.main, ["show", "--day", "2026-11-10"])
        chk("remote show on an older image says the route is missing", rc == 1 and "older image" in err, err)
        FakeQueueApi.reply = lambda path, q: (404, json.dumps({"error": "no digest for 2026-11-10"}).encode())
        rc, out, err = quiet(ED.main, ["show", "--day", "2026-11-10"])
        chk("remote show with no digest for the day says so", rc == 1 and "no digest for 2026-11-10" in err, err)
        FakeQueueApi.reply = lambda path, q: (401, json.dumps({"ok": False, "error": "unauthorized"}).encode())
        rc, out, err = quiet(ED.main, ["days"])
        chk("remote days on a refused token: rc 1, says 401, no token", rc == 1 and "401" in err
            and "tok-remote" not in out + err, err)
        srv.shutdown()
        srv.server_close()
        rc, out, err = quiet(ED.main, ["show", "--day", "2026-11-10"])
        chk("remote show with the queue down: rc 1, says it did not answer", rc == 1 and "did not answer" in err, err)
    finally:
        if saved_mod is not None:
            sys.modules["queue_config"] = saved_mod
        else:
            sys.modules.pop("queue_config", None)
        if saved_dir is not None:
            os.environ["ERROR_DIGEST_DIR"] = saved_dir


def test_noise_dec2():
    """12-02 review of the 11-28..12-01 digests: recurring harmless kinds folded, catch-all alerts skip folded lines."""
    nz = ED.load_noise(BIN / "error_digest_noise.json")
    ar = ED.load_alerts(BIN / "error_digest_alerts.json")
    folded = [
        ("searxng", "2026-12-01 18:25:31,592 WARNING:searx.engines.duckduckgo: ErrorContext('searx/engines/duckduckgo.py', 477, 'raise X')"),
        ("searxng", "2026-12-01 21:40:29,000 WARNING:searx.network.brave: HTTP Request failed: GET https://search.brave.com/search?q=weather"),
        ("searxng", "2026-12-01 21:40:29,000 WARNING:searx.engines.google cse: ErrorContext('searx/engines/google_cse.py', 1, 'raise Y')"),
        ("binhex-jackett", "12-01 10:38:15 Warn Some of the categories provided are unsupported in TorrentLeech: 3010,3030,3040"),
        ("binhex-deluge", "KeyError: 'd0dcb3f24afb5db638e2452aefd96e57c38d8efb'"),
        ("reselling-app-1", "[walmart] pageerror: Minified React error #418; visit https://reactjs.org/docs/error-decoder.html"),
        ("reselling-app-1", "[walmart/page:warning] [.WebGL-0x1]GL Driver Message (OpenGL, Performance): GPU stall"),
        ("reselling-app-1", "WARN stopped: app (exit status 0)"),
        ("reselling-app-1", "FatalError: `Termination signal` is detected by the operating system."),
        ("reselling-app-1", '{"level":"warn","logger":"http","msg":"HTTP/3 skipped because it requires TLS","addr":":8088"}'),
        ("VoidAuth", "(Use `node --trace-warnings ...` to show where the warning was created)"),
        ("scrypted", "(Use `node --trace-deprecation ...` to show where the warning was created)"),
        ("scrypted", "rebroadcast error Error: timeout waiting for data, killing parser session"),
        ("scrypted", "[Backyard Pool] Video codec is not h264. If there are errors, try changing your camera's encoder output."),
        ("nominatim", "[2026-12-01 +0000] [9] [WARNING] ASGI app factory detected. Using it, but please consider setting the --factory flag explicitly."),
        ("nextcloud", "[WARN] Plugin 'libjanus_audiobridge.so' has been disabled, skipping..."),
        ("logstack", 'level=error ts=x caller=scheduler_processor.go:111 component=querier msg="error processing requests from scheduler" err="rpc error: code = Canceled desc = context canceled"'),
        ("logstack", 'level=warn ts=x caller=retry.go:125 org_id=fake msg="received an error but not a retryable code" code=Code(400) err="rpc error: code = Code(400) desc = parse error : stage"'),
        ("tiering", "2026-11-30 WARNING offload.wiring: TIERING_SINGLE_PROVIDER: no secondary NNTP provider; every STAT runs on the primary alone"),
        ("altmount", 'time=x level=ERROR msg="Failed to stop health worker" error="health worker not running"'),
        ("Plex-Media-Server", "Starting Plex Media Server. . . (you can ignore the libusb_init error)"),
        ("Plex-Media-Server", "Critical: libusb_init failed"),
        ("homebridge", "dbus-daemon[27]: [system] org.freedesktop.DBus.Error.AccessDenied: Failed to set fd limit to 65536"),
        ("CloudflaredTunnel", 'ERR Request failed error="stream 123 canceled by remote with error code 0" connIndex=1 dest=https://x/library'),
    ]
    bad = [(c, l[:60]) for c, l in folded if ED.noise_action(nz, c, l) != "routine"]
    chk("the 12-02 recurring harmless kinds are folded as routine", not bad, bad)
    kept = [
        ("reselling-app-1", "WARN exited: app (exit status 1; not expected)"),
        ("binhex-deluge", "KeyError: 'category'"),
        ("altmount", 'time=x level=ERROR msg="Item failed" component=importer-service queue_id=3'),
        ("CloudflaredTunnel", 'ERR error="Unable to reach the origin service. dial tcp 198.51.100.212:32400: connect: no route to host"'),
        ("logstack", 'level=error caller=distributor.go:1 msg="push failed" err="ingester unavailable"'),
        ("scrypted", "[Doorbell] RTSP prebuffer session x with error Error: connect ECONNREFUSED"),
    ]
    bad = [(c, l[:60]) for c, l in kept if ED.noise_action(nz, c, l)]
    chk("real failures next to those kinds stay counted", not bad, bad)
    gpu = 'time=x level=WARN source=runner.go:1 msg="llama-server GPU discovery watchdog timed out" error="context deadline exceeded"'
    oom = 'time=x level=ERROR msg="out of memory"'
    chk("a folded Ollama line no longer counts under the catch-all, a real error does",
        not ED.match_alerts("ollama", [(1, gpu)], ar, nz) and bool(ED.match_alerts("ollama", [(1, oom)], ar, nz)))
    chk("without noise rules the catch-all still sees the folded line", bool(ED.match_alerts("ollama", [(1, gpu)], ar)))
    rb = "rebroadcast error Error: timeout waiting for data, killing parser session"
    hit = ED.match_alerts("scrypted", [(1, rb)], ar, nz)
    chk("folded rebroadcast timeouts are still counted for Claude", bool(hit) and ar[next(iter(hit))]["route"] == "claude"
        and ar[next(iter(hit))]["what"].startswith("A camera stream hiccup"), hit)


def test_mail_layout():
    """12-02 rework of the daily mail: what needs the operator (with the next step), what is still open, what changed
    since the day before, one count line; never-hidden classes; the Darkbloom push rule; an email-safe HTML twin."""
    none = {"owner": [], "held": [], "claude": [], "new_for_claude": []}
    link = "http://tracker.test"

    def app(lines, needs=True, name="resell", title="Resell"):
        return {"app": name, "title": title, "needs_you": needs, "lines": lines, "link_base": link}

    d1 = {"day": "2026-11-28", "alerts": none, "containers": {}, "extra": [
        app(["ALERT 3 orders in dispute, oldest 40 days. /orders?status=partial", "4 syncs updated 9 orders"]),
        app(["All Macs: 20 h logged"], needs=False, name="bloom", title="Darkbloom")]}
    s1, t1 = ED.notify_text(d1)
    chk("day 1: the action is new; the link is spelled out in the text part; routine lines from both apps counted",
        s1 == "Unraid Sat Nov 28: 1 thing needs you: Resell" and "* Resell [new]" in t1
        and "  Open: http://tracker.test/orders?status=partial\n" in t1
        and "\nResell\n\n* 4 syncs updated 9 orders\n" in t1 and "\nDarkbloom\n\n* All Macs: 20 h logged\n" in t1
        and "routine line" not in t1, t1)
    d2 = dict(d1, day="2026-11-29", extra=[app(["ALERT 3 orders in dispute, oldest 41 days. /orders?status=partial",
                                                "5 syncs updated 9 orders"])])
    d2["before"] = ED.day_keys(d1)
    s2, t2 = ED.notify_text(d2)
    chk("the same action line the next day (only its age ticked up) is still open, not new: the subject says nothing "
        "needs you", s2 == "Unraid Sun Nov 29: nothing needs you (1 still open)"
        and "Still open\n\n* Resell: 3 orders in dispute, oldest 41 days" in t2 and "  Open since Nov 28\n" in t2
        and "Needs you" not in t2, t2)
    chk("... and the HTML twin says the same, calm", ">Nothing needs you<" in ED.notify_html(d2)
        and ">1d</span>" in ED.notify_html(d2))
    d3 = dict(d2, day="2026-11-30", extra=[app(["ALERT 4 orders in dispute, oldest 42 days. /orders?status=partial"])])
    d3["before"] = ED.day_keys(d2)
    s3, t3 = ED.notify_text(d3)
    chk("a changed action line needs the operator again, marked changed; open since its first day",
        s3 == "Unraid Mon Nov 30: 1 thing needs you: Resell" and "* Resell [changed]" in t3
        and ED.day_keys(d3)["items"]["app:resell"]["since"] == "2026-11-28", t3)
    d4 = dict(d3, day="2026-12-01", before=ED.day_keys(d3), extra=[app(["2 syncs"], needs=False)])
    chk("an app whose action lines stopped is named once, under Since the day before",
        "Since the day before\n\n* Not seen again: Resell (was: 4 orders in dispute" in ED.notify_text(d4)[1], ED.notify_text(d4)[1])
    chk("an app that posted nothing that day: Not posted", "* Not posted: Resell sent no lines for this day"
        in ED.notify_text(dict(d4, extra=[]))[1])

    t0 = ns_at("2026-11-28", 3)

    def sig(i, text, lv="error"):
        return {"id": i, "text": text, "level": lv, "count": 1, "first_ns": t0, "last_ns": t0}
    crit = {"day": "2026-11-28", "alerts": dict(none, claude=[{"what": "x"}]), "containers": {
        "backup-job": {"sigs": [sig("b1", "ERROR : offsite-backup sync failed: 403 Forbidden")]},
        "app1": {"sigs": [sig("w1", "parity check slow", lv="warn"), sig("e1", "request failed: timeout")]},
        "nas": {"sigs": [sig("d1", "disk 3 read errors, device disabled")]}}}
    vc = ED.digest_view(crit)
    chk("never hidden: an error line about a failed backup or a failing disk reaches the operator with no rule for it; "
        "a warning or an ordinary error does not", sorted(i["title"] for i in vc["needs"])
        == ["A backup failed in backup-job", "Disk trouble in nas"]
        and all(i["cmd"] == ED.SHOW_CMD % "2026-11-28" and i["do"] for i in vc["needs"]), vc["needs"])
    vc2 = ED.digest_view(dict(crit, day="2026-11-29", before=ED.day_keys(crit)))
    chk("... still there the next day: still open, not new again", not vc2["needs"]
        and sorted(i["title"] for i in vc2["still"]) == ["A backup failed in backup-job", "Disk trouble in nas"], vc2)
    chk("... a line an owner rule already covers is not flagged a second time",
        [i["title"] for i in ED.digest_view(dict(crit, alerts=dict(none, owner_sigs=["b1"])))["needs"]]
        == ["Disk trouble in nas"])
    for text, cls in (("SMART error on device sdc", "disk"), ("database disk image is malformed", "data"),
                      ("authentication failure for admin", "security"), ("deploy of web failed", "deploy"),
                      ("smart playlist refresh", None), ("Failed to read versioning status", None)):
        eq("never-hide class of %r" % text, ED.critical_class(text), cls)
    held = {"what": "Vault sign-ins", "containers": ["vault"], "count": 1, "first_ns": t0, "last_ns": t0,
            "sample": "bad attempt from <ip>", "held": "1 line, 3 needed", "class": "security"}
    blip = dict(held, what="Downloader blip", sample="connection refused", **{"class": ""})
    vh = ED.digest_view(dict(crit, containers={}, alerts=dict(none, held=[held, blip])))
    chk("a held item of a never-hide class (the rule's class) is named with its reason and no log line; other held "
        "items are only counted", [a for a, _ in vh["since"]] == ["Below its alert bar"]
        and vh["since"][0][1].startswith("Vault sign-ins (1×, ") and "3 needed" in vh["since"][0][1]
        and "bad attempt" not in vh["since"][0][1] and vh["rest"]["held"] == 1, vh)

    ar = ED.load_alerts(BIN / "error_digest_alerts.json")
    for line, owner in (("alert push failed HTTPError", True), ("alert push error URLError", True),
                        ("alert push cap reached; dropped", True), ("alert sent ssd_spare", False)):
        hit = ED.match_alerts("bloom-ledger", [(t0, line)], ar)
        al = ED.decide_alerts({i: [("bloom-ledger", h)] for i, h in hit.items()}, ar, {})
        got = [i["what"] for i in al["owner"]]
        chk("bloom-ledger #39: %r %s the operator" % (line, "reaches" if owner else "does not reach"),
            (got == ["Darkbloom could not send a Pushover alert"]) == owner and (not owner or al["owner"][0]["do"]), al)

    h = ED.notify_html(dict(d3, alerts=dict(none, owner=[{"what": "Fatal", "containers": ["c"], "count": 1,
                                                           "first_ns": t0, "last_ns": t0, "sample": "boom",
                                                           "cmd": "docker restart c"}])))
    chk("the HTML is email-safe: nested tables and inline styles, at most 620 px wide, system fonts; no images, "
        "scripts, links to style sheets or web fonts", h.startswith("<!doctype html>") and h.count("<table") >= 3
        and "max-width:620px" in h and "-apple-system" in h and not re.search(r"<img|<script|<link|@import|url\(|@font-face", h), h[:600])
    chk("... with dark-mode and phone rules, and a light default that works without them",
        "@media (prefers-color-scheme:dark)" in h and "@media (max-width:520px)" in h
        and 'name="color-scheme" content="light dark"' in h and 'style="margin:0;padding:0;background:%s' % ED._C["ground"] in h)
    chk("... the command in its own block, the app line linked, nothing unescaped",
        ">docker restart c</div>" in h and 'href="http://tracker.test/orders?status=partial"' in h and "<boom" not in h)
    _, tt = ED.notify_text(d3)
    chk("the plain-text part has no markup and no ALERT prefix", "<" not in tt and "ALERT" not in tt, tt)


class _Lk:
    """A fake Loki for resolved_items: .lines() returns canned rows or raises."""
    def __init__(self, rows=(), err=False):
        self.rows, self.err, self.asked = list(rows), err, []

    def lines(self, c, start, end, cap=None, pattern=None):
        self.asked.append((c, start, pattern))
        if self.err:
            raise ED.LokiError("Loki unreachable (fake)")
        return [r for r in self.rows if r[0] / 1e9 >= start], False


def test_resolved_and_status():
    none = {"owner": [], "held": [], "claude": [], "new_for_claude": []}
    ar = ED.load_alerts(BIN / "error_digest_alerts.json")
    chk("the resell sync rule is one rule per site, each with its own resolved_by",
        sorted(a["resolved_by"].pattern for a in ar if a["resolved_by"]
               and "sync" in a["what"]) == [r"\[poll\] amazon sync done", r"\[poll\] walmart sync done"])
    t0 = ns_at("2026-12-09", 9)
    item = {"what": "A resell Walmart order sync failed (a login or a bot check may need you)", "route": "owner",
            "containers": ["reselling-app-1"], "count": 2, "first_ns": t0, "last_ns": t0 + 5, "sample": "x",
            "do": "Click through."}
    other = dict(item, what="A resell Amazon order sync failed (a login or a bot check may need you)")
    # (a) a later matching line resolves it; an earlier one or another site's does not
    ok = _Lk([(t0 + 10 * 10**9, "[poll] walmart sync done: scraped=3"), (t0 + 20 * 10**9, "[poll] amazon sync done: scraped=1")])
    eq("(a) resolved_items: a later success line resolves the walmart item only",
       ED.resolved_items(ok, [item], ar), [item["what"]])
    eq("(a) ... an earlier success line does not", ED.resolved_items(_Lk([(t0 - 9 * 10**9, "[poll] walmart sync done")]), [item], ar), [])
    rec = {"day": "2026-12-09", "containers": {}, "alerts": dict(none, owner=[item, other], resolved=[item["what"]])}
    v = ED.digest_view(rec)
    _, t = ED.notify_text(rec)
    chk("(a) the resolved item leaves Needs you and is one 'Resolved since' line; the other stays",
        [i["title"] for i in v["needs"]] == [other["what"]] and ("Resolved since", item["what"]) in v["since"]
        and "* Resolved since: " + item["what"] in t and "[new]" in t and t.count(item["what"]) == 1
        and "Resolved since" in ED.notify_html(rec), t)
    # (b) Loki raises: kept
    eq("(b) a Loki error keeps the item", ED.resolved_items(_Lk(err=True), [item], ar), [])
    # (c) routine lines of an app are shown, once, in both parts
    ex = [{"app": "bloom", "title": "Darkbloom", "needs_you": True, "lines": [
        "Fleet: 3 Macs, 20 h logged", "Studio: SSD spare 99% close to its threshold (check it)"]},
          {"app": "resell", "title": "Resell", "needs_you": False, "lines": ["%d line" % i for i in range(12)]}]
    rc = {"day": "2026-12-09", "containers": {}, "alerts": dict(none), "extra": ex}
    _, tc = ED.notify_text(rc)
    hc = ED.notify_html(rc)
    chk("(c) routine lines appear in both parts, in app order, under the app's title, capped at 10",
        "\nDarkbloom\n\n* Fleet: 3 Macs, 20 h logged\n" in tc and tc.index("\nDarkbloom\n") < tc.index("\nResell\n")
        and "* 9 line" in tc and "* 10 line" not in tc and "Fleet: 3 Macs, 20 h logged" in hc
        and hc.index("Fleet:") < hc.index("9 line</div>"), tc)
    chk("(c) a line shown as an action is not repeated as a routine line", tc.count("SSD spare") == 1
        and hc.count("SSD spare") == 1 and "routine line" not in tc, tc)
    # (d) the Claude status line
    d1 = {"day": "2026-12-07", "containers": {}, "alerts": dict(none, claude=[{"what": "K1"}, {"what": "K2"}],
          new_for_claude=[{"id": "n1", "container": "c", "count": 1, "text": "t"}])}
    d2 = {"day": "2026-12-08", "containers": {}, "alerts": dict(none, claude=[{"what": "K2"}]), "before": ED.day_keys(d1)}
    _, t2 = ED.notify_text(d2)
    chk("(d) Claude N waiting", "Claude: fixed 2 since" in t2 and ", 1 waiting" in t2
        and "for Claude" not in t2 and "cleared" not in t2 and ", 1 waiting" in ED.notify_html(d2), t2)
    rl = ED._rest_line({"lines": 5, "containers": 1, "claude": 1, "cleared": 2, "since_wd": "Wed", "held": 0})
    chk("(d) wins shown: fixed since + still working", "Claude: fixed 2 since Wed, 1 waiting" in rl, rl)
    old = dict(d2, before={"day": "2026-12-07", "items": {}})
    to = ED.notify_text(old)[1]
    chk("(d) an old record without the claude keys: open count only", "Claude: 1 waiting" in to and "cleared" not in to, to)


def main():
    tmp = Path(tempfile.mkdtemp(prefix="ed-test-"))
    lsrv, lbase = serve(FakeLoki)
    osrv, obase = serve(FakeOllama)
    try:
        test_signature_and_level()
        test_fragments()
        test_noise()
        test_render_caps()
        r2 = test_build_and_new(lbase, tmp)
        test_model_step(tmp, r2, obase)
        test_noise_local_adds()
        test_alerts()
        test_noise_dec2()
        test_notify(lbase)
        test_cleanup_1129()
        test_headline_and_sections()
        test_mail_layout()
        test_resolved_and_status()
        test_tick(lbase)
        test_send_past_midnight(lbase)
        test_model_order(lbase)
        test_notify_lock()
        test_mail_sample()
        test_midnight(lbase)
        test_one_unraid_model()
        test_supervisor_and_allowlist()
        test_api_read()
        test_remote_show()
    finally:
        lsrv.shutdown()
        osrv.shutdown()
    print("\n%d/%d passed" % (N[0] - len(FAILS), N[0]))
    print("ALL PASS" if not FAILS else "%d FAILED: %s" % (len(FAILS), "; ".join(FAILS)))
    if not FAILS:
        shutil.rmtree(tmp, ignore_errors=True)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
