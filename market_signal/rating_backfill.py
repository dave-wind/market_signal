"""Retrospective Codex ratings from expired market handoffs. Never publish a live Edition."""

import json
from datetime import UTC, date, datetime
from hashlib import sha256
from typing import Literal

from pydantic import AwareDatetime, Field
from pymysql.cursors import DictCursor

from . import analysis_control, codex_experiment, price_quality, ratings
from .evidence_contract import Contract
from .market_context import NY
from .resource_store import (
    ResourceNotFound,
    ResourceUnavailable,
    committed_resource,
    read_resource,
)

VERSION = 'rating-backfill/1.0'
ACTIVATION = 'rating-backfill-auto/1.0:activation'
SLOTS = {'pre': '盘前', 'query': '按需', 'close': '收盘'}
INSTRUCTIONS = (
    '这是超时后的历史补研，只看下列原始冻结包。站在 evidence.as_of 时点判断，禁止引用后续事实、工具、记忆或网络。'
    '保留原数据日期。报价以其 session 为准，缺项不得填补。若金融条件 metrics 为空，'
    '明确说明缺失，不编造 cross. 编号。每个标的给出两条依据，每条不超过70字，反证不超过50字。'
    '仅输出原契约要求的 JSON，不包含代码块。\n'
)


class Activation(Contract):
    started_at: AwareDatetime


class InvalidOutput(ResourceUnavailable):
    """The model answered twice but did not satisfy the frozen contract."""


class Task(Contract):
    kind: Literal['rating-backfill'] = 'rating-backfill'
    day: date
    period: ratings.Slot
    source_job_id: str = Field(pattern='^[a-f0-9]{32}$')
    source_revision: int = Field(gt=0)
    automatic: bool = False


class Audit(Contract):
    revision: int
    through: date
    sessions: int
    checked: int
    review: list[str]
    gaps: list[str]


class Batch(Contract):
    request_id: str
    model: str
    generated_at: AwareDatetime
    cards: list[ratings.Verdict]


class Report(Contract):
    kind: Literal['retrospective_backfill'] = 'retrospective_backfill'
    eligible_for_live_scorecard: Literal[False] = False
    probability_up: None = None
    task: Task
    source_version: str
    frozen_at: AwareDatetime
    evidence_as_of: AwareDatetime
    generated_at: AwareDatetime
    model: str
    request_ids: list[str]
    audit: Audit
    cards: list[ratings.Rated]


def key(task):
    return f'{VERSION}/{task.day}/{task.period}/{task.source_revision}'


def _choose(day, period, originals, published, now):
    """Ignore clock-only retries. Take the first actual packet, never cherry-pick a later price."""
    from . import research_jobs as jobs
    from .manual_analysis import PREFIX

    rows = [j for j in originals if j.slot == period]
    if period in published or any(j.status == 'succeeded' for j in rows):
        return 'published', None
    if any(j.status in jobs.ACTIVE for j in rows):
        return 'pending', None
    if day == now.astimezone(NY).date() and ratings.scheduled_slot(now) == period:
        return 'pending', None
    for j in sorted(rows, key=lambda x: x.created_at):
        if (
            j.status == 'failed'
            and j.error_code == 'manual_expired'
            and j.result_revision
            and j.result_key == PREFIX + j.id
        ):
            return 'available', Task(
                day=day, period=period, source_job_id=j.id, source_revision=j.result_revision
            )
    return 'missing', None


def board(day=None, *, reports=True):
    """Read only. Job dates in this view are NY dates of the original rating requests."""
    from . import research_jobs as jobs
    from . import research_validation

    now = datetime.now(UTC)
    today = now.astimezone(NY).date()
    if day is not None and not date(2001, 1, 1) <= day <= today:
        raise jobs.JobWindowExpired('请选择已到达的纽约日期。')
    version = analysis_control.version('codex')
    with jobs.database() as conn, conn.cursor(DictCursor) as cur:
        recent = []
        if reports or day is None:
            cur.execute(
                'SELECT DISTINCT request_day FROM msr_v1_analysis_job WHERE symbol=%s AND model_version=%s '
                "AND task_json IS NULL AND status='failed' AND error_code='manual_expired' "
                'AND result_revision IS NOT NULL ORDER BY request_day DESC LIMIT 30',
                (ratings.MARKET, version),
            )
            recent = [row['request_day'] for row in cur.fetchall()]
        if day is None:
            day = recent[0] if recent else research_validation.latest_closed(now)
        cur.execute(
            'SELECT * FROM msr_v1_analysis_job WHERE symbol=%s AND model_version=%s '
            'AND request_day=%s AND task_json IS NULL ORDER BY create_time',
            (ratings.MARKET, version, day),
        )
        originals = [jobs._job(row) for row in cur.fetchall()]
        cur.execute(
            'SELECT DISTINCT p.slot FROM msr_v1_rating_publication p JOIN msr_v1_rating_card c '
            'ON p.resource_revision=c.resource_revision WHERE p.research_date=%s AND c.symbol=%s '
            'AND p.eligible=1 AND p.model_version=%s',
            (day, ratings.MARKET, version),
        )
        published = {row['slot'] for row in cur.fetchall()}
        cur.execute(
            'SELECT * FROM msr_v1_analysis_job WHERE model_version=%s '
            "AND JSON_UNQUOTE(JSON_EXTRACT(task_json,'$.day'))=%s ORDER BY create_time",
            (VERSION, day.isoformat()),
        )
        saved = {}
        for row in cur.fetchall():
            job = jobs._job(row)
            saved[job.task.period] = job
    items = []
    for period, label in SLOTS.items():
        source_state, task = _choose(day, period, originals, published, now)
        state = source_state
        job = saved.get(period)
        report = None
        if job:
            task = job.task
            state = source_state if job.status == 'failed' and source_state != 'available' else job.status
            if reports and state == 'succeeded':
                report = result(job)
        items.append(
            {
                'period': period,
                'label': label,
                'state': state,
                'source_state': source_state,
                'source_revision': task.source_revision if task else None,
                'task': task,
                'job': job,
                'report': report,
                'verification': verification(report) if report else None,
            }
        )
    data = {'day': day, 'recent': recent, 'items': items}
    if reports and automatic_enabled():
        try:
            data['automatic_since'] = committed_resource(ACTIVATION, Activation)[2]['started_at']
        except ResourceNotFound:
            data['automatic_since'] = None
    return data


def automatic_enabled():
    cfg = analysis_control.settings()
    return (
        cfg.mode == 'codex'
        and bool(cfg.codex_thread)
        and ratings.VERSION == analysis_control.version('codex')
    )


def source_state(spec):
    """A live retry may have finished while the historical worker was offline."""
    rows = board(spec.day, reports=False)['items']
    return next(x['source_state'] for x in rows if x['period'] == spec.period)


def enqueue(day, period, *, retry=False, automatic=False):
    from . import research_jobs as jobs

    row = next(x for x in board(day, reports=False)['items'] if x['period'] == period)
    old = row['job']
    if old and (old.status != 'failed' or not retry):
        return old
    source = row.get('source_state', row['state'])
    if source != 'available':
        if automatic:
            return None
        raise ValueError(
            {
                'published': '该场次已有正式研判。',
                'pending': '原任务或正式窗口尚未结束。',
                'missing': '未找到可补录的超时冻结包。',
            }[source]
        )
    analysis_control.require_codex()
    if not analysis_control.settings().codex_thread:
        raise ValueError('请先绑定本机 Codex。')
    spec = row['task'].model_copy(update={'automatic': automatic})
    request_key = sha256(f'{VERSION}/{day}/{period}'.encode()).hexdigest()
    return jobs._admit(
        ratings.MARKET, 'query', VERSION, request_key, task=spec, retry_of=old.id if old else None
    )


def _outstanding(since):
    """Only genuinely frozen expirations since activation, including after a long restart."""
    from . import research_jobs as jobs
    from .manual_analysis import PREFIX

    with jobs.database() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT DISTINCT j.request_day,j.slot FROM msr_v1_analysis_job j '
            'JOIN msr_v1_resource r ON r.id=j.result_revision AND r.resource_key=j.result_key '
            'WHERE j.symbol=%s AND j.model_version=%s AND j.task_json IS NULL '
            "AND j.status='failed' AND j.error_code='manual_expired' AND j.finished_at>=%s "
            'AND j.result_key=CONCAT(%s,j.job_id) '
            'AND r.first_seen_at_utc<=UTC_TIMESTAMP(6)-INTERVAL 15 MINUTE '
            'AND NOT EXISTS (SELECT 1 FROM msr_v1_analysis_job b '
            "WHERE b.request_key=SHA2(CONCAT(%s,'/',j.request_day,'/',j.slot),256)) "
            'AND NOT EXISTS (SELECT 1 FROM msr_v1_analysis_job live '
            'WHERE live.symbol=j.symbol AND live.model_version=j.model_version AND live.task_json IS NULL '
            "AND live.request_day=j.request_day AND live.slot=j.slot AND live.status<>'failed') "
            'ORDER BY j.request_day DESC,j.slot',
            (
                ratings.MARKET,
                analysis_control.version('codex'),
                since.astimezone(UTC).replace(tzinfo=None),
                PREFIX,
                VERSION,
            ),
        )
        return cur.fetchall()


def tick(now):
    """Admit at most one new slot per tick. Existing attempts are owned by the durable queue."""
    if not automatic_enabled():
        return
    activation = read_resource(
        ACTIVATION, lambda: Activation(started_at=now).model_dump(mode='json'), Activation, None
    )
    since = Activation.model_validate(activation).started_at
    for day, period in _outstanding(since):
        if day == now.astimezone(NY).date() and ratings.scheduled_slot(now) == period:
            continue
        job = enqueue(day, period, automatic=True)
        if job:
            return job


def original(spec):
    from . import manual_analysis as manual
    from . import research_jobs as jobs

    j = jobs.get_job(spec.source_job_id)
    if (
        j.request_day != spec.day
        or j.slot != spec.period
        or j.task is not None
        or j.symbol != ratings.MARKET
        or j.status != 'failed'
        or j.error_code != 'manual_expired'
        or j.model_version != analysis_control.version('codex')
        or j.result_key != manual.PREFIX + j.id
        or j.result_revision != spec.source_revision
    ):
        raise ValueError('原任务状态或冻结版本不符。')
    h = manual.Handoff.model_validate(
        committed_resource(j.result_key, manual.Handoff, j.result_revision)[2]
    )
    if (
        h.id != j.id
        or h.model_version != j.model_version
        or h.created_at.astimezone(NY).date() != spec.day
    ):
        raise ValueError('原始任务与资料不一致。')
    if not h.created_at < h.expires_at <= datetime.now(UTC):
        raise ValueError('原冻结包尚未过期。')
    # Regenerate the batch contracts without inference or data collection. This checks the
    # exact prompt, packet hashes, target partition and the shared/per-batch evidence merge.
    requests = [
        {**r, 'packet': {**r['packet'], 'evidence': {**h.shared_evidence, **r['packet']['evidence']}}}
        for r in h.requests
    ]
    expected = ratings.infer(
        h.targets,
        h.evidence,
        j.slot,
        previous=h.previous,
        agent=ratings.Agent(model='codex-current'),
        export=True,
        plain_language=h.plain_language,
    )
    if not requests or requests != expected or ratings.MARKET not in h.targets:
        raise ValueError('原始批次与冻结契约不一致。')
    session = date.fromisoformat(h.evidence['source_session'])
    if (j.slot == 'close' and session != spec.day) or (j.slot == 'pre' and session >= spec.day):
        raise ValueError('日线截止日与原场次不一致。')
    return h, requests


def audit(evidence, frozen_at):
    """Recompute only from the original, pinned dual-price board, never from revised quotes."""
    stamp = datetime.fromisoformat
    as_of = stamp(evidence['as_of'])
    through = date.fromisoformat(evidence['source_session'])
    quality = evidence.get('price_quality_revision')
    if not quality or as_of > frozen_at or through > as_of.astimezone(NY).date():
        raise ValueError('原日线核验版本或证据时间不符。')
    revision, _, raw = price_quality.read_board(through, quality)
    q = price_quality.Board.model_validate(raw)
    cal = ratings.calendar()
    if not cal.is_session(through):
        raise ValueError('日线截止日不是交易日。')
    expected = list(cal.sessions_in_range(cal.session_offset(through, -63), through).date)
    if (
        q.through != through
        or len(q.sessions) != 64
        or q.sessions[-1] != through
        or q.generated_at > as_of
        or expected != q.sessions
    ):
        raise ValueError('原日线窗口或核验时间不符。')
    gaps = []
    prices = evidence['prices']
    verified = {}
    review = []
    for symbol, p in prices.items():
        if not p:
            gaps.append(symbol + ' 缺日线')
            continue
        check = q.checks.get(symbol)
        if not check or check.blocked_days or set(check.blocked_edges).intersection(q.sessions[1:]):
            raise ValueError('日线缺失或复权存在争议，补录已停止。')
        if check.status() != 'clean':
            review.append(symbol)
        obs = ratings.price_features({d: v[1] for d, v in check.pairs.items()}, q.sessions)
        if not obs or any(p.get(k) != v for k, v in obs.items()):
            raise ValueError('原始日线不足或收益与冻结包不符，补录已停止。')
        verified[symbol] = obs
    if 'SPY.US' not in verified:
        raise ValueError('缺少基准日线。')
    for symbol, obs in verified.items():
        p = prices[symbol]
        for peer, prefix in [('SPY.US', 'excess'), (p.get('peer'), 'vs_peer')]:
            for n in (20, 63):
                field = f'return_{n}d'
                if p.get(f'{prefix}_{n}d_pp') is not None and peer not in verified:
                    raise ValueError('无法验证冻结对照标的。')
                if (
                    peer
                    and peer in verified
                    and p.get(f'{prefix}_{n}d_pp') != round(obs[field] - verified[peer][field], 3)
                ):
                    raise ValueError('冻结相对收益与原核验日线不符。')
    macro = evidence.get('macro_assessment') or {}
    conditions = macro.get('financial_conditions') or {}
    if not conditions.get('metrics'):
        gaps.append('跨资产数据缺失')
    elif conditions.get('status') != 'available':
        gaps.append('跨资产数据不全')
    if (macro.get('policy_expectations') or {}).get('status') != 'available':
        gaps.append('政策预期缺失')
    if any('ISM' in g for g in macro.get('gaps', [])):
        gaps.append('ISM 刷新不全，仅有存档值')
    if any(
        x.get('stale') or x['status'] == 'last_known'
        for x in evidence.get('crypto_market', {}).get('assets', [])
    ):
        gaps.append('加密现货过期')
    quotes = list(evidence.get('current_session', {}).values())
    if quotes and all(x.get('session') == 'pre_market' for x in quotes):
        gaps.append('分时仅有盘前报价')
    stamps = [x['available_at'] for x in evidence.get('structured_events', [])]
    stamps.extend(x['as_of'] for x in quotes)
    stamps.extend(x['observed_at'] for x in evidence.get('fundamentals', {}).values())
    stamps.extend(x['as_of'] for x in (macro, evidence.get('macro_factors') or {}) if x.get('as_of'))
    stamps.extend(x['as_of'] for x in evidence.get('macro', []) if x.get('as_of'))
    stamps.extend(x['available_at'] for x in macro.get('indicators', []) if x.get('available_at'))
    for x in evidence.get('crypto_market', {}).get('assets', []):
        stamps.extend(t for t in [x.get('generated_at'), (x.get('quote') or {}).get('as_of')] if t)
    if any(stamp(t) > as_of for t in stamps):
        raise ValueError('发现晚于冻结时点的资料。')
    return Audit(
        revision=revision,
        through=through,
        sessions=len(q.sessions),
        checked=len(verified),
        review=review,
        gaps=gaps,
    )


def verification(report):
    """Display-only comparison. No later observation is passed to the replay or saved over it."""
    from .manual_analysis import PREFIX, Handoff

    spec = report.task
    day = report.audit.through
    try:
        raw = committed_resource(PREFIX + spec.source_job_id, Handoff, spec.source_revision)[2]
        data = raw['evidence']
        if raw['id'] != spec.source_job_id or data['price_quality_revision'] != report.audit.revision:
            raise ValueError('原始资料与核验版本不一致。')
        pinned = price_quality.read_board(day, report.audit.revision)[2]
        revision, _, latest = price_quality.read_board(day)
        return compare(data, pinned, latest, revision)
    except (LookupError, ValueError, ResourceUnavailable):
        return {'status': 'unavailable', 'message': '暂时无法比对日线存档，保留补录时的核验记录。'}


def compare(data, pinned, latest, revision):
    """Compare like-for-like closes and the original forward series, including prior bars."""
    newest = price_quality.Board.model_validate(latest)
    if (
        newest.through != date.fromisoformat(data['source_session'])
        or latest['sessions'] != pinned['sessions']
    ):
        raise ValueError('日线窗口不一致。')
    duplicates = {}
    original_review = []
    changed = []
    review = []
    observations = {}
    for code, price in data['prices'].items():
        if not price:
            continue
        original = pinned['checks'][code]['pairs']
        if price_quality.PriceCheck.model_validate(pinned['checks'][code]).status() != 'clean':
            original_review.append(code)
        counts = [a['checks'].get(code, {}).get('duplicates', 0) for a in (pinned, latest)]
        if any(counts):
            duplicates[code] = counts
        check = newest.checks.get(code)
        if not check or check.status() != 'clean' or check.blocked_edges or check.blocked_days:
            review.append(code)
        if check and latest['checks'][code]['pairs'] != original:
            changed.append(code)
        raw, forward = original[data['source_session']]
        observations[code] = {
            'raw_close': raw,
            'forward_close': forward,
            'return_20d': price['return_20d'],
            'return_63d': price['return_63d'],
            'drawdown_63d': price['drawdown_63d'],
            'quote': data.get('current_session', {}).get(code),
            'company_as_of': data.get('fundamentals', {}).get(code, {}).get('observed_at'),
        }
    return {
        'status': 'review' if (changed or review) else 'matched',
        'revision': revision,
        'checked_at': newest.generated_at,
        'changed': changed,
        'original_review': original_review,
        'review': review,
        'duplicates': duplicates,
        'observations': observations,
    }


def _check(req, raw):
    packet = req['packet']
    batch = ratings.batch_contract(packet['targets'], packet['evidence']).model_validate(raw)
    for card in batch.cards:
        if (
            len(card.reasons) != 2
            or any(not t.strip() or len(t) > 70 for t in card.reasons)
            or not card.falsifier.strip()
            or len(card.falsifier) > 50
        ):
            raise ValueError('补录依据或反证长度不符合契约。')
    return batch.cards


def _ask(req, model):
    agent = ratings.Agent(model=model)
    prompt = INSTRUCTIONS + req['prompt']
    packet = json.dumps(req['packet'], ensure_ascii=False, sort_keys=True)
    receipts = []
    request = codex_experiment.request_for(receipts)
    for attempt in range(2):
        engine, content = request(agent, prompt, packet, req['max_tokens'])
        if engine != model:
            raise ValueError('补录中途模型改变。')
        try:
            cards = _check(req, json.loads(content))
            return Batch(
                request_id=req['id'], model=model, generated_at=datetime.now(UTC), cards=cards
            ).model_dump(mode='json')
        except ValueError:
            if attempt:
                raise InvalidOutput('补录输出未通过校验。') from None
            prompt += '\n请重新生成纯JSON，严格检查每批标的、引用和字数。只用原包允许的编号。'


def generate(spec, h, requests, quality, progress):
    """Each verified batch is immutable and resumable, even if a later model call fails."""
    model = codex_experiment.bound_model()
    cards = []
    sectors = ratings.sector_targets()
    for index, req in enumerate(requests):
        progress(
            'ai',
            10 + int(index * 80 / len(requests)),
            f'事后补研 · {spec.day} {SLOTS[spec.period]} · 批次 {index + 1}/{len(requests)}',
        )
        signature = sha256((INSTRUCTIONS + model + req['id']).encode()).hexdigest()
        saved = Batch.model_validate(
            read_resource(
                key(spec) + '/batch/' + signature, lambda req=req: _ask(req, model), Batch, None
            )
        )
        if (
            saved.request_id != req['id']
            or saved.model != model
            or not h.expires_at < saved.generated_at <= datetime.now(UTC)
        ):
            raise ValueError('补录批次来源或时间不符。')
        checked = _check(req, {'cards': [v.model_dump() for v in saved.cards]})
        for card in checked:
            scope = 'market' if card.id == ratings.MARKET else 'sector' if card.id in sectors else 'stock'
            if (scope != 'market' and not h.evidence['prices'].get(card.id)) or (
                scope == 'stock' and h.evidence.get('product_types', {}).get(card.id) != 'stock'
            ):
                card = ratings.Verdict(
                    id=card.id,
                    grade=None,
                    reasons=['原包日线或产品身份缺失。'],
                    falsifier='仅能参考原始时点的完整记录。',
                )
            cards.append(
                ratings.Rated(**card.model_dump(), name=h.targets[card.id], scope=scope, previous=None)
            )
    progress('persist', 95, '保存独立补录结果，不计入正式成绩')
    return Report(
        task=spec,
        source_version=h.model_version,
        frozen_at=h.created_at,
        evidence_as_of=datetime.fromisoformat(h.evidence['as_of']),
        generated_at=datetime.now(UTC),
        model=model,
        request_ids=[r['id'] for r in requests],
        audit=quality,
        cards=cards,
    ).model_dump(mode='json')


def result(job):
    spec = job.task
    if job.model_version != VERSION or job.result_key != key(spec) or not job.result_revision:
        raise ResourceUnavailable('补录结果与任务不对应。')
    report = Report.model_validate(committed_resource(job.result_key, Report, job.result_revision)[2])
    if report.task != spec or not report.evidence_as_of <= report.frozen_at < report.generated_at:
        raise ResourceUnavailable('补录来源或时钟不一致。')
    return report


def execute(claim):
    from . import research_jobs as jobs

    spec = claim.job.task
    if claim.job.model_version != VERSION:
        raise ValueError('补录协议已变更。')
    try:
        analysis_control.require_codex()
    except ValueError:
        jobs.fail(claim, 'backfill_mode', '补录仅使用绑定的 Codex，未切换其他模型。')
        return

    def progress(*args):
        jobs.progress(claim, *args)

    progress('prices', 7, '核对原始冻结批次、日线与复权版本')
    if spec.automatic:
        state = source_state(spec)
        if state == 'pending':
            jobs.fail(claim, 'backfill_pending', '原研判仍在执行，稍后重新核对。', retryable=True)
            return
        if state == 'published':
            jobs.fail(claim, 'backfill_covered', '同场已有正式研判，停止补录。')
            return
    try:
        h, requests = original(spec)
        quality = audit(h.evidence, h.created_at)
    except (ValueError, LookupError, ResourceNotFound):
        jobs.fail(claim, 'backfill_input', '原包、时点或日线核验不通过，未进行补录。')
        return
    try:
        read_resource(key(spec), lambda: generate(spec, h, requests, quality, progress), Report, None)
        rid, _, _ = committed_resource(key(spec), Report)
        result(claim.job.model_copy(update={'result_key': key(spec), 'result_revision': rid}))
        jobs.succeed(claim, key(spec), rid)
    except InvalidOutput:
        jobs.fail(claim, 'backfill_output', '两次补录输出均未通过原契约校验，已停止。')
    except codex_experiment.CodexConnectionError:
        jobs.fail(
            claim, 'backfill_offline', 'Codex 连接中断或超时，已保留通过校验的批次。', retryable=True
        )
    except ResourceUnavailable:
        jobs.fail(
            claim,
            'backfill_unavailable',
            'Codex 连接、存储或返回校验未完成。已保留通过校验的批次。',
            retryable=True,
        )
