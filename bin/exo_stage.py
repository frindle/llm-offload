#!/usr/bin/env python3
"""Lay a model out the way exo wants it, WITHOUT copying a byte on the SSD.

exo looks for `<models dir>/<org>--<name>/` (a flat folder; model_id.replace('/', '--')) holding the model's
`*.safetensors.index.json` plus every weight file it lists, and accepts it as complete when each file stats. The model
usually already sits in a Hugging Face cache (`models--<org>--<name>/snapshots/<rev>/`, files are symlinks to blobs).
This builds the exo folder from it with one symlink per file straight to the blob (mode "link"), or with APFS clones
(`cp -c`, same volume, no extra space; mode "clone"). There is no "copy" mode: if a clone is impossible it refuses.

`python3 exo_stage.py` reads a JSON job on stdin and prints one JSON line, so the same file runs on any node
(bloom_pair sends it over ssh stdin). Job: {"model": "org/name", "cache": "<hf hub dir>", "models_dir": "<exo dir>",
"mode": "link"|"clone", "dry_run": bool}. exo_complete() mirrors exo's own check (download_utils.is_model_directory_complete,
exo v1.0.71) so tests can assert the layout is accepted."""
import json
import os
import subprocess
import sys
from pathlib import Path


def exo_dirname(model):
    return model.replace("/", "--")


def exo_complete(d):
    """Mirror of exo's is_model_directory_complete(card=None): needs a *.safetensors.index.json, and every file under the
    folder (recursive, ignoring *.partial) must stat. Also every weight the index lists must exist. -> (ok, reason)."""
    d = Path(d)
    idx = list(d.glob("**/*.safetensors.index.json"))
    if not idx:
        return False, "no *.safetensors.index.json (exo cannot build a file list for it)"
    for root, _, files in os.walk(d):
        for f in files:
            if f.endswith(".partial"):
                continue
            try:
                os.stat(os.path.join(root, f))
            except OSError:
                return False, "dangling file " + os.path.join(root, f)
    for ix in idx:
        try:
            wm = json.loads(ix.read_text()).get("weight_map") or {}
        except (OSError, ValueError):
            return False, "unreadable index " + ix.name
        for w in sorted(set(wm.values())):
            if not (ix.parent / w).exists():
                return False, "weight missing: " + w
    return True, ""


def snapshot_dir(cache, model):
    base = Path(cache).expanduser() / ("models--" + model.replace("/", "--"))
    snaps = base / "snapshots"
    rev = None
    try:
        rev = (base / "refs" / "main").read_text().strip()
    except OSError:
        pass
    if rev and (snaps / rev).is_dir():
        return snaps / rev
    try:
        c = sorted((p for p in snaps.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime)
    except OSError:
        return None
    return c[-1] if c else None


def stage(job):
    model, mode = job["model"], job.get("mode", "link")
    if mode not in ("link", "clone"):
        return {"ok": False, "error": "mode must be link or clone (a byte copy is never made)"}
    dst = Path(job["models_dir"]).expanduser() / exo_dirname(model)
    ok, why = exo_complete(dst) if dst.is_dir() else (False, "absent")
    if ok:
        return {"ok": True, "action": "already staged", "dir": str(dst)}
    src = snapshot_dir(job["cache"], model)
    if src is None:
        return {"ok": False, "error": "model not in the HF cache %s" % job["cache"], "dir": str(dst)}
    files = []
    for root, _, names in os.walk(src):
        for n in names:
            p = Path(root) / n
            files.append((p.relative_to(src), Path(os.path.realpath(p))))
    if not files:
        return {"ok": False, "error": "snapshot is empty: %s" % src}
    if any(not t.exists() for _, t in files):
        return {"ok": False, "error": "snapshot has dangling links (partial download?): %s" % src}
    if job.get("dry_run"):
        return {"ok": True, "action": "would stage %d files by %s" % (len(files), mode), "dir": str(dst), "from": str(src)}
    tmp = dst.parent / (".exo-stage-%s-%d" % (exo_dirname(model), os.getpid()))
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() or dst.is_symlink():
        return {"ok": False, "error": "%s exists but is not complete (%s); remove it first" % (dst, why)}
    try:
        for rel, tgt in files:
            out = tmp / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            if mode == "link":
                os.symlink(tgt, out)
            else:
                r = subprocess.run(["cp", "-c", str(tgt), str(out)], capture_output=True, text=True)
                if r.returncode != 0:
                    raise OSError("clone failed (different volume or not APFS), refusing a byte copy: " + r.stderr.strip()[:120])
        ok, why = exo_complete(tmp)
        if not ok:
            raise OSError("staged layout would not be accepted by exo: " + why)
        os.rename(tmp, dst)
    except OSError as e:
        subprocess.run(["rm", "-rf", str(tmp)])
        return {"ok": False, "error": str(e), "dir": str(dst)}
    return {"ok": True, "action": "staged %d files by %s" % (len(files), mode), "dir": str(dst)}


if __name__ == "__main__":
    print(json.dumps(stage(json.loads(sys.stdin.read()))))
