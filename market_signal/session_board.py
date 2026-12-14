"""Read-only US session observations. A trading day can span two Beijing dates."""

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
import logging
from time import monotonic
from pydantic import AwareDatetime, PositiveFloat
from . import ratings, research_v4, watchlist
from .market_context import NY
from .evidence_contract import Contract
from .market_context import _price, load_settings
from .resource_store import ResourceNotFound, ResourceUnavailable, committed_resource, update_on_change
from .study import context_provider

BJ = ZoneInfo('Asia/Shanghai')
UTC = timezone.utc
INTERVAL = 60
LABELS = {'overnight': '夜盘', 'pre': '盘前', 'regular': '盘中', 'post': '盘后'}
FIELDS = {'overnight': 'overnight', 'pre': 'pre_market', 'regular': None, 'post': 'post_market'}
BENCHMARKS = {
    'SPY.US': '标普500 ETF',
    'QQQ.US': '纳指100 ETF',
    'SOXX.US': '半导体 ETF',
    'TLT.US': '长期美债 ETF',
    'GLD.US': '黄金 ETF',
    'USO.US': '原油基金',
}
log = logging.getLogger('market_signal.sessions')


class Tick(Contract):
    at: AwareDatetime
    price: PositiveFloat
    base: PositiveFloat | None
    pct: float | None


class Sample(Contract):
    day: date
    phase: str
    received: AwareDatetime
    quotes: dict[str, Tick]


def windows(day):
    cal = ratings.calendar()
    if not cal.is_session(day):
        return {}
    opening = cal.session_open(day).to_pydatetime().astimezone(NY)
    closing = cal.session_close(day).to_pydatetime().astimezone(NY)
    previous = day - timedelta(days=1)
    # Longbridge's separate overnight quote may already print at 20:00 ET.
    # Minute studies retain their stricter 21:00 ET boundary in equity_sessions.
    start = datetime.combine(previous, time(20), NY)
    early = datetime.combine(day, time(4), NY)
    return {
        'overnight': (start, early),
        'pre': (early, opening),
        'regular': (opening, closing),
        'post': (closing, closing + timedelta(hours=4)),
    }


def focus(now):
    local = now.astimezone(NY)
    day = local.date() + timedelta(days=int(local.time() >= time(20)))
    for phase, (start, end) in windows(day).items():
        if start <= now < end:
            return day, phase
    last = ratings.calendar().date_to_session(local.date(), direction='previous').date()
    return last, None


def bj(stamp):
    return stamp.astimezone(BJ).isoformat(timespec='seconds')


def clock(now, day=None):
    current, phase = focus(now)
    day = day or current
    bounds = windows(day)
    slots = [
        dict(
            phase=k,
            label=LABELS[k],
            start=bj(a),
            end=bj(b),
            state='pending' if now < a else 'ended' if now >= b else 'active',
        )
        for k, (a, b) in bounds.items()
    ]
    next_day = ratings.calendar().next_session(current).date()
    upcoming = next(
        (
            dict(label=LABELS[k], at=bj(a), day=str(d))
            for d in (current, next_day)
            for k, (a, _) in windows(d).items()
            if a > now
        ),
        None,
    )
    updates = {}
    if bounds:
        updates = {
            'pre': bj(bounds['regular'][0] - timedelta(hours=1)),
            'close': bj(bounds['regular'][1] + timedelta(minutes=15)),
        }
    return dict(
        as_of=bj(now),
        trade_day=str(day),
        active=phase if day == current else None,
        slots=slots,
        next_phase=upcoming,
        updates=updates,
        interval_seconds=INTERVAL,
    )


def universe():
    sectors = research_v4.sectors()
    try:
        stocks = {x.symbol: x.name for x in watchlist.list_followed()}
    except ResourceUnavailable:
        stocks = {}
    return sectors, stocks


def sample(rows, day, phase, now, settings):
    start, end = windows(day)[phase]
    quotes = {}
    for r in rows:
        raw = r if phase == 'regular' else r.get(FIELDS[phase])
        point = _price(raw, now, settings.quote_max_age_seconds)
        if not point or not point['as_of'] or not point['last_price']:
            continue
        stamp = datetime.fromisoformat(point['as_of'])
        # Providers may label the last trade exactly at the session close.
        if not start <= stamp <= min(end, now):
            continue
        if now < end and r.get('trade_status') not in (None, 'Normal'):
            continue
        quotes[r['symbol']] = Tick(
            at=stamp, price=point['last_price'], base=point['prev_close'], pct=point['change_pct']
        )
    return Sample(day=day, phase=phase, received=now, quotes=quotes)


def key(day, phase):
    return f'us-session-board/1.0:{day}:{phase}'


def latest_gap(day, slots):
    """Report long gaps between stored observations, without inferring their cause."""
    from .research_jobs import database

    keys = [key(day, s['phase']) for s in slots if s['state'] != 'pending']
    if not keys:
        return None
    placeholders = ','.join(['%s'] * len(keys))
    with database() as conn, conn.cursor() as cur:
        cur.execute(
            f"""SELECT earlier, later FROM (
                  SELECT LAG(checked_at_utc) OVER (PARTITION BY resource_key ORDER BY id) AS earlier,
                         first_seen_at_utc AS later
                  FROM msr_v1_resource WHERE resource_key IN ({placeholders})
                ) timings WHERE TIMESTAMPDIFF(SECOND,earlier,later)>%s
                ORDER BY later DESC LIMIT 1""",
            (*keys, 5 * INTERVAL),
        )
        row = cur.fetchone()
    if row:
        return dict(start=bj(row[0].replace(tzinfo=UTC)), end=bj(row[1].replace(tzinfo=UTC)))
    return None


def capture():
    from .context_provider import ProviderError

    settings = load_settings()
    sectors, stocks = universe()
    symbols = list({**BENCHMARKS, **sectors, **stocks})
    provider = context_provider()
    raw = []
    for offset in range(0, len(symbols), 20):
        try:
            raw.extend(provider.quotes(symbols[offset : offset + 20]))
        except ProviderError:
            continue
    now = datetime.now(UTC)
    day, active = focus(now)
    phases = [(day, phase, *bounds) for phase, bounds in windows(day).items()]
    if active == 'overnight':
        previous = ratings.calendar().previous_session(day).date()
        phases.append((previous, 'post', *windows(previous)['post']))
    for day, phase, start, end in phases:
        if now < start:
            continue
        name = key(day, phase)
        if now >= end:
            try:
                _, _, old = committed_resource(name, Sample)
                if datetime.fromisoformat(old['received']) >= end:
                    continue
            except ResourceNotFound:
                pass
        fresh = sample(raw, day, phase, now, settings)
        if not fresh.quotes:
            continue

        def merge(old, fresh=fresh, end=end):
            if old:
                before = Sample.model_validate(old)
                if before.received >= fresh.received:
                    return old
                for sym, tick in before.quotes.items():
                    if sym not in fresh.quotes or tick.at > fresh.quotes[sym].at:
                        fresh.quotes[sym] = tick
                if before.quotes == fresh.quotes and (before.received >= end) == (fresh.received >= end):
                    return old
            return fresh.model_dump(mode='json')

        update_on_change(
            name,
            merge,
            Sample,
            0,
            lambda _: False,
            source_as_of=lambda v: datetime.fromisoformat(v['received']),
        )


def summarize(snap, slot, now, sectors, stocks, settings):
    """Only compare within a single feed field and the tolerance at that phase's endpoint."""
    end = datetime.fromisoformat(slot['end'])
    cutoff = min(end, now)
    points = {}
    for symbol, name in {**BENCHMARKS, **sectors, **stocks}.items():
        tick = snap.quotes.get(symbol)
        if not tick:
            continue
        age = (cutoff - tick.at).total_seconds()
        valid = 0 <= age <= settings.quote_max_age_seconds and tick.pct is not None
        points[symbol] = dict(
            symbol=symbol,
            name=name,
            at=bj(tick.at),
            price=tick.price,
            pct=tick.pct if valid else None,
            relative_pp=None,
            valid=valid,
        )
    anchor = points.get('SPY.US')
    if anchor and anchor['valid']:
        for symbol, p in points.items():
            if (
                p['valid']
                and abs((snap.quotes[symbol].at - snap.quotes['SPY.US'].at).total_seconds())
                <= settings.max_quote_skew_seconds
            ):
                p['relative_pp'] = round(p['pct'] - anchor['pct'], 4)
    ranked = [points[s] for s in sectors if s in points and points[s]['relative_pp'] is not None]
    ranked.sort(key=lambda r: (-r['relative_pp'], r['symbol']))
    return dict(
        quotes=points,
        leaders=[p['symbol'] for p in ranked],
        covered=len(ranked),
        requested=len(sectors),
        received=bj(snap.received),
    )


def board(day=None):
    now = datetime.now(UTC)
    state = clock(now, day)
    sectors, stocks = universe()
    settings = load_settings()
    state.update(source='长桥', sectors=sectors, stocks=stocks)
    try:
        state['latest_gap'] = latest_gap(state['trade_day'], state['slots'])
    except ResourceUnavailable:
        state['latest_gap'] = None
    for slot in state['slots']:
        slot.update(quotes={}, leaders=[], covered=0, requested=len(sectors), received=None, revision=None)
        if slot['state'] == 'pending':
            continue
        try:
            revision, _, raw = committed_resource(key(state['trade_day'], slot['phase']), Sample)
            snap = Sample.model_validate(raw)
            if snap.received > now or str(snap.day) != state['trade_day'] or snap.phase != slot['phase']:
                continue
            slot.update(summarize(snap, slot, now, sectors, stocks, settings), revision=revision)
        except (ResourceNotFound, ResourceUnavailable):
            continue
    return state


def collect_loop(stop):
    previous = None
    while not stop.is_set():
        started = monotonic()
        now = datetime.now(UTC)
        try:
            day, phase = focus(now)
            if phase or previous != (day, phase):
                capture()
                previous = day, phase
        except Exception as exc:
            log.warning('US session refresh deferred (%s)', type(exc).__name__)
        # Recheck on the next wall-clock minute, including maintenance and DST transitions.
        elapsed = monotonic() - started
        stop.wait(max(1, INTERVAL - now.second - elapsed))
