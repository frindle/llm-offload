"""Capacity-aware routing of a Darkbloom job across our three Macs (PURE: no network, no queue state; ollama-queue.py
does the I/O and passes facts in). Off unless MAC_ROUTER=1.

The problem it fixes: a job for a 29.8 GB model was pinned to the first Mac's lane, whose Darkbloom can never hold it,
and nothing ever tried the other Macs, so 139 jobs sat for days.

The rule, for a job that wants model M, Macs in order (Ingen = the queue's own local lane, then the extra lanes in
EXTRA_DARKBLOOM_LANES order, e.g. Sorna, Nublar):
  0. A PIN that can take the job wins (a pinned Mac that has M loaded or may load it).
  a. RESIDENT FIRST: a Mac whose probe shows M loaded and that is not busy (own job, unfinished requests; paid work
     counts on the Studios, never on Ingen: Darkbloom's me_first pauses its network serving while our requests arrive)
     -> send it there, first Mac in order (Ingen first). A busy loaded Mac loses to an idle Mac that could load M.
     Then INGEN: Ingen earns the least from paid serving, so it loads M (Darkbloom evicts its idle models) before any
     Studio is asked to switch. The order is a preference, never a wait: when Ingen cannot take M now (busy, a 429,
     down, excluded, too small) the next Mac in order loads it at once.
  b. TRY-LOAD: otherwise the Macs whose Darkbloom budget could ever hold M (a Mac that never can, by the model's size
     or by a "need X GB" it once answered, is skipped), in order. Darkbloom (mode both, me_first true with me_first_idle_minutes 5: it pauses network serving while our requests arrive and returns after 5 idle minutes) loads M on
     demand and evicts only IDLE models; when it cannot it answers HTTP 429 within about a second ("Provider capacity
     is temporarily unavailable", "Insufficient memory (21.1 GB free, need 29.8 GB) and all loaded models are actively
     serving"). That answer is "not now": the next Mac is tried at once and it is NOT a job failure. The try is one
     1-token request per (Mac, model), shared by every job waiting for that model.
  c. WAIT: every Mac refused -> the job stays pending (never failed, unless no Mac could EVER hold M by size: then the
     plan says "fail" with the reason). A load refusal sits that (Mac, model) out for a fixed COOLDOWN_S (5 min; Ingen
     and the Studios alike; a try that errors backs off 2 min doubling to 15 min); the job records why it waits
     (job["mac_router"]: reason, since, next_try_at, tries, wait_age_s, alerted) for status / the dashboard. A waiting
     row gets NO lanes: with the router on, a Mac-model job never spills over to the Unraid ollama lane or any other GPU.
  d. FORCED LOAD (jobs never sit for days): when no M job runs on any Mac, no load try of M is in flight, and M's oldest
     row has waited FORCE_WAIT_S (10 min) or FORCE_ROWS (5) rows of M are pending, ONE Mac that can hold M is RESERVED
     for M's batch (reserve_pick: a Mac with M loaded, then Ingen, then one not refusing M lately): plan() sends it
     no other model's new job, the queue releases its own pins of other models there, and once nothing of ours runs
     there the load of M is asked for (the same 1-token try, outside the backoff). M's rows then go there (plan tier
     "reserved") and a Studio pins M. The reservation ends (reserve_end) when the batch drains, when it runs on another
     Mac, when that Mac loses its probe, after RESERVE_CAP_S (then M rests RESERVE_REST_S, so one model cannot starve
     the others), or when that Mac refuses the forced load (it sits M out COOLDOWN_S; the next tick reserves another).
  e. ALERT: a row of M that has waited ALERT_WAIT_S (1 h) with no M job run on a Mac meanwhile raises ONE alert carrying
     the wait reason (the queue's INFRA alert path); it re-arms once an M job runs or M has no waiting row.
A pin (--host studio-db / a peer lane) wins whenever the pinned Mac can take the job; one that can never hold M (or
refused lately) is skipped (and logged), the job falls through to the router. Private rows (docsum, prompt jobs) only go to a peer with private_ok.
Fail closed on facts: a Mac with no fresh probe is not a target (it is not "resident", and it is not tried).
"""
import json
import os
import re
import urllib.error
import urllib.request

BACKOFF_BASE_S = 120.0
BACKOFF_CAP_S = 900.0
TRY_OK_TTL_S = 300.0          # a successful try counts as "resident" this long (the probes catch up by then)
TRY_TIMEOUT_S = 300.0         # a cold load of a 30 GB model can take minutes; the thread waits, the launch loop never does
WAIT_AGE_STEP_S = 60.0        # wait_age_s is rewritten (and the row saved) at most this often

# Sizes (GB) of models whose footprint is known; a "need X GB" answer from a Mac beats these. Env MAC_ROUTER_MODEL_GB
# (JSON {"model": gb}) overrides / extends. Unknown size = no size filter (the Mac is tried; its 429 teaches the size).
MODEL_GB_DEFAULT = {"qwen3.5-35b-a3b": 29.8, "inkling-2-mini": 29.0, "qwen3.8-27b": 14.4}
# Darkbloom budget (GB of one model) per Mac: the RAM its probe reports minus HEADROOM_GB. Override order: env
# MAC_ROUTER_BUDGET_GB (JSON {"local": 28, "sorna": 40}), then the peer's own "budget_gb" field, then RAM - headroom.
# No RAM known: Ingen BUDGET_LOCAL_GB, a peer None (no size filter; its 429 teaches the size).
BUDGET_LOCAL_GB = 28.0        # Ingen when its RAM is unknown
HEADROOM_GB = 8.0             # RAM kept for the OS and everything else; env MAC_ROUTER_HEADROOM_GB overrides
NEED_TTL_S = 86400.0          # a learned "need X GB" is forgotten after 24 h (a Mac's memory situation changes)
RECHECK_S = 30.0              # a wait with no backoff (try in progress, no probe, all busy) is looked at again after this
LOADING_MARGIN_S = 60.0       # a "loading" try older than the try timeout plus this is a lost thread: ignored

_NEED_RE = re.compile(r"need\s+([0-9]+(?:\.[0-9]+)?)\s*GB", re.I)
_FREE_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*GB\s+free", re.I)
_CAPACITY_RE = re.compile(r"capacity is temporarily unavailable|insufficient memory|actively serving|"
                          r"cannot load|model slot", re.I)


def enabled(env=None):
    env = os.environ if env is None else env
    return str(env.get("MAC_ROUTER") or "").strip().lower() in ("1", "true", "yes", "on")


def _json_map(env, key):
    try:
        raw = json.loads((env or os.environ).get(key) or "{}")
    except (TypeError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def model_key(model):
    """Lower-cased model id with a trailing quantisation / variant suffix kept: size lookups match by prefix."""
    return str(model or "").strip().lower()


def learned_need(needs, mac, model, now=None):
    """The "need X GB" this Mac answered for the model, if it is younger than NEED_TTL_S. needs = {(mac, model):
    {"gb", "at"}}."""
    e = (needs or {}).get((mac, model_key(model)))
    if not isinstance(e, dict) or e.get("gb") is None:
        return None
    if now is not None and not (0 <= now - float(e.get("at") or 0) <= NEED_TTL_S):
        return None
    return float(e["gb"])


def model_gb(model, needs=None, env=None, mac=None, now=None):
    """GB the model needs on `mac`: that Mac's own unexpired "need X GB" answer, else the configured / default size
    matched by case-insensitive prefix, else None (unknown)."""
    m = model_key(model)
    if not m:
        return None
    best = learned_need(needs, mac, m, now)
    table = dict(MODEL_GB_DEFAULT)
    table.update({model_key(k): float(v) for k, v in _json_map(env, "MAC_ROUTER_MODEL_GB").items()
                  if isinstance(v, (int, float)) and not isinstance(v, bool)})
    sized = None
    for k in sorted(table, key=len, reverse=True):
        if m == k or m.startswith(k):
            sized = table[k]
            break
    vals = [v for v in (best, sized) if v is not None]
    return max(vals) if vals else None


def _num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def headroom_gb(env=None):
    v = _num(_json_scalar((env if env is not None else os.environ).get("MAC_ROUTER_HEADROOM_GB")))
    return HEADROOM_GB if v is None else max(0.0, v)


def _json_scalar(raw):
    try:
        return json.loads(str(raw)) if raw not in (None, "") else None
    except ValueError:
        return None


def budget_gb(mac_name, env=None, ram_gb=None, peer_gb=None):
    """GB one model may take on this Mac: env MAC_ROUTER_BUDGET_GB, else the peer's own budget_gb, else the RAM its
    probe reported minus the headroom, else (Ingen only) BUDGET_LOCAL_GB, else None (unknown: no size filter)."""
    v = _num(_json_map(env, "MAC_ROUTER_BUDGET_GB").get(mac_name))
    if v is None:
        v = _num(peer_gb)
    if v is None and _num(ram_gb) and ram_gb > 0:
        v = max(0.0, float(ram_gb) - headroom_gb(env))
    if v is None and mac_name == "local":
        v = BUDGET_LOCAL_GB
    return v


def try_timeout_s(env=None):
    v = _num(_json_scalar((env if env is not None else os.environ).get("MAC_ROUTER_TRY_TIMEOUT_S")))
    return TRY_TIMEOUT_S if v is None or v <= 0 else v


def loading_expired(entry, now, env=None):
    """True when a "loading" try is older than the try timeout plus a margin (its thread was lost)."""
    return now - float((entry or {}).get("at") or 0) > try_timeout_s(env) + LOADING_MARGIN_S


def _excluded_keys(mac):
    """The model keys Darkbloom's placement exclusions refuse on this Mac (mac["excluded"], any iterable of ids)."""
    try:
        return {model_key(x) for x in (mac.get("excluded") or ())}
    except (TypeError, AttributeError):
        return set()


def can_ever_hold(mac, model, needs=None, env=None, now=None):
    """(ok, reason). A Mac can never hold M when BloomGauge there says its RAM is too small (mac["never"] {model_key:
    reason}), or when M's known size exceeds the Mac's Darkbloom budget. Every other BloomGauge refusal can clear: see
    not_now."""
    why = (mac.get("never") or {}).get(model_key(model))
    if why is not None:
        return False, "BloomGauge on %s: %s" % (mac.get("name"), why)
    need = model_gb(model, needs, env, mac.get("name"), now)
    bud = mac.get("budget_gb")
    if need is not None and bud is not None and need > bud:
        return False, "never fits: needs %.1f GB, its Darkbloom budget is about %.0f GB" % (need, bud)
    return True, None


def not_now(mac, model, needs=None, env=None, now=None):
    """PURE. Why M must not be loaded on this Mac now although it could hold it, else None: BloomGauge there refuses it for
    a reason that can clear (mac["refused_why"] {model_key: reason}), or, on Ingen, BloomGauge never gave its list
    (mac["list_seen"] False) and M's size is unknown, so nothing says it fits."""
    why = (mac.get("refused_why") or {}).get(model_key(model))
    if why is not None:
        return "BloomGauge on %s: %s" % (mac.get("name"), why)
    if mac.get("name") == "local" and mac.get("list_seen") is False \
            and model_gb(model, needs, env, "local", now) is None:
        return "no BloomGauge list from this Mac yet and the model's size is unknown"
    return None


def parse_refusal(status, body):
    """PURE. A Darkbloom capacity refusal -> {"need_gb", "free_gb", "why"}; None when this answer is not one
    (HTTP 429 with a capacity / memory message; a 429 with no readable body counts too)."""
    if status != 429:
        return None
    text = str(body or "")
    if text.strip() and not _CAPACITY_RE.search(text):
        return None
    need, free = _NEED_RE.search(text), _FREE_RE.search(text)
    msg = ""
    try:
        d = json.loads(text)
        e = d.get("error") if isinstance(d, dict) else None
        msg = (e.get("message") if isinstance(e, dict) else e) or (d.get("message") if isinstance(d, dict) else "") or ""
    except (ValueError, AttributeError):
        pass
    return {"need_gb": float(need.group(1)) if need else None, "free_gb": float(free.group(1)) if free else None,
            "why": (str(msg) or text).strip()[:200] or "HTTP 429 capacity"}


COOLDOWN_S = 300.0      # a load refusal on any Mac: that model sits out there for 5 min (LiteLLM-style fixed cooldown)
PIN_IDLE_S = 600.0      # a queue-made pin is released after this long with no pending/running job for the model there
PIN_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}$")
PIN_FAIL_BASE_S = 300.0     # a failed `autopilot pin|unpin` waits this long before the same (Mac, model, verb) is retried,
PIN_FAIL_CAP_S = 3600.0     # doubling to this cap (each try is an ssh connection and a line in that Mac's refused log)
FORCE_WAIT_S = 600.0        # a row of M waiting this long (no M job running on a Mac) forces one Mac to load M ...
FORCE_ROWS = 5              # ... and so do this many pending rows of M
RESERVE_CAP_S = 1800.0      # a reservation never lasts longer than this ...
RESERVE_REST_S = 600.0      # ... and after the cap M cannot be reserved again for this long (no model starves the others)
RESERVE_REST_CAP_S = 7200.0     # a reservation that ended with no job of M run doubles M's rest (10, 20, 40 ... min) up to this
PIN_GIVE_UP_FAILS = 6       # releasing a leftover pin (flag off / Mac left the lanes): after this many failed unpins the book entry is dropped
ALERT_WAIT_S = 3600.0       # a row of M waiting this long with no M job run on a Mac raises one alert


def note_cooldown(book, mac, model, now, why, need_gb=None, needs=None):
    """Like note_refusal, but the wait is the fixed COOLDOWN_S (no doubling). The job is never failed for it: the plan
    skips this (Mac, model) and the job goes to another Mac or waits."""
    ent = note_refusal(book, mac, model, now, why, need_gb, needs)
    ent["next_try_at"] = now + COOLDOWN_S
    return ent


def pin_step(pins, busy, loaded, foreign, last_busy, now, idle_s=PIN_IDLE_S, reserved=None, excluded=None):
    """PURE (mutates last_busy). The Autopilot pin actions for the Studios. -> [("pin"|"unpin", mac, model)].
    pins: {mac: {model: {...}}} the pins THIS QUEUE made (the only ones it may ever unpin); busy: {(mac, model_key):
    model} pending/running router jobs per Mac; loaded: {mac: set(model_key)} resident now (fresh probes only);
    foreign: {mac: set(model_key)} pins seen in that Mac's status that are not ours (never claimed, never released);
    reserved: {mac: model_key} Macs reserved for one model's batch (see the module doc, d.).
    A model is pinned once it is resident where its jobs go (after the first job loaded it); a pin of ours is released
    after idle_s without such a job, and at once (still only with no job of it there) on a Mac reserved for another
    model, which must drain to load that one. Nothing else is pinned on a reserved Mac. The local Mac is never pinned.
    excluded: {mac: set(model_key)} placement exclusions: such a (Mac, model) is never pinned."""
    out = []
    reserved = reserved or {}
    excluded = excluded or {}
    for (mac, mk), model in sorted(busy.items()):
        last_busy[(mac, mk)] = now
        if mac == "local" or not PIN_MODEL_RE.match(str(model or "")):
            continue
        if reserved.get(mac) not in (None, mk) or mk in {model_key(x) for x in (excluded.get(mac) or ())}:
            continue
        mine = {model_key(x) for x in (pins.get(mac) or {})}
        if mk in (loaded.get(mac) or ()) and mk not in mine and mk not in (foreign.get(mac) or ()):
            out.append(("pin", mac, model))
    for mac, d in sorted(pins.items()):
        for model in sorted(d):
            k = (mac, model_key(model))
            if k in busy:
                continue
            seen = last_busy.setdefault(k, now)           # a restart gives each pin a fresh idle window
            if now - seen >= idle_s or reserved.get(mac) not in (None, k[1]):
                out.append(("unpin", mac, model))
    return out


def pin_fail_backoff(fails):
    """Seconds before a failed pin/unpin of the same (Mac, model, verb) is tried again: 5 min doubling to 1 h."""
    try:
        n = max(1, int(fails))
    except (TypeError, ValueError):
        n = 1
    return min(PIN_FAIL_CAP_S, PIN_FAIL_BASE_S * (2 ** min(n - 1, 16)))


def rest_after_cap(zero_streak):
    """PURE. Seconds M rests after a capped reservation. zero_streak: how many capped reservations in a row ended with no M
    job run (before this one): 0 -> RESERVE_REST_S, then doubling, capped at RESERVE_REST_CAP_S."""
    try:
        n = max(0, int(zero_streak))
    except (TypeError, ValueError):
        n = 0
    return min(RESERVE_REST_CAP_S, RESERVE_REST_S * (2 ** min(n, 16)))


def force_due(rows, wait_s, now, rest_until=None):
    """PURE. Why M's batch must now be forced onto one Mac, or None. rows: pending rows of M the router looked at lately;
    wait_s: how long M's oldest such row has waited with no M job running on a Mac (None while an M job runs on a Mac or
    a load try of M is in flight); rest_until: M may not be reserved again before this (after a capped reservation)."""
    if not rows or wait_s is None or (rest_until is not None and now < rest_until):
        return None
    if wait_s >= FORCE_WAIT_S:
        return "a job for it has waited %d min" % int(wait_s // 60)
    if rows >= FORCE_ROWS:
        return "%d jobs for it are pending" % rows
    return None


def reserve_pick(model, macs, now, taken=(), forced_ref=None, refusals=None, needs=None, private=False,
                 prefer_private=False, env=None):
    """PURE. The Mac to reserve for M's batch, or None. A candidate has a fresh probe, takes the rows (private_ok when
    every row is private), can hold M by size, is not reserved for another model (taken) and is not sitting M out
    after refusing a forced load of it (forced_ref {(mac, model_key): until}). Order: M already loaded there, then Ingen, then
    private_ok when some rows are private, then not refusing M lately (refusals), then the configured order (Ingen
    first)."""
    mk = model_key(model)
    cands = []
    for i, m in enumerate(macs):
        n = m["name"]
        if not m.get("fresh") or n in taken:
            continue
        if private and not m.get("takes_private", False):
            continue
        if not can_ever_hold(m, model, needs, env, now)[0] or mk in _excluded_keys(m) or not_now(m, model, needs, env, now):
            continue
        if float((forced_ref or {}).get((n, mk)) or 0) > now:
            continue
        loaded = mk in {str(x).lower() for x in (m.get("loaded") or ())}
        backoff = float(((refusals or {}).get((n, mk)) or {}).get("next_try_at") or 0) > now
        cands.append((not loaded, n != "local", bool(prefer_private) and not m.get("takes_private", False), backoff, i, n))
    return min(cands)[-1] if cands else None


def reserve_end(resv, now, rows, running_here, running_elsewhere, ready_here, fresh, excluded=False):
    """PURE. (code, why) when reservation resv ({"at", ...}) of a Mac for M's batch ends now, else None. code "cap" means
    M then rests RESERVE_REST_S. rows: pending rows of M; running_here / running_elsewhere: M jobs running on that Mac /
    on another Mac; ready_here: M is resident there or a try loaded it lately; fresh: that Mac has a fresh probe;
    excluded: Darkbloom's placement exclusions or BloomGauge now refuse M there. A reservation restored after a restart carries
    "grace_until": until then "no fresh probe" and "the batch is done" do not end it (nothing has been probed or looked at
    yet)."""
    grace = now < float(resv.get("grace_until") or 0)
    if excluded:
        return "excluded", "Darkbloom or BloomGauge refuses the model on that Mac"
    if not fresh and not grace:
        return "stale", "no fresh probe of that Mac"
    if not rows and not running_here and not grace:
        return "done", "the batch is done"
    if now - float(resv.get("at") or now) >= RESERVE_CAP_S:
        return "cap", "the %d min cap is reached" % int(RESERVE_CAP_S // 60)
    if running_elsewhere and not running_here and not ready_here:
        return "elsewhere", "the batch runs on another Mac"
    return None


def forced_try_due(resv, now, drained, ready_here, loading):
    """PURE. True when the reserved Mac should now be asked to load M: nothing of ours runs or is pinned there (drained),
    M is not there yet, no try of M is in flight there, and the last forced try is COOLDOWN_S old."""
    if ready_here or loading or not drained:
        return False
    last = resv.get("fired_at")
    return last is None or now - float(last) >= COOLDOWN_S


def backoff_s(fails):
    """Seconds to back a (Mac, model) off after its `fails`-th consecutive refusal: 120, 240, 480, 900, 900 ..."""
    try:
        n = max(1, int(fails))
    except (TypeError, ValueError):
        n = 1
    return min(BACKOFF_CAP_S, BACKOFF_BASE_S * (2 ** (n - 1)))


def note_refusal(book, mac, model, now, why, need_gb=None, needs=None):
    """PURE-ish (mutates `book` {(mac, model): {...}} and `needs` {model: gb}). Records one refusal; returns the entry."""
    k = (mac, model_key(model))
    prev = book.get(k) or {}
    fails = int(prev.get("fails") or 0) + 1
    ent = {"at": now, "fails": fails, "next_try_at": now + backoff_s(fails), "why": str(why)[:200], "need_gb": need_gb}
    book[k] = ent
    if need_gb is not None and needs is not None:
        needs[k] = {"gb": float(need_gb), "at": now}
    return ent


def clear_refusal(book, mac, model):
    book.pop((mac, model_key(model)), None)


def _decision(action, mac, tier, reason, skipped, pin_over, next_try_at=None):
    return {"action": action, "mac": mac, "tier": tier, "reason": reason, "skipped": skipped, "next_try_at": next_try_at,
            "pin_overridden": pin_over}


def plan(model, macs, now, refusals=None, tries=None, needs=None, private=False, pin=None, env=None, reserved=None):
    """PURE. Where should a job for `model` go now?
    macs: ordered [{"name", "loaded": set|None (lower-cased ids; None = unknown), "fresh": bool, "budget_gb",
                    "takes_private": bool, "lane", "busy": falsy | why (an own job runs there, unfinished requests, paid
                    work holding it)}].
    refusals: {(mac, model): {"next_try_at", "fails", "why", "need_gb"}}; tries: {(mac, model): {"state": "loading"|"ok",
    "at"}} (a try thread running / a recent success); needs: {(mac, model): {"gb", "at"}}; pin: a mac name the job asked
    for. The order: 1. a pin that can take the job wins (loaded there, or loadable there). 2. a Mac with the model loaded
    that is not busy (Ingen first). 3. the Macs in order that could hold it (Ingen first, then the Studios), a busy Mac
    only when no idle one is left. A loaded Mac that is busy while another eligible Mac is idle does not win.
    -> {"action": "go"|"try"|"wait"|"fail", "mac", "tier": "pin"|"reserved"|"resident"|"loaded"|"try-load"|None, "reason",
        "skipped": {mac: why}, "next_try_at" (always set on a wait), "pin_overridden": why|None}. "fail": no Mac can
    ever hold the model (by size); the caller fails the job with the reason. reserved: {mac: model_key} Macs reserved
    for one model's batch: another model's job is never sent there, and M's own reserved Mac wins once M is there."""
    refusals, tries, reserved = refusals or {}, tries or {}, reserved or {}
    mk = model_key(model)
    skipped, pin_over = {}, None
    order = list(macs)
    usable, may_take, held = [], [], []
    for m in order:
        n = m["name"]
        if private and not m.get("takes_private", False):
            skipped[n] = "private row: peer needs private_ok"
            continue
        if mk in _excluded_keys(m):
            skipped[n] = "Darkbloom excludes it there (placement exclusion)"
            held.append(m)                  # a setting that can change: the job waits, it is not failed
            if pin and n == pin:
                pin_over = "pinned to %s but Darkbloom excludes it there" % n
            continue
        if reserved.get(n) not in (None, mk):
            skipped[n] = "reserved for the %s batch" % reserved[n]
            held.append(m)
            if pin and n == pin:
                pin_over = "pinned to %s but it is reserved for the %s batch" % (n, reserved[n])
            continue
        may_take.append(m)
        ok, why = can_ever_hold(m, model, needs, env, now)
        if ok:
            why = not_now(m, model, needs, env, now)
            if why:
                ok = False
                held.append(m)              # it can clear: the job waits, it is not failed
        if not ok:
            skipped[n] = why
            if pin and n == pin:
                pin_over = "pinned to %s but not usable there: %s" % (n, why)
            continue
        usable.append(m)

    def cooling(m):
        r = refusals.get((m["name"], mk))
        return bool(r and r.get("next_try_at", 0) > now)

    def loaded_on(m):
        # a cooldown (its chat calls failed there) outranks "resident": a Mac whose probe is fine must not be re-picked at once
        return bool(m.get("fresh")) and isinstance(m.get("loaded"), (set, frozenset, list, tuple)) \
            and mk in {str(x).lower() for x in m["loaded"]} and not cooling(m)

    def try_state(m):
        """"backoff" (refused / cooling down recently), "ok" (a recent successful try), "loading" (a live try) or None (tryable)."""
        if cooling(m):
            return "backoff"
        t = tries.get((m["name"], mk)) or {}
        if t.get("state") == "ok" and 0 <= now - float(t.get("at") or 0) <= TRY_OK_TTL_S:
            return "ok"
        if t.get("state") == "loading" and not loading_expired(t, now, env):
            return "loading"
        return None

    soonest = [None]

    def note_backoff(m):
        r = refusals[(m["name"], mk)]
        soonest[0] = min(soonest[0], r["next_try_at"]) if soonest[0] else r["next_try_at"]
        skipped[m["name"]] = "refused (%s)" % str(r.get("why") or "capacity")[:100]

    def go(m, tier, reason):
        return _decision("go", m["name"], tier, reason, skipped, pin_over)

    # 1. a pin that can take the job always wins
    pm = next((m for m in usable if pin and m["name"] == pin and m.get("fresh")), None)
    if pm is not None:
        if loaded_on(pm):
            return go(pm, "pin", "%s is loaded on %s (pinned)" % (model, pm["name"]))
        st = try_state(pm)
        if st == "ok":
            return go(pm, "loaded", "%s was loaded on %s by a try (pinned)" % (model, pm["name"]))
        if st == "loading":
            return _decision("wait", pm["name"], "try-load", "loading %s on %s (try in progress)" % (model, pm["name"]),
                             skipped, pin_over, now + RECHECK_S)
        if st is None:
            return _decision("try", pm["name"], "try-load", "trying to load %s on %s (pinned)" % (model, pm["name"]),
                             skipped, pin_over)
        note_backoff(pm)                        # the pinned Mac refused lately: the router's order takes over
        pin_over = "pinned to %s but it refused the load lately" % pm["name"]
    # 1b. the Mac reserved for M's batch, once M is there (resident, or a forced try loaded it) and it is free
    for m in usable:
        if reserved.get(m["name"]) == mk and m.get("fresh") and not m.get("busy"):
            if loaded_on(m) or try_state(m) == "ok":
                return go(m, "reserved", "%s is loaded on %s (reserved for this batch)" % (model, m["name"]))
    # 2. loaded and free: first Mac in the configured order (Ingen first)
    resident = [m for m in may_take if loaded_on(m)]
    free_res = [m for m in resident if not m.get("busy") and not m.get("unfinished")]
    if free_res:
        pick = free_res[0]
        return go(pick, "resident", "%s is loaded on %s" % (model, pick["name"]))
    # Ingen with requests in flight (never "busy": nobody waits for Ingen) ranks after a free loaded Mac, before any load elsewhere
    soft_res = [m for m in resident if not m.get("busy")]
    if soft_res:
        pick = soft_res[0]
        return go(pick, "resident", "%s is loaded on %s (%d unfinished request(s), never waits)" % (model, pick["name"], pick["unfinished"]))
    # a loaded Mac is busy: it only wins when no other eligible Mac is idle
    busy_res = resident
    for m in busy_res:
        skipped[m["name"]] = "loaded but busy (%s)" % m["busy"]
    # 3. try-load / recent-success in order; a busy Mac is passed over while an idle one is left
    idle = [m for m in usable if m.get("fresh") and not m.get("busy")]
    for m in usable:
        n = m["name"]
        if not m.get("fresh"):
            skipped[n] = "no fresh probe of that Mac"
            continue
        if m.get("busy"):
            if n not in skipped:
                skipped[n] = "busy (%s)" % m["busy"]
            if idle or m in busy_res:
                continue
        st = try_state(m)
        if st == "ok":
            return go(m, "loaded", "%s was loaded on %s by a try" % (model, n))
        if st == "loading":
            return _decision("wait", n, "try-load", "loading %s on %s (try in progress)" % (model, n), skipped, pin_over,
                             now + RECHECK_S)
        if st == "backoff":
            note_backoff(m)
            continue
        return _decision("try", n, "try-load", "trying to load %s on %s" % (model, n), skipped, pin_over)
    if busy_res:                                # nobody idle could take it: the busy loaded Mac, the launch loop waits for it
        pick = busy_res[0]
        d = go(pick, "resident", "%s is loaded on %s (busy: %s)" % (model, pick["name"], pick["busy"]))
        d["alts"] = [m["name"] for m in busy_res[1:]]     # the other busy Macs: each may admit a guarded second job
        return d
    # c. nothing now
    if may_take and not usable and not any(can_ever_hold(m, model, needs, env, now)[0] for m in held):
        why = "; ".join("%s: %s" % (k, v) for k, v in skipped.items())
        return _decision("fail", None, None, ("no Mac can ever hold %s (%s)" % (model, why))[:400], skipped, pin_over)
    why = "; ".join("%s: %s" % (k, v) for k, v in skipped.items()) or "no Mac available"
    return _decision("wait", None, None, ("no Mac can take %s now (%s)" % (model, why))[:400], skipped, pin_over,
                     soonest[0] if soonest[0] else now + RECHECK_S)


def wait_record(prev, decision, now):
    """PURE. The job's recorded wait (job["mac_router"]) after a decision: since is kept while the job keeps waiting,
    wait_age_s is rewritten at most every WAIT_AGE_STEP_S. -> (record, changed). A "go" decision clears the wait
    (record None); the winning lane is stamped under "last" for the status."""
    if decision["action"] == "go":
        return None, prev is not None
    prev = prev or {}
    rec = {"since": prev.get("since") or now, "reason": decision["reason"], "next_try_at": decision.get("next_try_at"),
           "tries": int(prev.get("tries") or 0) + (1 if decision["action"] == "try" else 0),
           "skipped": decision.get("skipped") or {}, "pin_overridden": decision.get("pin_overridden")}
    if prev.get("alerted"):
        rec["alerted"] = True             # the 1 h alert went out for this wait: a restart must not send it again
    age = int(now - rec["since"])
    last_age = prev.get("wait_age_s")
    rec["wait_age_s"] = age if (last_age is None or age - last_age >= WAIT_AGE_STEP_S) else last_age
    keys = ("reason", "tries", "pin_overridden", "wait_age_s")      # next_try_at is kept fresh but never forces a save
    changed = any(rec[k] != prev.get(k) for k in keys) or "since" not in prev
    if not changed and prev.get("next_try_at") is not None:
        rec["next_try_at"] = prev["next_try_at"]          # a saved row keeps its stored value until something else changes
    return rec, changed


def _scrub(text, key):
    """`text` without the api key (a server may echo the request's Authorization header)."""
    t = str(text or "")
    k = str(key or "").strip()
    return t.replace(k, "[key]") if len(k) >= 4 else t


def try_load(base, key, model, post=None, timeout=None):
    """One 1-token chat request that makes Darkbloom load `model` on demand. -> {"state": "ok"} |
    {"state": "refused", "need_gb", "free_gb", "why"} (HTTP 429 capacity: not a failure) | {"state": "error", "why"}.
    `post(url, headers, body_bytes, timeout) -> (status, text)` is injectable; never raises."""
    post = post or _http_post
    url = str(base).rstrip("/") + "/v1/chat/completions"
    body = json.dumps({"model": model, "messages": [{"role": "user", "content": "ok"}], "max_tokens": 1,
                       "stream": False}).encode()
    headers = {"Content-Type": "application/json", "Authorization": "Bearer " + str(key or "")}
    try:
        status, text = post(url, headers, body, TRY_TIMEOUT_S if timeout is None else timeout)
    except Exception as e:  # noqa: BLE001
        return {"state": "error", "why": "%s (request failed)" % type(e).__name__}     # never the text: it can quote the key
    if status is not None and 200 <= status < 300:
        return {"state": "ok"}
    ref = parse_refusal(status, text)
    if ref:
        ref["why"] = _scrub(ref.get("why"), key)
        return {"state": "refused", **ref}
    return {"state": "error", "why": "HTTP %s (unexpected answer)" % (status if isinstance(status, int) else "?")}


def _http_post(url, headers, body, timeout):
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            txt = e.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            txt = ""
        return e.code, txt
