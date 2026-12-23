"""Prospective 1–5 session trend research. Inputs to these calculations are frozen by the monitor."""
from datetime import date, datetime, timedelta
from functools import lru_cache
from math import ceil
from statistics import median, stdev
from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, model_validator

from .equity_sessions import NY, overnight_regime, session
from .evidence_contract import Contract
from .event_store import digest

VERSION = 'turning-points/1.0.0'
INTERVAL = timedelta(minutes=15)
LAG = timedelta(minutes=1)
HORIZON = 5
TREND_CUT = .25
MIN_COVERAGE = .6
MIN_ACTIVITY = .2
MIN_CONTROLS = 3
VOL_DAYS = 20
Symbol = Annotated[str, Field(pattern=r'^[A-Z0-9][A-Z0-9.-]{0,18}\.US$')]
Trend = Literal['up', 'down', 'range', 'mixed', 'insufficient']
Side = Literal['up', 'down']
Phase = Literal['overnight', 'pre', 'regular', 'post']


class Sector(Contract):
    name: str = Field(min_length=1)
    proxy: Symbol
    market: Symbol
    members: list[Symbol] = Field(min_length=3)
    targets: list[Symbol]
    macro_exposure: float = Field(ge=-1, le=1)
    basis: str = Field(min_length=1)

    @model_validator(mode='after')
    def distinct_roles(self):
        membership = set(self.members)
        if (self.proxy == self.market or {self.proxy, self.market} & membership
                or len(membership) != len(self.members) or not set(self.targets) <= membership
                or len(set(self.targets)) != len(self.targets)):
            raise ValueError('行业、市场代理与抽样股票须各自唯一，跟踪股须属于样本')
        return self

    @property
    def cohort(self):
        return digest([VERSION, self.model_dump(mode='json')])[:20]


class Plan(Contract):
    model_version: Literal['turning-points/1.0.0']
    sectors: list[Sector] = Field(min_length=1)

    @model_validator(mode='after')
    def unique_subjects(self):
        subjects = [s for sector in self.sectors for s in [sector.proxy, *sector.targets]]
        if len(subjects) != len(set(subjects)):
            raise ValueError('每个跟踪标的须登记唯一的行业参照')
        return self


class Bar(Contract):
    start: AwareDatetime
    phase: Phase
    open: float = Field(gt=0)
    close: float = Field(gt=0)
    volume: int = Field(ge=0)


class PhaseMove(Contract):
    start: AwareDatetime
    end: AwareDatetime
    open: float | None = None
    close: float | None = None

    @property
    def change(self):
        return pct(self.close,self.open) if self.open and self.close else None


class Tape(Contract):
    current: Bar | None = None
    session_open: float | None = None
    controls: list[Bar] = Field(default_factory=list)
    received_at: AwareDatetime
    source_hash: str | None = None
    phase_moves: dict[Phase, PhaseMove] = Field(default_factory=dict)
    issue: str | None = None


class Macro(Contract):
    revision: int | None = None
    as_of: AwareDatetime | None = None
    checked_at: AwareDatetime | None = None
    status: str = 'unavailable'
    score: float | None = None
    outlook: str = ''
    factors: list[dict] = Field(default_factory=list)
    releases: list[dict] = Field(default_factory=list)
    upcoming: list[dict] = Field(default_factory=list)


class Warning(Contract):
    candidate: Side | None = None
    falsifier: str = ''
    origin: AwareDatetime | None = None
    direction: Side | None = None
    expires_at: AwareDatetime | None = None
    state: Literal['none', 'started', 'tracking', 'invalidated', 'expired'] = 'none'
    confirmation_frequency: float | None = Field(default=None,ge=0,le=1)
    pooled_frequency: float | None = Field(default=None,ge=0,le=1)
    training_revisions: list[int] = Field(default_factory=list)
    training_audit: int | None = None


class Call(Warning):
    symbol: str
    benchmark: str
    sector: str
    market: str
    cohort: str
    kind: Literal['stock', 'sector']
    trend: Trend = 'insufficient'
    relative_trend: Trend = 'insufficient'
    absolute_warning: Warning = Field(default_factory=Warning)
    factors: dict[str, float | int | None] = Field(default_factory=dict)
    eligible_peers: list[str] = Field(default_factory=list)
    peer_gaps: dict[str,str] = Field(default_factory=dict)
    peer_total: int = 0
    reasons: list[str] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    prices: dict[str, float] = Field(default_factory=dict)
    phase_history: list[dict] = Field(default_factory=list)
    published_scenario: str | None = None
    scenario_model_version: str | None = None

    @property
    def scenario(self):
        if self.published_scenario:
            return self.published_scenario
        if self.trend not in ('up','down'):
            return self.trend
        up = self.trend == 'up'
        sign = 1 if up else -1
        f = self.factors
        if sign * f['prior_5d_absolute_pct'] < 0:
            return 'rebound' if up else 'pullback'
        breadth = f['up_share' if up else 'down_share']
        supporting = sum(r['absolute_pct'] is not None and sign*r['absolute_pct'] > 0 for r in self.phase_history)
        if (self.relative_trend == self.trend and breadth >= MIN_COVERAGE and sign*f['absolute_pct'] > 0
                and (supporting >= 2 or not self.phase_history)):
            return 'strengthening' if up else 'weakening'
        return 'up_watch' if up else 'down_watch'


class Window(Contract):
    model_version: str = VERSION
    end: AwareDatetime
    evaluated_at: AwareDatetime
    trade_day: date | None
    phase: Phase | None
    reference_day: date | None
    daily_revision: int | None = None
    plan: Plan
    extra_groups: dict[str,Sector] = Field(default_factory=dict)
    macro: Macro
    tape: dict[str, Tape] = Field(default_factory=dict)
    events: dict[str, list[dict]] = Field(default_factory=dict)
    price_exclusions: dict[str,str] = Field(default_factory=dict)
    event_issue: str | None = None
    calls: dict[str, Call]
    issue: str | None = None
    probability_up: None = None


def pct(last, first):
    return 100 * (last / first - 1)


def clipped(value):
    return max(-1., min(1., value))


def standardized(value, sample):
    """Median and scaled MAD from earlier, time-matched traded bars. A flat sample has no scale."""
    if len(sample) < MIN_CONTROLS:
        return None
    center = median(sample)
    scale = 1.4826 * median(abs(x - center) for x in sample) or stdev(sample)
    return None if scale < .005 else (value - center) / scale


def factor_mix(terms):
    valid = [(w, x) for w, x in terms if x is not None]
    return sum(w * clipped(x) for w, x in valid) / sum(w for w, _ in valid)


def phase_open(day, phase, cal):
    from datetime import time
    if phase == 'regular':
        return cal.session_open(day).to_pydatetime()
    if phase == 'post':
        return cal.session_close(day).to_pydatetime()
    if phase == 'pre':
        return datetime.combine(day, time(4), NY)
    previous = day - timedelta(days=1)
    return datetime.combine(previous, time(21 if overnight_regime(datetime.combine(previous, time(21), NY)) == 'exchange_23h' else 20), NY)


@lru_cache(maxsize=96)
def phase_windows(end):
    from .ratings import calendar
    cal=calendar()
    day,_=session(end-INTERVAL)
    windows={}
    for d in (cal.previous_session(day).date(),day):
        openings=[(p,phase_open(d,p,cal)) for p in ('overnight','pre','regular','post')]
        for (p,start),stop in zip(openings,[t for _,t in openings[1:]]+[openings[-1][1]+timedelta(hours=4)]):
            if start+INTERVAL <= end:
                windows[p]=(start,min(stop,end))
    return windows


def select_tape(bars, end, received, source_hash, cal):
    if end > received:
        return Tape(received_at=received,source_hash=source_hash,issue='窗口尚未完成')
    start = end - INTERVAL
    day, phase = session(start)
    trail={}
    for p,(opening,finish) in phase_windows(end).items():
        first,last=bars.get(opening),bars.get(finish-INTERVAL)
        trail[p]=PhaseMove(start=opening,end=finish,
                           open=first.open if first and first.phase==p and first.volume>0 else None,
                           close=last.close if last and last.phase==p and last.volume>0 else None)
    current = bars.get(start)
    if not current or current.phase != phase or current.volume <= 0:
        return Tape(received_at=received, source_hash=source_hash, phase_moves=trail, issue='本窗口缺少同步完成且有成交的行情')
    clock = start.astimezone(NY).time()
    controls = []
    for stamp, bar in sorted(bars.items()):
        if bar.phase != phase or stamp >= start or stamp.astimezone(NY).time() != clock or bar.volume <= 0:
            continue
        history_phase = session(stamp)
        if not history_phase or history_phase[0] >= day or history_phase[1] != phase:
            continue
        if phase == 'overnight' and overnight_regime(stamp) != overnight_regime(start):
            continue
        controls.append(bar)
    opening = bars.get(phase_open(day, phase, cal))
    return Tape(current=current, session_open=opening.open if opening and opening.phase == phase and opening.volume > 0 else None,
                controls=controls[-10:], received_at=received, source_hash=source_hash,phase_moves=trail)


def clean_prices(check, days):
    if (not check or set(days) & set(check.blocked_days) or set(days[1:]) & set(check.blocked_edges)
            or any(d not in check.pairs for d in days)):
        return None
    return [check.pairs[d][1] for d in days]


def classify(score, daily_z, impulse_z):
    if score >= TREND_CUT:
        return 'up'
    if score <= -TREND_CUT:
        return 'down'
    if abs(daily_z) <= .55 and impulse_z is not None and abs(impulse_z) <= .75:
        return 'range'
    return 'mixed'


def assess(group, symbol, tape, checks, days, macro, excluded=()):
    stock = symbol != group.proxy
    bench = group.proxy if stock else group.market
    peers = [s for s in group.members if s != symbol]
    call = Call(symbol=symbol, benchmark=bench, sector=group.proxy, market=group.market, cohort=group.cohort,
                kind='stock' if stock else 'sector', peer_total=len(peers),scenario_model_version='short-trend-scenarios/1.1')
    for p,move in sorted((tape[symbol].phase_moves if symbol in tape else {}).items(),key=lambda x:x[1].end):
        def change(s):
            other=tape[s].phase_moves.get(p) if s in tape else None
            return other.change if other and (other.start,other.end)==(move.start,move.end) else None
        own_move,reference=move.change,change(bench)
        call.phase_history.append(dict(phase=p,end=move.end.isoformat(),absolute_pct=own_move,
                                       sector_pct=change(group.proxy),market_pct=change(group.market),
                                       relative_pp=own_move-reference if own_move is not None and reference is not None else None))
    if len(days) != VOL_DAYS + 1:
        call.gaps.append('常规日线历史不足')
        return call
    last = days[-1]
    quoted = {s: t.current for s, t in tape.items() if t.current and s not in excluded}
    call.prices = {s: quoted[s].close for s in {symbol, bench, group.market} if s in quoted}
    available = {s for s in quoted if s in checks and last in checks[s].pairs and last not in checks[s].blocked_days}
    for peer in peers:
        if peer not in available:
            reason=excluded.get(peer) if isinstance(excluded,dict) else None
            call.peer_gaps[peer]=reason or (tape[peer].issue if peer in tape else None) or '同步成交或参考收盘未经核验'
    own_daily = clean_prices(checks.get(symbol), days)
    bench_daily = clean_prices(checks.get(bench), days)
    if not {symbol, bench, group.proxy, group.market} <= available or not own_daily or not bench_daily:
        call.gaps.append('标的、行业或市场缺同步价格、连续核验日线，或跨公司行动的价格基准待核验')
        return call
    day_ret = {s: pct(quoted[s].close, checks[s].pairs[last][0]) for s in available}
    members = [s for s in peers if s in available]
    call.eligible_peers = members
    if len(members) < max(2, ceil(len(peers) * MIN_COVERAGE)):
        call.gaps.append(f'有效同业 {len(members)}/{len(peers)}，未达到登记覆盖要求')
        return call
    if len(members) != len(peers):
        call.gaps.append('未通过行情或参考价核验的同业已从广度分母中剔除')
    own, ref = quoted[symbol], quoted[bench]
    r1 = [pct(b,a) for a,b in zip(own_daily, own_daily[1:])]
    rb = [pct(b,a) for a,b in zip(bench_daily, bench_daily[1:])]
    vola, rel_vola = stdev(r1), stdev(x-y for x,y in zip(r1,rb))
    if min(vola, rel_vola) < .005:
        call.gaps.append('历史波动缺少可辨别尺度')
        return call
    impulse = pct(own.close, own.open)
    rel_impulse = impulse - pct(ref.close, ref.open)
    ratios = [x/y for x,y in zip(own_daily[-6:],bench_daily[-6:])]
    close_break = 1 if ratios[-1] > max(ratios[:-1]) else -1 if ratios[-1] < min(ratios[:-1]) else 0
    reference_controls = {b.start: b for b in tape[bench].controls}
    controls = tape[symbol].controls
    paired = [(b,reference_controls[b.start]) for b in controls if b.start in reference_controls]
    abs_z = standardized(impulse, [pct(b.close,b.open) for b in controls])
    rel_z = standardized(rel_impulse, [pct(b.close,b.open)-pct(r.close,r.open) for b,r in paired])
    volume_ratio = own.volume / median(b.volume for b in controls) if len(controls) >= MIN_CONTROLS else None
    abs_share = sum(day_ret[s] > 0 for s in members)/len(members)
    down_share = sum(day_ret[s] < 0 for s in members)/len(members)
    win_share = sum(day_ret[s] > day_ret[group.market] for s in members)/len(members)
    lose_share = sum(day_ret[s] < day_ret[group.market] for s in members)/len(members)
    relative = day_ret[symbol] - day_ret[bench]
    sector_move = day_ret[group.proxy] - day_ret[group.market]
    trailing = pct(own_daily[-1],own_daily[-6]) - pct(bench_daily[-1],bench_daily[-6])
    market_factor = None if macro.score is None else macro.score * group.macro_exposure
    absolute_score = factor_mix([(.45, day_ret[symbol]/vola), (.25, abs_z), (.20, abs_share-down_share), (.10, market_factor)])
    relative_terms = [(.40, relative/rel_vola), (.30, rel_z), (.30, win_share-lose_share)]
    if stock:
        relative_terms = [(.35, relative/rel_vola), (.30, rel_z), (.20, win_share-lose_share),
                          (.15, sector_move/max(vola, .01))]
    relative_score = factor_mix(relative_terms)
    call.trend = classify(absolute_score, day_ret[symbol]/vola, abs_z)
    call.relative_trend = classify(relative_score, relative/rel_vola, rel_z)
    opening = tape[symbol].session_open
    values = dict(price=own.close, absolute_pct=day_ret[symbol], bar_absolute_pct=impulse, sector_pct=day_ret[group.proxy],
                  session_pct=pct(own.close,opening) if opening else None,
                  relative_pp=relative, sector_pp=sector_move, bar_relative_pp=rel_impulse,
                  prior_5d_relative_pp=trailing, prior_5d_absolute_pct=pct(own_daily[-1],own_daily[-6]),
                  absolute_vol_pct=vola, relative_vol_pp=rel_vola, absolute_z=abs_z, relative_z=rel_z,
                  close_break=close_break, controls=len(paired), volume_ratio=volume_ratio, up_share=abs_share, down_share=down_share,
                  outperform_share=win_share, underperform_share=lose_share, macro_input=market_factor,
                  absolute_score=absolute_score, relative_score=relative_score)
    call.factors = {k: round(v,5) if isinstance(v,float) else v for k,v in values.items()}
    call.reasons = [f'较参考收盘 {day_ret[symbol]:+.2f}%，最近 15 分钟 {impulse:+.2f}%，过去五日 {values["prior_5d_absolute_pct"]:+.2f}%。',
                    f'过去五日相对 {bench} {trailing:+.2f} 个百分点，本窗口相对变化 {rel_impulse:+.2f} 个百分点。',
                    f'行业相对 {group.market} {sector_move:+.2f} 个百分点，{round(win_share*len(members))}/{len(members)} 只同业跑赢市场。']
    if market_factor is None:
        call.gaps.append('宏观背景暂缺或过期，方向计算使用其余可用因子')
    if abs_z is None or rel_z is None or volume_ratio is None or volume_ratio < MIN_ACTIVITY:
        call.trend = call.relative_trend = 'insufficient'
        call.gaps.append('同一时段同刻的历史样本、波动尺度或当前成交活跃度不足')
        return call
    for side, sign, breadth in [('up',1,win_share),('down',-1,lose_share)]:
        if (sign*values['prior_5d_absolute_pct'] < 0 and call.trend == side and sign*impulse > 0
                and sign*day_ret[group.proxy] > 0 and (abs_share if sign == 1 else down_share) >= MIN_COVERAGE):
            call.absolute_warning.candidate = side
        if (sign*trailing < 0 and call.relative_trend == side and sign*rel_impulse > 0
                and sign*sector_move > 0 and breadth >= MIN_COVERAGE):
            call.candidate = side
    call.falsifier = '相对参照的累计表现与本窗口动量均反向，或行业与多数同业共同反向。五个常规收盘后到期。'
    call.absolute_warning.falsifier = '较参考收盘的涨跌和最近 15 分钟动量同时反向，或行业代理和至少六成有效同业共同反向。五个常规收盘后到期。'
    call.published_scenario=call.scenario
    return call


def _advance(call, previous, invalid, end, issued, fifth_close):
    live = previous and previous.state in ('started','tracking')
    if live:
        side = previous.direction
        call.origin, call.direction, call.expires_at = previous.origin, side, previous.expires_at
        call.state = 'expired' if issued >= previous.expires_at else 'invalidated' if invalid else 'tracking'
        if call.state == 'tracking' or call.candidate in (None, side):
            return
    if call.candidate:
        call.origin, call.direction, call.expires_at = end, call.candidate, fifth_close
        call.state = 'started'


def advance(call, previous, end, issued, fifth_close):
    """Absolute price reversals and relative leadership reversals have independent lifecycles."""
    for absolute in (True, False):
        warning = call.absolute_warning if absolute else call
        prior = previous.absolute_warning if previous and absolute else previous
        invalid = False
        if prior and prior.direction and call.trend != 'insufficient':
            up = prior.direction == 'up'
            sign = 1 if up else -1
            move, impulse, sector, breadth = (
                ('absolute_pct','bar_absolute_pct','sector_pct','down_share' if up else 'up_share') if absolute
                else ('relative_pp','bar_relative_pp','sector_pp','underperform_share' if up else 'outperform_share'))
            f = call.factors
            invalid = ((sign*f[move] < 0 and sign*f[impulse] < 0)
                       or (sign*f[sector] < 0 and f[breadth] >= MIN_COVERAGE))
        _advance(warning, prior, invalid, end, issued, fifth_close)
