#!/usr/bin/env python3
"""_mac_fields (the per-Mac facts /api/hosts serves for the host cards): reads the daemon's mac-router export
({"version", "written_at", "macs": {"local" | peer: {"fresh", "loaded", "budget_gb"}}}), keys the Macs by lane name,
and says "not fresh" for an export older than 60s. Missing/garbled file -> no macs (the page then says "unknown").
Run: python3 tests/test-hosts-mac-fields.py"""
import importlib.util, json, os, sys, tempfile
from importlib.machinery import SourceFileLoader
from pathlib import Path

HERE = Path(__file__).resolve().parent
home = tempfile.mkdtemp(prefix="mac-fields-")
real_bin = os.environ.get("OLLAMA_PIPELINE_BIN", str(Path(os.environ["HOME"]) / "bin"))
os.environ["HOME"] = home
os.symlink(real_bin, os.path.join(home, "bin"))
ld = SourceFileLoader("qapi_macf", str(HERE.parent / "src" / "ollama-queue-api.py"))
m = importlib.util.module_from_spec(importlib.util.spec_from_loader("qapi_macf", ld))
ld.exec_module(m)

fails = []
def check(name, got, want):
    ok = got == want
    print(("ok  " if ok else "FAIL") + f": {name}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        fails.append(name)

T = 1_000_000.0
f = Path(home) / "mr.json"
m.q.MR_LOADED_PATH = f
f.write_text(json.dumps({"version": 1, "written_at": T - 5, "macs": {
    "local": {"fresh": True, "loaded": ["model-a"], "budget_gb": 48},
    "peer1": {"fresh": False, "loaded": [], "budget_gb": None}}}))
r = m._mac_fields(T)["macs"]
check("local Mac keyed by the studio-db lane", r["studio-db"], {"fresh": True, "loaded": ["model-a"], "budget_gb": 48})
check("a peer keyed by its lane, not fresh when it says so", r["studio-db-peer1"]["fresh"], False)
f.write_text(json.dumps({"version": 1, "written_at": T - 5, "macs": {
    "peer1": {"fresh": False, "loaded": [], "budget_gb": None, "down": "job j1 has made no progress"}}}))
check("a down lane's reason reaches the page", m._mac_fields(T)["macs"]["studio-db-peer1"]["down"], "job j1 has made no progress")
f.write_text(json.dumps({"version": 1, "written_at": T - 120, "macs": {"local": {"fresh": True, "loaded": []}}}))
check("an export older than 60s is not fresh", m._mac_fields(T)["macs"]["studio-db"]["fresh"], False)
f.write_text("{")
check("garbled export gives no macs", m._mac_fields(T)["macs"], {})
f.unlink()
check("missing export gives no macs", m._mac_fields(T)["macs"], {})
print("ALL PASSED" if not fails else f"{len(fails)} FAILED")
sys.exit(1 if fails else 0)
