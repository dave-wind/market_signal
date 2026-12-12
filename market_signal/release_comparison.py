"""Reconcile a preregistered question against its own releases and archived minute clocks."""
from collections import defaultdict
from datetime import datetime

from . import event_store
from .event_models import EventBoard
from .forward_checks import RULES
from .macro_assessment import number
from .minute_research import MACRO_PROXIES
from .resource_store import ResourceNotFound, committed_resource

DIRECTION = {'30771844': 1, '30771867': 1, '30771890': 1, '30771865': -1}


def observation(version, case, field):
    if version is None:
        return None
    fact = version.fact
    release = datetime.fromisoformat(case['release_at'])
    data = fact.data
    if (fact.kind != 'release' or fact.historical_import or fact.subject != case['code']
            or (fact.scheduled_at or fact.published_at) != release or data.get('period') != case.get('period')):
        return None
    value = number(data.get(field))
    if value is None:
        return None
    if field == 'actual_value':
        if not fact.published_at or not release <= fact.published_at <= version.available_at:
            return None
    elif version.available_at >= release or number(data.get('actual_value')) is not None:
        return None
    return dict(value=value, fact_id=version.id, seen_at=version.available_at.isoformat(),
                unit=data.get('unit'), multiplier=data.get('multiplier'))


def difference(actual, forecast, versions):
    if not actual or not forecast or not actual['unit'] or actual['multiplier'] in (None,''):
        return None
    a, b = (versions[x['fact_id']].fact for x in (actual, forecast))
    if (a.key, a.source, actual['unit'], actual['multiplier']) != (b.key, b.source, forecast['unit'], forecast['multiplier']):
        return None
    return round(actual['value'] - forecast['value'], 6)


def compare(case, versions):
    out = case.get('outcome') or {}
    frozen = observation(versions.get(case.get('forecast_fact_id')), case, 'forecast_value')
    if frozen and (not datetime.fromisoformat(frozen['seen_at']) <= datetime.fromisoformat(case['frozen_at']) <
                   datetime.fromisoformat(case['release_at'])
                   or frozen['value'] != case.get('forecast')):
        frozen = None
    last = observation(versions.get(out.get('forecast_fact_id')), case, 'forecast_value')
    actual = observation(versions.get(out.get('first_actual_fact_id')), case, 'actual_value')
    if actual and actual['value'] != out.get('first_actual'):
        actual = None
    if last and (last['value'] != out.get('pre_release_forecast') or difference(actual, last, versions) is None):
        last = None
    change = difference(actual, frozen, versions)
    code = case['code']
    sign = DIRECTION.get(code) if code in RULES and case['question'] == RULES[code][2] else None
    verdict = '证据不足'
    if change and sign:
        verdict = '支持' if change * sign > 0 else '削弱'
    return dict(frozen=frozen, last_forecast=last, actual=actual, frozen_difference=change,
                last_difference=difference(actual, last, versions), verdict=verdict)


def same_series(case, versions, history, now):
    """Revisit the originally frozen series even when another feed reports first."""
    frozen = versions.get(case.get('forecast_fact_id'))
    candidates = history.get(frozen.fact.key, ()) if frozen else ()
    result = compare(case, versions)
    result['forecast_final'] = now >= datetime.fromisoformat(case['release_at'])
    if not candidates:
        return result
    last = first = None
    for v in candidates:  # newest receipt first
        if last is None:
            last = observation(v, case, 'forecast_value')
        actual = observation(v, case, 'actual_value')
        if actual:
            first = actual
    if first and case['status'] != '实际来源分歧':
        outcome = dict(first_actual_fact_id=first['fact_id'], first_actual=first['value'],
                       forecast_fact_id=last['fact_id'] if last else None, pre_release_forecast=last['value'] if last else None)
        result = {**compare({**case, 'outcome':outcome}, versions), 'forecast_final':True}
    elif last and not result['actual'] and result['frozen'] and (last['unit'],last['multiplier']) == (result['frozen']['unit'],result['frozen']['multiplier']):
        result['last_forecast'] = last
    return result


def match_windows(actual, events, windows, versions, revision, previous, titles):
    if not actual:
        return previous
    anchor = versions[actual['fact_id']].fact
    for event in events:
        if (event['category'] != 'macro' or not event['occurred_at']
                or datetime.fromisoformat(event['occurred_at']) != anchor.published_at):
            continue
        ids = {i for i in event['fact_ids'] if i in versions and versions[i].fact.key == anchor.key
               and versions[i].fact.published_at == anchor.published_at}
        if not ids:
            continue
        rows = {(r['symbol'], r['minutes']): r for r in (previous or {}).get('windows', [])
                if (previous or {}).get('event_key') == event['key']}
        for w in windows:
            if (w['event_key'] != event['key'] or w['symbol'] not in MACRO_PROXIES or w['basis'] != 'reported_release'
                    or w['phase'] != 'after' or w['historical_import'] or w['horizon_minutes'] not in (15, 60)
                    or datetime.fromisoformat(w['clock_at']) != anchor.published_at or not ids.intersection(w['clock_fact_ids'])):
                continue
            key = (w['symbol'], w['horizon_minutes'])
            row = dict(symbol=w['symbol'], minutes=w['horizon_minutes'], status=w['status'], reason=w.get('reason'),
                       return_pct=w.get('absolute_pct') if w['status'] == 'observed' else None,
                       start_at=w['start_at'], end_at=w['end_at'],
                       confounded_by=[titles.get(k,k) for k in sorted(w['confounded_by'])])
            if row != {k:v for k,v in rows.get(key, {}).items() if k != 'revision'}:
                rows[key] = dict(row, revision=revision)
        reaction = dict(event_key=event['key'], title=event['title'], clock_at=event['occurred_at'],
                        series_count=len(event['fact_ids']), windows=[rows[k] for k in sorted(rows)])
        if previous and previous.get('revision') and all(previous.get(k) == v for k,v in reaction.items()):
            return previous
        return {**reaction, 'revision':revision}
    return previous


def reconcile(cases, now, audits=()):
    numeric = [c for c in cases if c['code'] not in ('statement', 'press_conference')]
    ids = {i for c in numeric for i in (c.get('forecast_fact_id'), (c.get('outcome') or {}).get('forecast_fact_id'),
           (c.get('outcome') or {}).get('first_actual_fact_id')) if i}
    versions = {v.id:v for v in event_store.facts(ids=sorted(ids), as_of=now, latest=False, limit=5000)} if ids else {}
    history = defaultdict(list)
    keys = {versions[i].fact.key for c in numeric if (i := c.get('forecast_fact_id')) in versions}
    records = event_store.facts(keys=sorted(keys), as_of=now, latest=False, limit=5000) if keys else []
    if len(records) < 5000:  # an incomplete series cannot establish its first actual
        for v in records:
            versions[v.id] = v
            history[v.fact.key].append(v)
    audit_flags = {(r['code'], datetime.fromisoformat(r['release_at'])):r.get('source_disagreement',False) for r in audits}
    results = []
    for c in numeric:
        r = same_series(c, versions, history, now)
        prior = c.get('reconciliation') or {}
        disputed = audit_flags.get((c['code'], datetime.fromisoformat(c['release_at'])), prior.get('disputed',False))
        r['disputed'] = disputed
        if disputed:
            r['verdict'] = '证据不足'
            c['status'] = '实际来源分歧'
        elif r['actual']:
            c['status'] = '已核对首次实际值' if r['last_difference'] is not None else '已公布 · 缺同口径事前预期'
        results.append((c,r))
    revision, events, windows, titles = None, [], [], {}
    if any(r['actual'] for _,r in results):
        from .event_research import LATEST
        try:
            revision, _, board = committed_resource(LATEST, EventBoard)
            times = {v.fact.published_at for v in versions.values() if v.fact.published_at}
            titles = {e['key']:e['title'] for e in board['events']}
            events = [e for e in board['events'] if e['category'] == 'macro' and e['occurred_at']
                      and datetime.fromisoformat(e['occurred_at']) in times]
            windows = (board.get('minute_study') or {}).get('windows', [])
            siblings = {i for e in events for i in e['fact_ids']} - versions.keys()
            if siblings:
                versions.update((v.id,v) for v in event_store.facts(ids=sorted(siblings), as_of=now,
                                                                   latest=False, limit=5000))
        except ResourceNotFound:
            pass
    for c, result in results:
        result['reaction'] = match_windows(result['actual'], events, windows, versions, revision,
                                           (c.get('reconciliation') or {}).get('reaction'), titles)
        c['reconciliation'] = result
