#!/usr/bin/env python3
"""open-code-review-runner.py -- queue runner: Open Code Review (`ocr review`, native mode) on one unified diff, on the lane's own model.

Queue --runner contract: --model --host --num-ctx --cwd --task-file. Task file: {"diff": <path>, "intent": <title>}.
Output (in --cwd): run.json in the shape pr_review_score.score_job() reads (same as pr-agent-runner.py), plus ocr.json (OCR's own
JSON report) and netguard.log.

Mirrors pr-agent-runner.py: the only thing OCR sees is the diff. A throwaway git repo is rebuilt from the diff alone (each side of
each file = its hunk lines at their real line numbers, blank lines elsewhere), so `ocr review --commit HEAD` re-derives the same
diff and its new-side line numbers are the diff's. OCR gets a minimal environment, an empty HOME/OCR_HOME, a config naming the lane's
OpenAI-compatible endpoint as a custom provider (protocol openai, the model card's sampling in extra_body), no telemetry.
Network guard (the binary is Go, so no sitecustomize): (1) HTTP(S)_PROXY points at a local proxy that refuses and logs everything;
NO_PROXY exempts only the model host, so any net/http call to anywhere else lands there; (2) the child's sockets are sampled from
/proc and any remote other than the model endpoint is logged. Both counts go to run.json stats.
Prints only counts.
"""
import argparse, importlib.util, json, os, re, shutil, socket, subprocess, sys, tempfile, threading, time
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))

OCR_BIN = os.environ.get("OCR_BIN", "/opt/ocr/ocr")
HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _pa():
    """to_findings from pr-agent-runner.py (same finding shape and quote placement); imported by path (hyphenated name)."""
    p = Path(__file__).resolve().parent / "pr-agent-runner.py"
    s = importlib.util.spec_from_file_location("pr_agent_runner", p)
    m = importlib.util.module_from_spec(s)
    s.loader.exec_module(m)
    return m


def rebuild(diff, root):
    """Write the pre-image and post-image of every text file in `diff` under root/pre and root/post. Returns file count."""
    files, cur = [], None
    ls = diff.splitlines() + [""]
    for i, l in enumerate(ls[:-1]):
        if l.startswith("--- ") and ls[i + 1].startswith("+++ "):      # a removed "-- x" line also starts with "--- "
            cur = {"old": l[4:].split("\t")[0], "new": None, "h": []}
            files.append(cur)
        elif l.startswith("+++ ") and cur:
            cur["new"] = l[4:].split("\t")[0]
        elif (m := HUNK.match(l)) and cur:
            cur["h"].append([int(m.group(1)), int(m.group(2)), [], []])      # old_start, new_start, old lines, new lines
        elif cur and cur["h"] and l[:1] in ("+", "-", " "):
            h = cur["h"][-1]
            if l[0] != "+": h[2].append(l[1:])
            if l[0] != "-": h[3].append(l[1:])
    n = 0
    for f in files:
        for side, name, k in (("pre", f["old"], 2), ("post", f["new"], 3)):
            if not name or name == "/dev/null" or not f["h"]:
                continue
            path = re.sub(r"^[ab]/", "", name)
            lines = []
            for h in f["h"]:
                start = h[0] if side == "pre" else h[1]
                lines += [""] * (max(start, 1) - 1 - len(lines)) + h[k]
            dest = Path(root) / side / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text("\n".join(lines) + "\n")
        n += 1
    return n


def git(cwd, *a):
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(cwd), "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", "-c", "user.name=b", "-c", "user.email=b@b", "-c", "commit.gpgsign=false", *a], cwd=cwd, env=env,
                   check=True, capture_output=True, text=True)


def refuse_proxy(log):
    """A local HTTP proxy that answers 403 to everything and logs the request line. Returns (port, stop)."""
    srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(16); srv.settimeout(0.3)
    stop = threading.Event()

    def serve():
        while not stop.is_set():
            try:
                c, _ = srv.accept()
            except OSError:
                continue
            try:
                line = c.recv(2048).split(b"\r\n")[0].decode("latin1")[:200]
                with open(log, "a") as f:
                    f.write("proxy " + line + "\n")
                c.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            c.close()
    threading.Thread(target=serve, daemon=True).start()
    return srv.getsockname()[1], stop


def sockets_of(pid):
    """Remote (ip, port) of every tcp/udp socket the process holds, from /proc."""
    inodes = set()
    try:
        for fd in os.listdir(f"/proc/{pid}/fd"):
            t = os.readlink(f"/proc/{pid}/fd/{fd}")
            if t.startswith("socket:["):
                inodes.add(t[8:-1])
    except OSError:
        return set()
    out = set()
    for proto in ("tcp", "tcp6", "udp", "udp6"):
        try:
            rows = Path(f"/proc/{pid}/net/{proto}").read_text().splitlines()[1:]
        except OSError:
            continue
        for r in rows:
            c = r.split()
            if len(c) > 9 and c[9] in inodes:
                ip, port = c[2].rsplit(":", 1)
                if ip.strip("0") and int(port, 16):
                    out.add((proto, ip, int(port, 16)))
    return out


def hex_ip(ip):
    """Little-endian hex address (as /proc prints it) -> text; v6 -> the raw hex."""
    if len(ip) == 8:
        return ".".join(str(int(ip[i:i + 2], 16)) for i in (6, 4, 2, 0))
    return ip


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--host", default="")
    ap.add_argument("--num-ctx", type=int, default=65536)
    ap.add_argument("--cwd")
    ap.add_argument("--out")
    ap.add_argument("--task-file", required=True)
    ap.add_argument("--max-output", type=int, default=None)   # default: the review profile's cap, at most 16384
    ap.add_argument("--concurrency", default="2")
    a = ap.parse_args()
    spec = json.loads(Path(a.task_file).read_text())
    outdir = Path(a.out or a.cwd or ".").expanduser().resolve()
    outdir.mkdir(parents=True, exist_ok=True)
    diff = Path(spec["diff"]).expanduser().read_text()

    import darkbloom_chat as dbk
    import model_profile as mp
    base = (a.host if a.host.startswith("http") else dbk.base_url() or "").rstrip("/")
    base = base[:-3] if base.endswith("/v1") else base
    if not base:
        print("ERROR: no model endpoint (darkbloom_chat.base_url() empty)", file=sys.stderr)
        return 2
    if not Path(OCR_BIN).exists():
        print(f"ERROR: ocr binary missing: {OCR_BIN}", file=sys.stderr)
        return 2
    u = urlsplit(base)
    port = u.port or (443 if u.scheme == "https" else 80)
    allowed_ips = {i[4][0] for i in socket.getaddrinfo(u.hostname, port, proto=socket.IPPROTO_TCP)}

    work = Path(tempfile.mkdtemp(prefix="ocr-"))
    repo, home, nlog = work / "repo", work / "home", outdir / "netguard.log"
    home.mkdir(); repo.mkdir(); nlog.write_text("")
    t0 = time.time()
    nfiles = rebuild(diff, work)
    git(repo, "init", "-q")
    for step in ("pre", "post"):
        for p in list((repo).iterdir()):
            if p.name != ".git":
                shutil.rmtree(p) if p.is_dir() else p.unlink()
        if (work / step).exists():
            shutil.copytree(work / step, repo, dirs_exist_ok=True)
        git(repo, "add", "-A"); git(repo, "commit", "-q", "--allow-empty", "-m", step)

    # Inkling always reasons (card L198/L202): 8192 can cut it off, so take the profile's cap, at most 16384
    mx = a.max_output or min(16384, mp.get_profile(a.model, "review")["max_tokens"] or 16384)
    cfg = {"provider": "lane", "model": dbk.alias_model(a.model), "max_tokens": a.num_ctx - mx - 4096,
           "custom_providers": {"lane": {"url": base + "/v1", "protocol": "openai", "model": dbk.alias_model(a.model),
                                         "api_key": dbk.api_key() or "none", "timeout_sec": 900,
                                         # the model card's review profile (model_profiles.yaml), as darkbloom_chat sends it
                                         "extra_body": mp.build_request_fields(a.model, "review", "openai",
                                                                               overrides={"max_tokens": mx})}}}
    (home / "config.json").write_text(json.dumps(cfg))
    pport, pstop = refuse_proxy(nlog)
    px = f"http://127.0.0.1:{pport}"
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(home), "OCR_HOME": str(home), "LANG": "C.UTF-8",
           "HTTP_PROXY": px, "HTTPS_PROXY": px, "http_proxy": px, "https_proxy": px, "ALL_PROXY": px,
           "NO_PROXY": u.hostname, "no_proxy": u.hostname, "GIT_CONFIG_NOSYSTEM": "1"}
    cmd = [OCR_BIN, "review", "--repo", str(repo), "--commit", "HEAD", "--format", "json", "--audience", "agent",
           "--output", str(outdir / "ocr.json"), "--concurrency", a.concurrency,
           "--background=" + str(spec.get("intent") or "No stated intent.")]
    proc = subprocess.Popen(cmd, env=env, cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    seen = set()
    while proc.poll() is None:
        if time.time() - t0 > 3000:
            proc.kill()
            break
        for proto, ip, pt in sockets_of(proc.pid):
            ip = hex_ip(ip)
            if not (ip.startswith("127.") or ip in allowed_ips and pt == port or ip in ("00000000000000000000000001000000",)) \
                    and (proto, ip, pt) not in seen:
                seen.add((proto, ip, pt))
                with open(nlog, "a") as f:
                    f.write(f"socket {proto} {ip}:{pt}\n")
        time.sleep(0.2)
    pstop.set()
    out, err = proc.communicate()
    rc = proc.returncode
    blocked = nlog.read_text().splitlines()

    findings, pf, usage = [], 1, {}
    try:
        data = json.loads((outdir / "ocr.json").read_text())
        issues = [{"relevant_file": c.get("path"), "start_line": c.get("start_line"), "end_line": c.get("end_line"),
                   "issue_header": (c.get("content") or "").strip().splitlines()[0][:160] if c.get("content") else ""}
                  for c in data.get("comments") or []]
        findings = _pa().to_findings(issues, diff)
        for f, c in zip(findings, data.get("comments") or []):
            f["category"], f["severity"] = c.get("category"), c.get("severity")
        usage, pf = data.get("summary") or {}, 0
    except (OSError, ValueError):
        pass
    elapsed = round(time.time() - t0, 1)
    (outdir / "run.json").write_text(json.dumps({
        "findings": findings, "elapsed_s": elapsed,
        "stats": {"review_parse_fail": pf, "ocr_rc": rc, "files": nfiles, "blocked_network_attempts": len(blocked)},
        "blocked": blocked[:20], "usage": usage, "stderr_tail": (err or out)[-1500:] if pf else ""}, indent=1))
    shutil.rmtree(work, ignore_errors=True)
    print(f"ocr rc={rc} findings={len(findings)} placed={sum(1 for f in findings if f['line'])} "
          f"blocked={len(blocked)} parse_fail={pf} elapsed={elapsed}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
