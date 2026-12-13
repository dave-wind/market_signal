"""Prospective local paper accounting from previously delivered official close signals."""
from datetime import date, datetime, timedelta, timezone
from math import isclose, isfinite

from pydantic import AwareDatetime, BaseModel

from . import price_quality, ratings, research_stability
from .market_context import NY
from .rating_review import first_entry
from .resource_store import committed_resource, read_resource, update_on_change, ResourceNotFound, ResourceUnavailable

PREFIX='paper-portfolio/1.0:'
ACCEPTANCE_ENTRY=date(2026,12,11)
ACCEPTANCE_RATING=13801
ACCEPTANCE_RECEIPT=13807


class Policy(BaseModel):
    protocol:str='paper-portfolio/1.0'
    activated_at:AwareDatetime
    initial_usd:float=100000
    max_target_weight:float=.20
    minimum_grade:int=4
    commission_bp:float=1
    slippage_bp:float=5
    cutoff_minutes:int=15
    benchmark:str='SPY.US'
    sector_proxies:list[str]
    rules:str='正式收盘信号，符合档位的普通股和登记 ETF 等权做多。新批次在参考收盘替换上批组合，到期无接续时回到现金。按已核验的前复权日收益计值，成交按当日原始收盘估算，允许零碎数量。现金利息与税计零。'


class Receipt(BaseModel):
    session:date
    received_at:AwareDatetime
    recorded_at:AwareDatetime | None=None
    cutoff_at:AwareDatetime
    ready_at:AwareDatetime
    status:str
    source_revision:int
    source_sha256:str
    source_model:str
    entry_close:date
    due_close:date
    signal_ids:list[str]
    weights:dict[str,float]
    capital_usd:float
    capital_revision:int | None


class Day(BaseModel):
    day:date
    recorded_at:AwareDatetime
    prior_revision:int | None
    price_revision:int
    receipt_revision:int | None
    action:str
    active_rating:int | None
    expires:date | None
    cash_usd:float
    positions_usd:dict[str,float]
    nav_usd:float
    benchmark_usd:float
    peak_usd:float
    max_drawdown_pct:float
    turnover_pct:float
    total_cost_usd:float
    fills:list[dict]


class Gap(BaseModel):
    day:date
    reason:str
    seen_at:AwareDatetime
    symbols:list[str]


class RestartProof(BaseModel):
    receipt_revision:int
    checked_at:AwareDatetime


def activate():
    return read_resource(PREFIX+'policy',lambda:Policy(activated_at=datetime.now(timezone.utc),
        sector_proxies=sorted(ratings.sector_targets())).model_dump(mode='json'),Policy,None)


def latest(kind,model):
    from .research_jobs import database
    prefix=PREFIX+kind+':'
    with database() as conn,conn.cursor() as cur:
        cur.execute('SELECT resource_key,id,first_seen_at_utc FROM msr_v1_resource WHERE resource_key BETWEEN %s AND %s ORDER BY resource_key DESC,id DESC LIMIT 1',
                    (prefix+'0000-00-00',prefix+'9999-12-31'));row=cur.fetchone()
    if row:
        rev,_,raw=committed_resource(row[0],model,row[1])
        return rev,confirmed(raw,row[2]) if model is Receipt else model.model_validate(raw)
    return None,None


def confirmed(raw,seen):
    receipt=Receipt.model_validate(raw);stamp=seen.astimezone(timezone.utc) if seen.tzinfo else seen.replace(tzinfo=timezone.utc)
    eligible=receipt.received_at<=stamp<receipt.cutoff_at
    return receipt.model_copy(update={'recorded_at':stamp,'status':receipt.status if eligible else 'missed'})


def plan_receipt(policy,batch,received,capital,pin,product_types):
    if min(batch.published_at,batch.ready_at)<policy.activated_at or received<batch.ready_at:
        raise ValueError('信号在模拟协议启用前产生或尚未真实就绪')
    signals=batch.signals
    if (len({s.symbol for s in signals})!=len(signals) or
            any(s.signal_id!=f"{batch.source_revision}:{ratings.MARKET if s.scope=='market' else s.symbol}" for s in signals) or
            batch.entry_close!=first_entry(batch.published_at,batch.ready_at) or
            batch.evaluation_close!=ratings.calendar().session_offset(batch.entry_close,20).date()):
        raise ValueError('模拟信号编号、基准窗口或标的不对应')
    cutoff=ratings.calendar().session_close(batch.entry_close).to_pydatetime()-timedelta(minutes=policy.cutoff_minutes)
    eligible=[s.symbol for s in signals if s.grade is not None and s.grade>=policy.minimum_grade and
              ((s.scope=='sector' and s.symbol in policy.sector_proxies) or
               (s.scope=='stock' and product_types.get(s.symbol)=='stock'))]
    weight=min(1/len(eligible),policy.max_target_weight) if eligible else 0
    return Receipt(session=batch.session,received_at=received,cutoff_at=cutoff,ready_at=batch.ready_at,
        status='on_time' if received<cutoff else 'missed',source_revision=batch.source_revision,source_sha256=batch.source_sha256,
        source_model=batch.model_version,entry_close=batch.entry_close,due_close=batch.evaluation_close,
        signal_ids=[s.signal_id for s in signals],weights={s:weight for s in eligible},capital_usd=capital,capital_revision=pin)


def receive(session,policy,now,prior_rev,prior):
    if session<policy.activated_at.astimezone(NY).date():return None,None
    key=PREFIX+'receipt:'+str(session)
    try:rev,_,raw=committed_resource(key,Receipt)
    except ResourceNotFound:
        try:batch=research_stability.paper_signals(session,now)
        except LookupError:return None,None
        if batch.published_at<policy.activated_at:return None,None
        def build():
            book=ratings.saved_rating(revision=batch.source_revision)
            return plan_receipt(policy,batch,datetime.now(timezone.utc),prior.nav_usd if prior else policy.initial_usd,
                                prior_rev,book.evidence.get('product_types',{})).model_dump(mode='json')
        read_resource(key,build,Receipt,None)
        rev,_,raw=committed_resource(key,Receipt)
    from .research_jobs import database
    with database() as conn,conn.cursor() as cur:
        cur.execute('SELECT first_seen_at_utc FROM msr_v1_resource WHERE id=%s',(rev,))
        return rev,confirmed(raw,cur.fetchone()[0])


def mark(policy,day,prior_rev,prior,receipt_rev,receipt,audit_rev,audit,now):
    cal=ratings.calendar();previous=cal.previous_session(day).date()
    if now<cal.session_close(day) or now<policy.activated_at or audit.through!=day or audit.generated_at>now or (prior and prior.day!=previous):
        raise ValueError('模拟计值时点或上一交易日不对应')
    def pair(s,d):
        check=audit.checks.get(s)
        if not check or d in check.blocked_days or d not in check.pairs:
            raise ResourceUnavailable(s+' 缺少已核验收盘 '+str(d))
        return check.pairs[d]
    def growth(s):
        current=pair(s,day)[1]
        if day in audit.checks[s].blocked_edges:raise ResourceUnavailable(s+' 跨日收益已隔离 '+str(day))
        return current/pair(s,previous)[1]
    if receipt and (receipt.entry_close!=day or receipt.ready_at>receipt.received_at):
        raise ValueError('模拟接收记录与入场窗口不对应')
    positions={s:v*growth(s) for s,v in prior.positions_usd.items()} if prior else {}
    cash=prior.cash_usd if prior else policy.initial_usd
    bench=prior.benchmark_usd*growth(policy.benchmark) if prior else policy.initial_usd
    pair(policy.benchmark,day)
    before=cash+sum(positions.values());active=prior.active_rating if prior else None;expiry=prior.expires if prior else None
    targets=None;action='hold' if positions else 'cash'
    if receipt and receipt.status=='on_time' and receipt.received_at<receipt.cutoff_at:
        targets={s:w*min(receipt.capital_usd,before) for s,w in receipt.weights.items()}
        active=receipt.source_revision;expiry=receipt.due_close;action='rebalance'
    elif expiry and day>=expiry:
        targets={};active=None;expiry=None;action='expiry'
    elif receipt:action='missed'
    fills=[];cost=0.;gross=0.
    if targets is not None:
        delta={s:targets.get(s,0)-positions.get(s,0) for s in sorted(set(targets)|set(positions))}
        slip=policy.slippage_bp/10000;fee=policy.commission_bp/10000
        for side in (-1,1):
            changes={s:abs(v) for s,v in delta.items() if v*side>1e-8}
            total=sum(changes.values())
            scale=min(1.,max(0.,cash)/(total*(1+slip)*(1+fee))) if side==1 and total else 1.
            for s,value in changes.items():
                raw,_=pair(s,day);amount=value*scale
                if amount<1e-8:continue
                fill_price=raw*(1+side*slip);commission=amount*(1+side*slip)*fee
                amount_cost=amount*slip+commission
                cash-=side*amount+amount_cost;cost+=amount_cost;gross+=amount
                positions[s]=positions.get(s,0)+side*amount
                fills.append(dict(symbol=s,side='buy' if side==1 else 'sell',notional_usd=amount,reference_close=raw,
                    simulated_price=fill_price,quantity=amount/raw,commission_usd=commission,slippage_usd=amount*slip))
    positions={s:v for s,v in positions.items() if abs(v)>1e-7}
    nav=cash+sum(positions.values())
    if not isfinite(nav) or cash<-.000001 or any(v<0 for v in positions.values()) or not isclose(nav,before-cost,abs_tol=1e-6):
        raise ValueError('模拟组合现金或成本对账失败')
    peak=max(prior.peak_usd if prior else policy.initial_usd,nav)
    return Day(day=day,recorded_at=now,prior_revision=prior_rev,price_revision=audit_rev,receipt_revision=receipt_rev,
        action=action,active_rating=active,expires=expiry,cash_usd=max(0.,cash),positions_usd=positions,nav_usd=nav,
        benchmark_usd=bench,peak_usd=peak,max_drawdown_pct=min(prior.max_drawdown_pct if prior else 0.,100*(nav/peak-1)),
        turnover_pct=100*gross/before,total_cost_usd=(prior.total_cost_usd if prior else 0.)+cost,fills=fills)


def tick(now,through):
    try:policy=Policy.model_validate(committed_resource(PREFIX+'policy',Policy)[2])
    except ResourceNotFound:return
    rev,prior=latest('day',Day);cal=ratings.calendar()
    day=cal.next_session(prior.day).date() if prior else first_entry(policy.activated_at,policy.activated_at)
    if day<=through:
        rid,receipt=receive(cal.previous_session(day).date(),policy,now,rev,prior)
        required={policy.benchmark}|set(prior.positions_usd if prior else {})|set(receipt.weights if receipt and receipt.status=='on_time' else {})
        try:
            audit_rev,_,data=price_quality.read_board(day)
            audit=price_quality.Board.model_validate(data)
            read_resource(PREFIX+'day:'+str(day),lambda:mark(policy,day,rev,prior,rid,receipt,audit_rev,
                audit,datetime.now(timezone.utc)).model_dump(mode='json'),Day,None)
            rev,prior=latest('day',Day)
        except ResourceUnavailable as exc:
            reason=str(exc)
            update_on_change(PREFIX+'gap',lambda _:Gap(day=day,reason=reason,seen_at=now,symbols=sorted(required)).model_dump(mode='json'),Gap,None,
                lambda r:r is not None and r['day']==str(day) and r['reason']==reason,source_as_of=lambda r:datetime.fromisoformat(r['seen_at']))
    receive(through,policy,now,rev,prior)


def pending_gap():
    try:_,_,raw=committed_resource(PREFIX+'gap',Gap)
    except ResourceNotFound:return None
    gap=Gap.model_validate(raw);_,last=latest('day',Day)
    return gap if not last or last.day<gap.day else None


def status(day=None):
    try:_,_,policy=committed_resource(PREFIX+'policy',Policy)
    except ResourceNotFound:return {'policy':None,'latest':None,'receipt':None,'gap':None}
    if day is not None:
        rev,_,raw=committed_resource(PREFIX+'day:'+str(day),Day);return {'revision':rev,**raw}
    rev,mark_row=latest('day',Day);rid,receipt=latest('receipt',Receipt)
    gap=pending_gap()
    return {'policy':policy,'latest':mark_row,'day_revision':rev,'receipt':receipt,'receipt_revision':rid,
            'gap':gap}


def acceptance_days():
    """The registered entry and the first later trade that rebalances held positions."""
    from .research_jobs import database
    start=PREFIX+'day:'+str(ACCEPTANCE_ENTRY)
    with database() as conn,conn.cursor() as cur:
        cur.execute("SELECT resource_key,COUNT(*),MIN(id) FROM msr_v1_resource WHERE resource_key=%s GROUP BY resource_key", (start,))
        first=cur.fetchone()
        cur.execute("SELECT r.resource_key,MIN(r.id) FROM msr_v1_resource r "
                    "JOIN msr_v1_resource p ON p.id=CAST(JSON_UNQUOTE(JSON_EXTRACT(r.payload_json,'$.prior_revision')) AS UNSIGNED) "
                    "WHERE r.resource_key>%s AND r.resource_key<=%s "
                    "AND JSON_UNQUOTE(JSON_EXTRACT(r.payload_json,'$.action'))='rebalance' "
                    "AND JSON_LENGTH(JSON_EXTRACT(r.payload_json,'$.fills'))>0 "
                    "AND JSON_EXTRACT(r.payload_json,'$.active_rating')<>%s "
                    "AND JSON_LENGTH(JSON_EXTRACT(p.payload_json,'$.positions_usd'))>0 "
                    "GROUP BY r.resource_key ORDER BY r.resource_key LIMIT 1",
                    (start,PREFIX+'day:9999-12-31',ACCEPTANCE_RATING))
        later=cur.fetchone()
        if later:
            cur.execute('SELECT COUNT(*) FROM msr_v1_resource WHERE resource_key=%s',(later[0],))
            later=(later[0],cur.fetchone()[0],later[1])
    return first,later


def close_receipt(row):
    """Read the one originally committed receipt for this entry date."""
    from .research_jobs import database
    prev=ratings.calendar().previous_session(row.day).date()
    key=PREFIX+'receipt:'+str(prev)
    with database() as conn,conn.cursor() as cur:
        cur.execute('SELECT id,first_seen_at_utc FROM msr_v1_resource WHERE resource_key=%s',(key,))
        pins=cur.fetchall()
    if len(pins)!=1 or pins[0][0]!=row.receipt_revision:
        raise ValueError('接收记录缺失、不唯一或与账页不一致')
    rid,seen=pins[0]
    return confirmed(committed_resource(key,Receipt,rid)[2],seen)


def _legacy_entry_totals(replay: Day, prior: Day) -> Day:
    """Replay the original entry's left-to-right addition, independent of Python's sum."""
    holdings = 0.0
    for amount in replay.positions_usd.values():
        holdings += amount
    nav = replay.cash_usd + holdings
    peak = max(prior.peak_usd, nav)
    return replay.model_copy(update={
        'nav_usd': nav,
        'peak_usd': peak,
        'max_drawdown_pct': min(prior.max_drawdown_pct, 100 * (nav / peak - 1)),
    })


def audited_day(link, policy, *, first):
    if not link:return {'status':'pending'}
    key,count,revision=link
    try:
        if count!=1:raise ValueError('同一交易日有重复账页')
        row=Day.model_validate(committed_resource(key,Day,revision)[2])
        if key!=PREFIX+'day:'+str(row.day):raise ValueError('账页日期不对应')
        receipt=close_receipt(row)
        if first and (row.active_rating!=ACCEPTANCE_RATING or row.receipt_revision!=ACCEPTANCE_RECEIPT or
                      len(row.fills)!=8 or any(f['side']!='buy' for f in row.fills)):
            raise ValueError('首次建仓与已登记的八个目标不一致')
        if row.action!='rebalance' or row.active_rating!=receipt.source_revision or receipt.status!='on_time' or not row.fills:
            raise ValueError('成交与按时接收的评级不一致')
        batch=research_stability.paper_signals(receipt.session,row.recorded_at)
        book=ratings.saved_rating(revision=batch.source_revision)
        expected=plan_receipt(policy,batch,receipt.received_at,receipt.capital_usd,receipt.capital_revision,
                              book.evidence.get('product_types',{}))
        if receipt.model_copy(update={'recorded_at':None})!=expected:
            raise ValueError('接收记录与正式评级、目标权重或入场窗口不符')
        prev=ratings.calendar().previous_session(row.day).date()
        if not row.prior_revision:raise ValueError('缺少前日账页引用')
        prior=Day.model_validate(committed_resource(PREFIX+'day:'+str(prev),Day,row.prior_revision)[2])
        if bool(prior.positions_usd)==first:
            raise ValueError('建仓或调仓的前日持仓不对应')
        audit=price_quality.Board.model_validate(price_quality.read_board(row.day,row.price_revision)[2])
        recheck=mark(policy,row.day,row.prior_revision,prior,row.receipt_revision,receipt,row.price_revision,audit,row.recorded_at)
        if first and row!=recheck:
            # The archived opening trade predates compensated float summation.
            # Require exact equality of the entire replay under either algorithm.
            recheck=_legacy_entry_totals(recheck,prior)
        if row!=recheck or abs(row.nav_usd-row.cash_usd-sum(row.positions_usd.values()))>1e-6:
            raise ValueError('原始成交、费用或净值无法复算')
        result=dict(day=row.day,revision=revision,rating=row.active_rating,price_revision=row.price_revision,
                    fills=len(row.fills),nav_usd=row.nav_usd)
        try:proof=RestartProof.model_validate(committed_resource(PREFIX+'restart:'+str(revision),RestartProof)[2])
        except ResourceNotFound:return {**result,'status':'awaiting_restart'}
        if proof.checked_at<row.recorded_at or proof.receipt_revision!=row.receipt_revision:
            raise ValueError('重启对账回执与入场记录不吻合')
        return {**result,'status':'passed','restart_checked_at':proof.checked_at}
    except (LookupError,ValueError,ResourceUnavailable) as exc:
        return {'status':'problem','revision':revision,'detail':str(exc)}


def acceptance_audit():
    try:policy=Policy.model_validate(committed_resource(PREFIX+'policy',Policy)[2])
    except ResourceNotFound:return {'entry':{'status':'pending'},'rebalance':{'status':'pending'}}
    first,later=acceptance_days()
    return {'entry':audited_day(first,policy,first=True),'rebalance':audited_day(later,policy,first=False)}


def acceptance_restart_pins():
    """Snapshot only the ledger rows and receipts required by this acceptance."""
    from .research_jobs import database
    keys=[]
    for link in acceptance_days():
        if not link:continue
        prev=ratings.calendar().previous_session(link[0][-10:]).date()
        keys.extend((link[0],PREFIX+'receipt:'+str(prev)))
    if not keys:return ()
    with database() as conn,conn.cursor() as cur:
        cur.execute('SELECT resource_key,id,payload_sha256,first_seen_at_utc FROM msr_v1_resource WHERE resource_key IN ('+
                    ','.join(['%s']*len(keys))+') ORDER BY id',keys)
        return cur.fetchall()


def confirm_acceptance_restart(before):
    after=acceptance_restart_pins()
    keys={row[0] for row in before}
    if tuple(row for row in after if row[0] in keys)!=before:
        raise RuntimeError('重启后原模拟账页或接收记录改变')
    checked=datetime.now(timezone.utc)
    audited=acceptance_audit()
    for row in audited.values():
        if row['status']!='awaiting_restart':continue
        link=PREFIX+'day:'+str(row['day'])
        prior=ratings.calendar().previous_session(row['day']).date()
        receipt=PREFIX+'receipt:'+str(prior)
        if {link,receipt}<=keys:
            rid=next(r[1] for r in before if r[0]==receipt)
            record=RestartProof(receipt_revision=rid,checked_at=checked)
            read_resource(PREFIX+'restart:'+str(row['revision']),lambda:record.model_dump(mode='json'),RestartProof,None)
