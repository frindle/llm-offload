#!/usr/bin/env python3
"""error_digest: one plain-language digest per day of the errors the Unraid docker containers logged.

The operator's OK, 2026-11-15: "automated error handling for docker containers essentially" (scoped to the
Unraid containers). Runs on Unraid (queue container), reads the operator's Loki log stack, never changes a container: no restarts,
no fix jobs (not approved; ask first).

  error_digest.py run [--day YYYY-MM-DD] [--model M | --no-model] [--no-send]
                                                                     build one day's digest (default: yesterday)
  error_digest.py backfill --days N [--no-model]                     build the last N days, oldest first
  error_digest.py show [--day YYYY-MM-DD]                            print a digest
  error_digest.py days                                               the last 14 digests with their counts
  error_digest.py tick                                               the container's daily run (every.sh 300): see
                                                                     cmd_tick
On a machine whose queue runs elsewhere (queue_config.queue_is_remote(), e.g. the operator's Mac), show and days read
the queue API's GET /api/error-digest (the queue token; see api_read) instead of the local digest dir.
  error_digest.py grading --days N                                   one page for the operator to mark the errors worth knowing

Per day it writes <dir>/digests/<day>.json and <day>.md (dir: $ERROR_DIGEST_DIR, else <dispatch dir>/error-digest).
The plain digest is always written: per container, error lines grouped into kinds (a "signature": the line with times,
numbers, ids, addresses, URLs and secrets taken out), counts, and which kinds are NEW (not seen in the 14 days before).
Known noise (error_digest_noise.json, plus noise.json in the digest dir) is folded into "routine" counts or left out.
Alert rules (error_digest_alerts.json, plus alerts.json in the digest dir) route kinds "for you" (the daily message)
or "for Claude" (logged for the operator's Claude sessions), or hold them back; see "alert routing" below. The daily
message (see "the daily mail" below: what needs you first, then what is still open and what changed, then one
count line) is <day>.notify.txt; when $ERROR_DIGEST_NOTIFY_URL and its token are set, `run` (yesterday only, once per
day, never backfill) also POSTs it there; `tick` sends it again when a stop or an outage cut that off. Unset: shadow, the file only. The local model only adds one
"what it probably means" line per new kind: `run` enqueues one queue job (error-digest-runner.py, Darkbloom lane) that
fills them in later; when that job fails the digest stays as plain counts.
A "Plex and Glacier" section is added from plex_glacier_watch.py's samples for that day, when there are any, and a
"Playback" section from plex_playback.py (real stalls per Plex client, skips and starts left out, with evidence and a
one-line pointer per buffering spell); spells also go into the daily message.

Loki: $LOKI_URL (or $LOGQ_URL, or queue config logs.loki_url) and a bearer token from $LOKI_TOKEN, the file
$LOKI_TOKEN_FILE / $LOGQ_TOKEN_FILE, or the macOS Keychain item service loki-token account loki. The token is never
printed. Loki already redacts tokens, passwords, API keys and Authorization headers before storing; signatures redact
again (key=value secrets, emails, URLs with their query strings, IPs).
"""
import contextlib
import datetime as dt
import functools
import hashlib
import html
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)

LOOKBACK_DAYS = 14          # a kind is NEW when none of the 14 days before had it
PAGE = 5000                 # Loki's default max entries per query
LINE_CAP = 60000            # per container per day; past it the counts are a floor ("capped")
SIG_LEN = 200
MODEL_DEFAULT = "qwen3:14b"      # legacy tag: the queue maps it to the Darkbloom default model
MODEL_SIGS_PER_CONTAINER = 8

# LogQL line filter (RE2): the words that make a line "error-ish". Python re below classifies them.
# The second half catches an exception's own line, "ConnectionResetError: [Errno 104] Connection reset by peer", which
# carries no error word on its own (the class name ends in Error/Exception).
LOGQL_ERR = (r"(?i)\b(error|errors|exception|traceback|fatal|critical|panic|failed|failure|warn|warning)\b"
             r"|(?-i:[a-z](?:Error|Exception)\b)")
ERR_WORDS = re.compile(r"\b(error|errors|exception|traceback|fatal|critical|panic|failed|failure)\b", re.I)
ERR_CLASS = re.compile(r"[a-z](?:Error|Exception)\b")
WARN_WORDS = re.compile(r"\b(warn|warning)\b", re.I)
# phrases that carry an error word but report that nothing went wrong
BENIGN = re.compile(
    r"\b(?:0|no|zero|without)\s+(?:errors?|failures?|exceptions?)\b"
    r"|\b(?:errors?|failures?|failed|exceptions?|warnings?)(?:_count|_total|_rate)?[\"']?\s*[=:]\s*[\"']?"
    r"(?:0(?:\.0+)?|none|null|false|\[\]|\{\})(?![\w.])"
    r"|\berror_?(?:log|page|handler|reporting|level)\b"
    r"|\bon_?error\b|\bignore_?errors?\b|\bfail_?(?:fast|over|safe)\b|\bnon-?critical\b"
    r"|\bhad_?errors?[\"']?\s*[=:]\s*[\"']?false\b"            # node's "Socket closed, hadError=false"
    r"|\bcritical-exit\b|\bwatching for fatal\b",              # a supervisord listener's name and its start line
    re.I)
_JOB_LABEL = re.compile(r"\berror-digest-\d+\b")    # the queue's job label (an INFO launch line): no error word


# ---------------------------------------------------------------------------------------------------- normalizing
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_SECRET = (r"authorization|bearer|token|access_token|refresh_token|api[_-]?key|apikey|secret|password|passwd|pwd|cookie"
           r"|session(?:id)?|sig(?:nature)?|auth")
_SUBS = [
    (re.compile(r'(?i)("[\w.-]*(?:%s)"\s*:\s*)(?:"(?:[^"\\]|\\.)*"?|\{[^{}]*(?:\}|$)|\[[^\[\]]*(?:\]|$))' % _SECRET),
     r'\1"<redacted>"'),                                     # {"token": "two words"}, {"token": {"value": "x"}}
    (re.compile(r"(?i)\b(%s)\b(\\?[\"']?\s*[:=]\s*\\?[\"']?(?:(?:bearer|basic)\s+)?|\s+)[^\s\"',;&]+" % _SECRET),
     r"\1\2<redacted>"),                                   # also Python's {'token': 'x'} and password='x'
    (re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b"), "<email>"),
    (re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s\"'<>)]+(?:<redacted>[^\s\"'<>)]*)*"), lambda m: _url_shape(m.group(0))),
    # a secret under a longer name: DB_PASSWORD=x, AWS_SECRET_ACCESS_KEY=x, "secretKey": "x" (_SECRET wants the bare word)
    (re.compile(r"(?i)((?<=[a-z0-9_])(?:passw(?:or)?d|passphrase|pwd|secret|token|api[_-]?key)|(?:access|private|secret|encryption"
                r"|signing)[_-]?key)(\\?[\"']?\s*[:=]\s*\\?[\"']?(?:(?:bearer|basic)\s+)?)[^\s\"',;&]+"), r"\1\2<redacted>"),
    (re.compile(r"\b(\w+_id|\w+_ID|[a-z]+Id|id|ID|Id|trace(?=[\"=]))(\"?\s*[=:]\s*\"?)[A-Za-z0-9._:-]{3,}"), r"\1\2<id>"),
    (re.compile(r"\b([A-Za-z]*[a-z]ID:\s*)[\w+/=.:-]{3,}"), r"\1<id>"),      # S3's "RequestID: X, HostID: Y" (rclone)
    (re.compile(r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"), "<uuid>"),
    (re.compile(r"\b\d{4}-\d\d-\d\d(?:[T ]\d\d:\d\d(?::\d\d)?(?:[.,]\d+)?(?:Z|[+-]\d\d:?\d\d)?)?"), "<time>"),
    (re.compile(r"\b\d\d:\d\d:\d\d(?:[.,]\d+)?\b"), "<time>"),
    (re.compile(r"(?i)\b(?:mon|tue|wed|thu|fri|sat|sun)?,?\s*\d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)"
                r"[a-z]*\s+\d{4}\b"), "<date>"),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b"), "<ip>"),
    (re.compile(r"(?i)\b(?:[0-9a-f]{1,4}:){4,7}[0-9a-f]{1,4}\b"), "<ip>"),
    (re.compile(r"(?i)\b(?:[0-9a-f]{2}:){5}[0-9a-f]{2}\b"), "<mac>"),
    (re.compile(r"(?i)\b(?=[0-9a-f]*\d)[0-9a-f]{12,}\b"), "<hex>"),
    (re.compile(r"(?i)\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,11}\b"), "<hex>"),   # short hashes ('8a3f1b2c')
    (re.compile(r"(?i)\b0x[0-9a-f]+\b"), "<hex>"),
    (re.compile(r"(?=[A-Za-z0-9+/_-]*\d)(?=[A-Za-z0-9+/_-]*[a-z])[A-Za-z0-9+/_-]{32,}={0,2}"), "<blob>"),
    (re.compile(r"\d+(?:\.\d+)*"), "N"),
]
_ALONE = 7      # _SUBS[_ALONE:] fold a value that stands alone (a date, an address, a hash, a number); the rules before
#                 them need the words around it (a secret's key, a URL, an id's key)
_QUOTED = re.compile(r"(?<!\w)'(?:[^'\n]|'(?=\w)){1,160}'(?!\w)")     # 'a name', 'A Title (N)', 'Grey's'
_URL_PATH = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://(?:<\w+>|[^/\s?\"'<>)])+)[^\s\"'<>)]+")   # an <ip> host too


def _url_shape(u):
    """A URL keeps its scheme and host shape, never its path ids or query string (tokens hide there)."""
    try:
        p = urllib.parse.urlsplit(u)
        host = p.hostname or ""
        if re.fullmatch(r"[\d.]+|[0-9a-f:]+", host or "x", re.I):
            host = "<ip>"
        path = "/".join("N" if re.search(r"\d", seg) else seg for seg in (p.path or "").split("/")[:3])
        return "%s://%s%s%s" % (p.scheme, host, path, "?…" if p.query else "")
    except ValueError:
        return "<url>"


def clean(line):
    """The raw line without ANSI colour codes or control characters (still the real text: only used locally)."""
    s = _ANSI.sub("", line or "")
    return "".join(ch if ch >= " " or ch == "\t" else " " for ch in s).strip()


_COUNT_KEY = re.compile(r"(?i)(?:errors?|failures?|failed)(?:_count|_total)?")


def _err_counts(d, path=(), depth=0):
    """Nonzero error counts nested in a JSON line ({"llm": {"errors": 1}} -> ["llm errors 1"]): the only part of a
    line like '{"event": "result_posted", ...}' that says why it is an error (11-15: the model invented a reason)."""
    out = []
    for k, v in d.items():
        if isinstance(v, dict) and depth < 3:
            out += _err_counts(v, path + (str(k),), depth + 1)
        elif isinstance(v, (int, float)) and not isinstance(v, bool) and v and _COUNT_KEY.fullmatch(str(k)):
            out.append(" ".join(path[-1:] + (str(k), str(v))))
    return out[:3]


def _json_line(s):
    """A JSON log line as 'level logger: msg (error)', the fields a person reads; None when it isn't one."""
    if not s.startswith("{"):
        return None
    try:
        d = json.loads(s)
    except (ValueError, RecursionError):
        return None
    if not isinstance(d, dict):
        return None
    pick = lambda *ks: next((str(d[k]) for k in ks if isinstance(d.get(k), (str, int, float)) and str(d[k])), "")
    msg = pick("msg", "message", "event", "error_message")
    if not msg:
        return None
    err = pick("error", "err", "exception", "reason") or ", ".join(_err_counts(d))
    lv, lg = pick("level", "lvl", "severity"), pick("logger", "name", "module", "component")
    return " ".join(x for x in (lv, (lg + ":") if lg else "", msg, ("(%s)" % err) if err else "") if x)


# Never-hide lines (critical_class). The class is read once, when the line is read (_read), first from the text
# 44cfa5d stored for it and with that version's patterns in their order, so no line can lose the class it had there;
# it is kept beside the kind's text as "cls". Such a line's kind also carries a hash of each place it names, so the
# same failure on another disk, mount or share is another kind while no place text is kept, mailed or printed. A
# place is only what this closed grammar reads, never "a folder of a path":
#   [/]mnt/<pool or disk>[/<share>], [/]mnt/{disks,remotes,addons}/<name>[/<folder>]
#   /dev/<name>, /dev/{disk/by-*,mapper}/<name>, /sys/block/<name>, //server/share (smb: cifs: nfs: rsync: too),
#   any other URL's host (two buckets are two places)
#   diskN, nvmeXnY (the one number a place keeps: disk1 is not disk2; every other number folds, a dated share is one)
#   a container's top folder of plain words: /config, /backup-local, /Photos, /TimeMachine
#   a mount inside one, by name (from our compose files, 12-23): /data/Downloads, /data/files, /media/tv, movies, music
#   shortcut: a top folder with a digit (/ssd1) reads as an id, so two of them are one kind; our repos' compose
#   files mount none (12-23), list the names here if one does
# A share or folder counts when a "/" follows or it has no extension (not a file); a name with spaces counts whole
# only up to its "/" or closing quote. A file:// URL is read as its path.
_WAS = [(re.compile(r"(?i)\b(%s)\b(\"?\s*[:=]\s*\"?|\s+)[^\s\"',;&]+" % _SECRET), r"\1\2<redacted>"), _SUBS[2], _SUBS[3],
        (re.compile(r"\b(\w+_id|\w+_ID|[a-z]+Id|id|ID|Id)(\"?\s*[=:]\s*\"?)[A-Za-z0-9._:-]{3,}"), r"\1\2<id>")]
_NM = r"(?:[^\s/\"'\\<>|,;:()?#]|<\w+>)+"
_DEV = r"(?<![\w.-])(disk\d{1,2}|nvme\d{1,2}(?:n\d{1,2}(?:p\d{1,2})?)?)(?![\w-]|\.\w)"     # not vdisk1, disk1.img
_WORD = r"(?:(?:[A-Z][a-z]{2,}){2,}|[A-Z]?[a-z]+|[A-Z]+)"
_PLACE = re.compile(
    r"(?<![\w.-])/?((?:mnt/(?:(?:disks|remotes|addons)/)?{n}(?:/(?:{n}(?=/)|[\w-]+(?![\w-]|\.\w)))?"
    r"|dev/(?:(?:disk/by-[a-z]+|mapper)/)?{n}|sys/block/{n})(?:(?: {n}){{1,3}}(?=/|\\?[\"']))?(?<!\.))"
    r"|((?:\b(?:smb|cifs|nfs|rsync):|(?<![\w:/.-]))//{n}/{n}|\b[a-z][a-z0-9+.-]*://{n})|{d}"
    r"|(?<![\w/.~<>-])(/(?:media/(?:tv|movies|music)|data/(?:files|Downloads)|{w}(?:[-_]{w})*))(?![\w-]|\.\w)".format(n=_NM, d=_DEV, w=_WORD))
_PLACE_NUM = re.compile(_DEV + r"|\d+(?:\.\d+)*")
_FILE_URL = re.compile(r"(?i)\bfile://[^/\s\"']*/")


def _subs(s, rules):
    for rx, rep in rules:
        s = rx.sub(rep, s)
    return s


def _fold(s):
    """A line whose secrets, URLs and ids are out, with every value that stands alone folded too."""
    s = re.sub(r"\s+", " ", _subs(s, _SUBS[_ALONE:]))
    s = re.sub(r"\bN(?:[\s,:/.\-]+N\b)+", "N", s)            # runs of numbers -> one N
    s = re.sub(r"<time>(?:[\s,]*<time>)+", "<time>", s)
    return re.sub(r"^(?:(?:time|ts|t)=)?<time>\s*", "", s.strip()).strip()          # a leading timestamp says nothing


@functools.lru_cache(maxsize=64)
def _read(line):
    """(the redacted line, uncut; its never-hide class or None; a hash of each place it names). The class is what
    44cfa5d's stored text says (_WAS, 200 chars), else what the whole line says, redacted or not: a reason past char
    200, or one the redaction took for a secret's value ("session: ENOSPC")."""
    raw = clean(line)
    raw = _json_line(raw) or raw
    safe, was = _subs(raw, _SUBS[:_ALONE]), _subs(raw, _WAS)
    s = _fold(safe)
    c = critical_class((s if was == safe else _fold(was))[:SIG_LEN]) or critical_class(s) or critical_class(raw)
    if not c:
        return s, None, ()
    found = dict.fromkeys(m[m.lastindex] for m in _PLACE.finditer(_subs(_FILE_URL.sub(" /", raw[:FOLD_LEN]), _SUBS[:_ALONE])))
    return s, c, tuple(hashlib.sha1(_PLACE_NUM.sub(lambda m: m[1] or "N", _subs(p, _SUBS[_ALONE:-1])).encode()).hexdigest()[:8]
                       for p in found)


def shape(line):
    """The redacted line: times, numbers, ids, addresses, URLs, emails and secrets taken out; at most 200 chars."""
    return _read(line)[0][:SIG_LEN]


def line_class(line):
    """The never-hide class of a raw line, or None (_read)."""
    return _read(line)[1]


# Folds that run on the uncut shape (a name that crosses char 200 would lose its closing quote after the cut), at most
# its first FOLD_LEN chars: on a long token without spaces (name chars joined by dots: ab[c].d+e.f-g...) _URL_PATH,
# _RELEASE and _FILE backtrack quadratically (105 KB: minutes)
FOLD_LEN = 2000
_KV_NAME = re.compile(r'\b((?:\w+_)?(?:file|filename|file_name|path))=("(?:[^"\\\n]|\\.)*"|\S+)', re.I)   # file=<name>
_ESCQ = re.compile(r'\\"(?:[^"\\\n]|\\[^"])*\\"')                      # error="... \"a name.rar\" ..."
# a "quoted" string after a space; never key="msg" or a "reason" after ': '. Either folds only as a file name (_qname)
_DQ_WORDS = re.compile(r'(?:(?<=\s)(?<!: )|^)"[^"\n]{1,160}"(?=[\s:,.;)\]]|$)')
_JSON_START = re.compile(r'(?<!\S)[\[{][\[{\s]*"')                          # message {"reason": "x", "title": "y"}
_JSON_STR = re.compile(r'"((?:[^"\\]|\\.)*)"?(\s*:)?')                    # a string (maybe cut short); a key if ':'
# keys whose string values are names or ids (title, seriesTitle, file_name, path, release, id): only those fold
_JSON_NAME = re.compile(r"(?:^|[_-])(?i:title|item|file|file_?name|path|release|subject|series|movie|show|episode|album"
                        r"|artist|nzb|torrent|folder|dir|id|uuid|guid)s?$|(?<=[a-z0-9])(?:Title|Item|File|FileName|Path"
                        r"|Release|Subject|Series|Movie|Show|Episode|Album|Artist|Nzb|Torrent|Folder|Dir|Id|ID|Uuid|Guid)s?$")
_PUSH = re.compile(r"(failed to push release: ).+?(: could not push release)")   # autobrr: a release name with spaces
# a '(' right after a word is a call, not part of a name: fopen(app.log) folds to fopen(<file>), never <file>)
_REL_PART = r"(?:[\w')\[\]+&!-]|(?<!\w)\()+"
_REL_MARK = r"(?:[sS]N(?:[eE]N)+[pi]?|[sS]N|N[pi]|N[bB]it|[xXhH]N|DDPN|EACN|AACN|DDN)(?![\w'])"   # SNEN, Np, Nbit, x264
# Show.Name.SNEN.Np.GRP; a bare N (a year) only after two parts and before a word: Show.Name.N.WEB, never libssl.so.N
_RELEASE = re.compile(r"\b{p}(?:\.{p})*\.{m}(?:\.{p})*|\b{p}(?:\.{p})+\.N(?=\.[A-Za-z])(?:\.{p})*".format(p=_REL_PART, m=_REL_MARK))
_FILE = re.compile(r"(?i)(?<![\w/<])(?:[\w.+)\[\]'&-]|(?<!\w)\()+\.(?:nzb|mkv|mpN|mNv|avi|mNts|srt|ass|nfo|parN|rar|Nz|zip|log"
                   r"|flac|mNa)\b")  # shape: mp4 is mpN
# A path in a kind: only the path folds; what follows stays (': reason', ' (reason)', '): reason in <path> on line N').
# mail_sample keeps _PATH (to the end of the line) for privacy.
_P0 = (r"(?:(?<![\w/~<>])(?:\.\.?/|~?/(?![/…\s]))|\b[A-Za-z]:\\|\\\\[\w.$-]+\\|(?<![\w:/~])//[\w.$-]+/|(?i:\bfile:/+)"
       r"|(?<![\w/~.:<>-])[A-Za-z][\w.-]+/(?=[^\s/]+/))")
_PATH_WORD = re.compile("(?:" + _P0 + r'|<blob>(?=[./(\[]))[^\s"]*')              # a long path with a digit: <blob>.vN/x.bin
_CLOSER = {")": "(", "]": "[", "}": "{", ">": "<"}
# A media path with spaces that ends the line or stands before a ": reason" (/data/tv/Show Name (N)/Season N/x.mkv).
# A word after a space must start upper case, a digit or a bracket, or be a short word ('of', 'the'): a message ('b
# failed while reading') never becomes part of the path.
_MEDIA = r"(?:mkv|mpN|mNv|avi|mNts|ts|wmv|webm|mov|iso|srt|ass|ssa|sub|idx|nfo|nzb|rar|parN|zip|Nz|flac|mNa|ogg|opus|wav)"
_W = r'[^\s/:"<>|]'
_SEG = r"%s+(?: (?:[A-Z0-9(\[{&'+-]|[a-z]{1,3}(?=[\s/.]|$))%s*)*" % (_W, _W)
_PATH_END = re.compile(r"(?:(?<![\w/~<>])(?:\.\.?/|~?/(?![/…\s]))|(?i:\bfile:/+))(?:%s/)*(?:%s/|%s\.%s)(?=[.,;]?$|: )"
                       % (_SEG, _SEG, _SEG, _MEDIA))
_PATH_END_HINT = re.compile(r"(?:/|\.%s)(?:[.,;]?$|: )" % _MEDIA)
_SPACED_FILE = re.compile(r"(?<=/)%s\.%s\b" % (_SEG, _MEDIA))         # Show Name/Season N/<file>, anywhere in the line
# a quoted file name, maybe in a folder: "Show Name (N).partN.rar"; a word after a space looks like a title word (_SEG),
# so a reason that ends in a file name ("Cannot find module x.ts") stays
_QFILE = re.compile(r'\\?"(?:/?(?:%s/)+)?%s\.(?i:%s)\\?"' % (_SEG, _SEG, _MEDIA))


def _qname(m):
    """A quoted file name folds; any other quoted text (a reason, a job, a user, a table) stays in the kind."""
    q = m.group(0)
    return (q[:2] + "<q>" + q[-2:] if q[0] == "\\" else '"<q>"') if _QFILE.fullmatch(q) else q


def _path_word(m):
    """A path without spaces as <path>; the punctuation or outer bracket after it stays: fopen(/x): -> fopen(<path>):"""
    p = m.group(0)
    k = len(p)
    while k > 1 and (p[k - 1] in ".,;:'!?" or p[k - 1] in _CLOSER and p.count(p[k - 1], 0, k) > p.count(_CLOSER[p[k - 1]], 0, k)):
        k -= 1
    return "<path>" + p[k:]


def _fold_paths(s):
    if _PATH_END_HINT.search(s):
        s = _PATH_END.sub("<path>", s)
    return _PATH_WORD.sub(_path_word, _SPACED_FILE.sub("<file>", s))


def _json_fold(s, i):
    """The JSON value at s[i] without spaces, each string value of a name or id key folded to <v> (every other value,
    a reason or a result, stays), and the index just past it (the end of the line if it never closes)."""
    out, depth, key = [], 0, ""
    while i < len(s):
        ch = s[i]
        if ch == '"':
            m = _JSON_STR.match(s, i)
            if m.group(2) is not None:
                key = m.group(1)
                out.append('"%s":' % key)
            else:
                # {"title": "no space left on device"}: a value that is itself the never-hide reason is no name
                out.append("<v>" if _JSON_NAME.search(key) and not critical_class(m.group(1)) else '"%s"' % m.group(1))
            i = m.end()
            continue
        i += 1
        if not ch.isspace():
            out.append(ch)
        if ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
            if depth <= 0:
                break
    return "".join(out), i


def _fold_json(s):
    """Each JSON tail (Python's json.dumps or compact): names and ids folded, other values and the text after it kept."""
    m = _JSON_START.search(s)
    while m:
        j, end = _json_fold(s, m.start())
        s = s[:m.start()] + j + s[end:]
        m = _JSON_START.search(s, m.start() + len(j))
    return s


def _fold_names(s):
    s = _PUSH.sub(r"\1<name>\2", s)
    s = _fold_json(s)                    # first: its output has no quote after a space, so the folds below skip it
    s = _KV_NAME.sub(r"\1=<v>", s)
    s = _ESCQ.sub(_qname, s)
    s = _DQ_WORDS.sub(_qname, s)
    s = _fold_paths(s)
    s = _RELEASE.sub("<name>", s)
    return _FILE.sub("<file>", s)


def signature(line):
    """The kind of an error line: its uncut shape with single-quoted names folded ('libfoo.so', 'A Show SN' -> '<q>'),
    URLs cut to their host, and names folded (file=/path= values, paths but never what follows them, double-quoted
    and escaped file names, release and media file names, JSON values of name and id keys), then cut to 200. Two
    lines that differ only in a number, id, address, title or path are one kind (the digest still shows the first
    line's own shape); a different reason or error text stays a different kind. A never-hide line's kind ends in its
    class and a hash of each of its places (_PLACE)."""
    s, c, places = _read(line)
    key = _fold_names(_URL_PATH.sub(r"\1/…", _QUOTED.sub("'<q>'", s[:FOLD_LEN])))[:SIG_LEN]
    return key + " [%s]" % " ".join((c,) + places) if c else key


_DQUOTED = re.compile(r'"(?:[^"\\\n]|\\.){1,160}"')                                   # "a \"name\"" as one
_DQUOTED_PLAIN = re.compile(r'"[^"\n]{1,160}"')                                       # "C:\dir\" "a name": two
# to the end of the line (a folder name can hold spaces): /abs (also after ':', '=', '(' or '.'), ./rel, ../rel, ~/x,
# C:\x, \\server\share, //server/share, file:///x, and a relative path of 2+ segments (media/Folder/x); never the // of
# a URL or a URL's path already cut to /…
_PATH = re.compile(r"(?:(?<![\w/~])(?:\.\.?/|~?/(?![/…]))|\b[A-Za-z]:\\|\\\\[\w.$-]+\\|(?<![\w:/~])//[\w.$-]+/"
                   r"|(?i:\bfile:/+)|(?<![\w/~.:<>-])[A-Za-z][\w.-]+/[^\s/]+/)\S.*$")
_DOTTED = re.compile(r"\b\w[\w'()\[\]+-]*(?:\.[\w'()\[\]+-]+){3,}")          # Some.Show.SNEN.Np.WEB-GRP


def mail_sample(sample):
    """A sample line as the daily message may carry it (the message goes through the mail Worker): signature()'s
    folding (single-quoted names, URL paths, here also after an <ip> host), plus double-quoted names (escaped quotes
    inside), file paths (from the path to the end of the line) and dotted release names taken out. A backstop for the
    shapes it can see, not a filter: an unquoted name in plain words still gets through, which is why an owner rule
    whose lines name a download or file sets "names" (no example line is mailed). The digest on Unraid keeps the full
    shape()."""
    s = _URL_PATH.sub(r"\1/…", _QUOTED.sub("'<q>'", sample or ""))
    s = _fold_dquoted(s)
    s = _PATH.sub("<path>", s)
    s = _KV_NAME.sub(lambda m: m[0] if m[2] == "<path>" else m[1] + "=<v>", s)      # a stored text keeps file=x.db
    return _DOTTED.sub("<name>", s)


def _fold_dquoted(s):
    """Double-quoted strings out, reading a backslash before a quote both ways: as an escape ("a \"name\"") and as
    a plain character ("C:\\dir\\" then "a name"). What either reading sees as quoted is folded (spans merged)."""
    spans = sorted(m.span() for rx in (_DQUOTED, _DQUOTED_PLAIN) for m in rx.finditer(s))
    out, last, cur = [], 0, None
    for a, b in spans:
        if cur and a <= cur[1]:
            cur[1] = max(cur[1], b)
            continue
        if cur:
            out += [s[last:cur[0]], '"<q>"']
            last = cur[1]
        cur = [a, b]
    if cur:
        out += [s[last:cur[0]], '"<q>"']
        last = cur[1]
    return "".join(out) + s[last:]


def sig_id(container, sig):
    return hashlib.sha1((container + "\0" + sig).encode()).hexdigest()[:10]


_LV = r"(trace|trc|debug|dbg|info|inf|notice|warn|warning|wrn|err|error|eror|fatal|crit|critical|panic|alert|emerg)"
_TAG_BRACKET = re.compile(r"[\[<(]" + _LV + r"[\]>)]", re.I)
_TAG_KV = re.compile(r"\b(?:level|lvl|severity|loglevel)[\"']?\s*[:=]\s*[\"']?" + _LV + r"\b", re.I)
_TAG_LEAD = re.compile(r"^[\d\-/:.,TZ+ ]*(?:\[[\w.\-]+\]\s*)*(?:[A-Za-z_][\w.\-]*:?\s+)?(TRACE|TRC|DEBUG|DBG|INFO|INF|NOTICE|WARN|"
                       r"WARNING|WRN|ERROR|ERR|FATAL|CRIT|CRITICAL|PANIC)\b")       # INF/WRN/ERR: zerolog (cloudflared)
# ("[queue] WARNING: ..." and "[entrypoint] WARNING: ...": a bracketed component name may come before the level)
_TAG_DASH = re.compile(r"\s[-|]\s(DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL|FATAL)\s[-|:]")
_LV_MAP = {"trace": None, "trc": None, "debug": None, "dbg": None, "info": None, "inf": None, "notice": None,
           "warn": "warn", "warning": "warn", "wrn": "warn"}


def level_tag(s):
    """The level the line's own logger gave it ('error' | 'warn' | None for info/debug), or 'untagged'."""
    head = s[:100]
    for rx, text in ((_TAG_KV, s), (_TAG_BRACKET, head), (_TAG_LEAD, head), (_TAG_DASH, head)):
        m = rx.search(text)
        if m:
            return _LV_MAP.get(m.group(1).lower(), "error")
    return "untagged"


def level(line):
    """'error' | 'warn' | None. The logger's own level tag wins ([Warn] ... Error -> warn; INFO ... failed -> None);
    an untagged line is an error/warning by its words, except a 'nothing went wrong' phrase like '0 errors'."""
    s = clean(line)
    t = level_tag(s)
    if t != "untagged":
        return t
    s = BENIGN.sub(" ", s)
    if _JOB_LABEL.search(s) and not line_class(line):      # beside a never-hide reason the label counts, as it always did
        s = _JOB_LABEL.sub(" ", s)
    if ERR_WORDS.search(s) or ERR_CLASS.search(s):
        return "error"
    if WARN_WORDS.search(s):
        return "warn"
    return None


# ---------------------------------------------------------------------------------------------------- fragments
# Lines that belong to a longer error but say nothing on their own: traceback headers, stack frames, a source line
# echoed in a Python traceback, HTML error-page markup. They are counted as "fragments", never made into kinds: the
# line that carries the message ("ConnectionResetError: ... reset by peer", "System.Net.WebException: ...") is the kind.
_GLUE = re.compile(r"-{8,}")       # Python's socketserver prints 40 dashes around a traceback; threads glue them on
_SOCKSERVER = re.compile(r"^(?:Exception (?:occurred|happened) during processing of request from\s*"
                         r"|\('[^'()]*', \d+(?:, \d+){0,2}\)\s*)+")      # repeated headers, or a bare ('addr', port)
_HTML = ("html|head|body|title|meta|link|script|style|div|span|p|a|br|hr|h[1-6]|ul|ol|li|table|tbody|thead|tr|td|th|"
         "section|header|footer|nav|main|article|img|button|form|input|noscript|center|b|i|u|strong|em|small|pre|code|"
         "svg|path|iframe|label|sup|sub|font")
_FRAGMENT = re.compile(
    r"^(?:C\+\+ )?Traceback \(most recent call last\):?$"
    r"|^File \"[^\"]+\", line \d+(?:, in \S+)?$"
    r"|^at (?:async |new )?\S*[./]\S*?(?:\s*\(.*\))?(?:\s+in\s+\S.*)?$"                  # .NET / Java / JS stack frame
    r"|^-+ ?End of (?:inner exception )?stack trace(?: from previous location)?(?: where exception was thrown)? ?-+$"
    r"|^\.\.\. \d+ (?:more|common frames omitted)$"
    r"|^Error Message Summary:?$"
    r"|^<(?:!doctype|!--|/?(?:" + _HTML + r")\b)",                             # HTML error-page markup
    re.I)
# a Python source line echoed under a traceback frame: a dotted call or an assignment from a call, and nothing after
# it ("self._err(ShimError(500, 'internal error'))", "warnings.warn(msg)"); never "db.connect(): failed (timeout)"
_CODE = re.compile(r"^(?!.*\)\s*:\s)(?:raise |return |await )?"
                   r"(?:[a-z_]\w*(?:\.\w+)+|[\w.\[\]\"']+\s*=\s*[\w.]+)\(.*\)\s*(?:#.*)?$")


# a raised CapWords exception echoed from source, a JS call statement echoed by Node (the error itself is its own
# line). Never a .NET "---> X.Exception: reason" line: that inner exception is often the only root cause.
_FRAGMENT2 = re.compile(r"^raise [A-Z]\w*(?:\.\w+)*\(.*\)$|^[a-z_]\w*\(.*\);$")


def unglue(line):
    """The cleaned line without socketserver's dash rules and its 'request from (addr)' header (the address of
    whoever connected says nothing about the error; what follows the header, if anything, is the line)."""
    s = _GLUE.sub(" ", line)
    s = _SOCKSERVER.sub("", s.strip())
    return re.sub(r"\s+", " ", s).strip()


def is_fragment(line):
    """True for a stack frame, traceback header, echoed source line or page markup (see above), or an empty line."""
    s = line.strip()
    return not s or bool(_FRAGMENT.match(s) or _CODE.match(s) or _FRAGMENT2.match(s) and not line_class(line))


# ---------------------------------------------------------------------------------------------------- noise rules
def load_noise(path):
    """noise.json: [{"container": "<glob>", "match": "<regex on the line>", "action": "routine"|"skip", "why": "..."}].
    routine: counted as routine (never NEW, no model line); skip: left out (alerted elsewhere). Bad rules are dropped.
    "unless_never_hide": true: the rule passes over a line that names a never-hide reason (noise_rule)."""
    import fnmatch
    try:
        rules = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return []
    out = []
    for r in rules if isinstance(rules, list) else []:
        try:
            if r.get("action") in ("routine", "skip") and r.get("match"):
                out.append((r.get("container") or "*", re.compile(r["match"], re.I), r["action"], fnmatch,
                            r.get("unless_never_hide") is True))
        except (re.error, AttributeError, TypeError):
            continue
    return out


def noise_rule(rules, container, line):
    """The first noise rule that matches the line, or None. An unless_never_hide rule passes over a line that names a
    never-hide reason (line_class), so 'Plugin failed to load: Error: ENOSPC: no space left on device' stays a disk
    kind."""
    for r in rules:
        if r[3].fnmatchcase(container, r[0]) and r[1].search(line) and not (
                r[4] and line_class(line)):
            return r
    return None


def noise_action(rules, container, line):
    r = noise_rule(rules, container, line)
    return r[2] if r else None


_CATCH_ALL_PROBE = "x 0 -"     # any text: a rule that matches it ("." ".*" "\w" "^") folds its container's every line


def catch_all(rule):
    return bool(rule) and bool(rule[1].search(_CATCH_ALL_PROBE))


# ---------------------------------------------------------------------------------------------------- alert routing
# Who should hear about a kind of error: "owner" (the operator: in the daily message) or "claude" (the operator's Claude
# sessions read and handle them; never in the message). Rules: error_digest_alerts.json, plus <digest dir>/alerts.json
# checked first. A line goes to the first rule that matches it. Rule fields:
#   route owner|claude, container "<glob>" or [globs], match "<regex on the line>", what "<one line for the message>",
#   min_count N (default 1: fewer lines that day and it is held back), sustain_min M + gap_min G (lines at most G
#   minutes apart are one run; held back unless a run lasts M minutes; a run that began before midnight is measured
#   whole on the day it ends), hold "<why>" (held back whatever the count), names true (its lines name a download or
#   a file: the daily message leaves their example line out, a flagged one's too; the digest on Unraid keeps it),
#   counted_only true (only lines the digest counts as errors or warnings, see level(): for a catch-all rule, so an INFO
#   line that merely mentions "error", such as supervisord naming the error-digest program, does not match), after_noise
#   true (lines the noise rules fold as routine or leave out do not match: for a catch-all rule, so a line already known
#   to be harmless is not counted again under "for Claude"), resolved_by "<regex>" (owner rules: when the daily run
#   finds a line of the rule's container matching it after the item's last error, the item is listed as resolved, not as
#   needing you; a Loki error keeps the item).
# do "<one line>" (owner rules: what the operator should do, shown under the item in the daily message), cmd "<command>"
# (shown under it, when one command is the next step), class security|disk|data|backup|deploy (a held item of the
# class is still named in the mail, under "Since the day before"; see NEVER_HIDE; set it on a rule whose own lines
# name that class, such as an archive's "Corrupt file", or each of them is also flagged on its own).
# Held-back items are listed in the digest and counted in the message (named only for a never-hide class). No rule's
# item, shown or held, of either route, hides a never-hide line but of its rule's own class: another one is still
# flagged on its own. New kinds of error that no rule covers go to Claude, never straight to the operator ("for
# Claude": the operator's Claude sessions read the digest and handle or ask; nothing here restarts or fixes anything).
NEW_FOR_CLAUDE = 15        # new unrouted kinds listed for Claude per day; the rest are counted


def load_alerts(*paths):
    import fnmatch  # noqa: F401 - match_alerts uses it; imported here so a bad rules file fails the same way
    out, seen = [], set()
    for path in paths:
        try:
            rules = json.loads(Path(path).read_text())
        except (OSError, ValueError):
            continue
        for r in rules if isinstance(rules, list) else []:
            try:
                if r.get("route") not in ("owner", "claude") or not r.get("match") or not r.get("what"):
                    continue
                globs = r.get("container") or "*"
                globs = [globs] if isinstance(globs, str) else [str(g) for g in globs]
                key = (tuple(globs), r["match"], r["route"])
                if key in seen:
                    continue
                a = {"globs": globs, "rx": re.compile(r["match"], re.I), "route": r["route"], "what": str(r["what"]),
                     "min_count": max(1, int(r.get("min_count", 1))), "sustain_min": float(r.get("sustain_min", 0)),
                     "gap_min": float(r.get("gap_min", 10)), "hold": str(r.get("hold") or ""),
                     "names": r.get("names") is True, "counted_only": r.get("counted_only") is True,
                     "after_noise": r.get("after_noise") is True,
                     "resolved_by": re.compile(r["resolved_by"], re.I) if r.get("resolved_by") else None,
                     "do": str(r.get("do") or "")[:200], "cmd": str(r.get("cmd") or "")[:200],
                     "class": str(r.get("class") or "")}
                seen.add(key)
                out.append(a)
            except (re.error, AttributeError, TypeError, ValueError):
                continue
    return out


def match_alerts(container, rows, arules, noise=()):
    """{rule index: {"ts": [ns], "sample": shape of the first line, "sigs": {sig ids}}} for this container's lines.
    `noise` (the loaded noise rules) is only used by rules with after_noise."""
    import fnmatch
    mine = [(i, a) for i, a in enumerate(arules) if any(fnmatch.fnmatchcase(container, g) for g in a["globs"])]
    hits = {}
    if not mine:
        return hits
    for ns, raw in rows:
        line = unglue(clean(raw))
        lv = level(line) if any(a["counted_only"] for _, a in mine) else None
        folded = None
        for i, a in mine:
            if a["counted_only"] and lv is None:
                continue
            if a["after_noise"]:
                if folded is None:
                    folded = bool(noise) and noise_action(noise, container, line) in ("routine", "skip")
                if folded:
                    continue
            if a["rx"].search(line):
                h = hits.get(i)
                if h is None:
                    h = hits[i] = {"ts": [], "sample": shape(line), "sigs": set()}
                h["ts"].append(ns)
                if len(h["sigs"]) < 200:
                    h["sigs"].add(sig_id(container, signature(line)))
                break
    return hits


def runs(ts, gap_ns):
    """[(first_ns, last_ns, lines)] of sorted times, a new run after a gap longer than gap_ns."""
    out = []
    for t in ts:
        if out and t - out[-1][1] <= gap_ns:
            out[-1] = (out[-1][0], t, out[-1][2] + 1)
        else:
            out.append((t, t, 1))
    return out


def _repeats_last(items, key):
    """The first item of every key, then every second one...: one failure that still makes many kinds (a name no fold
    knows) pushes no other out of a list that is cut."""
    n, out = {}, []
    for x in items:
        n[key(x)] = n.get(key(x), 0) + 1
        out.append((n[key(x)], x))
    return [x for _, x in sorted(out, key=lambda p: p[0])]


def decide_alerts(acc, arules, containers, before=None):
    """acc {rule index: [(container, hits)]} -> rec["alerts"]: owner, claude, held items and new kinds for Claude.
    before {rule index: [ns]}: the rule's lines just before midnight, so a run that began the day before is measured
    whole (only runs that reach into this day count)."""
    out = {"owner": [], "claude": [], "held": [], "new_for_claude": [], "new_for_claude_more": 0}
    covered, owned, named = set(), set(), set()
    cls = {s["id"]: kind_class(s) for c in containers.values() for s in c["sigs"]}
    for i in sorted(acc):
        a, per = arules[i], acc[i]
        ts = sorted(t for _, h in per for t in h["ts"])
        for _, h in per:
            covered |= h["sigs"]
        item = {"what": a["what"], "route": a["route"], "containers": sorted(c for c, _ in per), "count": len(ts),
                "first_ns": ts[0], "last_ns": ts[-1], "sample": _short(per[0][1]["sample"], 200)}
        if a.get("names"):
            item["names"] = True
            named |= {s for _, h in per for s in h["sigs"]}
        for k in ("do", "cmd", "class"):
            if a.get(k):
                item[k] = a[k]
        held = []
        if len(ts) < a["min_count"]:
            held.append("%d× today, %d needed" % (len(ts), a["min_count"]))
        if a["sustain_min"]:
            pre = sorted(t for t in (before or {}).get(i, []) if t < ts[0])
            rr = [r for r in runs(pre + ts, a["gap_min"] * 60e9) if r[1] >= ts[0]]
            longest = max(r[1] - r[0] for r in rr) / 60e9
            item["longest_min"] = round(longest, 1)
            item["runs"] = [list(r) for r in sorted(rr, key=lambda r: r[0] - r[1])[:3]]
            if longest < a["sustain_min"]:
                held.append("longest run %d min, %d needed" % (longest, a["sustain_min"]))
        if a["hold"]:
            held.append(a["hold"])
        if held:
            item["held"] = "; ".join(held)
            out["held"].append(item)
        else:
            out[a["route"]].append(item)
        if a["route"] == "owner":       # shown or held, it hides no never-hide kind but of its own class (NEVER_HIDE)
            owned |= {s for _, h in per for s in h["sigs"] if cls.get(s) in (None, a.get("class"))}
    new = [(c, s) for c, i in containers.items() for s in i["sigs"]
           if s.get("new") and s["level"] == "error" and s["id"] not in covered]
    new.sort(key=lambda x: -x[1]["count"])
    new = _repeats_last(new, lambda x: (x[0], kind_class(x[1]) or x[1]["id"]))
    out["new_for_claude"] = [{"container": c, "id": s["id"], "count": s["count"], "text": _short(s["text"], 200)}
                             for c, s in new[:NEW_FOR_CLAUDE]]
    out["new_for_claude_more"] = max(0, len(new) - NEW_FOR_CLAUDE)
    out["owner_sigs"] = sorted(owned)[:500]       # kinds an owner rule took (as above): the mail never repeats them
    out["names_sigs"] = sorted(named)             # kinds a "names" rule took: a flag of one mails no log line
    return out


# ---------------------------------------------------------------------------------------------------- Loki
class LokiError(Exception):
    pass


def _keychain_token():
    try:
        r = subprocess.run(["/usr/bin/security", "find-generic-password", "-w", "-a", "loki", "-s", "loki-token"],
                           capture_output=True, text=True, timeout=10)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def loki_settings():
    url = (os.environ.get("LOKI_URL") or os.environ.get("LOGQ_URL") or "").strip()
    if not url:
        try:
            import queue_config
            url = queue_config.get_str("logs.loki_url", "")
        except Exception:
            url = ""
    tok = os.environ.get("LOKI_TOKEN", "").strip()
    if not tok:
        for k in ("LOKI_TOKEN_FILE", "LOGQ_TOKEN_FILE"):
            p = os.environ.get(k)
            if p:
                try:
                    tok = Path(p).read_text().strip()
                except OSError:
                    pass
                if tok:
                    break
    if not tok and sys.platform == "darwin":
        tok = _keychain_token()
    return url.rstrip("/"), tok


class Loki:
    def __init__(self, url, token, timeout=120):
        if not url:
            raise LokiError("no Loki URL: set LOKI_URL (or queue config logs.loki_url)")
        self.url, self.token, self.timeout = url, token, timeout

    def get(self, path, **params):
        req = urllib.request.Request(self.url + path + "?" + urllib.parse.urlencode(params),
                                     headers={"Authorization": "Bearer " + self.token} if self.token else {})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            raise LokiError("Loki answered %s for %s" % (e.code, path)) from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise LokiError("Loki unreachable (%s)" % type(e).__name__) from None

    def error_counts(self, start, end):
        """{container: error-ish line count} for [start, end) (unix seconds)."""
        q = 'sum by (container) (count_over_time({job="docker"} |~ "%s" [%ds]))' % (_esc(LOGQL_ERR), int(end - start))
        d = self.get("/loki/api/v1/query", query=q, time=str(int(end * 1e9) - 1))
        out = {}
        for r in (d.get("data") or {}).get("result") or []:
            c = (r.get("metric") or {}).get("container")
            if c:
                out[c] = int(float(r["value"][1]))
        return out

    def images(self, start, end):
        """{container: image} for docker-named one-off containers with lines in [start, end) (the Loki "image" label);
        {} when Loki has no such label."""
        q = ('sum by (container, image) (count_over_time({job="docker", container=~"[a-z]+_[a-z]+[0-9]*", image!=""} '
             '[%ds]))' % int(end - start))
        d = self.get("/loki/api/v1/query", query=q, time=str(int(end * 1e9) - 1))
        out = {}
        for r in (d.get("data") or {}).get("result") or []:
            m = r.get("metric") or {}
            if m.get("container") and m.get("image"):
                out[m["container"]] = m["image"]
        return out

    def lines(self, container, start, end, cap=None, pattern=None):
        """The container's error-ish lines (or those matching `pattern`) in [start, end), oldest first:
        ([(ns, line)], capped)."""
        cap = cap or LINE_CAP
        q = '{job="docker", container="%s"} |~ "%s"' % (_esc(container), _esc(pattern or LOGQL_ERR))
        got, lo, hi = [], int(start * 1e9), int(end * 1e9)
        while lo < hi and len(got) < cap:
            d = self.get("/loki/api/v1/query_range", query=q, start=str(lo), end=str(hi), limit=str(PAGE),
                         direction="forward")
            page = []
            for st in (d.get("data") or {}).get("result") or []:
                for ts, line in st.get("values") or []:
                    page.append((int(ts), line))
            if not page:
                break
            page.sort(key=lambda x: x[0])
            got.extend(page)
            if len(page) < PAGE:
                break
            lo = page[-1][0] + 1
        return got[:cap], len(got) >= cap


def _esc(s):
    return s.replace("\\", "\\\\").replace('"', '\\"')


# ---------------------------------------------------------------------------------------------------- one day
def digest_dir():
    p = os.environ.get("ERROR_DIGEST_DIR")
    if p:
        return Path(p).expanduser()
    try:
        import queue_config
        return Path(queue_config.dispatch_dir()) / "error-digest"
    except Exception:
        return Path.home() / ".ollama-dispatch" / "error-digest"


def day_bounds(day):
    """[start, end) of a local calendar day (container TZ) as unix seconds."""
    d = dt.date.fromisoformat(day)
    start = dt.datetime(d.year, d.month, d.day).astimezone()
    end = (dt.datetime(d.year, d.month, d.day) + dt.timedelta(days=1)).astimezone()
    return start.timestamp(), end.timestamp()


def history(ddir, day, days=LOOKBACK_DAYS):
    """({container: set(sig ids)}, [days found]) from the digests of the `days` days before `day`."""
    seen, found = {}, []
    d0 = dt.date.fromisoformat(day)
    for k in range(1, days + 1):
        dd = (d0 - dt.timedelta(days=k)).isoformat()
        try:
            rec = json.loads((Path(ddir) / "digests" / (dd + ".json")).read_text())
        except (OSError, ValueError):
            continue
        found.append(dd)
        for c, info in (rec.get("containers") or {}).items():
            ids = seen.setdefault(c, set())
            for s in info.get("sigs") or []:
                ids.add(s.get("id"))
                if s.get("text"):          # re-key under today's folds, or deploy day shows every changed kind as new
                    # shortcut: a text cut at 200 that a fold shortens re-keys to no id of today's (new once more); a
                    # match on the cut text would call a new reason past char 200 old. Upgrade: store the uncut shape
                    ids.add(sig_id(c, signature(s["text"])))
    return seen, sorted(found)


REPEAT_DAYS = 7             # an owner item also seen on any of these days before is "ongoing", not new


def alert_history(ddir, day, days=REPEAT_DAYS):
    """{rule "what": number of the `days` days before `day` whose digest had it for the owner or held back}."""
    out = {}
    d0 = dt.date.fromisoformat(day)
    for k in range(1, days + 1):
        dd = (d0 - dt.timedelta(days=k)).isoformat()
        try:
            al = json.loads((Path(ddir) / "digests" / (dd + ".json")).read_text()).get("alerts") or {}
        except (OSError, ValueError, AttributeError):
            continue
        for w in {i.get("what") for i in (al.get("owner") or []) + (al.get("held") or [])}:
            out[w] = out.get(w, 0) + 1
    return out


def summarize_lines(container, rows, rules):
    """rows [(ns, line)] -> container record: kinds with counts, routine/skipped/benign/fragment counts."""
    sigs, routine, skipped, benign, frags = {}, {}, 0, 0, 0
    for ns, raw in rows:
        line = unglue(clean(raw))
        rule = noise_rule(rules, container, line)
        act = rule[2] if rule else None
        if act == "skip":
            skipped += 1
            continue
        if is_fragment(line):
            frags += 1
            continue
        lv = level(line)
        if lv is None:
            benign += 1
            continue
        s, cls = signature(line), line_class(line)
        if act == "routine" and not (catch_all(rule) and cls):   # see NEVER_HIDE
            routine[s] = routine.get(s, 0) + 1
            continue
        sid = sig_id(container, s)
        r = sigs.get(sid)
        if r is None:
            r = sigs[sid] = {"id": sid, "text": shape(line), "level": lv, "count": 0, "first_ns": ns, "last_ns": ns,
                             "_v": set(), **({"cls": cls} if cls else {})}
        r["count"] += 1
        if len(r["_v"]) < 50:
            r["_v"].add(shape(line))
        r["last_ns"] = max(r["last_ns"], ns)
        if lv == "error":
            r["level"] = "error"
    for r in sigs.values():
        r["variants"] = len(r.pop("_v"))
    return {"lines": len(rows), "routine": sum(routine.values()), "routine_kinds": len(routine), "skipped": skipped,
            "benign": benign, "fragments": frags, "sigs": sorted(sigs.values(), key=lambda r: (-r["count"], r["id"]))}


# Docker's own name generator (adjective_surname) names a container started without --name: a one-off run such as a
# tile build. Their lines go under one heading, so the same one-off job run twice is not two sets of "new" kinds.
ONE_OFF = "(one-off containers)"
_DOCKER_ADJ = set("""admiring adoring affectionate agitated amazing angry awesome beautiful blissful bold boring brave busy
charming clever compassionate competent condescending confident cool cranky crazy dazzling determined distracted dreamy
eager ecstatic elastic elated elegant eloquent epic exciting fervent festive flamboyant focused friendly frosty funny
gallant gifted goofy gracious great happy hardcore heuristic hopeful hungry infallible inspiring intelligent interesting
jolly jovial keen kind laughing loving lucid magical modest musing mystifying naughty nervous nice nifty nostalgic
objective optimistic peaceful pedantic pensive practical priceless quirky quizzical recursing relaxed reverent romantic
sad serene sharp silly sleepy stoic strange stupefied suspicious sweet tender thirsty trusting unruffled upbeat vibrant
vigilant vigorous wizardly wonderful xenodochial youthful zealous zen""".split())


def group_of(container):
    a, _, b = (container or "").partition("_")
    return ONE_OFF if a in _DOCKER_ADJ and re.fullmatch(r"[a-z]+\d*", b or "") else container


def build_day(loki, day, ddir, rules, say=print, arules=()):
    start, end = day_bounds(day)
    counts = loki.error_counts(start, end)
    seen, hist_days = history(ddir, day)
    rec = {"day": day, "window": [_iso(start), _iso(end)], "generated": _iso(time.time()),
           "history_days": hist_days, "baseline": not hist_days, "containers": {}, "model": None}
    groups, acc = {}, {}
    images = {}
    if any(group_of(c) == ONE_OFF for c in counts):
        try:
            images = loki.images(start, end)
        except LokiError:
            images = {}                       # the heading then has no image; the digest does not depend on it
    for c in sorted(counts, key=lambda k: -counts[k]):
        if counts[c] > 0:
            groups.setdefault(group_of(c), []).append(c)
    for c, names in groups.items():
        rows, capped = [], False
        for n in names:
            r, cp = loki.lines(n, start, end)
            rows += r
            capped = capped or cp
        rows.sort(key=lambda x: x[0])
        info = summarize_lines(c, rows, rules)
        for i, h in match_alerts(c, rows, arules, rules).items():
            acc.setdefault(i, []).append((c, h))
        info["capped"] = capped
        info["loki_count"] = sum(counts[n] for n in names)
        if c == ONE_OFF:
            info["names"] = sorted(names)
            info["runs"] = len(names)
            imgs = sorted({images[n] for n in names if n in images})
            if imgs:
                info["images"] = imgs
        prior = seen.get(c, set())
        for s in info["sigs"]:
            s["new"] = bool(hist_days) and s["id"] not in prior
        if info["sigs"] or info["routine"] or info["skipped"] or info["fragments"]:
            rec["containers"][c] = info
        say("[error-digest] %s %s: %d lines, %d kinds, %d new%s" % (day, c, info["lines"], len(info["sigs"]),
            sum(1 for s in info["sigs"] if s["new"]), " (capped)" if capped else ""))
    if arules:
        rec["alerts"] = decide_alerts(acc, list(arules), rec["containers"],
                                      before=_before_midnight(loki, start, acc, list(arules), groups))
        prev = alert_history(ddir, day)
        for it in rec["alerts"]["owner"] + rec["alerts"]["held"]:
            it["seen_days"] = prev.get(it["what"], 0)
        rec["alerts"]["resolved"] = resolved_items(loki, rec["alerts"]["owner"], list(arules))
    return rec


def resolved_items(loki, owner, arules, now=None):
    """[what] of owner items whose rule has resolved_by and whose container logged a matching line after the item's
    last error. Fail open: a Loki error keeps the item."""
    out = []
    for it in owner:
        rx = next((a["resolved_by"] for a in arules if a["route"] == "owner" and a["what"] == it["what"]
                   and a["resolved_by"]), None)
        if not rx:
            continue
        try:
            for c in it["containers"]:
                rows = loki.lines(c, it["last_ns"] / 1e9 + 1e-6, now or time.time(), cap=200, pattern="(?i)" + rx.pattern)[0]
                if any(rx.search(unglue(clean(line))) for _, line in rows):
                    out.append(it["what"])
                    break
        except LokiError:
            continue
    return out


def _before_midnight(loki, start, acc, arules, groups):
    """{rule index: [ns]}: for a sustain rule whose first line today is within its gap of midnight, its lines in the
    sustain_min minutes before midnight (enough to tell whether the run that crossed midnight lasted that long).
    A Loki error here only loses the look back, never the digest."""
    out = {}
    for i, per in acc.items():
        a = arules[i]
        first = min(t for _, h in per for t in h["ts"])
        if not a["sustain_min"] or first - start * 1e9 > a["gap_min"] * 60e9:
            continue
        for c, _ in per:
            rows = []
            try:
                for n in groups.get(c) or [c]:
                    rows += loki.lines(n, start - a["sustain_min"] * 60, start)[0]
            except LokiError:
                continue
            h = match_alerts(c, sorted(rows, key=lambda x: x[0]), arules).get(i)
            if h:
                out.setdefault(i, []).extend(h["ts"])
    return out


def _iso(t):
    return dt.datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds")


def _hm(ns):
    return dt.datetime.fromtimestamp(ns / 1e9).astimezone().strftime("%H:%M")


# ---------------------------------------------------------------------------------------------------- rendering
SHOW_NEW_ERRORS, SHOW_NEW_WARNINGS = 10, 5       # per container in "New today"; the rest are counted, kept in the JSON


def _heading(c, info):
    """The "New today" heading: the container, or for docker-named one-offs a run count (and the image when Loki
    knew it) instead of a list of random names."""
    if c != ONE_OFF or not info.get("names"):
        return c
    n = info.get("runs") or len(info["names"])
    bits = ["%d run%s" % (n, "" if n == 1 else "s")]
    if info.get("images"):
        bits.append("image " + ", ".join(info["images"]))
    return "(one-off containers, %s)" % ", ".join(bits)


_FLUFF = set("""a an the to of with for and or in on at is was be been by it its this that as from into during after
before when while not no unable error errors failed failure fails fail ip address addresses specified unexpectedly
log line lines probably likely again but could cannot can app application service container server request""".split())


def _stem(w):
    for suf in ("ing", "ed", "es", "s"):
        if w.endswith(suf) and len(w) - len(suf) >= 4:
            return w[:-len(suf)]
    return w


def _words(text, drop=()):
    return [_stem(w) for w in re.findall(r"[a-z]+", (text or "").lower()) if len(w) > 2 and w not in drop]


def useful_meaning(meaning, line, container=""):
    """False for a "Probably:" line that only restates the log line: most of its content words already appear in the
    line or the container name. Words match by stem, as substrings (>=4 letters: "refused" in ECONNREFUSED) or by a
    5-letter shared start."""
    mw = _words(meaning, _FLUFF)
    if not mw:
        return False
    src = set(_words(line)) | set(_words(container))

    def seen(w):
        return any(w == x or (len(w) >= 4 and len(x) >= 4 and (w in x or x in w)) or
                   (len(w) >= 5 and len(x) >= 5 and w[:5] == x[:5]) for x in src)
    return sum(1 for w in mw if seen(w)) / len(mw) < OVERLAP_DROP


OVERLAP_DROP = 0.6        # a Probably line is dropped when this share of its content words is already in the log line


def render(rec, top=5):
    day = rec["day"]
    cs = rec.get("containers") or {}
    meaning = ((rec.get("model") or {}).get("lines") or {})
    new = [(c, s) for c, i in cs.items() for s in i["sigs"] if s.get("new")]
    new.sort(key=lambda x: (x[1]["level"] != "error", -x[1]["count"]))
    n_err_lines = sum(s["count"] for i in cs.values() for s in i["sigs"])
    n_kinds = sum(len(i["sigs"]) for i in cs.values())
    wd = dt.date.fromisoformat(day).strftime("%a")
    out = ["# Container errors, %s %s" % (wd, day), ""]
    if rec.get("baseline"):
        head = "First day on record, so nothing is marked new yet. "
    else:
        ne = sum(1 for _, s in new if s["level"] == "error")
        head = "%s new kind%s of error%s. " % (ne or "No", "" if ne == 1 else "s",
                                               (", %d new warning%s" % (len(new) - ne, "" if len(new) - ne == 1 else "s"))
                                               if len(new) - ne else "")
    out.append(head + "%s error and warning lines in %d kinds, from %d container%s." % (
        f"{n_err_lines:,}", n_kinds, len(cs), "" if len(cs) == 1 else "s"))
    m = rec.get("model") or {}
    if m.get("status") == "pending":
        out.append("_The model's notes are still being written._")
    elif m.get("status") == "failed":
        out.append("_No model notes today (the model job failed); plain counts only._")
    out.append("")
    out += render_alerts(rec.get("alerts"))
    out += render_extra(rec.get("extra"))
    if new:
        out += ["## New today", ""]
        by_c = {}
        for c, s in new:
            by_c.setdefault(c, []).append(s)
        for c, ss in sorted(by_c.items(), key=lambda kv: (all(s["level"] != "error" for s in kv[1]),
                                                         -max(s["count"] for s in kv[1]))):
            out += ["### %s" % _heading(c, cs[c]), ""]
            errs = [s for s in ss if s["level"] == "error"]
            warns = [s for s in ss if s["level"] != "error"]
            shown = errs[:SHOW_NEW_ERRORS] + warns[:SHOW_NEW_WARNINGS]
            for s in shown:
                when = _hm(s["first_ns"]) if s["count"] == 1 else "%s to %s" % (_hm(s["first_ns"]), _hm(s["last_ns"]))
                out.append("- %s, %s×, %s: `%s`" % (s["level"], f"{s['count']:,}", when, _short(s["text"])))
                if meaning.get(s["id"]) and useful_meaning(meaning[s["id"]], s["text"], c):
                    out.append("  Probably: " + meaning[s["id"]])
            more_e, more_w = len(errs) - len([s for s in shown if s["level"] == "error"]), len(ss) - len(shown)
            more_w -= more_e
            if more_e or more_w:
                bits = ["%d rarer new %s kind%s" % (n, what, "" if n == 1 else "s")
                        for what, n in (("error", more_e), ("warning", more_w)) if n]
                out.append("- plus %s (all in %s.json)" % (" and ".join(bits), day))
            out.append("")
    if rec.get("plex_glacier"):
        try:
            import plex_glacier_watch
            out += plex_glacier_watch.render_section(rec["plex_glacier"])
        except Exception:  # noqa: BLE001 - the error part of the digest must not depend on the Plex section
            pass
    if rec.get("playback"):
        try:
            import plex_playback
            out += plex_playback.render_section(rec["playback"])
        except Exception:  # noqa: BLE001 - as above
            pass
    out += ["## By container", "", "| Container | Lines | Kinds | New | Most frequent |", "|---|---|---|---|---|"]
    for c, i in sorted(cs.items(), key=lambda kv: -sum(s["count"] for s in kv[1]["sigs"])):
        lines = sum(s["count"] for s in i["sigs"])
        if not i["sigs"]:
            continue
        t = i["sigs"][0]
        out.append("| %s | %s%s | %d | %d | %d× `%s` |" % (
            c, f"{lines:,}", "+" if i.get("capped") else "", len(i["sigs"]), sum(1 for s in i["sigs"] if s.get("new")),
            t["count"], t["text"][:90].replace("|", "/").replace("`", "'")))
    folded = [(c, i) for c, i in cs.items() if i.get("routine") or i.get("skipped") or i.get("fragments")]
    if folded:
        out += ["", "## Known noise (folded)", ""]
        for c, i in folded:
            bits = []
            if i.get("routine"):
                bits.append("%s routine line%s in %d kind%s" % (f"{i['routine']:,}", "" if i["routine"] == 1 else "s",
                                                                 i["routine_kinds"], "" if i["routine_kinds"] == 1 else "s"))
            if i.get("skipped"):
                bits.append("%s left out (alerted elsewhere)" % f"{i['skipped']:,}")
            if i.get("fragments"):
                bits.append("%s stack-trace or page-markup line%s (the error lines they belong to are listed)" % (
                    f"{i['fragments']:,}", "" if i["fragments"] == 1 else "s"))
            out.append("- %s: %s" % (c, ", ".join(bits)))
    return "\n".join(out).rstrip() + "\n"


def _when(item):
    n = item["count"]
    w = "%s×, %s" % (f"{n:,}", _hm(item["first_ns"]) if n == 1 else "%s to %s" % (_hm(item["first_ns"]), _hm(item["last_ns"])))
    if item.get("seen_days"):
        w += "; also on %d of the last %d days" % (item["seen_days"], REPEAT_DAYS)
    return w


def render_alerts(al):
    """The "For you" / "Held back" / "For Claude" sections (empty list when the day has no routing)."""
    if not al:
        return []
    out = ["## For you", ""]
    for it in al["owner"]:
        out.append("- **%s** (%s; %s)" % (it["what"], ", ".join(it["containers"]), _when(it)))
        out.append("  e.g. `%s`" % _short(it["sample"]))
    if not al["owner"]:
        out.append("Nothing needs you today.")
    out.append("")
    if al["held"]:
        out += ["## Held back (not sent)", ""]
        for it in al["held"]:
            out.append("- %s (%s; %s): %s" % (it["what"], ", ".join(it["containers"]), _when(it), it["held"]))
        out.append("")
    if al["claude"] or al["new_for_claude"]:
        out += ["## For Claude", ""]
        for it in al["claude"]:
            out.append("- %s (%s; %s)" % (it["what"], ", ".join(it["containers"]), _when(it)))
        nk = len(al["new_for_claude"]) + (al.get("new_for_claude_more") or 0)
        if nk:                                  # the kinds themselves are listed once, under "New today"
            out.append("- %d new kind%s no rule covers yet (see New today)" % (nk, "" if nk == 1 else "s"))
        out.append("")
    return out


ACTION_PREFIX = "ALERT "


def split_actions(lines):
    """(actions, routine) of an app section's lines: a line that starts with "ALERT " is an action line (prefix
    stripped); the others are routine. Order is kept inside each group."""
    act, rest = [], []
    for x in lines or []:
        if str(x).startswith(ACTION_PREFIX):
            act.append(str(x)[len(ACTION_PREFIX):].lstrip())
        else:
            rest.append(x)
    return act, rest


def render_extra(extra):
    """One section per app that posted count lines for the day (digest_lines.py); [] when none did. Action lines
    ("ALERT ..." from the app) come first in bold, the rest follow under "Routine"; a section with no action lines
    is one plain list."""
    out = []
    for e in extra or []:
        out += ["## %s%s" % (e["title"], " (needs you)" if e.get("needs_you") else ""), ""]
        act, rest = split_actions(e["lines"])
        if not act:
            out += ["- %s" % _short(x, 200) for x in rest]
        else:
            out += ["- **%s**" % _short(x, 200) for x in act]
            if rest:
                out += ["", "_Routine_", ""] + ["- %s" % _short(x, 200) for x in rest]
        out.append("")
    return out


# ---------------------------------------------------------------------------------------------------- the daily mail
# The mail answers one question first: does anything need the operator today? (2026-12-02 rework.) It has four parts,
# built once by digest_view() so the text and the HTML say the same thing:
#   needs   what needs the operator: owner items (container errors past their rule's bar), an app's action lines that
#           are new or changed since the day before, and any error of a never-hide kind (disk/SMART, data loss, backup,
#           deploy, security) wherever it came from, each with its next step
#   still   the same action lines (or never-hide errors) as the day before: one compact line each, never dropped
#   since   what changed without needing anything: items not seen again, an app that posted nothing, Plex buffering,
#           a never-hide item still below its rule's bar
#   rest    one count line: log lines, Claude's items, held items, the apps' routine lines (all in the full digest)
# The day before is rec["before"] (day_keys() of that day's record, set by cmd_run).

# Never-hide kinds: an error line of one of these goes to the operator whatever routed it (Claude, a held rule, an
# owner rule of another class, an app's routine lines). Error level only; a specific noise rule can still fold a
# known-harmless line (unless it has "unless_never_hide": a rule for a message that carries any reason), a catch-all
# one (match "." for a lab container) never folds one of these.
CRITICAL = (
    ("disk", re.compile(r"(?-i:SMART)\b|\bparity\b|\b(?:disk|ssd|nvme)\b[^.]{0,60}\b(?:fail\w*|errors?|disabled|missing"
                        r"|emulated|offline)|\bI/O error|read-only file ?system|no space left|reallocated sector"
                        r"|pending sector|uncorrectable|\bspare\b[^.]{0,40}\bthreshold", re.I)),
    ("data", re.compile(r"data loss|\bcorrupt(?:ed|ion)?\b|disk image is malformed|lost (?:data|files)", re.I)),
    ("backup", re.compile(r"\bbackups?\b[^.]{0,60}\bfail|\bfail\w*\b[^.]{0,60}\bbackups?\b", re.I)),
    ("deploy", re.compile(r"\bdeploy\w*\b[^.]{0,60}\bfail|\bfail\w*\b[^.]{0,60}\bdeploy|\bupdate\.sh\b[^.]{0,60}fail"
                          r"|\brolled back\b", re.I)),
    ("security", re.compile(r"\bfailed log ?ins?\b|invalid (?:password|credentials)|brute.?force|\bintrusion"
                            r"|authentication failure", re.I)),
    # the five above are 44cfa5d's, in its order (_read); what is newer goes below them, so it only adds
    # (ffmpeg says "Error opening input: Input/output error" for a camera it cannot reach)
    ("disk", re.compile(r"(?<!opening input: )(?<!opening input files: )\binput/output error|(?-i:\bE(?:NOSPC|IO|ROFS)\b)", re.I)),
)
CRITICAL_TITLE = {"disk": "Disk trouble", "data": "Possible data loss", "backup": "A backup failed",
                  "deploy": "A deploy failed", "security": "A security event"}
NEVER_HIDE = set(CRITICAL_TITLE)
# An app that says it needs the operator but marks no line "ALERT ": the lines that read as a request are its actions.
NEEDS_HINT = re.compile(r"\bcheck\b|\bneeds? (?:you|a manual|an? update|attention)\b|\bfix\b|\bfailed\b|\bbehind main\b",
                        re.I)
_AGE = re.compile(r"\b\d+\s*(?:d|days?|h|hours?|min)\b", re.I)     # ages that tick up by themselves day to day
SHOW_CMD = "python3 ~/bin/error_digest.py show %s"


def critical_class(text):
    """The never-hide class a text names, or None."""
    for name, rx in CRITICAL:
        if rx.search(text or ""):
            return name
    return None


def kind_class(sc):
    """A stored kind's never-hide class: the one its line was read with; a kind that older code stored has only its text."""
    return sc.get("cls") or critical_class(sc.get("text"))


def _norm(line):
    """A line as compared with the day before: ages folded ("oldest 93 days" == "oldest 94 days"), case and spaces."""
    return re.sub(r"\s+", " ", _AGE.sub("<age>", str(line))).strip().lower()


def _md(day):
    try:
        return dt.date.fromisoformat(day).strftime("%b %-d")
    except (TypeError, ValueError):
        return str(day)


def _app_actions(e):
    """(actions, routine) of one app's lines: ALERT lines, else (when the app says it needs the operator) the lines
    that read as a request, else its first line; plus any routine line of a never-hide kind."""
    act, rest = split_actions(e.get("lines"))
    if not act and e.get("needs_you"):
        act = [x for x in rest if NEEDS_HINT.search(x)] or rest[:1]
        rest = [x for x in rest if x not in act]
    crit = [x for x in rest if critical_class(x)]
    return act + crit, [x for x in rest if x not in crit]


def digest_view(rec):
    """The day's mail as data (see the block comment above). Never reads anything but rec."""
    al = rec.get("alerts") or {}
    day = rec["day"]
    before = rec.get("before") or {}
    prev = before.get("items") or {}
    needs, still, since = [], [], []
    gone = {}
    seen = set()
    owner = sorted(al.get("owner") or [], key=lambda i: bool(i.get("seen_days")))       # new first
    for it in owner:
        key = "log:" + it["what"]
        seen.add(key)
        if it["what"] in (al.get("resolved") or []):
            since.append(("Resolved since", it["what"]))
            continue
        tag = "ongoing" if key in prev else "again" if it.get("seen_days") else "new"    # vs the day before, then the week
        since_day = (prev.get(key) or {}).get("since") or day
        needs.append({"key": key, "src": "log", "title": it["what"], "tag": tag,
                      "where": "%s; %s%s" % (", ".join(it["containers"]), _when(it),
                                             "; in the mail since %s" % _md(since_day) if since_day != day else ""),
                      "do": it.get("do") or "", "cmd": it.get("cmd") or "",
                      "sample": "" if it.get("names") else mail_sample(it["sample"]), "since": since_day})
    held_show, held_rest = [], []
    for it in al.get("held") or []:
        # a held item hides no never-hide line but of its rule's class (those of another class are flagged below),
        # so only its class or its own words can name it here, never its sample
        cls = it.get("class") if it.get("class") in NEVER_HIDE else critical_class(it["what"])
        (held_show if cls else held_rest).append(it)
    owner = [i for i in owner if i["what"] not in (al.get("resolved") or [])]
    owned = set(al.get("owner_sigs") or [])
    # an owner item's sample and its rule's class: it owns that class only
    own_text = {(i.get("sample"), i.get("class")) for i in owner + (al.get("held") or []) if i.get("route") != "claude"}
    named = set(al.get("names_sigs") or [])
    promoted = set()
    alias = {}                                      # deploy day: two old kinds can be one kind under today's folds
    for k, p in prev.items():
        if p.get("alias"):
            alias.setdefault(p["alias"], []).append(k)
    for c, info in sorted((rec.get("containers") or {}).items()):
        for sc in info.get("sigs") or []:
            cls = kind_class(sc)
            if sc.get("level") != "error" or not cls or sc["id"] in owned or (sc.get("text"), cls) in own_text:
                continue
            promoted.add(sc["id"])
            key = "flag:" + sc["id"]
            where = "a one-off container" if c.startswith("(") else c
            # aka: the stored text under today's folds. It finds a day before that older code stored (no "cls", other
            # ids: deploy day), and only that: from then on the id alone says "still open", so another disk is new
            aka = "flag:" + sig_id(c, signature(sc["text"]))
            item = {"key": key, **({} if "cls" in sc else {"alias": aka}), "src": "flag", "cls": cls,
                    "title": "%s in %s" % (CRITICAL_TITLE[cls], where),
                    "where": "%s; %s" % (where, _when(sc)),
                    "sample": "(it names a download or file: read it in the full digest)" if sc["id"] in named
                    else mail_sample(sc["text"]),
                    "do": "Read the log lines in the full digest; fix it or hand it to Claude.",
                    "cmd": SHOW_CMD % day, "norm": [_norm(sc["text"])]}
            ks = [k for k in [key] + alias.get(aka, []) if k in prev]
            seen.update(ks + [key])
            if ks:
                still.append(dict(item, lines=[item["sample"]],
                                  since=min(prev[k].get("since") or before.get("day") or day for k in ks)))
            else:
                needs.append(dict(item, tag="new", since=day))
    routine, posted = [], set()
    for e in rec.get("extra") or []:
        posted.add(e["app"])
        act, rest = _app_actions(e)
        rest = [x for x in rest if x not in act]
        if rest:
            routine.append({"title": e["title"], "lines": rest[:10], "app": e})
        if not act:
            continue
        key = "app:" + e["app"]
        seen.add(key)
        norm = [_norm(x) for x in act]
        p = prev.get(key)
        item = {"key": key, "src": "app", "title": e["title"], "lines": act, "norm": norm, "app": e,
                "cls": next((critical_class(x) for x in act if critical_class(x)), None)}
        if p and p.get("norm") == norm:
            still.append(dict(item, since=p.get("since") or before.get("day") or day))
        else:
            old = set((p or {}).get("norm") or [])
            needs.append(dict(item, tag="changed" if p else "new", fresh=[n not in old for n in norm],
                              since=(p or {}).get("since") or day))
    for key, p in sorted(prev.items()):
        if key in seen:
            continue
        if key.startswith("app:") and key[4:] not in posted:
            since.append(("Not posted", "%s sent no lines for this day (the day before: %s)" % (
                p.get("title") or key[4:], _short(p.get("first") or "", 120))))
        else:
            title = p.get("title") or key
            sample = " (was: %s)" % _short(p["first"], 120) if key.startswith("app:") and p.get("first") else ""
            if title in gone:                       # same title again: one line "title (xN)", first sample kept
                gone[title][0] += 1
            else:
                gone[title] = [1, sample]
                since.append(("Not seen again", title))
    for i, (kind, text) in enumerate(since):
        if kind == "Not seen again" and text in gone:
            n, sample = gone[text]
            since[i] = (kind, "%s%s%s" % (text, " (x%d)" % n if n > 1 else "", sample))
    if (rec.get("playback") or {}).get("spells"):
        try:
            import plex_playback
            since += [("Plex buffering", _short(x, 240)) for x in plex_playback.notify_lines(rec["playback"])]
        except Exception:  # noqa: BLE001 - the message goes out without it
            pass
    since += [("On watch", "%s (%s; %s)" % (it["what"], _when(it), it["held"])) for it in held_show]
    cs = rec.get("containers") or {}
    new_kinds = [k for k in al.get("new_for_claude") or [] if k.get("id") not in promoted]
    ck = _claude_kinds(al)
    rest = {"lines": sum(sc["count"] for i in cs.values() for sc in i["sigs"]), "containers": len(cs),
            "claude": len(al.get("claude") or []) + len(new_kinds) + (al.get("new_for_claude_more") or 0),
            "cleared": len(set(before["claude"]) - set(ck)) if "claude" in before else None,
            "since_wd": _wd(before.get("day")),
            "held": len(held_rest), "routine": routine}
    needs = _repeats_last(needs, lambda i: i["title"])
    return {"day": day, "before": before.get("day"), "needs": needs, "still": still, "since": since, "rest": rest}


def _claude_kinds(al):
    """The day's Claude kinds as comparable keys: rule whats and new-kind ids."""
    return sorted({"w:" + c["what"] for c in al.get("claude") or []} | {"n:" + k["id"] for k in al.get("new_for_claude") or []})


def _wd(day):
    try:
        return dt.date.fromisoformat(day).strftime("%A")
    except (TypeError, ValueError):
        return ""


def day_keys(rec):
    """What tomorrow's mail compares with: {day, items: {key: {title, norm, first, since, alias}}} (rec["before"])."""
    if not rec or not rec.get("day") or not rec.get("alerts"):
        return {}
    try:
        v = digest_view(rec)
    except Exception:  # noqa: BLE001 - a bad old record: tomorrow's mail just has nothing to compare with
        return {}
    items = {}
    for it in v["needs"] + v["still"]:
        items[it["key"]] = {"title": it["title"], "norm": it.get("norm") or [], "since": it.get("since") or rec["day"]}
        if it.get("lines"):
            items[it["key"]]["first"] = _short(it["lines"][0], 160)
        if it.get("alias"):
            items[it["key"]]["alias"] = it["alias"]
    return {"day": rec["day"], "items": items, "claude": _claude_kinds(rec["alerts"])}


def _plural(n, one, many=None):
    return "%d %s" % (n, one if n == 1 else (many or one + "s"))


def _rest_line(r):
    bits = []
    c = (["fixed %d since %s" % (r["cleared"], r["since_wd"])] if r.get("cleared") and r.get("since_wd") else []) + (
        ["%d waiting" % r["claude"]] if r["claude"] else [])    # routed to Claude, nothing works them until a session does
    if c:
        bits.append("Claude: " + ", ".join(c))
    if r["held"]:
        bits.append("On watch: " + _plural(r["held"], "minor item"))
    bits.append("Logs: %s error and warning lines from %s" % (f"{r['lines']:,}", _plural(r["containers"], "container")))
    return "Not for you. " + ". ".join(bits) + "."


def _headline(v):
    n = len(v["needs"])
    return "Nothing needs you" if not n else "%s need%s you" % (_plural(n, "thing"), "s" if n == 1 else "")


def _subline(v):
    """One sentence under the headline: how much of it is new, and what is still open."""
    bits = []
    fresh = sum(1 for i in v["needs"] if i.get("tag") != "ongoing")
    if v["needs"] and v["before"]:
        bits.append("%d new or changed since %s" % (fresh, _md(v["before"])) if fresh != len(v["needs"])
                    else "All new or changed since %s" % _md(v["before"]))
    elif not v["needs"]:
        bits.append("Nothing new or changed%s" % (" since %s" % _md(v["before"]) if v["before"] else ""))
    if v["still"]:
        bits.append("%s still open" % _plural(len(v["still"]), "item"))
    return ". ".join(bits) + "."


def _app_link(e, lines):
    """The first app page named in the lines, as a full link (text part), when the app posted a link_base."""
    return _first_link(e, lines)[0]


def _first_link(e, lines):
    """(url, the text it was found in) of the first app page named in the lines, or ("", "")."""
    base = (e or {}).get("link_base")
    if not base:
        return "", ""
    for x in lines:
        m = _LINK_RE.search(x)
        while m and m.group(1) and not e.get("id_path"):
            m = _LINK_RE.search(x, m.end())
        if m:
            return base + (e["id_path"].replace("{id}", m.group(1)) if m.group(1) else m.group(2)), m.group(0)
    return "", ""


def notify_text(rec):
    """(subject, text) of the daily message: what needs the operator with its next step, what is still open (one line
    each), what changed, then one count line. Example log lines only through mail_sample(), none for a names rule."""
    v = digest_view(rec)
    day = rec["day"]
    wd = dt.date.fromisoformat(day).strftime("%a %b %-d")
    if v["needs"]:
        names = "; ".join(_short(i["title"], 60) for i in v["needs"][:3]) + ("; and more" if len(v["needs"]) > 3 else "")
        subj = _short("Unraid %s: %s: %s" % (wd, _headline(v), names), 140)
    else:
        subj = "Unraid %s: nothing needs you%s" % (wd, " (%d still open)" % len(v["still"]) if v["still"] else "")
    t = []
    if v["needs"]:
        t += ["Needs you", ""]
        for it in v["needs"]:
            t.append("* %s [%s]" % (it["title"], it["tag"]))
            if it.get("where"):
                t.append("  %s" % it["where"])
            for x, f in zip(it.get("lines") or [], it.get("fresh") or [True] * 99):
                t.append("  %s%s" % (_short(x, 200), "" if f or it["tag"] == "new" else " (same as before)"))
            if it.get("do"):
                t.append("  Next: %s" % it["do"])
            if it.get("cmd"):
                t.append("  Run: %s" % it["cmd"])
            link = _app_link(it.get("app"), it.get("lines") or [])
            if link:
                t.append("  Open: %s" % link)
            if it.get("sample"):
                t.append("  Log line: %s" % _short(it["sample"], 200))
            t.append("")
    else:
        t += ["Nothing needs you. %s" % _subline(v), ""]
    if v["still"]:
        t += ["Still open", ""]
        for it in v["still"]:
            t.append("* %s: %s" % (it["title"], _short((it.get("lines") or [""])[0], 200)))
            more = len(it.get("lines") or []) - 1
            t.append("  Open since %s%s" % (_md(it["since"]), "; %d more line%s in the full digest" % (
                more, "" if more == 1 else "s") if more > 0 else ""))
        t.append("")
    if v["since"]:
        t += ["Since the day before", ""] + ["* %s: %s" % (a, b) for a, b in v["since"]] + [""]
    for ap in v["rest"]["routine"]:
        t += [ap["title"], ""] + ["* %s" % _short(x, 200) for x in ap["lines"]] + [""]
    t.append(_rest_line(v["rest"]))
    t.append("Full digest: %s" % (SHOW_CMD % day))
    return subj, "\n".join(t) + "\n"


# The HTML twin of notify_text: the same facts in the same order. Tables and inline styles only (mail clients drop
# <style> often enough); the classes are for the dark-mode and phone rules, which the clients that honour them apply.
# One loud element: the headline, in the day's colour (amber: something needs you; green: nothing does).
_C = {"ground": "#e8ecef", "paper": "#ffffff", "ink": "#1a242e", "soft": "#5f6c78", "rule": "#dfe4e8",
      "act": "#a8520a", "act_bg": "#fdf4e8", "calm": "#1d6b57", "code_bg": "#f0f3f5"}
_C_DARK = {"ground": "#0e1317", "paper": "#171e25", "ink": "#e6ecf1", "soft": "#9aa6b2", "rule": "#2a343e",
           "act": "#f2a65a", "act_bg": "#2a1e12", "calm": "#63c7a8", "code_bg": "#222b34"}
_FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"
_MONO = "ui-monospace,SFMono-Regular,Menlo,Consolas,monospace"
_CSS = ("@media (prefers-color-scheme:dark){.g{background:%(ground)s!important}.p{background:%(paper)s!important}"
        ".i{color:%(ink)s!important}.s{color:%(soft)s!important}.r{border-color:%(rule)s!important}"
        ".am{color:%(act)s!important}.ab{background:%(act_bg)s!important;border-color:%(act)s!important}"
        ".cm{color:%(calm)s!important}.k{background:%(code_bg)s!important;color:%(ink)s!important}"
        ".tg{color:%(act)s!important;border-color:%(act)s!important}"
        ".pa{background:%(act)s!important}.pc{background:%(calm)s!important}.tr{background:%(rule)s!important}.pl{color:%(paper)s!important}"
        ".bt{background:%(act)s!important;color:%(paper)s!important}}"
        "@media (max-width:520px){.px{padding-left:18px!important;padding-right:18px!important}"
        ".h1{font-size:26px!important}}" % _C_DARK)


def _e(s):
    return html.escape(str(s), quote=True)


# "#<id>" (the app's id_path) and "/page?query" (a page on the app) in an app's line; the lookbehind keeps "1/2" and
# "and/or" plain, and a query never takes a trailing full stop.
_LINK_RE = re.compile(r"#(\d{1,7})\b|(?<![\w/.])(/[A-Za-z][\w/-]*(?:\?[\w=,&%-]*)?)")


def _linked(text, e):
    """One app line as HTML, with its ids and pages linked when the app posted a link_base (digest_lines.py)."""
    base = (e or {}).get("link_base")
    if not base:
        return _e(text)
    idp = e.get("id_path")
    out, at = [], 0
    for m in _LINK_RE.finditer(text):
        if m.group(1) and not idp:
            continue
        href = base + (idp.replace("{id}", m.group(1)) if m.group(1) else m.group(2))
        out += [_e(text[at:m.start()]),
                '<a href="%s" style="color:inherit;text-decoration:underline">%s</a>' % (_e(href), _e(m.group(0)))]
        at = m.end()
    out.append(_e(text[at:]))
    return "".join(out)


_STAT_RES = ((r"Darkbloom earned (\$[\d.,]+) in 24 h(?:: (.*))?", "Darkbloom earned, 24 h"),
             (r"Darkbloom generated (\S+) tokens in 24 h", "Tokens generated"),
             (r"Unraid network traffic, home network and internet together: ([\d.]+ GB) in, ([\d.]+ GB) out",
              "Unraid traffic in, home network + internet"),
             (r"Plex: (\d+) new episodes, (\d+) new movies", "New Plex items"),
             (r"Darkbloom Sandbox: (\d+) runs?, (\$[\d.,]+)", "Sandbox runs"))


def _stat_tiles(lines):
    """The stats app's lines -> ([(big number, label, small detail)], the lines that are not a tile). A stat with no
    line is simply absent. shortcut: no up/down vs the day before, digest_stats posts today's numbers only."""
    tiles, left = {}, []
    for x in lines:
        for i, (rx, label) in enumerate(_STAT_RES):
            m = re.fullmatch(rx, x)
            if m:
                g = m.groups()
                big, sub = (g[0], g[1] or "") if i in (0, 4) else (g[0], "") if i == 1 else (
                    g[0], "%s out" % g[1]) if i == 2 else (str(int(g[0]) + int(g[1])), "%s episodes, %s movies" % g)
                tiles[i] = (big, label, sub)
                break
        else:
            left.append(x)
    return [tiles[i] for i in sorted(tiles)], left


def _bloom_panel(lines):
    """The Darkbloom app's lines -> (its rows as one HTML block, the lines the block does not show): the earnings
    multiple as a big number with tokens and power beside it, then a bar per Mac, paid hours of the hours it was on.
    Without a per-Mac line everything stays plain text."""
    earned = tokens = None
    macs, left = [], []
    for x in lines:
        e = re.fullmatch(r"Earned ([\d.]+x) a normal day", x)
        t = re.fullmatch(r"(\S+ tokens), (\S+ kWh)", x)
        m = re.fullmatch(r"Paid work \d+ of \d+ hours on: (.+)", x)
        rows = [re.fullmatch(r"(.+) (\d+) of (\d+)", y) for y in m.group(1).split(", ")] if m else []
        if e:
            earned = e.group(1)
        elif t:
            tokens = " &middot; ".join(_e(y) for y in t.groups())
        elif rows and all(rows):
            macs = [(r.group(1), int(r.group(2)), int(r.group(3))) for r in rows]
        else:
            left.append(x)
    if not macs:
        return "", lines
    big = ('<span class="i" style="font-size:26px;line-height:1.1;font-weight:800;color:%s">%s</span>'
           '<span class="s" style="font-size:14px;color:%s"> a normal day</span>' % (_C["ink"], _e(earned), _C["soft"])
           if earned else "")
    o = ['<table role="presentation" width="100%%" cellpadding="0" cellspacing="0" border="0"><tr>'
         '<td style="padding:8px 0 10px">%s</td><td class="s" align="right" valign="bottom" style="font-size:13px;'
         'color:%s;padding:8px 0 12px">%s</td></tr></table>' % (big, _C["soft"], tokens or "")
         if earned or tokens else "",
         '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">']
    for name, paid, on in macs:
        pct = min(100, round(100 * paid / on)) if on else 0
        fill = "".join('<td class="%s" width="%d%%" height="8" style="background:%s;border-radius:4px;font-size:0;'
                       'line-height:8px">&nbsp;</td>' % c for c in (("pc", pct, _C["calm"]),
                                                                   ("tr", 100 - pct, _C["rule"])) if c[1])
        o.append('<tr><td class="i" style="font-size:14px;line-height:1.4;color:%s;padding:5px 12px 5px 0;white-space:'
                 'nowrap" width="1%%">%s</td><td style="padding:5px 0"><table role="presentation" width="100%%" '
                 'cellpadding="0" cellspacing="0" border="0"><tr>%s</tr></table></td><td class="s" align="right" '
                 'style="font-size:13px;line-height:1.4;color:%s;padding:5px 0 5px 12px;white-space:nowrap" width="1%%">'
                 '%d of %d h</td></tr>' % (_C["ink"], _e(name), fill, _C["soft"], paid, on))
    o.append('</table><div class="s" style="font-size:12px;line-height:1.4;color:%s;padding-top:4px">'
             'Hours with paid work, of the hours each Mac was on</div>' % _C["soft"])
    return "".join(o), left


def _age_chip(since, day):
    try:
        n = (dt.date.fromisoformat(day) - dt.date.fromisoformat(since)).days
    except (TypeError, ValueError):
        return ""
    return ('<div style="float:right;padding-left:8px"><span class="s r" style="display:inline-block;font-size:12px;'
            'font-weight:600;color:%s;border:1px solid %s;border-radius:10px;padding:2px 7px">%dd</span></div>' % (
                _C["soft"], _C["rule"], n))


def notify_html(rec):
    """The daily message as HTML (the mail Worker sends it next to the plain text). Same facts as notify_text, in the
    same order; no container log text beyond mail_sample()."""
    v = digest_view(rec)
    wd = dt.date.fromisoformat(rec["day"]).strftime("%A, %B %-d")
    busy = bool(v["needs"])
    state, state_cls = (_C["act"], "am") if busy else (_C["calm"], "cm")
    o = ['<!doctype html><html lang="en"><head><meta charset="utf-8">'
         '<meta name="viewport" content="width=device-width,initial-scale=1">'
         '<meta name="color-scheme" content="light dark"><meta name="supported-color-schemes" content="light dark">'
         '<title>%s</title><style>%s</style></head>' % (_e(_headline(v)), _CSS),
         '<body class="g" style="margin:0;padding:0;background:%s;-webkit-text-size-adjust:100%%">' % _C["ground"],
         '<div style="display:none;max-height:0;overflow:hidden">%s</div>' % _e(_subline(v)),
         '<table role="presentation" width="100%%" cellpadding="0" cellspacing="0" border="0" class="g" '
         'style="background:%s"><tr><td align="center" style="padding:16px 8px">' % _C["ground"],
         '<table role="presentation" width="100%%" cellpadding="0" cellspacing="0" border="0" class="p" '
         'style="max-width:620px;background:%s;border-top:5px solid %s;font-family:%s">' % (_C["paper"], state, _FONT),
         '<tr><td class="px" style="padding:24px 30px 4px">'
         '<div class="s" style="font-size:13px;line-height:1.4;color:%s">Unraid daily, %s</div>'
         '<div style="padding-top:10px"><span class="pl %s" style="display:inline-block;background:%s;color:#fff;'
         'font-size:15px;font-weight:700;line-height:1;border-radius:14px;padding:7px 14px">%s</span>'
         '<span class="s" style="font-size:14px;color:%s;padding-left:10px">%s</span></div></td></tr>' % (
             _C["soft"], _e(wd), "pa" if busy else "pc", state, "%d need you" % len(v["needs"]) if busy else "All clear",
             _C["soft"], _e(_plural(len(v["still"]), "item") + " still open" if v["still"] else ""))]
    stats = next((ap for ap in v["rest"]["routine"] if (ap["app"] or {}).get("app") == "stats"), None)
    tiles, left = _stat_tiles(stats["lines"]) if stats else ([], [])
    if tiles:
        cells = ['<td width="33%%" valign="top" class="k" style="background:%s;border-radius:6px;padding:11px 12px">'
                 '<div class="i" style="font-size:22px;line-height:1.15;font-weight:800;color:%s">%s</div>'
                 '<div class="s" style="font-size:12px;line-height:1.35;color:%s;padding-top:3px">%s</div>'
                 '<div class="s" style="font-size:11px;line-height:1.35;color:%s">%s</div></td>' % (
                     _C["code_bg"], _C["ink"], _e(n), _C["soft"], _e(lab), _C["soft"], _e(sub)) for n, lab, sub in tiles]
        cells += ['<td width="33%"></td>'] * (-len(cells) % 3)
        o.append('<tr><td class="px" style="padding:14px 24px 0"><table role="presentation" width="100%%" cellpadding="0" '
                 'cellspacing="6" border="0">%s</table></td></tr>' % "".join(
                     "<tr>%s</tr>" % "".join(cells[i:i + 3]) for i in range(0, len(cells), 3)))

    def heading(title):
        o.append('<tr><td class="px" style="padding:26px 30px 2px"><div class="i r" style="font-size:16px;'
                 'font-weight:700;line-height:1.3;color:%s;border-bottom:1px solid %s;padding-bottom:7px">%s</div>'
                 '</td></tr>' % (_C["ink"], _C["rule"], _e(title)))

    def tag(word):
        return ('<span class="tg" style="display:inline-block;font-size:12px;font-weight:600;line-height:1;'
                'color:%s;border:1px solid %s;border-radius:3px;padding:3px 5px;margin-left:6px;vertical-align:2px">'
                '%s</span>' % (_C["act"], _C["act"], _e(word)))

    def code(text):
        return ('<div class="k" style="font-family:%s;font-size:13px;line-height:1.45;color:%s;background:%s;'
                'padding:7px 10px;margin-top:6px;word-break:break-all">%s</div>' % (
                    _MONO, _C["ink"], _C["code_bg"], _e(text)))

    if v["needs"]:
        heading("Needs you")
    for it in v["needs"][:3]:
        e = it.get("app")
        b = ['<div class="i" style="font-size:17px;line-height:1.35;font-weight:700;color:%s">%s%s</div>' % (
            _C["ink"], _e(it["title"]), tag(it["tag"]))]
        if it.get("where"):
            b.append('<div class="s" style="font-size:13px;line-height:1.4;color:%s;padding-top:3px">%s</div>' % (
                _C["soft"], _e(it["where"])))
        for x, f in zip(it.get("lines") or [], it.get("fresh") or [True] * 99):
            old = not f and it["tag"] != "new"
            b.append('<div class="%s" style="font-size:15px;line-height:1.5;color:%s;padding-top:6px">%s%s</div>' % (
                "s" if old else "i", _C["soft"] if old else _C["ink"], _linked(_short(x, 200), e),
                " (same as before)" if old else ""))
        url, at = _first_link(e, it.get("lines") or [])
        if url:
            b.append('<div style="padding-top:10px"><a class="bt" href="%s" style="display:inline-block;background:%s;'
                     'color:#fff;font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;'
                     'padding:8px 14px">Open %s &rarr;</a></div>' % (_e(url), _C["act"], _e(at if at.startswith("#") else "page")))
        elif it.get("do"):
            b.append('<div class="i" style="font-size:15px;line-height:1.5;color:%s;padding-top:8px">'
                     '<b>Next:</b> %s</div>' % (_C["ink"], _e(it["do"])))
        if it.get("cmd"):
            b.append(code(it["cmd"]))
        if it.get("sample"):
            b.append('<div class="s" style="font-size:12px;line-height:1.45;color:%s;padding-top:8px;font-family:%s;'
                     'word-break:break-word">%s</div>' % (_C["soft"], _MONO, _e(_short(it["sample"], 200))))
        o.append('<tr><td class="px" style="padding:12px 30px 0"><table role="presentation" width="100%%" '
                 'cellpadding="0" cellspacing="0" border="0"><tr><td class="ab" style="background:%s;'
                 'border-left:3px solid %s;padding:13px 15px">%s</td></tr></table></td></tr>' % (
                     _C["act_bg"], _C["act"], "".join(b)))
    if len(v["needs"]) > 3:
        o.append('<tr><td class="px s" style="padding:10px 30px 0;font-size:13px;color:%s">%d more in the full digest'
                 '</td></tr>' % (_C["soft"], len(v["needs"]) - 3))
    if v["still"]:
        heading("Still open")
        rows = []
        for it in v["still"]:
            more = len(it.get("lines") or []) - 1
            rows.append('<div class="r" style="border-bottom:1px solid %s;padding:9px 0">'
                        '%s<div class="i" style="font-size:15px;line-height:1.45;color:%s"><b>%s:</b> %s</div>'
                        '<div class="s" style="font-size:13px;line-height:1.4;color:%s;padding-top:2px">'
                        '%s</div></div>' % (
                            _C["rule"], _age_chip(it["since"], rec["day"]), _C["ink"], _e(it["title"]),
                            _linked(_short((it.get("lines") or [""])[0], 200), it.get("app")), _C["soft"],
                            _e("%d more line%s in the full digest" % (more, "" if more == 1 else "s")) if more > 0
                            else ""))
        o.append('<tr><td class="px" style="padding:0 30px">%s</td></tr>' % "".join(rows))
    if v["since"]:
        heading("Since the day before")
        o.append('<tr><td class="px i" style="padding:4px 30px 0;font-size:15px;line-height:1.5;color:%s">%s</td>'
                 '</tr>' % (_C["ink"], "".join('<div style="padding:5px 0"><b>%s:</b> %s</div>' % (_e(a), _e(b))
                                               for a, b in v["since"])))
    for ap in v["rest"]["routine"]:
        lines = left if tiles and ap is stats else ap["lines"]
        panel, lines = _bloom_panel(lines) if (ap["app"] or {}).get("app") == "bloom" else ("", lines)
        if not lines and not panel:
            continue
        heading(ap["title"])
        if panel:
            o.append('<tr><td class="px" style="padding:4px 30px 0">%s</td></tr>' % panel)
        if not lines:
            continue
        o.append('<tr><td class="px i" style="padding:4px 30px 0;font-size:15px;line-height:1.5;color:%s">%s</td>'
                 '</tr>' % (_C["ink"], "".join('<div style="padding:3px 0">%s</div>' % _linked(_short(x, 200), ap["app"])
                                               for x in lines)))
    o.append('<tr><td class="px" style="padding:26px 30px 26px"><div class="s r" style="border-top:1px solid %s;'
             'padding-top:12px;font-size:13px;line-height:1.5;color:%s">%s<br>Full digest: '
             '<span style="font-family:%s">%s</span></div></td></tr>' % (
                 _C["rule"], _C["soft"], _e(_rest_line(v["rest"])), _MONO, _e(SHOW_CMD % rec["day"])))
    o.append("</table></td></tr></table></body></html>")
    return "".join(o)


def notify_settings():
    """(url, token) for the daily message, from $ERROR_DIGEST_NOTIFY_URL and $ERROR_DIGEST_NOTIFY_TOKEN (or the file
    $ERROR_DIGEST_NOTIFY_TOKEN_FILE). Either one unset: shadow (the message is only written to <day>.notify.txt)."""
    url = os.environ.get("ERROR_DIGEST_NOTIFY_URL", "").strip()
    tok = os.environ.get("ERROR_DIGEST_NOTIFY_TOKEN", "").strip()
    tf = os.environ.get("ERROR_DIGEST_NOTIFY_TOKEN_FILE", "").strip()
    if not tok and tf:
        try:
            tok = Path(tf).read_text().strip()
        except OSError:
            tok = ""
    return url, tok


NOTIFY_WAITS = (30,)        # a send that failed on the network, a 429 or a 5xx is tried again after these many seconds
                            # (short: a stop during the wait loses the run; longer outages are cmd_tick's resends)


def send_notify(rec, waits=None):
    """POST {app, ref, subject, text} with the bearer token; -> the rec["notify"] record. Never raises, never prints
    the token or the URL's query. The token is never passed on to a redirect's target. A 409 is the mail Worker saying
    this day was already mailed: recorded as sent. A failure worth trying again later is marked retry_later."""
    url, tok = notify_settings()
    now = _iso(time.time())
    if not url or not tok:
        return {"status": "shadow", "at": now}
    if not url.startswith("https://"):
        return {"status": "failed", "at": now, "why": "the notify URL must be https"}
    subj, text = notify_text(rec)
    body = {"app": "error-digest", "ref": rec["day"], "subject": subj, "text": text}
    try:
        body["html"] = notify_html(rec)
    except Exception:  # noqa: BLE001 - the plain text goes out without its HTML twin
        pass
    def _req(b):
        r = urllib.request.Request(url, data=json.dumps(b).encode(), method="POST", headers={
            "Content-Type": "application/json", "User-Agent": "error-digest"})
        r.add_unredirected_header("Authorization", "Bearer " + tok)
        return r
    req = _req(body)
    out, tries, again = {}, 0, False
    for wait in (0,) + tuple(NOTIFY_WAITS if waits is None else waits):
        if wait:
            time.sleep(wait)
        tries += 1
        out = _post_once(req)
        again = out.pop("retry", False)
        if not again:
            break
    if out.get("status") == "failed" and out.get("http") == 502 and "html" in body:
        # Cloudflare refused the send itself: try once more as plain text, so a bad HTML twin never costs the day's mail.
        tries += 1
        plain = _post_once(_req({k: v for k, v in body.items() if k != "html"}))
        plain.pop("retry", None)
        if plain.get("status") == "sent":
            out, again = dict(plain, why="sent as plain text (the HTML send was refused)"), False
    return dict(out, at=now, **({"tries": tries} if tries > 1 else {}), **({"retry_later": True} if again else {}))


def _post_once(req):
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            code = r.status
    except urllib.error.HTTPError as e:
        code = e.code
    except (ValueError, http.client.InvalidURL) as e:   # a malformed URL, port or token in the settings: no retry
        return {"status": "failed", "why": "bad notify settings (%s)" % type(e).__name__}   # fixes it (InvalidURL is
    except (urllib.error.URLError, OSError, http.client.HTTPException) as e:   # an HTTPException, so it goes first)
        return {"status": "failed", "why": str(getattr(e, "reason", e))[:200], "retry": True}   # network: retry later
    if 200 <= code < 300:
        return {"status": "sent", "http": code}
    if code == 409:
        return {"status": "sent", "http": code, "why": "already mailed for this day"}
    return {"status": "failed", "http": code, "retry": code == 429 or code >= 500}


def _short(t, n=150):
    t = t.replace("`", "'")
    return t if len(t) <= n else t[:n - 1] + "…"


def write_day(ddir, rec):
    d = Path(ddir) / "digests"
    d.mkdir(parents=True, exist_ok=True)
    files = [(rec["day"] + ".json", json.dumps(rec, indent=1)), (rec["day"] + ".md", render(rec))]
    if rec.get("alerts"):
        subj, text = notify_text(rec)
        files.append((rec["day"] + ".notify.txt", "Subject: %s\n\n%s" % (subj, text)))
    for name, text in files:
        tmp = d / (name + ".tmp")
        tmp.write_text(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, d / name)
    return d / (rec["day"] + ".md")


# ---------------------------------------------------------------------------------------------------- model step
def model_items(rec, per_container=MODEL_SIGS_PER_CONTAINER):
    """{container: [sig]} the model is asked about: the NEW kinds, errors first, at most `per_container` each."""
    out = {}
    for c, i in (rec.get("containers") or {}).items():
        new = [s for s in i["sigs"] if s.get("new")]
        new.sort(key=lambda s: (s["level"] != "error", -s["count"]))
        if new:
            out[c] = new[:per_container]
    return out


def enqueue_model_job(ddir, day, model, say=print):
    """One queue job (Darkbloom lane on the Macs) that adds the 'probably means' lines. Returns the job id or None."""
    task = Path(ddir) / "jobs" / (day + ".task.json")
    task.parent.mkdir(parents=True, exist_ok=True)
    task.write_text(json.dumps({"day_json": str(Path(ddir) / "digests" / (day + ".json"))}))
    cmd = [sys.executable, os.path.join(HERE, "ollama-queue.py"), "enqueue", "--model", model, "--host", "darkbloom",
           "--runner", os.path.join(HERE, "error-digest-runner.py"), "--task-file", str(task),
           "--label", "error-digest-" + day.replace("-", ""), "--cwd", str(ddir), "--task-kind", "research",
           "--num-ctx", "6144"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as e:
        say("[error-digest] model job not queued (%s); plain counts only" % type(e).__name__)
        return None
    m = re.search(r"^enqueued ([0-9a-f]{12})\b", r.stdout or "", re.M)
    if r.returncode != 0 or not m:
        say("[error-digest] model job not queued (rc %s); plain counts only" % r.returncode)
        return None
    try:                                        # the tick's sign that this day's job was queued (_requeue_model)
        _queued_marker(ddir, day).write_text(m.group(1) + "\n")
    except OSError:
        pass
    return m.group(1)


def _queued_marker(ddir, day):
    return Path(ddir) / "jobs" / (day + ".queued")


def _queue_model(ddir, day, model, rec, say=print):
    """Queue the model job for a digest already written with model "pending"; when it cannot be queued, record that
    (re-read under the notify lock, like every write after the first)."""
    jid = enqueue_model_job(ddir, day, model, say=say)
    if jid:
        say("[error-digest] model job %s queued" % jid)
        return
    failed = {"status": "failed", "model": model, "why": "not queued"}
    with _notify_lock(ddir, True):
        cur = _read_day(ddir, day) or rec
        if cur.get("day") == day:
            cur["model"] = failed
            write_day(ddir, cur)
    rec["model"] = failed


# ---------------------------------------------------------------------------------------------------- CLI
def _yesterday():
    return (dt.date.today() - dt.timedelta(days=1)).isoformat()


def _arg(argv, flag, default=None):
    if flag in argv:
        i = argv.index(flag)
        if i + 1 < len(argv):
            return argv[i + 1]
    return default


def noise_rules(ddir):
    """The shipped noise rules (from the image) plus the digest dir's own noise.json, which is checked first. Same rule
    twice (an old copy of the shipped file) counts once."""
    out, seen = [], set()
    for path in (Path(ddir) / "noise.json", Path(HERE) / "error_digest_noise.json"):
        for r in load_noise(path):
            if (r[0], r[1].pattern, r[2]) not in seen:
                seen.add((r[0], r[1].pattern, r[2]))
                out.append(r)
    return out


def alert_rules(ddir):
    """The digest dir's own alerts.json (checked first) plus the shipped error_digest_alerts.json."""
    return load_alerts(Path(ddir) / "alerts.json", Path(HERE) / "error_digest_alerts.json")


def cmd_run(argv, days=None):
    ddir = digest_dir()
    rules, arules = noise_rules(ddir), alert_rules(ddir)
    url, tok = loki_settings()
    try:
        loki = Loki(url, tok)
    except LokiError as e:
        print("error-digest: %s" % e, file=sys.stderr)
        return 2
    model = None if "--no-model" in argv else (_arg(argv, "--model") or os.environ.get("ERROR_DIGEST_MODEL")
                                              or MODEL_DEFAULT)
    send = days is None and "--no-send" not in argv      # never from backfill
    yday = _yesterday()            # fixed at the start: a build that runs past midnight still sends the day it built
    if days is None:
        days = [_arg(argv, "--day") or yday]
    for day in days:
        try:
            dt.date.fromisoformat(day)
        except ValueError:
            print("error-digest: bad --day %r (YYYY-MM-DD)" % day, file=sys.stderr)
            return 2
        try:
            rec = build_day(loki, day, ddir, rules, arules=arules)
        except LokiError as e:
            print("error-digest: %s: %s" % (day, e), file=sys.stderr)
            return 1
        try:
            import plex_glacier_watch
            pg = plex_glacier_watch.day_summary(day)
            if pg:
                rec["plex_glacier"] = pg
        except Exception:  # noqa: BLE001 - see render()
            pass
        try:
            import plex_playback
            pb = plex_playback.day_summary(loki, day)
            if pb:
                rec["playback"] = pb
        except Exception as e:  # noqa: BLE001 - the digest goes out without it
            rec["playback_error"] = type(e).__name__
        try:    # the "Last 24 hours" lines must be stored before the read below, or they miss this email
            import digest_stats
            import digest_lines as _dl
            digest_stats.run_once(day, log=lambda m: None,
                                  handle=lambda *a, **k: _dl.handle(*a, ddir=ddir, **k))
        except Exception:  # noqa: BLE001 - the digest goes out without them
            pass
        try:
            import digest_lines
            ex = digest_lines.read_day(day, ddir)
            if ex:
                rec["extra"] = ex
        except Exception:  # noqa: BLE001 - the digest goes out without them
            pass
        try:    # read at send time, so a fix already handled is never listed
            import digest_local_fix
            lf = digest_local_fix.section()
            if lf:
                rec["extra"] = (rec.get("extra") or []) + [lf]
        except Exception as e:  # noqa: BLE001 - the digest goes out without it
            rec["local_fix_error"] = type(e).__name__
        try:    # checked at send time, so a step the operator already did is never listed
            import digest_owner_actions
            pa = digest_owner_actions.section(loki, ddir) if days is None else []   # backfill must not mark items done
            if pa:
                rec["extra"] = (rec.get("extra") or []) + pa
        except Exception as e:  # noqa: BLE001 - the digest goes out without it
            rec["owner_actions_error"] = type(e).__name__
        # the day before, as the mail compares with it (what is new or changed, what is still open since when)
        rec["before"] = day_keys(_read_day(ddir, (dt.date.fromisoformat(day) - dt.timedelta(days=1)).isoformat()))
        want_model = bool(model and model_items(rec))
        if want_model:
            rec["model"] = {"status": "pending", "model": model}
        sending = False
        with _notify_lock(ddir, rec.get("alerts") and send):   # two runs at once: one sends, the other sees "sent"
            if rec.get("alerts") and send:
                prev = _prev_notify(ddir, day)
                if prev.get("status") == "sent":
                    rec["notify"] = prev                      # one message per day, whatever reruns there are
                elif day == yday:
                    rec["notify"] = {"status": "pending", "at": _iso(time.time())}
                    sending = True
            # the first write: a stop after it keeps the digest, and a tick finishes the rest (the model job, the send)
            out = write_day(ddir, rec)
        print("[error-digest] wrote %s" % out)
        if want_model:
            # queued before the send, so a stop during the send leaves only the send to finish. From here on the digest
            # is only rewritten re-read, under the notify lock: the job may finish first, its lines must stay
            _queue_model(ddir, day, model, rec)
        if sending:
            with _notify_lock(ddir, True):
                cur = _read_day(ddir, day)
                if (cur.get("notify") or {}).get("status") == "pending":   # else a tick or another run sent it meanwhile
                    st = _store_sent(ddir, day, cur, send_notify(cur))
                    print("[error-digest] daily message: %s" % st)
    return 0


def _store_sent(ddir, day, rec, sent):
    """Write a send's result into the stored day, re-read first so only notify changes (the model job may have written
    its lines during the send). Call under the notify lock. -> the status."""
    rec = _read_day(ddir, day) or rec
    rec["notify"] = sent
    write_day(ddir, rec)
    return sent["status"]


TICK_AT = (5, 7)            # cmd_tick builds yesterday on its first tick at or after this local time (hour, minute)
TICK_MAX_BUILDS = 12        # full builds of one day at most (a run that dies before it writes must not loop all day)
BUILD_EVERY_S = 900         # ...and a build is tried again only this long after the last try (12 x 15 min: ~3 h of
                            # Loki outage; after that the day is built by hand: error_digest.py run)
RESEND_EVERY_S = 1800       # a send that failed for a reason worth retrying is sent again this long after the last try


def cmd_tick(argv):
    """The container's daily run (supervisord: every.sh 300 ... tick). On its first tick at or after TICK_AT it builds
    and sends yesterday (cmd_run). Later ticks only finish what a stop or an outage left: no digest for yesterday yet
    (Loki was down, or the run was stopped before it wrote) -> build again BUILD_EVERY_S after the last try, at most
    TICK_MAX_BUILDS times; a send left pending (the run was stopped during it) -> send from the stored digest; a failed
    send marked retry_later -> send again every RESEND_EVERY_S until midnight; a run of this tick stopped before it
    queued its model job -> queued once. A digest that exists is never rebuilt (that would drop the model job's lines).
    A finished day costs a few small file reads per tick."""
    now = dt.datetime.now()
    if (now.hour, now.minute) < tuple(TICK_AT):
        return 0
    ddir, day, rc = digest_dir(), _yesterday(), 0
    st = _tick_state(ddir, day)
    if not st.get("done"):
        if not (Path(ddir) / "digests" / (day + ".json")).exists():
            if st.get("builds", 0) >= TICK_MAX_BUILDS or time.time() - st.get("last", 0) < BUILD_EVERY_S:
                return 0
            st["builds"], st["last"] = st.get("builds", 0) + 1, time.time()
            _tick_save(ddir, st)
            rc = cmd_run(argv)
            if rc == 1:                     # Loki failed part way: the next tick tries again
                return rc
        st["done"] = True                   # built, or a settings problem (rc 2) a retry today will not fix
        _tick_save(ddir, st)
    _requeue_model(ddir, day, st)
    return _resend(ddir, day) or rc


def _requeue_model(ddir, day, st):
    """A day this tick built whose run was stopped after its first write but before its model job was queued (the
    digest says "pending", no queued marker): queue the job, once. Days built otherwise (an older image's 05:07 run,
    a run by hand) are left alone: their job may well be queued."""
    if not st.get("builds") or st.get("model_requeued") or _queued_marker(ddir, day).exists():
        return
    m = _read_day(ddir, day).get("model") or {}
    if m.get("status") != "pending" or not m.get("model"):
        return
    st["model_requeued"] = True
    _tick_save(ddir, st)
    _queue_model(ddir, day, m["model"], {})


def _resend(ddir, day):
    """Send yesterday's stored message again when it is due (see cmd_tick). Under the notify lock, so a run that is
    sending right now is waited for; a "pending" seen under the lock is a run that died during its send. One try."""
    if not (Path(ddir) / "digests" / (day + ".json")).exists():
        return 0
    with _notify_lock(ddir, True):
        rec = _read_day(ddir, day)
        n = rec.get("notify") or {}
        due = n.get("status") == "pending" or (n.get("status") == "failed" and n.get("retry_later")
                                                and time.time() - _parse_iso(n.get("at")) >= RESEND_EVERY_S)
        if not (rec.get("alerts") and rec.get("day") == day and due):
            return 0
        st = _store_sent(ddir, day, rec, dict(send_notify(rec, waits=()), resent=True))
        print("[error-digest] daily message (resent): %s" % st)
    return 0


def _read_day(ddir, day):
    try:
        rec = json.loads((Path(ddir) / "digests" / (day + ".json")).read_text())
        return rec if isinstance(rec, dict) else {}
    except (OSError, ValueError):
        return {}


def _parse_iso(t):
    try:
        return dt.datetime.fromisoformat(t).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _tick_state(ddir, day):
    try:
        st = json.loads((Path(ddir) / ".tick.json").read_text())
        return st if isinstance(st, dict) and st.get("day") == day else {"day": day}
    except (OSError, ValueError):
        return {"day": day}


def _tick_save(ddir, st):
    Path(ddir).mkdir(parents=True, exist_ok=True)
    tmp = Path(ddir) / ".tick.json.tmp"
    tmp.write_text(json.dumps(st))
    os.chmod(tmp, 0o600)
    os.replace(tmp, Path(ddir) / ".tick.json")


@contextlib.contextmanager
def _notify_lock(ddir, want):
    """An exclusive lock on <digest dir>/.notify.lock around check, send and write (no-op when nothing is sent)."""
    if not want:
        yield
        return
    import fcntl
    Path(ddir).mkdir(parents=True, exist_ok=True)
    fd = os.open(str(Path(ddir) / ".notify.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _prev_notify(ddir, day):
    try:
        return json.loads((Path(ddir) / "digests" / (day + ".json")).read_text()).get("notify") or {}
    except (OSError, ValueError, AttributeError):
        return {}


def cmd_backfill(argv):
    n = int(_arg(argv, "--days", "14"))
    today = dt.date.today()
    days = [(today - dt.timedelta(days=k)).isoformat() for k in range(n, 0, -1)]
    return cmd_run(argv, days=days)


def cmd_show(argv):
    day = _arg(argv, "--day") or next((a for a in argv if re.fullmatch(r"\d{4}-\d{2}-\d{2}", a)), None) or _yesterday()
    if _use_remote():
        status, obj = fetch_remote({"day": day})
        if status != 200:
            print("error-digest: %s: %s" % (day, _remote_why(status, obj)), file=sys.stderr)
            return 1
        sys.stdout.write(obj.get("md") or "")
        if obj.get("md_truncated"):
            print("\n(cut at %d characters)" % API_MAX_MD)
        return 0
    p = digest_dir() / "digests" / (day + ".md")
    try:
        sys.stdout.write(p.read_text())
    except OSError:
        print("error-digest: no digest for %s" % day, file=sys.stderr)
        return 1
    return 0


def cmd_days(argv):
    if _use_remote():
        status, obj = fetch_remote({})
        if status != 200:
            print("error-digest: %s" % _remote_why(status, obj), file=sys.stderr)
            return 1
    else:
        status, obj = api_read("")
    rows = obj.get("days") or []
    if not rows:
        print("no digests yet")
    for r in rows:
        print("%s  for you %d, for Claude %d, held %d, message %s, model %s" % (
            r.get("day"), r.get("owner") or 0, r.get("claude") or 0, r.get("held") or 0,
            r.get("notify") or "-", r.get("model") or "-"))
    return 0


# ---------------------------------------------------------------------------------------------------- read from elsewhere
# The digest dir lives on the queue's machine (the Unraid container). The operator's Claude sessions run on the Mac, so
# the queue API serves the stored digests at GET /api/error-digest[?day=YYYY-MM-DD]: a private read (the queue token,
# like /api/state), read-only, and the day is checked against a strict pattern before any path is built.
API_DAYS = 14
API_MAX_MD = 512 * 1024
_DAY_RE = re.compile(r"\A\d{4}-\d{2}-\d{2}\Z")


def _claude_count(al):
    return len(al.get("claude") or []) + len(al.get("new_for_claude") or []) + (al.get("new_for_claude_more") or 0)


def _read_rec(path):
    try:
        rec = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    return rec if isinstance(rec, dict) else {}


def _status_of(v):
    return v.get("status") if isinstance(v, dict) else None


def api_read(query="", ddir=None):
    """(status, obj) for GET /api/error-digest; `query` is the URL's query string. No day: the newest API_DAYS digests
    with their counts. A day: its Markdown (capped at API_MAX_MD) and its routed items. Only the send and model
    statuses are passed on, never the rest of those records. Never raises."""
    try:
        d = Path(ddir or digest_dir()) / "digests"
        day = (urllib.parse.parse_qs(query or "").get("day") or [""])[0]
        if not day:
            try:
                names = [p.name[:-5] for p in d.iterdir() if p.name.endswith(".json")]
            except OSError:
                names = []
            rows = []
            for k in sorted((n for n in names if _DAY_RE.match(n)), reverse=True)[:API_DAYS]:
                rec = _read_rec(d / (k + ".json"))
                al = rec.get("alerts") if isinstance(rec.get("alerts"), dict) else {}
                rows.append({"day": k, "owner": len(al.get("owner") or []), "claude": _claude_count(al),
                             "held": len(al.get("held") or []), "notify": _status_of(rec.get("notify")),
                             "model": _status_of(rec.get("model"))})
            return 200, {"days": rows}
        if not _DAY_RE.match(day):
            return 400, {"error": "day must be YYYY-MM-DD"}
        try:
            dt.date.fromisoformat(day)
        except ValueError:
            return 400, {"error": "day must be YYYY-MM-DD"}
        rec = _read_rec(d / (day + ".json"))
        try:
            md = (d / (day + ".md")).read_text(errors="replace")
        except OSError:
            md = None
        if md is None and not rec:
            return 404, {"error": "no digest for " + day}
        md = md or ""
        return 200, {"day": day, "md": md[:API_MAX_MD], "md_truncated": len(md) > API_MAX_MD,
                     "alerts": rec.get("alerts") if isinstance(rec.get("alerts"), dict) else {},
                     "notify": _status_of(rec.get("notify")), "model": _status_of(rec.get("model"))}
    except Exception as e:  # noqa: BLE001 - a read route must answer, not crash the handler
        return 500, {"error": type(e).__name__}


def _use_remote():
    """True when the queue (and so the digest dir) is on another machine. Never inside the queue container."""
    if os.environ.get("ERROR_DIGEST_DIR"):
        return False
    try:
        import queue_config
        return bool(queue_config.queue_is_remote())
    except Exception:  # noqa: BLE001 - no queue config: read the local dir
        return False


def fetch_remote(params, timeout=30):
    """(status, obj) from the queue API's /api/error-digest. Status 0 = no answer. The token is never printed."""
    import queue_config
    base, _tok = queue_config.queue_api()
    url = base + "/api/error-digest" + ("?" + urllib.parse.urlencode(params) if params else "")
    hdrs = dict(queue_config.queue_api_headers())
    hdrs["User-Agent"] = "error-digest"
    auth = hdrs.pop("Authorization", None)
    req = urllib.request.Request(url, headers=hdrs)
    if auth:
        req.add_unredirected_header("Authorization", auth)      # never passed on to a redirect's target
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            obj = json.loads(r.read() or b"{}")
            return r.status, obj if isinstance(obj, dict) else {}
    except urllib.error.HTTPError as e:
        try:
            obj = json.loads(e.read() or b"{}")
        except ValueError:
            obj = {}
        return e.code, obj if isinstance(obj, dict) else {}
    except (urllib.error.URLError, OSError, ValueError) as e:
        return 0, {"error": type(e).__name__}


def _remote_why(status, obj):
    why = str((obj or {}).get("error") or "")[:200]
    if status == 0:
        return "the queue API did not answer (%s)" % (why or "no reply")
    if status == 404 and not why:
        return "the queue API has no /api/error-digest route yet (older image)"
    return "queue API %d%s" % (status, (": " + why) if why else "")


def cmd_grading(argv):
    """One Markdown page over the last N digests: every NEW kind with a box to tick for each one worth knowing."""
    n = int(_arg(argv, "--days", "14"))
    ddir = digest_dir()
    today = dt.date.today()
    out = ["# Error digest grading, last %d days" % n, "",
           "Tick the box for each error you'd want to hear about. Add a line under any digest that missed an error you",
           "cared about. Raw logs: `logq <container> --since 1d --grep error`.", ""]
    for k in range(n, 0, -1):
        day = (today - dt.timedelta(days=k)).isoformat()
        try:
            rec = json.loads((ddir / "digests" / (day + ".json")).read_text())
        except (OSError, ValueError):
            out += ["## %s" % day, "", "_no digest_", ""]
            continue
        meaning = ((rec.get("model") or {}).get("lines") or {})
        out += ["## %s" % day, ""]
        items = [(c, s) for c, i in (rec.get("containers") or {}).items() for s in i["sigs"] if s.get("new")]
        if rec.get("baseline"):
            out.append("_first day on record: nothing marked new_")
        elif not items:
            out.append("_nothing new_")
        for c, s in items:
            out.append("- [ ] **%s** %s ×%d: `%s`%s" % (c, s["level"], s["count"], s["text"].replace("`", "'"),
                                                       ("  \n  Probably: " + meaning[s["id"]]) if meaning.get(s["id"]) else ""))
        out.append("")
    sys.stdout.write("\n".join(out))
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0 if argv else 2
    cmd, rest = argv[0], argv[1:]
    fn = {"run": cmd_run, "backfill": cmd_backfill, "show": cmd_show, "days": cmd_days,
          "grading": cmd_grading, "tick": cmd_tick}.get(cmd)
    if not fn:
        print(__doc__)
        return 2
    return fn(rest)


if __name__ == "__main__":
    sys.exit(main())
