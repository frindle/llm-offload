#!/usr/bin/env python3
"""mini-swe-runner step-limit work: test-command preflight fallback, carry note builder, progress-gated extension rule."""
import importlib.util, json, tempfile
from pathlib import Path
here = Path(__file__).resolve().parent
sp = importlib.util.spec_from_file_location("r", here / "mini-swe-runner.py"); R = importlib.util.module_from_spec(sp); sp.loader.exec_module(R)

# ---- preflight: a node test_cmd that never reaches a test summary falls back to package.json scripts.test
d = Path(tempfile.mkdtemp())
(d / "test").mkdir(); (d / "test/a.test.ts").write_text("// real\n"); (d / "src/background").mkdir(parents=True); (d / "src/background/c.ts").write_text("export const x = 1\n")
(d / "package.json").write_text(json.dumps({"scripts": {"test": "node --experimental-strip-types --test test/*.test.ts"}}))
spec = {"test_file": "src/background/c.test.ts", "test_cmd": "cd src/background && node --test c.test.ts"}
(d / spec["test_file"]).write_text("// skeleton\n")
calls = []
def fake(cmd, cwd, sp_, timeout=None, **kw):
    calls.append(cmd)
    return (1, "Error [ERR_MODULE_NOT_FOUND]: Cannot find module", None) if cmd.startswith("cd ") else (0, "ℹ tests 2\nℹ fail 0\n", None)
st, why = R.preflight_test_cmd(d, spec, ["src/background/c.ts"], run=fake)
assert st == "swapped" and spec["test_file"] == "test/c.test.ts", (st, why, spec)
assert spec["test_cmd"] == "node --experimental-strip-types --test test/c.test.ts" and (d / "test/c.test.ts").is_file()
assert not (d / "src/background/c.test.ts").exists() and "ERR_MODULE_NOT_FOUND" in why and len(calls) == 2
# a command that already runs is left alone
spec2 = {"test_file": "test/c.test.ts", "test_cmd": "node --test test/c.test.ts"}
assert R.preflight_test_cmd(d, spec2, [], run=fake)[0] == "ok" and spec2["test_cmd"] == "node --test test/c.test.ts"
# no repo runner: the job fails early, no skeleton left behind
(d / "package.json").unlink()
spec3 = {"test_file": "src/background/c.test.ts", "test_cmd": "cd src/background && node --test c.test.ts"}
(d / spec3["test_file"]).write_text("//\n")
st, why = R.preflight_test_cmd(d, spec3, [], run=fake)
assert st == "fail" and "test command does not run" in why, (st, why)
assert R.preflight_test_cmd(d, {"test_file": "t.py", "test_cmd": "x"}, [], run=fake)[0] == "skip"

# a swap rewrites the run's spec.auto.json (mini-auto lands what it names); a sealed review-fix spec refuses to move its test
r = Path(tempfile.mkdtemp()); w = r / "work"; (w / "test").mkdir(parents=True); (w / "src").mkdir(); (w / "src/c.ts").write_text("export const x = 1\n")
(w / "package.json").write_text(json.dumps({"scripts": {"test": "node --test test/*.test.ts"}}))
sa0 = json.dumps({"test_file": "src/c.test.ts", "test_cmd": "cd src && node --test c.test.ts", "allowed": ["src/c.ts"]})
(r / "spec.auto.json").write_text(sa0)
s4 = {"test_file": "src/c.test.ts", "test_cmd": "cd src && node --test c.test.ts"}; (w / s4["test_file"]).write_text("//\n")
assert R.preflight_test_cmd(w, s4, ["src/c.ts"], run=fake)[0] == "swapped"
sa1 = json.loads((r / "spec.auto.json").read_text())
assert sa1["test_file"] == "test/c.test.ts" and sa1["test_cmd"] == s4["test_cmd"] and sa1["allowed"] == ["src/c.ts"], sa1
(r / "spec.auto.json").write_text(sa0); (r / R.RF_ANCHOR_FILE).write_text("{}"); (w / "test/c.test.ts").unlink()
s5 = {"test_file": "src/c.test.ts", "test_cmd": "cd src && node --test c.test.ts"}; (w / s5["test_file"]).write_text("//\n")
st, why = R.preflight_test_cmd(w, s5, ["src/c.ts"], run=fake)
assert st == "fail" and "review-fix" in why and (r / "spec.auto.json").read_text() == sa0 and not (w / "test/c.test.ts").exists(), (st, why)

# ---- carry note: from the trajectory only, <= 15 lines
T = {"test_file": "test/c.test.ts", "test_cmd": "node --test test/c.test.ts"}
A = ["src/c.ts"]
steps = [("sed -n '10,60p' src/c.ts", "..."), ("cat test/carrier.test.ts", "..."), ("sed -n '70,90p' src/c.ts", "..."),
         ("node --test test/c.test.ts", "TypeError: x is not a function\n  at y"), ("cat > test/c.test.ts <<'EOF'\nx\nEOF", "")]
note = R.carry_note(steps, T, A)
txt = "\n".join(note)
assert 1 < len(note) <= 15 and "src/c.ts 10-60, 70-90" in txt and "test/carrier.test.ts" in txt, txt
assert "first error: TypeError: x is not a function" in txt and "test/c.test.ts" in txt.split("Already written")[1], txt
assert R.carry_note([("ls", "")], T, A) == []

# ---- extension rule
base = 30
def read(i): return (f"sed -n '{i},{i + 5}p' src/c.ts", "x")
def ext(hist, done=0, trip="limit: x", frac=1.0, b=base): return R.ext_decision(hist, done, b, trip, frac, T, A)
old = [read(1)] + [(f"echo {i}", "") for i in range(5)]
# the same read repeated: denied even though the tree has been busy before
n, why = ext(old + [read(1)] * 10); assert n == 0 and "re-read" in why, why
# new write in the window: extend by 15, then 15, then the cap of 2 extensions
w = old + [read(2)] * 5 + [("cat > test/c.test.ts <<'EOF'\nA\nEOF", "")] + [read(3)] * 4
assert ext(w)[0] == 15 and ext(w, 1)[0] == 15 and ext(w, 2)[0] == 0
# the same write again is not progress
assert ext(w + [("cat > test/c.test.ts <<'EOF'\nA\nEOF", "")] * 10)[0] == 0
# ceiling 2x base: base 20 allows +15 once, then 5 would not be a full step; base 10 allows only +10
assert ext(w, 0, b=10)[0] == 10 and ext(w, 1, b=10)[0] == 0
# first error line changed / error -> running
r1, r2 = ("node --test test/c.test.ts", "Error: a"), ("node --test test/c.test.ts", "Error: b")
assert ext([read(1)] * 5 + [r1] + [read(1)] * 3 + [r2])[0] == 15
r3 = ("node --test test/c.test.ts", "ℹ tests 2\nℹ fail 1")
assert ext([read(1)] * 5 + [r1] + [read(1)] * 3 + [r3])[0] == 15
assert ext([read(1)] * 5 + [r1] + [read(1)] * 3 + [r1])[0] == 0, "same error again: no progress"
# guards and wall
assert ext(w, trip="fail-fast: same command")[0] == 0 and ext(w, trip="killed by fail-fast at step 15")[0] == 0
assert ext(w, frac=0.2)[0] == 0 and ext(w, frac=0.3)[0] == 15
print("test-mini-step-progress ok")
