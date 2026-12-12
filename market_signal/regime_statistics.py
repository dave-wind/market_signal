"""Pre-specified historical frequency study, using completed US regular sessions."""
from datetime import date, datetime, timedelta
from math import isclose, log, sqrt
from statistics import median, stdev

from pydantic import BaseModel, PositiveFloat

from .market_context import NY
from .resource_store import read_resource
from .study import context_provider

SYMBOLS = ("SPY.US", "SOXX.US", "NVDA.US")
ORIGIN = date(2023, 1, 1)
VERSION = "nvda-sector-stress/1.1"


class PriceHistory(BaseModel):
    sessions: list[date]
    closes: dict[str, dict[date, PositiveFloat]]


class Frequency(BaseModel):
    hits: int
    samples: int
    rate_pct: float | None
    wilson95_pct: tuple[float, float] | None
    median_excess_pp: float | None


class Study(BaseModel):
    model_version: str = VERSION
    start: date
    end: date
    coverage: dict[str, int]
    sessions: int
    eligible_windows: int
    skipped_windows: int
    signal_dates: list[date]
    conditional: Frequency
    baseline: Frequency
    spy_drawdown_63_pct: float | None
    spy_volatility_20_pct: float | None
    soxx_5d_excess_pp: float | None
    condition_at_close: bool | None


def frequency(values):
    n = len(values)
    h = sum(v > 0 for v in values)
    if not n:
        return Frequency(samples=0, hits=0, rate_pct=None, wilson95_pct=None, median_excess_pp=None)
    p, z = h / n, 1.959963984540054
    den = 1 + z*z/n
    middle = (p + z*z/(2*n)) / den
    half = z * sqrt(p*(1-p)/n + z*z/(4*n*n)) / den
    return Frequency(samples=n, hits=h, rate_pct=round(100*p, 2),
                     wilson95_pct=(round(100*max(0, middle-half), 2), round(100*min(1, middle+half), 2)),
                     median_excess_pp=round(median(values), 3))


def calculate(history):
    days = sorted(set(history.sessions))
    if len(days) < 69:
        raise ValueError("Insufficient trading calendar")
    spy, sector, stock = (history.closes[k] for k in SYMBOLS)
    def ret(prices, a, b):
        return 100 * (prices[days[b]] / prices[days[a]] - 1)
    def features(i):
        window = [spy.get(d) for d in days[i-62:i+1]]
        if None in window or any(d not in sector for d in (days[i], days[i-5])):
            return None, None
        return 100*(window[-1]/max(window)-1), ret(sector, i-5, i) - ret(spy, i-5, i)

    baseline, conditional, signal_dates = [], [], []
    skipped = 0
    for i in range(62, len(days)-6, 5):
        drawdown, spread = features(i)
        if drawdown is None or any(d not in s for d in (days[i+1],days[i+6]) for s in (spy,stock)):
            skipped += 1
            continue
        excess = ret(stock, i+1, i+6) - ret(spy, i+1, i+6)
        baseline.append(excess)
        if drawdown <= -8 and spread <= -2:
            conditional.append(excess)
            signal_dates.append(days[i])
    dd, excess = features(len(days)-1)
    vol = None
    if all(d in spy for d in days[-21:]):
        vol = 100 * sqrt(252) * stdev(log(spy[b]/spy[a]) for a,b in zip(days[-21:-1],days[-20:]))
    return Study(start=days[0], end=days[-1], sessions=len(days), coverage={k:len(v) for k,v in history.closes.items()},
                 eligible_windows=len(baseline), skipped_windows=skipped, signal_dates=signal_dates,
                 conditional=frequency(conditional), baseline=frequency(baseline),
                 spy_drawdown_63_pct=round(dd,3) if dd is not None else None,
                 soxx_5d_excess_pp=round(excess,3) if excess is not None else None,
                 spy_volatility_20_pct=round(vol,3) if vol is not None else None,
                 condition_at_close=(dd <= -8 and excess <= -2) if dd is not None else None)


def join_closes(series, chunk, seam):
    if seam is not None and (seam not in series or seam not in chunk or
                             not isclose(series[seam], chunk[seam], rel_tol=1e-9, abs_tol=1e-8)):
        raise ValueError("Annual forward-price windows disagree on the overlapping session")
    series.update(chunk)


def daily_study():
    until = datetime.now(NY).date() - timedelta(days=1)
    provider = context_provider()
    def history():
        import exchange_calendars as xcals
        cal = xcals.get_calendar("XNYS", start=ORIGIN.isoformat(), end=until.isoformat())
        sessions = cal.sessions.date
        closes = {k:{} for k in SYMBOLS}
        for year in range(ORIGIN.year, until.year+1):
            first, last = date(year,1,1), min(date(year,12,31), until)
            if not any(first <= d <= last for d in sessions):
                continue
            seam = cal.date_to_session(first-timedelta(days=1), direction="previous").date() if year>ORIGIN.year else None
            for k in SYMBOLS:
                chunk = provider.daily_closes(k, seam or first, last, "forward")
                join_closes(closes[k], chunk, seam)
        if not len(sessions) or any(len(set(v).intersection(sessions)) < len(sessions)*0.98 for v in closes.values()):
            raise ValueError("Insufficient historical price coverage")
        return PriceHistory(sessions=sorted(sessions), closes=closes).model_dump(mode="json")
    def compute():
        raw = read_resource("macro-history:xnys-v2:"+str(until), history, PriceHistory, None)
        return calculate(PriceHistory.model_validate(raw)).model_dump(mode="json")
    return read_resource("macro-study:"+VERSION+":xnys-v2:"+str(until), compute, Study, None)
