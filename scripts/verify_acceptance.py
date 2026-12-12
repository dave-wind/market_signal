"""Reproducible local acceptance and sensitivity report; never changes frozen inputs."""
import json
import platform
import sys
from pathlib import Path
from datetime import datetime, timezone
from market_signal.providers import DEMO_DATA, load_bundle
from market_signal.engine import analyze, VERSION
from market_signal.models import AnalyzeRequest, BacktestRequest
from market_signal.backtest import backtest
from market_signal.workflow import screen

OUT = Path(__file__).resolve().parents[1] / 'data' / 'runs' / '2026-11-07'

def save(name, value):
    (OUT / name).write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False), encoding='utf8')

def main():
    fresh = load_bundle(OUT / 'snapshot.json')
    results = {}
    for symbol in ('CAT', 'BE'):
        for profile in ('technical', 'quality'):
            r = analyze(fresh, AnalyzeRequest(symbol=symbol, profile=profile))
            save(f'{symbol.lower()}_{profile}.json', r)
            results[f'{symbol}_{profile}'] = {k:r[k] for k in ('decision','research_status','probability_up','data_quality')}
    save('screen.json', screen(fresh))
    baseline = load_bundle(DEMO_DATA)
    sensitivities = []
    for symbol in ('NVDA', 'AMD', 'QLD', 'SOXL'):
        for strategy in ('trend', 'rebound'):
            for cost in (0, 10, 25, 50):
                r = backtest(baseline, BacktestRequest(symbol=symbol, strategy=strategy, cost_bps_per_side=cost))
                sensitivities.append({k:r[k] for k in ('symbol','strategy','cost_bps_per_side','holding_sessions',
                    'start','end','split_date','overall','development','holdout','by_entry_year','portfolio','holdout_status')})
                if cost == 10:
                    save(f'{symbol.lower()}_{strategy}_backtest.json', r)
    save('cost_sensitivity.json', sensitivities)
    save('verification.json', {'executed_at':datetime.now(timezone.utc).isoformat(), 'python':sys.version,
        'platform':platform.platform(), 'model_version':VERSION, 'analyses':results,
        'sensitivity_runs':len(sensitivities), 'sdk_auth_verified':False,
        'validation_scope':'Previously inspected chronological split; regression/sensitivity only; no fitting or independent probability calibration.'})
    print(json.dumps({'analyses':results,'sensitivity_runs':len(sensitivities)}, indent=2))

if __name__ == '__main__':
    main()
