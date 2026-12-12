"""Thin localhost transport. All calculations and model calls live in the service."""
import json
from pathlib import Path
import re
import sys
import httpx


def run(args):
    action=args.action
    job=args.job_id or ''
    if action in ('job','result','submit','claim') and not re.fullmatch('[a-f0-9]{32}',job):
        raise ValueError('请指定正确的 --job-id')
    if not 1<=args.port<=65535:raise ValueError('端口无效')
    paths={'capabilities':'research/capabilities','prepare':'research/prepare','run':'research/runs',
           'runtime':'research/runtime','analyze':'research/analyze',
           'paper-import':'research/paper-reconciliation','paper-read':'research/paper-reconciliation/'+str(args.revision),
           'data-status':'market-data/status','data-quotes':'market-data/quotes','data-collect':'market-data/snapshots',
           'data-read':'market-data/snapshots/'+str(args.revision),'data-import':'market-data/import',
           'briefings':'research/briefings','briefing':'research/briefings/'+str(args.revision),
           'agriculture':'research/agriculture','agri-validation':'research/agriculture/validation',
           'generate-briefing':'research/briefings','preview-feishu':'research/feishu/push','push-feishu':'research/feishu/push',
           'history':'research/runs','price-rechecks':'research/price-rechecks','paper-comparison':'research/paper-comparison',
           'cohorts':'research/validation/cohorts','opportunities':'research/validation/opportunities',
           'diagnostics':'research/validation/diagnostics','job':'analysis-jobs/'+job,'result':'analysis-jobs/'+job+'/result',
           'claim':'research/manual-analysis/'+job+'/claim','submit':'research/manual-analysis/'+job}
    payload=None
    if action in ('analyze','prepare','run','submit','data-import','paper-import'):
        if not args.input:raise ValueError('需要 --input 指定 JSON 文件或 -')
        payload=json.loads(sys.stdin.buffer.read() if args.input=='-' else Path(args.input).read_bytes())
    params={'expected_id':args.expected_id} if action=='run' and args.expected_id else {}
    if action in ('cohorts','opportunities','diagnostics','agriculture') and args.revision is not None:
        params['revision']=args.revision
    if action=='opportunities' and getattr(args,'registration_revision',None) is not None:
        params['registration_revision']=args.registration_revision
    if action=='run' and args.claim_here:params['dispatch']='false'
    if action=='analyze' and args.claim_here:payload['dispatch']=False
    if action=='data-quotes':
        if not args.symbol:raise ValueError('请指定 --symbol，可重复传入')
        params['symbols']=args.symbol
    if action=='data-collect':
        if not args.symbol or len(args.symbol)!=1:raise ValueError('指定一个带市场后缀的 --symbol')
        payload={'symbol':args.symbol[0],'derivatives':args.derivatives}
    if action in ('data-read','paper-read') and not args.revision:raise ValueError('请指定 --revision 版本号')
    if action=='briefing' and not args.revision:raise ValueError('需要明确简报版本 --revision')
    if action=='generate-briefing' and args.push:params['push']='true'
    if action in ('preview-feishu','push-feishu'):
        payload={'revision':args.revision,'dry_run':action=='preview-feishu'}
    with httpx.Client(base_url=f'http://127.0.0.1:{args.port}/v1/',trust_env=False,timeout=120) as client:
        response=client.request('POST' if action in ('analyze','prepare','run','claim','submit','generate-briefing','preview-feishu','push-feishu','data-collect','data-import','paper-import') else 'GET',
                                paths[action],json=payload,params=params)
    if not response.is_success:
        raise ValueError(f"HTTP {response.status_code} {response.json().get('detail','请求失败')}")
    return response.json()
