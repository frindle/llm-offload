"""The queue API's read handlers must not take the daemon's state flock (they hold one of 48 request slots while they wait)."""
import re
from pathlib import Path

SRC = (Path(__file__).parent / "ollama-queue-api.py").read_text()


def _body(name):
    m = re.search(r"\n    def %s\(.*?(?=\n    def |\n[A-Za-z_])" % name, SRC, re.S)
    assert m, name
    return m.group(0)


def test_read_handlers_take_no_flock():
    for fn in ("_state", "_build_jobs_payload", "_livelog", "_job_result", "_kill"):
        assert "_Locked()" not in _body(fn), fn
        assert "read_only()" in _body(fn), fn


def test_write_handlers_keep_the_flock():
    assert SRC.count("with q._Locked()") >= 3
