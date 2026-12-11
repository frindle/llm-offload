"""Providers: one page showing every AI provider the queue can send work to and whether each is ready.

  GET  /providers        the page (polls /api/providers every 15 s)
  GET  /api/providers    {"ok", "now", "providers": [{"id", "name", "status", "why", "detail"}]}
status is ready, partial, off or error. build() is pure: it takes zero-argument callables and never raises.
A source that raises becomes an error card (only the exception class name is shown). Keys, tokens and passwords
are never carried: build() copies a fixed set of fields and turns every key-like field into a yes/no."""
import calendar
import re
import urllib.parse
from datetime import datetime

RECENT_ROWS = 15
_LOG_ID = re.compile(r"ca-[0-9]{14}-[0-9]{1,10}")
IDS = ("local", "darkbloom", "anthropic")


def _num(v, default=0.0):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else default


def _s(v, cap=200):
    return str(v)[:cap] if v is not None else ""


def _safe_url(u):
    """A URL without credentials, query or fragment."""
    try:
        p = urllib.parse.urlsplit(str(u or ""))
        host = p.netloc.rsplit("@", 1)[-1]
        return _s((p.scheme + "://" if p.scheme else "") + host + p.path.rstrip("/"))
    except ValueError:
        return ""


def paid_recent(text, n=RECENT_ROWS):
    """The last n rows (newest first) of prompt_paid's ledger text: utc time, job id, app, in tokens, out tokens, cost,
    model, role, optional R. Malformed lines are skipped, never fatal."""
    rows = []
    for ln in str(text or "").splitlines():
        c = ln.rstrip("\r").split("\t")
        try:
            if len(c) < 6:
                raise ValueError("short row")
            datetime.strptime(c[0], "%Y-%m-%dT%H:%M:%SZ")
            tin, tout, cost = int(c[3]), int(c[4]), float(c[5])
            if tin < 0 or tout < 0 or not 0 <= cost < 1e12:
                raise ValueError("bad number")
        except ValueError:
            continue
        rows.append({"time": c[0], "job": _s(c[1], 80), "app": _s(c[2], 60), "in_tokens": tin, "out_tokens": tout,
                     "cost_usd": cost, "model": _s(c[6], 80) if len(c) > 6 else "",
                     "role": _s(c[7], 20) if len(c) > 7 else "", "reserved": len(c) > 8 and c[8] == "R"})
    return rows[-n:][::-1]


def _local(src):
    hosts = []
    for h in (src or {}).get("hosts") or []:
        if not isinstance(h, dict):
            continue
        models = [{"name": _s(m.get("name"), 120), "size_gb": _num(m.get("size_gb"))}
                  for m in h.get("models") or [] if isinstance(m, dict)]
        up = bool(h["up"]) if "up" in h else bool(models)
        hosts.append({"name": _s(h.get("name"), 80), "url": _safe_url(h.get("url")), "up": up, "models": models,
                      "used_gb": _num(h.get("used_gb")), "total_gb": _num(h.get("total_gb"))})
    n_up = sum(1 for h in hosts if h["up"])
    if not hosts:
        status, why = "off", "no hosts configured"
    elif n_up == len(hosts):
        status, why = "ready", "%d of %d hosts up" % (n_up, len(hosts))
    elif n_up:
        status, why = "partial", "%d of %d hosts up" % (n_up, len(hosts))
    else:
        status, why = "partial", "no host is up"
    return status, why, {"hosts": hosts}


def _darkbloom(src):
    src = src or {}
    key_set, base_set = bool(src.get("key_set")), bool(src.get("base_set"))
    st = src.get("status") if isinstance(src.get("status"), dict) else {}
    failing = st.get("daemon_running") is False
    lane = "daemon stopped" if failing else ("running" if st.get("daemon_running") else "status unavailable")
    host = src.get("host") if isinstance(src.get("host"), dict) else None
    detail = {"key_set": key_set, "key_from": _s(src.get("key_from"), 20) if key_set else "",
              "base_set": base_set, "base_url": _safe_url(src.get("base_url")), "lane_state": lane,
              "warm_models": [_s(w, 120) for w in st.get("warm") or []],
              "lane_hosts": [_safe_url(h) for h in src.get("lane_hosts") or []],
              "host": {"name": _s(host.get("name"), 80), "used_gb": _num(host.get("used_gb")),
                       "total_gb": _num(host.get("total_gb")),
                       "models": [_s(m.get("name"), 120) for m in host.get("models") or [] if isinstance(m, dict)]}
              if host else None}
    if not key_set:
        return "off", "no key set", detail
    if not base_set:
        return "partial", "no base URL", detail
    if failing:
        return "partial", "lane daemon stopped", detail
    return "ready", "key and base URL set" + ("" if st else " (status unavailable)"), detail


def _paid(src):
    """The app fallback half of the Anthropic card: (on, detail)."""
    src = src or {}
    if not src.get("code_present"):
        return False, {"code_present": False, "key_present": False, "apps": []}
    key = bool(src.get("key_present"))
    caps = src.get("caps") if isinstance(src.get("caps"), (list, tuple)) and len(src.get("caps")) == 2 else (0, 0)
    b = src.get("burn") if isinstance(src.get("burn"), dict) else {}
    return key, {"code_present": True, "key_present": key, "apps": sorted(_s(a, 60) for a in src.get("apps") or []),
                 "model": _s(src.get("model"), 80), "shadow_model": _s(src.get("shadow"), 80),
                 "day_cap_usd": _num(caps[0]), "month_cap_usd": _num(caps[1]),
                 "day_usd": _num(b.get("day_usd")), "month_usd": _num(b.get("month_usd")),
                 "calls_today": int(_num(b.get("calls_today"))), "calls_month": int(_num(b.get("calls_month")))}


def _paid_rows(src):
    rows = []
    for r in ((src or {}).get("recent") or [])[:RECENT_ROWS]:
        if not isinstance(r, dict):
            continue
        try:
            ts = calendar.timegm(datetime.strptime(_s(r.get("time"), 24), "%Y-%m-%dT%H:%M:%SZ").timetuple())
        except ValueError:
            ts = 0
        job = _s(r.get("job"), 80)
        rows.append({"started": float(ts), "from": _s(r.get("app"), 60) or "app", "name": job, "model": _s(r.get("model"), 80),
                     "status": _s(r.get("role"), 20) + (" (reserved)" if r.get("reserved") else ""),
                     "cost_usd": _num(r.get("cost_usd")),
                     "log_url": "/api/jobs/%s/livelog" % urllib.parse.quote(job, safe="") if job else None})
    return rows


def _api_calls(src):
    """The Mac half of the Anthropic card: (on, detail, rows)."""
    src = src or {}
    m, t = src.get("month") or {}, src.get("today") or {}
    n = int(_num(m.get("calls")))
    running = len(src.get("running") or [])
    detail = {"month_calls": n, "month_spent_usd": _num(m.get("spent_usd")), "month_cap_usd": m.get("cap_usd") if
              isinstance(m.get("cap_usd"), (int, float)) and not isinstance(m.get("cap_usd"), bool) else None,
              "today_calls": int(_num(t.get("calls"))), "today_cost_usd": _num(t.get("cost_usd")), "running": running}
    runs = [c for c in list(src.get("running") or []) + list(src.get("recent") or []) if isinstance(c, dict)]
    rows = [{"started": _num(c.get("started")), "from": "mac", "name": _s(c.get("name") or c.get("id"), 80),
             "model": _s(c.get("model"), 64), "status": _s(c.get("state"), 20),
             "cost_usd": c.get("cost_usd") if isinstance(c.get("cost_usd"), (int, float)) else None,
             "log_url": "/api/api-calls/%s/log" % c["id"]
             if isinstance(c.get("id"), str) and _LOG_ID.fullmatch(c["id"]) else None} for c in runs]
    return n > 0 or running > 0, detail, rows


def _anthropic(paid, calls):
    """One card for both callers of the same Anthropic account and monthly credit. Each argument is a source value or
    the exception its source raised; a broken half is named and the other half still shows."""
    broken = {}
    fb_on, fb, mac_on, mac, rows = False, None, False, None, []
    if isinstance(paid, Exception):
        broken["app fallback"] = type(paid).__name__
    else:
        fb_on, fb = _paid(paid)
        rows += _paid_rows(paid)
    if isinstance(calls, Exception):
        broken["Mac runs"] = type(calls).__name__
    else:
        mac_on, mac, mrows = _api_calls(calls)
        rows += mrows
    rows.sort(key=lambda r: r["started"], reverse=True)
    mac = mac or {}
    fb = fb or {}
    cap = mac.get("month_cap_usd")
    detail = {"month_spent_usd": mac.get("month_spent_usd", 0.0) + fb.get("month_usd", 0.0), "month_cap_usd": cap,
              "month_calls": mac.get("month_calls", 0) + fb.get("calls_month", 0),
              "today_calls": mac.get("today_calls", 0) + fb.get("calls_today", 0),
              "today_cost_usd": mac.get("today_cost_usd", 0.0) + fb.get("day_usd", 0.0),
              "running": mac.get("running", 0), "broken": broken,
              "mac": None if "Mac runs" in broken else dict(mac, on=mac_on),
              "fallback": None if "app fallback" in broken else dict(fb, on=fb_on),
              "recent": rows[:RECENT_ROWS]}
    parts = []
    if "Mac runs" in broken:
        parts.append("Mac runs unavailable (%s)" % broken["Mac runs"])
    else:
        parts.append("Mac runs " + ("ready" if mac_on else "off (no calls this month)"))
    if "app fallback" in broken:
        parts.append("app fallback unavailable (%s)" % broken["app fallback"])
    elif not fb.get("code_present"):
        parts.append("app fallback off (not in this image)")
    elif not fb_on:
        parts.append("app fallback off (no key on the queue)")
    elif not fb.get("apps"):
        parts.append("app fallback ready but no apps allowed")
    else:
        parts.append("app fallback ready")
    why = "; ".join(parts)
    if len(broken) == 2:
        return "error", why, detail
    if broken:
        return "partial", why, detail
    return ("ready" if (mac_on or fb_on) else "off"), why, detail


_CARDS = (("local", "Local Ollama hosts", ("hosts",), _local), ("darkbloom", "Darkbloom (paid network lane)", ("darkbloom",), _darkbloom),
          ("anthropic", "Anthropic API", ("paid", "api_calls"), _anthropic))


def build(sources, now):
    out = []
    for pid, name, keys, fn in _CARDS:
        vals = []
        for k in keys:
            try:
                vals.append(sources[k]())
            except Exception as e:  # noqa: BLE001 -- one broken source must not take down the others
                vals.append(e)
        try:
            if len(keys) == 1:
                if isinstance(vals[0], Exception):
                    raise vals[0]
                status, why, detail = fn(vals[0])
            else:
                status, why, detail = fn(*vals)
        except Exception as e:  # noqa: BLE001
            status, why, detail = "error", type(e).__name__, {}
        out.append({"id": pid, "name": name, "status": status, "why": why, "detail": detail})
    return {"ok": True, "now": now, "providers": out}


PAGE_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Providers</title>
<style>
  :root {
    --bg: #f5f6f8; --surface: #ffffff; --surface-2: #eef1f4; --line: #dde2e8;
    --fg: #17202b; --muted: #5b6676; --accent: #0e6a75;
    --run: #18794a; --run-bg: #e2f3e9; --warn: #8f5600; --warn-bg: #fcefd8;
    --bad: #b42318; --bad-bg: #fde7e4; --info: #38598a; --info-bg: #e6edf7;
    --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
    --mono: ui-monospace, "SF Mono", Menlo, Consolas, monospace;
    color-scheme: light;
  }
  @media (prefers-color-scheme: dark) { :root:not([data-theme="light"]) {
    --bg: #0f1318; --surface: #161b22; --surface-2: #1c232c; --line: #2a323d;
    --fg: #e5e9ef; --muted: #97a2b0; --accent: #5bbcc8;
    --run: #56c690; --run-bg: #11301f; --warn: #f0b452; --warn-bg: #33260e;
    --bad: #ff8172; --bad-bg: #3b1714; --info: #93b2e8; --info-bg: #1a2639;
    color-scheme: dark; } }
  :root[data-theme="dark"] {
    --bg: #0f1318; --surface: #161b22; --surface-2: #1c232c; --line: #2a323d;
    --fg: #e5e9ef; --muted: #97a2b0; --accent: #5bbcc8;
    --run: #56c690; --run-bg: #11301f; --warn: #f0b452; --warn-bg: #33260e;
    --bad: #ff8172; --bad-bg: #3b1714; --info: #93b2e8; --info-bg: #1a2639;
    color-scheme: dark; }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--fg); font: 15px/1.45 var(--sans); }
  .wrap { max-width: 1100px; margin: 0 auto; padding: 20px 16px 56px; display: grid; gap: 22px; }
  header { display: flex; align-items: baseline; gap: 14px; flex-wrap: wrap; }
  h1 { font-size: 1.25rem; margin: 0; }
  a { color: var(--accent); }
  .upd { margin-left: auto; color: var(--muted); font-size: .85rem; }
  .grid { display: grid; gap: 12px; grid-template-columns: repeat(auto-fill, minmax(min(100%, 420px), 1fr)); }
  .card { background: var(--surface); border: 1px solid var(--line); border-radius: 10px; padding: 12px 14px;
          display: grid; gap: 8px; min-width: 0; align-content: start; }
  .top { display: flex; gap: 8px; align-items: baseline; flex-wrap: wrap; }
  .name { font-weight: 600; }
  .pill { font-size: .72rem; padding: 1px 8px; border-radius: 999px; white-space: nowrap; }
  .s-ready { background: var(--run-bg); color: var(--run); }
  .s-partial { background: var(--warn-bg); color: var(--warn); }
  .s-off { background: var(--surface-2); color: var(--muted); }
  .s-error { background: var(--bad-bg); color: var(--bad); }
  .why { color: var(--muted); font-size: .85rem; }
  dl { margin: 0; display: grid; grid-template-columns: max-content 1fr; gap: 3px 12px; font-size: .88rem; }
  dt { color: var(--muted); }
  dd { margin: 0; overflow-wrap: anywhere; }
  .sub { font-weight: 600; font-size: .85rem; margin-top: 6px; }
  .err { color: var(--bad); }
  table { border-collapse: collapse; font-size: .8rem; width: 100%; display: block; overflow-x: auto; }
  th, td { text-align: left; padding: 2px 8px 2px 0; white-space: nowrap; }
  th { color: var(--muted); font-weight: 500; }
</style></head>
<body>
<div class="wrap">
<header>
  <h1>Providers</h1>
  <a href="/">Queue &rarr;</a>
  <a href="/board">Board &rarr;</a>
  <a href="/settings">Settings &rarr;</a>
  <span class="upd" id="upd">loading&hellip;</span>
</header>
<div class="grid" id="cards"></div>
</div>
<script>
const $ = id => document.getElementById(id);
function el(tag, cls, text) { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
const yn = v => v ? 'yes' : 'no';
const usd = v => v == null ? 'none' : '$' + Number(v).toFixed(2);
const gb = v => Number(v).toFixed(1) + ' GB';
function dl(rows) {
  const d = el('dl');
  for (const [k, v] of rows) { d.append(el('dt', null, k), el('dd', null, v)); }
  return d;
}
function table(head, rows) {
  const t = el('table'); const hr = el('tr');
  for (const h of head) hr.append(el('th', null, h));
  t.append(hr);
  for (const cells of rows) {
    const tr = el('tr');
    for (const c of cells) {
      const td = el('td');
      if (c && typeof c === 'object') { const a = el('a', null, c.text); a.href = c.href; td.append(a); }
      else td.textContent = c == null ? '' : String(c);
      tr.append(td);
    }
    t.append(tr);
  }
  return t;
}
const RENDER = {
  local: (c, d) => {
    if (!d.hosts.length) { c.append(el('div', 'why', 'No hosts configured.')); return; }
    for (const h of d.hosts) {
      c.append(el('div', 'sub', h.name + ' (' + (h.up ? 'up' : 'down') + ')'));
      c.append(dl([['url', h.url], ['models', h.models.length ? h.models.map(m => m.name + ' ' + gb(m.size_gb)).join(', ') : 'none loaded'],
                   ['memory', gb(h.used_gb) + (h.total_gb ? ' of ' + gb(h.total_gb) : '')]]));
    }
  },
  darkbloom: (c, d) => {
    const rows = [['key set', yn(d.key_set) + (d.key_from ? ' (' + d.key_from + ')' : '')],
                  ['base URL set', yn(d.base_set) + (d.base_url ? ' (' + d.base_url + ')' : '')],
                  ['lane state', d.lane_state], ['lane hosts', (d.lane_hosts || []).join(', ') || 'none']];
    if (d.warm_models && d.warm_models.length) rows.push(['warm models', d.warm_models.join(', ')]);
    if (d.host) rows.push(['host', d.host.name + ', ' + gb(d.host.used_gb) + ' of ' + gb(d.host.total_gb) +
                           (d.host.models.length ? ', ' + d.host.models.join(', ') : '')]);
    c.append(dl(rows));
  },
  anthropic: (c, d) => {
    for (const [k, v] of Object.entries(d.broken || {})) c.append(el('div', 'err', k + ' source failed: ' + v));
    c.append(dl([['month spent', usd(d.month_spent_usd) + (d.month_cap_usd != null ? ' of ' + usd(d.month_cap_usd) + ' credit' : '')],
                 ['month calls', String(d.month_calls)], ['today', d.today_calls + ' calls, ' + usd(d.today_cost_usd)],
                 ['running now', String(d.running)]]));
    c.append(el('div', 'sub', 'by caller'));
    if (d.mac) c.append(dl([['Mac runs', d.mac.month_calls + ' calls, ' + usd(d.mac.month_spent_usd) + ' this month' + (d.mac.on ? '' : ' (off)')]]));
    const f = d.fallback;
    if (f) {
      if (!f.code_present) c.append(dl([['app fallback', 'not in this image']]));
      else c.append(dl([['app fallback', f.calls_month + ' calls, ' + usd(f.month_usd) + ' this month'],
                        ['key on queue', yn(f.key_present)], ['allowed apps', (f.apps || []).join(', ') || 'none'],
                        ['model', f.model || 'none'], ['shadow model', f.shadow_model || 'off'],
                        ['today', usd(f.day_usd) + ' of ' + usd(f.day_cap_usd)],
                        ['month', usd(f.month_usd) + ' of ' + usd(f.month_cap_usd)]]));
    }
    c.append(el('div', 'sub', 'recent calls'));
    const rs = d.recent || [];
    if (!rs.length) { c.append(el('div', 'why', 'none yet')); return; }
    c.append(table(['time', 'from', 'name', 'model', 'status', 'cost', 'log'],
      rs.map(r => [r.started ? new Date(r.started * 1000).toLocaleString() : '', r.from, r.name, r.model, r.status,
                   r.cost_usd == null ? '' : '$' + Number(r.cost_usd).toFixed(3),
                   r.log_url ? {text: 'log', href: r.log_url} : ''])));
  },
};
let lastOk = 0;
function render(j) {
  const g = $('cards'); g.replaceChildren();
  for (const p of j.providers) {
    const c = el('div', 'card');
    const top = el('div', 'top');
    top.append(el('span', 'name', p.name), el('span', 'pill s-' + p.status, p.status), el('span', 'why', p.why));
    c.append(top);
    if (p.status !== 'error' && RENDER[p.id]) RENDER[p.id](c, p.detail);
    g.append(c);
  }
}
function tick() {
  if (!lastOk) return;
  const s = Math.max(0, Math.round(Date.now() / 1000 - lastOk));
  $('upd').textContent = 'updated ' + s + 's ago'; $('upd').className = 'upd';
}
async function load() {
  try {
    const r = await fetch('/api/providers', {cache: 'no-store'});
    const j = await r.json();
    if (!j.ok) throw new Error(j.error || 'error');
    render(j); lastOk = Date.now() / 1000; tick();
  } catch (e) {
    $('upd').textContent = 'could not load: ' + e.message; $('upd').className = 'upd err';
  }
}
load();
setInterval(() => { if (!document.hidden) load(); }, 15000);
setInterval(tick, 1000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) load(); });
</script>
</body></html>
"""
