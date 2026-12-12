#!/usr/bin/env python3
"""mini-issue-poller: a macOS-only repo (Swift package or Xcode project) is handed to claude-fix before any packager call."""
import importlib.machinery, importlib.util, os, tempfile
from pathlib import Path
HERE = Path(__file__).resolve().parent
t = Path(tempfile.mkdtemp(prefix="pollermacos-"))
os.environ["POLLER_HOME"] = str(t / "home"); (t / "home").mkdir()
ld = importlib.machinery.SourceFileLoader("poller", str(HERE / "mini-issue-poller"))
spec = importlib.util.spec_from_loader("poller", ld); P = importlib.util.module_from_spec(spec); ld.exec_module(P)
swift, xcode, plain = t / "swift", t / "xcode", t / "plain"
for d in (swift, xcode / "App.xcodeproj", plain):
    d.mkdir(parents=True)
(swift / "Package.swift").write_text("// swift-tools-version:5.9\n")
assert P.needs_macos(swift) and P.needs_macos(xcode) and not P.needs_macos(plain)
P.ensure_checkout = lambda repo, rc: True
P.auto_off = lambda: False
P.package_issue = lambda *a, **k: (_ for _ in ()).throw(AssertionError("packager must not run for a macOS-only repo"))
assert P.submit_issue("o/app", {"checkout": str(swift)}, {"number": 1}, "m") == (None, "refused")
assert "macOS-only" in (t / "home" / "poller.log").read_text()
print("ok")
