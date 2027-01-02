#!/usr/bin/env python3
"""Tests for lane-hold-runner.py against a fake lane on 127.0.0.1: token refusal, forwarding (key added, model set,
missing sampling fields filled, the request's own kept), streaming pass-through, release, idle end.  python3 test-lane-hold-runner.py"""
import hashlib, json, os, socket, subprocess, sys, tempfile, threading, time, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
FAILS = []
seen = []


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  {detail}"))
    if not ok:
        FAILS.append(name)


class Lane(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        seen.append(("GET", self.path, self.headers.get("Authorization"), None))
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(b'{"data":[{"id":"m"}]}')

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        seen.append(("POST", self.path, self.headers.get("Authorization"), body))
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
        if body.get("stream"):
            for i in range(3):
                self.wfile.write(f"data: {i}\n\n".encode()); self.wfile.flush()
            return
        self.wfile.write(json.dumps({"choices": [{"message": {"content": "hi"}}],
                                     "usage": {"prompt_tokens": 7, "completion_tokens": 2}}).encode())


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close()
    return p


def req(port, path, tok, body=None, method=None):
    h = {"Content-Type": "application/json"}
    if tok:
        h["Authorization"] = f"Bearer {tok}"
    r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode() if body is not None else None,
                               headers=h, method=method or ("POST" if body is not None else "GET"))
    try:
        with urllib.request.urlopen(r, timeout=20) as x:
            return x.status, x.read()
    except urllib.error.HTTPError as e:
        return e.code, b""


def start(tmp, port, lane_port, token, model="gemma-4-26b-qat-4bit", **extra):
    task = tmp / f"task-{port}.json"
    task.write_text(json.dumps({"token_sha256": hashlib.sha256(token.encode()).hexdigest(), "port": port, **extra}))
    env = {**os.environ, "HOME": str(tmp), "DARKBLOOM_API_KEY": "lane-key", "DARKBLOOM_BASE_URL": f"http://127.0.0.1:{lane_port}/v1"}
    cwd = tmp / f"cwd-{port}"; cwd.mkdir()
    p = subprocess.Popen([sys.executable, str(HERE / "lane-hold-runner.py"), "--model", model,
                          "--host", f"http://127.0.0.1:{lane_port}/v1", "--cwd", str(cwd), "--task-file", str(task)],
                         env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    return p, cwd


def main():
    lane = ThreadingHTTPServer(("127.0.0.1", 0), Lane)
    threading.Thread(target=lane.serve_forever, daemon=True).start()
    lp = lane.server_address[1]
    tmp = Path(tempfile.mkdtemp(prefix="lanehold-"))
    port, tok = free_port(), "trial-token-1"
    p, cwd = start(tmp, port, lp, tok)

    check("no token: 401", req(port, "/v1/models", None)[0] == 401)
    check("wrong token: 401", req(port, "/v1/chat/completions", "nope", {"messages": []})[0] == 401)
    check("refused requests never reach the lane", not seen, seen)
    st, body = req(port, "/v1/models", tok)
    check("models forwarded", st == 200 and b'"id":"m"' in body, (st, body))
    st, body = req(port, "/v1/chat/completions", tok, {"model": "whatever", "messages": [{"role": "user", "content": "x"}],
                                                        "temperature": 0.11})
    fwd = seen[-1]
    check("chat forwarded with the lane key, never the harness token", fwd[2] == "Bearer lane-key", fwd[2])
    check("model set to the job's model", fwd[3]["model"] != "whatever", fwd[3].get("model"))
    check("the request's own temperature kept", fwd[3].get("temperature") == 0.11, fwd[3])
    check("answer passed back", st == 200 and b'"hi"' in body, body)
    st, body = req(port, "/v1/chat/completions", tok, {"messages": [], "stream": True})
    check("stream passed through whole", body == b"data: 0\n\ndata: 1\n\ndata: 2\n\n", body)
    check("other paths 404", req(port, "/v1/embeddings", tok, {})[0] == 404)
    check("release answers 200", req(port, "/release", tok, {})[0] == 200)
    out, _ = p.communicate(timeout=20)
    check("release ends the job with rc 0", p.returncode == 0, (p.returncode, out[-300:]))
    rj = json.loads((cwd / "run.json").read_text())
    check("run.json counts", rj["ended"] == "released" and rj["requests"] == 3 and rj["refused"] == 2
          and rj["prompt_tokens"] == 7 and rj["completion_tokens"] == 2, rj)
    check("token and key never printed", tok not in out and "lane-key" not in out, out)

    port2 = free_port()
    p2, cwd2 = start(tmp, port2, lp, tok, idle_s=4, beat_s=1)
    out2, _ = p2.communicate(timeout=30)
    check("idle job ends by itself", json.loads((cwd2 / "run.json").read_text())["ended"] == "idle")
    check("no progress line without requests (a silent harness still stalls)", "between requests" not in out2, out2)

    port3 = free_port()
    p3, _ = start(tmp, port3, lp, tok, beat_s=1)
    req(port3, "/v1/models", tok); time.sleep(3.5)
    req(port3, "/release", tok, {})
    out3, _ = p3.communicate(timeout=20)
    check("alive line while the harness uses the lane", "between requests, 1 so far" in out3, out3)

    port4 = free_port()                                  # a model of the Unraid Ollama lane keeps its own tag
    p4, _ = start(tmp, port4, lp, tok, model="some-coder:30b")
    req(port4, "/v1/chat/completions", tok, {"messages": []})
    req(port4, "/note", tok, {"x": "check still fails"})
    req(port4, "/release", tok, {}); out4, _ = p4.communicate(timeout=20)
    check("the log names the step, the answer and the note, never the prompt",
          "request 1: asking the model" in out4 and "request 1: answered, 2 tokens written after" in out4 and "check still fails" in out4
          and "messages" not in out4, out4)
    check("an Ollama tag is sent as it is, without the Darkbloom key", seen[-1][3]["model"] == "some-coder:30b" and seen[-1][2] is None, seen[-1])
    lane.shutdown()
    print(f"{'FAILED' if FAILS else 'ok'}: {len(FAILS)} failing")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
