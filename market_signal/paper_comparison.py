"""Research-only replays of pinned simulated receipts, with the original fill and pricing engine."""
from math import isclose
from . import paper_ledger as ledger, price_quality, ratings
from .resource_store import committed_resource, ResourceNotFound, ResourceUnavailable

VERSION='paper-comparison/1.0'
SLEEVES=20
BAND=.02


def pinned_days():
    """Validate the immutable chain and never re-fetch or use future corrections."""
    number,last=ledger.latest('day',ledger.Day)
    if not last:raise ResourceNotFound('暂无已登记模拟账页')
    cal=ratings.calendar()
    chain=[(number,last)]
    while last.prior_revision is not None:
        if last.prior_revision>=number:raise ValueError('账页版本顺序异常')
        previous=cal.previous_session(last.day).date()
        number=last.prior_revision
        _,_,raw=committed_resource(ledger.PREFIX+'day:'+str(previous),ledger.Day,number)
        last=ledger.Day.model_validate(raw)
        if last.day!=previous:raise ValueError('账页交易日不连续')
        chain.append((number,last))
    for rid,row in reversed(chain):
        receipt=ledger.close_receipt(row) if row.receipt_revision is not None else None
        audit=price_quality.Board.model_validate(price_quality.read_board(row.day,row.price_revision)[2])
        yield rid,row,receipt,audit


def compare(policy,history):
    original=filtered=None
    sleeves=[None]*SLEEVES
    small=policy.model_copy(update={'initial_usd':policy.initial_usd/SLEEVES})
    first=None
    skipped=eligible=days=0
    paths={name:[] for name in ('original','staggered','band')}
    def snapshot(name,books):
        path=paths[name]
        prior=path[-1] if path else None
        exposure=1-prior['cash']/prior['nav'] if prior else 0.
        growth=original.benchmark_usd/prior['spy']-1 if prior else 0.
        reference=(prior['matched'] if prior else policy.initial_usd)*(1+exposure*growth)
        fills=[row for b in books for row in b.fills]
        path.append(dict(nav=sum(b.nav_usd for b in books),cash=sum(b.cash_usd for b in books),
                         cost=sum(b.total_cost_usd for b in books),fills=len(fills),
                         matched=reference,spy=original.benchmark_usd,exposure=exposure,
                         traded=sum(r['notional_usd'] for r in fills),
                         commissions=sum(r['commission_usd'] for r in fills),
                         slippage=sum(r['slippage_usd'] for r in fills)))
    for pin,row,receipt,audit in history:
        def step(p,prior,signal):
            return ledger.mark(p,row.day,row.prior_revision,prior,row.receipt_revision if signal else None,
                               signal,row.price_revision,audit,row.recorded_at)
        original=step(policy,original,receipt)
        if (original.fills!=row.fills or original.positions_usd!=row.positions_usd or
                any(not isclose(getattr(original,k),getattr(row,k),abs_tol=1e-6)
                    for k in ('cash_usd','benchmark_usd','nav_usd','total_cost_usd'))):
            raise ValueError('原账页与冻结行情、模拟成交复算不符')
        valid=receipt is not None and receipt.status=='on_time' and receipt.received_at<receipt.cutoff_at
        if valid:
            eligible+=1
            if first is None:first=days
        # Evaluate the band using only the last known portfolio, before seeing this close.
        skip=False
        if valid and filtered and set(receipt.weights)==set(filtered.positions_usd) and filtered.positions_usd:
            skip=all(abs(filtered.positions_usd[s]/filtered.nav_usd-w)<BAND for s,w in receipt.weights.items())
        if skip:
            skipped+=1
            carried=filtered.model_copy(update={'active_rating':receipt.source_revision,'expires':receipt.due_close})
            filtered=step(policy,carried,None)
        else:
            cap=filtered.nav_usd if filtered else policy.initial_usd
            proposal=receipt.model_copy(update={'capital_usd':cap}) if valid else None
            filtered=step(policy,filtered,proposal)
        for i,prior in enumerate(sleeves):
            signal=None
            if valid and i==(days-first)%SLEEVES:
                cap=prior.nav_usd if prior else small.initial_usd
                signal=receipt.model_copy(update={'capital_usd':cap})
            sleeves[i]=step(small,prior,signal)
        snapshot('original',[original])
        snapshot('band',[filtered])
        snapshot('staggered',sleeves)
        days+=1
    if original is None:raise ValueError('没有可比较账页')
    def summarize(path):
        peak=policy.initial_usd
        dd=0
        for x in path:
            peak=max(peak,x['nav'])
            dd=min(dd,100*(x['nav']/peak-1))
        mature=path[first+SLEEVES:] if first is not None else []
        return dict(nav_usd=round(x['nav'],4),cash_usd=round(x['cash'],4),cost_usd=round(x['cost'],4),
                    matched_spy_usd=round(x['matched'],4),
                    excess_matched_pp=round(100*(x['nav']-x['matched'])/policy.initial_usd,5),
                    traded_usd=round(sum(d['traded'] for d in path),4),
                    commission_usd=round(sum(d['commissions'] for d in path),4),
                    slippage_usd=round(sum(d['slippage'] for d in path),4),
                    after_ramp_days=len(mature),
                    after_ramp_exposure_pct=round(100*sum(d['exposure'] for d in mature)/len(mature),4) if mature else None,
                    max_drawdown_pct=round(dd,5),fills=sum(d['fills'] for d in path),
                    excess_spy_pp=round(100*(x['nav']-original.benchmark_usd)/policy.initial_usd,5))
    return dict(version=VERSION,exposure_version='cash-matched-spy/1.0',through=str(row.day),day_revision=pin,days=days,receipts=eligible,
                min_weight_difference=BAND,skipped_rebalances=skipped,sleeves=SLEEVES,
                ramp_days=min(SLEEVES,days-first) if first is not None else 0,
                commission_bp=policy.commission_bp,slippage_bp=policy.slippage_bp,
                results={k:summarize(v) for k,v in paths.items()},validated_predictive_edge=False,probability_up=None)


def board():
    pin,_,raw=committed_resource(ledger.PREFIX+'policy',ledger.Policy)
    try:
        return {**compare(ledger.Policy.model_validate(raw),pinned_days()),'policy_revision':pin}
    except (LookupError,ValueError) as exc:
        raise ResourceUnavailable('模拟组合无法按固定版本复算，已停止比较。') from exc
