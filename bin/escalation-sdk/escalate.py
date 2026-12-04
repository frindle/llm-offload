"""escalate.py v1: report a repeated, code-shaped failure to the owner's job queue (stdlib only).

POSTs the *shape* of a failure (never data) to {queue}/api/escalations at counts 1, 3, 10, 30, 100.
Off unless ESCALATION_QUEUE_URL, ESCALATION_QUEUE_TOKEN and ESCALATION_REPO are all set.
Same contract as escalate.ts; test_conformance.py keeps the two identical. Nothing here raises.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("escalate")

ROUTE = "/api/escalations"
POST_AT = (1, 3, 10, 30, 100)
MAX_KINDS, MAX_FIELDS, MAX_FIELD, MAX_FIXTURE = 20, 8, 160, 16000
TIMEOUT_S = 10
CLASSES = ("selector", "parse", "schema", "logic")
_KEY = re.compile(r"\A[a-z][a-z_]{0,23}\Z")
_NAME = re.compile(r"\A[a-z0-9][a-z0-9-]{0,47}\Z")
_WS = "[ \t\r\n\f]"


def _digits(s: str) -> str:
    return re.sub(r"[0-9]", "0", s)


# --- shapers: each returns a string with every value left out -------------------------------------

_VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
_TAG = re.compile(r"<(/?)([A-Za-z][A-Za-z0-9:_-]*)((?:\"[^\"]*\"|'[^']*'|[^>\"'])*)>")
_DROP = re.compile(r"<!--[\s\S]*?-->|<(script|style)\b[^>]*>[\s\S]*?</\1[ \t\r\n\f]*>", re.I)


def shape_html(raw, max_lines: int = 300, max_chars: int = 12000) -> str:
    """HTML or XML as tag and attribute names only: no text, no attribute values."""
    # Drop comments and script/style bodies until nothing changes, so a removal cannot splice a new one together.
    text, prev = str(raw or "")[:1_000_000], None
    while prev != text:
        prev, text = text, _DROP.sub("", text)
    lines, seen, depth = [], {}, 0
    for m in _TAG.finditer(text):
        name = _digits(m.group(2))[:32]
        if m.group(1):
            depth = max(0, depth - 1)
            continue
        rest = re.sub(r"\"[^\"]*\"|'[^']*'", '""', m.group(3))
        attrs = sorted({_digits(a)[:32] for a in re.findall(r"[A-Za-z_:@][-A-Za-z0-9_:.]*", rest)})[:12]
        line = "  " * min(depth, 12) + name + "".join(" @" + a for a in attrs)
        if not (rest.rstrip().endswith("/") or name.lower() in _VOID):
            depth += 1
        seen[line] = seen.get(line, 0) + 1
        if seen[line] <= 3 and len(lines) < max_lines:
            lines.append(line)
    return "\n".join(lines)[:max_chars] + "\n"


def shape_json(raw, max_lines: int = 60) -> str:
    """JSON as keys and value types only (never a value). Takes a parsed value or a JSON string."""
    if isinstance(raw, (str, bytes)):
        try:
            raw = json.loads(raw)
        except ValueError:
            return "not json\n"
    lines: list = []

    def kind(v):
        if v is None:
            return "null"
        if isinstance(v, bool):
            return "boolean"
        if isinstance(v, (int, float)):
            return "number"
        return "string" if isinstance(v, str) else "array" if isinstance(v, list) else "object"

    def walk(v, label, depth):
        if len(lines) >= max_lines:
            return
        lines.append("  " * depth + label + kind(v))
        if depth >= 6:
            return
        if isinstance(v, dict):
            for k in sorted(v)[:40]:
                walk(v[k], _digits(str(k))[:40] + ": ", depth + 1)
        elif isinstance(v, list) and v:
            walk(v[0], "[]: ", depth + 1)

    walk(raw, "", 0)
    return "\n".join(lines) + "\n"


_URL, _EMAIL = re.compile(r"\A(?:https?://|www\.)\S+\Z", re.I), re.compile(r"\A[^ \t\r\n\f@]+@[^ \t\r\n\f@]+\.[^ \t\r\n\f@]+\Z")
_MONEY = re.compile(r"[$€£¥][0-9]|\A[0-9][0-9,]*\.[0-9]{2}\Z")


def _word(t: str, vocab) -> str:
    if vocab is None:
        return _digits(t)[:40]
    if re.search(r"[0-9]", t):
        return _digits(t)[:40]
    w = re.sub(r"\A[^a-z]+|[^a-z]+\Z", "", t.lower())
    return w if w in vocab else "<w>"


def shape_text(raw, vocab=None, max_lines: int = 40, max_tokens: int = 24) -> str:
    """Plain text with urls, emails and money masked and every digit written 0.
    Words are kept unless `vocab` (a set of lowercase words) is given: then any other word is <w>, so names never leave."""
    out = []
    for line in re.split(r"\r?\n", str(raw or "")[:200_000]):
        toks = []
        for t in re.split(_WS + "+", line):
            if not t:
                continue
            toks.append("<url>" if _URL.match(t) else "<email>" if _EMAIL.match(t)
                        else "<money>" if _MONEY.search(t) else _word(t, vocab))
            if len(toks) >= max_tokens:
                break
        if toks:
            out.append(" ".join(toks))
        if len(out) >= max_lines:
            break
    return "\n".join(out) + "\n"


# --- reporter ---------------------------------------------------------------------------------------

def fingerprint(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:16]


def _default_post(url, headers, body, timeout):
    if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
        raise ValueError("queue url must be http or https")
    req = urllib.request.Request(url, data=body, method="POST", headers=headers)
    try:
        # The scheme is checked above, so file:// and other handlers cannot be reached.
        with urllib.request.urlopen(req, timeout=timeout) as res:  # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected
            return res.status
    except urllib.error.HTTPError as exc:
        return exc.code


class Reporter:
    def __init__(self, repo, component, url, token, *, post=None, today=None):
        self.repo, self.component, self.token = repo, component, token
        self.url = url.rstrip("/") + ROUTE
        self._post = post or _default_post
        self._today = today or (lambda: dt.date.today().isoformat())
        self._rows: dict = {}

    def note(self, error_class: str, signal: str, shape: str, fixture_text: str | None = None, fields: dict | None = None) -> bool:
        """Count one failure; True when a report was posted and accepted. Never raises."""
        try:
            if error_class not in CLASSES or not _NAME.match(signal or ""):
                return False
            shape = str(shape or "")
            fp = fingerprint(self.component, signal, shape)
            row = self._rows.get(fp)
            if row is None:
                if len(self._rows) >= MAX_KINDS:
                    return False
                row = self._rows[fp] = {"count": 0, "first": self._today(), "dead": False}
            row["count"] += 1
            if row["dead"] or row["count"] not in POST_AT:
                return False
            clean = {"shape": shape.split("\n", 1)[0]}
            clean.update(fields or {})
            clean = {k: re.sub(r"[\x00-\x1f\x7f]+", " ", v)[:MAX_FIELD] for k, v in clean.items()
                     if _KEY.match(str(k)) and isinstance(v, str)}
            body = {"repo": self.repo, "component": self.component, "error_class": error_class, "signal": signal,
                    "fingerprint": fp, "count": row["count"], "first_day": row["first"], "last_day": self._today(),
                    "fields": dict(list(clean.items())[:MAX_FIELDS]),
                    "fixture": {"name": "%s-%s.txt" % (signal[:30].rstrip("-"), fp[:8]),
                                "text": (fixture_text if fixture_text is not None else shape)[:MAX_FIXTURE] or "empty\n"}}
            status = self._post(self.url, {"Authorization": "Bearer " + self.token, "Content-Type": "application/json"},
                                json.dumps(body).encode(), TIMEOUT_S)
            ok = 200 <= status < 300
            if 400 <= status < 500:
                row["dead"] = True  # the queue refused it; sending it again would not help
            log.info("escalation: component=%s count=%d sent=%s", self.component, row["count"], ok)
            return ok
        except Exception as exc:  # never the caller's problem; a 5xx or network error simply waits for the next count
            log.info("escalation: component=%s not sent (%s)", self.component, type(exc).__name__)
            return False


def from_env(component: str, env=None, **kw) -> Reporter | None:
    """A Reporter when ESCALATION_QUEUE_URL, ESCALATION_QUEUE_TOKEN and ESCALATION_REPO are all set, else None."""
    e = os.environ if env is None else env
    url, token, repo = (str(e.get(k) or "").strip() for k in ("ESCALATION_QUEUE_URL", "ESCALATION_QUEUE_TOKEN", "ESCALATION_REPO"))
    if not (url and token and repo) or not url.startswith(("http://", "https://")):
        return None
    return Reporter(repo, component, url, token, **kw)
