import importlib.util
import json
import os
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("prompt_eval", HERE / "prompt-eval.py")
PE = importlib.util.module_from_spec(spec)
spec.loader.exec_module(PE)


def job(base, name, task, result, age):
    d = base / name
    d.mkdir(parents=True)
    (d / "task.json").write_text(json.dumps(task))
    (d / "result.json").write_text(json.dumps(result))
    t = time.time() - age
    os.utime(d / "result.json", (t, t))


def fixture(tmp):
    base = tmp / "prompt-jobs"
    ok = lambda r: {"ok": True, "result": r}  # noqa: E731
    job(base, "j1", {"system": "s", "text": "SECRETPROMPT1"}, ok({"city": "Paris", "n": 3, "tags": ["x"]}), 10)
    job(base, "j2", {"system": "s", "text": "SECRETPROMPT2"}, ok({"city": "Rome", "n": 4}), 20)
    job(base, "img", {"system": "s", "text": "t", "images": [{"mime": "image/png", "b64": "AA"}]}, ok({"a": 1}), 5)
    job(base, "bad", {"system": "s", "text": "t"}, {"ok": False, "result": None, "error": "E_NOT_JSON"}, 1)
    return base


def test_pick_skips_image_and_failed_and_orders_newest(tmp_path):
    jobs = PE.pick_jobs(fixture(tmp_path), 10)
    assert [t["text"] for t, _ in jobs] == ["SECRETPROMPT1", "SECRETPROMPT2"]
    assert len(PE.pick_jobs(fixture(tmp_path / "b"), 1)) == 1


def test_scoring_math(tmp_path):
    jobs = PE.pick_jobs(fixture(tmp_path), 10)
    answers = iter(['{"city": "PARIS", "n": 9, "tags": 1, "extra": 1}', "not json at all"])
    res = PE.evaluate(jobs, "m:1", lambda sy, us, mt: next(answers), lambda raw: json.loads(raw) if raw.startswith("{") else None, "")
    assert (res["n"], res["json_ok"], res["keys_ok"]) == (2, 0.5, 0.5)
    assert res["agree"] == 0.5      # city matches (case-insensitive), n does not; tags is not scalar
    assert res["errors"] == {"not_json": 1} and res["qualifies"] is False


def test_all_good_qualifies_and_lane_error_kind(tmp_path):
    jobs = PE.pick_jobs(fixture(tmp_path), 10)
    good = lambda sy, us, mt: json.dumps({"city": "x", "n": 1, "tags": []})  # noqa: E731
    assert PE.evaluate(jobs, "m", good, json.loads, "")["qualifies"] is True

    def boom(sy, us, mt):
        raise OSError("SECRETPROMPT1 down")
    res = PE.evaluate(jobs, "m", boom, json.loads, "")
    assert res["errors"] == {"lane:OSError": 2} and res["json_ok"] == 0.0


def test_output_has_nothing_private(tmp_path, monkeypatch, capsys):
    base = fixture(tmp_path)
    import prompt_jobs
    monkeypatch.setattr(prompt_jobs, "base_dir", lambda: base)
    out = tmp_path / "out" / "r.json"
    chat = lambda sy, us, mt: '{"city": "Paris", "n": 3, "tags": ["x"]}'  # noqa: E731
    assert PE.main(["--model", "m:1", "--host", "http://x", "--out", str(out)], chat=chat) == 0
    blob = out.read_text() + capsys.readouterr().out
    for s in ("SECRETPROMPT", "Paris", "Rome", "city", "tags", "j1", "j2"):
        assert s not in blob
    d = json.loads(out.read_text())
    assert d["model"] == "m:1" and d["n"] == 2 and d["qualifies"] is True
    assert sorted(d) == ["agree", "errors", "json_ok", "keys_ok", "model", "n", "p50_s", "p95_s", "qualifies"]
    assert not list(base.rglob("*.tmp")) and len(list(base.iterdir())) == 4   # job dirs untouched
