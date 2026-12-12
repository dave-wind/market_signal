"""Isolated MySQL checks and honest replay of already archived historical prices."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timedelta,timezone,date
import json
import os
import sys
import time
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from market_signal import event_store,db_schema,resource_store,market_state
from market_signal import event_research,probability_research,ratings,model_experiments
from market_signal.event_models import Event
from market_signal.research_db import connect_from_env

ROOT=Path(__file__).resolve().parents[1]


def verify_institution_catalog_history():
    from market_signal import factor_research as research
    source=json.loads((ROOT/'config/factor_research.json').read_text(encoding='utf-8'))['sources'][0]
    def save(title):
        now=datetime.now(timezone.utc)
        item={**source,'title':title}
        data=research.ResearchCatalog(imported_at=now,reviewed_at=now,content_sha256=event_store.digest(item),
                                      sources=[item],review_method='isolated test')
        resource_store.read_resource(research.KEY,lambda:data.model_dump(mode='json'),research.ResearchCatalog,0)
    save('First edition')
    original,cutoff,_=resource_store.committed_resource(research.KEY,research.ResearchCatalog)
    time.sleep(.03)
    save('Corrected edition')
    current=research.latest()
    previous=research.latest(cutoff)
    assert current['revision']!=original and current['sources'][0]['title']=='Corrected edition'
    assert previous['revision']==original and previous['sources'][0]['title']=='First edition'
    try:
        research.latest(cutoff-timedelta(microseconds=1))
    except resource_store.ResourceNotFound:
        pass
    else:
        raise AssertionError('An institution catalog was visible before its first saved revision')
    print('isolated_mysql: two catalog editions and first-visibility boundary passed')


def verify_experiment_history():
    from market_signal.event_models import EventBoard
    from market_signal.experiment_scoring import outcome_reader
    from market_signal.research_db import _digest, _serialize
    from market_signal.validation_models import ClosingSeries
    now=datetime.now(timezone.utc)
    report=EventBoard(generated_at=now,through=now.date(),events=[],windows=[],quality={},gaps=[]).model_dump(mode='json')
    source,alias='fixture:observations','fixture:latest'
    resource_store.read_resource(source,lambda:report,EventBoard,0)
    resource_store.publish_reference(alias,source,EventBoard)
    cutoff=datetime.now(timezone.utc)
    time.sleep(.03)
    resource_store.read_resource(source,lambda:report,EventBoard,0)
    at_cutoff=resource_store.resources_at([source,alias],EventBoard,cutoff)
    assert at_cutoff[source][1]<=cutoff and at_cutoff[alias][2]==report
    later={**report,'generated_at':datetime.now(timezone.utc).isoformat(),'gaps':['source revised']}
    resource_store.read_resource(source,lambda:later,EventBoard,0)
    resource_store.publish_reference(alias,source,EventBoard)
    assert resource_store.resources_at([source,alias],EventBoard,cutoff)==at_cutoff
    assert resource_store.resources_at([alias],EventBoard,datetime.now(timezone.utc))[alias][2]['gaps']==['source revised']
    assert not resource_store.resources_at([alias],EventBoard,now-timedelta(seconds=1))

    def publish(gaps):
        value={**report,'generated_at':datetime.now(timezone.utc).isoformat(),'gaps':gaps}
        return resource_store.save_report('fixture:paired-summary',value,EventBoard,only_changes=True)
    with ThreadPoolExecutor(max_workers=4) as pool:
        initial=list(pool.map(lambda _:publish([]),range(6)))
    assert all(row==initial[0] for row in initial)
    assert len(resource_store.resource_history('fixture:paired-summary',EventBoard,10))==1
    publish(['price gap']);publish([])
    versions=resource_store.resource_history('fixture:paired-summary',EventBoard,10)
    assert [row[2]['gaps'] for row in versions]==[[],['price gap'],[]]
    with connect_from_env() as conn,conn.cursor() as cur:
        cur.execute('SELECT COUNT(*) FROM msr_v1_resource WHERE resource_key LIKE %s',('report:fixture:paired-summary:%',))
        assert cur.fetchone()==(3,)

    # Exercise a history longer than the former global limit and a neighbouring key.
    payload=_serialize(report)
    keys=['fixture/a_b/'+str(i) for i in range(1001)]+['fixture/axb/0']
    with connect_from_env() as conn,conn.cursor() as cur:
        cur.executemany('INSERT INTO msr_v1_resource (resource_key,first_seen_at_utc,checked_at_utc,payload_sha256,payload_json) '
                        'VALUES (%s,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6),%s,%s)',[(key,_digest(payload),payload) for key in keys])
        conn.commit()
    assert sum(1 for _ in model_experiments._resources('fixture/a_b/',EventBoard))==1001

    cal=ratings.calendar()
    days=list(cal.sessions_in_range('2025-06-02','2025-07-15').date)
    start,due=days[0],days[20]
    for symbol,vintage,step in [('SPY.US',due,1),('QQQ.US',days[21],2),('SPY.US',days[22],1),('QQQ.US',days[22],2)]:
        values={day:100+step*i for i,day in enumerate(days) if day<=vintage}
        series=ClosingSeries(symbol=symbol,start=start,end=vintage,closes=values,fetched_at=now)
        resource_store.read_resource('event-prices:v1:'+symbol+':'+str(vintage),
            lambda:series.model_dump(mode='json'),ClosingSeries,None)
    assert outcome_reader(days[21],{})('QQQ.US',start,due) is None
    assert outcome_reader(days[22],{})('QQQ.US',start,due)==20
    assert outcome_reader(days[22],{})(ratings.MARKET,start,due)==20
    print('isolated_mysql: historical revisions and pinned references, concurrent report reuse and reversion, 1001 scoped runs, same-vintage archived returns passed')


def verify_consensus_history():
    from market_signal import earnings_reconciliation as e
    period = 'Q4 2027'
    key = e.snapshot_key(period)
    original = dict(revenue=100.0, eps=0.0)
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda _:e.save_estimate(period, original),range(4)))
    first, _, before = resource_store.committed_resource(key,e.Consensus)
    cutoff = datetime.now(timezone.utc)
    time.sleep(.04)
    e.save_estimate(period,dict(revenue=102.0,eps=.1))
    second, _, current = resource_store.committed_resource(key,e.Consensus)
    assert first != second and before['eps'] == 0 and current['eps'] == .1
    assert resource_store.resources_at([key],e.Consensus,cutoff)[key][0] == first
    e.save_estimate(period,dict(revenue=102.0,eps=.1))
    assert resource_store.committed_resource(key,e.Consensus)[0] == second
    assert len(resource_store.resource_history(key,e.Consensus,10)) == 2


def verify_daily_price_quality():
    from unittest.mock import Mock, patch
    from market_signal import price_quality as quality, research_validation as validation
    from market_signal.context_provider import DailySample
    end = validation.latest_closed()
    cal = ratings.calendar()
    first, middle, _ = cal.sessions_in_range(cal.session_offset(end,-2),end).date
    provider = Mock()
    provider.action_calendar.return_value = ([], True)
    missing = True
    def sample(symbol, start, through, adjustment):
        closes = {day:100 for day in cal.sessions_in_range(start,through).date}
        if missing and symbol == "SPY.US" and adjustment == "forward":
            closes.pop(through)
        return DailySample(closes)
    provider.daily_close_sample.side_effect = sample
    with patch.object(quality,"scope",return_value={"SPY.US","KO.US"}), patch.object(quality,"context_provider",return_value=provider):
        with ThreadPoolExecutor(max_workers=2) as pool:
            reports = list(pool.map(quality.refresh,[first,first]))
        assert reports[0] == reports[1] and reports[0]["status"] == "incomplete"
        assert provider.daily_close_sample.call_count == 4
        initial, _, original = quality.read_board(first)
        quality.refresh(first)
        assert provider.daily_close_sample.call_count == 4
        with patch.object(quality,"RETRY",timedelta(0)):
            quality.refresh(first)
            assert quality.read_board(first)[0] == initial
            assert provider.daily_close_sample.call_count == 6 and all(call.args[0]=="SPY.US" for call in provider.daily_close_sample.call_args_list[-2:])
            missing = False
            assert quality.refresh(first)["status"] == "clean"
        repaired = quality.read_board(first)[0]
        assert repaired != initial and quality.read_board(first, initial)[2] == original
        quality.scheduled_tick()
        assert quality.read_board(middle)[2]["previous_revision"] == repaired
        assert quality.read_board()[2]["through"] == str(end)
        calls = provider.daily_close_sample.call_count
        quality.scheduled_tick()
        assert provider.daily_close_sample.call_count == calls
    print("isolated_mysql: price quality concurrent fetch, bounded retry, immutable correction and missed-session recovery passed")


def verify_rating_result_versions():
    from unittest.mock import patch
    from market_signal import rating_history, research_validation
    rating_history.initialize()
    through=research_validation.latest_closed()
    calls=[]
    def build(snapshot,slot,symbol,*,progress=None):
        calls.append(symbol)
        return ratings.Edition(model_version=ratings.VERSION,model="isolated",slot=slot,
            published_at=datetime.now(timezone.utc),source_session=through,horizon=20,
            cards=[ratings.Rated(id=symbol,name=symbol,scope="stock",grade=len(calls)+1,previous=None,
                                 reasons=["Request "+str(len(calls))],falsifier="Fixture")],
            evidence={"request_number":len(calls)}).model_dump(mode="json")
    def publish(identity):
        return ratings.publish({},"query","NVDA.US",request_id=identity)
    day=datetime.now(ZoneInfo("America/New_York")).date()
    first_key=ratings.publication_key("query","NVDA.US",day,"a"*32)
    second_key=ratings.publication_key("query","NVDA.US",day,"b"*32)
    with patch.object(ratings,"_build",side_effect=build),patch.object(ratings,"update_on_change") as cache:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first=list(pool.map(publish,["a"*32]*2))
        assert first[0]==first[1] and len(calls)==1
        original,_,payload=resource_store.committed_resource(first_key,ratings.Edition)
        rating_history.archive_revision(original)
        time.sleep(.03)
        second=publish("b"*32)
        newer=resource_store.committed_resource(second_key,ratings.Edition)[0]
        rating_history.archive_revision(newer)
        assert len(calls)==2 and second["evidence"]!=first[0]["evidence"]
        assert publish("a"*32)==first[0] and len(calls)==2
        cache.assert_not_called()
    assert resource_store.committed_resource(first_key,ratings.Edition,original)[2]==payload
    old=rating_history.source_edition(original,"NVDA.US")
    latest=ratings.saved_rating("NVDA.US")
    assert old.revision_id==original and old.evidence==first[0]["evidence"]
    assert latest.revision_id==newer and latest.evidence==second["evidence"]
    history=rating_history.day_records("NVDA.US",latest.history_date)
    assert [r.revision_id for r in history.records]==[newer,original]
    assert history.records[0].published_at==latest.published_at and history.records[1].card==old.cards[0]
    assert rating_history.history(symbol="NVDA.US").series[0].points[-1].revision_id==newer
    assert ratings.editions(1,official=True)==[]
    print("isolated_mysql: rating requests freeze independently, retries reuse exact versions, latest and historical evidence agree")


def isolated():
    original=os.environ['MARKET_SIGNAL_DB_NAME']
    temporary='quant_research_test_'+uuid4().hex[:12]
    with connect_from_env() as admin:
        with admin.cursor() as cur:cur.execute('CREATE DATABASE '+db_schema.quote(temporary)+' CHARACTER SET utf8mb4')
        try:
            os.environ['MARKET_SIGNAL_DB_NAME']=temporary
            with connect_from_env() as connection:
                db_schema.initialize(connection,['msr_v1_resource','msr_v1_research_fact','msr_v1_research_event'])
                assert event_store.initialize(connection)['created']==0
            now=datetime.now(timezone.utc)
            fact=event_research.article_fact({'title':'Issuer reports quarterly revenue and updates guidance',
                'published_at':(now-timedelta(days=2)).isoformat(),'source':'isolated fixture',
                'url':'https://example.invalid/earnings'},'NVDA.US',now)
            with ThreadPoolExecutor(max_workers=4) as pool:rows=list(pool.map(lambda _:event_store.save_fact(fact),range(8)))
            assert len({r.id for r in rows})==1
            assert rows[0].available_at>=now
            changed=fact.model_copy(deep=True);changed.data['title']='Correction: issuer withdraws previous guidance'
            correction=event_store.save_fact(changed)
            assert correction.version==2 and correction.id!=rows[0].id
            restored=event_store.save_fact(fact)
            assert restored.version==3,'Returning to prior content must create a new visible version'
            history=event_store.facts(latest=False)
            assert [r.version for r in history]==[3,2,1]
            before=event_store.facts(as_of=correction.available_at-timedelta(microseconds=1))
            assert before[0].version==1
            event=Event(key='a'*64,category='earnings',identity='isolated earnings',title='Quarterly earnings',
                subjects=['NVDA.US'],fact_ids=[restored.id],available_at=restored.available_at,extracted_at=datetime.now(timezone.utc),
                information='new_fact',horizon='medium',coverage='title_only',falsifier='Issuer correction')
            event_store.save_event(event);event_store.save_event(event)
            assert len(event_store.events(subject='NVDA.US'))==1
            assert not event_store.events(as_of=now-timedelta(minutes=1))
            ids=event_store.events()[0].fact_ids
            assert event_store.facts(ids=ids,latest=False)[0].id==restored.id
            previous_cutoff=datetime.now(timezone.utc)
            # Windows 3.11 wall clocks can share one 15.6 ms tick. Make this
            # test's two distinct instants real rather than altering timestamps.
            time.sleep(.03)
            changed.data['title']='Issuer corrects the quarterly release again'
            event_store.save_fact(changed)
            assert event_store.events()[0].superseded_fact_ids==[restored.id]
            assert not event_store.events(as_of=previous_cutoff)[0].superseded_fact_ids
            from market_signal.db_migration import verify_relations
            with connect_from_env() as conn:assert not any(verify_relations(conn).values())
            verify_experiment_history()
            verify_institution_catalog_history()
            verify_consensus_history()
            verify_daily_price_quality()
            verify_rating_result_versions()
            print('isolated_mysql: concurrent dedup, corrections, reversion, as-of queries, event links passed')
        finally:
            os.environ['MARKET_SIGNAL_DB_NAME']=original
            with admin.cursor() as cur:cur.execute('DROP DATABASE '+db_schema.quote(temporary))


def replay():
    from market_signal.macro_assessment import CrossHistory
    with connect_from_env() as conn,conn.cursor() as cur:
        cur.execute("SELECT id,payload_json FROM msr_v1_resource WHERE resource_key LIKE 'macro-cross-history:v1:%' ORDER BY id DESC LIMIT 1")
        row=cur.fetchone()
    if not row:raise RuntimeError('No archived real daily price history')
    history=CrossHistory.model_validate_json(row[1])
    cal=ratings.calendar()
    days=list(cal.sessions_in_range(min(history.closes['SPY.US']),history.through).date)
    state=market_state.assess_prices(history.closes,days)
    # Recompute actual five-session forecasts one at a time with only prior
    # observations, then verify invariance to appending later prices.
    spy=history.closes['SPY.US']
    origins=list(range(300,len(days)-5,5))
    forecasts=[]
    for index in origins:
        subset=days[:index+1]
        result=market_state.assess_prices({'SPY.US':{d:spy[d] for d in subset}},subset)
        issued=cal.session_close(days[index])+timedelta(minutes=1)
        f=probability_research.Forecast(model_version=result.model_version,issued_at=issued,origin=days[index],
            due=days[index+5],training_through=days[index],input_sha256=event_store.digest(result.model_dump(mode='json')),
            source_revision=row[0],probabilities={p.state:p.probability for p in result.next_5d_state},
            unconditional=result.unconditional_next_5d,current_state=result.state)
        forecasts.append((str(index),f))
    results,missing,pending=probability_research.resolve(forecasts,spy,history.through)
    split=len(results)//2
    plan=probability_research.CalibrationPlan(activated_at=forecasts[0][1].issued_at,model_version=state.model_version,
        calibration_end=results[split-1][1].due,evaluation_end=results[-1][1].due,minimum_dates=20)
    fitted=probability_research.fit_calibrator(results,plan)
    evaluation=[r for r in results if r[1].origin>plan.calibration_end]
    scores={'raw':probability_research.scores(results,lambda f:f.probabilities),
            'unconditional':probability_research.scores(results,lambda f:f.unconditional),
            'evaluation_raw':probability_research.scores(evaluation,lambda f:f.probabilities)}
    if fitted:scores['evaluation_calibrated']=probability_research.scores(evaluation,lambda f:probability_research.temperature_scale(f.probabilities,fitted.temperature))
    report={'kind':'historical_replay_not_prospective','source':'Existing Longbridge regular forward-adjusted price archive',
        'source_revision':row[0],'fetched_at':history.fetched_at.isoformat(),'start':str(days[0]),'through':str(history.through),
        'sessions':len(days),'covered_symbols':list(history.closes),'forecast_origins':len(forecasts),
        'matured':len(results),'missing':missing,'scores':scores,
        'frozen_temperature':fitted.temperature if fitted else None,'historical_walk_forward':state.walk_forward,
        'limitations':['获取时前复权版本；规则选择已经参考历史，结果仅为研究诊断。',
                       '宏观及新闻首次发布版本尚未完整积累，不伪造其历史增量。'],
        'validated_predictive_edge':False,'probability_up':None}
    output=ROOT/'data/runs'/str(datetime.now(ZoneInfo('Asia/Shanghai')).date())/'research_system_replay.json'
    output.parent.mkdir(parents=True,exist_ok=True)
    output.write_text(json.dumps(report,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf8')
    print(json.dumps({'replay':str(output),'sessions':len(days),'origins':len(forecasts),'scores':scores},ensure_ascii=False))


if __name__=='__main__':
    isolated()
    if '--isolated-only' not in sys.argv:replay()
