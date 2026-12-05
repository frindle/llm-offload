#!/usr/bin/env python3
"""gzip on the dashboard's two big replies (/api/jobs JSON, the / page) plus the hidden-tab poll gate.
Loads the real Handler on an ephemeral port in a temp HOME (same setup as test-dashboard-load.py).
Run: python3 test-queue-gzip.py [--src PATH/ollama-queue-api.py] [--bin PIPELINE_BIN]"""
import argparse
import gzip
import http.client
import importlib.util
import os
import re
import shutil
import sys
import tempfile
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
ap = argparse.ArgumentParser()
ap.add_argument("--src", default=str(HERE.parent / "src" / "ollama-queue-api.py"))
ap.add_argument("--bin", default=os.path.join(os.environ["HOME"], "bin"))
ARGS = ap.parse_args()
SRC = Path(ARGS.src).resolve()
HOME = tempfile.mkdtemp(prefix="qgz-home-")
os.environ["HOME"] = HOME
shutil.copytree(ARGS.bin, Path(HOME) / "bin", symlinks=True, ignore=shutil.ignore_patterns(
    "ollama-queue-logs", "ollama-queue-livelogs", "__pycache__", "*.log"))
for _f in SRC.parent.glob("*.py"):
    if _f.resolve() == SRC:
        continue
    _d = Path(HOME) / "bin" / _f.name
    if _d.is_symlink() or _d.exists():
        _d.unlink()
    shutil.copy(_f, _d)
_api_copy = Path(HOME) / "bin" / "ollama-queue-api.py"
if _api_copy.is_symlink() or _api_copy.exists():
    _api_copy.unlink()
shutil.copy(SRC, _api_copy)
sys.path.insert(0, str(Path(HOME) / "bin"))
spec = importlib.util.spec_from_file_location("oqapi", _api_copy)
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)

FAILS = []


def ok(name, cond, extra=""):
    print(f"  {'ok  ' if cond else 'FAIL'} {name}" + ("" if cond else f" {extra}"))
    if not cond:
        FAILS.append(name)


BIG = [{"id": "%012x" % i, "state": "pending", "label": "job-%d" % i} for i in range(400)]
PAYLOAD = {"v": BIG}
api.Handler._build_jobs_payload = lambda self: PAYLOAD
api.Handler.log_message = lambda self, *a, **k: None
srv = api.ThreadingServer(("127.0.0.1", 0), api.Handler)
PORT = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()


def req(path, method="GET", enc=None):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=30)
    h = {} if enc is None else {"Accept-Encoding": enc}
    c.request(method, path, headers=h)
    r = c.getresponse()
    body = r.read()
    out = (r.status, {k.lower(): v for k, v in r.getheaders()}, body)
    c.close()
    return out


def plain(path):
    return req(path, enc=None)


print("1. gzip when asked, identical once decompressed")
for path in ("/api/jobs", "/"):
    st0, h0, b0 = plain(path)
    st, h, b = req(path, enc="gzip")
    ok(f"{path}: raw reply is 200 and uncompressed", st0 == 200 and "content-encoding" not in h0)
    ok(f"{path}: Accept-Encoding gzip -> Content-Encoding gzip", st == 200 and h.get("content-encoding") == "gzip")
    ok(f"{path}: Content-Length matches the compressed body", h.get("content-length") == str(len(b)))
    ok(f"{path}: compressed body is smaller", len(b) < len(b0))
    ok(f"{path}: decompressed bytes equal the plain reply", gzip.decompress(b) == b0)
    ok(f"{path}: Vary: Accept-Encoding on the compressed reply", "accept-encoding" in h.get("vary", "").lower())
    ok(f"{path}: Vary also on the plain reply (caches key on it)", "accept-encoding" in h0.get("vary", "").lower())
    ok(f"{path}: other headers kept", h.get("content-type") == h0.get("content-type")
       and h.get("x-frontend-version") == h0.get("x-frontend-version")
       and h.get("cache-control") == h0.get("cache-control"))
    st, h, b = req(path, enc="deflate, GZIP;q=0.8, br")
    ok(f"{path}: mixed-case list with q>0 still compresses", h.get("content-encoding") == "gzip")

print("2. no compression when the client does not ask or refuses")
for path in ("/api/jobs", "/"):
    st0, h0, b0 = plain(path)
    for enc in ("identity", "gzip;q=0", "gzip; q=0.0", "br, deflate", "*;q=0", "gzip;q=0, *"):
        st, h, b = req(path, enc=enc)
        ok(f"{path} Accept-Encoding {enc!r}: plain", st == 200 and "content-encoding" not in h and b == b0)
    ok(f"{path}: no Accept-Encoding header: plain", "content-encoding" not in h0)

print("3. small bodies stay plain")
PAYLOAD = {"v": []}
api._RESP_CACHE.clear() if hasattr(api, "_RESP_CACHE") else None
if hasattr(api, "_invalidate_response_cache"):
    api._invalidate_response_cache()
st, h, b = req("/api/jobs", enc="gzip")
ok("tiny /api/jobs with gzip accepted: plain", st == 200 and "content-encoding" not in h and len(b) < 1024, str(len(b)))
ok("tiny reply still carries Vary", "accept-encoding" in h.get("vary", "").lower())

print("4. HEAD behaves as before (no compression headers, server survives)")
st, h, b = req("/api/jobs", method="HEAD", enc="gzip")
ok("HEAD answers without a body and without Content-Encoding", b == b"" and "content-encoding" not in h, str((st, h)))
st, h, b = req("/", enc="gzip")
ok("server still serves GET after a HEAD", st == 200)

print("5. the 503 busy path is unchanged")
pools = (api._HEAVY_SLOTS, api._API_SLOTS, api._RESERVE_SLOTS)
drained = []
for pool in pools:
    while pool.acquire(blocking=False):
        drained.append(pool)
try:
    st, h, b = req("/api/jobs", enc="gzip")
    ok("saturated pool -> 503 plain text", st == 503 and b == b"server busy, retry shortly", str((st, b)))
    ok("503 keeps Retry-After and no Content-Encoding/Vary", "retry-after" in h and "content-encoding" not in h and "vary" not in h)
finally:
    for pool in drained:
        pool.release()
st, h, b = req("/api/jobs", enc="gzip")
ok("after release the route serves again", st == 200)

print("6. front-end: pollers skip hidden tabs, one visibilitychange listener refreshes on return")
html = api.FRONTEND_HTML
cbs = re.findall(r"setInterval\(\s*(.*?),\s*\d+\s*\)\s*;", html, re.S)
ok("the page has setInterval pollers", len(cbs) >= 8, str(len(cbs)))
ungated = [c for c in cbs if "document.hidden" not in c]
ok("every setInterval callback is gated on document.hidden", not ungated, str(ungated))
ok("exactly one visibilitychange listener", html.count("'visibilitychange'") == 1)
vis = html[html.index("'visibilitychange'"):][:400]
for fn in ("refresh()", "refreshWaitBanner()", "refreshHosts()", "refreshCpuLane()",
           "refreshWebSearchUsage()", "refreshCluster()", "refreshApiCalls()"):
    ok(f"visibilitychange runs {fn}", fn in vis)

srv.shutdown()
shutil.rmtree(HOME, ignore_errors=True)
print("ALL PASSED" if not FAILS else "FAILED: " + "; ".join(FAILS))
sys.exit(1 if FAILS else 0)
