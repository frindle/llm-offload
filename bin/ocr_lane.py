"""OCR lane: a memory-only FIFO between callers of POST /api/ocr[/orient] and workers that claim jobs.

Privacy: the request body (a photo of a gift card) and the worker's answer (the codes read from it) live only in this
object, never on disk, in a log or on the dashboard. Each is dropped the moment the answer is delivered or the
caller's deadline passes. Jobs are not in the queue's file-backed state on purpose: that state is persisted and shown.
"""
import collections
import hmac
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path

DEFAULT_WAIT_S = 420.0      # a caller that sent no deadline waits this long (giftCardOcr.ts's default read timeout)
MAX_WAIT_S = 900.0          # whatever deadline a caller sends, never hold a thread longer than this


class Job:
    __slots__ = ("id", "kind", "query", "ctype", "body", "deadline", "result", "queued")

    def __init__(self, kind, query, ctype, body, deadline):
        self.id = uuid.uuid4().hex
        self.kind, self.query, self.ctype, self.body, self.deadline = kind, query, ctype, body, deadline
        self.result = None      # (status, bytes) once a worker answered
        self.queued = time.time()


class OcrLane:
    def __init__(self):
        self._cv = threading.Condition()
        self._fifo = collections.deque()
        self._jobs = {}
        # Dashboard counts (stats()): times and outcomes only, never an id, a body or an answer.
        self._busy = {}                                   # job id -> when a worker claimed it, until it answers
        self._recent = collections.deque(maxlen=500)      # (when, outcome, read seconds or None)
        self._last_poll = None

    def deadline_from(self, header_ms, now=None):
        """Epoch seconds from an X-OCR-Deadline value (epoch ms); absent or bad -> default wait; capped."""
        now = time.time() if now is None else now
        try:
            d = int(header_ms) / 1000.0
        except (TypeError, ValueError):
            d = now + DEFAULT_WAIT_S
        return min(d, now + MAX_WAIT_S)

    def _forget(self, job):
        self._jobs.pop(job.id, None)
        try:
            self._fifo.remove(job)
        except ValueError:
            pass
        job.body = None
        job.result = None

    def submit_and_wait(self, kind, query, ctype, body, deadline, stop=lambda: False, tick=1.0):
        """Queue the job and hold until answered. Returns ("done", status, bytes) | ("timeout",) | ("stop",)."""
        job = Job(kind, query, ctype, body, deadline)
        with self._cv:
            self._jobs[job.id] = job
            self._fifo.append(job)
            self._cv.notify_all()
            try:
                while True:
                    if job.result is not None:
                        return ("done",) + job.result
                    left = job.deadline - time.time()
                    if left <= 0:
                        self._recent.append((time.time(), "timeout", None))
                        return ("timeout",)
                    if stop():
                        return ("stop",)
                    self._cv.wait(min(tick, left))
            finally:
                self._forget(job)

    def claim(self, wait_s, stop=lambda: False):
        """Oldest live job as a dict, or None after wait_s. Jobs past their deadline are dropped, never handed out."""
        end = time.time() + wait_s
        with self._cv:
            while True:
                now = self._last_poll = time.time()
                while self._fifo and self._fifo[0].deadline <= now:
                    self._fifo.popleft().body = None      # its caller times out on its own; nothing to hand out
                if self._fifo:
                    j = self._fifo.popleft()
                    self._busy[j.id] = now
                    out = {"id": j.id, "kind": j.kind, "query": j.query, "ctype": j.ctype, "body": j.body,
                           "deadline": j.deadline}
                    j.body = None                         # the worker holds the only copy now
                    return out
                if end - now <= 0 or stop():
                    return None
                self._cv.wait(min(1.0, end - now))

    def result(self, job_id, status, body):
        """Deliver a worker's answer. False when the job is unknown (its caller already gave up or was answered)."""
        with self._cv:
            now = self._last_poll = time.time()
            t0 = self._busy.pop(job_id, None)
            if t0 is not None:      # counted even when its caller already gave up: the worker did the read
                self._recent.append((now, "ok" if status < 400 else "error", now - t0))
            j = self._jobs.get(job_id)
            if j is None or j.result is not None:
                return False
            j.result = (status, body)
            j.body = None
            self._cv.notify_all()
            return True

    def stats(self, now=None):
        """For the dashboard: counts and seconds only."""
        now = time.time() if now is None else now
        with self._cv:
            for k in [k for k, t in self._busy.items() if now - t > MAX_WAIT_S]:
                del self._busy[k]                         # a worker that died mid-read never answers
            waiting = [now - j.queued for j in self._fifo if j.deadline > now]
            reading = sorted((now - t for t in self._busy.values()), reverse=True)
            hour = [r for r in self._recent if now - r[0] <= 3600]
            last = self._recent[-1][0] if self._recent else None
            poll = self._last_poll
        reads = [r[2] for r in hour if r[2] is not None]
        r1 = lambda x: None if x is None else round(x, 1)
        return {"waiting": len(waiting), "oldest_wait_s": r1(max(waiting, default=None)),
                "reading_s": [r1(x) for x in reading],
                "hour": {k: sum(1 for r in hour if r[1] == k) for k in ("ok", "error", "timeout")},
                "avg_read_s": r1(sum(reads) / len(reads)) if reads else None,
                "last_s_ago": r1(None if last is None else now - last),
                "worker_seen_s_ago": r1(None if poll is None else now - poll)}


# ---- HTTP glue (called from ollama-queue-api.py's Handler.do_POST before the queue's own token check) -------------
# Auth: "Authorization: Bearer <QUEUE_OCR_TOKEN>" (env, or the file named by QUEUE_OCR_TOKEN_FILE). This token opens
# /api/ocr* only, never the rest of the queue, and the queue's token never opens these (they carry card photos).
# POST /api/ocr, /api/ocr/orient   same request / response / status codes as giftcard-ocr's /ocr and /orient;
#                                  held until a worker answers, X-OCR-Deadline (epoch ms) passes (504) or drain (503).
# POST /api/ocr/claim              worker long-poll: 200 + the caller's raw body (headers X-OCR-Job, X-OCR-Kind,
#                                  X-OCR-Query, X-OCR-Deadline, the caller's Content-Type) or 204 for no work.
# POST /api/ocr/<id>/result        worker answer: header X-OCR-Status, body = the JSON to relay.
LANE = OcrLane()
SLOTS = threading.BoundedSemaphore(16)      # /api/ocr* hold a thread for minutes; never starve the general pool
GATED_PATHS = ("/api/ocr", "/api/ocr/orient", "/api/ocr/claim")    # refused while draining
MAX_BODY = 32 * 1024 * 1024                 # same cap as giftcard-ocr's OCR_MAX_BYTES
CLAIM_WAIT_S = 25.0
_RESULT = re.compile(r"^/api/ocr/([0-9a-f]{32})/result$")


MIN_TOKEN_LEN = 24


def token():
    t = (os.environ.get("QUEUE_OCR_TOKEN") or "").strip()
    if not t:
        f = (os.environ.get("QUEUE_OCR_TOKEN_FILE") or "").strip()
        if f:
            try:
                t = Path(f).expanduser().read_text().strip()
            except OSError:
                t = ""
    return t if len(t) >= MIN_TOKEN_LEN else ""


def auth_refusal(headers, tok=None):
    """None when allowed, else (status, message)."""
    tok = token() if tok is None else tok
    if not tok:
        return 503, "OCR lane is off (no QUEUE_OCR_TOKEN on the queue)"
    got = (headers.get("Authorization") or "") if headers is not None else ""
    if got[:7].lower() != "bearer " or not hmac.compare_digest(got[7:].strip().encode(), tok.encode()):
        return 401, "unauthorized"
    return None


def is_ocr_path(path):
    return path.split("?", 1)[0].rstrip("/").startswith("/api/ocr")


def _send(h, status, body, ctype="application/json", extra=()):
    h.send_response(status)
    h.send_header("Content-Type", ctype)
    h.send_header("Content-Length", str(len(body)))
    h.send_header("Cache-Control", "no-store")
    for k, v in extra:
        h.send_header(k, v)
    h.end_headers()
    if body:
        h.wfile.write(body)


def _read(h):
    """The request body, or None after a refusal has been sent."""
    try:
        n = int(h.headers.get("Content-Length") or -1)
    except ValueError:
        n = -1
    if n <= 0 or n > MAX_BODY:
        h._refuse_unread("no image in request" if n <= 0 else "body too large", 400 if n <= 0 else 413)
        return None
    return h.rfile.read(n)


def handle(h, draining, drain_refuse, lane=None):
    lane = lane or LANE
    bad = auth_refusal(h.headers)
    if bad:
        return h._refuse_unread(bad[1], bad[0])
    path, _, qs = h.path.partition("?")
    path = path.rstrip("/")
    if path in ("/api/ocr", "/api/ocr/orient"):
        body = _read(h)
        if body is None:
            return
        out = lane.submit_and_wait("orient" if path.endswith("/orient") else "ocr", qs[:2048],
                                   h.headers.get("Content-Type") or "", body,
                                   lane.deadline_from(h.headers.get("X-OCR-Deadline")), stop=draining)
        del body
        if out[0] == "done":
            return _send(h, out[1], out[2])
        if out[0] == "stop":
            return drain_refuse()
        return _send(h, 504, json.dumps({"ok": False, "error": "TimeoutError: OCR deadline passed"}).encode())
    if path == "/api/ocr/claim":
        job = lane.claim(CLAIM_WAIT_S, stop=draining)
        if job is None:
            return _send(h, 204, b"")
        return _send(h, 200, job["body"], job["ctype"] or "application/octet-stream", (
            ("X-OCR-Job", job["id"]), ("X-OCR-Kind", job["kind"]), ("X-OCR-Query", job["query"]),
            ("X-OCR-Deadline", str(int(job["deadline"] * 1000)))))
    m = _RESULT.match(path)
    if m:
        try:
            status = int(h.headers.get("X-OCR-Status") or 0)
        except ValueError:
            status = 0
        if not 200 <= status <= 599:
            return h._refuse_unread("bad X-OCR-Status", 400)
        body = _read(h)
        if body is None:
            return
        if not lane.result(m.group(1), status, body):
            return _send(h, 404, b'{"ok": false, "error": "no such job"}')
        return _send(h, 200, b'{"ok": true}')
    h._refuse_unread("not found", 404)
