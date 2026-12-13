"""queue_remote_cli.wait_jobs: gate rows from /api/jobs, done_unconverged is a FAIL, needs_info ends the wait. Fake data only."""
import io, sys, unittest
from contextlib import redirect_stdout
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import queue_remote_cli as q


def run(jobs, results=()):
    def get(path):
        return {"jobs": list(jobs)} if path == "/api/jobs" else {"results": list(results)}
    q._get = get
    q.time.sleep = lambda s: None
    with redirect_stdout(io.StringIO()):
        return q.wait_jobs([j["id"] for j in jobs] or ["gate-x"], timeout=0, interval=0)


class T(unittest.TestCase):
    def test_done_unconverged_is_fail(self):
        self.assertEqual(run([{"id": "a", "status": "done_unconverged"}], [{"id": "a", "status": "done_unconverged"}]), 1)

    def test_needs_info_returns_4(self):
        self.assertEqual(run([{"id": "a", "status": "paused", "pause_reason": "needs_info"}]), 4)

    def test_vanished_gate_uses_parent_verdict(self):
        # hex gate id, label gate-<parent>: seen live once, then pruned; verdict is the parent's result record
        for verdict, want in (("pass", 0), ("fail", 1)):
            rows = [[{"id": "ab12", "label": "gate-cd34", "status": "running"}], []]
            def get(path, rows=rows):
                if path == "/api/jobs":
                    return {"jobs": rows.pop(0) if len(rows) > 1 else rows[0]}
                return {"results": [{"id": "cd34", "status": "done", "verdict": verdict}]}
            q._get = get
            q.time.sleep = lambda s: None
            with redirect_stdout(io.StringIO()):
                self.assertEqual(q.wait_jobs(["ab12"], timeout=0, interval=0), want)

    def test_gate_pending_review_parent_keeps_waiting(self):
        # parent record still pass-pending-review when the gate row is done: not a PASS yet; the next poll has the verdict
        res = [[{"id": "cd34", "status": "done", "verdict": "pass-pending-review"}], [{"id": "cd34", "status": "done", "verdict": "fail"}]]
        def get(path):
            if path == "/api/jobs":
                return {"jobs": [{"id": "ab12", "label": "gate-cd34", "status": "done"}]}
            return {"results": res.pop(0) if len(res) > 1 else res[0]}
        q._get = get
        q.time.sleep = lambda s: None
        with redirect_stdout(io.StringIO()):
            self.assertEqual(q.wait_jobs(["ab12"], timeout=0, interval=0), 1)

    def test_gate_never_merged_fails_after_bound(self):
        # a cancelled gate: row gone, parent stuck at pass-pending-review; the wait ends FAIL instead of hanging
        def get(path):
            if path == "/api/jobs":
                return {"jobs": [{"id": "ab12", "label": "gate-cd34", "status": "done"}]}
            return {"results": [{"id": "cd34", "status": "done", "verdict": "pass-pending-review"}]}
        q._get = get
        q.time.sleep = lambda s: None
        real, clock = q.time.time, [0.0]
        def tick():
            clock[0] += 100
            return clock[0]
        q.time.time = tick
        try:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(q.wait_jobs(["ab12"], timeout=0, interval=0), 1)
        finally:
            q.time.time = real


if __name__ == "__main__":
    unittest.main()
