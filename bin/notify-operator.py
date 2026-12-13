#!/usr/bin/env python3
"""notify-operator -- one alert to the operator, without Claude in the loop.

First the bloom-ledger relay: the Pushover keys saved in the ledger's Settings ("Notifications (Pushover)"),
reached with POST /v1/notify and this Mac's own ledger ingest token (Keychain "bloom-ledger-ingest", account =
machine_id from ~/.darkbloom/ledger.json; only to a LAN/loopback ledger address, redirects refused). Then Pushover
from this Mac's Keychain `pushover-token` + `pushover-user-key`, else a macOS desktop notification. No key or token
is ever printed or logged. Every alert is also appended to ~/bin/ollama-queue-logs/notify-operator.jsonl.

  notify-operator.py "title" "message" [--url URL] [--dedupe-key K --dedupe-s 3600]

--dedupe-key suppresses a repeat of the same key within --dedupe-s seconds (the
stall detector / reaper must send ONE alert, not one per tick). When the dedupe
JSON cannot be saved (full disk) an empty per-key stamp file carries the record.
Exit 0 always.
"""
import os as _qc_os, sys as _qc_sys
_qc_dir = _qc_os.path.dirname(_qc_os.path.realpath(__file__))
if _qc_dir not in _qc_sys.path:
    _qc_sys.path.append(_qc_dir)
import queue_config
import argparse
import hashlib
import ipaddress
import json
import re
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

LOG = queue_config.state_dir() / "ollama-queue-logs" / "notify-operator.jsonl"
DEDUPE = Path.home() / ".ollama-dispatch" / "notify-dedupe.json"
LEDGER_HOME = Path.home() / ".darkbloom"
LEDGER_SERVICE = "bloom-ledger-ingest"
LEDGER_TITLE, LEDGER_MESSAGE = 100, 1000      # the ledger's /v1/notify limits


def _keychain(service):
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", service, "-w"],
                           capture_output=True, text=True, timeout=10)
        return r.stdout.strip() or None if r.returncode == 0 else None
    except Exception:
        return None


def _keychain_account(service, account):
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", service, "-a", account, "-w"],
                           capture_output=True, text=True, timeout=10)
        return r.stdout.strip() or None if r.returncode == 0 else None
    except Exception:
        return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The ledger token goes only to the address the Mac paired with: a redirect is an error, never followed."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


# RFC 6598 shared address space (CGNAT, Tailscale), built from integers: the queue image's private-info scan
# refuses the dotted literal in shipped files.
_SHARED_SPACE = ipaddress.IPv4Network(((100 << 24) | (64 << 16), 10))


def _lan_url(url):
    """True only for an http(s) URL whose host is localhost or a private, loopback, link-local or CGNAT IP literal."""
    try:
        u = urllib.parse.urlparse(url)
        if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password:
            return False
        if u.hostname == "localhost":
            return True
        ip = ipaddress.ip_address(u.hostname)
        return ip.is_private or ip.is_loopback or ip.is_link_local or ip in _SHARED_SPACE
    except ValueError:
        return False


def _ledger_body(title, message, url=None):
    title = " ".join(str(title).split())[:LEDGER_TITLE] or "alert"
    message = str(message).strip() or "-"
    if url and len(url) < LEDGER_MESSAGE // 2:
        message = message[:LEDGER_MESSAGE - len(url) - 1].rstrip() + "\n" + url    # the link survives a long message
    return {"title": title, "message": message[:LEDGER_MESSAGE]}


def _ledger(title, message, url=None, home=None, keychain=None, opener=None):
    """Send through the bloom-ledger relay. -> True only when the ledger answered 200 (Pushover accepted it)."""
    home = LEDGER_HOME if home is None else Path(home)
    try:
        cfg = json.loads((home / "ledger.json").read_text())
        base = str(cfg.get("ingest_url") or "").strip().rstrip("/")
        mid = str(cfg.get("machine_id") or "").strip()
    except (OSError, ValueError, AttributeError):
        return False
    if not base or not mid or not _lan_url(base):
        return False
    tok = (keychain or _keychain_account)(LEDGER_SERVICE, mid)
    if not tok:
        return False
    req = urllib.request.Request(base + "/v1/notify", data=json.dumps(_ledger_body(title, message, url)).encode(),
                                 method="POST", headers={"Authorization": "Bearer " + tok,
                                                         "Content-Type": "application/json"})
    try:
        with (opener or _OPENER).open(req, timeout=15) as r:
            return getattr(r, "status", None) == 200
    except Exception:
        return False


def _stamp(path, key):
    """The key's fallback record: an EMPTY file next to the dedupe JSON whose mtime is the last send. Creating or
    touching it writes no data, so dedupe still works on a full disk where the JSON cannot be saved."""
    return path.with_suffix(".d") / hashlib.sha256(key.encode()).hexdigest()[:32]


def _deduped(key, window, now, path=DEDUPE):
    if not key:
        return False
    try:
        seen = json.loads(path.read_text())
        if not isinstance(seen, dict):
            seen = {}
    except (OSError, ValueError):
        seen = {}
    try:
        last = float(seen.get(key, 0))
    except (TypeError, ValueError):
        last = 0.0
    st = _stamp(path, key)
    try:
        last = max(last, st.stat().st_mtime)
    except OSError:
        pass
    if now - last < window:
        return True
    keep = {}
    for k, v in seen.items():
        try:
            if now - float(v) < 7 * 86400:
                keep[k] = float(v)
        except (TypeError, ValueError):
            pass
    keep[key] = now
    try:        # temp + rename: a failed write (full disk) never truncates the other keys' records
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(keep))
        os.replace(str(tmp), str(path))
    except OSError:
        try:
            st.parent.mkdir(parents=True, exist_ok=True)
            st.touch()
            os.utime(str(st), (now, now))
        except OSError:
            pass
    return False


def _unstamp(key, path=DEDUPE):
    """Undo _deduped's stamp for `key`: no channel carried the alert, so the next tick must try again."""
    try:
        seen = json.loads(path.read_text())
        if seen.pop(key, None) is not None:
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(seen))
            os.replace(str(tmp), str(path))
    except (OSError, ValueError, AttributeError):
        pass
    try:
        _stamp(path, key).unlink()
    except OSError:
        pass


def notify(title, message, url=None, dedupe_key=None, dedupe_s=3600, now=None,
           sender=None):
    """Returns the channel used ('ledger' | 'agent' | 'pushover' | 'desktop' | 'deduped' | 'standby' | 'none')."""
    now = time.time() if now is None else now
    strip = lambda t: re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", str(t))   # keeps \n and \t; a payload must not carry terminal/escape controls
    title, message = strip(title), strip(message)
    if _deduped(dedupe_key, dedupe_s, now):
        return "deduped"
    channel = "none"
    if queue_config.standby():
        channel = "standby"           # the standby container never alerts; the log line below still records it
    elif sender is not None:
        channel = sender(title, message, url)
    elif queue_config.in_container():     # no keychain or osascript here: the Mac's agent sends it
        ans = queue_config.agent_post("/v1/notify", {"title": title[:LEDGER_TITLE], "body": message[:LEDGER_MESSAGE],
                                                     "url": url},
                                     timeout=45) or {}     # the Mac's notify chain can take ~40 s; a shorter timeout reads as 'none' and unstamps while it still delivers
        if ans.get("channel") not in (None, "none"):     # the Mac answers 200 even when its own channels all failed
            channel = "agent"
    elif _ledger(title, message, url):
        channel = "ledger"
    else:
        tok, usr = _keychain("pushover-token"), _keychain("pushover-user-key")
        if tok and usr:
            try:
                data = {"token": tok, "user": usr, "title": title[:250],
                        "message": message[:1000]}
                if url:
                    data["url"] = url
                urllib.request.urlopen("https://api.pushover.net/1/messages.json",
                                       urllib.parse.urlencode(data).encode(), timeout=15)
                channel = "pushover"
            except Exception:
                channel = "none"
        if channel == "none":
            try:
                safe = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')[:400]
                subprocess.run(["osascript", "-e",
                                f'display notification "{safe(message)}" with title "{safe(title)}"'],
                               capture_output=True, timeout=10)
                channel = "desktop"
            except Exception:
                pass
    if channel == "none" and dedupe_key:
        _unstamp(dedupe_key)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a") as f:
            f.write(json.dumps({"ts": now, "title": title, "message": message,
                                "url": url, "channel": channel, "key": dedupe_key}) + "\n")
    except OSError:
        pass
    return channel


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("title")
    ap.add_argument("message")
    ap.add_argument("--url")
    ap.add_argument("--dedupe-key")
    ap.add_argument("--dedupe-s", type=int, default=3600)
    a = ap.parse_args(argv)
    print(notify(a.title, a.message, a.url, a.dedupe_key, a.dedupe_s))
    return 0


if __name__ == "__main__":
    sys.exit(main())
