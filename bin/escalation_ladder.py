#!/usr/bin/env python3
"""Local escalation ladder (offload plan step 9). PURE: no I/O except env reads and mode().

Ordered rungs: harness -> resume -> sampling -> second_model -> reslice -> claude (needs_opus).
second_model is the MODEL LADDER below: every model in model_profiles.yaml `escalation.models` is tried before
Claude or paid credits. reslice has no mechanism yet and is skipped with a reason.
Budget: PER ATTEMPT (one model's run). The queue's GPU cap (ttc_task_cap_s) is the source; the ladder only ever
lowers it (min with HARD_CEILING_S) and never raises it. A spent attempt ends the resume and sampling rungs of that
model, never the walk to the next one. decide() is SHADOW (log only): the caller audits its result and applies
nothing. Kill switch: ESCALATION_LADDER=0.

The model ladder's own switch is `ollama-queue.py ttc set ladder off|shadow|live` (default shadow: today's exits)."""
import json
import os
import re
from pathlib import Path

RUNGS = ("harness", "resume", "sampling", "second_model", "reslice", "claude")
HARD_CEILING_S = 7200.0          # ~2h absolute ceiling of ONE model's attempt
NOT_IMPLEMENTED = {"reslice": "no automatic re-slice mechanism yet"}


def enabled(env=None):
    env = os.environ if env is None else env
    return str(env.get("ESCALATION_LADDER", "1")).strip() != "0"


def effective_cap_s(task_cap_s):
    """Never raises the existing cap; adds the hard ceiling."""
    if task_cap_s is None:
        return HARD_CEILING_S
    return min(float(task_cap_s), HARD_CEILING_S)


def harness_verdict(admission):
    """Wrap an existing harness_admission result ({ok, cause, message, ...}) or a job-side
    refusal string. -> (ok, cause). None/empty = no evidence of a bad harness (ok)."""
    if not admission:
        return True, None
    if isinstance(admission, str):
        bad = "ADMISSION_REFUSED" in admission or "HARNESS ADMISSION REFUSED" in admission
        return (not bad), ("admission-refused" if bad else None)
    if admission.get("ok") is False:
        return False, admission.get("cause") or "admission-refused"
    return True, None


def decide(cont_decision, active_s=0.0, task_cap_s=None, admission=None, rungs_done=(),
           sampling_mode="off", untried_model=None):
    """-> {"rung", "action", "skipped": [{"rung","reason"}], "cap_s"}.
    cont_decision is continuation_decide()'s tuple. rungs_done lists rungs already spent. active_s: of this model's
    attempt. untried_model: a model of the list this job has not tried yet (untried()), None when it is used up."""
    cap = effective_cap_s(task_cap_s)
    skipped = []
    done = set(rungs_done or ())

    def skip(r, why):
        skipped.append({"rung": r, "reason": why})

    for r in RUNGS:
        if r == "harness":
            ok, cause = harness_verdict(admission)
            if not ok:
                return {"rung": "harness", "action": "repair_harness", "cause": cause,
                        "skipped": skipped, "cap_s": cap}
            skip(r, "harness ok")
        elif r == "second_model":
            if untried_model:
                return {"rung": r, "action": "next_model", "model": untried_model, "skipped": skipped, "cap_s": cap}
            skip(r, "every model of the list was tried or cannot run")
        elif float(active_s or 0) >= cap and r != "claude":
            skip(r, f"budget spent ({float(active_s or 0):.0f}s >= {cap:.0f}s)")
        elif r in done:
            skip(r, "already used")
        elif r == "resume":
            if cont_decision and cont_decision[0] == "continue":
                return {"rung": r, "action": "resume", "extra_iterations": cont_decision[1],
                        "skipped": skipped, "cap_s": cap}
            skip(r, cont_decision[1] if cont_decision and len(cont_decision) > 1 else "no decision")
        elif r == "sampling":
            if sampling_mode == "live":
                return {"rung": r, "action": "best_of_k", "skipped": skipped, "cap_s": cap}
            skip(r, f"nsample mode is {sampling_mode}")
        elif r in NOT_IMPLEMENTED:
            skip(r, NOT_IMPLEMENTED[r])
        elif r == "claude":
            return {"rung": r, "action": "needs_opus", "skipped": skipped, "cap_s": cap}
    return {"rung": "claude", "action": "needs_opus", "skipped": skipped, "cap_s": cap}


# ------------------------------------------------------------------ the model ladder
MODES = ("off", "shadow", "live")
MODE_PATH = Path.home() / ".ollama-dispatch" / "ttc-mode.json"      # ollama-queue.py TTC_MODE_PATH
WAIT_CAP_S = 3 * 3600.0          # a job waits this long in all, since its last attempt, for a Mac that can switch
UNKNOWN_WAIT_S = 900.0           # ... and this long for a Mac whose BloomGauge does not answer
# context-class endings that are the model's own behaviour (ollama-queue.py _FAILURE_CONTEXT_REASONS); the others there are
# the scaffold's or a wall cap somebody else set
MODEL_REASONS = frozenset((
    "read_thrash", "write_thrash", "reasoning_freeze", "output_cap_loop", "prose_loop", "wall_budget",
    "repeated_format_error", "loop_detected", "stop_gate_failed", "reasoning_runaway", "error_loop", "monologue_loop",
    "alternation_loop", "nav_loop", "tool_fanout_loop", "read_past_eof_loop"))
SIZE_REASONS = frozenset(("context_starved", "no_mac_fits", "too_big"))
_RUNNER_CLASS_RE = re.compile(r"\bclass=([A-Z-]+)")
_MAC_LABEL = {"local": "Ingen", "sorna": "Isla Sorna", "nublar": "Isla Nublar"}


def mode(env=None, path=None):
    """The model ladder's switch, for processes that do not load ollama-queue.py (its ttc_mode("ladder") reads the same)."""
    v = str((os.environ if env is None else env).get("QUEUE_TTC_LADDER_MODE") or "").strip().lower()
    if v not in MODES:
        try:
            v = str(json.loads(Path(path or MODE_PATH).read_text()).get("ladder") or "").strip().lower()
        except (OSError, ValueError, AttributeError):
            v = ""
    return v if v in MODES else "shadow"


def mkey(model):
    """One spelling per model: lower-cased, alias resolved, a catalog id folded into its profile's name (model_profile.canonical_key)."""
    try:
        import model_profile
        return model_profile.canonical_key(model)
    except Exception:  # noqa: BLE001 -- no yaml here: the plain spelling
        return str(model or "").strip().lower()


def attempt_verdict(job):
    """What this row's failure means for the model ladder. "tried": the model made a real attempt and failed on its merits.
    "size": the job does not fit that model. "infra": a refusal, link loss or load failure, not an attempt. None: a harness,
    spec, operator or unknown fault, which no other model can fix: the ladder is not touched."""
    cls, why = str(job.get("failure_class") or ""), str(job.get("terminal_reason") or "")
    if cls == "infra":
        return "infra"
    if cls == "timeout":
        return "tried"
    if cls == "model":
        m = _RUNNER_CLASS_RE.findall(str(job.get("failure_detail") or ""))
        if m:                                   # mini-swe-runner's own class: SPEC, SIZE and TEST-SUSPECT are the task's fault
            return "tried" if m[-1] in ("MODEL", "TEST") else "infra" if m[-1] == "INFRA" else None
        return "tried"
    if cls in ("exploration-exhausted", "nonconvergence_progressing"):
        return "tried"
    if cls == "context":
        return "size" if why in SIZE_REASONS else "tried" if why in MODEL_REASONS else None
    return None


def untried(order, rec, models_tried=()):
    """The models of `order` this job has not tried, in order."""
    done = {mkey(t.get("model")) for t in (rec or {}).get("tried") or ()} | {mkey(m) for m in models_tried or ()}
    return [m for m in order or () if mkey(m) not in done]


def hold(row, order, ladder_mode):
    """THE check every exit to Claude or paid credits asks first: why this row may not leave yet, or None. Only a model's own
    failure waits (attempt_verdict): a harness, spec or infrastructure fault leaves as before."""
    if ladder_mode != "live" or (row.get("ladder") or {}).get("used_up") or attempt_verdict(row) not in ("tried", "size"):
        return None
    left = untried(order, row.get("ladder"), list(row.get("models_tried") or ()) + [row.get("model")])
    return "model ladder: %d model(s) not tried yet, next %s" % (len(left), left[0]) if left else None


def summary(row, macs=True):
    """The hand-off line for Claude or paid credits: which models were tried, which were skipped and why. macs=False leaves
    the Macs' names out (text that goes to GitHub)."""
    rec = row.get("ladder") or {}
    tried = [t["model"] + (" (%s)" % _MAC_LABEL.get(t.get("mac"), t.get("mac") or "Mac unknown") if macs else "") for t in rec.get("tried") or ()]
    seen = {mkey(t["model"]) for t in [*(rec.get("tried") or ()), *(rec.get("skipped") or ())]}
    for m in list(row.get("models_tried") or ()) + [row.get("model")]:
        if m and mkey(m) not in seen:
            seen.add(mkey(m))
            tried.append(str(m))
    skipped = ["%s (%s)" % (s["model"], s["reason"] if macs else "; ".join(dict.fromkeys(
        re.sub(r"(^|\()\w+: ", r"\1", p) for p in s["reason"].split("; ")))) for s in rec.get("skipped") or ()]
    why = "" if rec.get("tried") or not rec.get("why") else "; model ladder not used: %s" % rec["why"]
    return "models tried: %s; skipped: %s%s" % (", ".join(tried) or "none", ", ".join(skipped) or "none", why)


def next_model(order, macs, rec, now, private=False, num_ctx=None, ctx=None, deny=(), unraid=None, cluster=None,
               reserved=None, served_only=False, studios_on=True):
    """What a job whose last attempt failed does next.
    order: escalation.models. macs: the router's rows in order, Ingen first ({"name", "lane", "fresh", "takes_private",
    "loaded", "excluded", "allowed" {key: id}|None, "refused_why", "can_switch", "switch", "blocked", "never", "up_at"}). rec: the
    row's ladder record ({"tried", "unfit" [{"model", "reason"}], "switches" [[mac, model]], "infra" [[mac, model]], "undrained"
    [mac], "wait_since"}). ctx: {key: the model's context window}. unraid: the model keys an Unraid lane that is up can serve.
    cluster: {key: does an open window serve it now}. reserved: {mac: {"mk", "switch", "jobs"}} the Macs held for one model's
    batch. served_only: an app is waiting, never switch a Mac. studios_on: False = no Studio's BloomGauge control is on, so
    Ingen is not switched either.
    -> {"do": "run"|"switch"|"wait"|"used_up", "model", "mac", "lane", "why", "skipped": [{"model", "reason"}]}.
    1. a model already served on a Mac (Ingen first), then on Unraid, then on an OPEN cluster window. 2. the rest, strongest
    first, by a BloomGauge switch: a Studio when one can, Ingen only for a model no Studio can take. Jobs that need the same
    model join one switch, unless this job cannot use that Mac; a job that would only queue behind others uses a free Studio
    for its next model instead."""
    ctx, reserved = ctx or {}, reserved or {}
    infra = {(a, mkey(b)) for a, b in (rec.get("infra") or ())}      # the lane failed there with the model, before any real attempt
    deny, spent = {mkey(d) for d in deny or ()}, {(a, mkey(b)) for a, b in (rec.get("switches") or ())} | infra
    skipped, left, unfit = [], [], {mkey(s["model"]): s["reason"] for s in rec.get("unfit") or ()}
    known = {mkey(m) for m in order}
    unraid, cluster = {mkey(m) for m in unraid or ()}, {mkey(m): v for m, v in (cluster or {}).items()}
    macs = [dict(m, loaded={mkey(x) for x in m.get("loaded") or ()} - {mkey(x) for x in m.get("excluded") or ()}
                 if m.get("fresh") else set()) for m in macs]
    for m in macs:                              # a model BloomGauge allows that the list lacks is named, never silently missed
        for k, i in (m.get("allowed") or {}).items():
            if k not in known:
                known.add(k)
                skipped.append({"model": i, "reason": "not in model_profiles.yaml escalation.models", "unlisted": True})
    usable = [m for m in macs if not private or m.get("takes_private")]
    for m in untried(order, rec):
        k = mkey(m)
        if k in deny:
            skipped.append({"model": m, "reason": "on the task's deny list"})
        elif k in unfit:
            skipped.append({"model": m, "reason": unfit[k]})
        elif num_ctx and ctx.get(k) and int(num_ctx) > int(ctx[k]):
            skipped.append({"model": m, "reason": "context too small (%d < %d)" % (ctx[k], num_ctx)})
        elif private and (not usable or ":" in m or k in cluster):
            skipped.append({"model": m, "reason": "private row: only for a Mac with private_ok"})
        elif k in cluster and not cluster[k]:
            skipped.append({"model": m, "reason": "no cluster window is open"})
        elif ":" in m and k not in unraid:
            skipped.append({"model": m, "reason": "the Unraid lane is down or does not have it"})
        elif (("unraid" if ":" in m else "cluster"), k) in spent and (":" in m or k in cluster):
            skipped.append({"model": m, "reason": "a load there failed for this job"})
        else:
            left.append((m, k))

    def out(do, model=None, mac=None, why="", lane=None):
        return {"do": do, "model": model, "mac": mac, "lane": lane, "why": why, "skipped": skipped}

    # 1. served now
    for mac in usable:
        held = reserved.get(mac["name"])
        for m, k in left:
            if k in mac["loaded"] and (mac["name"], k) not in spent \
                    and (held is None or held["mk"] == k):
                return out("run", m, mac["name"], "served there", mac.get("lane"))
    for m, k in left:
        if k in unraid:
            return out("run", m, "unraid", "served there")
    for m, k in left:
        if k in cluster:
            return out("run", m, "cluster", "a cluster window is open")
    if served_only:
        skipped += [{"model": m, "reason": "not served now and the app is waiting"} for m, _ in left]
        return out("used_up", why="no other served model")
    # 2. by a switch
    joins, frees, waits, waited = [], [], [], now - float(rec.get("wait_since") or now)
    for m, k in left:
        why, wait, local, asked = {m["name"]: "private row, no private_ok there" for m in macs if m not in usable}, None, None, False
        free = []
        for mac in usable:
            n = mac["name"]
            if (n, k) in infra:
                why[n] = "the lane there failed for this job (an infrastructure fault, the model was not tried)"
            elif (n, k) in spent:
                why[n] = "a switch or load there failed for this job"
            elif k in (mac.get("never") or {}):
                why[n] = mac["never"][k]
            elif mac.get("allowed") is None:
                why[n] = "BloomGauge there does not answer"
                if n != "local" and now - max(float(rec.get("wait_since") or now), float(mac.get("list_at") or 0)) < UNKNOWN_WAIT_S:
                    wait = wait or "%s: %s" % (n, why[n])
            elif k not in mac["allowed"]:
                why[n] = (mac.get("refused_why") or {}).get(k) or "not in BloomGauge's list"
            elif mac.get("switch") != "on":
                why[n] = "BloomGauge control there is %s" % ({"shadow": "in shadow"}.get(mac.get("switch")) or "off")
            elif k not in (mac.get("can_switch") or ()):
                why[n] = "BloomGauge cannot switch to it"
            elif n == "local" and not studios_on:
                why[n] = "not switched while no Studio's BloomGauge control is on"
            elif n == "local":
                local = mac
            elif n in (rec.get("undrained") or ()):
                why[n] = "a job there did not end for %.0f h" % (WAIT_CAP_S / 3600)
            else:
                asked = True
                held = reserved.get(n)
                if held and held["mk"] == k:
                    joins.append((m, mac, int(held.get("jobs") or 0)))
                elif held or mac.get("blocked"):
                    wait = wait or "%s: %s" % (n, mac.get("blocked") or "reserved for %s" % held["mk"])
                else:
                    free.append((m, mac))
            if n in why and not mac.get("fresh") and (n, k) not in spent and k not in (mac.get("never") or {}) \
                    and (mac.get("allowed") is None or k in mac["allowed"]) \
                    and now - max(float(rec.get("wait_since") or now), float(mac.get("up_at") or 0)) < UNKNOWN_WAIT_S:
                wait = wait or "%s: no fresh answer, it may serve it" % n
        if not any(j[0] == m for j in joins):
            frees += free
        if local is not None and not asked and wait is None:      # no Studio can ever take it: Ingen's own control may
            frees.append((m, local))
        elif not asked and wait is None:
            skipped.append({"model": m, "reason": "; ".join("%s: %s" % x for x in why.items()) or "no Mac is configured"})
        elif wait:
            waits.append((m, wait))
    if joins and (joins[0][2] == 0 or not frees):
        m, mac, _ = joins[0]
        return out("switch", m, mac["name"], "joins the switch already asked for", mac.get("lane"))
    if frees:
        m, mac = frees[0]
        return out("switch", m, mac["name"], "BloomGauge allows it there", mac.get("lane"))
    if waits and waited < WAIT_CAP_S:
        return out("wait", why="%s: %s" % waits[0])
    skipped += [{"model": m, "reason": "no Mac could switch for %.0f h (%s)" % (WAIT_CAP_S / 3600, w)} for m, w in waits]
    return out("used_up", why="every model was tried or skipped")
