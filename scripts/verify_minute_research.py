"""Bounded live minute research check, using public prices and existing local login.

Run through the normal database-configured environment. Backfill is optional,
limited to ten SPY days; no AI, personal account methods, or ratings are invoked.
"""
import argparse
import json
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from market_signal import event_store, minute_research
from market_signal.study import context_provider

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backfill-days', type=int, choices=range(11), default=0)
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    provider = context_provider()
    events = event_store.events(limit=80)
    ids = sorted({i for event in events for i in event.fact_ids})
    facts = event_store.facts(ids=ids, latest=False, limit=3000) if ids else []
    macro = [e for e in events if e.category == 'macro' and e.occurred_at and e.occurred_at < now and not e.superseded_fact_ids]
    backfill = []
    if args.backfill_days and macro:
        day = max(e.occurred_at for e in macro).astimezone(minute_research.NY).date()
        day = minute_research.calendar().date_to_session(day, direction='previous').date()
        for offset in range(-args.backfill_days, 0):
            prior = minute_research.calendar().session_offset(day, offset).date()
            series = minute_research.capture(provider, 'SPY.US', prior)
            backfill.append({'day': str(prior), 'bars': len(series.bars), 'sha256': series.source_sha256})
            print('control_day', prior, len(series.bars), flush=True)
    def progress(stage, percent, message):
        print(stage, message, flush=True)
    result = minute_research.study(events, facts, provider, progress=progress)
    assert result.protocol_sha256 == minute_research.digest(minute_research.PROTOCOL)
    for row in result.windows:
        if row.status == 'observed':
            assert row.end_at <= result.as_of
            assert row.absolute_pct is not None and row.benchmark_pct is not None
            assert abs(row.excess_pp - (row.absolute_pct-row.benchmark_pct)) < 1e-10
        else:
            assert row.absolute_pct is None
        target_day = row.trade_date or minute_research.trading_day(row.clock_at)
        assert not row.control_dates or target_day is not None
        assert all(day < target_day for day in row.control_dates)
    for coverage in result.coverage:
        assert coverage.resource_revision is not None
        series = minute_research.price_evidence(coverage.symbol, coverage.day, coverage.resource_revision).series
        assert series.source_sha256 == coverage.source_sha256
    # Verify the same real 08:30 bar against the connected MCP capture.
    permission_file = ROOT/'data/runs/2026-12-04/minute_permissions.json'
    permissions = json.loads(permission_file.read_text(encoding='utf-8'))
    release = json.loads(permissions['requests'][2]['response']['content'][0]['text'])['release_window']
    spy = minute_research.capture(provider, 'SPY.US', date(2026, 11, 25))
    indexed = {b.opened_at: b.close for b in spy.bars}
    agreement = [abs(indexed[datetime.fromisoformat(row['timestamp'])] - float(row['close'])) < 1e-8 for row in release]
    assert all(agreement), 'MCP and CLI minute snapshots differ; retain both and investigate before using this event'
    day = now.astimezone(ZoneInfo('Asia/Shanghai')).date()
    destination = ROOT/'data/runs'/str(day)/'minute_event_research.json'
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        previous = json.loads(destination.read_text(encoding='utf-8'))
        if previous['study']['model_version'] != result.model_version:
            label = previous['study']['model_version'].replace('/', '_').replace('.', '_')
            archived = destination.with_name('minute_event_research_'+label+'_development.json')
            if not archived.exists():
                archived.write_bytes(destination.read_bytes())
    destination.write_text(json.dumps({'verified_at': datetime.now(timezone.utc).isoformat(),
        'cohort': 'historical descriptive research, not a prospective trading test', 'backfilled_spy_days': backfill,
        'mcp_cli_same_bar_checks': len(agreement), 'study': result.model_dump(mode='json')}, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'report': str(destination), 'quality': result.quality,
        'windows_with_controls': sum(r.control_samples > 0 for r in result.windows),
        'groups': len(result.groups), 'gaps': result.gaps}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
