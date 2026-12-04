#!/usr/bin/env python3
"""Filter for `claude -p --output-format stream-json --verbose`: reads the stream on stdin.
  claude_api_stream.py RUN_ID RESULT_FILE
- The final {"type":"result",...} object is written, intact, to RESULT_FILE (what claude-api reads as before). With no
  result line (a crash) RESULT_FILE is left empty.
- From each assistant message it counts turns, tool uses and token usage, and at most every 15 s posts a numbers-only
  progress event through claude_api_report.py (fire and forget: it never blocks or fails the run). A timer thread
  also posts one at least every 60 s while no line arrives, so the queue can tell a quiet run from a lost one.
- After any internal error it logs one line to stderr, keeps reading stdin to EOF (so claude never dies of SIGPIPE)
  and exits 0.
- It never reads, keeps or sends a text field (message content, tool input, tool result, result text). Of an assistant
  message only the message id, the usage numbers and the *type* of each content block are looked at. The only text
  that leaves this file is the result object, written to RESULT_FILE.
Stdlib only."""
import json
import os
import subprocess
import sys
import threading
import time

INTERVAL_S = 15
HEARTBEAT_S = 60          # a progress event at least this often, even with no stream line
USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
REPORT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "claude_api_report.py")


def _int(v):
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and 0 <= v < 1e12 else 0


def post_progress(run_id, turns, tokens, tool_uses, elapsed_s, _spawned=[]):
    """Fire and forget: start the reporter and do not wait for it (finished ones are reaped on the next call)."""
    try:
        _spawned[:] = [p for p in _spawned if p.poll() is None]
        _spawned.append(subprocess.Popen(
            [sys.executable, REPORT, "progress", run_id, str(turns), str(tokens), str(tool_uses), str(elapsed_s)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True))
    except Exception:  # noqa: BLE001
        pass


def _write_result(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(json.dumps(obj))
    os.replace(tmp, path)


def process(lines, run_id, result_path, post=post_progress, clock=time.monotonic, heartbeat_s=HEARTBEAT_S):
    """Run the filter over an iterable of text lines. Returns the (turns, tokens, tool_uses) it counted."""
    open(result_path, "w").close()                 # empty unless a result line arrives
    t0 = clock()
    st = {"last": t0, "turns": 0, "tokens": 0, "tool_uses": 0}   # shared with the heartbeat thread, under lock
    lock = threading.Lock()
    stop = threading.Event()

    def beat():
        while not stop.wait(min(heartbeat_s, 1.0) if heartbeat_s > 0 else 0.05):
            with lock:
                now = clock()
                if now - st["last"] < heartbeat_s:
                    continue
                st["last"] = now
                snap = (st["turns"], st["tokens"], st["tool_uses"])
            post(run_id, snap[0], snap[1], snap[2], int(now - t0))

    threading.Thread(target=beat, daemon=True).start()
    try:
        seen = {}                                  # message id -> its usage numbers (a message may span lines)
        anon = 0
        turns = tool_uses = 0
        for line in lines:
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            kind = obj.get("type")
            if kind == "result":
                _write_result(result_path, obj)
                continue
            if kind != "assistant":
                continue
            msg = obj.get("message")
            if not isinstance(msg, dict):
                continue
            mid = msg.get("id")
            if not isinstance(mid, str):
                anon += 1
                mid = "anon-%d" % anon
            usage = msg.get("usage")
            nums = {k: _int(usage.get(k)) for k in USAGE_KEYS} if isinstance(usage, dict) else {}
            if mid not in seen:
                seen[mid] = {}
                turns += 1
            if nums:
                seen[mid] = nums
            content = msg.get("content")
            if isinstance(content, list):
                tool_uses += sum(1 for b in content if isinstance(b, dict) and b.get("type") == "tool_use")
            tokens = sum(sum(u.values()) for u in seen.values())
            with lock:
                st["turns"], st["tokens"], st["tool_uses"] = turns, tokens, tool_uses
                now = clock()
                due = now - st["last"] >= INTERVAL_S
                if due:
                    st["last"] = now
            if due:
                post(run_id, turns, tokens, tool_uses, int(now - t0))
        return turns, sum(sum(u.values()) for u in seen.values()), tool_uses
    finally:
        stop.set()


def _drain(stream):
    """Read the stream to EOF and throw it away, so the writer (claude) never gets SIGPIPE."""
    try:
        while True:
            if not stream.buffer.read(65536):
                return
    except Exception:  # noqa: BLE001
        pass


def main(argv):
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 0
    try:
        sys.stdin.reconfigure(errors="replace")
    except Exception:  # noqa: BLE001
        pass
    try:
        process(sys.stdin, argv[0], argv[1])
    except Exception as e:  # noqa: BLE001 -- the filter never fails the run, and never stops reading
        print("claude_api_stream: %s; draining the rest of the stream" % type(e).__name__, file=sys.stderr)
        _drain(sys.stdin)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
