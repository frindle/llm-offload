#!/usr/bin/env python3
"""lane-hold-runner.py -- queue runner: hold one model lane for an outside agent harness (Claude Code via a translator,
OpenHands, mini-swe-agent run elsewhere) for the length of one job.

Queue --runner contract: --model --host --num-ctx --cwd --task-file. Task file (JSON):
  {"token_sha256": <hex sha256 of the bearer token the harness will send>, "port": <tcp port to listen on>,
   "max_s": <hard cap, default 5400>, "idle_s": <exit after this long with no request, default 900>,
   "beat_s": <seconds between "alive" lines while requests come in, default 60>}
While the job runs, an OpenAI-compatible endpoint listens on 0.0.0.0:<port>:
  GET /v1/models, POST /v1/chat/completions  -> forwarded to the lane (--host URL, or the Darkbloom base URL), with the
                                               lane's key added here (the harness never sees it), "model" set to this
                                               job's model, and the model card's sampling fields filled in where the
                                               request leaves them out
  POST /note                                  -> one line of text from the harness ("check still fails") goes into the job log
  POST /release                               -> the job ends (exit 0) and the queue frees the lane
Every request needs "Authorization: Bearer <token>" whose sha256 is token_sha256; anything else gets 401. The job also
ends at max_s or after idle_s without a request. The harness picks the token, so it never passes through the queue.
Writes run.json (counts only) into --cwd. The log says what is happening: each request with its step (header X-Step), size
and time, and the harness's notes; never a prompt or an answer.
"""
import argparse, hashlib, hmac, json, os, sys, threading, time, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--host", default="")
    ap.add_argument("--num-ctx", type=int, default=0)
    ap.add_argument("--cwd", default=".")
    ap.add_argument("--task-file", required=True)
    a = ap.parse_args(argv)
    spec = json.loads(Path(a.task_file).read_text())
    want = str(spec.get("token_sha256") or "")
    if len(want) != 64:
        print("ERROR: task file needs token_sha256 (64 hex chars)", file=sys.stderr)
        return 2
    import darkbloom_chat as dbk
    base = (a.host if a.host.startswith("http") else dbk.base_url() or "").rstrip("/")
    base = base[:-3] if base.endswith("/v1") else base
    if not base:
        print("ERROR: no lane endpoint", file=sys.stderr)
        return 2
    # the queue maps a tag to its Darkbloom id before it starts a job on a Darkbloom lane: a tag that arrives with a URL is an
    # Ollama lane's own (alias_model would turn it into another model), and that lane gets no Darkbloom key
    ollama = ":" in a.model and a.host.startswith("http")
    model, key = (a.model, None) if ollama else (dbk.alias_model(a.model), dbk.api_key())
    try:
        import model_profile as mp
        fill = mp.build_request_fields(a.model, "author", "openai")
    except Exception:  # no card for this model: the request's own fields only
        fill = {}
    fill.pop("max_tokens", None)
    st = {"requests": 0, "errors": 0, "refused": 0, "prompt_tokens": 0, "completion_tokens": 0, "inflight": 0, "last": time.time()}
    lock, stop = threading.Lock(), threading.Event()
    live = {}   # request number -> (start, step)

    def say(text):
        print(time.strftime("%H:%M:%S ") + "".join(c if c.isprintable() else " " for c in text)[:300], flush=True)

    def took(s):
        return f"{int(s) // 60} min {int(s) % 60} s" if s >= 60 else f"{s:.0f} s"

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"  # close-delimited bodies: a streamed answer is passed on as it arrives

        def log_message(self, *_):
            pass

        def _ok(self):
            tok = self.headers.get("Authorization", "").removeprefix("Bearer ").strip() or self.headers.get("x-api-key", "")
            if hmac.compare_digest(hashlib.sha256(tok.encode()).hexdigest(), want):
                with lock:
                    st["last"] = time.time()
                return True
            with lock:
                st["refused"] += 1
            self.send_response(401); self.end_headers()
            return False

        def _fwd(self, method, path, body=None):
            hdr = {"Content-Type": "application/json"}
            if key:
                hdr["Authorization"] = f"Bearer {key}"
            req = urllib.request.Request(base + path, data=body, headers=hdr, method=method)
            with lock:
                st["requests"] += 1; st["inflight"] += 1
                n, t = st["requests"], time.time()
            step = self.headers.get("X-Step") or "asking the model"
            if method == "POST":
                live[n] = (t, step)
                say(f"request {n}: {step} (about {max(1, len(body or b'') // 4000)}k tokens to read)")
            how = "stopped"
            try:
                how = self._pass(method, req)
            finally:
                live.pop(n, None)
                with lock:
                    st["inflight"] -= 1; st["last"] = time.time()
                if method == "POST":
                    say(f"request {n}: {how} after {took(time.time() - t)}")

        def _pass(self, method, req):
            try:
                r = urllib.request.urlopen(req, timeout=900)
            except urllib.error.HTTPError as e:
                r = e
                with lock:
                    st["errors"] += 1
            except OSError:
                with lock:
                    st["errors"] += 1
                self.send_response(502); self.end_headers()
                return "the model did not answer"
            self.send_response(r.status if hasattr(r, "status") else r.code)
            self.send_header("Content-Type", r.headers.get("Content-Type", "application/json"))
            self.end_headers()
            buf = b""
            while chunk := r.read1(65536) if hasattr(r, "read1") else r.read(65536):
                self.wfile.write(chunk); self.wfile.flush()
                if len(buf) < 1 << 20:
                    buf += chunk
            try:
                u = json.loads(buf).get("usage") or {}
                with lock:
                    st["prompt_tokens"] += int(u.get("prompt_tokens") or 0)
                    st["completion_tokens"] += int(u.get("completion_tokens") or 0)
            except (ValueError, AttributeError, TypeError):
                u = {}
            code = r.status if hasattr(r, "status") else r.code
            return f"refused (HTTP {code})" if code >= 400 else f"answered, {u['completion_tokens']} tokens written" if u.get("completion_tokens") else "answered"

        def do_GET(self):
            if not self._ok():
                return
            if self.path.rstrip("/") == "/v1/models":
                return self._fwd("GET", "/v1/models")
            self.send_response(404); self.end_headers()

        def do_POST(self):
            if not self._ok():
                return
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path == "/release":
                self.send_response(200); self.end_headers()
                stop.set()
                return
            if self.path == "/note":
                self.send_response(200); self.end_headers()
                say(body.decode(errors="replace"))
                return
            if self.path.rstrip("/") != "/v1/chat/completions":
                self.send_response(404); self.end_headers()
                return
            try:
                j = json.loads(body or b"{}")
            except ValueError:
                self.send_response(400); self.end_headers()
                return
            j["model"] = model
            for k, v in fill.items():
                j.setdefault(k, v)
            self._fwd("POST", "/v1/chat/completions", json.dumps(j).encode())

    srv = ThreadingHTTPServer(("0.0.0.0", int(spec.get("port") or 0)), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    t0, max_s, idle_s = time.time(), int(spec.get("max_s") or 5400), int(spec.get("idle_s") or 900)
    print(f"lane-hold: listening port={srv.server_address[1]} model={model} max_s={max_s} idle_s={idle_s}", flush=True)
    why, beat_s, beat_n, beat_t = "released", int(spec.get("beat_s") or 60), 0, time.time()
    while not stop.wait(2):
        if time.time() - beat_t >= beat_s:
            # a line only when the harness used the lane: the queue reads log writes as progress and stops a silent job at 15 min
            if st["requests"] != beat_n or st["inflight"]:
                now = [f"request {n}: {step}, still answering after {took(time.time() - t)}" for n, (t, step) in sorted(dict(live).items())]
                say("; ".join(now) or f"between requests, {st['requests']} so far")
            beat_n, beat_t = st["requests"], time.time()
        if time.time() - t0 > max_s:
            why = "max_s"; break
        if not st["inflight"] and time.time() - st["last"] > idle_s:
            why = "idle"; break
    srv.shutdown()
    out = {**{k: v for k, v in st.items() if k not in ("last", "inflight")}, "ended": why, "elapsed_s": round(time.time() - t0, 1)}
    Path(a.cwd, "run.json").write_text(json.dumps(out, indent=1))
    print("lane-hold: " + " ".join(f"{k}={v}" for k, v in out.items()), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
