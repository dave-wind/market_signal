"""Bounded, read-only minute event research using the existing resource store."""
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from math import log
from random import Random
from statistics import mean, stdev
from zoneinfo import ZoneInfo

from .minute_models import MinuteCoverage, MinuteSeries, MinuteStudy, MinuteWindow, MinuteGroup, MinutePriceEvidence
from .event_store import digest
from .price_windows import complete_return
from .ratings import calendar
from .resource_store import ResourceNotFound, ResourceUnavailable, update_on_change, committed_resource
from .equity_sessions import session,session_at,trading_day,overnight_regime,price_days,VERSION as SESSION_VERSION

VERSION = 'minute-event/1.4'
NY = ZoneInfo('America/New_York')
MINUTE = timedelta(minutes=1)
MAX_EVENTS, MAX_SERIES = 12, 24
MACRO_PROXIES = ('SPY.US', 'QQQ.US', 'TLT.US', 'UUP.US')
PROTOCOL = {'version': VERSION, 'horizons_minutes': [15, 60], 'adjustment': 'none', 'sessions': 'all',
    'price_protocol': 'minute-prices/1.2', 'require_positive_volume_every_minute': True,
    'session_protocol':SESSION_VERSION,'window_date':'one exchange trading day; may cross New York midnight',
    'archive_date':'New York calendar date','group_sessions_separately':True,
    'max_price_pages_per_calendar_date':3,'max_rows_per_page':1000,
    'primary_session_exclusion':['overnight'],'maintenance_et':['20:00','21:00'],
    'separate_overnight_regimes':True,'match_control_overnight_regime':True,
    'extended_session_effective':'2026-12-06T21:00:00-05:00',
    'macro_response': 'absolute ETF return', 'company_response': 'relative to SPY; SPY diagnostic is absolute',
    'max_events': MAX_EVENTS, 'max_event_price_days': MAX_SERIES, 'pre_feature_minutes': 60,
    'control_lookback_sessions': 20, 'control_volatility_ratio': [.67, 1.5], 'min_control_days': 5,
    'interval_min_event_days': 20, 'interval_block_event_days': 5, 'interval_resamples': 1000,
    'primary_group': 'macro / reported_release / SPY.US / after 60m',
    'cohort': 'descriptive_development', 'promotion': 'disabled; requires a separately registered prospective experiment'}


@dataclass(frozen=True)
class Clock:
    basis: str
    when: datetime
    fact_ids: tuple[int, ...]
    historical_import: bool


def event_clocks(event, versions):
    """Source stamps describe reported publication, never inferred business time."""
    facts = [versions[i] for i in event.fact_ids if i in versions]
    clocks = []
    if event.category == 'macro' and event.occurred_at:
        matching = [v for v in facts if v.fact.time_precision == 'timestamp'
                    and v.fact.published_at == event.occurred_at]
        if matching:
            clocks.append(Clock('reported_release', event.occurred_at, tuple(v.id for v in matching),
                                any(v.fact.historical_import for v in matching)))
    elif event.information not in ('correction', 'withdrawal'):
        # A revised article's current body cannot be attributed to its old stamp.
        candidates = [v for v in facts if v.fact.kind == 'news' and v.fact.time_precision == 'timestamp'
                      and v.fact.published_at and (v.fact.updated_at is None or v.fact.updated_at <= v.fact.published_at)]
        if candidates:
            first = min(candidates, key=lambda v: v.fact.published_at)
            clocks.append(Clock('source_publication', first.fact.published_at, (first.id,), first.fact.historical_import))
    clocks.append(Clock('local_availability', max(event.available_at, event.extracted_at), tuple(event.fact_ids),
                        any(v.fact.historical_import for v in facts)))
    return clocks


def aligned_clock(clock):
    floor = clock.when.astimezone(timezone.utc).replace(second=0, microsecond=0)
    # Source reaction starts with the last completed close before publication;
    # local outcomes start with a completed close at/after actual availability.
    return floor + MINUTE if clock.basis == 'local_availability' and floor < clock.when else floor


def price_key(symbol, day):
    return f'minute-prices:v3:{symbol}:{day}'


def capture(provider, symbol, day, *, refresh=False):
    def reusable(raw):
        received = datetime.fromisoformat(raw['fetched_at'])
        now = datetime.now(timezone.utc)
        if refresh and now>=received+timedelta(minutes=10):return False
        final_at = datetime.combine(day + timedelta(days=1), time(0, 1), NY)
        return (bool(raw['bars']) and not raw.get('pagination_limited',False) and received >= final_at) or now < received + timedelta(seconds=60 if raw['bars'] else 900)
    update_on_change(price_key(symbol, day),
        lambda _: provider.minute_bars(symbol, day).model_dump(mode='json'), MinuteSeries, None, reusable,
        source_as_of=lambda value: datetime.fromisoformat(value['bars'][-1]['opened_at']) + MINUTE if value['bars'] else None)
    result = saved_capture(symbol, day)
    if result is None:
        raise ResourceUnavailable('分钟价格未能从已提交存档读回')
    return result


def measure(row, captures, as_of):
    points = [row.start_at.astimezone(timezone.utc) + i * MINUTE for i in range(row.horizon_minutes + 1)]
    phases=[session(point-MINUTE) for point in points]
    row.calendar_dates=price_days(row.start_at,row.end_at)
    if any(value is None for value in phases):
        row.reason='crosses_session_break' if any(phases) else 'market_closed';return row
    days={value[0] for value in phases}
    if len(days)!=1:
        row.reason='crosses_trade_date';return row
    row.trade_date=next(iter(days))
    row.overnight_regime=overnight_regime(points[0]-MINUTE) if any(value[1]=='overnight' for value in phases) else None
    if row.end_at > as_of:
        row.status, row.reason = 'awaiting_outcome', 'unfinished_window'
        return row
    series=[[captures.get((symbol,day)) for day in row.calendar_dates] for symbol in (row.symbol,'SPY.US')]
    if any(item is None for group in series for item in group):
        row.reason = 'price_day_unavailable'
        return row
    indexed = [{bar.opened_at + MINUTE: bar for item in group for bar in item.bars} for group in series]
    if any(point not in bars for bars in indexed for point in points):
        row.reason = 'missing_consecutive_minutes'
        return row
    if any(bars[point].volume == 0 for bars in indexed for point in points):
        row.reason = 'no_trades_in_window'
        return row
    if any(indexed[0][point].session != indexed[1][point].session or
           indexed[0][point].session != session_at(point - MINUTE) for point in points):
        row.reason = 'inconsistent_trade_session'
        return row
    closes = [{stamp: bar.close for stamp, bar in bars.items()} for bars in indexed]
    absolute, benchmark = complete_return(*closes, points)
    row.status, row.reason = 'observed', None
    row.absolute_pct, row.benchmark_pct, row.excess_pp = absolute, benchmark, absolute - benchmark
    row.sessions = sorted({indexed[0][point].session for point in points})
    return row


def event_symbols(event):
    if event.category == 'macro':
        return list(MACRO_PROXIES)
    companies = sorted({s for s in event.subjects if s.endswith('.US') and s != 'SPY.US'})
    return ['SPY.US', *companies[:3]]


def price_evidence(symbol, day, revision=None):
    key=price_key(symbol,day)
    try:revision,received,raw=committed_resource(key,MinuteSeries,revision)
    except (ResourceNotFound,LookupError):
        key=f'minute-prices:v2:{symbol}:{day}'
        revision,received,raw=committed_resource(key,MinuteSeries,revision)
    result = MinuteSeries.model_validate(raw)
    if result.symbol != symbol or result.day != day:
        raise ResourceUnavailable('分钟存档的标的或日期不匹配')
    result._resource_revision = revision
    result._resource_key = key
    return MinutePriceEvidence(resource_revision=revision, received_at=received, series=result)


def saved_capture(symbol, day):
    try:
        return price_evidence(symbol, day).series
    except ResourceUnavailable:
        return None


def pre_features(series, when):
    """Only completed SPY closes before the actual clock, not a rounded-up local anchor."""
    end = when.astimezone(timezone.utc).replace(second=0, microsecond=0)
    points = [end - (60-i)*MINUTE for i in range(61)]
    sources=[series] if isinstance(series,MinuteSeries) else series or []
    indexed = {bar.opened_at+MINUTE: bar for item in sources if item for bar in item.bars}
    if any(session_at(p-MINUTE) is None or p not in indexed or indexed[p].volume == 0 or indexed[p].session != session_at(p-MINUTE) for p in points):
        return None
    closes = {p: indexed[p].close for p in points}
    moves = [log(closes[b]/closes[a]) for a, b in zip(points, points[1:])]
    return 100*(closes[points[-1]]/closes[points[0]]-1), stdev(moves)*100


def add_controls(rows, captures, events, clocks, as_of, saved):
    """Use already archived prior days only; never fetch on a statistical lookup."""
    memo, used = dict(captures), {}
    categories = {e.key: e.category for e in events}
    def get(symbol, day):
        pair = symbol, day
        if pair not in memo:
            memo[pair] = saved(symbol, day)
        return memo[pair]
    for row in rows:
        if row.status != 'observed' or row.phase != 'after':
            continue
        local_clock = row.clock_at.astimezone(NY)
        day = row.trade_date or trading_day(row.clock_at)
        if day is None:continue
        features = pre_features([get('SPY.US',d) for d in price_days(row.clock_at-60*MINUTE,row.clock_at)], row.clock_at)
        if features is None or features[1] <= 1e-9:
            row.control_exclusions['insufficient_pre_minutes'] = 1
            continue
        trend, vol = features
        row.pre_return_60m_pct, row.pre_volatility_60m_pct = trend, vol
        values, exclusions = [], Counter()
        for offset in range(-PROTOCOL['control_lookback_sessions'], 0):
            prior = calendar().session_offset(day, offset).date()
            when = datetime.combine(prior+(local_clock.date()-day), local_clock.time(), NY)
            candidate_clock = Clock(row.basis, when, (), True)
            aligned = aligned_clock(candidate_clock)
            end = aligned + row.horizon_minutes*MINUTE
            if 'overnight' in row.sessions and overnight_regime(aligned-MINUTE)!=(row.overnight_regime or overnight_regime(row.start_at-MINUTE)):
                exclusions['different_overnight_regime'] += 1
                continue
            if end >= min(row.start_at, row.clock_at):
                exclusions['overlapping_or_future_label'] += 1
                continue
            if any((e.category == 'macro' or row.symbol in e.subjects) and any(
                c.basis != 'local_availability' and when-60*MINUTE <= c.when <= end for c in clocks[e.key]) for e in events):
                exclusions['known_event'] += 1
                continue
            required=set(price_days(when-60*MINUTE,end))
            prior_captures={(symbol,d):get(symbol,d) for symbol in (row.symbol,'SPY.US') for d in required}
            if any(value is None for value in prior_captures.values()):
                exclusions['no_saved_prices'] += 1
                continue
            prior_features = pre_features([prior_captures['SPY.US',d] for d in required], when)
            low, high = PROTOCOL['control_volatility_ratio']
            if prior_features is None:
                exclusions['insufficient_pre_minutes'] += 1
                continue
            if (prior_features[0] >= 0) != (trend >= 0) or not low*vol <= prior_features[1] <= high*vol:
                exclusions['different_pre_regime'] += 1
                continue
            candidate = row.model_copy(update={'clock_at': when, 'aligned_at': aligned, 'start_at': aligned,
                'end_at': end, 'status': 'missing_data', 'reason': None, 'absolute_pct': None,
                'benchmark_pct': None, 'excess_pp': None, 'confounded_by': []})
            measure(candidate, prior_captures, as_of)
            if candidate.status != 'observed' or candidate.sessions != row.sessions:
                exclusions['incomplete_or_different_session'] += 1
                continue
            values.append(response_value(candidate, categories[row.event_key]))
            row.control_dates.append(prior)
            used.update(prior_captures)
        row.control_samples, row.control_exclusions = len(values), dict(exclusions)
        if values:
            row.control_mean_pct = mean(values)
        if len(values) >= PROTOCOL['min_control_days']:
            response = response_value(row, categories[row.event_key])
            row.difference_from_controls_pp = response-row.control_mean_pct
    return used


def response_value(row, category):
    return row.absolute_pct if category == 'macro' or row.symbol == 'SPY.US' else row.excess_pp


def interval(values, identity):
    if len(values) < PROTOCOL['interval_min_event_days']:
        return None
    size = PROTOCOL['interval_block_event_days']
    blocks = [values[i:i+size] for i in range(len(values)-size+1)]
    rng = Random(int(digest(identity)[:16], 16))
    estimates = []
    for _ in range(PROTOCOL['interval_resamples']):
        sample = []
        while len(sample) < len(values):
            sample.extend(rng.choice(blocks))
        estimates.append(mean(sample[:len(values)]))
    estimates.sort()
    return [estimates[int(.025*len(estimates))], estimates[int(.975*len(estimates))-1]]


def grouped_statistics(rows, events):
    categories = {e.key: e.category for e in events}
    groups = {}
    for row in rows:
        if row.status != 'observed' or row.phase != 'after':
            continue
        regime=(row.overnight_regime or overnight_regime(row.start_at-MINUTE)) if 'overnight' in row.sessions else ''
        key = categories[row.event_key], row.basis, row.symbol, row.horizon_minutes,tuple(row.sessions),regime
        groups.setdefault(key, []).append(row)
    results = []
    for key, members in sorted(groups.items()):
        included = [r for r in members if not r.confounded_by]
        daily, controls = {}, {}
        for row in included:
            day = row.trade_date or row.clock_at.astimezone(NY).date()
            daily.setdefault(day, []).append(response_value(row, key[0]))
            if row.difference_from_controls_pp is not None:
                controls.setdefault(day, []).append(row.difference_from_controls_pp)
        values = [mean(v) for _, v in sorted(daily.items())]
        diffs = [mean(v) for _, v in sorted(controls.items())]
        results.append(MinuteGroup(category=key[0], basis=key[1], symbol=key[2], horizon_minutes=key[3],
            primary=key[:4] == ('macro', 'reported_release', 'SPY.US', 60) and 'overnight' not in key[4],
            sessions=list(key[4]),overnight_regime=key[5] or None,event_days=len(daily),
            return_basis='absolute' if key[0] == 'macro' or key[2] == 'SPY.US' else 'relative_spy',
            event_bundles=len({r.event_key for r in included}), excluded_confounded_windows=len(members)-len(included),
            mean_return_pct=mean(values) if values else None, descriptive_ci95=interval(values, key),
            controlled_days=len(controls), mean_control_difference_pp=mean(diffs) if diffs else None,
            control_difference_ci95=interval(diffs, (key, 'controls'))))
    return results


def study(events, versions, provider, *, as_of=None, load=capture, saved=saved_capture, progress=None):
    now = as_of or datetime.now(timezone.utc)
    by_id = {version.id: version for version in versions}
    eligible = [e for e in events if not e.archival_only and not e.superseded_fact_ids and e.available_at <= now and e.extracted_at <= now]
    clocks = {e.key: event_clocks(e, by_id) for e in eligible}
    def latest_clock(event):
        public = [c.when for c in clocks[event.key] if c.basis != 'local_availability']
        return max(public or [event.available_at])
    eligible.sort(key=latest_clock, reverse=True)
    macro = [e for e in eligible if e.category == 'macro'][:3]
    others = [e for e in eligible if e.category != 'macro'][:MAX_EVENTS-len(macro)]
    selected = [*macro, *others]
    selected += [e for e in eligible if e not in selected][:MAX_EVENTS-len(selected)]
    captures, gaps, attempted = {}, [], set()
    def request(symbol, day):
        pair = symbol, day
        if day>now.astimezone(NY).date() or pair in attempted or len(attempted) >= MAX_SERIES:
            return
        attempted.add(pair)
        if progress:
            progress('prices', 60 + min(15, len(attempted) // 2), '核验分钟窗口 ' + symbol + ' / ' + str(day))
        try:
            series = load(provider, symbol, day)
            if series.symbol != symbol or series.day != day:
                raise ResourceUnavailable('分钟存档的标的或日期不匹配')
            captures[pair] = series
        except RuntimeError:
            gaps.append(symbol + ' / ' + str(day) + '：分钟数据不可用，未替换为其他日期或时段')
    # Quiet days are controls too. This reuses the same bounded cache and task;
    # completed days freeze, while the current day's unfinished bars refresh.
    baseline_day = now.astimezone(NY).date() if trading_day(now) else calendar().date_to_session(now.astimezone(NY).date(), direction='previous').date()
    for symbol in MACRO_PROXIES:
        request(symbol, baseline_day)
    for event in selected:
        symbols = event_symbols(event)
        if len([s for s in event.subjects if s.endswith('.US')]) > 3 and event.category != 'macro':
            gaps.append(event.key + '：每个公司事件最多覆盖三个公司及 SPY')
        for clock in clocks[event.key]:
            if clock.when > now or trading_day(clock.when) is None:
                continue
            for symbol in symbols:
                aligned=aligned_clock(clock)
                for day in price_days(aligned-60*MINUTE,aligned+60*MINUTE):request(symbol,day)
    measured_at = now if as_of is not None else datetime.now(timezone.utc)
    rows = []
    for event in selected:
        for clock in clocks[event.key]:
            aligned = aligned_clock(clock)
            for symbol in event_symbols(event):
                for phase in ('before', 'after'):
                    for horizon in (15, 60):
                        start, end = (aligned - horizon * MINUTE, aligned) if phase == 'before' else (aligned, aligned + horizon * MINUTE)
                        confounds = [other.key for other in eligible if other.key != event.key and
                            (other.category == 'macro' or symbol in other.subjects) and any(
                                (c.basis == 'local_availability') == (clock.basis == 'local_availability') and start <= c.when <= end
                                for c in clocks[other.key])]
                        row = MinuteWindow(event_key=event.key, symbol=symbol, basis=clock.basis, clock_at=clock.when,
                            clock_fact_ids=list(clock.fact_ids), clock_quality='local_observed' if clock.basis == 'local_availability' else 'source_reported',
                            historical_import=clock.historical_import, aligned_at=aligned, phase=phase, horizon_minutes=horizon,
                            start_at=start, end_at=end, status='missing_data', confounded_by=confounds)
                        rows.append(measure(row, captures, measured_at))
    controls = add_controls(rows, captures, eligible, clocks, measured_at, saved)
    all_captures = {**controls, **captures}
    coverage = [MinuteCoverage(resource_key=s._resource_key or price_key(symbol, day), resource_revision=s._resource_revision,
        symbol=symbol, day=day, fetched_at=s.fetched_at,
        source_rows=s.source_rows, confirmed_bars=len(s.bars), traded_bars=sum(b.volume > 0 for b in s.bars), invalid_bars=s.invalid_bars,
        first_open=s.bars[0].opened_at if s.bars else None,
        last_open=s.bars[-1].opened_at if s.bars else None, sessions=sorted({b.session for b in s.bars}),
        source_limit_reached=s.pagination_limited or (s.schema_version=='minute-prices/1.1' and s.source_rows>=s.source_limit),
        source_pages=len(s.source_pages) or 1,trade_dates=sorted({trading_day(b.opened_at) for b in s.bars if trading_day(b.opened_at)}),
        source_sha256=s.source_sha256,
        role='event_window' if (symbol, day) in captures else 'matched_control')
        for (symbol, day), s in sorted(all_captures.items())]
    if len(attempted) == MAX_SERIES:
        gaps.append(f'本轮分钟价格预算为 {MAX_SERIES} 个标的日；超出范围的窗口保持缺数')
    if len(eligible) > MAX_EVENTS:
        gaps.append(f'分钟研究只计算最近 {MAX_EVENTS} 个事件，其余保留在日级研究和事实库')
    capped = sum(c.source_limit_reached for c in coverage)
    if capped:
        gaps.append('分钟采集达到分页预算或使用旧截断档案；只认可连续有效的实际窗口，不声称已覆盖全天')
    if any(c.invalid_bars for c in coverage):
        gaps.append('无效价格或成交量的分钟点已局部隔离；零成交量分钟保留原记录，但不进入事件收益与对照')
    counts = Counter(r.status for r in rows)
    return MinuteStudy(as_of=measured_at, selected_event_keys=[e.key for e in selected], omitted_events=max(0, len(eligible)-len(selected)),
        coverage=coverage, windows=rows, gaps=gaps, protocol=dict(PROTOCOL), protocol_sha256=digest(PROTOCOL),
        groups=grouped_statistics(rows, selected), quality={'price_days': len(captures), 'price_day_reads': len(attempted),
            'saved_control_price_days': len(controls),
            'source_capped_days': capped, 'observed_windows': counts['observed'], 'missing_windows': counts['missing_data'],
            'awaiting_windows': counts['awaiting_outcome'], 'source_clock_events': sum(len(clocks[e.key]) > 1 for e in selected)})
