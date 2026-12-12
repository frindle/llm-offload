"""Read-through npm registry cache for the CI virtual machines (stdlib only, one thread inside the agent process).

Guests reach it as http://10.0.2.2:<port>/ (QEMU user-net maps that address to the host's loopback). Every package version
is downloaded from the public registry once and kept in ONE store shared by all repos and jobs.

Trust model: only GET/HEAD; the upstream is fixed (https://registry.npmjs.org) and only a validated package name / tarball
file name is ever put into the upstream URL; nothing a client sends is stored or forwarded (no auth header, no body, only a
sanitised Accept). A tarball is stored only after its sha512 matches `dist.integrity` of the version's packument, fetched by
this process. The store must sit in a root-only folder (the agent uses its state dir), never in a job-writable one."""
import base64, hashlib, http.server, json, os, re, shutil, threading, time, urllib.error, urllib.request, zlib

UPSTREAM = "https://registry.npmjs.org"
PACKUMENT_MAX = 128 << 20
TARBALL_MAX = 512 << 20
PACKUMENT_TTL = 300
PACKUMENT_KEEP = 256                         # packuments held in memory
_N = r"[A-Za-z0-9][A-Za-z0-9._~-]{0,213}"
NAME = r"(?:@%s/)?%s" % (_N, _N)
PACKUMENT_RE = re.compile(r"^/(%s)$" % NAME)
TARBALL_RE = re.compile(r"^/(%s)/-/([A-Za-z0-9][A-Za-z0-9._+~-]{0,300}\.tgz)$" % NAME)
SCOPED_ESC_RE = re.compile(r"^/(@[A-Za-z0-9][A-Za-z0-9._~-]{0,213})%2[Ff]([A-Za-z0-9][A-Za-z0-9._~-]{0,213})$")
ACCEPT_RE = re.compile(r"^[A-Za-z0-9/+.;=, *-]{1,200}$")


class Fail(Exception):
    def __init__(self, status):
        super().__init__(status)
        self.status = status


def normalize(path):
    """('packument', name) / ('tarball', name, file) / ('ping',) for a request path, else None. Strict: no query, no
    escapes (except the %2F of a scoped name), no dot segments."""
    if path == "/-/ping":
        return ("ping",)
    m = SCOPED_ESC_RE.match(path)
    if m:
        path = "/%s/%s" % m.groups()
    m = PACKUMENT_RE.match(path)
    if m:
        return ("packument", m.group(1))
    m = TARBALL_RE.match(path)
    if m:
        name, file = m.groups()
        base = name.rsplit("/", 1)[-1]
        if file.startswith(base + "-"):
            return ("tarball", name, file)
    return None


def _read_capped(resp, cap):
    data, n = [], 0
    while True:
        b = resp.read(1 << 20)
        if not b:
            return b"".join(data), n
        n += len(b)
        if n > cap:
            raise Fail(502)
        data.append(b)


class NpmCache:
    def __init__(self, root, port, cap_bytes=10 << 30, public_base="http://10.0.2.2", log=None, stats_every=300,
                 upstream=UPSTREAM, ttl=PACKUMENT_TTL, clock=time.time):
        self.root, self.port, self.cap = root, int(port), int(cap_bytes)
        self.public_base = public_base.rstrip("/")
        self.upstream, self.ttl, self.clock, self.stats_every = upstream.rstrip("/"), ttl, clock, stats_every
        self._log = log or (lambda event, **kw: None)
        self.lock = threading.Lock()
        self.keylocks = {}
        self.packuments = {}                 # (name, abbreviated) -> (time, body, content type)
        self.size = 0
        self.stats = {"hits": 0, "misses": 0, "upstream_bytes": 0, "served_bytes": 0, "errors": 0}
        self.server = self.thread = self.stats_thread = None
        self.stop_ev = threading.Event()
        self.reported = None

    @property
    def public(self):
        return "%s:%d" % (self.public_base, self.port)         # what guests are told tarballs live at

    # ------------------------------------------------------------------ lifecycle
    def start(self):
        """Bind 127.0.0.1:port and serve on a thread. Raises OSError when it cannot (the caller turns the cache off)."""
        if self.stats_thread is None:                        # first start: drop downloads a crash left behind
            shutil.rmtree(os.path.join(self.root, "tmp"), ignore_errors=True)
        os.makedirs(os.path.join(self.root, "tmp"), mode=0o700, exist_ok=True)
        self.size = sum(s for _, s, _ in self._entries())
        cache = self

        class Handler(_Handler):
            owner = cache
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self.port = self.server.server_address[1]               # (0 = any free port, for tests)
        self.server.daemon_threads = True
        self.server.request_queue_size = 64
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.5},
                                       name="npm-cache", daemon=True)
        self.thread.start()
        if self.stats_thread is None:
            self.stats_thread = threading.Thread(target=self._watch, name="npm-cache-stats", daemon=True)
            self.stats_thread.start()

    def stop(self):
        self.stop_ev.set()
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        self.report(force=True)

    def healthy(self):
        """True when the thread runs and answers a ping (checked at every VM launch)."""
        if self.server is None or self.thread is None or not self.thread.is_alive():
            return False
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/-/ping" % self.port, timeout=2) as r:
                return r.status == 200
        except (OSError, urllib.error.URLError):
            return False

    def report(self, force=False):
        with self.lock:
            snap = dict(self.stats, store_bytes=self.size)
        if force or snap != self.reported:
            self.reported = snap
            self._log("npm_cache_stats", hits=snap["hits"], misses=snap["misses"], errors=snap["errors"],
                      upstream_mb=round(snap["upstream_bytes"] / 1e6, 1), served_mb=round(snap["served_bytes"] / 1e6, 1),
                      store_mb=round(snap["store_bytes"] / 1e6, 1))

    def _watch(self):
        while not self.stop_ev.wait(self.stats_every):
            self.report()
            if self.server is not None and not self.healthy():       # a dead listener is rebuilt, never left to fail jobs
                try:
                    self.server.server_close()
                    self.start()
                    self._log("npm_cache_restarted")
                except OSError as e:
                    self._log("npm_cache_restart_failed", error=type(e).__name__)

    def count(self, **kw):
        with self.lock:
            for k, v in kw.items():
                self.stats[k] += v

    # ------------------------------------------------------------------ upstream
    def _get(self, path, accept, cap):
        req = urllib.request.Request(self.upstream + path, headers={
            "Accept": accept, "Accept-Encoding": "gzip", "User-Agent": "ci-npm-cache"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                body, wire = _read_capped(r, cap)
                self.count(upstream_bytes=wire)
                if r.headers.get("Content-Encoding") == "gzip":
                    d = zlib.decompressobj(31)
                    body = d.decompress(body, cap)
                    if d.unconsumed_tail:
                        raise Fail(502)
                return body, r.headers.get("Content-Type", "application/json")
        except urllib.error.HTTPError as e:
            raise Fail(404 if e.code == 404 else 502)
        except (OSError, urllib.error.URLError, zlib.error):
            raise Fail(502)

    def packument(self, name, accept="application/json", fresh=False):
        """(body, content type) of a packument with tarball URLs pointed at this cache; cached for `ttl` seconds."""
        abbr = "install-v1" in accept
        key = (name, abbr)
        now = self.clock()
        with self.lock:
            hit = self.packuments.get(key)
        if hit and not fresh and now - hit[0] < self.ttl:
            return hit[1], hit[2]
        body, ctype = self._get("/" + name.replace("/", "%2F"),
                                "application/vnd.npm.install-v1+json" if abbr else "application/json", PACKUMENT_MAX)
        body = body.replace((self.upstream + "/").encode(), (self.public + "/").encode())
        with self.lock:
            if len(self.packuments) >= PACKUMENT_KEEP:
                self.packuments.pop(min(self.packuments, key=lambda k: self.packuments[k][0]))
            self.packuments[key] = (now, body, ctype)
        return body, ctype

    def integrity(self, name, file):
        """The sha512 digest (bytes) `dist.integrity` promises for this tarball, or None (old package: only sha1)."""
        version = file[len(name.rsplit("/", 1)[-1]) + 1:-4]
        for fresh in (False, True):                       # a version published in the last minutes: ask upstream again
            body, _ = self.packument(name, "application/vnd.npm.install-v1+json", fresh)
            try:
                dist = json.loads(body)["versions"][version]["dist"]
            except (ValueError, KeyError, TypeError):
                continue
            m = re.fullmatch(r"sha512-([A-Za-z0-9+/]{86}==)", str(dist.get("integrity", "")))
            return base64.b64decode(m.group(1)) if m else None
        raise Fail(404)

    # ------------------------------------------------------------------ store
    def path(self, name, file):
        return os.path.join(self.root, "pkg", name, file)

    def tarball(self, name, file):
        """(path, stored): the tarball on disk. A miss is fetched, hashed and compared with the packument's sha512 before
        it is renamed into the store; a mismatch is never stored (502)."""
        p = self.path(name, file)
        key = name + "/" + file
        with self.lock:
            kl = self.keylocks.setdefault(key, threading.Lock())
        try:
            with kl:
                if os.path.isfile(p):
                    os.utime(p)
                    self.count(hits=1)
                    return p, True
                want = self.integrity(name, file)
                self.count(misses=1)
                tmp = os.path.join(self.root, "tmp", "%d-%s" % (threading.get_ident(), hashlib.sha1(key.encode()).hexdigest()))
                h, n = hashlib.sha512(), 0
                req = urllib.request.Request("%s/%s/-/%s" % (self.upstream, name, file), headers={"User-Agent": "ci-npm-cache"})
                try:
                    with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
                        for b in iter(lambda: r.read(1 << 20), b""):
                            n += len(b)
                            if n > TARBALL_MAX:
                                raise Fail(502)
                            h.update(b)
                            f.write(b)
                except urllib.error.HTTPError as e:
                    raise Fail(404 if e.code == 404 else 502)
                except (OSError, urllib.error.URLError):
                    raise Fail(502)
                finally:
                    self.count(upstream_bytes=n)
                if want is not None and h.digest() != want:
                    os.unlink(tmp)
                    raise Fail(502)
                if want is None:                              # no sha512 to verify against: serve once, keep nothing
                    return tmp, False
                os.makedirs(os.path.dirname(p), exist_ok=True)
                os.replace(tmp, p)
                with self.lock:
                    self.size += n
                    over = self.size > self.cap
                if over:
                    self.prune()
                return p, True
        finally:
            with self.lock:
                self.keylocks.pop(key, None)

    def _entries(self):
        out = []
        for d, _, files in os.walk(os.path.join(self.root, "pkg")):
            for f in files:
                p = os.path.join(d, f)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                out.append((st.st_mtime, st.st_size, p))
        return out

    def prune(self):
        """Delete the least recently used tarballs (hits touch the mtime) until the store is under 90% of the cap."""
        entries = sorted(self._entries())
        total = sum(s for _, s, _ in entries)
        for _, s, p in entries:
            if total <= self.cap * 0.9:
                break
            try:
                os.unlink(p)
                total -= s
            except OSError:
                pass
        with self.lock:
            self.size = total


class _Handler(http.server.BaseHTTPRequestHandler):
    owner = None
    protocol_version = "HTTP/1.1"
    server_version = "ci-npm-cache"

    def log_message(self, *a):
        pass

    def send_error(self, code, message=None, explain=None):
        if code == 501:                                      # an unknown method is a 405 here
            code = 405
        self.close_connection = True                         # a body we did not read must not be parsed as the next request
        self.send_response(code)
        self.send_header("Allow", "GET, HEAD")
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def do_GET(self):
        self.serve(True)

    def do_HEAD(self):
        self.serve(False)

    def serve(self, body):
        c = self.owner
        try:
            if int(self.headers.get("Content-Length") or 0) > 0 or self.headers.get("Transfer-Encoding"):
                raise Fail(400)
            kind = normalize(self.path)
            if kind is None:
                raise Fail(404)
            if kind[0] == "ping":
                return self.reply(b"{}", "application/json", body)
            if kind[0] == "packument":
                accept = self.headers.get("Accept") or ""
                data, ctype = c.packument(kind[1], accept if ACCEPT_RE.match(accept) else "application/json")
                return self.reply(data, ctype, body)
            p, stored = c.tarball(kind[1], kind[2])
            try:
                size = os.path.getsize(p)
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(size))
                self.end_headers()
                if body:
                    c.count(served_bytes=size)              # before the write: a client may read stats as soon as it has the body
                    with open(p, "rb") as f:
                        shutil.copyfileobj(f, self.wfile, 1 << 20)
            finally:
                if not stored:
                    os.unlink(p)
        except Fail as e:
            c.count(errors=1)
            self.send_error_status(e.status)
        except (OSError, ValueError):
            self.close_connection = True

    def send_error_status(self, status):
        self.send_response(status)
        self.send_header("Content-Length", "0")
        if status == 400:
            self.close_connection = True
        self.end_headers()

    def reply(self, data, ctype, body):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if body:
            self.owner.count(served_bytes=len(data))
            self.wfile.write(data)

    do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = lambda self: self.send_error(405)
