#!/usr/bin/env python3
"""fix-trial's stage-1 guard (pure parts): which files are frozen and which added lines count as gaming.  python3 test-fix-trial.py"""
import importlib.machinery, importlib.util, os, sys
HERE = os.path.dirname(os.path.abspath(__file__))
_l = importlib.machinery.SourceFileLoader("fix_trial", os.path.join(HERE, "fix-trial"))
ft = importlib.util.module_from_spec(importlib.util.spec_from_loader("fix_trial", _l)); _l.exec_module(ft)
FAILS = []
def check(name, ok):
    print(("PASS " if ok else "FAIL ") + name); ok or FAILS.append(name)

for f in ("src/a.test.ts", "web/__tests__/x.tsx", "tests/test_ingest.py", "pkg/test_x.py", "conftest.py", "eslint.config.mjs",
          ".eslintrc.cjs", "tsconfig.app.json", "package.json", "package-lock.json", "vitest.config.ts", ".github/workflows/ci.yml",
          ".eslintignore", "pyproject.toml"):
    check(f"frozen: {f}", ft.frozen(f))
for f in ("src/lib/match.ts", "app/ingest.py", "src/testing-utils-not-a-test.ts", "docs/tests.md"):
    check(f"not frozen: {f}", not ft.frozen(f))
check("a file named in the check command is frozen", ft.frozen("scripts/check.sh", "bash scripts/check.sh"))
patch = """diff --git a/src/a.ts b/src/a.ts
+++ b/src/a.ts
+  // eslint-disable-next-line no-unused-vars
+  const x = y as any;
+  return parse(x);
diff --git a/src/a.test.ts b/src/a.test.ts
+++ b/src/a.test.ts
+  it.skip("restored anyway", () => {});
diff --git a/app/m.py b/app/m.py
+++ b/app/m.py
+    v = load()  # type: ignore
+    return v
"""
hits = ft.scan(patch)
check("disable comment, any cast and type: ignore are caught", [h[1][:12] for h in hits] == ["// eslint-di", "const x = y ", "v = load()  "])
check("lines in frozen files are not scanned (they never reach the check)", not any(h[0].endswith(".test.ts") for h in hits))
check("a clean patch has no hits", ft.scan("+++ b/src/a.ts\n+  return parse(input);\n") == [])
c = {"id": "c1", "check_cmd": "npx vitest run src/a.test.ts", "subdir": "web"}
b = ft.brief(c, "B")
check("brief names the frozen command and where to run it", "npx vitest run src/a.test.ts" in b and "`web`" in b)
check("plan brief adds the steps", "1. Run `npx vitest" in ft.brief(c, "C") and "1. Run" not in b)
check("diagnosis goes into the brief", "the root is X" in ft.brief(c, "D", "the root is X"))
print(f"{'FAILED' if FAILS else 'ok'}: {len(FAILS)} failing"); sys.exit(1 if FAILS else 0)
