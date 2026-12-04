// escalate.ts v1: report a repeated, code-shaped failure to the owner's job queue (no dependencies, Node 22+).
//
// POSTs the *shape* of a failure (never data) to {queue}/api/escalations at counts 1, 3, 10, 30, 100.
// Off unless ESCALATION_QUEUE_URL, ESCALATION_QUEUE_TOKEN and ESCALATION_REPO are all set.
// Same contract as escalate.py; test_conformance.py keeps the two identical. Nothing here rejects.
import { createHash } from 'node:crypto';

const ROUTE = '/api/escalations';
const POST_AT = [1, 3, 10, 30, 100];
const MAX_KINDS = 20, MAX_FIELDS = 8, MAX_FIELD = 160, MAX_FIXTURE = 16000, TIMEOUT_MS = 10_000;
const CLASSES = ['selector', 'parse', 'schema', 'logic'];
const KEY = /^[a-z][a-z_]{0,23}$/;
const NAME = /^[a-z0-9][a-z0-9-]{0,47}$/;
const WS = /[ \t\r\n\f]+/;

const digits = (s: string): string => s.replace(/[0-9]/g, '0');

// --- shapers: each returns a string with every value left out ---------------------------------

const VOID = new Set('area base br col embed hr img input link meta param source track wbr'.split(' '));
const TAG = /<(\/?)([A-Za-z][A-Za-z0-9:_-]*)((?:"[^"]*"|'[^']*'|[^>"'])*)>/g;
const DROP = /<!--[\s\S]*?-->|<(script|style)\b[^>]*>[\s\S]*?<\/\1[ \t\r\n\f]*>/gi;

/** HTML or XML as tag and attribute names only: no text, no attribute values. */
export function shapeHtml(raw: unknown, maxLines = 300, maxChars = 12000): string {
  // Drop comments and script/style bodies until nothing changes, so a removal cannot splice a new one together.
  let text = String(raw ?? '').slice(0, 1_000_000);
  for (let prev = ''; prev !== text; ) { prev = text; text = text.replace(DROP, ''); }
  const lines: string[] = [];
  const seen = new Map<string, number>();
  let depth = 0;
  for (const m of text.matchAll(TAG)) {
    const name = digits(m[2]).slice(0, 32);
    if (m[1]) { depth = Math.max(0, depth - 1); continue; }
    const rest = m[3].replace(/"[^"]*"|'[^']*'/g, '""');
    const attrs = [...new Set((rest.match(/[A-Za-z_:@][-A-Za-z0-9_:.]*/g) ?? []).map((a) => digits(a).slice(0, 32)))].sort().slice(0, 12);
    const line = '  '.repeat(Math.min(depth, 12)) + name + attrs.map((a) => ' @' + a).join('');
    if (!(/\/[ \t\r\n\f]*$/.test(rest) || VOID.has(name.toLowerCase()))) depth += 1;
    seen.set(line, (seen.get(line) ?? 0) + 1);
    if (seen.get(line)! <= 3 && lines.length < maxLines) lines.push(line);
  }
  return lines.join('\n').slice(0, maxChars) + '\n';
}

/** JSON as keys and value types only (never a value). Takes a parsed value or a JSON string. */
export function shapeJson(raw: unknown, maxLines = 60): string {
  let v = raw;
  if (typeof raw === 'string') {
    try { v = JSON.parse(raw); } catch { return 'not json\n'; }
  }
  const lines: string[] = [];
  const kind = (x: unknown): string => x === null ? 'null' : typeof x === 'boolean' ? 'boolean' : typeof x === 'number' ? 'number'
    : typeof x === 'string' ? 'string' : Array.isArray(x) ? 'array' : 'object';
  const walk = (x: unknown, label: string, depth: number): void => {
    if (lines.length >= maxLines) return;
    lines.push('  '.repeat(depth) + label + kind(x));
    if (depth >= 6) return;
    if (kind(x) === 'object') {
      const o = x as Record<string, unknown>;
      for (const k of Object.keys(o).sort().slice(0, 40)) walk(o[k], digits(k).slice(0, 40) + ': ', depth + 1);
    } else if (Array.isArray(x) && x.length) walk(x[0], '[]: ', depth + 1);
  };
  walk(v, '', 0);
  return lines.join('\n') + '\n';
}

const URL_RE = /^(?:https?:\/\/|www\.)[^ \t\r\n\f]+$/i;
const EMAIL_RE = /^[^ \t\r\n\f@]+@[^ \t\r\n\f@]+\.[^ \t\r\n\f@]+$/;
const MONEY_RE = /[$€£¥][0-9]|^[0-9][0-9,]*\.[0-9]{2}$/;

function word(t: string, vocab: Set<string> | null): string {
  if (!vocab || /[0-9]/.test(t)) return digits(t).slice(0, 40);
  const w = t.toLowerCase().replace(/^[^a-z]+|[^a-z]+$/g, '');
  return vocab.has(w) ? w : '<w>';
}

/** Plain text with urls, emails and money masked and every digit written 0.
 * Words are kept unless `vocab` (a set of lowercase words) is given: then any other word is <w>, so names never leave. */
export function shapeText(raw: unknown, vocab: Set<string> | null = null, maxLines = 40, maxTokens = 24): string {
  const out: string[] = [];
  for (const line of String(raw ?? '').slice(0, 200_000).split(/\r?\n/)) {
    const toks: string[] = [];
    for (const t of line.split(WS)) {
      if (!t) continue;
      toks.push(URL_RE.test(t) ? '<url>' : EMAIL_RE.test(t) ? '<email>' : MONEY_RE.test(t) ? '<money>' : word(t, vocab));
      if (toks.length >= maxTokens) break;
    }
    if (toks.length) out.push(toks.join(' '));
    if (out.length >= maxLines) break;
  }
  return out.join('\n') + '\n';
}

// --- reporter -----------------------------------------------------------------------------------

export const fingerprint = (...parts: string[]): string => createHash('sha256').update(parts.join('\u0000')).digest('hex').slice(0, 16);

export type Opts = { fetch?: typeof fetch; today?: () => string; log?: (line: string) => void };

export class Reporter {
  private rows = new Map<string, { count: number; first: string; dead: boolean }>();
  private url: string;
  private repo: string;
  private component: string;
  private token: string;
  private today: () => string;
  private fetchFn: typeof fetch;
  private log: (line: string) => void;
  constructor(repo: string, component: string, url: string, token: string, opts: Opts = {}) {
    this.repo = repo; this.component = component; this.token = token;
    this.url = url.replace(/\/+$/, '') + ROUTE;
    this.today = opts.today ?? (() => new Date().toISOString().slice(0, 10));
    this.fetchFn = opts.fetch ?? fetch;
    this.log = opts.log ?? ((l) => console.log(l));
  }

  /** Count one failure; true when a report was posted and accepted. Never rejects. */
  async note(errorClass: string, signal: string, shape: string, fixtureText?: string | null, fields?: Record<string, string>): Promise<boolean> {
    try {
      if (!CLASSES.includes(errorClass) || !NAME.test(signal ?? '')) return false;
      shape = String(shape ?? '');
      const fp = fingerprint(this.component, signal, shape);
      let row = this.rows.get(fp);
      if (!row) {
        if (this.rows.size >= MAX_KINDS) return false;
        row = { count: 0, first: this.today(), dead: false };
        this.rows.set(fp, row);
      }
      row.count += 1;
      if (row.dead || !POST_AT.includes(row.count)) return false;
      const merged: Record<string, unknown> = { shape: shape.split('\n', 1)[0], ...(fields ?? {}) };
      const clean: Record<string, string> = {};
      for (const [k, v] of Object.entries(merged)) {
        if (KEY.test(k) && typeof v === 'string') clean[k] = v.replace(/[\x00-\x1f\x7f]+/g, ' ').slice(0, MAX_FIELD);
      }
      const body = {
        repo: this.repo, component: this.component, error_class: errorClass, signal, fingerprint: fp, count: row.count,
        first_day: row.first, last_day: this.today(), fields: Object.fromEntries(Object.entries(clean).slice(0, MAX_FIELDS)),
        fixture: { name: `${signal.slice(0, 30).replace(/-+$/, '')}-${fp.slice(0, 8)}.txt`, text: (fixtureText ?? shape).slice(0, MAX_FIXTURE) || 'empty\n' },
      };
      const res = await this.fetchFn(this.url, {
        method: 'POST', headers: { Authorization: `Bearer ${this.token}`, 'Content-Type': 'application/json' },
        body: JSON.stringify(body), signal: AbortSignal.timeout(TIMEOUT_MS),
      });
      if (res.status >= 400 && res.status < 500) row.dead = true; // refused; sending it again would not help
      this.log(`escalation: component=${this.component} count=${row.count} sent=${res.ok}`);
      return res.ok; // a 5xx or network error simply waits for the next count
    } catch (e) {
      try { this.log(`escalation: component=${this.component} not sent (${(e as Error)?.name ?? 'error'})`); } catch { /* ignore */ }
      return false;
    }
  }
}

/** A Reporter when ESCALATION_QUEUE_URL, ESCALATION_QUEUE_TOKEN and ESCALATION_REPO are all set, else null. */
export function reporterFromEnv(component: string, env: Record<string, string | undefined> = process.env, opts: Opts = {}): Reporter | null {
  const [url, token, repo] = ['ESCALATION_QUEUE_URL', 'ESCALATION_QUEUE_TOKEN', 'ESCALATION_REPO'].map((k) => (env[k] ?? '').trim());
  if (!url || !token || !repo || !/^https?:\/\//.test(url)) return null;
  return new Reporter(repo, component, url, token, opts);
}
