"""Issued state forecasts, matured outcomes and frozen temporal calibration."""
from datetime import date, datetime, timezone
from math import exp, log, sqrt
from statistics import mean

from pydantic import AwareDatetime, Field, model_validator

from .event_models import Contract
from .event_store import digest
from .market_state import STATES, VERSION as STATE_VERSION, state_for, brier
from .ratings import calendar
from .resource_store import read_resource, latest_resource, ResourceUnavailable
from .research_db import connect_from_env
from .price_windows import change

PREFIX = 'state-forecast/1.0/'
LATEST = 'state-probability:latest'


class Forecast(Contract):
    model_version: str
    issued_at: AwareDatetime
    origin: date
    due: date
    training_through: date
    input_sha256: str
    source_revision: int
    probabilities: dict[str, float]
    unconditional: dict[str, float]
    current_state: str
    calibrated_probabilities: dict[str,float] | None = None
    calibrator_sha256: str | None = None
    calibration_fit_end: date | None = None

    @model_validator(mode='after')
    def probabilities_valid(self):
        for values in (self.probabilities, self.unconditional, *([self.calibrated_probabilities] if self.calibrated_probabilities is not None else [])):
            if set(values) != set(STATES) or any(not 0 <= p <= 1 for p in values.values()) or abs(sum(values.values())-1) > .0001:
                raise ValueError('四状态概率必须完整且合计为一')
        if self.current_state not in STATES or self.training_through > self.origin or self.due <= self.origin:
            raise ValueError('预测状态或训练时点无效')
        if self.calibrated_probabilities is not None and (not self.calibrator_sha256 or not self.calibration_fit_end or self.origin<=self.calibration_fit_end):
            raise ValueError('校准概率只能在已冻结拟合期之后发出')
        return self


class CalibrationPlan(Contract):
    version: str = 'state-calibration/1.0'
    activated_at: AwareDatetime
    model_version: str
    calibration_end: date
    evaluation_end: date
    minimum_dates: int = 30
    temperatures: tuple[float, ...] = (.5, .75, 1, 1.5, 2, 3)
    primary_metric: str = 'paired_multiclass_log_loss'


class Calibrator(Contract):
    model_version: str
    plan_version: str
    fitted_at: AwareDatetime
    fit_end: date
    temperature: float
    fit_dates: int
    training_ids: list[str]


class ProbabilityBoard(Contract):
    schema_version: str = 'state-probability/1.0'
    generated_at: AwareDatetime
    through: date
    plan: CalibrationPlan
    issued: int
    matured: int
    pending: int
    missing: int
    origin_dates: int
    scores: dict[str, dict[str, float | int | None]]
    reliability: list[dict]
    calibrator: Calibrator | None
    calibration_status: str
    limitations: list[str]
    probability_up: None = None
    validated_predictive_edge: bool = False


def register_plan(now=None, version=STATE_VERSION):
    now = now or datetime.now(timezone.utc)
    origin = calendar().date_to_session(now.date(), direction='next').date()
    def build():
        return CalibrationPlan(activated_at=now, model_version=version,
            calibration_end=calendar().session_offset(origin, 60).date(),
            evaluation_end=calendar().session_offset(origin, 125).date()).model_dump(mode='json')
    return CalibrationPlan.model_validate(read_resource('state-calibration-plan:' + version, build, CalibrationPlan, None))


def archive(assessment, revision):
    state = assessment.get('market_state')
    if not state or not state.get('unconditional_next_5d'):
        return None
    now = datetime.now(timezone.utc)
    origin = date.fromisoformat(state['through'])
    from .research_validation import latest_closed
    if origin!=latest_closed(now):
        return None
    due = calendar().session_offset(origin, 5).date()
    if calendar().session_close(due) <= now:
        return None
    plan = register_plan(now, state['model_version'])
    # One issued vector per model, origin and immutable input; polling never
    # manufactures repeated forecasts with the same information.
    calibration=None
    try:
        candidate=Calibrator.model_validate(latest_resource('state-calibrator:'+plan.model_version+':'+plan.version,Calibrator))
        if origin>candidate.fit_end and now>=candidate.fitted_at:calibration=candidate
    except ResourceUnavailable:pass
    signature = digest({'state':{k: state[k] for k in ('model_version', 'through', 'next_5d_state', 'unconditional_next_5d', 'state')},
                        'calibrator':calibration.model_dump(mode='json') if calibration else None})
    key = PREFIX + signature
    return read_resource(key, lambda: Forecast(model_version=state['model_version'], issued_at=now, origin=origin,
        due=due, training_through=origin, input_sha256=signature, source_revision=revision,
        probabilities={v['state']: v['probability'] for v in state['next_5d_state']},
        unconditional=state['unconditional_next_5d'], current_state=state['state'],
        calibrated_probabilities=temperature_scale({v['state']:v['probability'] for v in state['next_5d_state']},calibration.temperature) if calibration else None,
        calibrator_sha256=digest(calibration.model_dump(mode='json')) if calibration else None,
        calibration_fit_end=calibration.fit_end if calibration else None).model_dump(mode='json'), Forecast, None)


def forecasts(through):
    from hashlib import sha256
    with connect_from_env() as conn, conn.cursor() as cur:
        cur.execute('SELECT id,payload_sha256,payload_json,first_seen_at_utc FROM msr_v1_resource WHERE resource_key LIKE %s ORDER BY id', (PREFIX+'%',))
        rows = []
        for identity, fingerprint, payload, seen in cur.fetchall():
            if sha256(payload.encode()).hexdigest() != fingerprint:
                raise ResourceUnavailable('概率档案校验失败')
            forecast = Forecast.model_validate_json(payload)
            # Imported records cannot acquire a fictitious historical issue time.
            forecast.issued_at = max(forecast.issued_at, seen.replace(tzinfo=timezone.utc))
            rows.append((str(identity), forecast))
    return rows


def resolve(rows, closes, through):
    results, missing, pending = [], 0, 0
    for identity, forecast in rows:
        if forecast.due > through:
            pending += 1; continue
        if forecast.issued_at >= calendar().session_close(forecast.due):
            missing += 1; continue
        start = calendar().session_offset(forecast.due, -20).date()
        days = list(calendar().sessions_in_range(start, forecast.due).date)
        if any(d not in closes for d in days):
            missing += 1; continue
        actual = state_for(change(closes, days[-6], days[-1]), change(closes, days[0], days[-1]))
        results.append((identity, forecast, actual))
    # Multiple input revisions on one origin are one comparison unit. The latest
    # genuinely issued vector is selected; raw forecasts are never deleted.
    result = {(f.model_version, f.origin): (identity, f, actual) for identity, f, actual in sorted(results, key=lambda row: row[1].issued_at)}
    return list(result.values()), missing, pending


def temperature_scale(values, temperature):
    scaled = {s: exp(log(max(values[s], 1e-15))/temperature) for s in STATES}
    total = sum(scaled.values())
    return {s: p/total for s, p in scaled.items()}


def log_loss(values, actual):
    return -log(max(1e-15, min(1, values[actual])))


def fit_calibrator(rows, plan, now=None):
    selected = [(identity, forecast, actual) for identity, forecast, actual in rows if
                forecast.issued_at >= plan.activated_at and forecast.model_version == plan.model_version and forecast.due <= plan.calibration_end]
    dates = {f.origin for _, f, _ in selected}
    if len(dates) < plan.minimum_dates:
        return None
    temperature = min(plan.temperatures, key=lambda t: mean(log_loss(temperature_scale(f.probabilities, t), actual) for _, f, actual in selected))
    return Calibrator(model_version=plan.model_version, plan_version=plan.version, fitted_at=now or datetime.now(timezone.utc),
                      fit_end=plan.calibration_end, temperature=temperature, fit_dates=len(dates), training_ids=[i for i, _, _ in selected])


def scores(rows, vector):
    if not rows:
        return {'samples': 0, 'brier': None, 'log_loss': None}
    return {'samples': len(rows), 'brier': mean(brier(vector(f), actual) for _, f, actual in rows),
            'log_loss': mean(log_loss(vector(f), actual) for _, f, actual in rows)}


def reliability(rows, vector=lambda f: f.probabilities):
    bins = []
    for state in STATES:
        for index in range(10):
            values = [(vector(f)[state], actual == state) for _, f, actual in rows if min(9, int(vector(f)[state]*10)) == index]
            if not values:
                continue
            n, hits = len(values), sum(v[1] for v in values)
            p, z = hits/n, 1.959963984540054
            middle = (p+z*z/(2*n))/(1+z*z/n)
            half = z*sqrt(p*(1-p)/n+z*z/(4*n*n))/(1+z*z/n)
            bins.append(dict(state=state, bin=index, predicted=mean(v[0] for v in values), observed=p, samples=n,
                             descriptive_wilson95=[max(0, middle-half), min(1, middle+half)]))
    return bins


def publish(through, closes):
    plan = register_plan()
    all_rows = [(i, f) for i, f in forecasts(through) if f.model_version == plan.model_version and f.issued_at >= plan.activated_at]
    resolved, missing, pending = resolve(all_rows, closes, through)
    fitted = None
    status = '等待独立校准段到期'
    if through >= plan.calibration_end:
        key = 'state-calibrator:' + plan.model_version + ':' + plan.version
        candidate = fit_calibrator(resolved, plan)
        if candidate:
            fitted = Calibrator.model_validate(read_resource(key, lambda: candidate.model_dump(mode='json'), Calibrator, None))
            status = '已冻结校准器，独立验证中' if through < plan.evaluation_end else '独立验证期已结束'
        else:
            status = '校准段样本不足，保持原始概率'
    evaluation = [(i, f, actual) for i, f, actual in resolved if f.origin > plan.calibration_end and f.due <= plan.evaluation_end
                  and f.calibrated_probabilities is not None and (fitted is None or f.issued_at>=fitted.fitted_at)]
    report_scores = {'raw': scores(resolved, lambda f: f.probabilities),
                     'unconditional': scores(resolved, lambda f: f.unconditional),
                     'persistence': scores(resolved, lambda f: {s: float(s == f.current_state) for s in STATES})}
    if fitted:
        report_scores['evaluation_raw'] = scores(evaluation, lambda f: f.probabilities)
        report_scores['evaluation_calibrated'] = scores(evaluation, lambda f: f.calibrated_probabilities)
    board = ProbabilityBoard(generated_at=datetime.now(timezone.utc), through=through, plan=plan,
        issued=len(all_rows), matured=len(resolved), pending=pending, missing=missing,
        origin_dates=len({f.origin for _, f, _ in resolved}), scores=report_scores,
        reliability=reliability(resolved), calibrator=fitted, calibration_status=status,
        limitations=['五日目标可能重叠，日期数量不等于独立样本量；分箱 Wilson 区间仅作描述。',
                     '价格状态概率与五档评级使用不同目标，不输出个股上涨概率。',
                     '训练及校准样本只能来自已经到期的预测；历史重算不进入真实概率档案。'])
    from .resource_store import save_report
    return save_report(LATEST,board.model_dump(mode='json'),ProbabilityBoard)


def latest():
    return latest_resource(LATEST, ProbabilityBoard)
