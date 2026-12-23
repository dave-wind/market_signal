"""Freeze a validation protocol, collect actual closes and evaluate original predictions."""
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor,as_completed
from datetime import date,datetime,timedelta,timezone
from math import sqrt
from random import Random
from statistics import mean
from typing import Literal

from pydantic import BaseModel, computed_field

from . import ratings,rating_review
from .market_context import NY,ROOT
from .resource_store import ResourceUnavailable,ResourceNotFound,committed_resource,read_resource,save_report as save_latest
from .study import context_provider
from .validation_models import (VERSION,ValidationRequest,ValidationSettings,StudyPlan,ClosingSeries,
    ClosingCapture,Checkpoint,CohortSummary,ValidationBoard)

LATEST='research-validation:latest'
PRICE_RETRY=timedelta(minutes=15)
MAX_DAILY_CAPTURES=4


def register_plan():
    settings=ValidationSettings.model_validate_json((ROOT/'config/validation.json').read_bytes())
    raw=read_resource('validation-plan:'+settings.protocol_version+':'+ratings.VERSION,
        lambda:StudyPlan(model_version=ratings.VERSION,activated_at=datetime.now(timezone.utc),settings=settings).model_dump(mode='json'),
        StudyPlan,None)
    plan=StudyPlan.model_validate(raw)
    if plan.settings!=settings:
        raise ResourceUnavailable('验证协议参数已变化，请升级协议版本后注册新方案，不能改写旧方案')
    return plan


def latest_closed(now=None):
    now=now or datetime.now(timezone.utc)
    cal=ratings.calendar()
    day=cal.date_to_session(now.astimezone(NY).date(),direction='previous')
    if now<cal.session_close(day)+timedelta(minutes=15):day=cal.previous_session(day)
    return day.date()


def resource_key(spec,plan):
    return VERSION+'/'+plan.settings.protocol_version+'/'+plan.model_version+'/'+str(spec.through)


def saved_plan(spec):
    return StudyPlan.model_validate(committed_resource('validation-plan:'+spec.protocol_version+':'+spec.model_version,StudyPlan)[2])


def refresh_due(report,now=None):
    missing=not report.prices_complete or any(g.startswith('反证核验资料暂缺') for g in report.gaps)
    return missing and (now or datetime.now(timezone.utc))>=report.generated_at+PRICE_RETRY


def falsifier_changed(report):
    from .falsifiers import VERSION as rules
    return bool(report.falsifier_audit and report.falsifier_audit['protocol']['version']!=rules)


def quality_changed(report):
    if report.price_quality_revision is None or report.plan.model_version != ratings.VERSION:
        return False
    from .price_quality import read_board
    return read_board(report.data_through)[0] != report.price_quality_revision


def capture_prices(records,through,plan,notify,*,quality=None):
    entries=[rating_review.first_entry(row.edition.published_at,row.first_seen_at) for row in records]
    start=min([through,*entries])
    codes=sorted({'SPY.US'}|{card.id for row in records for card in row.edition.cards
                            if card.grade is not None and card.id!=ratings.MARKET})
    if len(codes)>plan.settings.max_symbols:
        raise ResourceUnavailable('已研究标的超过本轮验证取数预算，请显式调整并升级验证协议')
    from .falsifiers import compile_rule
    comparisons={s for row in records for card in row.edition.cards if (rule:=compile_rule(card)) for s in rule['benchmarks']}
    codes+=sorted(comparisons-set(codes))[:plan.settings.max_symbols-len(codes)]
    provider=context_provider()
    revisions={}
    prices={}
    gaps=[]
    expected=set(ratings.calendar().sessions_in_range(start,through).date)
    def one(code):
        key='validation-closes:v1:'+code+':'+str(start)+':'+str(through)
        def load():
            closes=provider.daily_closes(code,start,through,'forward')
            return ClosingSeries(symbol=code,start=start,end=through,closes=closes,
                fetched_at=datetime.now(timezone.utc)).model_dump(mode='json')
        def valid_until(raw):
            series=ClosingSeries.model_validate(raw)
            if quality is not None and code in quality.checks:
                from .price_quality import disputed_edges
                check=quality.checks[code]
                if disputed_edges(series.closes,quality,check)-set(check.blocked_edges):
                    return series.fetched_at
            return None if expected<=series.closes.keys() else series.fetched_at+PRICE_RETRY
        # Each corrected capture appends a revision; old reports keep their exact price references.
        raw=read_resource(key,load,ClosingSeries,None,valid_until=valid_until)
        return ClosingSeries.model_validate(raw),committed_resource(key,ClosingSeries)[0]
    with ThreadPoolExecutor(max_workers=2,thread_name_prefix='validation-prices') as pool:
        pending={pool.submit(one,code):code for code in codes}
        for index,future in enumerate(as_completed(pending)):
            code=pending[future]
            try:
                series,revision=future.result()
                prices[code]=series.closes;revisions[code]=revision
                absent=expected-set(series.closes)
                if absent:gaps.append(code+' 缺少 '+str(len(absent))+' 个应有交易日收盘，相关结果不补造')
            except RuntimeError:
                gaps.append(code+' 收盘序列暂不可用')
            notify('prices',10+int(55*(index+1)/len(codes)),f'验证行情 {index+1}/{len(codes)} · {code}')
    return ClosingCapture(fetched_at=datetime.now(timezone.utc),start=start,end=through,closes=prices,gaps=gaps),revisions


def macro_conditions(book):
    macro=book.evidence.get('macro_assessment') or {}
    rows={row['code']:row for row in macro.get('indicators',[]) if not row.get('stale')}
    result={}
    for name,code in [('core_pce_yoy','30771724'),('core_pce_mom','30771661'),('core_cpi_yoy','30771867'),
                      ('nonfarm','30771890'),('unemployment','30771865')]:
        row=rows.get(code) or {}
        surprise=row.get('surprise')
        result[name+'_surprise']='unavailable' if surprise is None else 'above_forecast' if surprise>0 else 'below_forecast' if surprise<0 else 'at_forecast'
        trend=row.get('change_from_prior_3_mean')
        result[name+'_trend']='unavailable' if trend is None else 'above_prior_3_mean' if trend>0 else 'below_prior_3_mean' if trend<0 else 'flat'
    for name,codes in [('demand',('30771942','30771978')),('orders',('30771928','30771968')),
                       ('employment',('30771916','30772006')),('input_prices',('30771940','30771981'))]:
        pair=[rows.get(code) for code in codes]
        if not all(pair) or pair[0]['period']!=pair[1]['period']:
            result[name]='unavailable_or_mixed_periods';continue
        values=[row['value'] for row in pair]
        result[name]='both_above_50' if min(values)>50 else 'both_below_50' if max(values)<50 else 'mixed_or_neutral'
    financial=macro.get('financial_conditions') or {}
    if financial.get('status') not in ('available','partial'):financial={}
    metrics={row['symbol']:row for row in financial.get('metrics',[])}
    rates=[metrics.get(key) for key in ('BD.US2Y','BD.US10Y')]
    if all(row and row.get('change') is not None for row in rates):
        changes=[row['change'] for row in rates]
        result['rates']='both_rising' if min(changes)>0 else 'both_falling' if max(changes)<0 else 'mixed_or_flat'
    else:result['rates']='unavailable'
    result['cross_asset_alignment']=financial.get('cross_asset_alignment','unavailable')
    result['macro_alignment']='frozen_per_card'
    return result


def sign(value):return 1 if value>0 else -1 if value<0 else 0


def original_registrations(records,plan):
    """Read existing registrations; a model switch cannot register old forecasts anew."""
    result={}
    for version in sorted({row.edition.model_version for row in records}-{plan.model_version}):
        key='validation-plan:'+plan.settings.protocol_version+':'+version
        try:revision,_,raw=committed_resource(key,StudyPlan)
        except ResourceNotFound:continue
        registered=StudyPlan.model_validate(raw)
        if registered.model_version!=version or registered.settings!=plan.settings:
            raise ResourceUnavailable('原模型验证登记与当前协议参数不一致，未混入同一验证')
        result[version]=(revision,registered)
    return result


def build_checkpoints(records,capture,plan,registrations=None):
    reviews={row.revision_id:row for row in rating_review.evaluate_editions(capture,records)}
    result=[]
    cal=ratings.calendar()
    for saved in records:
        book=saved.edition
        review=reviews[saved.revision_id]
        original={card.id:card for card in book.cards}
        registration,registered=(None,plan) if book.model_version==plan.model_version else (registrations or {}).get(book.model_version,(None,None))
        prospective=bool(registered and book.published_at>=registered.activated_at and saved.first_seen_at>=registered.activated_at)
        conditions=macro_conditions(book)
        for card in review.cards:
            direction=1 if card.grade>=4 else -1 if card.grade<=2 else 0
            base=ratings.trailing_target_return(book.evidence,card.id)
            baseline=sign(base) if base is not None else None
            by_horizon={point.elapsed_sessions:point for point in card.path}
            for horizon in (1,5,20):
                due=cal.session_offset(card.entry_date,horizon).date()
                observed=by_horizon.get(horizon)
                state='awaiting_entry' if card.entry_date>capture.end else 'awaiting_outcome' if due>capture.end else 'missing_data'
                correct=baseline_correct=None
                if observed:
                    actual=sign(observed.result_pct)
                    state='diagnostic' if horizon!=20 else 'neutral' if not direction else 'flat' if not actual else 'supported' if direction==actual else 'contradicted'
                    if horizon==20 and actual:
                        correct=(direction==actual) if direction else None
                        baseline_correct=(baseline==actual) if baseline not in (None,0) else None
                result.append(Checkpoint(source_revision=saved.revision_id,source_sha256=saved.sha256,
                    model_version=book.model_version,symbol=card.id,scope=card.scope,grade=card.grade,
                    published_at=book.published_at,available_at=max(book.published_at,saved.first_seen_at),
                    entry_date=card.entry_date,horizon=horizon,due_date=due,status=state,prospective=prospective,
                    registration_revision=registration,
                    result_pct=observed.result_pct if observed else None,
                    absolute_return_pct=observed.absolute_return_pct if observed else None,
                    benchmark_return_pct=observed.benchmark_return_pct if observed else None,
                    ai_direction=direction,price_baseline_direction=baseline,ai_correct=correct,baseline_correct=baseline_correct,
                    macro_conditions={**conditions,'macro_alignment':original[card.id].macro_alignment}))
    return result


def ranks(values):
    result=[0.0]*len(values)
    for value in set(values):
        places=[index+1 for index in sorted(range(len(values)),key=lambda index:values[index]) if values[index]==value]
        for index,item in enumerate(values):
            if item==value:result[index]=mean(places)
    return result


def rank_ic(rows):
    dates=defaultdict(list)
    for row in rows:dates[row.entry_date].append(row)
    values=[]
    for group in dates.values():
        # Same-day repeated editions must not multiply a security in the cross section.
        group=list({row.symbol:row for row in sorted(group,key=lambda row:row.available_at)}.values())
        if len(group)<5:continue
        a=ranks([row.grade for row in group]);b=ranks([row.result_pct for row in group])
        ma,mb=mean(a),mean(b)
        denominator=sqrt(sum((value-ma)**2 for value in a)*sum((value-mb)**2 for value in b))
        if denominator:values.append(sum((x-ma)*(y-mb) for x,y in zip(a,b))/denominator)
    return mean(values) if values else None


def block_interval(rows,settings):
    grouped=defaultdict(list)
    for row in rows:grouped[row.entry_date].append(int(row.ai_correct)-int(row.baseline_correct))
    return date_block_interval(grouped,minimum_dates=settings.minimum_dates,block=settings.block_sessions,samples=settings.bootstrap_samples)


def date_block_interval(grouped,*,minimum_dates=60,block=20,samples=1000,date_weighted=False):
    dates=sorted(grouped)
    if block < 1 or samples < 1:
        raise ValueError('重采样块长与次数必须为正')
    if len(dates)<minimum_dates or len(dates)<=block:return None
    blocks=[grouped[day] for day in dates]
    rng=Random(271828)
    draws=[]
    for _ in range(samples):
        chosen=[]
        while len(chosen)<len(blocks):
            start=rng.randrange(len(blocks))
            chosen.extend(blocks[(start+offset)%len(blocks)] for offset in range(block))
        selected=chosen[:len(blocks)]
        draws.append(mean(mean(group) for group in selected) if date_weighted else mean(value for group in selected for value in group))
    draws.sort()
    return (round(draws[int(.025*len(draws))],4),round(draws[min(len(draws)-1,int(.975*len(draws)))],4))


def summarize(checkpoints,plan):
    cohorts=defaultdict(list)
    for row in checkpoints:cohorts[(row.model_version,'prospective' if row.prospective else 'historical',row.scope,row.horizon)].append(row)
    summaries=[]
    for (version,cohort,scope,horizon),group in sorted(cohorts.items()):
        group=daily_unique(group)
        observed=[row for row in group if row.result_pct is not None]
        paired=[row for row in observed if row.ai_correct is not None and row.baseline_correct is not None]
        a=mean(row.ai_correct for row in paired) if paired else None
        b=mean(row.baseline_correct for row in paired) if paired else None
        interval=block_interval(paired,plan.settings) if horizon==20 and cohort=='prospective' else None
        status=('diagnostic_only' if horizon!=20 else 'insufficient_samples' if interval is None else
                'candidate_for_independent_test' if interval[0]>0 else 'no_clear_improvement')
        summaries.append(CohortSummary(model_version=version,cohort=cohort,scope=scope,horizon=horizon,
            targets=len(group),
            observed=len(observed),entry_dates=len({row.entry_date for row in observed}),directional_pairs=len(paired),
            ai_directional_accuracy=round(a,4) if a is not None else None,
            price_baseline_accuracy=round(b,4) if b is not None else None,
            accuracy_difference=round(a-b,4) if a is not None else None,difference_ci95=interval,
            mean_result_pct=round(mean(row.result_pct for row in observed),4) if observed else None,
            mean_rank_ic=rank_ic(observed),evidence_status=status))
    return summaries


def condition_groups(checkpoints):
    groups=defaultdict(list)
    for row in daily_unique(checkpoints):
        if row.result_pct is None:continue
        for name,value in row.macro_conditions.items():
            key=(row.model_version,'prospective' if row.prospective else 'historical',row.scope,row.horizon,name,value)
            groups[key].append(row)
    return [dict(model_version=key[0],cohort=key[1],scope=key[2],horizon=key[3],condition=key[4],state=key[5],
        observations=len(rows),entry_dates=len({row.entry_date for row in rows}),
        mean_result_pct=round(mean(row.result_pct for row in rows),4),interpretation='descriptive_association_not_causation')
        for key,rows in sorted(groups.items())]


def daily_unique(rows):
    # Multiple queries or publication slots cannot multiply one security/date result.
    return list({(row.model_version,row.prospective,row.scope,row.symbol,row.entry_date,row.horizon):row
                 for row in sorted(rows,key=lambda row:(row.available_at,row.source_revision))}.values())


def market_readout(report):
    """Describe the formal close subset without adding early results to the scorecard."""
    closes = set(report.paper_closes.values())
    rows = daily_unique(r for r in report.checkpoints if r.source_revision in closes
                        and r.model_version == report.plan.model_version and r.prospective
                        and r.scope == 'market' and r.symbol == ratings.MARKET)
    main = [r for r in rows if r.horizon == 20]
    if not main:
        return ['当前模型还没有可跟踪的正式收盘大盘评级。']
    calls = [r for r in main if r.ai_direction]
    lines = [f'截至 {report.data_through}，共 {len(main)} 次正式收盘判断。'
             f'{len(calls)} 次明确看涨或看跌，{len(main)-len(calls)} 次中性。']
    if not calls:
        return lines + ['中性表示没有明确方向，这些记录不计算对错。']
    def observed(horizon):
        return [r for r in rows if r.horizon == horizon and r.ai_direction
                and r.due_date <= report.data_through and r.result_pct not in (None, 0)]
    def correct(group):
        return sum(r.ai_direction * r.result_pct > 0 for r in group)
    scored = observed(20)
    if scored:
        lines.append(f'20 个交易日后，能核对的 {len(scored)} 次里有 {correct(scored)} 次看对了 SPY 的涨跌。')
        paired = [r for r in scored if r.price_baseline_direction]
        if paired:
            trend = sum(r.price_baseline_direction * r.result_pct > 0 for r in paired)
            lines.append(f'同样这 {len(paired)} 次可比较的判断里，模型看对 {correct(paired)} 次，'
                         f'照着之前 20 日的涨跌方向猜，看对 {trend} 次。')
    elif all(r.due_date > report.data_through for r in calls):
        lines.append(f'还没有一笔走完 20 个交易日。最早要等到 {min(r.due_date for r in calls)} 收盘，才能核对第一次明确的方向判断。')
    else:
        lines.append('已到期的记录缺少可核对的价格，或 SPY 涨跌为零，暂时不能评判对错。')
    early = []
    for days in (1, 5):
        sample = observed(days)
        if sample:
            early.append(f'第 {days} 个交易日，{len(sample)} 次里有 {correct(sample)} 次方向一致')
    if early:
        lines.append('。'.join(early)+'。这只是中途表现，最终看第 20 个交易日。')
    lines.append('从评级发布并入库后的首个常规收盘算起。中性、持平、缺价和未到期的记录不计对错。相邻日期的观察期可能重叠。')
    return lines


class TrendTally(BaseModel):
    model_version: str
    scope: Literal['market','sector','stock']
    prospective: bool
    due: int
    verified: int
    comparable: int
    opposed: int
    model_wins: int
    trend_wins: int
    scored_dates: int
    flat: int
    pending: int
    missing: int
    latest_symbol: str | None
    latest_revision: int | None


class ValidationView(ValidationBoard):
    """Read-only attribution from the checkpoints of this exact saved report."""
    @computed_field
    @property
    def market_direction(self) -> list[str]:
        return market_readout(self)

    @computed_field
    @property
    def trend_disagreements(self) -> list[TrendTally]:
        groups = defaultdict(list)
        for row in daily_unique(p for p in self.checkpoints if p.horizon == 20):
            groups[row.model_version, row.prospective, row.scope].append(row)
        result = []
        for (version, prospective, scope), rows in sorted(groups.items()):
            due = [p for p in rows if p.due_date <= self.data_through]
            paired = [p for p in rows if p.ai_direction and p.price_baseline_direction]
            opposed = [p for p in paired if p.ai_direction != p.price_baseline_direction]
            outcomes = Counter(p.status for p in opposed)
            scored_dates = {p.entry_date for p in opposed if p.status in ('supported','contradicted')}
            latest = max(opposed, key=lambda p: (p.available_at, p.source_revision, p.symbol), default=None)
            result.append(TrendTally(model_version=version, prospective=prospective, scope=scope,
                due=len(due), verified=sum(p.result_pct is not None for p in due),
                comparable=len(paired), opposed=len(opposed), model_wins=outcomes['supported'],
                trend_wins=outcomes['contradicted'], scored_dates=len(scored_dates), flat=outcomes['flat'],
                pending=outcomes['awaiting_entry'] + outcomes['awaiting_outcome'], missing=outcomes['missing_data'],
                latest_symbol=latest.symbol if latest else None, latest_revision=latest.source_revision if latest else None))
        return result


def publish(spec,*,progress=None):
    from .research_stability import delivered_closes
    plan=saved_plan(spec)
    if spec.through>latest_closed():raise ValueError('不能验证尚未完成的交易日')
    notify=progress or (lambda *args:None)
    def build():
        today=datetime.now(NY).date()
        start=spec.through-timedelta(days=plan.settings.lookback_days)
        records=rating_review.frozen_ratings(start,spec.through)
        cutoff=ratings.calendar().session_close(spec.through)
        delivered=delivered_closes(start,spec.through)
        close=delivered.get(spec.through)
        if spec.close_revision and spec.close_revision!=close:
            raise ResourceUnavailable('无法核对任务指定的正式收盘评级')
        # Prices end at the regular close. Its later official forecast enters the register for a future entry.
        records=[row for row in records if row.revision_id==close or max(row.edition.published_at,row.first_seen_at)<=cutoff]
        included={row.revision_id for row in records}
        if close is not None and close not in included:
            raise ResourceUnavailable('正式收盘评级与冻结档案不一致')
        paper_closes={day:rid for day,rid in delivered.items() if rid in included}
        notify('snapshot',8,f'读取 {len(records)} 份真实冻结评级')
        captured,revisions=capture_prices(records,spec.through,plan,notify)
        quality_revision = None
        if plan.model_version == ratings.VERSION and spec.through == latest_closed():
            from .price_quality import verified_inputs, apply_to_capture, disputed_edges
            quality_revision, quality = verified_inputs(spec.through, captured.closes)
            if any(symbol in quality.checks and
                   disputed_edges(series,quality,quality.checks[symbol])-set(quality.checks[symbol].blocked_edges)
                   for symbol,series in captured.closes.items()):
                captured,revisions=capture_prices(records,spec.through,plan,notify,quality=quality)
            captured = apply_to_capture(captured, quality)
        notify('validation',75,'按真实可见时间验证 1、5、20 日结果与价格基线')
        checkpoints=build_checkpoints(records,captured,plan,original_registrations(records,plan))
        gaps=[*captured.gaps,'前复权序列采用获取时版本；宏观分组属于描述性关联，不代表因果识别',
              '切换分析模型后继续检验旧评级；前瞻资格按各模型原登记时间及同一协议判断，保留登记版本引用。']
        if not any(row.horizon==20 and row.prospective and row.result_pct is not None for row in checkpoints):
            gaps.append('当前协议尚无到期的 20 日前瞻样本，不宣称已验证的预测优势')
        from . import falsifiers
        try:audit=falsifiers.report(records,captured,revisions,spec.through)
        except ResourceUnavailable:
            audit=None;gaps.append('反证核验资料暂缺，下次验证重试。')
        report=ValidationBoard(generated_at=datetime.now(timezone.utc),data_through=spec.through,plan=plan,paper_closes=paper_closes,
            frozen_editions=len(records),falsifier_audit=audit,covered_symbols=len(captured.closes),source_price_revisions=revisions,
            price_quality_revision=quality_revision,
            prices_complete=not captured.gaps,
            checkpoints=checkpoints,summaries=summarize(checkpoints,plan),condition_groups=condition_groups(checkpoints),gaps=gaps)
        # Reuse the same return calculations and expose the fresh review to existing pages.
        review=rating_review.build_review(captured,records,start,today).model_dump(mode='json')
        if plan.model_version==ratings.VERSION:
            save_latest(rating_review.REVIEW_KEY,review,rating_review.DailyReview)
        return report.model_dump(mode='json')
    def valid_until(raw):
        generated=datetime.fromisoformat(raw['generated_at'])
        if spec.close_revision and raw.get('paper_closes',{}).get(str(spec.through))!=spec.close_revision:
            return generated
        saved=ValidationBoard.model_validate(raw)
        if quality_changed(saved) or falsifier_changed(saved):
            return generated
        return None if raw.get('prices_complete',True) and raw.get('falsifier_audit') is not None else generated+PRICE_RETRY
    raw=read_resource(resource_key(spec,plan),build,ValidationBoard,None,valid_until=valid_until)
    if plan.model_version==ratings.VERSION:
        save_latest(LATEST,raw,ValidationBoard,source_key=resource_key(spec,plan))
    return raw


def latest(as_of=None):
    if as_of is None:
        return committed_resource(LATEST,ValidationBoard)[2]
    from .resource_store import ResourceNotFound, resources_at
    saved=resources_at([LATEST],ValidationBoard,as_of)
    if LATEST not in saved:
        raise ResourceNotFound('该时点尚无已保存的验证报告')
    return saved[LATEST][2]


def scorecard():
    report=ValidationBoard.model_validate(latest())
    rows=daily_unique([row for row in report.checkpoints if row.horizon==20 and row.model_version==ratings.VERSION])
    observed=[row for row in rows if row.result_pct is not None]
    grouped=defaultdict(list)
    for row in observed:grouped[(row.scope,row.grade)].append(row.result_pct)
    return dict(model_version=ratings.VERSION,protocol_version=report.plan.schema_version,data_through=str(report.data_through),
        evaluated=len(observed),pending=sum(row.status in ('awaiting_entry','awaiting_outcome') for row in rows),
        missing=sum(row.status=='missing_data' for row in rows),
        groups=[dict(scope=scope,grade=grade,n=len(values),mean_pct=round(mean(values),3))
                for (scope,grade),values in sorted(grouped.items())],
        rows=[dict(edition=str(row.entry_date),id=row.symbol,grade=row.grade,scope=row.scope,result_pct=row.result_pct,
                   source_revision=row.source_revision,prospective=row.prospective) for row in observed],
        momentum_comparison=[],baseline_summaries=[row.model_dump(mode='json') for row in report.summaries
            if row.model_version==ratings.VERSION and row.horizon==20])
