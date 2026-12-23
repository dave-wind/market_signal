"""Forward-only observations. One representative per sector and at most three open studies."""

from datetime import UTC, date, datetime, timedelta
from pydantic import AwareDatetime
from . import ratings, research_metrics, sector_discovery as discovery
from .evidence_contract import Contract
from .rating_review import first_entry
from .research_validation import latest_closed
from .resource_store import ResourceNotFound, ResourceUnavailable, committed_resource, read_resource
from .price_quality import read_board, Board

RANK = discovery.VERSION + '/ranking/'
PREFIX = discovery.VERSION + '/pick/'
CHECK = discovery.VERSION + '/watch/'
CAP = 3


class Ranking(Contract):
    through: date
    observed_at: AwareDatetime
    top: list[str]
    universe: list[str]
    model_version: str
    inputs: dict
    pins: dict[str, int]


class Pick(Contract):
    observed_at: AwareDatetime
    through: date
    symbol: str
    name: str
    sector: str
    sector_name: str
    model_version: str
    pins: dict[str, int]
    details: dict
    identity_source: str


class Check(Contract):
    day: date
    price_revision: int
    reclaim: bool


def _archives(prefix, now, active=False):
    from .research_jobs import database

    cal = ratings.calendar()
    end = latest_closed(now)
    # A bounded range of decision dates, never a limit on unrelated resources.
    window = cal.session_offset(end, -25 if active else -120).date()
    with database() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT id,resource_key,first_seen_at_utc FROM msr_v1_resource '
            'WHERE resource_key >= %s AND resource_key < %s AND first_seen_at_utc<=%s ORDER BY id',
            (prefix + str(window), prefix + '~', now.astimezone(UTC).replace(tzinfo=None)),
        )
        return cur.fetchall()


def observations(now, *, active=False):
    cal = ratings.calendar()
    end = latest_closed(now)
    entries = _archives(PREFIX, now, active)
    result = []
    for rid, key, first in entries:
        p = Pick.model_validate(committed_resource(key, Pick, rid)[2])
        at = first.replace(tzinfo=UTC)
        if key != PREFIX + str(p.through) + '/' + p.sector or not p.observed_at <= at <= now:
            continue
        entry = first_entry(p.observed_at, at)
        due = cal.session_offset(entry, 20).date()
        if not active or due > end:
            result.append((rid, p, at, entry, due))
    return result


def record(view, row, active):
    if len(active) >= CAP or row['symbol'] not in view['top']:
        return
    if (
        row['state'] not in ('confirmed', 'reclaim', 'extended')
        or not row['leaders']
        or row['rating']['streak'] < 2
        or not row['report_date']
    ):
        return
    sector = row['symbol']
    symbol = row['leaders'][0]
    if any(p.sector == sector or p.symbol == symbol for _, p, *_ in active):
        return
    # Classification is checked before adding an inferred stock to the local research scope.
    from .research_service import security_identity

    meta = security_identity(symbol, discovery.context_provider())
    if meta.get('kind') != 'stock' or meta.get('symbol') != symbol:
        return
    now = datetime.now(UTC)
    if str(latest_closed(now)) != view['through'] or now - datetime.fromisoformat(
        view['as_of']
    ) > timedelta(minutes=2):
        return
    pick = Pick(
        observed_at=now,
        through=view['through'],
        symbol=symbol,
        name=meta['name'],
        sector=sector,
        sector_name=row['name'],
        model_version=view['model_version'],
        pins=view['revisions'],
        details=row,
        identity_source=meta.get('classification_source') or meta['source'],
    )
    # Immutable daily key prevents restarts, intraday reruns or UI reads multiplying the sample.
    return read_resource(
        PREFIX + view['through'] + '/' + sector, lambda: pick.model_dump(mode='json'), Pick, None
    )


def checked_prices(day, symbol, now):
    rev, _, raw = read_board(day)
    q = Board.model_validate(raw)
    if q.through != day or q.generated_at > now:
        raise ResourceNotFound('缺少可见的收盘核验')
    supplement = None
    if symbol not in q.checks:
        supplement, _, data = committed_resource(discovery.EXTRA + str(day), discovery.ExtraPrices)
        extra = discovery.ExtraPrices.model_validate(data)
        if extra.through != day or extra.observed_at > now:
            raise ResourceNotFound('补充日线尚未可见')
        if symbol in extra.checks:
            q.checks[symbol] = extra.checks[symbol]
    return rev, supplement, q


def tick():
    now = datetime.now(UTC)
    active = observations(now, active=True)
    day = latest_closed(now)
    for rid, p, _, entry, _ in active:
        if entry > day:
            continue

        def check():
            rev, _, q = checked_prices(day, p.symbol, now)
            days = q.sessions[-21:]
            if q.through != day or len(days) != 21 or q.generated_at > datetime.now(UTC):
                raise ResourceUnavailable('等待收盘核验')
            a, b = [discovery._series(q, s, days) for s in (p.symbol, p.sector)]
            if not a or not b:
                raise ResourceUnavailable('代表股或行业数据不足')
            if latest_closed() != day:
                raise ResourceUnavailable('交易日已切换')
            return Check(day=day, price_revision=rev, reclaim=discovery.reclaimed(a, b)).model_dump(
                mode='json'
            )

        try:
            read_resource(f'{CHECK}{rid}/{day}', check, Check, None)
        except ResourceUnavailable:
            continue
    view = discovery.board()
    if str(day) != view['through']:
        return
    # Freeze the first screen of this close, including non-selected sectors for comparison.
    inputs = {
        r['symbol']: {k: r[k] for k in ('metrics', 'covered', 'above', 'rating', 'leaders', 'state')}
        for r in view['rows']
    }
    rank = Ranking(
        through=day,
        observed_at=view['as_of'],
        top=view['top'],
        model_version=ratings.VERSION,
        universe=[s for s, x in inputs.items() if x['metrics']],
        inputs=inputs,
        pins=view['revisions'],
    )
    if 'members' not in rank.pins:
        return
    saved = read_resource(RANK + str(day), lambda: rank.model_dump(mode='json'), Ranking, None)
    for sector in view['top']:
        if sector not in saved['top']:
            continue
        row = next(r for r in view['rows'] if r['symbol'] == sector)
        if row['leaders'] != saved['inputs'][sector]['leaders']:
            continue
        try:
            if record(view, row, active):
                active = observations(datetime.now(UTC), active=True)
        except (ResourceUnavailable, RuntimeError, LookupError, ValueError, OSError):
            continue


def rank_score(now, through):
    cal = ratings.calendar()
    days = hits = observed = missed = empty = pending = 0
    spreads = []
    records = []
    first_due = None
    for rid, key, ts in _archives(RANK, now):
        rank = Ranking.model_validate(committed_resource(key, Ranking, rid)[2])
        if rank.model_version != ratings.VERSION:
            continue
        record = dict(
            revision=rid,
            through=str(rank.through),
            top=rank.top,
            pins=rank.pins,
            recorded_at=ts.replace(tzinfo=UTC).isoformat(),
            status='empty',
        )
        records.append(record)
        if not rank.top:
            empty += 1
            continue
        entry = first_entry(rank.observed_at, ts.replace(tzinfo=UTC))
        due = cal.session_offset(entry, 20).date()
        record.update(entry=str(entry), due=str(due), status='pending')
        if due > through:
            first_due = first_due or str(due)
            pending += 1
            continue
        record['status'] = 'missing'
        try:
            price_revision, _, raw = read_board(due)
            q = Board.model_validate(raw)
        except ResourceNotFound:
            missed += 1
            continue
        window = list(cal.sessions_in_range(entry, due).date)
        codes = [*rank.universe, discovery.SPY]
        if (
            q.through != due
            or q.generated_at > now
            or any(not discovery._series(q, s, window) for s in codes)
        ):
            missed += 1
            continue
        changes = {s: research_metrics.returns(q, s, window) for s in codes}
        hits += sum(changes[s] > changes[discovery.SPY] for s in rank.top)
        observed += len(rank.top)
        days += 1
        spreads.append(
            sum(changes[s] for s in rank.top) / len(rank.top)
            - sum(changes[s] for s in rank.universe) / len(rank.universe)
        )
        record.update(
            status='observed',
            outcome_revision=price_revision,
            excess_all=round(spreads[-1], 4),
            excess_spy={s: round(changes[s] - changes[discovery.SPY], 4) for s in rank.top},
        )
    return dict(
        days=days,
        positive=hits,
        total=observed,
        missing=missed,
        pending=pending,
        empty=empty,
        first_due=first_due,
        records=records[::-1],
        excess_all=round(sum(spreads) / days, 4) if days else None,
    )


def _waiting(rid, entry, due, now):
    """Include the cost of never seeing a trigger. An unobserved day is not a negative signal."""
    cal = ratings.calendar()
    for day in cal.sessions_in_range(entry, due).date[:-1]:
        next_day = cal.next_session(day).date()
        if now < cal.session_close(day):
            return 'pending', None
        try:
            _, seen, raw = committed_resource(f'{CHECK}{rid}/{day}', Check)
        except ResourceNotFound:
            return ('missing' if now >= cal.session_close(next_day) else 'pending'), None
        if not (cal.session_close(day) < seen < cal.session_close(next_day)) or raw['day'] != str(day):
            return 'missing', None
        if raw['reclaim']:
            return 'triggered', next_day
    return 'no_trigger', None


def outcomes(q, p, entry, due, wait_state, wait_date):
    days = list(ratings.calendar().sessions_in_range(entry, due).date)
    if q.through != due or any(
        not discovery._series(q, s, days) for s in (p.sector, p.symbol, discovery.SPY)
    ):
        return None
    sector, stock, spy = (
        research_metrics.returns(q, s, days) for s in (p.sector, p.symbol, discovery.SPY)
    )
    wait = None
    if wait_state == 'triggered' and wait_date in days:
        wait = research_metrics.returns(q, p.symbol, days[days.index(wait_date) :])
    elif wait_state == 'no_trigger':
        wait = 0.0
    return discovery._rounded(
        dict(
            sector_pct=sector,
            stock_pct=stock,
            spy_pct=spy,
            sector_excess=sector - spy,
            stock_excess=stock - sector,
            wait_pct=wait,
            wait_gain=wait - stock if wait is not None else None,
            missed_rise=wait_state == 'no_trigger' and stock > 0,
        )
    )


def scorecard(now=None):
    now = now or datetime.now(UTC)
    through = latest_closed(now)
    cal = ratings.calendar()
    rows = []
    for rid, p, at, entry, due in observations(now):
        state, wait_day = _waiting(rid, entry, due, now)
        results = {}
        for h in (1, 5, 20):
            target = cal.session_offset(entry, h).date()
            status = 'pending' if target > through else 'missing'
            values = rev = extra = None
            if target <= through:
                try:
                    rev, extra, audit = checked_prices(target, p.symbol, now)
                    values = outcomes(audit, p, entry, target, state if h == 20 else None, wait_day)
                    if values:
                        status = 'observed'
                except ResourceNotFound:
                    pass
            results[str(h)] = dict(
                day=str(target), status=status, revision=rev, extra_revision=extra, values=values
            )
        rows.append(
            dict(
                revision=rid,
                recorded_at=at.isoformat(),
                symbol=p.symbol,
                sector=p.sector,
                name=p.name,
                sector_name=p.sector_name,
                entry=str(entry),
                due=str(due),
                pins=p.pins,
                rating_revision=p.details['rating']['revision'],
                model_version=p.model_version,
                wait_state=state,
                wait_day=str(wait_day) if wait_day else None,
                results=results,
            )
        )
    mature = [
        x['results']['20']['values']
        for x in rows
        if x['model_version'] == ratings.VERSION and x['results']['20']['values']
    ]

    def tally(k):
        valid = [x[k] for x in mature if x[k] is not None]
        return dict(positive=sum(v > 0 for v in valid), total=len(valid), flat=sum(v == 0 for v in valid))

    return dict(
        through=str(through),
        version=discovery.VERSION,
        model_version=ratings.VERSION,
        rows=rows[::-1],
        ranking=rank_score(now, through),
        sector=tally('sector_excess'),
        stock=tally('stock_excess'),
        wait=tally('wait_gain'),
        missed=sum(x['missed_rise'] for x in mature),
        validated_predictive_edge=False,
        probability_up=None,
    )
