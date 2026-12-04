# escalation-sdk

A tiny reporter for recurring, code-shaped failures (a parser breaking on a changed page, a
TypeError on a new response). It posts the *shape* of the failure to the owner's job queue
(`POST {queue}/api/escalations`), which files an issue and may try a fix. Two files, one contract:
`escalate.py` (stdlib only) and `escalate.ts` (no dependencies, Node 22+ with built-in fetch).

## Use

Copy one file into your repo (no package, no dependency) and keep the version line in its header.

    rep = escalate.from_env("my-component")          # None unless all three env vars are set
    if rep: rep.note("selector", "form-drift", escalate.shape_html(page_html), fields={"leg": "optout"})

TypeScript: `reporterFromEnv(component)` returns `null` when unset; `await rep?.note(...)`.
`error_class` is one of selector, parse, schema, logic. `signal` is a fixed name (a-z, 0-9, `-`).

## Env vars (all three, or it is off)

`ESCALATION_QUEUE_URL`, `ESCALATION_QUEUE_TOKEN`, `ESCALATION_REPO` (owner/name of your repo).

## What is sent

Repo, component, class, signal, a 16-hex fingerprint (sha256 of component, signal and shape), the
count, first and last day, up to 8 fields of at most 160 characters, and one fixture holding the shape.
A report is posted at counts 1, 3, 10, 30 and 100 (counted in memory). A 4xx drops that fingerprint;
a 5xx or network error waits for the next count. 10 s timeout. Nothing ever raises.

Shapers: `shape_html` keeps tag and attribute names only; `shape_json` keeps keys and value types;
`shape_text` writes digits as 0 and masks money, emails and urls but keeps words unless you pass a
`vocab` set, so give it one wherever text may hold a name. Never send raw data in `fields`.

## Test

`python3 -m pytest test_conformance.py` runs both implementations on `fixtures/` (fake data only)
and asserts identical shapes, fingerprints and posted bodies. Needs `node` 22.18 or newer.
