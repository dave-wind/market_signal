"""Pair regular-session raw and forward closes with dated corporate actions and pinned vintages."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import json
from math import isclose
import re
from statistics import median
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field, PositiveFloat

from . import ratings, research_db
from .context_provider import DailySample, ProviderError, _number, clean_daily_rows
from .market_context import ROOT
from .resource_store import ResourceNotFound, committed_resource, publish_reference, update_on_change
from .study import context_provider
from .validation_models import ClosingSeries

PREFIX = "daily-price-quality/1.0:"
LATEST = PREFIX + "latest"
RETRY = timedelta(minutes=30)
FULL_RECHECK = timedelta(hours=6)
WINDOW = 64  # 63-session rating features need 64 regular closes.
SUPPLEMENT = 'daily-price-supplement/1.0:'


class DailySupplement(BaseModel):
    symbol: str
    generated_at: AwareDatetime
    source: Literal['Longbridge MCP candlesticks'] = 'Longbridge MCP candlesticks'
    raw: list[dict] = Field(min_length=1, max_length=1000)
    forward: list[dict] = Field(min_length=1, max_length=1000)


def import_mcp_bars(symbol, raw, forward):
    """Import an actual MCP observation once; later audits reuse its immutable revision."""
    if not re.fullmatch(r'[A-Z][A-Z0-9.-]*\.US', symbol):raise ValueError('无效标的')
    from .research_validation import latest_closed
    through = latest_closed()
    samples = [clean_daily_rows(rows, symbol, date(2000,1,1), through, adjust)
               for rows,adjust in ((raw,'none'),(forward,'forward'))]
    if (any(s.rejected or s.undated or not s.closes or len(s.closes)+s.duplicates != len(rows)
            for s,rows in zip(samples,(raw,forward))) or samples[0].closes.keys() != samples[1].closes.keys()):
        raise ValueError('补充行情必须包含已完成交易日的成对、无冲突常规日线')
    value = DailySupplement(symbol=symbol, generated_at=datetime.now(timezone.utc), raw=raw, forward=forward).model_dump(mode='json')
    return update_on_change(SUPPLEMENT+symbol,
        lambda prior: prior if prior and all(prior[k] == v for k,v in value.items() if k != 'generated_at') else value,
        DailySupplement, 0, lambda _:False, source_as_of=lambda r:datetime.fromisoformat(r['generated_at']))


def supplement_sample(sample, saved, symbol, start, end, adjust):
    imported = clean_daily_rows(saved['raw' if adjust == 'none' else 'forward'], symbol, start, end, adjust)
    result = DailySample(dict(sample.closes), dict(sample.rejected), sample.duplicates, sample.undated)
    for day in sample.closes.keys() & imported.closes.keys():
        if not isclose(sample.closes[day], imported.closes[day], rel_tol=1e-9, abs_tol=1e-6):
            result.rejected[day] = 'supplement_vintage_mismatch'
            result.closes.pop(day, None)
    for day, price in imported.closes.items():
        if day not in result.closes and day not in result.rejected:result.closes[day] = price
    return result


class Finding(BaseModel):
    day: date
    kind: str
    result: Literal["confirmed","unexplained","mismatch","unverified"]
    observed_factor: float | None = None
    expected_factor: float | None = None
    source_urls: list[str] = Field(default_factory=list)


class PriceCheck(BaseModel):
    # Each pair is (unadjusted close, forward-adjusted close), same session and collection.
    pairs: dict[date, tuple[PositiveFloat, PositiveFloat]]
    anchor_pair: tuple[PositiveFloat, PositiveFloat] | None = None
    missing: list[date]
    source_gaps: list[str]
    duplicates: int
    rejected: dict[date, list[str]]
    findings: list[Finding]
    blocked_days: list[date]
    blocked_edges: list[date]
    vintage: str
    changed_days: list[date]
    supplement_revision: int | None = None

    def status(self):
        if self.missing or self.source_gaps:
            return "incomplete"
        if self.rejected or self.changed_days or any(f.result != "confirmed" for f in self.findings):
            return "review"
        return "clean"


class Board(BaseModel):
    through: date
    generated_at: AwareDatetime
    full_checked_at: AwareDatetime | None = None
    sessions: list[date]
    anchor_day: date | None = None
    checks: dict[str, PriceCheck]
    status: Literal["clean","review","incomplete"]
    previous_through: date | None = None
    previous_revision: int | None = None
    validation_revisions: dict[str,int] = Field(default_factory=dict)


def action_factor(row, prior_close):
    if row["type"] == "split":
        match = re.search(r"(\d+(?:\.\d+)?)\s*-?for-?\s*(\d+(?:\.\d+)?)", row.get("content") or "", re.I)
        if match:
            new, old = map(float, match.groups())
            if new > 0 and old > 0:
                return old / new
    elif row.get("currency") == "USD":
        amounts = [_number(x.get("value_raw")) for x in row.get("data_kv") or []
                   if isinstance(x,dict) and x.get("type") == "ex-dividend"]
        if len(amounts) == 1 and amounts[0] and 0 < amounts[0] < prior_close:
            return 1 - amounts[0] / prior_close
    return None


def compare_vintage(pairs, previous):
    """A common scale change leaves all overlapping price returns intact within quote precision."""
    days = sorted(set(pairs) & set(previous))
    if len(days) < 2:
        return "insufficient_overlap", []
    revised = [d for d in days if previous[d][0] is not None and
               not isclose(pairs[d][0], previous[d][0], abs_tol=0.000001)]
    if revised:
        return "raw_revision", revised
    if all(isclose(pairs[d][1], previous[d][1], abs_tol=0.000001) for d in days):
        return "unchanged", []
    scale = median(pairs[d][1] / previous[d][1] for d in days)
    revised = [d for d in days if not isclose(pairs[d][1], scale * previous[d][1],
                                              rel_tol=0.00001, abs_tol=0.0015 * max(1, scale))]
    return ("return_revision", revised) if revised else ("uniform_rebase", [])


def analyze(sessions, raw, forward, actions, source_gaps, previous, anchor=None):
    expected = set(sessions)
    fetch_days = expected | ({anchor} if anchor else set())
    issues = defaultdict(list)
    for mode, sample in (("raw", raw), ("forward", forward)):
        for day, issue in sample.rejected.items():
            issues[day].append(mode + "/" + issue)
        if sample.undated:
            source_gaps = [*source_gaps, mode + "/invalid_date"]
        for day in sample.closes.keys() - fetch_days:
            issues[day].append(mode + "/non_session")
    paired = expected & raw.closes.keys() & forward.closes.keys()
    if raw.undated or forward.undated:
        paired.clear()
    pairs = {day: (raw.closes[day], forward.closes[day]) for day in sorted(paired)}
    anchor_pair = None
    if anchor is not None:
        if anchor in raw.closes and anchor in forward.closes and not raw.undated and not forward.undated:
            anchor_pair = (raw.closes[anchor], forward.closes[anchor])
        else:
            source_gaps = [*source_gaps, "anchor/missing"]
    findings, edges = [], []
    for i, day in enumerate(sessions):
        events = actions.get(day, [])
        kind = "+".join(e["type"] for e in events) or "factor"
        prior_pair = pairs.get(sessions[i-1]) if i else anchor_pair
        if day not in pairs or prior_pair is None:
            if events:
                findings.append(Finding(day=day, kind=kind, result="unverified",
                    source_urls=sorted({e['source_url'] for e in events if e.get('source_url')})))
            continue
        p0, f0 = prior_pair
        p1, f1 = pairs[day]
        factor = (f0 / p0) / (f1 / p1)
        # Price rounding in raw and adjusted candles can dominate small dividends on low prices.
        tolerance = 0.0005 + 0.0015 / min(f0, f1) + 0.005 / min(p0, p1)
        changed = not isclose(factor, 1, rel_tol=tolerance)
        if not events and not changed:
            continue
        target = action_factor(events[0], p0) if len(events) == 1 else None
        if target is None:
            result = "unverified" if events else "unexplained"
        else:
            result = "confirmed" if isclose(factor, target, rel_tol=tolerance) else "mismatch"
        if result in ("mismatch","unexplained") or (result == "unverified" and changed):
            edges.append(day)
        findings.append(Finding(day=day, kind=kind, result=result,
                                observed_factor=round(factor, 9), expected_factor=target,
                                source_urls=sorted({e['source_url'] for e in events if e.get('source_url')})))
    vintage, changed_days = compare_vintage(pairs, previous)
    # A missing raw comparator is an audit gap. It does not invalidate a structurally sound forward bar.
    blocked = expected if forward.undated or "forward/unavailable" in source_gaps else expected - forward.closes.keys()
    return PriceCheck(pairs=pairs, anchor_pair=anchor_pair, missing=sorted(expected-paired), source_gaps=sorted(source_gaps),
                      duplicates=raw.duplicates+forward.duplicates, rejected=dict(issues), findings=findings,
                      blocked_days=sorted(blocked), blocked_edges=edges, vintage=vintage, changed_days=changed_days)


def scope():
    from .minute_research import MACRO_PROXIES
    from .watchlist import list_followed
    sectors = ratings.sector_targets()
    books = ratings.editions(1, official=True)
    evidence = books[0].evidence.get("prices", {}) if books else {}
    # The v4 controls and the five cross-asset inputs share the same split/dividend audit.
    from .macro_assessment import SYMBOLS
    from .sector_news import settings as sector_settings
    try:
        cfg=sector_settings()
        proxies={s for item in cfg.topics for s in item.symbols} if cfg.enabled else set()
        if cfg.enabled and any(item.id=='agriculture' for item in cfg.topics):
            from .agriculture import FUNDS
            proxies.update(FUNDS)
    except (OSError,ValueError):
        proxies=set()  # An optional briefing config cannot stop core price collection.
    return set(sectors) | proxies | set(SYMBOLS) | set(MACRO_PROXIES) | set(evidence) | {row.symbol for row in list_followed()}


def calendars(provider, symbols, start, end):
    actions, gaps = defaultdict(lambda: defaultdict(list)), defaultdict(list)
    for offset in range(0, len(symbols), 10):
        batch = symbols[offset:offset+10]
        for kind in ("dividend","split"):
            try:
                events, complete = provider.action_calendar(kind, batch, start, end)
            except ProviderError:
                events, complete = [], False
            if not complete:
                for symbol in batch:
                    gaps[symbol].append(kind + "/incomplete")
            for day, event in events:
                items = actions[event["symbol"]][day]
                if event not in items:
                    items.append(event)
    # Public exchange notices supplement the feed; conflicting factors are never overwritten.
    for event in json.loads((ROOT/'config/verified_corporate_actions.json').read_text(encoding='utf-8')):
        day = date.fromisoformat(event['day'])
        if event['symbol'] not in symbols or not start <= day <= end:
            continue
        if date.fromisoformat(event['published_on']) > datetime.now(timezone.utc).date() or not event['source_url'].startswith('https://'):
            raise ValueError('公司行动公告的日期或来源无效')
        items = actions[event['symbol']][day]
        # A matching feed row gains the primary reference; a disagreement remains an audit gap.
        match = next((row for row in items if row['type'] == event['type'] and action_factor(row, 1) == action_factor(event, 1)), None)
        if match is not None:match['source_url'] = event['source_url']
        else:items.append(event)
    return actions, gaps


def read_board(through=None, revision=None):
    return committed_resource(PREFIX + str(through) if through else LATEST, Board, revision)


def baseline(through, old):
    """Pin the previous session audit, or the exact stored validation candles on the first run."""
    from . import research_validation as validation
    if old:
        prior_day, prior_id, pins = old["previous_through"], old["previous_revision"], old["validation_revisions"]
    else:
        prior_day = prior_id = None
        pins = {}
        try:
            with research_db.connect_from_env() as conn, conn.cursor() as cur:
                cur.execute("SELECT resource_key,id FROM msr_v1_resource WHERE resource_key LIKE %s AND resource_key<%s "
                            "ORDER BY resource_key DESC,id DESC LIMIT 1", (PREFIX+"2%", PREFIX+str(through)))
                row = cur.fetchone()
            if row:
                prior_day, prior_id = row[0][len(PREFIX):], row[1]
            else:
                saved = validation.latest()
                if date.fromisoformat(saved["data_through"]) <= through:
                    pins = saved["source_price_revisions"]
        except ResourceNotFound:
            pass
    if prior_day:
        board = Board.model_validate(read_board(prior_day, prior_id)[2])
        return prior_day, prior_id, {}, {s: c.pairs for s,c in board.checks.items()}
    previous = {}
    if pins:
        ids = tuple(pins.values())
        with research_db.connect_from_env() as conn, conn.cursor() as cur:
            cur.execute("SELECT id,resource_key FROM msr_v1_resource WHERE id IN (" + ",".join(["%s"]*len(ids)) + ")", ids)
            keys = dict(cur.fetchall())
        for symbol, revision in pins.items():
            if revision in keys:
                series = ClosingSeries.model_validate(committed_resource(keys[revision], ClosingSeries, revision)[2])
                if series.symbol == symbol:
                    previous[symbol] = {day:(None, price) for day,price in series.closes.items()}
    return None, None, pins, previous


def refresh(through=None, extra=(), *, force=False):
    from .research_validation import latest_closed
    last = latest_closed()
    through = through or last
    cal = ratings.calendar()
    if through > last or not cal.is_session(through):
        raise ValueError("仅核验已完成的常规交易日")
    symbols = scope() | set(extra)
    key = PREFIX + str(through)
    def full_due(board):
        return datetime.now(timezone.utc) >= datetime.fromisoformat(board.get("full_checked_at") or board["generated_at"]) + FULL_RECHECK
    def covers(board):
        return not force and bool(board.get("anchor_day")) and len(board["sessions"]) == WINDOW and symbols <= board["checks"].keys() and not full_due(board)
    try:
        revision, checked, cached = read_board(through)
        if covers(cached) and (cached["status"] == "clean" or datetime.now(timezone.utc) < checked + RETRY):
            publish_reference(LATEST, key, Board, revision)
            return cached
    except ResourceNotFound:
        pass
    def build(old):
        codes = sorted(symbols | set(old["checks"] if old else ()))
        sessions = list(cal.sessions_in_range(cal.session_offset(through,1-WINDOW), through).date)
        anchor = cal.previous_session(sessions[0]).date()
        checks = {}
        recheck = bool(old and (force or full_due(old)))
        if old and not recheck and old.get("anchor_day") == str(anchor) and len(old["sessions"]) == WINDOW:
            for code, value in old["checks"].items():
                row = PriceCheck.model_validate(value)
                if row.status() == "clean":
                    checks[code] = row
        needed = [code for code in codes if code not in checks]
        provider = context_provider()
        actions, gaps = calendars(provider, needed, sessions[0], through)
        prior_day, prior_id, pins, previous = baseline(through, old)
        if recheck:
            prior_day, prior_id, pins = through, read_board(through)[0], {}
            previous = {code:PriceCheck.model_validate(row).pairs for code,row in old["checks"].items()}
        def one(code):
            errors = list(gaps[code])
            supplement = None
            def fetch(adjust):
                nonlocal supplement
                try:
                    sample = provider.daily_close_sample(code, anchor, through, adjust, required=[anchor, *sessions])
                except ProviderError:
                    errors.append(("raw" if adjust=="none" else "forward") + "/unavailable")
                    sample = DailySample()
                if set([anchor, *sessions]) - sample.closes.keys():
                    try:
                        supplement = supplement or committed_resource(SUPPLEMENT+code, DailySupplement)
                        sample = supplement_sample(sample, supplement[2], code, anchor, through, adjust)
                    except ResourceNotFound:
                        pass
                return sample
            result = analyze(sessions, fetch("none"), fetch("forward"), actions[code], errors, previous.get(code, {}), anchor)
            result.supplement_revision = supplement[0] if supplement else None
            return result
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="daily-price-quality") as pool:
            checks.update(zip(needed, pool.map(one, needed)))
        checks = {code:checks[code] for code in codes}
        states = {row.status() for row in checks.values()}
        status = "incomplete" if "incomplete" in states else "review" if "review" in states else "clean"
        full_checked = datetime.now(timezone.utc) if not old or recheck else old.get("full_checked_at") or old["generated_at"]
        result = Board(through=through, generated_at=datetime.now(timezone.utc), full_checked_at=full_checked, sessions=sessions, anchor_day=anchor, checks=checks,
                       previous_through=prior_day, previous_revision=prior_id, validation_revisions=pins,
                       status=status).model_dump(mode="json")
        if old and all(old.get(k) == value for k,value in result.items() if k != "generated_at"):
            return old
        return result
    result = update_on_change(key, build, Board, int(RETRY.total_seconds()), covers, lock_seconds=90,
                              source_as_of=lambda b: datetime.fromisoformat(b["generated_at"]))
    publish_reference(LATEST, key, Board)
    return result


def next_missed(saved, through):
    if not saved or min(saved) >= through:
        return None
    sessions = ratings.calendar().sessions_in_range(min(saved), through).date
    return next((d for d in sessions if d < through and d not in saved), None)


def scheduled_tick():
    """Serve the latest close first, then recover one missed session per background tick."""
    from .research_validation import latest_closed
    through = latest_closed()
    refresh(through)
    from .paper_ledger import pending_gap
    gap=pending_gap()
    if gap and gap.day<=through:
        refresh(gap.day,gap.symbols)
    with research_db.connect_from_env() as conn, conn.cursor() as cur:
        cur.execute("SELECT DISTINCT resource_key FROM msr_v1_resource WHERE resource_key LIKE %s AND resource_key<=%s",
                    (PREFIX+"2___-__-__", PREFIX+str(through)))
        saved = {date.fromisoformat(row[0][len(PREFIX):]) for row in cur.fetchall()}
    missed = next_missed(saved, through)
    if missed is not None:
        refresh(missed)


def verified_inputs(through, symbols):
    """Return the exact committed inputs used for a new live decision or validation."""
    refresh(through, symbols)
    revision, _, data = read_board(through)
    return revision, Board.model_validate(data)


def disputed_edges(series, board, check):
    """The actual scoring series may have a different scale. Compare returns on adjacent sessions."""
    last_scale = last_price = None
    edges = set(check.blocked_edges)
    for day in board.sessions:
        pair = check.pairs.get(day)
        price = series.get(day)
        if pair is None or price is None:
            last_scale = None
            continue
        scale = price / pair[1]
        if last_scale is not None and not isclose(scale, last_scale, rel_tol=0.00001+0.003/min(price,last_price,pair[1])):
            edges.add(day)
        last_scale, last_price = scale, price
    return edges


def apply_to_capture(capture, board):
    """Quarantine disputed return edges, leaving the close usable for later, independent entries."""
    prices = dict(capture.closes)
    edges, gaps = {}, list(capture.gaps)
    for symbol, series in prices.items():
        row = board.checks.get(symbol)
        if row is None:
            continue
        bad = set(row.blocked_days) & series.keys()
        invalid_edges = sorted(day for day in disputed_edges(series, board, row) if capture.start < day <= capture.end)
        if bad:
            prices[symbol] = {d:p for d,p in series.items() if d not in bad}
        if invalid_edges:
            edges[symbol] = invalid_edges
        if bad or invalid_edges:
            gaps.append(f"{symbol} 日线核验隔离 {len(bad)} 个收盘、{len(invalid_edges)} 段跨日收益")
    return capture.model_copy(update={"closes":prices, "blocked_edges":edges, "gaps":gaps})
