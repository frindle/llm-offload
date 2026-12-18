#!/usr/bin/env python3
"""Mutation check of the review-fix mode: copy this folder's top-level files and mini_ext/ to a scratch dir, break one thing, run the
tests named for that mutant there; every mutant must make them fail. Mutants run in parallel (--jobs N, default 6).
Round 1 (M): the guard choice and refusals, against test_mini_review_fix.py. Round 2 (SEAL_M): the sealed verdict's first form.
Round 3 (R3, the default): the trust anchor, the confinement and the sealed verdict as they are now (round 5: the one-frame pipe,
the frozen node ids, the import/attribute allowlist, the home cover and __rf_exact__ included), each against the tests that must catch
it.
python3 test-mini-review-fix-mutants.py [--round1] [--round2] [--all] [--jobs N] [--only i,j]"""
import concurrent.futures
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
M = [
    ("mini-swe-runner.py", "name_re, text_re = (AUTO_FORBID_REVIEW, AUTO_FORBID_REVIEW_TEXT) if review else (AUTO_FORBID, AUTO_FORBID_TEXT)",
     "name_re, text_re = (AUTO_FORBID, AUTO_FORBID_TEXT)"),
    ("mini-swe-runner.py", "name_re, text_re = (AUTO_FORBID_REVIEW, AUTO_FORBID_REVIEW_TEXT) if review else (AUTO_FORBID, AUTO_FORBID_TEXT)",
     "name_re, text_re = (AUTO_FORBID_REVIEW, AUTO_FORBID_REVIEW_TEXT)"),
    ("mini-swe-runner.py", "    rv = review_fix_job(spec)\n    hits = auto_forbidden(names, text, review=rv)", "    rv = True\n    hits = auto_forbidden(names, text, review=rv)"),
    ("mini-swe-runner.py", "    hits = auto_forbidden(names, text, review=rv)\n    return hits, (auto_forbidden(names, text) if rv and not hits else [])",
     "    hits = auto_forbidden(names, text, review=False)\n    return hits, []"),
    ("mini-swe-runner.py", "if rv and not hits else [])", "if rv else [])"),
    ("mini-swe-runner.py", "and bool(rf[\"test\"].strip())", ""),
    ("mini-swe-runner.py", "and any(str(i).strip() for i in rf[\"ids\"]))", ")"),
    ("mini-swe-runner.py", "    if tf not in set(files):", "    if False:"),
    ("mini-swe-runner.py", "        elif not re.search(", "        elif False and not re.search("),
    ("mini-swe-runner.py", "(?:auth(?!or(?!i[sz]|ity))|token(?!i[sz])|jwt|login|gates?(?:[^a-z]|$)|mini[-_]|intake|land[-_])\", re.I)\nAUTO_FORBID_REVIEW_TEXT",
     "(?:auth(?!or)|token(?!i[sz])|jwt|login|gates?(?:[^a-z]|$)|mini[-_]|intake|land[-_])\", re.I)\nAUTO_FORBID_REVIEW_TEXT"),
    ("mini-swe-runner.py", "r\"secret|keychain|passw|passkey|credential|crypt|oauth|migrat|api.?key", "r\"secret|keychain|passw|passkey|credential|crypt|oauth|api.?key"),
    ("mini-swe-runner.py", "canary|scorecard|diag.check|\"\n    r\"bloomgauge|judge(?!ment)|webauthn", "scorecard|diag.check|\"\n    r\"bloomgauge|judge(?!ment)|webauthn"),
    ("mini-swe-runner.py", "r\"bloomgauge|judge(?!ment)|webauthn|hmac|totp|sign.?off|scope.?check|edit.?guard|lane.?remote\"", "r\"judge(?!ment)|hmac|totp|sign.?off|scope.?check|edit.?guard|lane.?remote\""),
    ("mini-swe-runner.py", "|webauthn|hmac|totp|sign.?off|scope.?check|edit.?guard|lane.?remote\"\n    r\"|(?:^|[^a-z0-9])(?:auth(?!or(?!i[sz]|ity))|token(?!i[sz])|jwt|login|gates?(?:[^a-z]|$)|mini[-_]|intake|land",
     "|webauthn|hmac|totp|scope.?check|edit.?guard|lane.?remote\"\n    r\"|(?:^|[^a-z0-9])(?:auth(?!or(?!i[sz]|ity))|token(?!i[sz])|jwt|login|gates?(?:[^a-z]|$)|mini[-_]|intake|land"),
    ("mini-swe-runner.py", "decrypt\\w*|crypto\\w*|", "decrypt\\w*|"),
    ("mini-swe-runner.py", "authori[sz]\\w*|", ""),
    ("mini-swe-runner.py", "|(?<![a-z0-9])(?:webauthn|hmac|totp|bloom[ _-]?gauge)\", re.I)", "|(?<![a-z0-9])(?:webauthn|bloom[ _-]?gauge)\", re.I)"),
    ("mini-swe-runner.py", "return re.sub(r\"([a-z0-9])([A-Z])\", r\"\\1_\\2\", str(s or \"\"))", "return str(s or \"\")"),
    ("mini-swe-runner.py", "    xf = bool(re.search(r\"xfail\", test_text))", "    xf = False"),
    ("mini-swe-runner.py", "    if not supplied:\n        return \"review-fix refused: the reviewer's test file is missing",
     "    if False:\n        return \"review-fix refused: the reviewer's test file is missing"),
    ("mini-swe-runner.py", "    if not review_fix_job(spec):\n        return \"\"", "    if False:\n        return \"\""),
    ("mini-swe-runner.py", "    if recheck:\n        t += \" opus_recheck_required=true", "    if False:\n        t += \" opus_recheck_required=true"),
    ("mini-submit", "R.guard_hits(ctx.spec,", "R.guard_hits({},"),
    ("mini-submit", "    if spec.get(\"review_fix\"):  # review-fix: the reviewer's frozen test must exist", "    if False:  # review-fix"),
    ("mini-lane", "hits = forbidden_hits(repo_name, [], task_text, review=rv)", "hits = forbidden_hits(repo_name, [], task_text)"),
    ("mini-lane", "TRIAGE_SYS_REVIEW if review else TRIAGE_SYS", "TRIAGE_SYS"),
    ("mini-lane", "        if rv and not hits and old_hits:", "        if False:"),
    ("mini-lane", "        if rv and f:  # the file to edit is neither", "        if False:  # the file to edit is neither"),
    ("mini-lane", "        if rv:\n            R[\"review_fix\"] = True\n            if a.remote:", "        if False:\n            R[\"review_fix\"] = True\n            if a.remote:"),
    ("mini-lane", "    if not git_has_file(repo, base, test):", "    if False:"),
    ("mini-lane", "        cmd += [\"--review-test\", review[0], \"--review-ids\", review[1]]", "        pass"),
    ("mini-lane", "rep = clip_words(rep, REPORT_WORDS - 9) + \" This fix needs the reviewer's re-check before landing.\"", "pass"),
    ("mini-auto", "        spec[\"review_fix\"] = {\"test\": a.review_test.strip(), \"ids\": ids}", "        pass"),
    # round 1: items 1-3 reverted, and the wiring each one hangs on
    ("mini-swe-runner.py", " and os.environ.get(\"MINI_DIRECT_FALLBACK\") != \"off\" and not review_fix_job(spec)", " and os.environ.get(\"MINI_DIRECT_FALLBACK\") != \"off\""),
    ("mini-swe-runner.py", "\"ground\": \"off\", \"user_view\": False, \"direct_fallback\": False})", "\"ground\": \"off\", \"user_view\": False})"),
    ("mini-swe-runner.py", "    if spec.get(\"direct_fallback\") is not False and not review_fix_job(spec):", "    if spec.get(\"direct_fallback\") is not False:"),
    ("mini-swe-runner.py", "        line = review_seal(spec, cwd, line, seal)", "        line = line"),
    ("mini-swe-runner.py", "    elif now != want:\n        why.append(\"the reviewer's test file differs", "    elif False:\n        why.append(\"the reviewer's test file differs"),
    ("mini-swe-runner.py", "    if data is not None and now != hashlib.sha256(data).hexdigest():", "    if False:"),
    ("mini-swe-runner.py", "    if why and line.startswith(\"PASS\"):\n        spec[\"_rf_bad\"] = True", "    if False:\n        spec[\"_rf_bad\"] = True"),
    ("mini-swe-runner.py", "return RC_FAIL if spec.get(\"_rf_bad\") else rc", "return rc"),
    ("mini-swe-runner.py", "    why += [f\"test path edited: {c}\" for c in review_changed_test_paths(cwd, spec)]", "    pass"),
    ("mini-swe-runner.py", "        g[\"review_ids\"] = review_ids_check(out, spec)", "        pass"),
    ("mini-swe-runner.py", "        if not got or set(got) != {\"PASSED\"}:", "        if not got and False:"),
    ("mini-swe-runner.py", "-m pytest -q -p no:cacheprovider -rA\"", "-m pytest -q -p no:cacheprovider\""),
    ("mini-swe-runner.py", "    rows = _RV_ROW_RE.findall((out or \"\")[heads[-1].end():]) if heads else []", "    rows = _RV_ROW_RE.findall(out or \"\")"),
    ("mini-swe-runner.py", "        g[\"review_paths\"] = (not bad_tp,", "        g[\"review_paths\"] = (True,"),
    ("mini-swe-runner.py", "    return (any(x in _RV_TEST_DIRS for x in parts[:-1]) or parts[-1] in _RV_TEST_FILES", "    return (parts[-1] in _RV_TEST_FILES"),
    ("mini-swe-runner.py", "or parts[-1] in _RV_TEST_FILES or bool(_RV_TEST_NAME.match(parts[-1]))", "or bool(_RV_TEST_NAME.match(parts[-1]))"),
    ("mini-swe-runner.py", "    if not q or _RV_JUNK.search(q):", "    if not q:"),
    ("mini-swe-runner.py", "    (re.compile(r\"\\bsys\\.modules(?:\\s*\\[|\\.get\\s*\\()", "    (re.compile(r\"\\bsys\\.modulesX(?:\\s*\\[|\\.get\\s*\\()"),
    ("mini-swe-runner.py", "    names, explicit = declared_tests(text or \"\", path)\n    if names and review_fix_job(spec):", "    names, explicit = declared_tests(text or \"\", path)\n    if False:"),
    ("mini-swe-runner.py", "re.match(r\"\\s*(\\S+)\\s+-m\\s+pytest\\b\", str(b.get(\"suite\") or \"\")) or ", ""),
    ("mini-swe-runner.py", "        skip.discard(keep_test)\n", "        pass\n"),
    ("mini-swe-runner.py", "((?: --deselect \\S+)*)\")", "\")"),
    ("mini-swe-runner.py", "        mine = {fspec[\"allowed\"][0]}", "        pass"),
    ("mini-swe-runner.py", "            viol, notes, oinfra = _remote_overlay(cwd, man, work, fspec, review=review_fix_job(spec))", "            viol, notes, oinfra = _remote_overlay(cwd, man, work, fspec)"),
    ("mini-swe-runner.py", "        rbad = remote_review_problems(", "        rbad = [] and remote_review_problems("),
    ("mini-swe-runner.py", "    bad += [f\"the run changed a test path: {x}\"", "    bad += [] and [f\"the run changed a test path: {x}\""),
    ("mini-swe-runner.py", "    if str(fspec.get(\"test_file\")) != str(rf.get(\"test\") or \"\").strip():", "    if False:"),
    ("mini-swe-runner.py", "    bad = review_fix_problems(spec, files, read, [fspec[\"allowed\"][0], *as_list(fspec.get(\"update_tests\"))])", "    bad = []"),
    ("mini-swe-runner.py", "           if spec.get(\"auto_update_tests\", True) is not False and not review_fix_job(spec) else [])", "           if spec.get(\"auto_update_tests\", True) is not False else [])"),
    ("mini-swe-runner.py", "\"source_checks_reason\": \"review-fix: the reviewer's test is frozen and not the lane's to judge\", ", ""),
    ("mini-lane", "review_problems(repo, a.base, a.review_test.strip(), a.review_ids, [f])", "review_problems(repo, a.base, a.review_test.strip(), a.review_ids)"),
]

# round 2: the sealed verdict (test_mini_review_seal.py): each one weakens the seal, the venv fingerprint or a refusal.
# Left out as equivalent: PYTHONNOUSERSITE (a venv python has no user site) and PYTHONPYCACHEPREFIX (the fresh tree holds no bytecode),
# the symlink refusal (the real-path check next to it refuses the same files).
SEAL_M = [
    ("mini-swe-runner.py", "\"--rootdir\", tree, \"-c\", cfg, \"--confcutdir\"", "\"--rootdir\", tree, \"--confcutdir\""),  # no -c
    ("mini-swe-runner.py", "\"--rootdir\", tree, \"-c\", cfg, \"--confcutdir\"", "\"-c\", cfg, \"--confcutdir\""),  # no --rootdir
    ("mini-swe-runner.py", "    if review_fix_job(spec) and (spec.get(\"remote\") or chain):", "    if review_fix_job(spec) and chain:"),  # remote refusal gone
    ("mini-swe-runner.py", "            ok, det = False, f\"seal error {type(e).__name__}: {e}\"", "            ok, det = True, \"\""),  # seal error counted as pass
    ("mini-swe-runner.py", " and not (spec.get(\"no_venv_link\") or review_fix_job(spec)):", ":"),  # the venv symlink kept
    ("mini-swe-runner.py", "        if review_fix_job(spec) and line.startswith(\"PASS\") and \" sealed=ok\" not in line:", "        if False:"),  # done() guard
    ("mini-swe-runner.py", "                if not bad and review_fix_job(spec):  # mini-finish --check", "                if False:  # mini-finish --check"),  # try_fix seal
    ("mini-swe-runner.py", "        if x in base and x in unt:\n            try:\n                if Path(cwd, x).read_bytes() == base64.b64decode(base[x]):", "        if x in base and x in unt:\n            try:\n                if True:"),  # presence, not bytes
    ("mini-swe-runner.py", "        if bad:\n            print(f\"[mini-runner] the source venv changed during", "        if False:\n            print(f\"[mini-runner] the source venv changed during"),  # live-lane guard
    ("mini-swe-runner.py", "    if not a.check_verify and spec.get(\"baseline_from\") and not review_fix_job(spec):", "    if False:"),  # no watch registered
    ("mini-swe-runner.py", "        return _venv_guard(_main(argv))", "        return _main(argv)"),
    ("mini-swe-runner.py", "sys.exit(sys.version_info < (3, 12))\" || ", "sys.exit(0)\" || "),  # py3.12 check
    ("mini-lane", "        if rv and gates[\"ok\"] and \"sealed=ok\" not in (line or \"\"):", "        if False:"),
]


SEAL = "test_mini_review_seal.py"
# the seal tests live in five files (the gate's per-file cap): the class of a selector says which
_SEAL_FILES = {"test_mini_review_seal.py": ("Sealed", "AnchorLoad", "ReviewFixHardening"),
               "test_mini_review_seal_venv.py": ("SealedVenv", "FreshVenv", "Prepare", "ChangedTestPaths", "SealedPython"),
               "test_mini_review_seal_static.py": ("Verdict", "Static", "Confined"),
               "test_mini_review_seal_e2e.py": ("SealE2E", "PythonFloor", "TryFix"),
               "test_mini_review_seal_probes.py": ("Probes",)}


def expand_seal(tests):
    """[(test file, selectors)] with every SEAL entry split over the seal files by its selectors' classes (none: all of them)."""
    out = []
    for tf, sel in tests:
        if tf != SEAL:
            out.append((tf, sel))
            continue
        for f, classes in _SEAL_FILES.items():
            mine = [x for x in sel if x.split(".")[0] in classes]
            if mine or not sel:
                out.append((f, mine))
    return out


E2E = "test_mini_review_fix_e2e.py"
RFT = "test_mini_review_fix.py"
VG = "test_mini_venv_guard.py"
# round 3: (file, old, new, [(test file, [test selectors])]). Left out as equivalent: -I next to -S (the seal builds its own env with no
# PYTHON* variable, and _RF_BOOT sets sys.path itself), the S_ISLNK check in _rf_read_regular (O_NOFOLLOW and the real-parent check
# refuse the same files), either one of the two _rf_check_pys calls (before and after the seal run) on its own, and _rf_blobs reading
# through the repo's own GIT_DIR instead of a fresh one (cat-file --batch applies no filter or attribute, replace refs are off in
# _rf_git_env, and every blob's bytes are checked against its id, so the bytes the seal writes are the same either way).
R3 = [
    ("mini-swe-runner.py", "        elif rc != (rc_f if 0 <= rc_f < 256 else 3):", "        elif False:",
     [(SEAL, ["Probes.test_a_frame_whose_rc_is_not_the_exit_code_fails"])]),
    ("mini-swe-runner.py", "    if rc != 0:\n        return False, f\"the seal run exited {rc}\"", "    if False:\n        return False, f\"the seal run exited {rc}\"",
     [(SEAL, ["Verdict"])]),
    ("mini-swe-runner.py", "        if not got:\n            bad.append(f\"{i}: not in the report\")", "        if False:\n            bad.append(f\"{i}: not in the report\")",
     [(SEAL, ["Verdict"])]),
    ("mini-swe-runner.py", "        tp.write_bytes(tb)\n        wrote[tf]", "        tb = Path(cwd, tf).read_bytes() if Path(cwd, tf).is_file() else tb\n        tp.write_bytes(tb)\n        wrote[tf]",
     [(SEAL, ["Sealed.test_the_test_bytes_come_from_the_anchor_not_the_work_dir"])]),
    ("mini-swe-runner.py", "[heads[-1].end():]", "[heads[0].end():]", [(RFT, ["Outcomes"])]),
    ("mini-swe-runner.py", "                wrote[rel] = hashlib.sha256(data).hexdigest()\n                os.chmod(dst, 0o755 if modes[rel] == \"100755\" else 0o644)\n",
     "                wrote[rel] = hashlib.sha256(data).hexdigest()\n", [(SEAL, ["Sealed.test_the_exec_bit_comes_from_the_base_tree"])]),
    ("mini-swe-runner.py", "                os.chmod(dst, 0o755 if modes.get(rel) == \"100755\" else 0o644)",
     "                os.chmod(dst, os.stat(Path(cwd, rel)).st_mode & 0o777)", [(SEAL, ["Sealed.test_the_exec_bit_comes_from_the_base_tree"])]),
    ("mini-swe-runner.py", "                    rec = f\"{rel}\\0l\\0{os.readlink(p)}\"", "                    rec = f\"{rel}\\0l\\0\"", [(VG, ["Fingerprint"])]),
    ("mini-auto", "        if a.remote:\n            die(\"review-fix is local only", "        if False:\n            die(\"review-fix is local only", [(RFT, ["AutoNew"])]),
    ("mini-swe-runner.py", "            if not _seal_rel_ok(rel) or review_test_path(rel) or rel == tf:", "            if not _seal_rel_ok(rel):",
     [(SEAL, ["Sealed.test_an_allowed_test_path_is_refused"])]),
    ("mini-swe-runner.py", "                if len(data) != n or H(b\"blob %d\\0\" % n + data).hexdigest() != o:", "                if len(data) != n:",
     [(SEAL, ["Sealed.test_a_forged_loose_object_is_refused"])]),
    ("mini-swe-runner.py", "            _rf_blobs(an, list(by_oid), sink)\n",
     "            subprocess.run([\"git\", \"-C\", an[\"wt\"], \"checkout-index\", \"-a\", \"-f\", \"--prefix\", tree + \"/\"], check=True, capture_output=True)\n"
     "            for _m, _o, _r in an[\"tree\"]:\n                _q = Path(tree, _r)\n                if _q.is_file() and not _q.is_symlink():\n"
     "                    wrote[_r] = hashlib.sha256(_q.read_bytes()).hexdigest()\n                    if _r in allowed:\n"
     "                        base_bytes[_r] = _q.read_bytes()\n",
     [(SEAL, ["Sealed.test_a_smudge_filter_attributes_and_a_replace_ref_in_the_repo_are_not_used"])]),
    ("mini-swe-runner.py", "\"-I\", \"-S\", \"-B\", \"-c\", _RF_BOOT", "\"-I\", \"-B\", \"-c\", _RF_BOOT",
     [(SEAL, ["SealedPython.test_a_sitecustomize_the_fingerprint_missed_is_still_not_imported"])]),
    ("mini-swe-runner.py", "def _rf_check_pys(an):\n    \"\"\"", "def _rf_check_pys(an):\n    return []\n    \"\"\"",
     [(SEAL, ["SealedPython.test_a_sitecustomize_or_pth_in_the_base_site_dir", "SealedPython.test_the_python_itself_replaced"])]),
    ("mini-swe-runner.py", "    if _rf_exe(an[\"git\"][\"path\"]) != an[\"git\"]:\n        raise ValueError(", "    if False:\n        raise ValueError(",
     [(SEAL, ["Sealed.test_anchor_missing_or_wrong_is_a_fail_never_a_skip"])]),
    ("mini-swe-runner.py", "        argv = [info[\"argv0\"], \"-I\"", "        argv = [shutil.which(\"python3\") or info[\"argv0\"], \"-I\"",
     [(SEAL, ["SealedPython.test_a_path_shim_planted_after_the_anchor_is_never_called"])]),
    ("mini-swe-runner.py", "        if err:\n            ok, det = False, f\"the seal run exited {rc} without a seal frame ({err})\"\n"
     "        elif rc != (rc_f if 0 <= rc_f < 256 else 3):\n            ok, det = False, f\"the seal run exited {rc} but its frame says {rc_f}\"\n"
     "        else:\n            ok, det = seal_verdict(rc_f, xml, tf, ids, frozen)\n",
     "        ok, det = review_ids_check(out, spec)\n",
     [(SEAL, ["Verdict.test_a_fake_summary_on_stdout_does_not_pass_the_seal"])]),  # the stdout verdict without the frame
    ("mini-swe-runner.py", "        if probs:\n            return False, \"static check: \"", "        if False:\n            return False, \"static check: \"",
     [(SEAL, ["Sealed.test_the_static_check_runs_in_the_seal"])]),
    ("mini-swe-runner.py", "        elif any(k & {\"failure\", \"error\", \"skipped\"} for k in got):", "        elif False:", [(SEAL, ["Verdict"])]),
    ("mini-swe-runner.py", "(name == want or (\"[\" not in want and name.startswith(want + \"[\")))", "name.startswith(want)", [(SEAL, ["Verdict"])]),
    ("mini-swe-runner.py", "if cls == want_cls and (name == want", "if (name == want", [(SEAL, ["Verdict"])]),
    ("mini-swe-runner.py", "        if not sp or _sha256_file(sp) != an[\"spec_sha\"]:", "        if not sp:",
     [(SEAL, ["Sealed.test_the_spec_file_changed_since_it_was_anchored"])]),
    ("mini-swe-runner.py", "    if spec.get(\"remote\"):\n        return False, \"a remote run cannot be sealed", "    if False:\n        return False, \"a remote run cannot be sealed",
     [(SEAL, ["Sealed.test_anchor_missing_or_wrong_is_a_fail_never_a_skip"])]),
    ("mini-swe-runner.py", "    if now != an[\"spec_sha\"]:\n        return \"the spec file changed", "    if False:\n        return \"the spec file changed", [(SEAL, ["AnchorLoad"])]),
    ("mini-swe-runner.py", "    if str(rf.get(\"test\") or \"\").strip() != an.get(\"test\") or [str(i).strip() for i in rf.get(\"ids\") or [] if str(i).strip()] != an.get(\"ids\"):",
     "    if False:", [(SEAL, ["AnchorLoad"])]),
    ("mini-swe-runner.py", "                    body = _sha256_file(p)\n", "                    body = str(st.st_mtime_ns)\n", [(VG, ["Fingerprint"])]),
    ("mini-swe-runner.py", "            rel = os.path.join(rel_d, name) if rel_d != \".\" else name\n            parts = rel.split(os.sep)\n",
     "            rel = os.path.join(rel_d, name) if rel_d != \".\" else name\n            parts = rel.split(os.sep)\n            if name.endswith(\".pyc\"):\n                continue\n",
     [(VG, ["Fingerprint"])]),
    ("mini-swe-runner.py", "    if rfs and recheck and not rfs[\"confined\"]:\n        return done(f\"FAIL bad-spec mode=auto phase=refused review-fix of money/queue code needs the model confined ({rfs['confine_why']})\"[:300], RC_FAIL)\n",
     "    if False:\n        pass\n", [(E2E, ["E2E.test_money_job_flows_flagged_and_secret_job_refused"])]),
    ("mini-swe-runner.py", "    if rfs and recheck and not rfs[\"confined\"]:\n        return done(f\"FAIL bad-spec mode=auto phase=refused review-fix of money/queue code needs the model confined ({rfs['confine_why']})\"[:300], RC_FAIL, **kw)\n",
     "    if False:\n        pass\n", [(E2E, ["E2E.test_a_money_target_only_the_diagnosis_names_needs_confinement_too"])]),
    ("mini-swe-runner.py", "            if _RF_ANCHOR.get(\"money\") and not on:", "            if False:", [(SEAL, ["AnchorLoad.test_check_only_of_a_money_job_needs_confinement"])]),
    ("mini-swe-runner.py", "        env[\"MINI_CONFINE_CFG\"] = m.write_cfg(", "        _cfg = m.write_cfg(",
     [(SEAL, ["SealE2E.test_pth_and_entry_point_in_the_venv_with_a_real_fix"])]),
    ("mini_ext/confine.py", "        for p in write + [x for x in ro if os.path.exists(x)]:", "        for p in write:", [(SEAL, ["Confined.test_writes_only_inside_and_never_git"])]),
    ("mini_ext/confine.py", "_NS = 0x10000000 | 0x00020000 | 0x20000000 | 0x40000000 | 0x08000000", "_NS = 0x10000000 | 0x00020000 | 0x40000000 | 0x08000000",
     [(SEAL, ["Confined.test_a_daemon_the_command_left_does_not_outlive_it"])]),
    ("mini-swe-runner.py", "        def foreign():\n            now = _rf_tree_snap(tree)\n", "        def foreign():\n            return []\n            now = _rf_tree_snap(tree)\n",
     [(SEAL, ["Sealed.test_a_process_left_running_that_writes_into_the_seal_tree_fails_it"])]),
    ("mini-swe-runner.py", "        if ch:\n            bad.append(\"the project's venv changed since before the model ran", "        if False:\n            bad.append(\"the project's venv changed since before the model ran",
     [(SEAL, ["SealedVenv"])]),
    ("mini-finish", "            if hashlib.sha256(fsp.read_bytes()).hexdigest() != want:", "            if False:", [(SEAL, ["AnchorLoad.test_mini_finish_takes_only_the_anchored_spec"])]),
    ("mini-finish", "    elif isinstance(raw.get(\"review_fix\"), dict):\n        raise Refuse(", "    elif False:\n        raise Refuse(",
     [(SEAL, ["AnchorLoad.test_mini_finish_takes_only_the_anchored_spec"])]),
    ("mini-swe-runner.py", "        if not check_only and not rfs[\"confined\"] and mark.exists():", "        if False:",
     [(E2E, ["E2E.test_an_unconfined_relaunch_is_refused_before_the_model"])]),
    ("mini-swe-runner.py", "        if rfs is not None and not rfs.get(\"confined\"):\n            line += \" confined=no\"", "        if False:\n            line += \" confined=no\"",
     [(E2E, ["E2E.test_an_unconfined_relaunch_is_refused_before_the_model"])]),
    ("mini-swe-runner.py", "    if prev.get(\"venv\") == rv and prev[\"fp\"].get(\"digest\") != now[\"digest\"]:", "    if False:",
     [(VG, ["LiveLane.test_a_relaunch_and_mini_finish_compare_to_the_first_launch"])]),
    ("mini-finish", "        bad = R().venv_changed(vpath, vfp) if Path(vpath).is_dir() else []", "        bad = []", [(VG, ["LiveLane.test_a_relaunch_and_mini_finish_compare_to_the_first_launch"])]),
    ("mini-swe-runner.py", "[argv0, \"-I\", \"-B\", \"-c\", _RF_PY_PROBE], capture_output=True, text=True, timeout=60, cwd=\"/\",\n"
     "                       env={\"PATH\": \"/usr/bin:/bin\", \"LANG\": \"C.UTF-8\", \"HOME\": \"/nonexistent\", \"PYTHONDONTWRITEBYTECODE\": \"1\"})",
     "[argv0, \"-I\", \"-c\", _RF_PY_PROBE], capture_output=True, text=True, timeout=60, cwd=\"/\",\n"
     "                       env={\"PATH\": \"/usr/bin:/bin\", \"LANG\": \"C.UTF-8\", \"HOME\": \"/nonexistent\"})",
     [(SEAL, ["FreshVenv"])]),
    # round 5
    ("mini-swe-runner.py", "    if _RF_FRAME in payload:\n        return None", "    if False:\n        return None",
     [(SEAL, ["Verdict.test_the_pipe_must_hold_exactly_one_frame"])]),
    ("mini-swe-runner.py", "    if len(body) != n + len(_RF_FRAME_END) or not body.endswith(_RF_FRAME_END):", "    if not body.endswith(_RF_FRAME_END):",
     [(SEAL, ["Verdict.test_the_pipe_must_hold_exactly_one_frame"])]),
    ("mini-swe-runner.py", "    if counts[\"tests\"] != len(cases) or counts[\"failures\"]", "    if counts[\"failures\"]",
     [(SEAL, ["Verdict.test_counts_must_match_the_cases"])]),
    ("mini-swe-runner.py", "    if frozen is not None and collections.Counter(", "    if False and collections.Counter(",
     [(SEAL, ["Verdict.test_the_cases_are_the_frozen_ids", "Probes.test_the_cases_are_the_ones_collected_before_the_fix"])]),
    ("mini-swe-runner.py", "                frozen = ls\n", "                pass\n",
     [(SEAL, ["Probes.test_the_cases_are_the_ones_collected_before_the_fix"])]),
    ("mini-swe-runner.py", "                    raise AssertionError(\"seal: a compared value's %s comes from a line the fix changed (%s)\" % (k, qual(c)))",
     "                    pass", [(SEAL, ["Probes.test_an_always_equal_value_fails_the_run_too"])]),
    ("mini-swe-runner.py", "    builtins.__rf_exact__ = _rf_exact(tree, job.get(\"suspect\") or {})", "    builtins.__rf_exact__ = lambda v: v",
     [(SEAL, ["Probes.test_an_always_equal_value_fails_the_run_too"])]),
    ("mini-swe-runner.py", "        known = top in ctx.base_std or top in ctx.declared or dotted in ctx.declared", "        known = True",
     [(SEAL, ["Static.test_the_allowlist"])]),
    ("mini-swe-runner.py", "    if k == \"deny\":\n        return f\"import {dotted} (denied)\"", "    if False:\n        return f\"import {dotted} (denied)\"",
     [(SEAL, ["Static.test_the_allowlist", "Static.test_the_round4_probes_are_refused"])]),
    ("mini-swe-runner.py", "                if n.id in _RF_NEVER_NAMES:\n                    no(n.id)", "                if False:\n                    no(n.id)",
     [(SEAL, ["Static.test_the_allowlist", "Static.test_the_round4_probes_are_refused"])]),
    ("mini_ext/confine.py", "        if _under(p, [s]) or _under(s, [p]):\n            return False", "        if False:\n            return False",
     [(SEAL, ["Confined.test_a_real_home_layout_keeps_the_worktrees_venv_and_node_modules"])]),
    ("mini_ext/confine.py", "        return any(_under(p, [os.path.join(root, x)]) for x in _DISPATCH_OK) and p != os.path.join(root, \"worktrees\")",
     "        return True", [(SEAL, ["Confined.test_a_real_home_layout_keeps_the_worktrees_venv_and_node_modules"])]),
    ("mini_ext/confine.py", "        _cover_homes(mount, write, ro, list(read), alias or {})", "        pass",
     [(SEAL, ["Confined.test_a_real_home_layout_keeps_the_worktrees_venv_and_node_modules",
              "Confined.test_the_homes_secret_dirs_are_hidden_and_a_run_dir_inside_one_still_works"])]),
    ("mini-swe-runner.py", "        print(\"[mini-runner] child env allowlist not installed: %s\" % e, flush=True)\n    if not _ok:\n        sys.stdout.flush()\n        os._exit(97)",
     "        print(\"[mini-runner] child env allowlist not installed: %s\" % e, flush=True)\n    if not _ok:\n        sys.stdout.flush()",
     [("test-mini-anchored-edit.py", ["ChildEnvTests.test_a_forced_minimal_env_that_cannot_install_stops_mini"])]),
]

R1_TESTS = [(RFT, [])]
R2_TESTS = [(RFT, []), (SEAL, ["Sealed", "SealedVenv", "Prepare", "ChangedTestPaths", "PythonFloor", "SealE2E", "TryFix"]), (VG, [])]


def scratch():
    d = Path(tempfile.mkdtemp(prefix="rf-mut-"))
    for f in HERE.iterdir():
        if f.is_file():
            shutil.copy2(f, d / f.name)
    shutil.copytree(HERE / "mini_ext", d / "mini_ext", ignore=shutil.ignore_patterns("__pycache__"))
    return d


def one(tag, fn, old, new, tests):
    """(tag, "killed" | "survived" | "bad-pattern", detail)."""
    d = scratch()
    try:
        p = d / fn
        s = p.read_text()
        if s.count(old) != 1:
            return tag, "bad-pattern", f"{s.count(old)} matches: {old[:60]!r}"
        p.write_text(s.replace(old, new))
        for tf, sel in expand_seal(tests):
            try:
                r = subprocess.run([sys.executable, str(d / tf), *sel], capture_output=True, text=True, cwd=d, timeout=1200)
            except subprocess.TimeoutExpired:
                return tag, "killed", f"{tf} timed out"
            if r.returncode != 0:
                last = [x for x in (r.stdout + r.stderr).splitlines() if x.startswith(("FAIL:", "ERROR:", "FAIL "))][:1]
                return tag, "killed", f"{tf} {' '.join(sel)[:60]}: {(last or ['rc=%d' % r.returncode])[0][:110]}"
        return tag, "survived", f"{fn}: {old[:70]!r}"
    finally:
        shutil.rmtree(d, ignore_errors=True)


def main():
    argv = sys.argv[1:]
    jobs = int(argv[argv.index("--jobs") + 1]) if "--jobs" in argv else 6
    work = []
    if "--round1" in argv or "--all" in argv:
        work += [(f"r1-{i}", fn, old, new, R1_TESTS) for i, (fn, old, new) in enumerate(M)]
    if "--round2" in argv or "--all" in argv:
        work += [(f"r2-{i}", fn, old, new, R2_TESTS) for i, (fn, old, new) in enumerate(SEAL_M)]
    if not ("--round1" in argv or "--round2" in argv) or "--all" in argv:
        work += [(f"r3-{i}", fn, old, new, tests) for i, (fn, old, new, tests) in enumerate(R3)]
    if os.environ.get("GITHUB_ACTIONS"):
        # CI's container has no usable user namespaces: the Confined tests skip there, so a mutant only they kill cannot be judged
        sys.path.insert(0, str(HERE))
        import test_mini_review_fix_e2e as E
        if not E.host_has_userns():
            # a SealE2E test whose killing half runs only `if E.confined()` counts as a Confined test here
            confined_sel = lambda x: x.startswith("Confined.") or x == "SealE2E.test_pth_and_entry_point_in_the_venv_with_a_real_fix"
            only_confined = lambda tests: all(sel and all(confined_sel(x) for x in sel) for _, sel in tests)
            skipped = [w[0] for w in work if only_confined(w[4])]
            print(f"SKIP (no user namespaces on this CI host): {skipped}")
            work = [w for w in work if w[0] not in skipped]
    if "--only" in argv:
        keep = set(argv[argv.index("--only") + 1].split(","))
        work = [w for w in work if w[0] in keep]
    res = []
    with concurrent.futures.ThreadPoolExecutor(jobs) as ex:
        for tag, how, det in ex.map(lambda w: one(*w), work):
            res.append((tag, how))
            print(f"{tag} {how}: {det}", flush=True)
    killed = [t for t, h in res if h == "killed"]
    bad = [t for t, h in res if h != "killed"]
    print(f"mutants: {len(res)} killed={len(killed)} survived={len(bad)} {bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
