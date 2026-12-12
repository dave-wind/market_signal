from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from .backtest import backtest
from .engine import analyze
from .models import AnalyzeRequest, BacktestRequest
from .providers import DEFAULT_DATA, current_bundle, fetch_longbridge, save_bundle
from .workflow import mcp_plan, normalize_mcp, screen


def main():
    parser = argparse.ArgumentParser(description="Read-only research service for Codex and Longbridge OpenAPI")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser('longbridge-setup',help='Configure local read-only OpenAPI market data using masked prompts')
    p=commands.add_parser('research',help='Use the same local research capabilities as the web interface')
    p.add_argument('action',choices=['capabilities','runtime','analyze','prepare','run','job','result','cohorts','claim','submit','history','price-rechecks','paper-comparison',
                                    'opportunities','diagnostics','agriculture','agri-validation','briefings','briefing','generate-briefing','preview-feishu','push-feishu',
                                    'data-status','data-quotes','data-collect','data-import','data-read','paper-import','paper-read'])
    p.add_argument('--symbol',action='append',help='Use exchange-qualified symbols such as NVDA.US or 700.HK')
    p.add_argument('--derivatives',action='store_true',help='Check one listed option for market data permission')
    p.add_argument('--revision',type=int)
    p.add_argument('--registration-revision',type=int,help='Pin a sector experiment registration for opportunities')
    p.add_argument('--push',action='store_true',help='Deliver a newly generated briefing to the configured Feishu group')
    p.add_argument('--input',help='JSON file, or - for stdin')
    p.add_argument('--job-id')
    p.add_argument('--expected-id')
    p.add_argument('--claim-here',action='store_true',help='Claim Codex job in this session without dispatching a notification')
    p.add_argument('--port',type=int,default=8767)
    p.add_argument('--output')
    from . import db_cli
    db_cli.configure(commands)
    p = commands.add_parser("serve")
    p.add_argument("--port", type=int, default=8767)
    p.add_argument("--db-user", help="MySQL user override")
    commands.add_parser("capture-context", help="Archive the current observation in MySQL and JSON")
    p = commands.add_parser("job-worker", help="Run the durable research job worker")
    p.add_argument("--worker-id")
    p = commands.add_parser("rating-history", help="Read actual daily research history; optionally index existing archives")
    p.add_argument("--symbol")
    p.add_argument("--days",type=int,default=30)
    p.add_argument("--end",type=date.fromisoformat)
    p.add_argument("--model-version")
    p.add_argument("--sync",action="store_true")
    p = commands.add_parser('rating-replay',help='Read or enqueue separately labelled AI historical research')
    p.add_argument('--symbol',default='US_MARKET')
    p.add_argument('--days',type=int,choices=[7,20],default=7)
    p.add_argument('--end',type=date.fromisoformat)
    p.add_argument('--run',action='store_true',help='Explicitly submit a durable AI replay job')
    p.add_argument('--port',type=int,default=8767)
    p.add_argument('--output')
    for name,help_text in (('events','Read or enqueue event research'),('probabilities','Read issued-state probability evaluation'),
                           ('experiments','Read or enqueue registered model comparisons'),
                           ('annual','Read or enqueue frozen annual results'),('storage','Read storage status or enqueue a verified archive')):
        p=commands.add_parser(name,help=help_text)
        p.add_argument('--port',type=int,default=8767)
        p.add_argument('--output')
        if name!='probabilities':p.add_argument('--run',action='store_true')
        if name=='experiments':p.add_argument('--id',help='Existing experiment ID; required with --run')
        if name=='annual':p.add_argument('--year',type=int)
        if name=='storage':p.add_argument('--verify',help='Verify a ZIP archive offline without writing to the database')
    p = commands.add_parser('validate-research',help='Read or enqueue the daily prospective validation report, without AI calls')
    p.add_argument('--through',type=date.fromisoformat)
    p.add_argument('--run',action='store_true')
    p.add_argument('--port',type=int,default=8767)
    p.add_argument('--output')
    p = commands.add_parser("macro-monitor", help="富途宏观与跨资产分析")
    p.add_argument("--date", type=date.fromisoformat, help="复核已结束的纽约交易日 YYYY-MM-DD")
    p.add_argument("--strategy", action="append", default=[], help="可重复指定 config/macro_topics.json 中的新闻策略")
    p.add_argument("--output", help="将报告保存为 UTF-8 JSON")
    p.add_argument("--port", type=int, default=8767)
    for name, help_text in (("sectors", "Read the US-listed industry theme board"),
                            ("methods", "Read research methods derived from source reports"),
                            ("brief", "Assemble current market, macro and theme evidence for one US security")):
        p = commands.add_parser(name, help=help_text)
        if name == "brief":
            p.add_argument("symbol")
        p.add_argument("--output", help="Write UTF-8 JSON to this file")
        p.add_argument("--port", type=int, default=8767, help="Local research API port")
    p = commands.add_parser("replay-context", help="Verify and read a saved observation offline")
    p.add_argument("file", type=Path)
    p = commands.add_parser("plan")
    p.add_argument("--mode", choices=["market", "screen", "analyze"], default="screen")
    p.add_argument("--symbol")
    p.add_argument("--max-candidates", type=int, default=40)
    p.add_argument("--profile", choices=["technical", "quality"], default="quality")
    p = commands.add_parser("import-mcp")
    p.add_argument("input")
    p.add_argument("--output", default=str(DEFAULT_DATA))
    p = commands.add_parser("refresh-sdk")
    p.add_argument("symbols", nargs="+")
    p.add_argument("--output", default=str(DEFAULT_DATA))
    for name in ("analyze", "screen", "market", "backtest"):
        p = commands.add_parser(name)
        if name in ("analyze", "backtest"):
            p.add_argument("symbol")
        if name == "screen":
            p.add_argument("--symbols", nargs="*")
            p.add_argument("--limit", type=int, default=10)
        if name in ("analyze", "screen", "backtest"):
            p.add_argument("--strategy", choices=["trend", "rebound"], default="trend")
        if name in ("analyze", "screen"):
            p.add_argument("--profile", choices=["technical", "quality"], default="technical" if name == "analyze" else "quality")
        if name != "backtest":
            p.add_argument("--as-of")
        else:
            p.add_argument("--start")
            p.add_argument("--end")
            p.add_argument("--holding-sessions", type=int, default=5)
            p.add_argument("--cost-bps-per-side", type=float, default=10)
        p.add_argument("--output")
    args = parser.parse_args()
    try:
        if args.command=='longbridge-setup':
            from .longbridge_gateway import configure
            configure()
            return
        if args.command == "serve":
            import uvicorn
            if args.db_user or sys.stdin.isatty() or "MARKET_SIGNAL_DB_PASSWORD" in os.environ:
                db_cli.configure_database(args.db_user)
            from .service_watch import arm
            arm(args.port)
            uvicorn.run("market_signal.api:app", host="127.0.0.1", port=args.port)
            return
        if args.command == "db":
            result = db_cli.run(args)
        elif args.command=='research':
            from .research_client import run as call_research
            result=call_research(args)
        elif args.command == "job-worker":
            from .job_worker import run
            import logging
            logging.basicConfig(level=logging.INFO)
            db_cli.configure_database()
            run(args.worker_id)
            return
        elif args.command == "rating-history":
            from . import rating_history
            db_cli.configure_database()
            if args.sync:
                rating_history.initialize()
                while rating_history.sync_new()['revisions']==100:pass
            result=rating_history.history(symbol=args.symbol,days=args.days,end=args.end,model_version=args.model_version).model_dump(mode='json')
        elif args.command=='storage' and args.verify:
            if args.run:raise ValueError('--verify 与 --run 不能同时使用')
            from .storage_archive import verify
            manifest=verify(Path(args.verify))
            result={'verified':True,'through':manifest['through'],'rows':len(manifest['rows']),'dependencies':len(manifest['dependencies'])}
        elif args.command in ("sectors", "methods", "brief", "macro-monitor", "rating-replay", "validate-research",'events','probabilities','experiments','annual','storage'):
            endpoint = {"sectors": "sectors", "methods": "research/methods", "brief": "research/brief",
                        "macro-monitor": "research/futu-macro",'rating-replay':'research/rating-replays',
                        'validate-research':'research/validation','events':'research/events','probabilities':'research/probabilities',
                        'experiments':'research/experiments','annual':'research/annual','storage':'research/storage'}[args.command]
            method = "GET"
            if args.command in ('annual','storage'):
                method='POST' if args.run else 'GET'
                if args.command=='storage' and args.run:endpoint+='/archives'
                if args.command=='annual' and args.year:endpoint+='?'+urlencode({'year':args.year})
            if args.command in ('events','experiments') and args.run:
                method='POST'
                if args.command=='experiments':
                    if not args.id:raise ValueError('实验运行需要 --id 指定已登记实验')
                    endpoint+='/'+quote(args.id,safe='')+'/runs'
            if args.command=='validate-research':
                if args.through and not args.run:raise ValueError('--through 需要与 --run 一同使用；默认读取最新已保存报告')
                if args.through:endpoint+='?'+urlencode({'through':args.through.isoformat()})
                method='POST' if args.run else 'GET'
            if args.command=='rating-replay':
                query={'symbol':args.symbol,'days':args.days}
                if args.end:query['end']=args.end.isoformat()
                endpoint+='?'+urlencode(query)
                method='POST' if args.run else 'GET'
            if args.command == "macro-monitor":
                method = "POST"
                query = [("strategy", item) for item in args.strategy]
                if args.date:
                    query.append(("date", args.date.isoformat()))
                if query:
                    endpoint += "?" + urlencode(query)
            if args.command == "brief":
                from .sentiment import normalize_us_symbol
                endpoint += "/" + quote(normalize_us_symbol(args.symbol), safe="")
            try:
                with urlopen(Request(f"http://127.0.0.1:{args.port}/v1/{endpoint}", method=method), timeout=120) as response:
                    result = json.load(response)
            except HTTPError as exc:
                detail = json.load(exc).get("detail", "") if exc.headers.get_content_type() == "application/json" else ""
                raise RuntimeError(f"本机研究接口返回 HTTP {exc.code} {detail}") from exc
            except URLError as exc:
                raise RuntimeError(f"无法连接本机研究服务，请先运行 research.cmd serve --port {args.port}") from exc
        elif args.command == "capture-context":
            from .context_archive import save_context, read_context_capture
            from .research_db import connect_from_env, import_context
            from .study import capture_study_context
            db_cli.configure_database()
            report = capture_study_context()
            archive = save_context(report)
            try:
                with connect_from_env() as connection:
                    stored = import_context(connection, read_context_capture(archive))
            except Exception as exc:
                raise RuntimeError(f"数据库写入失败，本地快照可重新导入：{archive}") from exc
            result = {"saved": str(archive), "status": report["status"], "as_of": report["as_of"], **stored}
        elif args.command == "replay-context":
            from .context_archive import read_context_capture

            result = read_context_capture(args.file)
        elif args.command == "plan":
            result = mcp_plan(args.mode, args.symbol, args.max_candidates, args.profile)
        elif args.command == "import-mcp":
            bundle = normalize_mcp(json.loads(Path(args.input).read_text(encoding="utf-8")))
            save_bundle(bundle, args.output)
            result = {"saved": args.output, "symbols": len(bundle.bars), "universe": len(bundle.universe)}
        elif args.command == "refresh-sdk":
            bundle = fetch_longbridge(args.symbols)
            save_bundle(bundle, args.output)
            result = {"saved": args.output, "source": bundle.source, "fetched_at": bundle.fetched_at.isoformat()}
        else:
            bundle = current_bundle(getattr(args, "symbol", None))
            as_of = datetime.fromisoformat(args.as_of) if getattr(args, "as_of", None) else None
            if args.command == "market":
                analysis = analyze(bundle, AnalyzeRequest(symbol="QQQ", as_of=as_of))
                result = {k: analysis[k] for k in ("market", "data_quality", "as_of", "mode")}
            elif args.command == "analyze":
                result = analyze(bundle, AnalyzeRequest(symbol=args.symbol, strategy=args.strategy, profile=args.profile, as_of=as_of))
            elif args.command == "screen":
                result = screen(bundle, args.symbols, args.strategy, args.profile, as_of, args.limit)
            else:
                result = backtest(bundle, BacktestRequest(symbol=args.symbol, strategy=args.strategy, start=args.start,
                                  end=args.end, holding_sessions=args.holding_sessions, cost_bps_per_side=args.cost_bps_per_side))
        text = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
        if getattr(args, "output", None) and args.command not in ("import-mcp", "refresh-sdk"):
            Path(args.output).write_text(text, encoding="utf-8")
        else:
            print(text)
    except Exception as exc:
        print(json.dumps({"error": type(exc).__name__, "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
