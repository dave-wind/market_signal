"""Independent forward review of immutable agricultural close briefings."""
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from statistics import mean

from . import price_quality, ratings, research_metrics, sector_digest
from .agriculture import FUNDS, TOPIC
from .resource_store import ResourceNotFound, ResourceUnavailable, _read_payload

PROTOCOL='agriculture-outcomes/1.0'
HORIZONS=(1,5,20)
LIMIT=120


def evaluate(code, direction, entry, horizon, through, reader):
    cal=ratings.calendar()
    due=cal.session_offset(entry,horizon).date()
    data=dict(horizon=horizon,due=str(due),result_pct=None,hit=None,price_revision=None)
    if direction=='待核实':return dict(**data,status='abstained')
    if due>through:return dict(**data,status='pending')
    pin,board=reader(due)
    data['price_revision']=pin
    if not board or board.through!=due:
        return dict(**data,status='missing_quality')
    days=list(cal.sessions_in_range(entry,due).date)
    targets=[code,'SPY.US'] if code=='MOO.US' else [code]
    if (board.sessions[-len(days):]!=days or
            any(research_metrics.window_check(board,s,days) for s in targets)):
        return dict(**data,status='missing_prices')
    change=research_metrics.returns(board,code,days)
    if code=='MOO.US':change-=research_metrics.returns(board,'SPY.US',days)
    data['result_pct']=round(change,4)
    if direction!='中性' and data['result_pct']:
        data['hit']=(direction=='正向')==(data['result_pct']>0)
    return dict(**data,status='observed')


def summarize(reports, through, reader, now):
    cal=ratings.calendar()
    seen=set()
    rows=[]
    excluded=Counter()
    for rid,stored,r in reports:
        s=r.snapshot
        v=next((v for v in r.analysis.views if v.topic==TOPIC),None)
        if not v or not hasattr(v,'directions'):continue
        available=max(stored,r.created_at)
        if available>now:continue
        if s.period!='close' or not cal.is_session(s.price_day):
            excluded['other_period']+=1
            continue
        day=s.price_day
        entry=cal.next_session(day).date()
        close=cal.session_close(day).to_pydatetime()
        if (s.session!='last_regular_close' or s.cutoff<close+timedelta(minutes=15)
                or s.cutoff>r.created_at or available.astimezone(ratings.NY).date()!=day):
            excluded['outside_window']+=1
            continue
        if day in seen:
            excluded['duplicate']+=1
            continue
        seen.add(day)
        for code in FUNDS:
            call=v.directions[code]
            price=s.topics[TOPIC]['agri']['markets'].get(code,{})
            baseline=price.get('trailing_target_20d')
            points=[evaluate(code,call,entry,h,through,reader) for h in HORIZONS]
            result=points[-1]
            paired=None
            if baseline and result['hit'] is not None:
                paired=int(result['hit'])-int((baseline>0)==(result['result_pct']>0))
            rows.append(dict(revision=rid,day=str(day),entry=str(entry),available_at=available.isoformat(),
                input_revision=r.input_revision,agriculture_revision=s.revisions.get('agriculture'),
                model=r.model,prompt_version=r.prompt_version,code=code,direction=call,points=points,
                target='relative_spy_pp' if code=='MOO.US' else 'absolute_pct',
                baseline_20d=baseline,hit_difference=paired))
    summaries=[]
    for code,engine,prompt in sorted({(r['code'],r['model'],r['prompt_version']) for r in rows}):
        sample=[r for r in rows if (r['code'],r['model'],r['prompt_version'])==(code,engine,prompt)]
        mature=[r for r in sample if r['points'][-1]['status']=='observed']
        pairs=[r['hit_difference'] for r in sample if r['hit_difference'] is not None]
        summaries.append(dict(code=code,model=engine,prompt_version=prompt,observed=len(mature),
            neutral=sum(r['direction']=='中性' for r in sample),
            abstained=sum(r['direction']=='待核实' for r in sample),
            missing=sum(r['points'][-1]['status'].startswith('missing') for r in sample),
            pending=sum(r['points'][-1]['status']=='pending' for r in sample),
            paired=len(pairs),hit_delta_pp=round(100*mean(pairs),4) if pairs else None))
    return dict(protocol=PROTOCOL,through=str(through),dates=len(seen),excluded=dict(excluded),
                rows=rows,summaries=summaries,validated_predictive_edge=False,probability_up=None)


def board():
    from .research_jobs import database
    from .research_validation import latest_closed
    now=datetime.now(timezone.utc)
    with database() as conn,conn.cursor() as cur:
        cur.execute("SELECT id,checked_at_utc,payload_sha256,payload_json,first_seen_at_utc "
                    "FROM msr_v1_resource WHERE resource_key LIKE %s AND "
                    "JSON_UNQUOTE(JSON_EXTRACT(payload_json,'$.snapshot.period'))='close' AND "
                    "JSON_CONTAINS_PATH(payload_json,'one','$.snapshot.topics.agriculture') "
                    "ORDER BY first_seen_at_utc DESC,id DESC LIMIT %s",(sector_digest.OUTPUT+'%',LIMIT+1))
        data=cur.fetchall()
    reports=[]
    for row in reversed(data[:LIMIT]):
        r=sector_digest.Report.model_validate(_read_payload(row,sector_digest.Report))
        if r.response_hash!=sector_digest.inputs_digest(r.analysis.model_dump(mode='json')):
            raise ResourceUnavailable('农业简报摘要不一致')
        reports.append((row[0],row[4].replace(tzinfo=timezone.utc),r))

    @lru_cache(maxsize=5)
    def read(day):
        try:
            pin,_,raw=price_quality.read_board(day)
        except ResourceNotFound:return None,None
        b=price_quality.Board.model_validate(raw)
        if not ratings.calendar().session_close(day)<=b.generated_at<=now:return pin,None
        return pin,b

    return dict(limited=len(data)>LIMIT,**summarize(reports,latest_closed(now),read,now))
