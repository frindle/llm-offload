#!/usr/bin/env python3
"""Run Status: app prompt jobs (host "prompt") and error-digest-YYYYMMDD jobs are handled at any age (the app reads
its own result); a failed one, or any other fresh gate-less row, still needs eyes.
Drives the API's own _completed_summary and _annotate_run_groups on synthetic rows (no queue).
Run: python3 tests/test-app-job-fold.py"""
import importlib.util, os, sys, tempfile
from datetime import datetime, timezone
from importlib.machinery import SourceFileLoader
from pathlib import Path

HERE = Path(__file__).resolve().parent
FAILS = []


def check(name, got, want):
    ok = got == want
    print(("ok  " if ok else "FAIL") + f": {name}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(name)


def main():
    home = tempfile.mkdtemp(prefix="app-fold-")
    real = os.environ["HOME"]
    os.environ["HOME"] = home
    os.symlink(os.environ.get("OLLAMA_PIPELINE_BIN", str(Path(real) / "bin")), os.path.join(home, "bin"))
    src = HERE.parent / "src" / "ollama-queue-api.py"
    ld = SourceFileLoader("qapi_app_fold", str(src))
    m = importlib.util.module_from_spec(importlib.util.spec_from_loader("qapi_app_fold", ld))
    ld.exec_module(m)
    m.ho._label_is_eval = lambda lab: False
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def row(rid, label, host, status="done"):
        r = m._completed_summary({"id": rid, "label": label, "status": status, "host": host, "timestamp": now})
        r["awaiting_signoff"] = False
        return r

    rows = [row("p", "prompt-resell-51bc25ad0ecd", "prompt"), row("d", "error-digest-20261214", "unraid"),
            row("pf", "prompt-plex-9dfbccd45434", "prompt", "failed"), row("o", "diag-something", "unraid")]
    m._annotate_run_groups(rows, [])
    g = {r["id"]: (r["group"], r.get("handled_reason") or "") for r in rows}
    reason = "app job: the app reads its own result (no review)"
    check("a fresh done prompt row is handled", g["p"], ("handled", reason))
    check("a fresh done error-digest row is handled", g["d"], ("handled", reason))
    check("a failed prompt row needs eyes", g["pf"][0], "needs_eyes")
    check("an ordinary fresh gate-less row still needs eyes", g["o"][0], "needs_eyes")
    print(f"\n{len(FAILS)} failure(s)" if FAILS else "\nALL PASSED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
