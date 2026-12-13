#!/usr/bin/env python3
"""/api/cli argv allowlist for set-model (bulk ids, no option) and log (only -n/--lines digits)."""
import importlib.util, json, os, sys, tempfile, threading, time
from pathlib import Path

import shutil

HERE = Path(__file__).resolve().parent
SRC = HERE.parent / "src" / "ollama-queue-api.py"
BIN = Path(os.environ["HOME"]) / "bin"
HOME = tempfile.mkdtemp(prefix="resbounded-")
shutil.copytree(BIN, Path(HOME) / "bin", symlinks=True, ignore=shutil.ignore_patterns(
    "ollama-queue-logs", "ollama-queue-livelogs", "__pycache__", "*.log"))
for _f in SRC.parent.glob("*.py"):          # overlay the dashboard modules beside the API file
    _d = Path(HOME) / "bin" / _f.name
    if _d.is_symlink() or _d.exists():
        _d.unlink()
    shutil.copy(_f, _d)
os.environ["HOME"] = HOME
sys.path.insert(0, str(Path(HOME) / "bin"))
spec = importlib.util.spec_from_file_location("oqapi", Path(HOME) / "bin" / "ollama-queue-api.py")
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)
H = api.Handler._cli_flags_ok
cases = [("set-model", ["a", "b", "qwen4"], True), ("set-model", ["a", "--state-file", "x"], False),
         ("log", ["abc"], True), ("log", ["abc", "-n", "200"], True), ("log", ["abc", "--lines", "5"], True),
         ("log", ["abc", "--lines=5"], True), ("log", ["abc", "-n"], False), ("log", ["abc", "-n", "x"], False),
         ("log", ["abc", "--state-file", "x"], False), ("log", ["abc", "--lines=x"], False), ("status", ["-x"], True)]
bad = [c for c in cases if H(c[0], c[1]) is not c[2]]
assert not bad, bad
print("ok")
