"""Small read-only operational snapshot, omitting all local credentials."""
import json
from pathlib import Path
import urllib.request
import os

ROOT=Path(__file__).resolve().parents[1]


def read(endpoint):
    with urllib.request.urlopen('http://127.0.0.1:8767'+endpoint,timeout=5) as response:return json.load(response)


if __name__=='__main__':
    if os.getenv('MARKET_SIGNAL_DB_NAME'):
        from market_signal.research_db import connect_from_env
        with connect_from_env() as conn,conn.cursor() as cur:
            cur.execute('SELECT kind,COUNT(*) FROM msr_v1_research_fact GROUP BY kind')
            print('fact_versions',dict(cur.fetchall()))
            cur.execute('SELECT COUNT(DISTINCT event_key) FROM msr_v1_research_event')
            print('indexed_events',cur.fetchone()[0])
    for endpoint in ('/health','/v1/analysis-jobs?limit=8','/v1/research/events','/v1/research/probabilities','/v1/research/experiments'):
        try:
            data=read(endpoint)
            if 'jobs' in data:
                result={'worker_online':data['worker_online'],'jobs':[{'id':j['id'],'kind':j.get('task',{}).get('kind') if j.get('task') else 'rating',
                    'version':j['model_version'],'state':j['status'],'stage':j['stage'],'progress':j['progress'],'error':j['error_message']} for j in data['jobs']]}
            elif 'events' in data:result={'events':len(data['events']),'windows':len(data['windows']),'quality':data['quality'],'gaps':data['gaps']}
            elif 'issued' in data:result={k:data[k] for k in ('issued','matured','pending','calibration_status')}
            elif 'plans' in data:result={'plans':[p['id'] for p in data['plans']],'summaries':data['summaries'],'recent_runs':len(data['runs'])}
            else:result=data
            print(endpoint,json.dumps(result,ensure_ascii=False))
        except Exception as exc:print(endpoint,type(exc).__name__)
    path=ROOT/'work/product-web-err.log'
    if path.exists():
        text=path.read_text(encoding='utf8',errors='replace')
        lines=[line for line in text.splitlines()[-100:] if any(word in line.lower() for word in ('failed','error','traceback'))]
        print('recent_service_errors',lines[-10:])
