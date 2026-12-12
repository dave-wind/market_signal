"""Run against an explicitly started loopback server; no network provider calls."""
import json
import os
import subprocess
import sys
from pathlib import Path
import httpx

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'data' / 'runs' / '2026-11-07'

def main():
    base = 'http://127.0.0.1:' + (sys.argv[1] if len(sys.argv) > 1 else '8767')
    rows = []
    with httpx.Client(base_url=base, timeout=15, trust_env=False) as client:
        for route in ('/health', '/openapi.json', '/v1/market', '/v1/analyze/BE', '/v1/analyze/CAT'):
            r = client.get(route)
            data = r.json()
            expected = 422 if route.endswith('/CAT') else 200
            assert r.status_code == expected, (route, r.text)
            rows.append({'route':route, 'status':r.status_code, 'decision':data.get('decision')})
            if route == '/openapi.json':
                (OUT/'openapi.json').write_text(json.dumps(data, indent=2), encoding='utf8')
        bundle = json.loads((OUT/'snapshot.json').read_text(encoding='utf8'))
        for route, payload in (
            ('/v1/normalize-mcp', json.loads((OUT/'mcp_export.json').read_text(encoding='utf8'))),
            ('/v1/analyze-payload', {'bundle':bundle, 'request':{'symbol':'CAT','profile':'quality'}}),
            ('/v1/screen-payload', {'bundle':bundle, 'request':{'profile':'quality'}})):
            r = client.post(route, json=payload)
            assert r.status_code == 200, r.text
            data = r.json()
            rows.append({'route':route, 'status':r.status_code, 'decision':data.get('decision'),
                         'eligible_count':len(data.get('eligible_candidates', []))})
            if route == '/v1/analyze-payload':
                assert data['decision'] == 'blocked_data' and data['entry_plan'] is None
                assert data['quality_model_status'] == 'corporate_fcf_rules'
                assert 'quality_data_unverified_or_unavailable_asof' in data['data_quality']['blocking_reasons']
            if route == '/v1/screen-payload':
                assert not data['eligible_candidates']
    env = dict(os.environ, MARKET_SIGNAL_DATA_PATH=str(OUT/'snapshot.json'), MARKET_SIGNAL_PROVIDER='snapshot')
    for args, filename in ((['analyze','CAT','--profile','quality'],'cli_cat_quality.json'),
                           (['plan','--mode','screen','--max-candidates','1'],'cli_plan.json')):
        p = subprocess.run([sys.executable,'-m','market_signal',*args], cwd=ROOT, env=env,
                           capture_output=True, text=True, encoding='utf8', check=True)
        data = json.loads(p.stdout)
        (OUT/filename).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf8')
    (OUT/'http_smoke.json').write_text(json.dumps({'base_url':base,'checks':rows}, indent=2), encoding='utf8')
    print(json.dumps(rows, indent=2))

if __name__ == '__main__':
    main()
