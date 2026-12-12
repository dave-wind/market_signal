"""Registered paired experiments; all AI arms use the production inference function."""
import json
from datetime import date, datetime, timedelta, timezone
from statistics import mean, pstdev
from time import monotonic
from typing import Literal

from pydantic import AwareDatetime, Field
from pymysql.cursors import SSCursor

from .event_models import Contract
from .event_store import digest
from . import ratings, rating_review
from .resource_store import read_resource, latest_resource, ResourceUnavailable
from .research_db import connect_from_env
from .market_context import ROOT

VERSION = 'model-experiment/1.0'
PROTOCOL = 'paired-news/1.1'
MACRO_PROTOCOL = 'paired-macro/1.0'
CODEX_MACRO_PROTOCOL = 'paired-codex-macro/1.0'
CODEX_PROTOCOLS={'macro':CODEX_MACRO_PROTOCOL,'news':'paired-codex-news/1.0'}
PUBLIC_PROTOCOL = 'paired-public/1.1'
PREFIX = 'experiment-plan:'
LATEST = 'model-experiments:latest'
ARMS = ('A', 'B', 'BF', 'C', 'D')
CONTINUATION = 'experiment-continuation/1.1'
POLICY_KEY = 'experiment-continuation:'+ratings.VERSION+':'+PROTOCOL+':'+CONTINUATION
DEFAULT_SESSIONS = 120
SCORING = 'paired-score/1.2'
RIDGE_VERSION = 'ridge/1.1'


class ExperimentSpec(Contract):
    id: str = Field(pattern=r'^[a-z0-9][a-z0-9_-]{2,60}$')
    hypothesis: str = Field(min_length=8, max_length=1000)
    symbols: list[str] = Field(min_length=1, max_length=5)
    evaluation_sessions: int = Field(default=DEFAULT_SESSIONS, ge=40, le=252)
    comparison: Literal['news', 'macro', 'public'] = 'news'


class ExperimentPlan(ExperimentSpec):
    # Historical registrations that omitted the window used 60 sessions.
    evaluation_sessions: int = Field(default=60, ge=40, le=252)
    registered_at: AwareDatetime
    start: date
    end: date
    model_version: str
    ai_model: str
    runner: Literal['api','codex-isolated'] = 'api'
    protocol: str = PROTOCOL
    primary_horizon: int = 20
    minimum_dates: int = 60
    minimum_training_dates: int = 60
    ridge_alpha: float = 10
    grade_thresholds: tuple[float, ...] = (-5, -1, 1, 5)
    primary_pair: tuple[str, str] = ('D', 'C')
    primary_metric: str = 'date_weighted_directional_accuracy_difference'
    promotion_rule: str = '预定期结束且日期块区间下界大于零，仅晋级为独立确认候选；不自动部署'
    target: str = '20 个交易日；市场 SPY 绝对收益，板块和个股相对 SPY 收益百分点差'
    exclusions: str = '未到期标签、未知产品、缺中间收盘、失败或缺配对输出不计主比较，覆盖损失单列'
    predecessor_id: str | None = None
    predecessor_sha256: str | None = None
    continuation_protocol: str | None = None
    planned_start: date | None = None


class FrozenInput(Contract):
    cutoff: AwareDatetime
    targets: dict[str, str]
    evidence: dict
    sha256: str


class ExperimentArm(Contract):
    arm: str
    status: str
    edition: ratings.Edition | None = None
    training_dates: int = 0
    training_revisions: list[int] = Field(default_factory=list)
    parameters: dict = Field(default_factory=dict)
    calls: list[dict] = Field(default_factory=list)
    elapsed_seconds: float = 0
    error: str | None = None


class ExperimentRun(Contract):
    schema_version: str = VERSION
    experiment_id: str
    plan_sha256: str
    input: FrozenInput
    generated_at: AwareDatetime
    common_entry: date
    arms: list[ExperimentArm]


class ExperimentBoard(Contract):
    scoring_version: str | None = None
    generated_at: AwareDatetime
    through: date
    plans: list[ExperimentPlan]
    summaries: list[dict]
    runs: list[dict]
    limitations: list[str]
    covered_price_symbols: list[str] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    continuation_policy: dict | None = None
    validated_predictive_edge: bool = False


def register(spec):
    from .macro_commentary import load_agent
    from .sentiment import normalize_us_symbol
    spec = ExperimentSpec.model_validate(spec)
    symbols = list(dict.fromkeys(s if s == ratings.MARKET else normalize_us_symbol(s) for s in spec.symbols))
    now = datetime.now(timezone.utc)
    start = rating_review.first_entry(now, now)
    agent = load_agent()
    def build():
        engine=agent.model
        execution={}
        if engine=='codex-current':
            if spec.comparison not in CODEX_PROTOCOLS:raise ValueError('当前 Codex 支持宏观或结构化新闻对照。')
            from .codex_experiment import bound_model
            engine=bound_model()
            execution['runner']='codex-isolated'
        return ExperimentPlan(**spec.model_copy(update={'symbols': symbols}).model_dump(), registered_at=now,
            start=start, end=ratings.calendar().session_offset(start, spec.evaluation_sessions-1).date(),
            model_version=ratings.VERSION, ai_model=engine,**execution,
            protocol=CODEX_PROTOCOLS[spec.comparison] if execution else protocol_for(spec)).model_dump(mode='json')
    plan = ExperimentPlan.model_validate(read_resource(PREFIX+spec.id, build, ExperimentPlan, None))
    changed_window = 'evaluation_sessions' in spec.model_fields_set and spec.evaluation_sessions != plan.evaluation_sessions
    if changed_window or (plan.hypothesis, plan.symbols, plan.comparison) != (spec.hypothesis, symbols, spec.comparison):
        raise ValueError('实验登记不可覆盖，修改假设或参数请使用新的实验编号')
    return plan


class ContinuationPolicy(Contract):
    version: str = 'experiment-continuation/1.0'
    registered_at: AwareDatetime
    model_version: str
    input_protocol: str
    evaluation_sessions: int = 60
    training_rule: str = '每次拟合只使用预测时已保存且已到期的标签；原有最低日期门槛保留'
    interpretation: str = '各期独立保留，前期结果可用于后续开发；不把接续期称为未触碰确认样本，不自动调参或部署'


def plan_payload(registered):return registered.model_dump(mode='json',exclude_unset=True)


def _api_roots(existing):
    eligible=[p for p in existing if p.model_version==ratings.VERSION and p.protocol==PROTOCOL]
    if not eligible:
        from .watchlist import list_followed
        root=register(ExperimentSpec(id='news-'+ratings.VERSION.split('/')[-1].replace('.','_')+'-p'+PROTOCOL.split('/')[-1].replace('.','_'),
            hypothesis='在相同冻结输入、AI 模型与二十日目标下，结构化新闻改善方向判断。',symbols=[ratings.MARKET]+[s.symbol for s in list_followed()[:4]]))
        eligible=[root]
    macro=[p for p in existing if p.model_version==ratings.VERSION and p.protocol==MACRO_PROTOCOL]
    if not macro:
        macro=[register(ExperimentSpec(id='macro-'+ratings.VERSION.split('/')[-1].replace('.','_')+'-p1_0',
            hypothesis='同一截止时刻、原始宏观资料及AI模型下，结构化领先多因子改善未来二十日市场方向判断。',
            symbols=[ratings.MARKET], comparison='macro'))]
    eligible += macro
    public=[p for p in existing if p.model_version==ratings.VERSION and p.protocol==PUBLIC_PROTOCOL]
    if not public:
        public=[register(ExperimentSpec(id='public-'+ratings.VERSION.split('/')[-1].replace('.','_')+'-p'+PUBLIC_PROTOCOL.split('/')[-1].replace('.','_'),
            hypothesis='相同模型和基础宏观证据下，增加当时可得的公开宏观与配置数据改善二十日市场方向判断。',
            symbols=[ratings.MARKET],comparison='public'))]
    eligible += public
    return eligible


def ensure_continuations(now=None):
    """Pre-register one non-overlapping successor for the running/timed-out tail."""
    from .macro_commentary import load_agent
    codex=load_agent().model=='codex-current'
    now=now or datetime.now(timezone.utc)
    protocol=CODEX_MACRO_PROTOCOL if codex else PROTOCOL
    policy=ContinuationPolicy.model_validate(read_resource(POLICY_KEY.replace(PROTOCOL,protocol),
        lambda:ContinuationPolicy(version=CONTINUATION,registered_at=now,model_version=ratings.VERSION,
            input_protocol=protocol,evaluation_sessions=DEFAULT_SESSIONS).model_dump(mode='json'),ContinuationPolicy,None))
    existing=plans()
    if codex:
        eligible=[p for p in existing if p.model_version==ratings.VERSION and p.runner=='codex-isolated' and p.protocol==protocol_for(p)]
        if not any(p.comparison=='macro' for p in eligible):
            eligible.append(register(ExperimentSpec(id='codex-macro-'+ratings.VERSION.split('/')[-1].replace('.','_')+'-p1',
                hypothesis='同一时点与引擎下，加入结构化宏观因子能提高未来20日相对原始资料的配对方向命中率。',
                symbols=[ratings.MARKET,'XLK.US','XLP.US','NVDA.US','KO.US'],comparison='macro')))
    else:eligible=_api_roots(existing)
    entry=rating_review.first_entry(now,now)
    for parent in eligible:
        if parent.start>entry or any(p.predecessor_id==parent.id for p in existing):continue
        intended=ratings.calendar().next_session(parent.end).date()
        start=max(intended,entry)
        # One successor per parent, including one already registered under the first policy.
        identity='next-'+digest([parent.id,'experiment-continuation/1.0'])[:20]
        def build():
            raw=plan_payload(parent)
            raw.update(id=identity,registered_at=max(now,parent.registered_at).isoformat(),start=str(start),
                end=str(ratings.calendar().session_offset(start,policy.evaluation_sessions-1).date()),
                evaluation_sessions=policy.evaluation_sessions,predecessor_id=parent.id,
                predecessor_sha256=digest(plan_payload(parent)),continuation_protocol=policy.version,planned_start=str(intended))
            return raw
        read_resource(PREFIX+identity,build,ExperimentPlan,None)
    return policy


def plans():
    return list(_resources(PREFIX, ExperimentPlan))


def plan(identity):
    return ExperimentPlan.model_validate(latest_resource(PREFIX+identity, ExperimentPlan))


def check_plan(registered,now=None):
    now=now or datetime.now(timezone.utc)
    if registered.model_version!=ratings.VERSION:
        raise ValueError('实验模型版本已结束，请登记新版本实验')
    if registered.protocol != protocol_for(registered):
        raise ValueError('实验输入协议已升级，旧尝试作为开发记录保留，请登记新协议实验')
    entry=rating_review.first_entry(now,now)
    if not registered.start<=entry<=registered.end:
        raise ValueError('当前时间不在已登记实验的预测期内')
    return entry


def protocol_for(registered):
    if getattr(registered,'runner',None)=='codex-isolated':return CODEX_PROTOCOLS.get(registered.comparison,'unsupported')
    return {'news':PROTOCOL,'macro':MACRO_PROTOCOL,'public':PUBLIC_PROTOCOL}[registered.comparison]


def _resources(prefix, model, with_id=False, *, cutoff=None):
    from hashlib import sha256
    pattern=prefix.replace('=','==').replace('_','=_').replace('%','=%')+'%'
    with connect_from_env() as conn, conn.cursor(SSCursor) as cur:
        where="WHERE resource_key LIKE %s ESCAPE '='"
        params=[pattern]
        if cutoff is not None:
            where+=" AND first_seen_at_utc<=%s"
            params.append(cutoff.astimezone(timezone.utc).replace(tzinfo=None))
        cur.execute("SELECT id,payload_sha256,payload_json,first_seen_at_utc FROM msr_v1_resource "
                    +where+" ORDER BY id DESC",tuple(params))
        for identity, fingerprint, payload, seen in cur:
            if sha256(payload.encode()).hexdigest() != fingerprint:
                raise ResourceUnavailable('实验存档内容校验失败')
            value = model.model_validate_json(payload)
            yield (identity, seen.replace(tzinfo=timezone.utc), value) if with_id else value


def arm_evidence(evidence, arm, comparison='news', *, compact_company=False):
    def clean(value):
        if isinstance(value,dict):return {key:clean(item) for key,item in value.items() if key not in ('news','aichat_data','ai_summary','ai_analysis')}
        if isinstance(value,list):return [clean(item) for item in value]
        return value
    result = clean(evidence)
    if compact_company:
        for company in result.get('fundamentals',{}).values():
            for statement in (company or {}).get('financial_report',{}).get('list',{}).values():
                for indicator in statement.get('indicators',[]):
                    indicator.pop('entry',None)  # Source-app controls and image URLs.
    if arm != 'D' or comparison in ('macro','public'):
        result['structured_events'] = [e for e in result.get('structured_events', []) if e['category'] == 'macro']
    if comparison!='public' or arm!='D':
        result.pop('public_finance',None)
    if comparison == 'macro':
        # Both arms see identical release vintages/schedules; only engineered factors differ.
        factors = result.get('macro_factors') or {}
        result['macro_release_vintages'] = factors.pop('release_quality', [])
        result['macro_release_schedule'] = factors.pop('upcoming', [])
        observations={digest(row):row for factor in factors.get('factors',[]) for row in factor.get('observations',[])}
        result['macro_source_observations'] = list(observations.values())
        if arm != 'D':
            result.pop('macro_factors', None)
    result['macro_dimensions'] = ratings.research_dimensions(result)
    result.pop('inference', None)
    return result


def numeric_features(evidence, symbol, fundamentals=False, macro=False):
    from .macro_assessment import number
    price = evidence.get('prices', {}).get('SPY.US' if symbol == ratings.MARKET else symbol) or {}
    relative = symbol != ratings.MARKET
    values = [price.get('excess_20d_pp' if relative else 'return_20d'),
              price.get('excess_63d_pp' if relative else 'return_63d'), price.get('drawdown_63d')]
    assessment = evidence.get('macro_assessment') or {}
    indicators = {r['code']: r for r in assessment.get('indicators', []) if not r.get('stale')}
    for code in ('30771661', '30771867', '30771890', '30771865', '30771942', '30771978'):
        row = indicators.get(code, {})
        values.append(row.get('surprise_z'))
    if fundamentals:
        estimates = evidence.get('earnings', {}).get(symbol, [])
        first = estimates[0] if estimates else {}
        current, prior = number(first.get('estimate_eps_gaap')), number(first.get('prior_edition_estimate_eps_gaap'))
        values.append((current-prior)/max(abs(prior), .01) if current is not None and prior is not None else None)
    if macro:
        dimensions=(evidence.get('macro_factors') or {}).get('dimensions', {})
        values.extend((dimensions.get(key) or {}).get('score') for key in ('growth','inflation','policy','financial','risk'))
    values=[number(value) for value in values]
    return [v if v is not None else 0 for v in values] + [float(v is None) for v in values]


def solve(matrix, rhs):
    """Small positive-definite ridge system; no new numerical runtime dependency."""
    table = [list(row)+[value] for row, value in zip(matrix, rhs)]
    for column in range(len(rhs)):
        pivot = max(range(column, len(rhs)), key=lambda index: abs(table[index][column]))
        table[column], table[pivot] = table[pivot], table[column]
        if abs(table[column][column]) < 1e-12:
            raise ValueError('Ridge design matrix is singular')
        scale = table[column][column]
        table[column] = [v/scale for v in table[column]]
        for index in range(len(rhs)):
            if index != column:
                scale = table[index][column]
                table[index] = [a-scale*b for a, b in zip(table[index], table[column])]
    return [row[-1] for row in table]


def ridge_fit(rows, alpha):
    xs, ys, dates = zip(*rows)
    centers = [mean(col) for col in zip(*xs)]
    scales = [pstdev(col) or 1 for col in zip(*xs)]
    xs = [[1]+[(v-m)/s for v, m, s in zip(row, centers, scales)] for row in xs]
    count = {day: dates.count(day) for day in set(dates)}
    # Equal total weight per origin date, avoiding a large cross-section vote.
    weights = [1/count[day] for day in dates]
    n = len(xs[0])
    matrix = [[sum(w*x[a]*x[b] for w, x in zip(weights, xs)) + (alpha if a == b and a else 0) for b in range(n)] for a in range(n)]
    rhs = [sum(w*x[a]*y for w, x, y in zip(weights, xs, ys)) for a in range(n)]
    return {'centers': centers, 'scales': scales, 'coefficients': solve(matrix, rhs)}


def ridge_predict(parameters, features):
    if not (len(features)==len(parameters['centers'])==len(parameters['scales'])==len(parameters['coefficients'])-1):
        raise ValueError('拟合特征与预测特征维度不一致')
    vector = [1]+[(v-m)/s for v, m, s in zip(features, parameters['centers'], parameters['scales'])]
    return sum(a*b for a, b in zip(parameters['coefficients'], vector))


def training_data(cutoff, scope, fundamentals, macro=False):
    from .research_validation import latest
    try:
        report = latest(as_of=cutoff)
    except ResourceUnavailable:
        return [], []
    if isinstance(report,dict):
        from .validation_models import Checkpoint
        checkpoints=[Checkpoint.model_validate(row) for row in report.get('checkpoints',[])]
    else:checkpoints=report.checkpoints
    records = rating_review.frozen_ratings((cutoff-timedelta(days=730)).date(), cutoff.date())
    editions = {r.revision_id: r.edition for r in records if max(r.first_seen_at, r.edition.published_at) < cutoff}
    if macro:
        from .macro_factors import VERSION as FACTOR_VERSION
        editions = {revision: edition for revision, edition in editions.items()
            if (edition.evidence.get('macro_factors') or {}).get('schema_version') == FACTOR_VERSION
            and datetime.fromisoformat(edition.evidence['macro_factors']['as_of']) < cutoff}
    selected = {}
    for point in checkpoints:
        if point.horizon != 20 or point.scope != scope or point.result_pct is None or point.source_revision not in editions:
            continue
        if ratings.calendar().session_close(point.due_date) >= cutoff:
            continue
        selected[(point.entry_date, point.symbol)] = point
    rows = [(numeric_features(editions[p.source_revision].evidence, p.symbol, fundamentals, macro), p.result_pct, p.entry_date) for p in selected.values()]
    return rows, sorted({p.source_revision for p in selected.values()})


def baseline_arm(arm, frozen, registered):
    cards, parameters, revisions, dates = [], {}, set(), set()
    training={}
    for symbol, name in frozen.targets.items():
        prices = frozen.evidence['prices'].get('SPY.US' if symbol == ratings.MARKET else symbol)
        scope = 'market' if symbol == ratings.MARKET else 'sector' if symbol in ratings.sector_targets() else 'stock'
        if not prices or (scope == 'stock' and frozen.evidence.get('product_types', {}).get(symbol) != 'stock'):
            continue
        if arm == 'A':
            value = ratings.trailing_target_return(frozen.evidence, symbol)
            if value is None:
                continue
            grade = 4 if value and value > 0 else 2 if value and value < 0 else 3
        else:
            if scope not in training:
                training[scope]=training_data(frozen.cutoff, scope, arm == 'BF', registered.comparison == 'macro')
            rows, sources = training[scope]
            sample_dates = {day for _, _, day in rows}
            dates.update(sample_dates); revisions.update(sources)
            if len(sample_dates) < registered.minimum_training_dates:
                continue
            if scope not in parameters:
                parameters[scope] = ridge_fit(rows, registered.ridge_alpha)
            value = ridge_predict(parameters[scope], numeric_features(frozen.evidence, symbol, arm == 'BF', registered.comparison == 'macro'))
            grade = 1 + sum(value > t for t in registered.grade_thresholds)
        cards.append(ratings.Rated(id=symbol, name=name, scope=scope, grade=grade, previous=None,
            reasons=['冻结价格方向基线' if arm == 'A' else '仅用截止时刻已到期标签拟合的正则化模型'], falsifier='到期实际目标收益方向与预测相反。'))
    edition = ratings.Edition(model_version=registered.model_version, model='price-sign/1.0' if arm == 'A' else RIDGE_VERSION,
        slot='query', published_at=datetime.now(timezone.utc), source_session=frozen.evidence['source_session'], horizon=20,
        cards=cards, evidence={'prices': frozen.evidence['prices'], 'input_sha256': frozen.sha256})
    return ExperimentArm(arm=arm, status='complete' if len(cards) == len(frozen.targets) else 'partial' if cards else 'insufficient_training_data',
        edition=edition, training_dates=len(dates), training_revisions=sorted(revisions), parameters=parameters)


def resource_key(spec):
    return VERSION + '/' + spec.experiment_id + '/' + spec.bucket


def publish(spec, *, progress=None):
    from .macro_commentary import load_agent, capture_calls
    from .macro_regime import KEY, Regime
    registered = plan(spec.experiment_id)
    notify = progress or (lambda *args: None)
    now = datetime.now(timezone.utc)
    check_plan(registered,now)
    agent = load_agent()
    isolated=registered.runner=='codex-isolated'
    if isolated!=(agent.model=='codex-current'):
        raise ValueError('当前执行方式与实验登记不符。')
    if isolated:
        agent=agent.model_copy(update={'model':registered.ai_model})
    if agent.model != registered.ai_model:
        raise ValueError('AI 模型与登记方案不符，请登记新实验')
    def build():
        notify('snapshot', 10, '冻结所有对照组共用的真实输入')
        def prepare():
            snapshot = latest_resource(KEY, Regime)
            targets, evidence, _ = ratings.prepare_evidence(snapshot,requested_symbols=registered.symbols)
            if registered.comparison=='public':
                from .public_finance import experimental_inputs
                evidence['public_finance']=experimental_inputs(datetime.now(timezone.utc))
            cutoff = datetime.now(timezone.utc)
            evidence['as_of'] = cutoff.isoformat()
            return FrozenInput(cutoff=cutoff, targets=targets, evidence=evidence, sha256=digest({'targets': targets, 'evidence': evidence})).model_dump(mode='json')
        frozen = FrozenInput.model_validate(read_resource('experiment-input:'+digest([spec.experiment_id, spec.bucket]), prepare, FrozenInput, None))
        arms = []
        selection={'macro':('A','B','C','D'),'news':ARMS,'public':('C','D')}[registered.comparison]
        for index, arm in enumerate(selection):
            notify('ai' if arm in ('C', 'D') else 'validation', 20+index*13, '模型对照 '+arm)
            def run_arm():
                started = monotonic()
                calls=[]
                try:
                    if registered.comparison=='public' and not frozen.evidence.get('public_finance'):
                        result=ExperimentArm(arm=arm,status='insufficient_data',error='截止时刻无有效公开观测')
                    elif arm not in ('C', 'D'):
                        result = baseline_arm(arm, frozen, registered)
                    elif isolated:
                        from .codex_experiment import request_for
                        edition=ratings.infer(frozen.targets,arm_evidence(frozen.evidence,arm,registered.comparison,compact_company=True),
                                              agent=agent,request=request_for(calls))
                        result=ExperimentArm(arm=arm,status='complete',edition=ratings.Edition.model_validate(edition),calls=calls)
                    else:
                        with capture_calls() as calls:
                            edition = ratings.infer(frozen.targets, arm_evidence(frozen.evidence, arm, registered.comparison), agent=agent,archive=True)
                        result = ExperimentArm(arm=arm, status='complete', edition=ratings.Edition.model_validate(edition), calls=calls)
                    result.elapsed_seconds = monotonic()-started
                    return result.model_dump(mode='json')
                except Exception as exc:
                    reason=str(exc)[:220] if isinstance(exc,ResourceUnavailable) else type(exc).__name__
                    return ExperimentArm(arm=arm, status='failed', elapsed_seconds=monotonic()-started,calls=calls,
                        error='对照组执行失败：'+reason).model_dump(mode='json')
            signature=[spec.experiment_id, frozen.sha256, arm, plan_payload(registered)]
            if arm in ('B','BF'):signature.append(RIDGE_VERSION)
            key = 'experiment-arm:'+digest(signature)
            arms.append(ExperimentArm.model_validate(read_resource(key, run_arm, ExperimentArm, None)))
        generated = datetime.now(timezone.utc)
        # All arms share an entry AFTER every result is actually available.
        for arm in arms:
            if arm.edition and not isolated:
                arm.edition.published_at = generated
        return ExperimentRun(experiment_id=spec.experiment_id, plan_sha256=digest(plan_payload(registered)),
            input=frozen, generated_at=generated, common_entry=rating_review.first_entry(generated, generated), arms=arms).model_dump(mode='json')
    raw=read_resource(resource_key(spec), build, ExperimentRun, None)
    refresh_evaluation(spec.through)
    return raw


def refresh_evaluation(through):
    from .validation_models import ClosingSeries
    closes={}
    codes={'SPY.US'}|{symbol for registered in plans() for symbol in registered.symbols if symbol!=ratings.MARKET}
    for symbol in sorted(codes):
        try:
            saved=latest_resource('event-prices:v1:'+symbol+':'+str(through),ClosingSeries)
            closes[symbol]=ClosingSeries.model_validate(saved).closes
        except ResourceUnavailable:pass
    return evaluate(through,closes)


def continuation_policy():
    from .analysis_control import settings
    key=POLICY_KEY.replace(PROTOCOL,CODEX_MACRO_PROTOCOL) if settings().mode=='codex' else POLICY_KEY
    try:return latest_resource(key,ContinuationPolicy)
    except ResourceUnavailable:return None


def evaluate(through, closes):
    from .experiment_scoring import frozen_entries, score_pair, outcome_reader
    registered = plans()
    outcome = outcome_reader(through, closes)
    summaries, details = [], []
    now=datetime.now(timezone.utc)
    current_entry=rating_review.first_entry(now,now)
    for experiment in registered:
        runs = _resources(VERSION+'/'+experiment.id+'/', ExperimentRun, with_id=True)
        entries, summary, recent = frozen_entries(experiment, runs, digest(plan_payload(experiment)))
        details.extend(recent)
        comparisons = {'macro':[('D','C'),('B','A')], 'news':[('D','C'),('B','A'),('C','BF')],
                       'public':[('D','C')]}[experiment.comparison]
        if experiment.runner=='codex-isolated':comparisons.extend([('C','A'),('D','A')])
        active_protocol = experiment.protocol == protocol_for(experiment)
        accepts_forecasts = active_protocol and experiment.model_version==ratings.VERSION
        pairs = {left+'-'+right:score_pair(experiment,left,right,entries,through,outcome,paired_date_interval,accepts_forecasts)
                 for left,right in comparisons}
        primary = pairs['D-C']
        finished = through >= ratings.calendar().session_offset(experiment.end, experiment.primary_horizon).date()
        status = 'version_retired' if experiment.model_version!=ratings.VERSION else 'protocol_retired' if not active_protocol else 'collecting' if not finished else 'insufficient_samples' if primary['dates'] < experiment.minimum_dates else 'candidate_for_independent_confirmation' if primary['ci95'] and primary['ci95'][0] > 0 else 'no_clear_improvement'
        if experiment.model_version==ratings.VERSION and active_protocol and current_entry<experiment.start:status='scheduled'
        elif experiment.model_version==ratings.VERSION and active_protocol and current_entry>experiment.end and not finished:status='awaiting_outcomes'
        try:check_plan(experiment,now);can_run=True
        except ValueError:can_run=False
        summaries.append({**summary,'id':experiment.id,'status':status,'can_run':can_run,'pairs':pairs,
                          'model_version':experiment.model_version,'comparison':experiment.comparison,
                          'cohort':'development' if not active_protocol else 'prospective'})
    expected={'SPY.US'}|{symbol for registered_plan in registered for symbol in registered_plan.symbols if symbol!=ratings.MARKET}
    board = ExperimentBoard(generated_at=now, through=through, plans=registered, summaries=summaries, runs=details,
        scoring_version=SCORING,continuation_policy=continuation_policy(),
        covered_price_symbols=sorted(closes),gaps=[symbol+' 结果行情尚未存档' for symbol in sorted(expected-set(closes))],
        limitations=['新闻协议：C/D只差结构化新闻。宏观协议：两组均去除公司新闻、共享原始发布版本与日历，D额外提供领先多因子；按各自协议独立统计。',
                     '公开数据协议中 C/D 共享基础宏观证据，D 另见截止时已取得的公开数据并引用实际采用的一项。不同协议独立计分。',
                     '宏观统计模型只训练含真实冻结因子的到期记录，不用当前宏观值回填过去；C-BF属于方法对照，不能将差异全部归因于AI。',
                     '同一入组日按实际可见时间选最后一整次冻结运行。只有同次运行两组均给出方向、目标到期且收益非零，才计入命中率差。',
                     '主要比较为 D-C，其他比较为诊断；晋级只产生独立确认候选，所有尝试继续保留。'])
    from .resource_store import save_report
    return save_report(LATEST,board.model_dump(mode='json'),ExperimentBoard,only_changes=True)


def paired_date_interval(grouped, samples=1000, block=20):
    from .research_validation import date_block_interval
    interval=date_block_interval(grouped,minimum_dates=1,samples=samples,block=block,date_weighted=True)
    return list(interval) if interval is not None else None


def latest():
    return latest_resource(LATEST, ExperimentBoard)
