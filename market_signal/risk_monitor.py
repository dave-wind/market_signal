"""Prospective SPY volatility forecasts. Separate from ratings, trade decisions and replay."""
from datetime import date, datetime, timedelta, timezone
from math import ceil, log, sqrt
from statistics import mean, stdev
from typing import Literal

from pydantic import AwareDatetime, Field

from . import ratings, research_v4
from .evidence_contract import Contract
from .resource_store import read_resource, ResourceUnavailable, resources_at

VERSION = 'volatility-monitor/1.0'
PREFIX = VERSION + '/'
MIN_HISTORY = 60
LOOKBACK = 252
DRAWDOWN = 5.0


class Forecast(Contract):
    model_version: Literal['volatility-monitor/1.0']
    model: Literal['volatility-ridge/1.0']
    day: date
    entry: date
    due: date
    computed_at: AwareDatetime
    training_last_label: date
    training_dates: int
    price_revision: int
    history_revision: int
    model_pct: float = Field(ge=0)
    baseline_pct: float = Field(ge=0)
    vix_close: float | None = Field(default=None,gt=0)
    vix_revision: int | None = None
    prior_revisions: list[int]
    thresholds: dict[str,float | None]


def thresholds(prior):
    """Compare each series to its own nearest-rank 80th percentile, using earlier receipts only."""
    def compute(values):
        if len(values)<MIN_HISTORY:return None
        return sorted(values)[ceil(len(values)*.80)-1]
    return {key:compute([getattr(f,key) for _,_,f in prior if getattr(f,key,None) is not None])
            for key in ('baseline_pct','model_pct','vix_close')}


def history(end, cutoff):
    cal = ratings.calendar()
    start = cal.session_offset(end,1-LOOKBACK)
    keys = [PREFIX+str(d) for d in cal.sessions_in_range(start,end).date]
    saved = resources_at(keys,Forecast,cutoff)
    items = []
    for key in keys:
        if key not in saved:continue
        rid,seen,raw = saved[key]
        f = Forecast.model_validate(raw)
        if (PREFIX+str(f.day)!=key or f.entry!=cal.next_session(f.day).date()
                or f.due!=cal.session_offset(f.entry,20).date() or f.training_last_label>=f.day
                or f.computed_at<cal.session_close(f.day) or f.computed_at>seen
                or seen>cutoff or seen.astimezone(ratings.NY).date()!=f.day):
            continue
        items.append((rid,seen,f))
    return items


def tick(day, now):
    """Once per day, from already committed market inputs. No fees, no backfill."""
    cal = ratings.calendar()
    if (now.astimezone(ratings.NY).date()!=day or now < cal.session_close(day)+timedelta(minutes=15)
            or not research_v4.settings().shadow_enabled):
        return None
    def create():
        packet = research_v4.prepare(research_v4.MarketRisk(operation='market_risk',through=day))
        model = packet.facts.get('volatility_model') or {}
        if packet.gaps or model.get('status')!='research_only' or packet.through!=day:
            raise ResourceUnavailable('波动率预测等待同日完整价格')
        prior = history(cal.previous_session(day).date(), now)
        from .research_prices import risk_at
        cross = risk_at(day,datetime.now(timezone.utc),include_level=True)
        stamp = datetime.now(timezone.utc)
        if stamp.astimezone(ratings.NY).date()!=day or stamp<now:
            raise ResourceUnavailable('已退出原信号日，不补发风险预测')
        return Forecast(model_version=VERSION,model=model['version'],day=day,computed_at=stamp,
            entry=cal.next_session(day).date(),due=cal.session_offset(day,21).date(),
            training_last_label=model['training_last_label'],training_dates=model['training_dates'],
            price_revision=packet.revisions['price'],history_revision=packet.revisions['history'],
            vix_revision=cross[0] if cross else None,vix_close=cross[1].get('vix_close') if cross else None,
            model_pct=model['annualized_volatility_pct'],
            baseline_pct=packet.facts['realized_annual_vol_pct']['20'],
            prior_revisions=[x[0] for x in prior],thresholds=thresholds(prior)).model_dump(mode='json')
    return read_resource(PREFIX+str(day),create,Forecast,None)


def outcome(days,series):
    values=[series[d] for d in days]
    if len(days)!=21 or min(values)<=0:raise ValueError('需要完整的 21 个收盘')
    realized=stdev(log(b/a) for a,b in zip(values,values[1:]))*sqrt(252)*100
    peak=values[0]
    peak_day=days[0]
    maximum=0.
    first=None
    for day,value in zip(days,values):
        if value>=peak:
            peak,peak_day=value,day
        drawdown=100*(peak-value)/peak
        maximum=max(drawdown,maximum)
        if first is None and drawdown>=DRAWDOWN:
            first=dict(peak=str(peak_day),crossing=str(day))
    return dict(realized_pct=round(realized,6),drawdown_pct=round(maximum,6),first=first)


def evaluate(items, prices, path=None):
    cal=ratings.calendar()
    rows=[]
    for rid,seen,f in items:
        reader=prices.for_dates(f.entry,f.due)
        w=reader.window(ratings.MARKET,f.entry,f.due)
        row=dict(revision=rid,day=str(f.day),entry=str(f.entry),due=str(f.due),received_at=seen.isoformat(),
                 model_pct=f.model_pct,baseline_pct=f.baseline_pct,thresholds=f.thresholds,
                 vix_close=f.vix_close,vix_revision=f.vix_revision,
                 prior=len(f.prior_revisions),training_last_label=str(f.training_last_label),
                 price_revision=f.price_revision,history_revision=f.history_revision,
                 status=w['status'],outcome=w)
        for key in ('model_pct','baseline_pct','vix_close'):
            threshold=f.thresholds[key]
            row[key+'_alert']=getattr(f,key)>=threshold if threshold is not None and getattr(f,key) is not None else None
        if w['status']=='observed':
            days=list(cal.sessions_in_range(f.entry,f.due).date)
            series=reader.closes['SPY.US']
            row.update(outcome(days,series))
            if path is not None:
                # One growth ratio per verified edge. Do not splice absolute adjusted prices.
                for a,b in zip(days,days[1:]):
                    ratio=series[b]/series[a]
                    old=path.setdefault((a,b),ratio)
                    if old is None or abs(old-ratio)>1e-5:
                        path[(a,b)]=None
        rows.append(row)
    return rows


def summary(rows,key):
    mature = [r for r in rows if r['status']=='observed']
    errors = [r['realized_pct']-r[key] for r in mature] if key!='vix_close' else []
    active = [r for r in mature if r[key+'_alert'] is not None]
    events = {}
    for r in active:
        if not r['first']:continue
        event = events.setdefault(r['first']['crossing'],[])
        if r[key+'_alert']:event.append(r['day'])
    return dict(observed=len(errors),mae=round(mean(map(abs,errors)),5) if errors else None,
                undercount=sum(x>0 for x in errors) if errors else None,
                shortfall=round(mean(max(0,x) for x in errors),5) if errors else None,
                evaluated_alert_days=len(active),alerts=sum(r[key+'_alert'] for r in active),
                false_alert_days=sum(r[key+'_alert'] and not r['first'] for r in active),
                false_per_100=round(100*mean(int(r[key+'_alert'] and not r['first']) for r in active),3) if active else None,
                first_crossing_dates=len(events),missed_crossing_dates=sum(not days for days in events.values()),
                crossings=[dict(day=d,first_alert=min(days) if days else None,
                    lead_sessions=int(ratings.calendar().sessions_distance(min(days),d))-1 if days else None)
                    for d,days in sorted(events.items())])


def episodes(path, rows):
    """Re-arm only on recovery of the pre-drawdown high. Break at missing edges."""
    events=[]
    prior=None
    for (a,b),ratio in sorted(path.items()):
        if ratio is None:
            prior=None
            continue
        if a!=prior:
            peak,level,armed=a,1.,True
        level*=ratio
        prior=b
        if level>=1-1e-12:
            peak,level,armed=b,1.,True
        elif armed and level<=1-DRAWDOWN/100+1e-12:
            armed=False
            event=dict(peak=str(peak),crossing=str(b))
            for key in ('model_pct','baseline_pct','vix_close'):
                candidates=[r for r in rows if r['status']=='observed'
                            and r['entry']<str(b)<=r['due'] and r[key+'_alert'] is not None]
                first=min((r['day'] for r in candidates if r[key+'_alert']), default=None)
                state=('unavailable' if not candidates else 'missed' if not first else
                       'before_peak' if first<str(peak) else 'before_crossing')
                event[key]=dict(status=state,first=first,lead_sessions=int(
                    ratings.calendar().sessions_distance(first,b))-1 if first else None)
            events.append(event)
    return events


def board(prices, fixed=False):
    report=prices.report
    cutoff=report.generated_at if fixed else datetime.now(timezone.utc)
    path={}
    rows=evaluate(history(report.data_through,cutoff),prices,path)
    return dict(version=VERSION,through=str(report.data_through),minimum=MIN_HISTORY,lookback=LOOKBACK,
                drawdown_threshold_pct=DRAWDOWN,rows=rows,model=summary(rows,'model_pct'),
                baseline=summary(rows,'baseline_pct'),vix=summary(rows,'vix_close'),episodes=episodes(path,rows),
                validated_predictive_edge=False,probability_up=None)
