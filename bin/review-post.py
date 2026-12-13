#!/usr/bin/env python3
"""review-post.py OUTDIR OWNER/REPO PR SHA -- post a finished local review to a PR.

One summary comment (edited in place on a re-run, found by its marker) and one commit status
'local-review'. Informational: it never approves, and nothing should list it as a required check.
success only on PASS / PASS WITH CAVEATS with no high finding; UNPROVEN or a high caveat is pending
(a review that did not look is not a pass); FAIL is failure. Reads run.json, not report.md."""
import json, os, subprocess, sys
from pathlib import Path

MARK = "<!-- local-review -->"


def gh(*a, stdin=None):
    r = subprocess.run(["gh", *a], input=stdin, capture_output=True, text=True, timeout=60)
    if r.returncode:
        sys.exit(f"gh {' '.join(a[:2])} failed: {r.stderr.strip()[:300]}")
    return r.stdout


def own_marker_query(login: str) -> str:
    """jq: id of the first marker comment written by the review bot itself (anyone can paste the marker)."""
    return (f'[.[] | select(.user.login == {json.dumps(login)}) | select(.body | startswith("{MARK}")) | .id][0] // empty')


def state_for(run: dict) -> str:
    v = str(run.get("verdict") or "")
    high = any(f.get("severity") == "high" and f.get("verdict") in ("REAL_DEFECT", "UNSURE")
               for f in run.get("findings") or [])
    if v == "FAIL":
        return "failure"
    return "success" if v in ("PASS", "PASS WITH CAVEATS") and not high else "pending"


def comment_body(run: dict) -> str:
    rows = [f for f in run.get("findings") or [] if f.get("verdict") in ("REAL_DEFECT", "UNSURE")]
    rows.sort(key=lambda f: ({"high": 0, "medium": 1, "low": 2}.get(f.get("severity"), 1), f.get("verdict") != "REAL_DEFECT"))
    out = [MARK, f"**Local review: {run.get('verdict')}** ({run.get('model')})", "", f"_{run.get('verdict_reason')}_", ""]
    for f in rows[:10]:
        tag = "" if f.get("verdict") == "REAL_DEFECT" else " (unsettled)"
        out.append(f"- `{f.get('anchor')}` {str(f.get('severity')).upper()}{tag}: "
                   f"{(f.get('claim') or '').replace(chr(10), ' ')[:200]}")
    out += ["", "Informational only: a small local model wrote this, it can be wrong, and it approves nothing."]
    return "\n".join(out)


def main() -> int:
    outdir, repo, pr, sha = sys.argv[1:5]
    run = json.loads((Path(outdir) / "run.json").read_text())
    body = comment_body(run)
    # the bot's login: REVIEW_BOT_LOGIN, else the identity of the token gh is using
    login = os.environ.get("REVIEW_BOT_LOGIN") or gh("api", "user", "-q", ".login").strip()
    found = gh("api", "--paginate", f"repos/{repo}/issues/{pr}/comments", "-q",
               own_marker_query(login)).strip().splitlines()
    if found:
        gh("api", "-X", "PATCH", f"repos/{repo}/issues/comments/{found[0]}", "-f", f"body={body}")
    else:
        gh("api", f"repos/{repo}/issues/{pr}/comments", "-f", f"body={body}")
    st = state_for(run)
    gh("api", f"repos/{repo}/statuses/{sha}", "-f", f"state={st}", "-f", "context=local-review",
       "-f", f"description={str(run.get('verdict'))[:60]}: {str(run.get('verdict_reason'))[:70]}")
    print(f"posted local-review {st}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
