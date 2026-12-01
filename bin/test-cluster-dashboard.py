#!/usr/bin/env python3
"""Pair/Unpair request path: the API writes a request, the lease hook turns it into bloom-mode argv, status has no key.
Needs python >= 3.12 + PyYAML (imports the dashboard module). Prints CLUSTER_DASH_OK."""
import io, json, os, sys, tempfile, time
from importlib.machinery import SourceFileLoader
from pathlib import Path
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
home = tempfile.mkdtemp(prefix="qcd-")
os.environ.update(BPAIR_HOME=home, BPAIR_CONFIG=home + "/none.json")
os.environ.pop("QUEUE_CLUSTER_CONTROL", None)
import bloom_pair as bp, cluster_lease as cl
fails = 0
def chk(n, c, d=""):
    global fails
    print(("ok   - " if c else "FAIL - ") + n + ("" if c else f": {d!r}")); fails += 0 if c else 1

M = "nvidia/nvidia-nemotron-3.5-super"
cl._CACHE["ids"] = {M}
cfg = bp.load_config()
got = []
st = cl.status()
chk("status default solo/off, no key", st["phase"] == "solo" and st["mode"] == "off" and "api_key" not in json.dumps(st), st)
cl.request_write("pair", None)
chk("mode off: hook ignores and leaves the file", cl.hook([], mode="off", cfg=cfg, ids={M}, spawn=got.append) is None and not got)
d = cl.hook([], mode="shadow", cfg=cfg, ids={M}, spawn=got.append)
chk("shadow: request consumed, nothing spawned", not got and not cl.request_path().exists(), got)
cl.request_write("pair", None)
cl.hook([], mode="on", cfg=cfg, ids={M}, spawn=got.append)
chk("on: pair request spawns bloom-mode big for the pair-only model", got and got[-1][-4:] == ["big", "--apply", "--model", M], got)
cl.request_write("unpair")
got.clear(); cl._CHILD["p"] = None
cl.hook([], mode="on", cfg=cfg, ids={M}, spawn=got.append)
chk("on: unpair spawns solo", got and got[-1][-2:] == ["solo", "--apply"], got)
cl.request_write("pair"); p = cl.request_path(); d = json.loads(p.read_text()); d["at"] -= 4000; p.write_text(json.dumps(d))
got.clear(); cl.hook([], mode="on", cfg=cfg, ids={M}, spawn=got.append)
chk("stale request dropped", not got and not p.exists(), got)
try: cl.request_write("explode"); chk("bad action refused", False)
except ValueError: chk("bad action refused", True)

# apply_request (agent path)
got.clear(); cl._CHILD["p"] = None
chk("apply off: refused", not cl.apply_request("pair", mode="off", spawn=got.append, ids={M})["ok"] and not got)
r = cl.apply_request("pair", mode="on", spawn=got.append, ids={M}, cfg=cfg)
chk("apply pair spawns big", r["ok"] and got[-1][-4:] == ["big", "--apply", "--model", M], (r, got))
chk("apply bad want", not cl.apply_request("nope", mode="on")["ok"])
# agent HTTP round trip
import http.client, threading
qa = SourceFileLoader("qagent_cluster", str(HERE / "queue-agent.py")).load_module()
cl._CHILD["p"] = None
spawned = []
cl._spawn = lambda argv: spawned.append(argv)
cl._CACHE["ids"] = {M}; cl.refresh_ids = lambda cfg, now=None: {M}
srv, _ = qa.build_server({"bind": "127.0.0.1", "port": 0}, "tok")
threading.Thread(target=srv.serve_forever, daemon=True).start()
def call(method, path, body=None, tok="tok"):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
    c.request(method, path, body=json.dumps(body) if body is not None else None, headers={"Authorization": "Bearer " + tok, "Content-Type": "application/json"})
    r = c.getresponse(); b = json.loads(r.read() or b"{}"); c.close(); return r.status, b
os.environ["QUEUE_CLUSTER_CONTROL"] = "off"
chk("agent GET /v1/cluster", call("GET", "/v1/cluster")[0] == 200)
chk("agent unauthorized", call("GET", "/v1/cluster", tok="bad")[0] == 401)
chk("agent POST refused while off", call("POST", "/v1/cluster", {"action": "pair"})[0] == 409 and not spawned)
os.environ["QUEUE_CLUSTER_CONTROL"] = "on"
chk("agent POST pair starts big", call("POST", "/v1/cluster", {"action": "pair"})[0] == 200 and spawned and spawned[-1][-4] == "big", spawned)
chk("agent POST bad action 400", call("POST", "/v1/cluster", {"action": "x"})[0] == 400)
srv.shutdown()
os.environ.pop("QUEUE_CLUSTER_CONTROL", None)

# HTTP handler
q = SourceFileLoader("qapi_cluster", str(HERE / "ollama-queue-api.py")).load_module()
H = q.Handler if hasattr(q, "Handler") else None
class Fake:
    def __init__(s, body): s.headers = {"Content-Length": str(len(body))}; s.rfile = io.BytesIO(body); s.out = None
    def _json(s, o, status=200): s.out = (status, o)
fn = q.H._cluster_post if hasattr(q, "H") else None
for name in dir(q):
    o = getattr(q, name)
    if isinstance(o, type) and hasattr(o, "_cluster_post"): fn = o._cluster_post
f = Fake(b'{"action":"pair"}'); fn(f)
chk("POST refused unless mode on", f.out[0] == 409, f.out)
os.environ["QUEUE_CLUSTER_CONTROL"] = "on"
f = Fake(b'{"action":"pair"}'); fn(f)
chk("POST pair writes a request", f.out[0] == 200 and cl.request_path().exists(), f.out)
f = Fake(b'{"action":"x"}'); fn(f)
chk("POST bad action 400", f.out[0] == 400, f.out)
chk("page has the button and the endpoint", "clusterBtn" in q.INDEX_HTML if hasattr(q, "INDEX_HTML") else "clusterBtn" in open(q.__file__).read())
print("CLUSTER_DASH_OK" if not fails else f"{fails} FAILED"); sys.exit(1 if fails else 0)
