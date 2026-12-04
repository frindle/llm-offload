#!/usr/bin/env python3
"""Synthetic: the Providers page (src/providers.py) and its routes in ollama-queue-api.py. No network, fake names only.
Run: python3 tests/test-providers.py   (or pytest)"""
import json, os, re, sys
from pathlib import Path

SRC = Path(os.environ.get("DASHBOARD_SRC") or Path(__file__).resolve().parent.parent / "src")
sys.path.insert(0, str(SRC))
import providers  # noqa: E402

SENTINEL = "sk-ant-SENTINEL"
HOST = {"name": "host-a", "url": "http://192.0.2.134:11434", "models": [{"name": "m1", "size_gb": 4.0}],
        "used_gb": 4.0, "total_gb": 16.0, "up": True}
DARK = {"key_set": True, "key_from": "env", "base_set": True, "base_url": "http://192.0.2.27:8000",
        "status": {"daemon_running": True}, "lane_hosts": ["http://127.0.0.1:8000"], "host": None}
PAID = {"code_present": True, "key_present": True, "apps": ["app-a"], "model": "model-x", "shadow": "",
        "caps": [1.0, 10.0], "burn": {"day_usd": 0.1, "month_usd": 1.0, "calls_today": 1, "calls_month": 3,
                                       "month_usd_by_model": {"model-x": 1.0}}}
CALLS = {"month": {"calls": 2, "spent_usd": 1.5, "cap_usd": 50}, "today": {"calls": 1, "cost_usd": 0.5}, "running": []}


def src(**over):
    d = {"hosts": {"hosts": [HOST]}, "darkbloom": DARK, "paid": PAID, "api_calls": CALLS}
    d.update(over)
    return {k: (lambda v=v: v) for k, v in d.items()}


def get(sources, pid):
    r = providers.build(sources, 1.0)
    assert r["ok"] and r["now"] == 1.0 and [p["id"] for p in r["providers"]] == list(providers.IDS)
    return next(p for p in r["providers"] if p["id"] == pid)


def test_local_rules():
    down = dict(HOST, name="host-b", up=False)
    assert get(src(), "local")["status"] == "ready"
    assert get(src(hosts={"hosts": [HOST, down]}), "local")["status"] == "partial"
    assert get(src(hosts={"hosts": [down]}), "local")["status"] in ("partial", "off")
    assert get(src(hosts={"hosts": []}), "local")["status"] == "off"


def test_darkbloom_rules():
    assert get(src(), "darkbloom")["status"] == "ready"
    assert get(src(darkbloom=dict(DARK, key_set=False)), "darkbloom")["status"] == "off"
    assert get(src(darkbloom=dict(DARK, base_set=False)), "darkbloom")["status"] != "ready"
    assert get(src(darkbloom=dict(DARK, status={"daemon_running": False})), "darkbloom")["status"] != "ready"


def test_paid_rules():
    assert get(src(), "paid")["status"] == "ready"
    p = get(src(paid=dict(PAID, key_present=False)), "paid")
    assert p["status"] == "off" and p["why"] == "no key set"
    p = get(src(paid=dict(PAID, apps=[])), "paid")
    assert p["status"] == "partial" and p["why"] == "no apps allowed"
    p = get(src(paid={"code_present": False}), "paid")
    assert p["status"] == "off" and "not in this image" in p["why"]


def test_api_calls_rules():
    assert get(src(), "api_calls")["status"] == "ready"
    assert get(src(api_calls={"month": {"calls": 0}, "today": {}, "running": []}), "api_calls")["status"] == "off"


def test_raising_source_isolated():
    s = src()

    def boom():
        raise ValueError("secret " + SENTINEL)
    s["darkbloom"] = boom
    r = providers.build(s, 1.0)
    d = next(p for p in r["providers"] if p["id"] == "darkbloom")
    assert d["status"] == "error" and d["why"] == "ValueError" and SENTINEL not in json.dumps(r)
    assert [p["status"] for p in r["providers"] if p["id"] != "darkbloom"] == ["ready", "ready", "ready"]


def test_no_secret_in_output():
    leaky = dict(DARK, key_set=SENTINEL, api_key=SENTINEL, key=SENTINEL, token=SENTINEL,
                 base_url="http://user:%s@192.0.2.27:8000" % SENTINEL)
    leaky_paid = dict(PAID, key_present=SENTINEL, api_key=SENTINEL, key=SENTINEL, password=SENTINEL)
    out = json.dumps(providers.build(src(darkbloom=leaky, paid=leaky_paid, hosts={"hosts": [dict(HOST, token=SENTINEL)]}), 1.0))
    assert SENTINEL not in out
    assert SENTINEL not in providers.PAGE_HTML


def test_page_html():
    h = providers.PAGE_HTML
    assert "/api/providers" in h
    for pid in providers.IDS:
        assert re.search(r"\b%s\s*:" % pid, h), pid
    assert "<script src" not in h and "<link href" not in h and "<link rel" not in h


def test_api_routes_source():
    t = (SRC / "ollama-queue-api.py").read_text()
    assert '"/providers"' in t and '"/api/providers"' in t
    assert 'href="/providers"' in t
    assert "providers.PAGE_HTML" in t


if __name__ == "__main__":
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("ok  ", name)
            except Exception as e:  # noqa: BLE001
                fails += 1
                print("FAIL", name, type(e).__name__, e)
    sys.exit(1 if fails else 0)
