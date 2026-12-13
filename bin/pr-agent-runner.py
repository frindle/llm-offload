#!/usr/bin/env python3
"""BENCH ONLY (no production caller, by design): every finding is REAL_DEFECT with no verifier, so it is comparable to the
in-house reviewer on recall only, not on verified precision. Run via pr_review_submit.py.

pr-agent-runner.py -- queue runner: PR-Agent /review on one unified diff, on the lane's own model.

Queue --runner contract: --model --host --num-ctx --cwd --task-file. Task file: {"diff": <path>, "intent": <title>}.
Output (in --cwd): run.json in the shape pr_review_score.score_job() reads
  {"findings": [{path, quote, verdict, line, start_line, end_line, title}], "elapsed_s", "stats": {...}}
plus review.md (PR-Agent's own markdown) and pr_agent.json (its structured review).

PR-Agent runs in its own venv (PR_AGENT_PYTHON, default /opt/pr-agent-venv/bin/python) as a child with a minimal
environment, in plain-diff mode (no git provider, no tokens) from an empty temp directory (no repo to read, so it
sees the diff only, like the in-house reviewer). A sitecustomize guard written to a temp dir makes every socket
connect and name lookup except the model endpoint raise; blocked attempts are logged and counted in run.json.
The model call goes to the lane's OpenAI-compatible endpoint exactly as the other runners resolve it (darkbloom_chat).
Prints only counts.
"""
import argparse, json, os, re, shutil, subprocess, sys, tempfile, time
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))

GUARD = '''import os, socket
_A = {tuple(x.rsplit(":", 1)) for x in os.environ.get("PRA_ALLOW", "").split(",") if x}
_H = {h for h, _ in _A}
_LOG = os.environ.get("PRA_GUARD_LOG", "")
def _note(kind, what):
    try:
        with open(_LOG, "a") as f:
            f.write(kind + " " + str(what)[:200] + "\\n")
    except Exception:
        pass
def _ok_addr(a):
    return isinstance(a, tuple) and len(a) >= 2 and (str(a[0]), str(a[1])) in _A
_c, _ce, _gai = socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo
def connect(self, a):
    if self.family != socket.AF_UNIX and not _ok_addr(a):
        _note("connect", a); raise OSError("blocked: " + str(a))
    return _c(self, a)
def connect_ex(self, a):
    if self.family != socket.AF_UNIX and not _ok_addr(a):
        _note("connect_ex", a); raise OSError("blocked: " + str(a))
    return _ce(self, a)
def getaddrinfo(host, port, *x, **k):
    if str(host) not in _H:
        _note("dns", host); raise socket.gaierror("blocked: " + str(host))
    return _gai(host, port, *x, **k)
socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo = connect, connect_ex, getaddrinfo
'''

HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def new_side(diff):
    """{path: [(new_no, kind, text)]}, same numbering as the scorer's diff_lines (removed line -> next new line)."""
    out, path, n = {}, None, 0
    for l in diff.splitlines():
        if l.startswith("diff --git "):
            m = re.match(r"diff --git a/(.*) b/(.*)$", l)
            path = m.group(2) if m else None
        elif l.startswith("+++ b/"):
            path = l[6:]
        elif l.startswith(("--- ", "+++ ")):
            continue
        elif (m := HUNK.match(l)):
            n = int(m.group(2))
        elif path and l[:1] and l[:1] in "+- ":
            out.setdefault(path, []).append((n, l[:1], l[1:].strip()))
            n += l[:1] != "-"
    return out


def first_line(dl, path, quote):
    """The line the scorer's locate() resolves `quote` to: kinds '+', '-', ' ' in turn, first match in file order."""
    for kind in "+- ":
        for n, k, t in dl.get(path, []):
            if k == kind and t == quote:
                return n


def to_findings(issues, diff):
    """PR-Agent key issues -> scorer findings. The quote is the diff line at start_line (or the first line of
    start..end that the scorer would resolve back to itself); unplaced (no such line) when none does."""
    dl, out = new_side(diff), []
    for it in issues:
        p = str(it.get("relevant_file") or "").strip()
        path = next((x for x in dl if x == p or x.endswith("/" + p) or p.endswith("/" + x)), p)
        s = int(it.get("start_line") or 0)
        e = max(int(it.get("end_line") or s), s)
        by = {n: t for n, k, t in dl.get(path, []) if k != "-" and s <= n <= e}
        pick = next((n for n in range(s, e + 1) if n in by and by[n] and first_line(dl, path, by[n]) == n), None)
        out.append({"path": path, "quote": by.get(pick, "") if pick else "", "verdict": "REAL_DEFECT", "line": pick,
                    "start_line": s, "end_line": e, "title": str(it.get("issue_header") or "").strip()})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--host", default="")
    ap.add_argument("--num-ctx", type=int, default=65536)
    ap.add_argument("--cwd")
    ap.add_argument("--out")
    ap.add_argument("--task-file", required=True)
    ap.add_argument("--max-output", type=int, default=8192)
    ap.add_argument("--temperature", default="1.0")      # the model card's one sampling config (model_profiles.yaml)
    a = ap.parse_args()
    spec = json.loads(Path(a.task_file).read_text())
    outdir = Path(a.out or a.cwd or ".").expanduser().resolve()
    outdir.mkdir(parents=True, exist_ok=True)
    diff = Path(spec["diff"]).expanduser().read_text()

    import darkbloom_chat as dbk
    base = (a.host if a.host.startswith("http") else dbk.base_url() or "").rstrip("/")
    base = base[:-3] if base.endswith("/v1") else base
    if not base:
        print("ERROR: no model endpoint (darkbloom_chat.base_url() empty)", file=sys.stderr)
        return 2
    u = urlsplit(base)
    port = u.port or (443 if u.scheme == "https" else 80)
    py = os.environ.get("PR_AGENT_PYTHON", "/opt/pr-agent-venv/bin/python")
    if not Path(py).exists():
        print(f"ERROR: PR-Agent interpreter missing: {py}", file=sys.stderr)
        return 2

    work = Path(tempfile.mkdtemp(prefix="pra-"))
    (work / "guard").mkdir()
    (work / "guard" / "sitecustomize.py").write_text(GUARD)
    (work / "home").mkdir()
    (work / "cwd").mkdir()
    glog = work / "guard.log"
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(work / "home"), "LANG": "C.UTF-8",
           "PYTHONPATH": str(work / "guard"), "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1",
           "PRA_ALLOW": f"{u.hostname}:{port}", "PRA_GUARD_LOG": str(glog),
           # model: an OpenAI-compatible endpoint, the served id, the context the lane runs at
           "CONFIG__MODEL": "openai/" + dbk.alias_model(a.model), "CONFIG__FALLBACK_MODELS": "[]",
           "OPENAI__API_BASE": base + "/v1", "OPENAI__KEY": dbk.api_key() or "none",
           "CONFIG__CUSTOM_MODEL_MAX_TOKENS": str(a.num_ctx - a.max_output), "CONFIG__MAX_OUTPUT_TOKENS": str(a.max_output),
           "CONFIG__REASONING_EFFORT": "none", "CONFIG__TEMPERATURE": a.temperature, "CONFIG__AI_TIMEOUT": "900",
           # nothing else leaves the process
           "LITELLM_LOCAL_MODEL_COST_MAP": "True", "OTEL__IS_ENABLED": "false", "OTEL_SDK_DISABLED": "true",
           "LANGFUSE_TRACING_ENABLED": "false", "DO_NOT_TRACK": "1", "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
           "NO_PROXY": "*", "TOKENIZERS_PARALLELISM": "false"}
    t0 = time.time()
    dfile = work / "in.diff"
    dfile.write_text(diff)
    cmd = [py, "-m", "pr_agent.cli", "--diff-file", str(dfile), "--json-output", str(outdir / "pr_agent.json"),
           "review", "--plain_diff.title=" + str(spec.get("intent") or "No stated intent.")]
    try:
        p = subprocess.run(cmd, env=env, cwd=work / "cwd", capture_output=True, text=True, timeout=3000)
        rc, review_md, err = p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        rc, review_md, err = -9, "", "timeout"
    (outdir / "review.md").write_text(review_md)
    blocked = glog.read_text().splitlines() if glog.exists() else []
    findings, pf, usage = [], 1, {}
    try:
        data = json.loads((outdir / "pr_agent.json").read_text())
        findings = to_findings((data.get("review") or {}).get("key_issues_to_review") or [], diff)
        usage, pf = data.get("usage") or {}, 0
    except (OSError, ValueError):
        pass
    elapsed = round(time.time() - t0, 1)
    (outdir / "run.json").write_text(json.dumps({
        "findings": findings, "elapsed_s": elapsed,
        "stats": {"review_parse_fail": pf, "pr_agent_rc": rc, "blocked_network_attempts": len(blocked)},
        "blocked": blocked[:20], "usage": usage, "stderr_tail": err[-1500:] if pf else ""}, indent=1))
    shutil.rmtree(work, ignore_errors=True)
    print(f"pr-agent rc={rc} findings={len(findings)} placed={sum(1 for f in findings if f['line'])} "
          f"blocked={len(blocked)} parse_fail={pf} elapsed={elapsed}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
