"""build_run_tar ships the job's spec from mini-runs/ as _queue/spec.json; localize points task_file at it."""
import json, sys, tarfile, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import queue_upload


def test_run_tar_ships_outside_spec():
    with tempfile.TemporaryDirectory() as d:
        base = Path(d)
        work = base / "mini-work" / "job-1" / "work"
        work.mkdir(parents=True)
        (work / "a.txt").write_text("x")
        spec = base / "mini-runs" / "job" / "spec.json"
        spec.parent.mkdir(parents=True)
        spec.write_text(json.dumps({"mode": "auto"}))
        out = base / "r.tgz"
        names = queue_upload.build_run_tar({"id": "j1", "cwd": str(work), "task_file": str(spec)}, str(out), str(base / "mini-work"))
        assert "_queue/spec.json" in names
        with tarfile.open(out) as tf:
            assert json.loads(tf.extractfile("_queue/spec.json").read()) == {"mode": "auto"}
        # a task_file outside mini-runs is never shipped
        other = base / "elsewhere.json"
        other.write_text("{}")
        names = queue_upload.build_run_tar({"id": "j1", "cwd": str(work), "task_file": str(other)}, str(out), str(base / "mini-work"))
        assert "_queue/spec.json" not in names


if __name__ == "__main__":
    test_run_tar_ships_outside_spec()
    print("ok")
