"""Job size against a lane's prompt cap: learn the cap, admit a job or route it elsewhere, and handle a prompt-too-long
end. PURE: no network, no queue state of its own; ollama-queue.py passes in the state slice and does the I/O.

Why (2026-12-01): a Darkbloom relay on a Mac refuses a prompt over its max (16000 tokens on one Mac). mini_ctx cuts the
context to fit and, if the task still does not, the run ends `FAIL prompt-too-long ... class=SIZE`. Nothing knew the cap
before the first refusal, so a job too big for a lane was launched to fail, and a retry on the same lane failed the same way.

1. Per-lane cap. cap(lane) = a value learned from a refusal (kept in state["lane_caps"], expires after CAP_TTL_S so a
   relay whose cap was raised is not trusted forever) else the config default (queue_config.lane_prompt_cap_default)
   else 0 = unknown. Unknown means "takes any size": nothing is blocked on a guess.
2. Admission. A job's token estimate is compared with each candidate lane's cap. Lanes that fit keep their order; if none
   fits, the job gets a "too big for every lane: split it" reason instead of a launch.
3. A run that ended prompt-too-long is requeued ONCE to a lane with a strictly larger cap (never the lane that refused it);
   with none, or on a second refusal, it is needs-split with the estimate and the largest cap in the reason.
   INFRA and MODEL failures are not touched here.
"""
import re

CAP_TTL_S = 7 * 86400.0
START_MARGIN = 0.9          # mini's context ceiling starts at this share of the lane's cap (mini_ctx CAP_MARGIN)
MINI_DEFAULT_CEILING = 32000  # mini_ctx.CtxConfig.ceiling_tokens

# The relay's own refusal text ("about N tokens ... takes at most M per request", mini_ctx _CAP_NUMS_RE) and the line
# mini_ctx prints to the livelog when it cuts the context ("host cap M, host estimate N"). The cap is group 1 of either.
_CAP_RES = (re.compile(r"about \d+ tokens.*?takes at most (\d+)", re.S),
            re.compile(r"host cap (\d+)"),
            re.compile(r"takes at most (\d+) tokens per request"))
_TOO_LONG_RE = re.compile(r"prompt-too-long|PromptTooLong")


def parse_cap(text):
    """The host's prompt cap (int) named in a relay refusal or a mini livelog line, the LAST one in `text`; None if none."""
    best = None
    for rx in _CAP_RES:
        for m in rx.finditer(text or ""):
            if best is None or m.start() >= best[0]:
                best = (m.start(), int(m.group(1)))
    return best[1] if best and best[1] > 0 else None


def is_prompt_too_long(text):
    """True when a failure detail/line says the run ended because the host refused the prompt as too long."""
    return bool(_TOO_LONG_RE.search(text or ""))


def learn(caps, lane, cap, now, job_id=None):
    """-> new {lane: {cap, at, job}} with `cap` recorded for `lane` (the input is not changed). A non-positive cap or a
    missing lane changes nothing."""
    out = {k: dict(v) for k, v in (caps or {}).items() if isinstance(v, dict)}
    if lane and isinstance(cap, int) and cap > 0:
        out[lane] = {"cap": cap, "at": now, "job": job_id}
    return out


def lane_cap(lane, caps, default=0, now=0.0, ttl=CAP_TTL_S):
    """Max prompt tokens for `lane`: the learned value while fresh, else `default`, else 0 (unknown)."""
    rec = (caps or {}).get(lane)
    if isinstance(rec, dict) and isinstance(rec.get("cap"), int) and rec["cap"] > 0:
        if not now or not rec.get("at") or now - float(rec["at"]) <= ttl:
            return rec["cap"]
    return default if isinstance(default, int) and default > 0 else 0


def fits(est, cap):
    """A job of `est` tokens fits a lane of `cap`: unknown cap (0), unknown estimate (0), or est <= cap."""
    return not cap or not est or est <= cap


def start_ceiling(cap, default=MINI_DEFAULT_CEILING, margin=START_MARGIN):
    """The context ceiling mini should START with on a lane of `cap`: never above its usual default, so a
    lane with a bigger cap still keeps the default and an unknown cap (0/None) changes nothing."""
    try:
        cap = int(cap or 0)
    except (TypeError, ValueError):
        return default
    return min(default, int(cap * margin)) if cap > 0 else default


def ceiling_from_env(env):
    """start_ceiling for the cap the queue put in MINI_LANE_PROMPT_CAP; None when it is unset or not a number (the caller
    then adds no override and mini keeps its own default)."""
    try:
        cap = int((env or {}).get("MINI_LANE_PROMPT_CAP") or 0)
    except (TypeError, ValueError):
        return None
    return start_ceiling(cap) if cap > 0 else None


def _largest(lanes, caps_by_lane):
    known = [(caps_by_lane.get(l) or 0, l) for l in lanes if caps_by_lane.get(l)]
    return max(known) if known else (0, None)


def too_big_reason(est, lanes, caps_by_lane):
    cap, lane = _largest(lanes, caps_by_lane)
    return (f"too big for every lane: split it (estimate {est} tokens; largest cap {cap} on {lane})" if cap
            else f"too big for every lane: split it (estimate {est} tokens)")


def admit(est, lanes, caps_by_lane, avoid=()):
    """PURE admission. `lanes`: candidate lane names in preference order (already limited to lanes that serve the job's
    model); `caps_by_lane`: {lane: cap or 0}; `avoid`: lanes this job must not use. -> {"action": "ok"|"reject",
    "lanes": fitting lanes in the given order, "reason": str|None}. "ok" with the same list when nothing is known
    about size; "reject" only when at least one candidate remains after `avoid` and none of them fits."""
    cands = [l for l in lanes if l not in set(avoid or ())]
    ok = [l for l in cands if fits(est, caps_by_lane.get(l) or 0)]
    if ok or not cands:
        return {"action": "ok", "lanes": ok, "reason": None}
    return {"action": "reject", "lanes": [], "reason": too_big_reason(est, cands, caps_by_lane)}


def reroute_decide(est, failed_lane, lanes, caps_by_lane, already_rerouted=False):
    """PURE. A run just ended prompt-too-long on `failed_lane`. -> {"action": "reroute", "lane": L} when a lane in `lanes`
    (those that serve the job's model) has a known cap strictly larger than the failed lane's and the job fits it,
    and the job has not been rerouted before, or else a lane with no cap on record; else {"action": "needs-split", "reason": ...} naming the estimate and the
    largest cap. Never the same lane; at most one reroute per job (never a loop). The failed lane's cap is the refusal's
    (learned), falling back to 0 when unknown, in which case any other lane with a known cap counts as larger."""
    failed_cap = caps_by_lane.get(failed_lane) or 0
    others = [l for l in lanes if l != failed_lane]
    cap, lane = _largest(list(lanes), caps_by_lane)
    if already_rerouted:
        why = "already tried one larger lane"
    else:
        for l in others:
            c = caps_by_lane.get(l) or 0
            if c and c > failed_cap and fits(est, c):
                return {"action": "reroute", "lane": l}
        for l in others:                        # no cap on record = no refusal seen there: the Studios have none
            if failed_cap and not caps_by_lane.get(l):
                return {"action": "reroute", "lane": l}
        why = "no larger-cap lane serves it" if not others or not any(caps_by_lane.get(l) for l in others) \
            else "no larger-cap lane fits it"
    big = f"largest cap {cap} on {lane}" if cap else "no lane cap known"
    return {"action": "needs-split",
            "reason": f"needs-split: prompt too long for lane {failed_lane} (cap {failed_cap or 'unknown'}); "
                      f"estimate {est} tokens, {big}; {why}: split the task"}


# TODO (step 4, bake-off-informed slice sizes): a per-model RELIABLE size (the prompt size a model still follows well,
# below the lane's hard cap) plugs in here. reliable_size(model) -> tokens or None; admit() would then compare the
# estimate with min(cap, reliable) and a slice planner would cut to it. Nothing reads it yet: None = no preference.
def reliable_size(model):
    return None
