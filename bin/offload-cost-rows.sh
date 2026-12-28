#!/bin/bash
# lane: peek
# read-only: every real CI failure the local lane saw since Dec 14, one short row each
docker exec -i ollama-queue python3 - <<'P'
import json
s=json.load(open('/home/queue/state/ci-triage/state.json'))
n=0
for k,x in sorted(s['runs'].items(),key=lambda i:i[1]['ts']):
    if x['ts']<'2026-12-14' or x['action'].startswith('covered'): continue
    if x.get('class')!='legit' and not x.get('tries') and x['action']!='escalated': continue
    n+=1; repo,run=k.split('/')[1].split('#')
    print('R|'+'|'.join(map(str,[run.split(':')[0],repo,x.get('pr') or '',x['ts'][:16],x['action'][:9],x.get('kind') or '',x.get('tries') or 0])))
print('TOTAL',n)
P
