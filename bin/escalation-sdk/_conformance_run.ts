// Helper for test_conformance.py: runs the shared scenario with a fake fetch and prints JSON.
import { readFileSync, readdirSync } from 'node:fs';
import { Reporter, reporterFromEnv, shapeHtml, shapeJson, shapeText } from './escalate.ts';

const dir = new URL('./fixtures/', import.meta.url).pathname;
const SHAPERS: Record<string, (s: string) => string> = { html: shapeHtml, xml: shapeHtml, json: shapeJson, txt: shapeText };
const out: Record<string, unknown> = { shapes: {}, bodies: {}, status: {} };

for (const f of readdirSync(dir).sort()) {
  const shape = SHAPERS[f.split('.').pop()!](readFileSync(dir + f, 'utf8'));
  (out.shapes as any)[f] = shape;
  if (f.endsWith('.txt')) (out.shapes as any)[f + '+vocab'] = shapeText(readFileSync(dir + f, 'utf8'), new Set(['hello', 'your', 'refund', 'of', 'for', 'order', 'was', 'sent', 'to', 'see', 'details', 'total', 'due', 'call']));
  const bodies: unknown[] = [];
  const fake = (async (_u: string, init: any) => { bodies.push(JSON.parse(init.body)); return new Response('{}', { status: 200 }); }) as unknown as typeof fetch;
  const r = new Reporter('example/repo', 'conf', 'http://queue.example.com/', 'tok', { fetch: fake, today: () => '2026-01-01', log: () => {} });
  const sent: boolean[] = [];
  for (let i = 0; i < 4; i++) sent.push(await r.note('selector', 'page-drift', shape, null, { leg: 'optout', bad_key: 'x', 'Bad-Key': 'y' } as any));
  (out.bodies as any)[f] = { sent, bodies };
}

const st = async (code: number | 'throw', n: number) => {
  let calls = 0;
  const fake = (async () => { calls++; if (code === 'throw') throw new Error('net'); return new Response('', { status: code }); }) as unknown as typeof fetch;
  const r = new Reporter('example/repo', 'conf', 'http://queue.example.com', 'tok', { fetch: fake, today: () => '2026-01-01', log: () => {} });
  const res: boolean[] = [];
  for (let i = 0; i < n; i++) res.push(await r.note('parse', 'sig', 'shape\n'));
  return { res, calls };
};
out.status = { s400: await st(400, 4), s500: await st(500, 4), net: await st('throw', 4) };
out.env = {
  off: reporterFromEnv('conf', { ESCALATION_QUEUE_URL: 'http://x.example.com', ESCALATION_REPO: 'a/b' }) === null,
  on: reporterFromEnv('conf', { ESCALATION_QUEUE_URL: 'http://x.example.com', ESCALATION_QUEUE_TOKEN: 't', ESCALATION_REPO: 'a/b' }) !== null,
};
console.log(JSON.stringify(out));
