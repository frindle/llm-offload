#!/usr/bin/env python3
"""The runner's --self-test must see its own fake endpoint, not the queue container's real Darkbloom key
(settings file, Mac status service, DARKBLOOM_* variables): python3 ~/bin/test_mini_selftest_env.py"""
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def main():
    with tempfile.TemporaryDirectory() as d:
        Path(d, "settings.env").write_text("DARKBLOOM_API_KEY=REAL-KEY\nDARKBLOOM_BASE_URL=http://203.0.113.193:8000\n")
        Path(d, "local.json").write_text(json.dumps({"base_url": "http://127.0.0.1:9", "api_key": "FAKE-KEY"}))
        os.environ.update(QUEUE_ENV_FILE=str(Path(d, "settings.env")), QUEUE_AGENT_URL="http://127.0.0.1:9", DARKBLOOM_API_KEY="REAL-KEY",
                          DARKBLOOM_BASE_URL="http://203.0.113.193:8000", DARKBLOOM_LANE_FROM_ENV="1", DARKBLOOM_LOCAL_JSON=str(Path(d, "local.json")))
        sp = importlib.util.spec_from_file_location("mswe", HERE / "mini-swe-runner.py")
        m = importlib.util.module_from_spec(sp)
        sp.loader.exec_module(m)
        assert m._read_local()["api_key"] == "REAL-KEY", "precondition: the container env overrides local.json"
        m._self_test_isolate_endpoint()
        rec = m._read_local()
        assert rec["api_key"] == "FAKE-KEY" and rec["base_url"] == "http://127.0.0.1:9", rec
    print("ok   self-test endpoint isolated from the container's Darkbloom settings")


if __name__ == "__main__":
    sys.exit(main())
