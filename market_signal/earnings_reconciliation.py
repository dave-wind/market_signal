"""Point-in-time quarterly consensus and the issuer's original earnings announcement."""
from datetime import date, datetime, time, timedelta, timezone
import re

import httpx
from pydantic import AwareDatetime, BaseModel

from .filing_research import extract
from .macro_assessment import number
from .market_context import NY
from .public_finance import request
from .resource_store import committed_resource, read_resource, resources_at, update_on_change

ISSUER = 'NVDA.US'
ORDINAL = ('First', 'Second', 'Third', 'Fourth')
PERIOD = re.compile(r'Q([1-4]) (20\d\d)')


class Consensus(BaseModel):
    symbol: str
    period: str
    currency: str
    revenue: float | None
    eps: float | None
    observed_at: AwareDatetime


class Announcement(BaseModel):
    period: str
    quarter_end: date
    published_on: date
    observed_at: AwareDatetime
    url: str
    sha256: str
    revenue: float
    eps: float
    paragraphs: dict[str, int]
    guidance: dict | None


def periods(raw):
    if not isinstance(raw, dict) or raw.get('current_period') != 'qf' or raw.get('currency') != 'USD':
        raise ValueError('季度共识币种或期间待核')
    results = {}
    for row in raw.get('list', []):
        period = row.get('period_text', '')
        if not PERIOD.fullmatch(period):
            continue
        metrics = {d['key']:d for d in row.get('details', []) if d.get('key') in ('revenue', 'eps')}
        if not metrics:
            continue
        released = any(m.get('is_released') is True for m in metrics.values())
        values = {k:number(metrics[k].get('estimate')) if k in metrics and metrics[k].get('is_released') is False else None
                  for k in ('revenue', 'eps')}
        if released or any(v is not None for v in values.values()):
            results[period] = (released, values)
    return results


def adjacent(period, step):
    quarter, year = map(int, PERIOD.fullmatch(period).groups())
    offset = year * 4 + quarter - 1 + step
    return f'Q{offset % 4 + 1} {offset // 4}'


def issuer_location(period):
    quarter, year = map(int, PERIOD.fullmatch(period).groups())
    suffix = (' and' if quarter == 4 else '') + ' Fiscal ' + str(year)
    title = f'NVIDIA Announces Financial Results for {ORDINAL[quarter-1]} Quarter{suffix}'
    url = f'https://investor.nvidia.com/news/press-release-details/{year - (quarter != 4)}/{title.replace(" ", "-")}/default.aspx'
    return title, url


def parse_announcement(period, raw, now):
    title, url = issuer_location(period)
    page = extract(raw)
    lines = page.parts
    def locate(pattern, start=0, end=None):
        for i in range(start, min(end or len(lines), len(lines))):
            match = re.search(pattern, lines[i], re.I)
            if match:
                return i, match
        raise ValueError('公告段落待核')
    heading, _ = locate('^' + re.escape(title) + '$')
    _, pub = locate(r'^([A-Za-z]+ \d{1,2}, 20\d\d)$', heading+1, heading+6)
    published = datetime.strptime(pub[1], '%B %d, %Y').date()
    quarter = int(period[1])
    _, end = locate(r'\b' + ORDINAL[quarter-1] + r' quarter (?:and fiscal year )?ended ([A-Za-z]+ \d{1,2}, 20\d\d)', heading)
    quarter_end = datetime.strptime(end[1], '%B %d, %Y').date()
    if not quarter_end <= published <= now.astimezone(NY).date():
        raise ValueError('公告日期待核')
    table, _ = locate(r'^CONDENSED CONSOLIDATED STATEMENTS OF INCOME$', heading)
    locate(r'in millions, except per share', table, table+5)
    locate(r'(?:three months|quarter) ended', table, table+8)
    revenue_at, rev = locate(r'^Revenue\s+\$\s*([\d,]+)\b', table+1, table+15)
    locate('^' + quarter_end.strftime('%B') + r'\s+' + str(quarter_end.day) + r'\b', table+1, revenue_at)
    locate('^' + str(quarter_end.year) + r'\b', table+1, revenue_at)
    eps_heading, _ = locate(r'^(?:Net income|Earnings) per share', revenue_at, table+35)
    eps_at, eps = locate(r'^Diluted\s+\$\s*([\d.]+)', eps_heading, eps_heading+5)
    next_period = adjacent(period, 1)
    guidance = None
    try:
        guide, _ = locate(r'outlook for the ' + ORDINAL[int(next_period[1])-1] +
                          r' quarter of fiscal ' + next_period.split()[1], heading)
        guide_at, g = locate(r'Revenue is expected to be \$([\d,.]+) (billion|million), plus or minus ([\d.]+)%', guide, guide+5)
        target = float(g[1].replace(',', '')) * (1e9 if g[2].lower() == 'billion' else 1e6)
        guidance = dict(period=next_period, revenue=target, band_pct=float(g[3]), paragraph=guide_at+1)
    except ValueError:
        pass
    return Announcement(period=period, quarter_end=quarter_end, published_on=published, observed_at=now, url=url,
                        sha256=page.sha256, revenue=int(rev[1].replace(',', ''))*1_000_000, eps=float(eps[1]),
                        paragraphs={'revenue':revenue_at+1, 'eps':eps_at+1}, guidance=guidance).model_dump(mode='json')


def announcement(period):
    _, url = issuer_location(period)
    key = 'issuer-release/1:'+ISSUER+':'+period
    read_resource(key, lambda:parse_announcement(period, request(url, limit=3_000_000), datetime.now(timezone.utc)),
                  Announcement, None)
    revision, _, data = committed_resource(key, Announcement)
    return {**data, 'revision':revision}


def snapshot_key(period):
    return 'earnings-consensus/1:'+ISSUER+':'+period


def save_estimate(period, metrics):
    values = dict(symbol=ISSUER, period=period, currency='USD', **metrics)
    def capture(prior):
        if prior and all(prior[k] == v for k,v in values.items()):
            return prior
        return {**values, 'observed_at':datetime.now(timezone.utc).isoformat()}
    return update_on_change(snapshot_key(period), capture, Consensus, 0, lambda _:True,
                            source_as_of=lambda d:datetime.fromisoformat(d['observed_at']))


def legacy_estimates(records, period, cutoff):
    estimates = []
    for r in records:
        seen = max(r.first_seen_at, r.edition.published_at)
        if seen >= cutoff:
            continue
        for q in r.edition.evidence.get('earnings', {}).get(ISSUER, []):
            eps = number(q.get('estimate_eps_gaap'))
            if q.get('period') == period and q.get('currency') == 'USD' and q.get('actual_eps_gaap') is None and eps is not None:
                estimates.append(dict(eps=eps, revision=r.revision_id, seen_at=seen.astimezone(timezone.utc).isoformat()))
    return sorted(estimates, key=lambda e:(e['seen_at'], e['revision']))


def quarter_review(period, actual, previous, snapshot, archives):
    if actual and actual['period'] != period:
        raise ValueError('公司公告与对账财季不符')
    guidance = None
    if previous and (previous.get('guidance') or {}).get('period') == period:
        guidance = {**previous['guidance'], **{k:previous[k] for k in ('url','published_on','revision')}}
    rows = {}
    for metric in ('revenue', 'eps'):
        estimate = snapshot.get(metric) if snapshot else None
        provenance = snapshot if estimate is not None else None
        if metric == 'eps' and archives and (estimate is None or datetime.fromisoformat(archives[-1]['seen_at']) >
                                              datetime.fromisoformat(snapshot['seen_at'])):
            estimate, provenance = archives[-1]['eps'], archives[-1]
        value = actual.get(metric) if actual else None
        rows[metric] = dict(estimate=estimate, actual=value, difference=round(value-estimate, 6)
                            if value is not None and estimate is not None else None,
                            revision=provenance['revision'] if provenance else None,
                            seen_at=provenance['seen_at'] if provenance else None)
    guidance_delta = None
    if actual and guidance:
        guidance_delta = round(actual['revenue'] - guidance['revenue'], 2)
    return dict(period=period, currency='USD', metrics=rows, issuer=actual, prior_guidance=guidance,
                guidance_difference=guidance_delta, first_frozen_eps=archives[0] if archives else None)


def collect(provider, now):
    from .rating_review import frozen_ratings
    consensus = periods(provider.quarterly_consensus(ISSUER))
    order = sorted(consensus, key=lambda p:(p.split()[1], p[1]))
    reported = next((p for p in reversed(order) if consensus[p][0]), None)
    if not reported:
        raise ValueError('尚无可识别的已公布财季')
    pending = adjacent(reported, 1)
    if pending in consensus and not consensus[pending][0]:
        save_estimate(pending, consensus[pending][1])
    issues, docs = [], {}
    for p in (adjacent(reported, -1), reported):
        try:
            docs[p] = announcement(p)
        except (ValueError, httpx.HTTPError, OSError, RuntimeError):
            issues.append(p+' 公司首份公告暂缺')
    archives = frozen_ratings(now.date()-timedelta(days=365), now.date(), earnings_symbol=ISSUER)
    rows = []
    for p in (pending, reported):
        actual = docs.get(p)
        # Only an issuer calendar day is verified. Exclude that entire New York day.
        if actual:
            cutoff = datetime.combine(date.fromisoformat(actual['published_on']), time.min, NY)
        elif p == reported:
            rows.append(quarter_review(p, None, docs.get(adjacent(p, -1)), None, []))
            continue
        else:
            cutoff = datetime.now(timezone.utc)
        key = snapshot_key(p)
        saved = resources_at([key], Consensus, cutoff-timedelta(microseconds=1)).get(key)
        snapshot = None
        if saved and (saved[2]['symbol'], saved[2]['period'], saved[2]['currency']) == (ISSUER, p, 'USD'):
            snapshot = {**saved[2], 'revision':saved[0], 'seen_at':saved[2]['observed_at']}
        rows.append(quarter_review(p, actual, docs.get(adjacent(p, -1)), snapshot, legacy_estimates(archives, p, cutoff)))
    return dict(quarters=rows, issues=issues)
