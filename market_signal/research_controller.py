"""FastAPI controller for the dashboard. Views only receive validated database data."""
from datetime import date, datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Request, Response
from pydantic import AwareDatetime, BeforeValidator

from . import research_models as model, research_service as service
from .market_context import load_settings
from .sentiment import normalize_us_symbol
from .study import market_watch
from .macro_regime import KEY, Regime
from .macro_commentary import DECISION_KEY, DecisionRun, ModelNote, interpret, judge
from .decision_input import DecisionInput, security_input
from .watchlist import Followed, follow, list_followed
from .resource_store import latest_resource, read_resource
from . import ratings, research_jobs as jobs, rating_history
from . import rating_schedule, rating_replay, research_stability, rating_backfill
from . import research_validation as validation
from . import price_quality
from . import event_research, event_store, probability_research, model_experiments
from .event_models import ResearchTask, EventBoard, FactVersion
from . import minute_research,minute_coverage
from . import turning_monitor, turning_validation
from .minute_models import MinutePriceEvidence
from .rating_review import DailyReview, latest_review
from .macro_assessment import KEY as ASSESSMENT_KEY, MacroAssessment
from . import futu_macro
from . import annual_review,storage_archive
from . import public_finance, filing_research, forward_checks
from .futu_quotes import QuoteError
from .manual_analysis import Submission
from . import research_v4, research_runs
from . import sector_schedule, sector_digest, feishu_push
from . import longbridge_gateway, market_evidence, paper_reconciliation
from . import research_entry

def local_write(request: Request):
    origin = request.headers.get("origin")
    if request.method in {"POST","PUT","DELETE"} and origin and origin != str(request.base_url).rstrip("/"):
        raise HTTPException(403, "研究写操作限本机同源请求。")


router = APIRouter(prefix="/v1", tags=["研究观察"], dependencies=[Depends(local_write)])
UsSymbol = Annotated[str, BeforeValidator(normalize_us_symbol)]
HistorySymbol = Annotated[str, BeforeValidator(rating_history.target)]
PublicSubject = Annotated[str,BeforeValidator(filing_research.subject)]


@router.get("/research/session-board")
def research_session_board(day: date | None = None):
    from . import session_board
    try:
        return session_board.board(day)
    except (ValueError,OverflowError):
        raise HTTPException(422, "交易日期超出支持范围") from None


@router.get("/research/quotes")
def latest_security_quotes(response: Response, symbols: Annotated[list[UsSymbol], Query(min_length=1,max_length=40)]) -> model.LatestQuotes:
    response.headers["Cache-Control"] = "no-store"
    return service.latest_quotes(symbols)


@router.get('/research/sector-discovery')
def sector_discovery():
    from .sector_discovery import board
    try:return board()
    except price_quality.ResourceUnavailable as exc:
        raise HTTPException(503,'板块筛选暂缺已核验收盘价，请稍后查看。') from exc


@router.get('/research/sector-discovery/validation')
def discovery_scorecard():
    from .sector_tracking import scorecard
    return scorecard()


@router.get('/research/turning-points')
def turning_sectors():
    return turning_monitor.overview()


@router.get('/research/turning-points/windows/{revision}')
def turning_window(revision: Annotated[int, Path(gt=0)]):
    try:
        return turning_monitor.evidence(revision)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get('/research/turning-points/{symbol}')
def turning_stock(symbol: UsSymbol, through: date | None = None):
    if through and through > datetime.now(timezone.utc).astimezone(ratings.NY).date():
        raise HTTPException(422,'验证截止日须为当日或过去的交易日')
    if through and through < ratings.calendar().first_session.date():
        raise HTTPException(422,'所选日期早于交易日历范围')
    return turning_validation.view(symbol, through)


@router.get('/research/public-market')
def public_market():
    return {**public_finance.market(),'checks':forward_checks.latest()['cases']}


@router.get('/research/company-review/{symbol}')
def research_company_review(symbol:UsSymbol, revision:int | None=Query(None,ge=1)):
    from .company_review import latest
    try:
        return latest(symbol, revision)
    except LookupError as exc:
        raise HTTPException(404,'未找到该标的的研究版本') from exc


@router.get('/research/public-security/{symbol}')
def public_security(symbol:PublicSubject):
    from concurrent.futures import ThreadPoolExecutor
    if symbol.startswith('CIK:'):
        return {'symbol':symbol,'quotes':{},'holders':None,'filings':filing_research.index(symbol)}
    with ThreadPoolExecutor(max_workers=4) as pool:
        quotes=pool.submit(public_finance.quote_sources,symbol)
        filings=pool.submit(filing_research.index,symbol)
        financials=pool.submit(public_finance.dataset,'financials:'+symbol,lambda:public_finance.annual_ratios(symbol),86400)
        holders=pool.submit(public_finance.dataset,'holders:'+symbol,lambda:public_finance.shareholders(symbol),86400) if symbol.endswith('.US') else None
        return {'symbol':symbol,'quotes':quotes.result(),'financials':financials.result(),'holders':holders.result() if holders else None,'filings':filings.result()}


@router.get('/research/source-text/{identity}')
def public_source_text(identity:Annotated[str,Path(pattern=r'^(?:[0-9a-f]{24}|research\.[a-z0-9_-]{1,80})$')],
                       symbol:PublicSubject | None=None,revision:int | None=Query(None,ge=1),
                       q:str=Query('',max_length=100),text_revision:int | None=Query(None,ge=1)):
    try:
        return filing_research.passages(identity=identity,query=q,symbol=symbol,revision=revision,text_revision=text_revision)
    except LookupError as exc:
        raise HTTPException(404,'该版本没有对应的公开原文') from exc
    except ValueError as exc:
        raise HTTPException(422,'请使用目录中登记的文档及版本') from exc


@router.get('/research/rating-schedule')
def daily_rating_schedule() -> rating_schedule.ScheduleStatus:
    return rating_schedule.status()


@router.get('/research/validation')
def research_validation() -> validation.ValidationView:
    return validation.latest()


@router.get('/research/stability')
def research_stability_board(track_acceptance: bool=False) -> research_stability.StabilityBoard:
    return research_stability.with_validation(research_stability.latest(),track_acceptance=track_acceptance)


@router.get('/research/falsifiers/{revision}')
def rating_falsifiers(revision: Annotated[int,Path(gt=0)],symbol:HistorySymbol | None=None,
                      report_revision: int | None=Query(None,gt=0),release_revision: int | None=Query(None,gt=0)):
    from .falsifiers import for_edition
    try:return for_edition(revision,symbol,report_revision,release_revision)
    except LookupError as exc:raise HTTPException(404,'未找到该时点的评级或验证报告。') from exc


@router.get('/research/paper-signals/{day}')
def paper_research_signals(day: date) -> research_stability.PaperBatch:
    try:
        return research_stability.paper_signals(day)
    except LookupError as exc:
        raise HTTPException(404,'该日暂无在正式收盘窗口内交付的冻结信号。') from exc


@router.get('/research/paper-ledger')
def paper_portfolio(day: date | None=None):
    from . import paper_ledger
    from .resource_store import ResourceNotFound
    try:return paper_ledger.status(day)
    except ResourceNotFound:raise HTTPException(404,'该日尚无已核验的模拟账页。') from None


@router.post('/research/paper-ledger')
def register_paper_portfolio():
    from . import paper_ledger
    return paper_ledger.activate()


@router.get('/research/price-quality')
def daily_price_quality(through: date | None = None, revision: int | None = Query(default=None, gt=0)):
    if revision is not None and through is None:
        raise HTTPException(422, "读取固定版本须指定交易日")
    try:
        number, _, report = price_quality.read_board(through, revision)
        if through is None:
            # Alias revisions and canonical report revisions have different IDs.
            through = date.fromisoformat(report["through"])
            number, _, report = price_quality.read_board(through)
        return {"revision":number, "session":"regular", "pair_order":["none","forward"], "report":report}
    except (price_quality.ResourceNotFound, LookupError):
        if through is not None:
            raise HTTPException(404, "该日线核验版本尚未保存") from None
        return {"revision":None, "report":None}


@router.post('/research/validation',status_code=202)
def start_validation(through: date | None = None) -> jobs.Job:
    try:return jobs.enqueue_validation(through)
    except ValueError as exc:raise HTTPException(422,str(exc)) from exc


def research_task(kind,through=None,experiment_id=None):
    now=datetime.now(timezone.utc)
    bucket=now.replace(minute=now.minute//15*15,second=0,microsecond=0).strftime('%Y-%m-%dT%H:%M')
    return ResearchTask(kind=kind,through=through or validation.latest_closed(),bucket=bucket,experiment_id=experiment_id)


@router.get('/research/events')
def research_events(revision:int | None=Query(None,ge=1)) -> EventBoard:
    if revision is None:
        return event_research.latest()
    from .resource_store import committed_resource
    try:
        return committed_resource(event_research.LATEST, EventBoard, revision)[2]
    except LookupError as exc:
        raise HTTPException(404,'未找到该次事件研究版本') from exc


@router.post('/research/events',status_code=202)
def refresh_events() -> jobs.Job:
    return jobs.enqueue_research(research_task('event-study'))


@router.get('/research/minute-prices')
def minute_price_evidence(symbol: UsSymbol, day: date, revision: int | None = Query(default=None, ge=1)) -> MinutePriceEvidence:
    return minute_research.price_evidence(symbol, day, revision)


@router.get('/research/minute-coverage')
def minute_coverage_status() -> minute_coverage.CoverageView:
    return minute_coverage.view()


@router.get('/research/minute-coverage/{day}')
def minute_coverage_day(day:date) -> minute_coverage.CoverageDay:
    from .resource_store import ResourceNotFound
    try:return minute_coverage.CoverageDay.model_validate(latest_resource(minute_coverage.day_key(day),minute_coverage.CoverageDay))
    except ResourceNotFound as exc:raise HTTPException(404,'此交易日尚无覆盖核验记录。') from exc


@router.get('/research/events/{event_key}/evidence')
def event_evidence(event_key: Annotated[str,Path(pattern='^[0-9a-f]{64}$')],as_of: AwareDatetime | None = None) -> list[FactVersion]:
    event=next(iter(event_store.events(as_of=as_of,keys=[event_key],limit=1)),None)
    if event is None:raise HTTPException(404,'此时点未找到已存事件')
    return event_store.facts(ids=event.fact_ids,as_of=as_of,latest=False,limit=500)


@router.get('/research/events/{event_key}/versions')
def event_editions(event_key: Annotated[str,Path(pattern='^[0-9a-f]{64}$')],
                   limit:int=Query(20,ge=1,le=100),before:int | None=Query(None,gt=0),as_of:AwareDatetime | None=None):
    return event_store.event_versions(event_key,limit=limit,before=before,as_of=as_of)


@router.get('/research/facts')
def research_facts(subject: str | None = None,as_of: AwareDatetime | None = None,
                   limit: int = Query(100,ge=1,le=500)) -> list[FactVersion]:
    return event_store.facts(subject=subject,as_of=as_of,limit=limit)


@router.get('/research/facts/by-id')
def facts_by_id(ids: list[int] = Query(min_length=1,max_length=30)) -> list[FactVersion]:
    return event_store.facts(ids=ids,latest=False,limit=30)


@router.get('/research/probabilities')
def probability_report() -> probability_research.ProbabilityBoard:
    return probability_research.latest()


@router.get('/research/experiments')
def experiment_report() -> model_experiments.ExperimentBoard:
    return model_experiments.latest()


@router.post('/research/experiments/continuations')
def continue_experiments() -> model_experiments.ContinuationPolicy:
    policy=model_experiments.ensure_continuations()
    model_experiments.refresh_evaluation(validation.latest_closed())
    return policy


@router.get('/research/annual')
def annual_result(year: int | None = Query(None,ge=2000,le=2098)) -> annual_review.AnnualBoard | None:
    from .resource_store import ResourceUnavailable
    try:return annual_review.latest(year)
    except ResourceUnavailable:return None


@router.post('/research/annual',status_code=202)
def run_annual(year: int | None = Query(None,ge=2000,le=2098)) -> jobs.Job:
    try:return jobs.enqueue_maintenance(annual_review.request(year))
    except ValueError as exc:raise HTTPException(422,str(exc)) from exc


@router.get('/research/storage')
def storage_status():return storage_archive.status()


@router.post('/research/storage/archives',status_code=202)
def archive_resources(through: date | None = None) -> jobs.Job:
    try:
        spec=storage_archive.request(through or validation.latest_closed())
        if spec is None:raise ValueError('该截止日前没有尚未归档的资源')
        return jobs.enqueue_maintenance(spec)
    except ValueError as exc:raise HTTPException(422,str(exc)) from exc


@router.get('/research/storage/archives/{revision}')
def archive_download(revision: int):
    from fastapi.responses import FileResponse
    from .research_db import connect_from_env
    from .resource_store import committed_resource
    with connect_from_env() as conn,conn.cursor() as cur:
        cur.execute("SELECT resource_key FROM msr_v1_resource WHERE id=%s AND resource_key LIKE 'resource-archive/%%'",(revision,))
        row=cur.fetchone()
    if row is None:raise HTTPException(404,'未找到归档版本')
    report=committed_resource(row[0],storage_archive.ArchiveReport,revision)[2]
    path=(storage_archive.ROOT/report['file'].replace('\\','/')).resolve()
    if not path.is_relative_to((storage_archive.ROOT/'data/archives/resources').resolve()) or not path.is_file():
        raise HTTPException(404,'归档文件不可用')
    return FileResponse(path,filename=path.name,media_type='application/zip')


@router.post('/research/experiments')
def register_experiment(spec: model_experiments.ExperimentSpec) -> model_experiments.ExperimentPlan:
    try:return model_experiments.register(spec)
    except ValueError as exc:raise HTTPException(422,str(exc)) from exc


@router.post('/research/experiments/{identity}/runs',status_code=202)
def run_experiment(identity: Annotated[str,Path(pattern='^[a-z0-9][a-z0-9_-]{2,60}$')]) -> jobs.Job:
    try:return jobs.enqueue_research(research_task('experiment',experiment_id=identity))
    except ValueError as exc:raise HTTPException(422,str(exc)) from exc


@router.get('/research/rating-backfills')
def rating_backfills(day: date | None = None):
    try:return rating_backfill.board(day)
    except ValueError as exc:raise HTTPException(422,str(exc)) from exc


@router.post('/research/rating-backfills',status_code=202)
def start_rating_backfill(day: date,period: ratings.Slot) -> jobs.Job:
    try:return rating_backfill.enqueue(day,period,retry=True)
    except ValueError as exc:raise HTTPException(409,str(exc)) from exc


def _replay_request(symbol,days,end):
    if days not in (7,20):raise HTTPException(422,'历史重算仅支持 7 或 20 个交易日')
    try:return rating_replay.request(symbol,days,end)
    except ValueError as exc:raise HTTPException(422,str(exc)) from exc


@router.post('/research/rating-replays',status_code=202)
def start_rating_replay(symbol: HistorySymbol = ratings.MARKET,days: int = Query(7,json_schema_extra={'enum':[7,20]}),
                        end: date | None = None) -> jobs.Job:
    return jobs.enqueue_replay(_replay_request(symbol,days,end))


@router.get('/research/rating-replays')
def saved_rating_replay(symbol: HistorySymbol = ratings.MARKET,days: int = Query(7,json_schema_extra={'enum':[7,20]}),
                        end: date | None = None) -> rating_replay.ReplayRun | None:
    return rating_replay.saved(_replay_request(symbol,days,end))


@router.get('/research/rating-history')
def daily_research_history(symbol: HistorySymbol | None = None,days: int = Query(30,ge=1,le=180),
                           end: date | None = None,model_version: str | None = None,
                           scope: str | None = None) -> rating_history.HistoryBoard:
    try:return rating_history.history(symbol=symbol,days=days,end=end,model_version=model_version,scope=scope)
    except ValueError as exc:raise HTTPException(422,str(exc)) from exc


@router.get('/research/rating-history/revisions/{revision}/{symbol}')
def original_research_evidence(revision: int,symbol: HistorySymbol) -> ratings.PublishedEdition:
    try:return rating_history.source_edition(revision,symbol)
    except LookupError as exc:raise HTTPException(404,'未找到对应的历史研判证据。') from exc


@router.get('/research/rating-history/{symbol}/{day}')
def research_history_day(symbol: HistorySymbol,day: date,model_version: str | None = None) -> rating_history.HistoryDay:
    return rating_history.day_records(symbol,day,model_version)


@router.get("/ratings")
def latest_ratings(revision: int | None = Query(None,gt=0)) -> ratings.PublishedEdition:
    try:return ratings.saved_rating(revision=revision)
    except LookupError as exc:raise HTTPException(404,"尚无对应的市场研判。") from exc


def _web_rating_request(job):
    if not job.task or job.task.kind in ('macro-review','research-run'):
        from .manual_analysis import request_dispatch
        request_dispatch(job.id)
    return job


@router.post("/ratings", status_code=202)
def query_market_ratings(daily: bool = False) -> jobs.Job:
    if daily:
        try:return rating_schedule.tick(manual=True)
        except jobs.JobWindowExpired as exc:raise HTTPException(409,str(exc)) from exc
    return _web_rating_request(jobs.enqueue())


@router.post("/ratings/{symbol}", status_code=202)
def query_stock_rating(symbol: UsSymbol) -> jobs.Job:
    return _web_rating_request(jobs.enqueue(symbol))


@router.get("/analysis-jobs")
def job_board(limit: int = Query(20,ge=1,le=100),symbol: UsSymbol | None = None) -> jobs.JobBoard:
    return jobs.board(limit,symbol)


JobId = Annotated[str, Path(pattern="^[0-9a-f]{32}$")]


def _job_read(fn,job_id):
    try:return fn(job_id)
    except LookupError as exc:raise HTTPException(404,'未找到该研判任务。') from exc
    except jobs.JobNotReady as exc:raise HTTPException(409,str(exc)) from exc
    except jobs.JobWindowExpired as exc:raise HTTPException(409,str(exc)) from exc


@router.get("/analysis-jobs/{job_id}")
def analysis_job(job_id: JobId) -> jobs.Job:
    return _job_read(jobs.get_job,job_id)


@router.get("/analysis-jobs/{job_id}/result")
def analysis_result(job_id: JobId) -> rating_backfill.Report | sector_digest.Report | research_v4.Result | ratings.PublishedEdition | rating_replay.ReplayRun | validation.ValidationBoard | EventBoard | minute_coverage.CoverageBoard | turning_monitor.Window | model_experiments.ExperimentRun | annual_review.AnnualBoard | storage_archive.ArchiveReport:
    return _job_read(jobs.result,job_id)


@router.post("/analysis-jobs/{job_id}/retry", status_code=202)
def retry_job(job_id: JobId) -> jobs.Job:
    try:return _web_rating_request(_job_read(jobs.retry,job_id))
    except ValueError as exc:raise HTTPException(409,str(exc)) from exc


@router.get('/research/capabilities')
def research_capabilities():
    return research_v4.capabilities()


@router.get('/research/runtime')
def backend_status(response:Response):
    response.headers['Cache-Control']='no-store'
    return research_entry.runtime()


@router.post('/research/analyze',responses={202:{'description':'模型任务已登记'}})
def analyze_request(body:research_entry.AnalysisRequest,response:Response) -> research_entry.AnalysisResponse:
    response.headers['Cache-Control']='no-store'
    try:
        result=research_entry.analyze(body)
    except (LookupError,price_quality.ResourceNotFound) as exc:
        raise HTTPException(404,'未找到相应证据版本') from exc
    except ValueError as exc:
        raise HTTPException(409 if body.action=='run' else 422,'研究输入与冻结版本不符或资料不足，请重新预览') from exc
    if result.job is not None:response.status_code=202
    return result


@router.get('/market-data/status')
def market_data_status():
    return longbridge_gateway.status()


@router.get('/market-data/quotes')
def market_data_quotes(symbols: Annotated[list[market_evidence.Symbol],Query(min_length=1,max_length=20)],
                       response:Response):
    response.headers['Cache-Control']='no-store'
    return market_evidence.quotes(symbols)


@router.post('/market-data/snapshots')
def collect_market_data(body:market_evidence.Query):
    return market_evidence.view(market_evidence.snapshot(body))


@router.post('/market-data/import')
def import_market_data(body:market_evidence.Upload):
    return market_evidence.view(market_evidence.ingest(body))


@router.get('/market-data/snapshots/{revision}')
def frozen_market_data(revision:Annotated[int,Path(gt=0)]):
    try:return market_evidence.view(market_evidence.read(revision))
    except (LookupError,price_quality.ResourceNotFound) as exc:raise HTTPException(404,'市场数据版本不存在') from exc


@router.get('/research/briefings')
def sector_briefings():
    return sector_schedule.status()


@router.get('/research/agriculture')
def agriculture_evidence(revision:int|None=Query(None,gt=0)):
    from .agriculture import read
    try:return read(revision)
    except (LookupError,price_quality.ResourceNotFound) as exc:raise HTTPException(404,'暂无对应农业观测') from exc


@router.get('/research/agriculture/validation')
def agriculture_validation():
    from .agri_validation import board
    return board()


@router.get('/research/sector-news')
def sector_news_digest():
    from .sector_history import dashboard
    return dashboard()


@router.post('/research/briefings',status_code=202)
def create_briefing(push:bool=False) -> jobs.Job:
    try:return sector_schedule.manual(push)
    except ValueError as exc:raise HTTPException(409,str(exc)) from exc


@router.get('/research/briefings/{revision}')
def read_briefing(revision:Annotated[int,Path(gt=0)]):
    try:
        rid,report=sector_digest.read(revision)
        return dict(revision=rid,report=report,preview=feishu_push.push(rid,True))
    except price_quality.ResourceNotFound as exc:raise HTTPException(404,'简报不存在或不可用') from exc


@router.post('/research/feishu/push')
def push_briefing(body:feishu_push.PushRequest|None=None):
    body=body or feishu_push.PushRequest()
    try:return feishu_push.push(body.revision,body.dry_run)
    except price_quality.ResourceNotFound as exc:raise HTTPException(404,'请先生成综合研判') from exc
    except ValueError as exc:raise HTTPException(409,str(exc)) from exc


@router.get('/research/price-rechecks')
def extended_price_quality():
    from .research_prices import coverage
    return coverage(validation.latest_closed())


@router.get('/research/paper-comparison')
def paper_comparison():
    from .paper_comparison import board
    try:return board()
    except price_quality.ResourceNotFound as exc:raise HTTPException(404,'尚无合资格模拟账页') from exc


@router.post('/research/paper-reconciliation')
def import_paper_export(body:paper_reconciliation.Export):
    try:return paper_reconciliation.archive(body)
    except (LookupError,price_quality.ResourceNotFound) as exc:raise HTTPException(404,'本地模拟账页或价格版本不存在') from exc
    except ValueError as exc:raise HTTPException(422,'模拟记录与原账页不符') from exc


@router.get('/research/paper-reconciliation/{revision}')
def read_paper_export(revision:Annotated[int,Path(gt=0)]):
    try:return paper_reconciliation.load(revision)
    except price_quality.ResourceNotFound as exc:raise HTTPException(404,'未找到模拟对账版本') from exc


@router.get('/research/validation/diagnostics')
def validation_diagnostics(revision:int|None=Query(None,gt=0)):
    from .research_diagnostics import board
    try:return board(revision)
    except (LookupError,price_quality.ResourceNotFound) as exc:raise HTTPException(404,'缺少指定验证或原始证据') from exc


@router.get('/research/validation/opportunities')
def validation_opportunities(revision:int|None=Query(None,gt=0),registration_revision:int|None=Query(None,gt=0)):
    from .opportunities import board
    try:return board(revision,registration_revision)
    except (LookupError,price_quality.ResourceNotFound) as exc:raise HTTPException(404,'未找到指定的验证或登记版本') from exc


@router.get('/research/validation/cohorts')
def validation_cohorts(revision: int | None = Query(None,gt=0),model_version: str | None = None):
    from .research_scores import board
    try:return board(revision,model_version)
    except (LookupError,price_quality.ResourceNotFound) as exc:raise HTTPException(404,'尚无此验证版本') from exc


@router.post('/research/prepare')
def prepare_research(body: research_v4.Question) -> research_v4.Packet:
    try:return research_v4.prepare(body)
    except (LookupError,price_quality.ResourceNotFound) as exc:raise HTTPException(404,'未找到相应的标的或冻结版本') from exc
    except ValueError as exc:raise HTTPException(422,str(exc)) from exc


@router.get('/research/runs')
def research_run_history(limit:int = Query(20,ge=1,le=100)) -> list[jobs.Job]:
    return research_runs.history(limit)


@router.post('/research/runs',status_code=202)
def start_research(body: research_v4.Question,expected_id: str | None = Query(None,pattern='^[a-f0-9]{64}$'),
                   dispatch:bool=True) -> jobs.Job:
    try:
        job=research_runs.submit_question(body,expected_id)
        return _web_rating_request(job) if dispatch else job
    except (LookupError,price_quality.ResourceNotFound) as exc:raise HTTPException(404,'未找到相应的标的或冻结版本') from exc
    except ValueError as exc:raise HTTPException(409,str(exc)) from exc


@router.get("/ratings/scorecard")
def rating_scorecard():
    return ratings.scorecard()


@router.get("/ratings/daily-review")
def daily_rating_review() -> DailyReview:
    return latest_review()


@router.get("/ratings/{symbol}")
def saved_stock_rating(symbol: UsSymbol, revision: int | None = Query(None,gt=0)) -> ratings.PublishedEdition:
    try:
        return ratings.saved_rating(symbol,revision)
    except LookupError as exc:
        raise HTTPException(404, "未找到该标的的指定评级版本。" if revision else "该标的尚无保存的评级，可生成首次研判。") from exc


@router.get("/research/macro-assessment")
def macro_model() -> MacroAssessment:
    return latest_resource(ASSESSMENT_KEY,MacroAssessment)


@router.get('/research/macro-factors')
def macro_factor_board():
    from .macro_factors import latest
    return latest()


@router.get('/research/crypto')
def crypto_observations():
    from .crypto_market import board
    return board()


@router.get('/research/release-linkage')
def release_linkage_status():
    from .release_linkage import latest
    return latest()


@router.get('/research/analysis-mode')
def analysis_mode_status():
    from .analysis_control import status
    return status()


@router.get('/research/manual-analysis/{job_id}')
def manual_analysis_input(job_id: JobId,compact: bool=False):
    from .manual_analysis import READY,read
    from .resource_store import ResourceNotFound
    try:return read(job_id,compact=True) if compact else read(job_id)
    except ResourceNotFound:
        job=_job_read(jobs.get_job,job_id)
        if job.status=='waiting_manual' and job.result_key==READY+job_id:
            return {'id':job_id,'status':'awaiting_claim','request_day':job.request_day,'model_version':job.model_version}
        raise HTTPException(404,'接管资料尚未准备完成，请查看任务状态。') from None


@router.post('/research/manual-analysis/{job_id}/claim')
def claim_manual_analysis(job_id: JobId):
    from .manual_analysis import accept
    try:return _job_read(accept,job_id)
    except ValueError as error:raise HTTPException(409,str(error)) from error


@router.post('/research/manual-analysis/{job_id}')
def manual_analysis_submit(job_id: JobId,body: Submission):
    from .manual_analysis import submit
    try:return submit(job_id,body)
    except ValueError as error:raise HTTPException(409,str(error)) from error


@router.get('/research/factor-research')
def factor_research_sources(as_of: AwareDatetime | None = None):
    from .factor_research import latest
    from .resource_store import ResourceNotFound
    if as_of is None:
        return latest()
    if as_of>datetime.now(timezone.utc):
        raise HTTPException(422,'历史查询截止时间不能晚于当前时间。')
    try:
        return latest(as_of)
    except ResourceNotFound as exc:
        raise HTTPException(404,str(exc)) from exc


@router.get("/research/macro-regime")
def macro_regime() -> Regime:
    return latest_resource(KEY, Regime)


@router.get("/research/futu-macro", response_model_exclude={"seen"})
def last_futu_macro() -> futu_macro.Monitor:
    return futu_macro.saved_monitor()


@router.get("/research/futu-macro/history")
def futu_macro_history(limit: int = Query(default=20, ge=1, le=100)):
    return futu_macro.history(limit)


@router.get("/research/futu-macro/history/{revision_id}", response_model_exclude={"seen"})
def futu_macro_revision(revision_id: int) -> futu_macro.Monitor:
    try:
        return futu_macro.saved_monitor(revision_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/research/futu-macro", response_model_exclude={"seen"})
def analyze_futu_macro(day: date | None = Query(None, alias="date"),
                       strategy: list[str] = Query(default=[])) -> futu_macro.Monitor:
    try:
        return futu_macro.manual_monitor(day, strategy)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except QuoteError as exc:
        raise HTTPException(503, str(exc)) from exc


class CurrentDecision(DecisionRun):
    stale: bool


@router.get("/research/macro-decision")
def macro_decision() -> CurrentDecision:
    saved = latest_resource(DECISION_KEY, DecisionRun)
    return CurrentDecision(**saved, stale=datetime.now(timezone.utc) >= datetime.fromisoformat(saved["refresh_after"]))


@router.get("/research/macro-decision/evidence/{digest}")
def decision_evidence(digest: str) -> DecisionInput:
    import re
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise HTTPException(422, "无效快照摘要")
    return latest_resource("macro-ai-packet:"+digest, DecisionInput)


@router.get("/research/watchlist")
def watchlist() -> list[Followed]:
    return list_followed()


@router.put("/research/watchlist/{symbol}")
def watch(symbol: UsSymbol) -> list[Followed]:
    return _security(follow, symbol)


@router.delete("/research/watchlist/{symbol}")
def unwatch(symbol: UsSymbol) -> list[Followed]:
    return follow(symbol, False)


@router.post("/research/stock-decision/{symbol}")
def stock_judgement(symbol: UsSymbol) -> ModelNote:
    return _security(lambda s: read_resource("macro-ai-stock:v2:"+s, lambda: judge(security_input(s)), ModelNote, 60), symbol)


@router.get("/research/stock-decision/{symbol}")
def last_stock_judgement(symbol: UsSymbol) -> ModelNote:
    return latest_resource("macro-ai-stock:v2:"+symbol, ModelNote)


@router.post("/research/macro-regime/interpret")
def macro_interpret(as_of: Annotated[AwareDatetime, Body(embed=True)]) -> ModelNote:
    return interpret(as_of)


@router.get("/calendar", response_model_exclude_unset=True)
def calendar(start: date | None = None, weeks: int | None = Query(None, ge=1, le=2)) -> model.EconomicCalendar:
    try:
        return service.calendar(start, weeks)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/market-context", response_model_exclude_unset=True)
def market_context() -> model.MarketContext:
    return service.market_context()


@router.get("/sentiment", response_model_exclude_unset=True)
def market_sentiment() -> model.MarketWatch:
    return {**market_watch(service.market_context()), "symbols": load_settings().sentiment_symbols}


def _security(read, symbol):
    try:
        return read(symbol)
    except LookupError as exc:
        if isinstance(exc, KeyError):
            raise
        raise HTTPException(404, "长桥未找到该美股代码") from exc


@router.get("/sentiment/{symbol}", response_model_exclude_unset=True)
def stock_sentiment(symbol: UsSymbol) -> model.StockSignal:
    return _security(service.stock_reading, symbol)


@router.get("/macro-series", response_model_exclude_unset=True)
def macro_series() -> model.MacroData:
    return service.macro()


@router.get("/research/brief/{symbol}", response_model_exclude_unset=True)
def brief(symbol: UsSymbol) -> model.ResearchBrief:
    return _security(service.brief, symbol)


@router.get("/sectors", response_model_exclude_unset=True)
def sectors() -> model.Sectors:
    return service.themes()


@router.get("/research/methods", response_model_exclude_unset=True)
def methods() -> model.ResearchMethods:
    return service.methods()


@router.get("/research/observations", response_model_exclude_unset=True)
def observation_status() -> model.WorkerStatus:
    return service.worker_status()


@router.get("/market-context/replays/2026-11-23", response_model_exclude_unset=True)
def replay() -> model.MarketContext:
    return service.archived("replay:2026-11-23:v1", "data/runs/2026-11-23/market_context.json", model.MarketContext)


@router.get("/references/szdt/2026-11-24", response_model_exclude_unset=True)
def manual_reference() -> model.ManualReference:
    return service.archived("szdt:2026-11-24:v1", "data/runs/2026-11-24/szdt_observations.json", model.ManualReference)


@router.get("/research/macro-reports", response_model_exclude_unset=True)
def reports() -> model.Dossier:
    return service.pdf_reports()
