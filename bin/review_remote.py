#!/usr/bin/env python3
"""review_remote.py OUT MODEL HOST LABEL [WAIT_S] -- review-diff.sh's path when the queue is remote (queue_config.queue_is_remote()).
Uploads OUT/task.json (its "diff" file ships as a tree), prints `job_id: <id>`; with WAIT_S it waits for the job and unpacks the
queue's work dir (report.md, run.json, skipped.json) into OUT, where review-post.py reads it. rc 0 submitted/fetched, 1 failed."""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import queue_config  # noqa: E402
import queue_remote as QR  # noqa: E402


def submit(out, model, host, label, num_ctx=32768):
    job = {"host": host, "task_kind": "review", "num_ctx": num_ctx, "model": model, "label": label}
    spec = json.loads((Path(out) / "task.json").read_text())
    for k in ("repo", "base"):   # a checkout on this machine is not on the queue
        spec.pop(k, None)
    (Path(out) / "task.json").write_text(json.dumps(spec, indent=2))
    base, headers = queue_config.queue_api()[0], queue_config.queue_api_headers()
    with tempfile.TemporaryDirectory(prefix="review-upload-") as td:
        pkg = Path(td) / "package.tar"
        QR.build_package(Path(out) / "task.json", job, "code-review-agent.py", pkg)
        return QR.upload(base, headers, pkg).get("id", "")


def fetch(out, job_id):
    """Unpack the result's work/ dir into out."""
    with tempfile.TemporaryDirectory(prefix="review-result-") as td:
        QR.fetch_result(queue_config.queue_api()[0], queue_config.queue_api_headers(), job_id, td)
        for p in (Path(td) / "work").glob("*"):
            if p.is_file():
                (Path(out) / p.name).write_bytes(p.read_bytes())


def main(argv):
    out, model, host, label = argv[:4]
    wait = int(argv[4]) if len(argv) > 4 else 0
    try:
        jid = submit(out, model, host, label)
        print("job_id: " + str(jid))
        if wait:
            import queue_remote_cli
            queue_remote_cli.wait_jobs([jid], timeout=wait)   # rc ignored: a failed job may still have left skipped.json
            fetch(out, jid)
    except (QR.RemoteError, OSError) as e:
        print("review_remote: " + str(e))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
