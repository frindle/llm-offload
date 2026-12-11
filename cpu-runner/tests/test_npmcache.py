"""agent/npmcache.py against a fake upstream registry on loopback: no internet."""
import base64, hashlib, http.server, json, os, socket, sys, tempfile, threading, types, unittest, urllib.error, urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "agent"))
import ci, npmcache   # noqa: E402


def integ(b):
    return "sha512-" + base64.b64encode(hashlib.sha512(b).digest()).decode()


class Upstream:
    """Fake registry: PKGS = {name: {version: bytes}}; BAD = {(name, version)} whose packument lies about the digest."""

    def __init__(self, pkgs, bad=()):
        self.pkgs, self.bad = pkgs, set(bad)
        self.tarball_gets, self.packument_gets, self.seen_headers = 0, 0, []
        up = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                up.seen_headers.append(dict(self.headers))
                path = self.path.replace("%2F", "/")
                name = path[1:].split("/-/")[0]
                if name not in up.pkgs:
                    return self.send_response(404) or self.send_header("Content-Length", "0") or self.end_headers()
                if "/-/" in path:
                    ver = path.rsplit("/-/", 1)[1][len(name.rsplit("/", 1)[-1]) + 1:-4]
                    up.tarball_gets += 1
                    body = up.pkgs[name][ver]
                else:
                    up.packument_gets += 1
                    vs = {v: {"dist": {"integrity": integ(b"x" if (name, v) in up.bad else b),
                                       "tarball": "%s/%s/-/%s-%s.tgz" % (up.base, name, name.rsplit("/", 1)[-1], v)}}
                          for v, b in up.pkgs[name].items()}
                    body = json.dumps({"name": name, "versions": vs}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def get(cache, path, method="GET", headers=None):
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (cache.port, path), method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""


class Base(unittest.TestCase):
    pkgs = {"left-pad": {"1.0.0": b"A" * 1000, "1.1.0": b"B" * 1000}, "@sc/pkg": {"2.0.0": b"C" * 500}}
    bad = ()
    cap = 10 << 30

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.up = Upstream(self.pkgs, self.bad)
        self.now = [1000.0]
        self.logs = []
        self.cache = npmcache.NpmCache(self.tmp, 0, self.cap, upstream=self.up.base, clock=lambda: self.now[0],
                                       log=lambda e, **kw: self.logs.append((e, kw)), stats_every=3600)
        self.cache.start()

    def tearDown(self):
        self.cache.stop()
        self.up.close()
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def stored(self):
        return [os.path.join(d, f) for d, _, fs in os.walk(os.path.join(self.tmp, "pkg")) for f in fs]


class TestPaths(unittest.TestCase):
    def test_valid(self):
        n = npmcache.normalize
        self.assertEqual(n("/left-pad"), ("packument", "left-pad"))
        self.assertEqual(n("/@sc/pkg"), ("packument", "@sc/pkg"))
        self.assertEqual(n("/@sc%2Fpkg"), ("packument", "@sc/pkg"))
        self.assertEqual(n("/@sc%2fpkg"), ("packument", "@sc/pkg"))
        self.assertEqual(n("/left-pad/-/left-pad-1.0.0.tgz"), ("tarball", "left-pad", "left-pad-1.0.0.tgz"))
        self.assertEqual(n("/@sc/pkg/-/pkg-2.0.0-beta.1+b.tgz"), ("tarball", "@sc/pkg", "pkg-2.0.0-beta.1+b.tgz"))

    def test_rejected(self):
        for p in ("/", "/..", "/../etc/passwd", "/a/../b", "/left-pad/-/../../x.tgz", "/left-pad/-/other-1.0.0.tgz",
                  "/left-pad/-/left-pad-1.0.0.tgz/x", "/a%2e%2e/b", "/a%00", "/left-pad?x=1", "/-/npm/v1/security/audits",
                  "/left-pad/-/left-pad-1.0.0.tar", "//left-pad", "/@sc", "/a b", "/.hidden", "/left-pad/-/left-pad-1/../..tgz",
                  "/x" * 2, "/%2e%2e/%2e%2e"):
            self.assertIsNone(npmcache.normalize(p), p)


class TestCache(Base):
    def test_miss_stores_then_hit_is_served_from_disk(self):
        self.assertEqual(get(self.cache, "/left-pad/-/left-pad-1.0.0.tgz"), (200, b"A" * 1000))
        self.assertEqual(self.up.tarball_gets, 1)
        self.assertEqual(len(self.stored()), 1)
        self.up.pkgs["left-pad"]["1.0.0"] = b"CHANGED"                                  # upstream no longer matters
        self.assertEqual(get(self.cache, "/left-pad/-/left-pad-1.0.0.tgz"), (200, b"A" * 1000))
        self.assertEqual(self.up.tarball_gets, 1)
        self.assertEqual((self.cache.stats["hits"], self.cache.stats["misses"]), (1, 1))
        self.assertEqual(self.cache.stats["served_bytes"], 2000)
        self.assertGreaterEqual(self.cache.stats["upstream_bytes"], 1000)

    def test_scoped_tarball_and_head(self):
        self.assertEqual(get(self.cache, "/@sc/pkg/-/pkg-2.0.0.tgz", "HEAD"), (200, b""))
        self.assertEqual(get(self.cache, "/@sc/pkg/-/pkg-2.0.0.tgz")[1], b"C" * 500)

    def test_unknown_package_and_version(self):
        self.assertEqual(get(self.cache, "/nope/-/nope-1.0.0.tgz")[0], 404)
        self.assertEqual(get(self.cache, "/left-pad/-/left-pad-9.9.9.tgz")[0], 404)
        self.assertEqual(self.stored(), [])

    def test_packument_rewritten_and_cached_for_ttl(self):
        st, body = get(self.cache, "/@sc%2Fpkg", headers={"Accept": "application/vnd.npm.install-v1+json"})
        self.assertEqual(st, 200)
        self.assertIn(("http://198.51.100.85:%d/@sc/pkg/-/pkg-2.0.0.tgz" % self.cache.port).encode(), body)
        self.assertNotIn(self.up.base.encode(), body)
        get(self.cache, "/@sc/pkg", headers={"Accept": "application/vnd.npm.install-v1+json"})
        self.assertEqual(self.up.packument_gets, 1)
        self.now[0] += 301
        get(self.cache, "/@sc/pkg", headers={"Accept": "application/vnd.npm.install-v1+json"})
        self.assertEqual(self.up.packument_gets, 2)

    def test_client_headers_are_not_forwarded(self):
        get(self.cache, "/left-pad", headers={"Authorization": "Bearer SECRET", "Cookie": "a=b", "Accept": "bad\x01"})
        h = {k.lower(): v for k, v in self.up.seen_headers[-1].items()}
        self.assertNotIn("authorization", h)
        self.assertNotIn("cookie", h)
        self.assertEqual(h["accept"], "application/json")

    def test_odd_requests_rejected(self):
        for m in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "TRACE", "FOO"):
            self.assertEqual(get(self.cache, "/left-pad", m)[0], 405, m)
        self.assertEqual(get(self.cache, "/left-pad/-/..%2f..%2fx-1.tgz")[0], 404)
        self.assertEqual(get(self.cache, "/left-pad?write=1")[0], 404)
        s = socket.create_connection(("127.0.0.1", self.cache.port))
        s.sendall(b"GET /left-pad HTTP/1.1\r\nHost: x\r\nContent-Length: 5\r\n\r\nhello")
        self.assertIn(b" 400 ", s.recv(100))
        s.close()
        self.assertEqual(self.up.packument_gets + self.up.tarball_gets, 0)

    def test_stats_are_logged_as_counts(self):
        get(self.cache, "/left-pad/-/left-pad-1.0.0.tgz")
        self.cache.report(force=True)
        ev, kw = self.logs[-1]
        self.assertEqual(ev, "npm_cache_stats")
        self.assertEqual((kw["hits"], kw["misses"]), (0, 1))
        self.assertNotIn("left-pad", json.dumps(kw))


class TestIntegrity(Base):
    bad = {("left-pad", "1.1.0")}

    def test_mismatch_is_refused_and_not_stored(self):
        self.assertEqual(get(self.cache, "/left-pad/-/left-pad-1.1.0.tgz")[0], 502)
        self.assertEqual(self.stored(), [])
        self.assertEqual(os.listdir(os.path.join(self.tmp, "tmp")), [])
        self.assertEqual(get(self.cache, "/left-pad/-/left-pad-1.0.0.tgz")[0], 200)       # the good version is unaffected


class TestPrune(Base):
    cap = 2500

    def test_oldest_access_goes_first(self):
        self.up.pkgs["big"] = {"1.0.0": b"D" * 1000, "2.0.0": b"E" * 1000, "3.0.0": b"F" * 1000}
        for v in ("1.0.0", "2.0.0"):
            get(self.cache, "/big/-/big-%s.tgz" % v)
        os.utime(self.cache.path("big", "big-1.0.0.tgz"), (1, 1))
        os.utime(self.cache.path("big", "big-2.0.0.tgz"), (2, 2))
        get(self.cache, "/big/-/big-1.0.0.tgz")                                             # a hit makes 1.0.0 the newest
        get(self.cache, "/big/-/big-3.0.0.tgz")                                             # 3000 > 2500: prune
        names = sorted(os.path.basename(p) for p in self.stored())
        self.assertNotIn("big-2.0.0.tgz", names)
        self.assertIn("big-1.0.0.tgz", names)
        self.assertLessEqual(self.cache.size, 2500)


class TestFallback(unittest.TestCase):
    def svc(self, cache, port=4873):
        return types.SimpleNamespace(npm=cache, cfg=types.SimpleNamespace(npm_port=port, npm_dir=tempfile.mkdtemp(),
                                                                         npm_cap_bytes=1 << 20), log=lambda *a, **k: None)

    def test_no_cache_or_dead_cache_means_public_registry(self):
        self.assertIsNone(ci.CiService.npm_registry(self.svc(None)))
        tmp = tempfile.mkdtemp()
        c = npmcache.NpmCache(tmp, 0, 1 << 20, stats_every=3600)
        c.start()
        s = self.svc(c, c.port)
        self.assertEqual(ci.CiService.npm_registry(s), "http://198.51.100.85:%d/" % c.port)
        c.stop()
        self.assertIsNone(ci.CiService.npm_registry(s))

    def test_cache_that_cannot_bind_is_off_not_fatal(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        s = self.svc(None, sock.getsockname()[1])
        ci.CiService.start_npm(s)
        sock.close()
        self.assertIsNone(s.npm)
        self.assertIsNone(ci.CiService.npm_registry(s))

    def test_seed_carries_the_registry_only_when_given(self):
        self.assertNotIn("npm-registry", ci.seed_files("J", "ci-1", "o/r"))
        self.assertEqual(ci.seed_files("J", "ci-1", "o/r", "http://198.51.100.85:4873/")["npm-registry"], "http://198.51.100.85:4873/")


class TestGuestScripts(unittest.TestCase):
    def run_hook(self, env):
        import subprocess
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "hook.sh")
        open(path, "w").write(ci.HOOK_JOB_STARTED)
        e = {"PATH": os.environ["PATH"], "RUNNER_TEMP": tmp, "CI_EXPECT_FILE": os.path.join(tmp, "none")}
        e.update(env)
        r = subprocess.run(["bash", path], env=e, capture_output=True, text=True)
        return tmp, r

    def test_hook_points_job_containers_at_the_cache_and_still_refuses(self):
        tmp, r = self.run_hook({"NPM_CONFIG_REGISTRY": "http://198.51.100.85:4873/", "GITHUB_REPOSITORY": "o/r"})
        self.assertEqual(open(os.path.join(tmp, "_github_home", ".npmrc")).read(), "registry=http://198.51.100.85:4873/\n")
        self.assertNotEqual(r.returncode, 0)                  # the repo check still fails the hook (no expect file)

    def test_hook_writes_nothing_without_a_cache(self):
        tmp, _ = self.run_hook({})
        self.assertFalse(os.path.exists(os.path.join(tmp, "_github_home")))

    def test_run_job_passes_the_seed_registry_to_the_runner_only_when_present(self):
        self.assertIn("/mnt/seed/npm-registry", ci.GUEST_RUN_JOB)
        self.assertIn('${NPMR:+NPM_CONFIG_REGISTRY="$NPMR"}', ci.GUEST_RUN_JOB)


if __name__ == "__main__":
    unittest.main()
