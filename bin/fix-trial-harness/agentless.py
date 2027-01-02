#!/usr/bin/env python3
"""Setup H, agentless-lite: no agent loop. One prompt (the brief, plus the repo files it names) to the lane, SAMPLES answers
of SEARCH/REPLACE edits at varied temperature; each one is applied to the copy, the frozen check ($CHECK) runs, and the first
that passes (and, with $REGRESS, names no failure the untouched copy did not) stays; every other sample is undone.
Basis: Agentless (arXiv 2407.01489): sampling plus test selection lifts weak models; our frozen check is the judge.
Env (from run-agentless.sh / lib.sh): WT OUT BRIEF LANE_URL LANE_TOKEN MODEL CHECK [REGRESS] [SAMPLES]. cwd = the check's dir.
Prints DONE:/DIAGNOSIS: on stderr (harness.log). Writes $OUT/samples.jsonl and $OUT/.n ("samples checks")."""
import difflib, json, os, re, subprocess, sys, time, urllib.request
from collections import Counter
from pathlib import Path

WT, OUT, CHECK, REGRESS = Path(os.environ["WT"]), Path(os.environ["OUT"]), os.environ["CHECK"], os.environ.get("REGRESS", "")
SAMPLES = int(os.environ.get("SAMPLES") or 4)     # c7-H: ~3.5 lane minutes a sample with a 1500-line file in the prompt
TEMPS = [0.7] + [1.0] * 31      # low temperature looped gemma on one block until max_tokens (c7, sample 1 at 0.2)
# ASK_CAP: Ingen's relay refuses a request over 16000 tokens, counted as 3.5 bytes each with the JSON around it. Longer ones crashed its
# provider (Metal), and no other machine serves this model.
FILE_CAP, ASK_CAP = 20000, 50000
RETRY = 4000 if os.environ.get("LOCATE") else 0      # setup L: kept free for what the next try is told about the last one
SRC = re.compile(r"\.(?:[cm]?[jt]sx?|py|go|rs|cs|java|rb|sql|prisma)$")
FAIL_KEY = re.compile(r"^\s*not ok \d+ - (.+?)(?: # .*)?$|^FAILED (\S+)|^(\S+)\(\d+,\d+\): error (TS\d+: .*)$", re.M)
BLOCK = re.compile(r"^<<<<<<< SEARCH\n(.*?)^=======\n(.*?)^>>>>>>> REPLACE", re.M | re.S)
PATH = re.compile(r"[\w./\[\]@+-]+\.\w+")
FORMAT = """
Answer with the code change only, as one or more SEARCH/REPLACE blocks, each exactly like this:

path/from/repo/root.ts
<<<<<<< SEARCH
the exact current lines (copied character for character, enough of them to be unique)
=======
the new lines
>>>>>>> REPLACE

Edit only files marked editable. Then end with one line `DONE: <root cause in one sentence>`.
If no source change can fix it, give no blocks and end with `DIAGNOSIS: <cause>`.
"""


def ro_set():
    p = os.environ.get("RO_LIST")
    return {ln.strip() for ln in open(p)} if p and os.path.exists(p) else set()


def pick_files(text, ro, first=()):
    """Repo files the brief names (the diff header, the log, the check command), editable code first, then the frozen tests.
    first: files the locate step named, put ahead of everything else."""
    files = subprocess.run(["git", "-C", str(WT), "ls-files"], capture_output=True, text=True).stdout.split("\n")
    named = [f for f in files if f and SRC.search(f) and f in text]
    named = [f for f in named if not any(f != g and g.endswith("/" + f) for g in named)]
    # the source a named test covers (lib/x.test.ts -> lib/x.ts, test_x.py -> x.py): the brief often names only the test (oos-4959)
    subject = {re.sub(r"\.test(\.\w+)$", r"\1", f): f for f in named if ".test." in f}
    subject.update({re.sub(r"(^|/)test_", r"\1", f): f for f in named if "test_" in f})
    named += [f for f in files if f in subject and f not in named]
    order = sorted(named, key=lambda f: (f in ro, -text.count(subject.get(f, f))))
    order = [*first, *(f for f in order if f not in first)]
    out, used, room = [], 0, ASK_CAP - len(text) - len(FORMAT) - RETRY
    tests = "".join((WT / f).read_text(errors="replace") for f in order if f in ro)
    for f in order:
        # the file to fix is shown whole when it fits: cut to FILE_CAP, qwen had to guess the very lines to change (49593702915, 0 of 7)
        body = excerpt((WT / f).read_text(errors="replace"), text + tests, max(FILE_CAP, room - used) if f in first else FILE_CAP)
        if used + len(body) > room:
            continue
        out.append((f, body)); used += len(body)
    return out


def note(text):
    """One line for the queue page's job log. The run never depends on it."""
    print(text, file=sys.stderr, flush=True)
    try:
        urllib.request.urlopen(urllib.request.Request(os.environ["LANE_URL"].rstrip("/").removesuffix("/v1") + "/note", method="POST",
                               headers={"Authorization": "Bearer " + os.environ["LANE_TOKEN"]}, data=text[:300].encode()), timeout=5).close()
    except Exception:  # noqa: BLE001 - an older runner has no /note
        pass


def ask(prompt, temp, step="asking the model"):
    # 32k: nemotron reasons past 16k tokens on c7 and stops with no answer (finish "length"); gemma and qwen stop far sooner
    req = urllib.request.Request(os.environ["LANE_URL"].rstrip("/") + "/chat/completions", method="POST",
                                 headers={"Authorization": "Bearer " + os.environ["LANE_TOKEN"], "Content-Type": "application/json", "X-Step": step},
                                 data=json.dumps({"model": os.environ["MODEL"], "temperature": temp, "top_p": 0.95, "max_tokens": 32768,
                                                  "messages": [{"role": "user", "content": prompt}]}).encode())
    for i in range(12):                      # Darkbloom 502/503 capacity spells: back off, about 10 minutes in all
        try:
            ch = json.load(urllib.request.urlopen(req, timeout=900))["choices"][0]
            break
        except Exception as e:  # noqa: BLE001 - any lane error gets the same retry, but a request it calls wrong stays wrong
            err = e
            if getattr(e, "code", 0) in (400, 413, 422):
                raise SystemExit(f"lane error: {e} {e.read()[:300].decode(errors='replace')}")
            time.sleep(min(10 * 2 ** i, 60))
    else:
        raise SystemExit(f"lane error: {err}")
    m = ch.get("message") or {}
    # nemotron (c7-H): an empty answer, the whole reply in the reasoning field, when its think block never closes
    return (m.get("content") or "").strip() or m.get("reasoning_content") or m.get("reasoning") or "", ch.get("finish_reason")


def excerpt(body, text, cap=FILE_CAP):
    """A file too long for the prompt: the lines around the names `text` uses, rarest in the file first, the gaps marked."""
    if len(body) <= cap:
        return body
    lines, want = body.split("\n"), set(re.findall(r"[A-Za-z_]\w{4,}", text))
    uses = {}
    for i, ln in enumerate(lines):
        for w in want & set(re.findall(r"\w+", ln)):
            uses.setdefault(w, []).append(i)
    keep, size = set(range(min(12, len(lines)))), 0
    for w in sorted(uses, key=lambda w: (len(uses[w]), w)):
        for i in uses[w]:
            new = [j for j in range(max(0, i - 15), min(len(lines), i + 30)) if j not in keep]
            n = sum(len(lines[j]) + 1 for j in new)
            if size + n <= cap:
                keep.update(new); size += n
    out, last = [], -1
    for i in sorted(keep):
        if i != last + 1:
            out.append("... (lines left out) ...")
        out.append(lines[i]); last = i
    return "\n".join(out)


def imports(start, files):
    """The repository files `start` import, nearest first, as far as the imports go."""
    have, seen, queue = set(files), list(start), list(start)
    for f in queue:
        for m in re.findall(r"""(?:from|import|require\()\s*\(?['"]((?:\.|@/)[^'"]+)['"]""", (WT / f).read_text(errors="replace")):
            p = m[2:] if m.startswith("@/") else os.path.normpath(os.path.join(os.path.dirname(f), m))
            hit = next((c for c in (p, p + ".ts", p + ".tsx", p + ".js", p + ".mjs", p + "/index.ts") if c in have), None)
            if hit and hit not in seen:
                seen.append(hit); queue.append(hit)
    return seen[len(start):]


def locate(brief, ro):
    """Setup L's first step: one question, which files have to change. H passed 20 of 20 runs (qwen3.6) when the file to fix was
    in the prompt and 0 of 11 when nothing in the log or diff named it."""
    files = [f for f in subprocess.run(["git", "-C", str(WT), "ls-files"], capture_output=True, text=True).stdout.split("\n") if SRC.search(f)]
    src = [f for f in files if f not in ro]
    tests = "".join(f"\n{f}:\n```\n{excerpt((WT / f).read_text(errors='replace'), brief, 12000)}\n```\n" for f in files if f in ro and f in brief + CHECK)[:14000]
    # a repository's whole file list does not fit: what the failing tests import first, then the paths that share words with the failure
    reach = imports([f for f in files if f in ro and f in brief + CHECK and ".test." in f], files)
    said = set(re.findall(r"[a-z]{3,}", re.sub(r"([a-z])([A-Z])", r"\1 \2", brief + tests).lower()))
    near = lambda f: -len(said & set(re.findall(r"[a-z]{3,}", re.sub(r"([a-z])([A-Z])", r"\1 \2", f).lower())) - {"lib", "app", "src", "test", "tsx"})  # noqa: E731
    shown, room = [], ASK_CAP - len(brief) - len(tests) - 1500
    for f in [*(f for f in reach if f in src), *(f for f in sorted(src, key=near) if f not in reach)]:
        if (room := room - len(f) - 1) < 0:
            break
        shown.append(f)
    ans, _ = ask(brief + "\nThe failing tests named above:\n" + tests + "\nSource files in the repository:\n" + "\n".join(shown)
                 + "\n\nDo not fix anything yet, whatever the text above says. Work out which source file has to change, which is often not one the log "
                   "names: follow what the failing test calls. Reply with JSON only: "
                   '{"cause": "<one sentence>", "files": ["<most likely path>", "<next>", "<next>"]}', TEMPS[0], "finding the file to change")
    m = re.search(r'"files"\s*:\s*\[(.*?)\]', ans, re.S)
    return [f for f in dict.fromkeys(PATH.findall(m.group(1) if m else ans)) if f in src][:3], ans


def blocks(text):
    """[(file, search, replace)]: the file is the path on one of the 3 lines above the block (fences and ** stripped), else the
    previous block's (a run of blocks under one file name). No-op blocks (search == replace) are dropped, and so is an earlier
    block of the same file that shares a non-trivial SEARCH line with a later one."""
    out, fname = [], None
    for m in BLOCK.finditer(text):
        for ln in reversed(text[:m.start()].rstrip("\n").split("\n")[-3:]):
            ln = ln.strip().strip("`*").strip()
            if ln.startswith(">>>>>>>"):
                break
            if PATH.fullmatch(ln):
                fname = ln.removeprefix("a/").removeprefix("b/").removeprefix("./")
                break
        if m.group(1) != m.group(2):
            # a later block over the same lines is the model's second thought (c7 sample 2 restated its edit 3 times):
            # it replaces the earlier one instead of failing to find text the earlier one already changed
            sig = {ln.strip() for ln in m.group(1).splitlines() if len(ln.strip()) >= 8}
            out = [b for b in out if b[0] != fname or not sig & {ln.strip() for ln in b[1].splitlines()}]
            out.append((fname, m.group(1), m.group(2)))
    return out


def apply(text, ro):
    """Apply every block; -> ({file: original text}, None) or (originals so far, reason). A block whose SEARCH text is not
    found exactly gets one retry with trailing whitespace ignored."""
    orig = {}
    bl = blocks(text)
    if not bl:
        return orig, "no edit blocks"
    for f, old, new in bl:
        if not f:
            return orig, "a block names no file"
        p = WT / f
        if f in ro:
            return orig, f"edits a frozen file {f}"
        cur = p.read_text() if p.exists() else ""
        orig.setdefault(f, cur if p.exists() else None)
        if not old.strip():
            if p.exists():
                return orig, f"empty SEARCH for existing {f}"
            p.parent.mkdir(parents=True, exist_ok=True); p.write_text(new); continue
        if old in cur:
            p.write_text(cur.replace(old, new, 1)); continue
        strip = lambda s: "\n".join(ln.rstrip() for ln in s.split("\n"))
        if strip(old) in strip(cur):
            p.write_text(strip(cur).replace(strip(old), strip(new), 1)); continue
        return orig, f"SEARCH text not found in {f}"
    return orig, None


def undo(orig):
    for f, body in orig.items():
        p = WT / f
        if body is None:
            p.unlink(missing_ok=True)
        else:
            p.write_text(body)


def lesson(ans, why, out):
    """Setup L: what the next try is told about the one that just failed (its edits are undone already)."""
    note = f"\n\nAn earlier try failed: {why}."
    edits = blocks(ans)
    if "SEARCH text not found" in why:
        for f, old, _ in edits:
            cur = (WT / f).read_text().split("\n") if f and (WT / f).exists() else []
            if cur and old not in "\n".join(cur):
                want = max(old.split("\n"), key=len).strip()
                i = max(range(len(cur)), key=lambda i: difflib.SequenceMatcher(None, cur[i].strip(), want).ratio())
                return (note + f" {f} really reads, around the closest line:\n```\n" + "\n".join(cur[max(0, i - 12):i + 20]))[:RETRY - 60] + "\n```\nCopy the SEARCH lines from the file."
    elif edits:
        m = FAIL_KEY.search(out)
        said = "\n".join(f"{f}:\n- {old.strip()}\n+ {new.strip()}" for f, old, new in edits)[:1500]
        return note + f" It made this change:\n{said}\nand the command then printed:\n" + out[m.start() if m else -1800:][:1800] + "\nDo something different; the cause may be in another file."
    return note + " Keep the reasoning short and give the blocks."


def run(cmd):
    p = subprocess.run(["timeout", "1500", "bash", "-c", cmd], capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr


def keys(log):
    return {re.sub(r"/\S*?/(?:wt|base|post)/", "", " ".join(g for g in m.groups() if g)) for m in FAIL_KEY.finditer(log)}


def regress_new(base_file):
    """Setup G's test command tail: rc 1 and the new failures when REGRESS fails tests the untouched copy passed (the
    base's own failures, saved in base_file before aider starts, never count); rc 0 otherwise."""
    rc, out = run(REGRESS)
    new = sorted(keys(out) - set(Path(base_file).read_text().split("\n"))) if rc else []
    lines = out.splitlines()
    for k in new[:5]:       # each failure's own lines, not the suite's tail (c7-G: 3600 "ok" lines, and gemma read it as a pass)
        i = next((i for i, ln in enumerate(lines) if k.split("::")[-1] in ln and re.search(r"not ok|FAILED|error", ln)), None)
        if i is not None:
            print("\n".join(lines[i:i + 25]))
    if new:                 # last, so it is what the model reads after the check's passing output
        print(f"\nFAILED: your edit makes {len(new)} other test(s) fail that passed before it:\n" + "\n".join(new[:20])
              + "\nThe task is not done until these pass too: change the code so the failing command and these tests all pass.")
    return 1 if new else 0


def main():
    if sys.argv[1:2] == ["--regress-base"]:            # setup G: the untouched copy's failing regress tests, one a line
        print("\n".join(sorted(keys(run(REGRESS)[1]))) if REGRESS else "")
        return
    if sys.argv[1:2] == ["--regress-new"]:
        sys.exit(regress_new(sys.argv[2]) if REGRESS else 0)
    ro = ro_set()
    brief = Path(os.environ["BRIEF"]).read_text()
    if os.environ.get("LOCATE") and not sys.argv[1:] and not FAIL_KEY.search(brief):      # no log, or one that shows no failure
        out = run(CHECK)[1]
        m = FAIL_KEY.search(out)
        brief += "\nThe failing command prints now:\n```\n" + out[m.start() if m else -4000:][:4000] + "\n```\n"
    first, why_first = locate(brief, ro) if os.environ.get("LOCATE") and not sys.argv[1:] else ([], "")
    files = pick_files(brief + "\n" + CHECK, ro, first)
    if sys.argv[1:] in (["--files"], ["--read"]):      # setup G (aider) adds the same files up front: editable, or read-only
        print("\n".join(f for f, _ in files if (f in ro) == (sys.argv[1] == "--read")))
        return
    prompt = brief + "\nThe repository files named above, as they are now:\n" + "".join(
        f"\n{f} ({'read-only' if f in ro else 'editable'}):\n```\n{b}\n```\n" for f, b in files) + FORMAT
    (OUT / "prompt.md").write_text(prompt)
    log, seen, finals, checks, base_reg = open(OUT / "samples.jsonl", "a"), set(), [], 0, None
    if why_first:
        log.write(json.dumps({"locate": first, "answer": why_first[-3000:]}) + "\n")
        note(f"locate: {first}")
    n, told = 0, ""
    for n in range(1, SAMPLES + 1):
        ans, fin = ask(prompt + told, TEMPS[n - 1], f"writing a fix, try {n} of {SAMPLES}")
        out = ""
        rec = {"sample": n, "temp": TEMPS[n - 1], "finish": fin, "answer": ans[-6000:]}
        finals += re.findall(r"(?:DONE:|DIAGNOSIS:)[^\n]{0,400}", ans)[-1:]
        key = json.dumps(blocks(ans))
        orig, why = apply(ans, ro) if key not in seen else ({}, "same edits as an earlier sample")
        seen.add(key)
        if not why:
            checks += 1
            note(f"try {n}: edited {', '.join(orig) or 'nothing'}, running the failing check")
            rc, out = run(CHECK)
            rec.update(check_rc=rc, check_tail=out[-1500:])
            if rc == 0 and REGRESS:
                if base_reg is None:            # the untouched copy's failures, once, only when a sample got this far
                    saved = {f: (WT / f).read_text() if (WT / f).exists() else None for f in orig}
                    undo(orig); base_reg = keys(run(REGRESS)[1]); undo(saved)
                note(f"try {n}: the check passes now, running the other tests")
                rrc, rout = run(REGRESS)
                new = sorted(keys(rout) - base_reg) if rrc else []
                rec.update(regress_rc=rrc, regress_new=new[:20])
                why, out = (f"breaks other tests: {new[:3]}", rout) if new else (None, out)
            elif rc:
                why = f"check still fails (rc {rc})"
        rec["why"] = why
        log.write(json.dumps(rec) + "\n"); log.flush()
        note(f"sample {n} t={TEMPS[n - 1]}: {why or 'PASS'}")
        if not why:
            print(next((x for x in re.findall(r"DONE:[^\n]{0,400}", ans)[-1:]), "DONE: (sample gave no summary)"), file=sys.stderr)
            break
        undo(orig)
        told = lesson(ans, why, out) if RETRY else ""
    else:
        diag = [x for x in finals if x.startswith("DIAGNOSIS:")]
        if len(diag) * 2 >= max(1, n):
            print(Counter(diag).most_common(1)[0][0], file=sys.stderr)
    (OUT / ".n").write_text(f"{n} {checks}")


if __name__ == "__main__":
    main()
