"""Point-in-time sector and constituent research, separate from the official ratings."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
import logging
from math import isfinite
import re

from pydantic import AwareDatetime

from . import price_quality, ratings, research_metrics, research_v4, turning_monitor
from .context_provider import ProviderError
from .evidence_contract import Contract
from .market_context import NY
from .research_validation import latest_closed
from .resource_store import ResourceUnavailable, read_resource, resources_at
from .study import context_provider

VERSION = 'sector-discovery/1.0'
POOL = VERSION + '/holdings'
EXTRA = VERSION + '/prices/'
SPY = 'SPY.US'
log = logging.getLogger('market_signal.discovery')


class Basket(Contract):
    report_date: date | None
    source: str
    names: dict[str, str]
    weights: dict[str, float]
    disclosed: int


class Universe(Contract):
    observed_at: AwareDatetime
    groups: dict[str, Basket]


def disclosure(raw, today):
    if not isinstance(raw, dict) or raw.get('_truncated'):
        raise ValueError('持股资料不完整')
    group = next((g for g in raw.get('info', []) if g.get('asset_type') == 1), None)
    if not group:
        raise ValueError('没有公开持股明细')
    day = date.fromisoformat(group['report_date'])
    if not today - timedelta(days=45) <= day <= today:
        raise ValueError('持股披露日期不适用')
    names, weights = {}, {}
    for row in group['lists'][:10]:
        s = row.get('symbol') or ''
        if not re.fullmatch(r'[A-Z][A-Z0-9.\-]{0,14}\.US', s):
            continue
        if (row.get('holding_detail') or {}).get('holding_type') != 'E':
            continue
        weight = float(row.get('position_ratio') or 0)
        if not 0 < weight <= 1:
            continue
        names[s] = str((row.get('name_locales_map') or {}).get('zh-CN') or row.get('name') or s)[:40]
        weights[s] = weight
    if not names:
        raise ValueError('缺少已标明股票类别的美国上市样本')
    return Basket(
        report_date=day,
        source='ETF 持股披露',
        names=names,
        weights=weights,
        disclosed=len(group['lists'][:10]),
    )


def refresh_universe():
    def collect():
        provider = context_provider()
        groups = {}
        registered = {s.proxy: s for s in turning_monitor.plan().sectors}
        for symbol in research_v4.sectors():
            try:
                groups[symbol] = disclosure(provider.sector_constituents(symbol), datetime.now(NY).date())
            except (ValueError, TypeError, AttributeError, KeyError, OSError, ProviderError):
                group = registered.get(symbol)
                groups[symbol] = Basket(
                    report_date=None,
                    source='登记样本，最新持股暂缺',
                    names={s: s for s in group.members} if group else {},
                    weights={},
                    disclosed=0,
                )
        return Universe(observed_at=datetime.now(UTC), groups=groups).model_dump(mode='json')

    raw = read_resource(POOL, collect, Universe, 12 * 3600, lock_seconds=90)
    return Universe.model_validate(raw)


class ExtraPrices(Contract):
    through: date
    observed_at: AwareDatetime
    checks: dict[str, price_quality.PriceCheck]


def refresh_inputs():
    """Only missing constituents need a separate audit. No changes to the production universe."""
    pool = refresh_universe()
    day = latest_closed()
    _, _, raw = price_quality.read_board(day)
    board = price_quality.Board.model_validate(raw)
    from .sector_tracking import observations

    due = {p.symbol for _, p, _, _, end in observations(datetime.now(UTC)) if end >= day}
    missing = sorted(({s for b in pool.groups.values() for s in b.names} | due) - set(board.checks))
    if not missing:
        return

    def collect():
        from .context_provider import DailySample

        provider = context_provider()
        anchor, *days = board.sessions[-22:]
        events, gaps = price_quality.calendars(provider, missing, days[0], day)

        def check(s):
            errors = list(gaps[s])

            def fetch(mode):
                try:
                    return provider.daily_close_sample(s, anchor, day, mode, required=[anchor, *days])
                except ProviderError:
                    errors.append(('raw' if mode == 'none' else mode) + '/unavailable')
                    return DailySample()

            return price_quality.analyze(
                days, fetch('none'), fetch('forward'), events[s], errors, {}, anchor
            )

        with ThreadPoolExecutor(max_workers=2, thread_name_prefix='sector-prices') as workers:
            checks = dict(zip(missing, workers.map(check, missing)))
        return ExtraPrices(through=day, observed_at=datetime.now(UTC), checks=checks).model_dump(
            mode='json'
        )

    read_resource(
        EXTRA + str(day),
        collect,
        ExtraPrices,
        6 * 3600,
        lock_seconds=10,
        reuse_if=lambda row: set(missing) <= row['checks'].keys(),
    )


def collect_loop(stop):
    from . import sector_tracking

    while not stop.is_set():
        try:
            refresh_inputs()
        except Exception as exc:
            log.warning('Sector discovery inputs deferred (%s)', type(exc).__name__)
        if stop.is_set():
            break
        try:
            sector_tracking.tick()
        except Exception as exc:
            log.warning('Sector observation deferred (%s)', type(exc).__name__)
        stop.wait(300)


def _ratings(now, symbols):
    """All eligible publications, including intraday upgrades. No replays or retrospective fills."""
    from .research_jobs import database

    end = now.astimezone(UTC).replace(tzinfo=None)
    with database() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT c.symbol,p.research_date,p.resource_revision,c.grade,p.available_at,c.card_json FROM '
            'msr_v1_rating_publication p JOIN msr_v1_rating_card c ON c.resource_revision=p.resource_revision '
            'WHERE p.eligible=1 AND p.model_version=%s AND p.available_at BETWEEN %s AND %s '
            'AND p.indexed_at<=%s AND c.symbol IN %s ORDER BY p.available_at,p.resource_revision',
            (ratings.VERSION, end - timedelta(days=45), end, end, tuple(sorted(symbols))),
        )
        rows = cur.fetchall()
    sessions = (
        ratings.calendar()
        .sessions_in_range(now.astimezone(NY).date() - timedelta(days=46), now.astimezone(NY).date())
        .date
    )
    opinions = rating_runs([r[:5] for r in rows], list(sessions))
    for symbol, _, revision, _, _, raw in rows:
        if symbol in opinions and opinions[symbol]['revision'] == revision:
            card = ratings.Rated.model_validate_json(raw)
            opinions[symbol].update(reasons=card.reasons, falsifier=card.falsifier)
    return opinions


def rating_runs(rows, sessions):
    """Count consecutive *trading dates* ending on the last rating, not elapsed calendar days."""
    by_symbol = {}
    for symbol, day, rev, grade, at in rows:
        if day in sessions:
            by_symbol.setdefault(symbol, []).append((day, rev, grade, at))
    result = {}
    for symbol, history in by_symbol.items():
        day, rev, grade, stamp = history[-1]
        daily = {d: g for d, _, g, _ in history}
        run = []
        i = sessions.index(day)
        for d in reversed(sessions[: i + 1]):
            if (daily.get(d) or 0) < 4:
                break
            run.append(d)
        prev = history[-2] if len(history) > 1 else None
        upgraded = bool(
            prev and prev[2] in (1, 2, 3) and (grade or 0) >= 4 and sessions.index(prev[0]) >= i - 1
        )
        result[symbol] = dict(
            grade=grade,
            day=str(day),
            revision=rev,
            at=stamp.replace(tzinfo=UTC).isoformat(),
            streak=len(run),
            since=str(run[-1]) if run else None,
            upgraded=upgraded,
        )
    return result


def _series(q, symbol, days):
    if research_metrics.window_check(q, symbol, days):
        return None
    check = q.checks[symbol]
    if check.source_gaps or any(f.day in days[1:] and f.result != 'confirmed' for f in check.findings):
        return None
    prices = [check.pairs[d][1] for d in days]
    return prices if all(isfinite(x) and x > 0 for x in prices) else None


def _gain(p, n):
    return 100 * (p[-1] / p[-1 - n] - 1)


def reclaimed(p, peer):
    change = _gain(p, 1)
    return (
        p[-2] <= sum(p[-11:-1]) / 10
        and p[-1] > sum(p[-10:]) / 10
        and change > 0
        and change > _gain(peer, 1)
    )


def metrics(p, peer, spy):
    ma = sum(p[-10:]) / 10
    change = _gain(p, 1)
    return dict(
        close=p[-1],
        ma10=ma,
        gap=100 * (p[-1] / ma - 1),
        reclaim=reclaimed(p, peer),
        high5=max(p[-6:-1]),
        low5=min(p[-6:-1]),
        breakout=p[-1] > max(p[-6:-1]),
        r1=change,
        r5=_gain(p, 5),
        r20=_gain(p, 20),
        vs5=_gain(p, 5) - _gain(peer, 5),
        vs20=_gain(p, 20) - _gain(peer, 20),
        spy20=_gain(p, 20) - _gain(spy, 20),
        spy5=_gain(p, 5) - _gain(spy, 5),
    )


def _rounded(data):
    return {k: round(v, 4) if isinstance(v, float) else v for k, v in data.items()}


def classify(m, positive, broad):
    """A relative win in a falling market cannot by itself confirm an uptrend."""
    long = m['r20'] > 0 and m['vs20'] > 0
    short = m['r5'] > 0 and m['vs5'] > 0 and m['gap'] > 0
    if positive and long and broad and m['reclaim']:
        return 'reclaim'
    if positive and long and short and broad:
        return 'extended' if m['gap'] >= 5 else 'confirmed'
    if positive and long and not short:
        return 'pullback'
    if m['reclaim'] and broad:
        return 'turn'
    if positive:
        return 'early'
    if short and broad:
        return 'price'
    return 'wait'


LABELS = {
    'reclaim': '回调后转强',
    'confirmed': '右侧走强',
    'extended': '涨幅偏快',
    'pullback': '等回调企稳',
    'early': '左侧观察',
    'turn': '反弹待确认',
    'price': '价格先行',
    'wait': '暂不突出',
    'missing': '数据不足',
}
ORDER = list(LABELS)


def stock_setup(symbol, name, m, opinion):
    leader = min(m[k] for k in ('r5', 'r20', 'vs5', 'vs20', 'spy5', 'spy20', 'gap')) > 0
    conflict = opinion and opinion['grade'] in (1, 2)
    if conflict:
        state = '评级偏弱'
    elif leader and m['gap'] >= 5:
        state = '领先，等回踩'
    elif leader:
        state = '持续领先'
    elif m['reclaim'] and m['spy20'] > 0 and m['vs20'] > 0:
        state = '重新站上均线'
    elif m['vs20'] > 0 and m['spy20'] > 0:
        state = '短线待确认'
    else:
        state = '暂不领先'
    return dict(
        symbol=symbol,
        name=name,
        stage=state,
        opinion=opinion,
        metrics=_rounded(m),
        selected=state in ('持续领先', '领先，等回踩', '重新站上均线'),
    )


def _relative_path(a, b):
    return [round(100 * (v / a[0] - w / b[0]), 3) for v, w in zip(a, b)]


def analyse(q, groups, opinions, through, live):
    """Scan the registered sector list. Per-symbol gaps never turn into zero returns."""
    cal = ratings.calendar()
    days = list(cal.sessions_in_range(cal.session_offset(through, -20), through).date)
    if q.through != through or q.sessions[-21:] != days:
        raise ResourceUnavailable('最新收盘的日线核验还没完成。')
    spy = _series(q, SPY, days)
    if not spy:
        raise ResourceUnavailable('SPY 的连续收盘价暂时无法核对。')
    rows = []
    for symbol, name in research_v4.sectors().items():
        p = _series(q, symbol, days)
        basket = groups.get(symbol)
        rating = opinions.get(symbol)
        current = bool(rating and rating['day'] >= str(days[-2]))
        row = dict(
            symbol=symbol,
            name=name,
            rating=rating,
            rating_recent=current,
            signal=live.get(symbol),
            state='missing',
            stage=LABELS['missing'],
            metrics=None,
            stocks=[],
            leaders=[],
            missing=[],
            path=[],
            above=0,
            covered=0,
            source=basket.source if basket else '持股资料暂缺',
            report_date=str(basket.report_date) if basket and basket.report_date else None,
            sample=len(basket.names) if basket else 0,
            disclosed=basket.disclosed if basket else 0,
        )
        rows.append(row)
        if not p:
            continue
        m = metrics(p, spy, spy)
        for s, n in (basket.names if basket else {}).items():
            prices = _series(q, s, days)
            if not prices:
                row['missing'].append(s)
                continue
            opinion = opinions.get(s)
            stock = stock_setup(
                s,
                n,
                metrics(prices, p, spy),
                opinion if opinion and opinion['day'] >= str(days[-2]) else None,
            )
            stock['weight'] = basket.weights.get(s)
            row['stocks'].append(stock)
            if prices[-1] > sum(prices[-10:]) / 10 and prices[-1] > prices[-6]:
                row['above'] += 1
        row['covered'] = len(row['stocks'])
        broad = (
            row['covered'] >= max(3, 0.6 * max(row['disclosed'], row['sample']))
            and row['above'] >= 0.5 * row['covered']
        )
        state = classify(m, current and (rating['grade'] or 0) >= 4, broad)
        row['stocks'].sort(
            key=lambda x: (not x['selected'], -(x['weight'] or 0), -x['metrics']['vs20'], x['symbol'])
        )
        row.update(
            state=state,
            stage=LABELS[state],
            broad=broad,
            metrics=_rounded(m),
            path=_relative_path(p, spy),
            leaders=[s['symbol'] for s in row['stocks'] if s['selected']][:1],
        )

    def order(row):
        m = row['metrics']
        return (ORDER.index(row['state']), -m['vs20'] if m else 0, row['symbol'])

    rows.sort(key=order)
    for row in rows:
        row['reason'] = explain(row)
    return rows


def strongest(rows):
    """One rule for every industry. A high grade alone cannot win a place."""
    eligible = [
        r
        for r in rows
        if r.get('broad')
        and r['metrics']
        and min(r['metrics'][k] for k in ('r20', 'vs20', 'r5', 'vs5', 'gap')) > 0
    ]
    eligible.sort(key=lambda r: (-r['metrics']['vs20'], -r['metrics']['vs5'], r['symbol']))
    return [r['symbol'] for r in eligible[:3]]


def live_turns(now, through):
    from . import equity_sessions
    from .turning_points import INTERVAL, LAG

    windows = turning_monitor.query_windows(latest=True)
    if not windows:
        return {}, None
    rid, published, w = windows[0]
    if (
        not w.end <= w.evaluated_at <= published <= now < w.end + INTERVAL + LAG
        or w.issue
        or w.reference_day != through
        or w.phase != 'regular'
        or equity_sessions.session(now) != (w.trade_day, 'regular')
    ):
        return {}, None
    signals = {}
    targets = {g.proxy: g for g in w.plan.sectors}
    targets.update(w.extra_groups)
    for symbol, group in targets.items():
        call = w.calls.get(symbol)
        if not call or call.cohort != group.cohort or 'insufficient' in (call.trend, call.relative_trend):
            continue

        def active(warning):
            return (
                warning.state in ('started', 'tracking')
                and warning.expires_at
                and now < warning.expires_at
                and warning.direction == 'up'
            )

        f = call.factors
        turn = bool(
            (active(call.absolute_warning) or active(call))
            and call.trend == call.relative_trend == 'up'
            and f.get('absolute_pct', 0) > 0
            and f.get('relative_pp', 0) > 0
        )
        signals[symbol] = dict(
            turn=turn,
            trend=call.trend,
            relative=call.relative_trend,
            change=f.get('absolute_pct'),
            excess=f.get('relative_pp'),
            end=w.end.isoformat(),
            revision=rid,
        )
    return signals, rid


def board(now=None):
    """Read only the inputs already available when this live view or briefing was requested."""
    now = now or datetime.now(UTC)
    day = latest_closed(now)
    key = price_quality.PREFIX + str(day)
    base = resources_at([key], price_quality.Board, now).get(key)
    if not base:
        raise ResourceUnavailable('正在核验最新收盘价。完成后再筛选板块。')
    revision, _, raw = base
    q = price_quality.Board.model_validate(raw)
    if q.generated_at > now:
        raise ResourceUnavailable('日线核验时间异常。')
    refs = {'prices': revision}
    held = resources_at([POOL], Universe, now).get(POOL)
    groups = {}
    if held:
        pool = Universe.model_validate(held[2])
        if timedelta() <= now - pool.observed_at <= timedelta(days=2):
            refs['members'] = held[0]
            today = now.astimezone(NY).date()
            groups = {
                k: g
                for k, g in pool.groups.items()
                if not g.report_date or today - timedelta(days=45) <= g.report_date <= today
            }
    extra = resources_at([EXTRA + str(day)], ExtraPrices, now).get(EXTRA + str(day))
    if extra:
        other = ExtraPrices.model_validate(extra[2])
        if other.through == day and other.observed_at <= now:
            refs['extra_prices'] = extra[0]
            for s, check in other.checks.items():
                q.checks.setdefault(s, check)
    members = {s for g in groups.values() for s in g.names}
    opinions = _ratings(now, set(research_v4.sectors()) | members)
    try:
        signals, pin = live_turns(now, day)
    except (ResourceUnavailable, ValueError, OSError):
        signals, pin = {}, None
    if pin:
        refs['window'] = pin
    rows = analyse(q, groups, opinions, day, signals)
    from .watchlist import list_followed

    followed = {item.symbol for item in list_followed() if item.automatic_until}
    for r in rows:
        for stock in r['stocks']:
            stock['tracked'] = stock['symbol'] in followed
            if stock['tracked']:
                stock['signal'] = signals.get(stock['symbol'])
                r['tracked'] = stock['symbol']
                if stock['metrics']['reclaim']:
                    r['recovered'] = stock['symbol']
                if (stock['signal'] or {}).get('turn'):
                    r['stock_turn'] = stock['symbol']
    focus = priority(rows, now)
    return dict(
        version=VERSION,
        as_of=now.isoformat(),
        through=str(day),
        model_version=ratings.VERSION,
        top=strongest(rows),
        spy20=round(research_metrics.returns(q, SPY, q.sessions[-21:]), 4),
        revisions=refs,
        focus=focus['symbol'] if focus else None,
        rows=rows,
        probability_up=None,
        validated_predictive_edge=False,
    )


def priority(rows, now, *, mid=False):
    today = now.astimezone(NY).date()
    high = [r for r in rows if r['metrics'] and r['rating_recent'] and (r['rating']['grade'] or 0) >= 4]
    for row in high:
        if (
            (row['signal'] or {}).get('turn')
            or row.get('stock_turn')
            or (not mid and row.get('recovered'))
        ):
            return row
    for row in high:
        op = row['rating']
        if op['upgraded'] and op['day'] == str(today):
            if not mid or datetime.fromisoformat(op['at']) >= ratings.calendar().session_open(today):
                return row
    if mid:
        return None
    by_code = {r['symbol']: r for r in high}
    return next((by_code[s] for s in strongest(rows) if s in by_code), None)


def explain(row):
    m = row['metrics']
    if not m:
        return '连续收盘价不足或有争议，暂时不判断。'
    if (row['signal'] or {}).get('turn'):
        return '盘中出现向上拐点，涨幅也超过 SPY。先看收盘能否保持领先。'
    if row['state'] == 'reclaim':
        return '回调后重新站上 10 日线，涨幅超过 SPY。再看能否守住均线。'
    if row['state'] == 'confirmed':
        return '近 5 日和 20 日都上涨并跑赢 SPY，样本股也有跟进。若回落到 10 日线下，重新评估。'
    if row['state'] == 'extended':
        return '价格离 10 日线较远。等回踩后重新站稳，别把持续看好当成新的入场信号。'
    if row['state'] == 'pullback':
        return '过去 20 日领先，但短期动能不足。等收盘站上 10 日线，且近 5 日上涨并跑赢 SPY。'
    if row['state'] == 'early':
        return '评级看好，价格或行业内部表现尚未确认。先看上涨能否扩散到更多样本股。'
    if row['state'] == 'turn':
        return '收盘重新站上 10 日线，先当反弹观察，尚未形成持续领先。'
    if row['state'] == 'price':
        return '短期价格先走强，还缺近期看好的评级。'
    return '目前没有足够的转强信号。'


def brief_focus(period, cutoff):
    """One small frozen watch item, never a second group message or extra inference."""
    if period not in ('pre', 'mid'):
        return None
    view = board(cutoff)
    row = priority(view['rows'], cutoff, mid=period == 'mid')
    if not row:
        return None
    signal = row['signal'] or {}
    op = row['rating']
    live = signal.get('turn', False)
    m = row['metrics']
    name = row['name'] + ' ' + row['symbol'][:-3]
    stage = '盘中反弹观察' if live else row['stage']
    leaders = '、'.join(
        f'{s["symbol"][:-3]}（{s["stage"]}）' for s in row['stocks'] if s['symbol'] in row['leaders']
    )
    subject = f'{name} · {stage} · {op["day"][5:]} 评级 {op["grade"]} 档'
    detail = f'截至 {view["through"][5:]} 收盘，20 日比 SPY {m["vs20"]:+.2f} 个百分点。' + (
        f'样本中 {leaders}。' if leaders else '暂没筛到领先个股。'
    )
    if live:
        detail += f'盘中较 SPY {signal["excess"]:+.2f} 个百分点。'
    if row.get('stock_turn'):
        detail = f'跟踪中的 {row["stock_turn"][:-3]} 盘中转强并跑赢板块，等常规收盘确认。'
    elif period == 'pre' and row.get('recovered'):
        detail = f'跟踪中的 {row["recovered"][:-3]} 在 {view["through"]} 重新收上 10 日线，当日上涨且跑赢板块。'
    return dict(
        symbol=row['symbol'],
        version=VERSION,
        refs=view['revisions'],
        rating_revision=op['revision'],
        title=subject,
        detail=detail,
        watch=explain(row),
    )


def requested(query):
    if re.search(
        r'昨天|前天|上周|历史|去年|\d+[月号]|\d{4}-|#\d|矩阵|新闻|日历|行情|涨跌榜|夜盘|盘前|盘后|盘中|评级最高|涨幅',
        query,
    ):
        return False
    return bool(
        re.search(
            '板块发现|板块机会|行业机会|板块下钻|代表股|今天重点看|哪些板块值得|板块.*反转|哪些行业值得|强势板块|强势股|领先股|板块.*准确|板块.*验证|(?:板块|行业).*(?:前三|最强|前3|准不准)|(?:最强|前三|前3).*?(?:板块|行业)',
            query,
        )
        or (
            re.search('关注谁|看谁|哪些股票|哪些个股|个股机会|下钻|等回调|等回踩|反转信号', query)
            and (
                re.search(r'XL[A-Z]', query, re.I)
                or any(n in query for n in research_v4.sectors().values())
            )
        )
    )


def score_lines(summary):
    ranking = summary['ranking']
    title = (
        f'前三板块跑赢 SPY {ranking["positive"]}/{ranking["total"]} 次，平均相对全部可比行业等权组合 {ranking["excess_all"]:+.2f} 个百分点。'
        if ranking['total']
        else '前三板块还没有完整的 20 日结果。'
    )
    if not summary['rows']:
        return [title, '暂时没有符合自动跟踪条件的代表股。']

    def score(key):
        item = summary[key]
        return f'{item["positive"]}/{item["total"]}' if item['total'] else '等待到期'

    latest = summary['rows'][0]
    return [
        title,
        f'自动跟踪 20 日结果 · 板块跑赢 SPY {score("sector")}，代表股跑赢板块 {score("stock")}。',
        f'等回踩后重新转强，结果更好 {score("wait")}。没等到信号而错过上涨 {summary["missed"]} 次。',
        f'最近登记 {latest["sector_name"]} → {latest["symbol"][:-3]}，{latest["entry"]} 收盘起算，{latest["due"]} 到期。',
        '只看功能启用后实际登记的样本。按收盘价观察，不计交易成本，尚不能说明模型有稳定优势。',
    ]


def chat_lines(query, symbols=(), *, view=None):
    if re.search('验证|准不准|准确|成绩|命中|效果|选对', query):
        from .sector_tracking import scorecard

        return score_lines(scorecard()), []
    view = view or board()
    rows = view['rows']
    relevant = [r for r in rows if r['name'] in query or r['symbol'][:-3] in query.upper()]
    if not relevant and symbols:
        relevant = [
            r for r in rows if r['symbol'] in symbols or any(s['symbol'] in symbols for s in r['stocks'])
        ]
    if not relevant and re.search('反转|反弹|回踩|回调|拐点', query):
        relevant = [
            r
            for r in rows
            if (r['signal'] or {}).get('turn')
            or r.get('stock_turn')
            or r.get('recovered')
            or r['state'] in ('turn', 'reclaim')
        ]
        if not relevant:
            return [
                f'截至 {view["through"]} 收盘，没有符合条件的均线收复信号。盘中也没有可确认的向上拐点。'
            ], []
        relevant.sort(key=lambda r: not (r.get('stock_turn') or (r['signal'] or {}).get('turn')))
        lines = [f'反转观察 · 收盘数据截至 {view["through"]}。先看能否站稳，反弹不等于趋势反转。']
        for r in relevant[:3]:
            if r.get('stock_turn'):
                reason = f'{r["stock_turn"][:-3]} 盘中转强，等待收盘确认。'
            elif r.get('recovered'):
                reason = f'{r["recovered"][:-3]} 重新站上 10 日线，且当日跑赢板块。'
            else:
                reason = r['reason']
            lines.append(f'{r["name"]} {r["symbol"][:-3]} · {reason}')
        return lines, [r['symbol'] for r in relevant[:3]]
    if not relevant and not symbols:
        top = [next(r for r in rows if r['symbol'] == code) for code in view['top']]
        if not top:
            return ['当前没有同时通过短中期强度和样本覆盖检查的板块。'], []
        lines = [
            f'截至 {view["through"]} 收盘 · 从 {len(rows)} 个行业筛出 {len(top)} 个，按 20 日跑赢 SPY 的幅度排序。'
        ]
        for r in top:
            lead = next((s for s in r['stocks'] if s['symbol'] in r['leaders']), None)
            note = f'{lead["symbol"][:-3]} · {lead["stage"]}' if lead else '没有合格代表股'
            lines.append(
                f'{r["name"]} {r["symbol"][:-3]} · +{r["metrics"]["vs20"]:.2f} 个百分点 · {r["stage"]}\n{note}'
            )
        lines.append('可追问“通信服务为什么强”或“代表股验证”。只列观察对象，不代表现在适合买入。')
        return lines, view['top']
    if not relevant:
        return ['当前没有匹配的板块或代表股。请指定行业名称或 ETF 代码。'], []
    row = relevant[0]
    m = row['metrics']
    op = row['rating']
    code = row['symbol']
    if not m:
        return [row['name'] + ' · ' + row['reason']], [code]
    rating = (
        f'{op["day"]} 评级 {op["grade"]} 档。'
        + (f'同版本连续看好 {op["streak"]} 个交易日。' if op['streak'] else '')
        if op and op['grade']
        else '评级资料不足。'
    )
    lines = [
        f'{row["name"]} {code[:-3]} · {row["stage"]}。' + rating,
        f'截至 {view["through"]} 收盘，近 20 日涨跌 {m["r20"]:+.2f}%，相对 SPY {m["vs20"]:+.2f} 个百分点。',
        row['reason'],
    ]
    if op and op.get('falsifier'):
        lines.append(f'原评级 #{op["revision"]} 复核条件 · {op["falsifier"]}')
    leaders = [s for s in row['stocks'] if s['symbol'] in row['leaders']]
    selected = [
        s for s in row['stocks'] if s['symbol'] in symbols or s['symbol'][:-3] in query.upper().split()
    ]
    target = selected or leaders
    if target:
        s = target[0]
        v = s['metrics']
        lines.append(
            f'{s["name"]} {s["symbol"][:-3]} · {s["stage"]}。近 20 日相对行业 {v["vs20"]:+.2f} 个百分点，距 10 日线 {v["gap"]:+.2f}%。'
        )
        lines.append('回踩后重新转强的条件是收盘从均线下方回到 10 日线上，当天上涨且跑赢行业。')
    if row.get('stock_turn'):
        lines.append(f'{row["stock_turn"][:-3]} 盘中出现向上拐点，仍需收盘确认。')
    elif row.get('recovered'):
        lines.append(f'{row["recovered"][:-3]} 在本次收盘重新站上 10 日线，当天上涨且跑赢行业。')
    if not target:
        lines.append('当前没有同时通过比较的代表股。')
    lines.append(
        f'核验了 {row["covered"]}/{row["disclosed"] or row["sample"]} 个样本代码。日线 #{view["revisions"]["prices"]}，只供研究。'
    )
    return lines, [code] + [s['symbol'] for s in target[:1]]


def chat_card(query):
    from .feishu_research import card

    validation = re.search('验证|准不准|准确|成绩|命中|效果|选对', query)
    data = None if validation else board()
    lines, focus = chat_lines(query, view=data)
    reply = card('Dave 板块下钻', lines)
    if data and focus:
        selected = [r for r in data['rows'] if r['symbol'] in focus and r['path']]
        if selected:
            day = date.fromisoformat(data['through'])
            cal = ratings.calendar()
            days = cal.sessions_in_range(cal.session_offset(day, -20), day).date
            values = [
                {'日期': d.strftime('%m-%d'), '板块': r['symbol'][:-3], '相对 SPY（百分点）': v}
                for r in selected
                for d, v in zip(days, r['path'])
            ]
            spec = dict(
                type='line',
                xField='日期',
                yField='相对 SPY（百分点）',
                seriesField='板块',
                data={'values': values},
                legends={'visible': True, 'orient': 'bottom'},
                point={'visible': False},
            )
            reply['card']['elements'].append(
                dict(tag='chart', chart_spec=spec, aspect_ratio='2:1', height='180px', preview=True)
            )
    return reply, focus
