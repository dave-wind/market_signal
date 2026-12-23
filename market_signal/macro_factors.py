"""Point-in-time macro factors and conditional outlook; no extra source or AI loop."""
from datetime import datetime, timedelta, timezone
from statistics import mean
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from .event_store import digest
from .event_research import release_audit, stamp, release_fingerprint, release_identity, matches_release
from .macro_assessment import INDICATORS, number
from .market_context import NY
from .resource_store import committed_resource, resource_history, read_resource, update_on_change, ResourceUnavailable

VERSION = 'macro-factors/1.1'
KEY = VERSION + ':latest'
WEIGHTS = {'growth': .30, 'inflation': .25, 'policy': .15, 'financial': .20, 'risk': .10}
NAMES = {'growth': '增长领先信号', 'inflation': '通胀压力', 'policy': '政策预期变化',
         'financial': '金融条件', 'risk': '市场风险确认'}


class Factor(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    id: str
    dimension: str
    name: str
    role: Literal['leading', 'coincident', 'confirmation']
    value: float
    unit: str
    contribution: float = Field(ge=-1, le=1)
    source_ids: list[str]
    observations: list[dict] = Field(default_factory=list)
    observed_at: AwareDatetime
    detail: str


class MacroFactors(BaseModel):
    schema_version: str = VERSION
    as_of: AwareDatetime
    checked_at: AwareDatetime | None = None
    input_signature: str
    assessment_revision: int | None = None
    status: Literal['available', 'partial', 'unavailable']
    horizon_sessions: Literal[20] = 20
    factors: list[Factor]
    dimensions: dict
    state_score: float | None
    outlook: str
    scenarios: list[dict]
    upcoming: list[dict]
    release_quality: list[dict]
    policy_repricing_bp: float | None = None
    policy_meeting: str | None = None
    gaps: list[str]
    protocol: dict
    probability_up: None = None
    validated_predictive_edge: bool = False
    stale: bool = False




def expected_rate(policy):
    if policy.get('status') != 'available' or not policy.get('outcomes'):
        return None
    outcomes = policy['outcomes']
    if abs(sum(r['probability_pct'] for r in outcomes)-100) > .25:
        return None
    total = 0
    for row in outcomes:
        try:
            low, high = map(float, row['target_range'].rstrip('%').split('-'))
        except (ValueError, TypeError):
            return None
        total += (low+high)/2 * row['probability_pct']/100
    return total


def payroll_thousands(row, field='value'):
    unit, multiplier = row.get('unit') or '', number(row.get('multiplier'))
    value = number(row.get(field))
    verified = unit.startswith('千人') or (unit in ('人', 'Person') and multiplier == 1000)
    return value if verified else None


def compile_factors(assessment, versions, calendar, policy_history, now, live=None, *, audit=None):
    future_assessment = stamp(assessment.get('as_of')) and stamp(assessment['as_of']) > now
    if future_assessment:assessment = {}
    audit = release_audit(versions, now) if audit is None else audit
    indicators = {r['code']: dict(r) for r in assessment.get('indicators', [])
                  if not r.get('stale') and stamp(r.get('release_at')) and stamp(r['release_at']) <= now}
    # The frequent calendar may have an actual before the slower historical endpoint.
    for row in reversed(audit):
        old = indicators.get(row['code'])
        if row['actual'] is None or not row.get('unit') or (old and stamp(old['release_at']) > stamp(row['release_at'])):
            continue
        same = old and old.get('period', '')[:7] == (row.get('period') or '')[:7] and old['value'] == row['actual']
        indicators[row['code']] = {**(old if same else {}), 'code': row['code'], 'name': row['name'],
            'value': row['actual'], 'previous': row['previous'], 'period': row['period'],
            'release_at': row['release_at'], 'available_at': row['available_at'],
            'unit': row['unit'], 'multiplier': row['multiplier'], 'fact_id': row['fact_id']}
    factors, gaps = [], ['宏观快照晚于研判截止时刻，未使用该快照'] if future_assessment else []
    def add(key, dimension, role, value, unit, scale, source_rows, detail):
        if value is None or not source_rows:
            return
        factors.append(Factor(id='mf.'+key, dimension=dimension, name=detail.split('；')[0], role=role,
            value=round(value, 4), unit=unit, contribution=round(max(-1, min(1, value/scale)), 4),
            source_ids=[str(r.get('fact_id') or r.get('id') or r['code']) for r in source_rows],
            observations=[{k:v for k,v in r.items() if k in ('code','id','name','value','actual','previous','change','change_unit',
                'change_from_prior_3_mean','unit','multiplier','period','release_at','available_at','fact_id',
                'forecast_fact_id','first_actual','pre_release_forecast','surprise','revision_delta','reference_revision')}
                for r in source_rows],
            observed_at=max(stamp(r.get('available_at') or r.get('release_at')) for r in source_rows), detail=detail))
    def indicator(code):
        row = indicators.get(code)
        return row if row and now-stamp(row['release_at']) <= timedelta(days=62) else None
    # Each survey sector gets ONE vote even when its correlated subindices are present.
    for sector, orders_code, headline_code in [('manufacturing', '30771928', '30771942'), ('services', '30771968', '30771978')]:
        orders, headline = indicator(orders_code), indicator(headline_code)
        if orders:
            components = [(orders['value']-50)/5]
            sources = [orders]
            if headline and (headline.get('period') or '')[:7] == (orders.get('period') or '')[:7]:
                components.append((orders['value']-headline['value'])/5); sources.append(headline)
            add('orders.'+sector, 'growth', 'leading', mean(components), '规则尺度', 1, sources,
                ('制造业' if sector == 'manufacturing' else '服务业')+'订单前瞻；订单相对50与同月总指数的差合为一组；月度调查不是已验证预测')
    unemployment, payroll = indicator('30771865'), indicator('30771890')
    labor_values, labor_sources = [], []
    if unemployment and unemployment.get('previous') is not None:
        labor_values.append((unemployment['previous']-unemployment['value'])/.3); labor_sources.append(unemployment)
    if payroll and (jobs := payroll_thousands(payroll)) is not None:
        parts = [jobs/100]
        if (prior := payroll_thousands(payroll, 'previous')) is not None:
            parts.append((jobs-prior)/100)
        labor_values.append(mean(parts)); labor_sources.append(payroll)
    if labor_values:
        add('labor', 'growth', 'coincident', mean(labor_values), '规则尺度', 1, labor_sources,
            '就业韧性；失业率变化/0.3与已核验千人尺度的非农水平及变化/100合组；指标分歧保留，已公布就业属于同步信息')
    # Core price trends form one family, survey input prices another; energy is not CPI.
    core = []
    for code in ('30771724', '30771867'):
        row = indicator(code)
        if row and number(row.get('change_from_prior_3_mean')) is not None:
            core.append(row)
    if core:
        add('core_prices', 'inflation', 'coincident', -mean(r['change_from_prior_3_mean'] for r in core),
            '百分点', .3, core, '核心通胀趋势；CPI与PCE相对各自前三期合为一组，降温提供支持')
    prices = [r for code in ('30771940', '30771981') if (r := indicator(code))]
    if prices:
        add('input_prices', 'inflation', 'leading', 50-mean(r['value'] for r in prices), '扩散点', 15,
            prices, '投入成本广度；两个ISM价格调查合为一组，回落但高于50仍表示成本上涨')
    for dimension, specs in [('growth', {'30771865': (-1, .2), '30771890': (1, 100), '30771942': (1, 2), '30771978': (1, 2)}),
                              ('inflation', {'30771661': (-1, .1), '30771724': (-1, .2), '30771867': (-1, .2)})]:
        selected, values, used = [], [], set()
        for row in audit:
            if row['code'] in specs and row['code'] not in used and row['surprise'] is not None and not row['source_disagreement'] and now-stamp(row['release_at']) <= timedelta(days=31):
                if row['code'] == '30771890' and payroll_thousands(row, 'actual') is None:
                    continue
                sign, scale = specs[row['code']]
                selected.append(row); values.append(sign*row['surprise']/scale); used.add(row['code'])
        if selected:
            add('surprise.'+dimension, dimension, 'coincident', mean(values), '规则尺度', 1, selected,
                '已冻结预期差；只使用公布前本机已保存的预期及本机首次实际值，不沿用事后预测')
    financial = assessment.get('financial_conditions') or {}
    metrics = {r['symbol']: {**r, 'release_at': financial.get('cutoff'), 'period': financial.get('session_date')} for r in financial.get('metrics', [])}
    financial_valid = financial.get('status') in ('available', 'partial') and stamp(financial.get('cutoff')) and stamp(financial['cutoff']) <= now
    if not financial_valid:
        metrics = {}; gaps.append('金融条件未覆盖最近完整交易日；不把旧日终值当盘中变化')
    live_metrics = {symbol: {**row, 'id': 'live.'+symbol, 'release_at': row['updated_at'], 'period': row['trading_date']} for symbol, row in (live or {}).items()
        if stamp(row.get('updated_at')) and timedelta() <= now-stamp(row['updated_at']) <= timedelta(minutes=5)
        and row.get('trading_date') == str(now.astimezone(NY).date())}
    live_rates = [r for r in live_metrics.values() if r.get('change') is not None and r.get('change_unit') == 'bp']
    rates = live_rates or [r for code in ('BD.US2Y', 'BD.US10Y') if (r := metrics.get(code)) and r.get('change') is not None and r.get('change_unit') == 'bp']
    if rates:
        add('rates', 'financial', 'coincident', -mean(r['change'] for r in rates), 'bp', 10, rates,
            '贴现率条件；'+('使用近五分钟已核验的当日收益率报价；不混入前日日终期限' if live_rates else '两年与十年日终收益率变动合为一组')+'；不把曲线形状直接当作利好')
    live_energy = [r for code in ('US.CLmain','US.BZmain') if (r := live_metrics.get(code)) and r.get('change') is not None and r.get('change_unit') == '%']
    energy = live_energy or [r for code in ('US.CLmain', 'US.BZmain') if (r := metrics.get(code)) and r.get('change') is not None and r.get('change_unit') == '%']
    if energy:
        add('energy', 'inflation', 'leading', -mean(r['change'] for r in energy), '%', 3, energy,
            '能源成本压力；'+('近五分钟当日报价' if live_energy else '日终报价')+'，两种原油主连合为一组；边际压力不等于消费者通胀')
    spx, vix = metrics.get('US..SPX'), metrics.get('US..VIX')
    if spx and vix and spx.get('change') is not None and vix.get('change') is not None and spx.get('change_unit') == '%' and vix.get('change_unit') in ('点', 'index points'):
        add('risk', 'risk', 'confirmation', mean([spx['change']/1.5, -vix['change']/3]), '规则尺度', 1,
            [spx, vix], '股指与VIX确认；价格反应只作确认，不替代宏观领先判断')
    policy = assessment.get('policy_expectations') or {}
    level, repricing = expected_rate(policy), None
    fetched = stamp(policy.get('fetched_at'))
    if level is not None and fetched and timedelta() <= now-fetched <= timedelta(minutes=15):
        prior = []
        for revision, received, raw in policy_history:
            if received > now:continue
            seen = stamp(raw.get('fetched_at'))
            if not seen or not timedelta(hours=1) <= fetched-seen <= timedelta(hours=26):
                continue
            buckets = [r for r in raw.get('buckets', []) if str(r['meeting_date']) == str(policy.get('meeting_date'))]
            normalized = {'status': 'available', 'outcomes': [{'target_range': r['target_range'], 'probability_pct': r['probability']} for r in buckets]}
            if (value := expected_rate(normalized)) is not None:
                prior.append((seen, revision, value))
        if prior:
            baseline_at, baseline_revision, baseline = max(prior)
            repricing = round((level-baseline)*100, 4)
            add('policy', 'policy', 'leading', -repricing, 'bp', 10,
                [{'id': 'policy-capture:'+str(policy.get('source_revision')), 'release_at': fetched.isoformat(),
                  'value': level, 'previous': baseline, 'unit': '%', 'reference_revision': baseline_revision}],
                '政策预期重定价；同一会议预期目标中点较至少一小时前的已存分布变化；来源无更新时间，不推算相对当前区间的降息概率')
        else:
            gaps.append('政策分布缺少同一会议至少一小时前的已保存对照，重定价暂缺')
    else:
        gaps.append('政策分布缺失或本机观测已超过15分钟，重定价不计入')
    dimensions = {}
    for key, weight in WEIGHTS.items():
        rows = [r for r in factors if r.dimension == key]
        dimensions[key] = {'name': NAMES[key], 'weight': weight, 'score': round(mean(r.contribution for r in rows), 4) if rows else None,
            'factor_ids': [r.id for r in rows], 'status': 'available' if rows else 'missing'}
        if not rows:
            gaps.append(NAMES[key]+'有效输入不足')
    covered = {key: row for key, row in dimensions.items() if row['score'] is not None}
    sufficient = len(covered) >= 4 and {'growth', 'inflation'} <= covered.keys()
    score = round(sum(row['score']*row['weight'] for row in covered.values())/sum(row['weight'] for row in covered.values()), 4) if sufficient else None
    growth, inflation = dimensions['growth']['score'], dimensions['inflation']['score']
    if score is None:
        outlook = '关键数据还不够，暂时看不清未来 20 个交易日的整体经济环境。'
    elif growth < -.15 and inflation < -.15:
        outlook = '增长在放慢，成本压力却还在。未来 20 个交易日偏谨慎，先看通胀能否降温、政策能否放松。'
    elif score > .15 and growth > 0:
        outlook = '未来 20 个交易日的环境偏有利。增长数据提供了支持，还要看下一批数据能否延续这个趋势。'
    elif score < -.15:
        outlook = '未来 20 个交易日偏谨慎。即使股价反弹，也要看政策和成本压力有没有减轻。'
    else:
        outlook = '几组数据指向不同，未来 20 个交易日先看中性。下一次经济数据公布后，再看市场对利率的预期有没有变。'
    upcoming = []
    for row in sorted(audit, key=lambda r: stamp(r['release_at'])):
        if row['status'] != 'released' and stamp(row['release_at']) >= now-timedelta(days=1):
            upcoming.append({key: row[key] for key in ('name', 'code', 'period', 'release_at', 'status', 'latest_source_forecast', 'previous', 'fact_id')})
    for day in calendar.get('days', []):
        for row in day.get('official_releases', []):
            if row.get('phase') and row.get('time_et'):
                at = datetime.fromisoformat(row['date']+'T'+row['time_et']).replace(tzinfo=NY)
                if now-timedelta(hours=6) <= at <= now+timedelta(days=15):
                    upcoming.append({'name': row['title'], 'phase': row['phase'], 'release_at': at.isoformat(),
                        'status': 'scheduled' if at > now else 'awaiting_verified_content', 'source_url': row['url'],
                        'interpretation': '计划时刻不证明声明或记者会内容已公布'})
    upcoming.sort(key=lambda r: stamp(r['release_at']))
    scenarios = [
        {'name': '基准', 'condition': '新公布的增长、通胀和政策信息没有改变原来的方向', 'judgment': outlook,
         'falsifier': '下次核心通胀高于事先记录的预期，或订单指数跌破 50 且市场预期的政策利率中点上升至少 10 个基点'},
        {'name': '改善', 'condition': '核心通胀低于事先记录的预期，订单仍在增长，市场预期的政策利率和债券收益率带来的压力都减轻',
         'judgment': '依赖经济增长或主要靠未来盈利支撑估值的公司可能受益。哪个行业更强，还要看盈利和相对表现。', 'falsifier': '利率重新上升且股指走弱、VIX上升'},
        {'name': '恶化', 'condition': '通胀上行或订单收缩，同时政策预期和贴现率压力增加',
         'judgment': '市场风险可能上升。仅凭几天反弹，还不能断定经济压力已经缓解。', 'falsifier': '后续经济数据和市场对政策的预期都转向，其他市场也出现相同信号'}]
    retained_audit = [r for r in audit if r['status'] == 'released'][:24]
    if any(r['forecast_status'] != 'captured_before_release' for r in retained_audit):
        gaps.append('部分发布没有公布前本机预期版本；其来源预期差不纳入可验证的前瞻惊喜')
    if any(r['source_disagreement'] for r in retained_audit):
        gaps.append('部分发布跨来源数值不同，保留所选来源并标记分歧')
    protocol = {'version': VERSION, 'weights': WEIGHTS, 'score_meaning': '固定规则环境倾向，非收益预测或上涨概率',
        'minimum_coverage': '至少4/5维度且包含增长、通胀；缺失不填0，有效权重重新归一',
        'grouping': 'ISM按调查部门合组；CPI/PCE趋势合组；两期限利率及两种原油各合组',
        'scales': {'orders': '相对50/5与同月总指数差/5的均值', 'labor_pp': .3, 'core_trend_pp': .3,
            'payroll_thousands': 100, 'ism_price_points': 15, 'energy_pct': 3, 'rates_bp': 10, 'policy_drift_bp': 10, 'spx_pct': 1.5, 'vix_points': 3,
            'surprise': {'unemployment_pp': .2, 'payroll_thousands': 100, 'ism_points': 2, 'core_pce_mom_pp': .1, 'core_yoy_pp': .2}},
        'validation': '同截止时刻的原始宏观与新增多因子配对；不自动调参或部署'}
    payload = dict(factors=[r.model_dump(mode='json') for r in factors], dimensions=dimensions, state_score=score,
        outlook=outlook, scenarios=scenarios, upcoming=upcoming[:16], release_quality=retained_audit,
        policy_repricing_bp=repricing, policy_meeting=str(policy['meeting_date']) if policy.get('meeting_date') else None,
        gaps=list(dict.fromkeys(gaps)), protocol=protocol)
    return MacroFactors(as_of=now, input_signature=state_signature(payload),assessment_revision=assessment.get('revision_id'),
        status='available' if sufficient and not gaps else 'partial' if factors else 'unavailable', **payload)


def state_signature(payload):
    """A new fetch clock or an identical-source revision alone is not a new state."""
    skip={'observed_at','available_at','first_actual_seen_at','forecast_seen_at','source_ids',
          'fact_id','first_actual_fact_id','forecast_fact_id','reference_revision','source_revision','assessment_revision'}
    def clean(value):
        if isinstance(value, dict):
            return {key:clean(item) for key,item in value.items() if key not in skip
                and not (key=='id' and str(item).startswith('policy-capture:'))
                and not (key=='release_at' and str(value.get('id','')).startswith(('policy-capture:','cross.','live.')))}
        if isinstance(value, list):return [clean(item) for item in value]
        return value
    return digest(clean(payload))


def refresh(assessment, calendar, live=None):
    from .event_store import facts
    from .policy_expectations import KEY as POLICY_KEY, Capture
    now = datetime.now(timezone.utc)
    audit=assessment.get('release_quality')
    versions = facts(kind='release', as_of=now, latest=False, limit=5000) if audit is None else []
    history = resource_history(POLICY_KEY, Capture, 100)
    board = compile_factors(assessment, versions, calendar, history, now, live, audit=audit)
    if len(versions) == 5000:
        board.gaps.append('发布版本查询达到5000条上限，本次核验不代表全部历史')
        board.input_signature=digest([board.input_signature,'release_query_capped'])
    raw = board.model_dump(mode='json')
    def update(prior):
        return prior if prior and prior['input_signature'] == raw['input_signature'] else raw
    saved=update_on_change(KEY, update, MacroFactors, 0, lambda _: False,
        source_as_of=lambda row: datetime.fromisoformat(row['as_of']))
    revision,_,current=committed_resource(KEY,MacroFactors)
    if current!=saved:raise ResourceUnavailable('宏观因子正在更新，等待下一轮核对。')
    return {**saved,'revision_id':revision}


def latest():
    revision, checked, raw = committed_resource(KEY, MacroFactors)
    stale = not timedelta() <= datetime.now(timezone.utc)-checked <= timedelta(minutes=3)
    result={**raw,'revision_id':revision,'checked_at':checked.isoformat(),'stale':stale}
    from . import ratings
    try:
        state=TriggerState.model_validate(committed_resource('macro-trigger:'+ratings.VERSION,TriggerState)[2])
        result['review_status']=dict(state=state.status,pending=len(state.pending),next_at=state.next_at,
                                    used=state.used,limit=2,job_ids=state.job_ids,
                                    covering_revision=state.covering_revision)
    except ResourceUnavailable:pass
    return result


class ReviewRequest(BaseModel):
    model_config=ConfigDict(extra='forbid')
    kind: Literal['macro-review'] = 'macro-review'
    origin: Literal['automatic','verification'] = 'automatic'
    signature: str = Field(pattern=r'^[0-9a-f]{64}$')
    requested_at: AwareDatetime
    factor_revision: int = Field(gt=0)
    assessment_revision: int = Field(gt=0)
    release_fact_ids: list[int] = Field(default_factory=list,max_length=24)
    policy_mark: str | None = None


def current_inputs(review=None):
    """Freeze a coherent pair at execution, retaining the originally admitted cause."""
    from .macro_assessment import KEY as ASSESSMENT_KEY, MacroAssessment
    now=datetime.now(timezone.utc)
    board=latest()
    if board['stale'] or not board.get('assessment_revision'):
        raise ResourceUnavailable('宏观输入正在刷新，暂不使用滞后的复评依据。')
    revision,_,macro=committed_resource(ASSESSMENT_KEY,MacroAssessment,board['assessment_revision'])
    if stamp(macro['as_of'])>stamp(board['as_of']) or stamp(board['as_of'])>now:
        raise ResourceUnavailable('宏观输入的版本时间不一致，等待刷新。')
    metadata=None
    if review:
        request=ReviewRequest.model_validate(review)
        _,_,trigger=committed_resource(KEY,MacroFactors,request.factor_revision)
        if trigger.get('assessment_revision')!=request.assessment_revision or stamp(trigger['as_of'])>request.requested_at:
            raise ResourceUnavailable('复评触发记录与宏观版本不符。')
        original={r['fact_id']:r for r in trigger['release_quality']}
        if not set(request.release_fact_ids)<=original.keys():
            raise ResourceUnavailable('复评触发事实未包含在冻结宏观依据中。')
        releases=[]
        for fact_id in request.release_fact_ids:
            cause=original[fact_id]
            row=next((r for r in board['release_quality'] if release_identity(r)==release_identity(cause) and r.get('actual') is not None),None)
            if row is None or stamp(row['available_at'])>now:
                raise ResourceUnavailable('本次触发发布的实际值尚未核对，等待宏观刷新。')
            observed=next((r for r in macro['indicators'] if r['code']==row['code']),None)
            if not observed or observed.get('fact_id')!=row['fact_id'] or observed['value']!=row['actual']:
                raise ResourceUnavailable('宏观模型与因子采用了不同的公布值，等待刷新。')
            releases.append(row)
        if request.policy_mark and not releases and not any(f['id']=='mf.policy' for f in board['factors']):
            raise ResourceUnavailable('政策重定价依据暂缺，等待刷新后复评。')
        metadata={**request.model_dump(mode='json'),'executed_factor_revision':board['revision_id'],
                  'executed_assessment_revision':revision,'releases':releases}
    return {**macro,'revision_id':revision},board,metadata


class TriggerState(BaseModel):
    activated_at: AwareDatetime
    day: str
    used: int = 0
    last_at: AwareDatetime | None = None
    job_ids: list[str] = Field(default_factory=list)
    policy_mark: str | None = None
    release_marks: dict[str,str] = Field(default_factory=dict)
    covered_marks: dict[str,str] = Field(default_factory=dict)
    covered_policy_mark: str | None = None
    covering_revision: int | None = None
    pending: list[int] = Field(default_factory=list)
    status: str = 'awaiting_releases'
    next_at: AwareDatetime | None = None


def policy_marker(board):
    value=board.get('policy_repricing_bp')
    return str(board.get('policy_meeting'))+':'+str(int(value/10)) if value is not None and abs(value)>=10 else None


def pending_releases(board,state,now):
    """Keep unadopted current observations beyond the extra-review freshness window."""
    latest={}
    for row in board.get('release_quality',[]):
        if (row.get('actual') is None or row['code'] not in {c for c,_,_ in INDICATORS} or
             not row.get('unit') or row.get('source_disagreement') or row.get('historical_import') or
            not state.activated_at<stamp(row['available_at'])<=now or stamp(row['release_at'])>now):continue
        old=latest.get(row['code'])
        if not old or stamp(old['release_at'])<stamp(row['release_at']):latest[row['code']]=row
    return [r for r in latest.values() if not matches_release(state.covered_marks,r)]


def scheduled_review(board,slot,now=None):
    """A formal edition cites pending releases even when the extra-review budget is spent."""
    if slot not in ('pre','close'):return None
    from . import ratings
    now=now or datetime.now(timezone.utc)
    try:state=TriggerState.model_validate(committed_resource('macro-trigger:'+ratings.VERSION,TriggerState)[2])
    except ResourceUnavailable:return None
    rows=pending_releases(board,state,now)
    policy=policy_marker(board)
    changed=policy is not None and policy!=state.covered_policy_mark
    if not rows and not changed:return None
    return ReviewRequest(signature=digest([ratings.VERSION,slot,sorted(release_fingerprint(r) for r in rows),policy]),
        requested_at=now,factor_revision=board['revision_id'],assessment_revision=board['assessment_revision'],
        release_fact_ids=[r['fact_id'] for r in rows],policy_mark=policy if changed else None)


def trigger_review(board, now=None):
    """Coalesce simultaneous releases, with durable admission and no startup backfill."""
    from . import ratings, research_jobs, rating_schedule
    from .release_linkage import covering_publication
    now = now or datetime.now(timezone.utc)
    key = 'macro-trigger:'+ratings.VERSION
    admitted = []
    def update(prior):
        state = TriggerState.model_validate(prior) if prior else TriggerState(activated_at=now, day=str(now.astimezone(NY).date()))
        day = str(now.astimezone(NY).date())
        policy_mark = policy_marker(board)
        if state.day != day:
            state.day, state.used, state.job_ids = day, 0, []
        released=[r for r in board.get('release_quality',[]) if r.get('actual') is not None]
        if not prior:
            state.release_marks={release_identity(r):release_fingerprint(r) for r in released}
            state.covered_marks=dict(state.release_marks)
            state.policy_mark=state.covered_policy_mark=policy_mark
        pending=pending_releases(board,state,now)
        groups={r['release_at'] for r in pending}
        for at in groups:
            rows=[r for r in pending if r['release_at']==at]
            covered=covering_publication(rows)
            if covered:
                marks={release_identity(r):release_fingerprint(r) for r in rows}
                state.covered_marks.update(marks);state.release_marks.update(marks)
                state.covering_revision=covered['revision_id']
        if policy_mark and policy_mark!=state.covered_policy_mark:
            covered=covering_publication([],policy_mark)
            if covered:state.covered_policy_mark=state.policy_mark=policy_mark;state.covering_revision=covered['revision_id']
        pending=pending_releases(board,state,now)
        fresh=[r for r in pending if not matches_release(state.release_marks,r)
               and stamp(r['release_at'])>=now-timedelta(hours=6)]
        policy_changed = policy_mark is not None and policy_mark != state.policy_mark
        state.pending=[r['fact_id'] for r in pending]
        state.next_at=None
        state.status='awaiting_result' if pending or policy_mark!=state.covered_policy_mark else 'up_to_date'
        close=rating_schedule.release_close(now) if pending or policy_changed else None
        if close:
            state.status=close['status'];state.next_at=close['next_at']
        elif (fresh or policy_changed) and state.used>=2:state.status='daily_limit'
        elif (fresh or policy_changed) and state.last_at and now-state.last_at<timedelta(hours=1):
            state.status='cooldown';state.next_at=state.last_at+timedelta(hours=1)
        elif fresh or policy_changed:
            signature = digest([ratings.VERSION,sorted(release_fingerprint(r) for r in fresh),policy_mark])
            request=ReviewRequest(signature=signature,requested_at=now,factor_revision=board['revision_id'],
                assessment_revision=board['assessment_revision'],release_fact_ids=[r['fact_id'] for r in fresh],policy_mark=policy_mark)
            job = research_jobs.enqueue_macro(request)
            state.release_marks.update({release_identity(r):release_fingerprint(r) for r in fresh})
            state.release_marks=dict(list(state.release_marks.items())[-200:])
            state.used += 1; state.last_at = now; state.job_ids.append(job.id); admitted.append(job.id)
            state.policy_mark = policy_mark
            state.status='queued'
        if policy_mark is None:
            state.policy_mark = state.covered_policy_mark = None
        state.covered_marks=dict(list(state.covered_marks.items())[-200:])
        return state.model_dump(mode='json')
    update_on_change(key, update, TriggerState, 0, lambda _: False, source_as_of=lambda _: now)
    return admitted
