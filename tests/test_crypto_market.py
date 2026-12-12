from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from market_signal import crypto_market as crypto, ratings
from market_signal.api import app


class Clock(datetime):
    value = datetime(2026, 12, 9, 16, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.value.astimezone(tz)


def candles(through=date(2026, 12, 8)):
    first = through - timedelta(days=63)
    return [[int(datetime.combine(first + timedelta(days=i), datetime.min.time(), timezone.utc).timestamp()),
             99 + i, 102 + i, 100 + i, 101 + i, 10] for i in range(64)]


class CryptoMarketTests(TestCase):
    def test_imported_mcp_hole_has_a_pinned_vintage_and_never_masks_conflicts(self):
        from market_signal import price_quality as quality
        from market_signal.context_provider import DailySample
        day = date(2026, 10, 5)
        saved = {'raw': [{'timestamp': '2026-10-05T00:00:00-04:00', 'close': 20.43}]}
        missing = DailySample()
        recovered = quality.supplement_sample(missing, saved, 'ETHA.US', day, day, 'none')
        self.assertEqual(recovered.closes, {day: 20.43})
        self.assertEqual(missing.closes, {})
        conflicted = quality.supplement_sample(DailySample({day:20.44}), saved, 'ETHA.US', day, day, 'none')
        self.assertNotIn(day, conflicted.closes)
        self.assertEqual(conflicted.rejected[day], 'supplement_vintage_mismatch')
        future = [{'timestamp': '2099-01-01T00:00:00-05:00', 'close': 100}]
        with self.assertRaises(ValueError), patch.object(quality, 'update_on_change') as commit:
            quality.import_mcp_bars('ETHA.US', [*saved['raw'], *future], [*saved['raw'], *future])
        commit.assert_not_called()

    def test_missing_range_bar_gets_one_api_retry_and_conflicts_stay_quarantined(self):
        from market_signal.context_provider import LongbridgeProvider
        provider = LongbridgeProvider()
        day = date(2026, 10, 5)
        bar = {'timestamp': '2026-10-05T00:00:00-04:00', 'close': 20.43}
        with patch.object(provider, '_read', return_value=[]), patch.object(provider, '_quote_rpc', return_value=[bar]) as api:
            sample = provider.daily_close_sample('ETHA.US', day, day, 'none', required=[day])
        self.assertEqual(sample.closes, {day: 20.43})
        api.assert_called_once()
        self.assertEqual(api.call_args.args[1]['adjust'], 'none')
        with patch.object(provider, '_read', return_value=[bar]), \
             patch.object(provider, '_quote_rpc', return_value=[{**bar, 'close': 20.44}]) as api:
            sample = provider.daily_close_sample('ETHA.US', day, day + timedelta(days=1), 'none', required=[day, day + timedelta(days=1)])
        self.assertNotIn(day, sample.closes)
        self.assertEqual(sample.rejected[day], 'conflicting_daily_closes')
        api.assert_called_once()

    def test_exchange_notice_confirms_split_and_conflicting_feed_stays_blocked(self):
        from market_signal import price_quality as quality
        days = [date(2026, 10, 5), date(2026, 10, 6)]
        provider = SimpleNamespace(action_calendar=lambda *a: ([], True))
        events, _ = quality.calendars(provider, ['ETHA.US'], days[0], days[-1])
        from market_signal.context_provider import DailySample
        raw = DailySample(dict(zip(days, [20.43, 60.89])))
        forward = DailySample(dict(zip(days, [61.29, 60.89])))
        result = quality.analyze(days, raw, forward, events['ETHA.US'], [], {})
        self.assertEqual(result.findings[0].result, 'confirmed')
        self.assertEqual(result.findings[0].expected_factor, 3)
        self.assertTrue(result.findings[0].source_urls[0].startswith('https://www.nasdaqtrader.com/'))
        events['ETHA.US'][days[-1]].append({'type': 'split', 'content': '1-for-2 reverse split'})
        conflict = quality.analyze(days, raw, forward, events['ETHA.US'], [], {})
        self.assertEqual(conflict.blocked_edges, [days[-1]])

    def test_utc_days_include_weekends_and_exclude_the_incomplete_bucket(self):
        rows = candles()
        current = [rows[-1][0] + 86400, -1, -1, -1, -1, -1]
        values, duplicates = crypto.daily_closes([current, *reversed(rows), rows[0]], date(2026, 12, 8))
        self.assertEqual(len(values), 64)
        self.assertEqual(values[date(2026, 12, 6)], 162)
        self.assertEqual(duplicates, 1)
        with self.assertRaisesRegex(ValueError, 'missing_daily_bar'):
            crypto.daily_closes([r for r in rows if r[0] != rows[-3][0]], date(2026, 12, 8))

    def test_conflicting_duplicates_and_bad_ohlc_never_enter_the_series(self):
        for bad in ([candles()[0][0], 99, 103, 100, 102, 10],
                    [candles()[0][0], 99, 102, 100, float('nan'), 10],
                    [candles()[0][0], 99, 102, 100, 104, 10],
                    [candles()[0][0] + 3600, 99, 102, 100, 101, 10]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                crypto.daily_closes([*candles(), bad], date(2026, 12, 8))

    def test_new_utc_day_refreshes_early_and_an_unchanged_daily_series_is_reused(self):
        prior = crypto.DailySeries(symbol='BTC-USD', through=date(2026, 12, 8),
            generated_at=Clock.value, closes=crypto.daily_closes(candles(), date(2026, 12, 8))[0]).model_dump(mode='json')
        with patch.object(crypto, 'datetime', Clock), patch.object(crypto, 'request', return_value=json.dumps(candles()).encode()), \
             patch.object(crypto, 'update_on_change') as update, patch.object(crypto, 'committed_resource', return_value=(11, Clock.value, prior)):
            crypto.refresh_history('BTC-USD')
            builder, reuse = update.call_args.args[1], update.call_args.args[4]
            self.assertIs(builder(prior), prior)
            self.assertTrue(reuse(prior))
            self.assertFalse(reuse({**prior, 'through': '2026-12-07'}))
            self.assertEqual(update.call_args.args[3], 21600)

    def test_bad_quote_clocks_and_source_failures_preserve_original_quote_time(self):
        prior = crypto.Observation(symbol='BTC-USD', generated_at=Clock.value,
            quote=crypto.Quote(price=100, as_of=Clock.value - timedelta(minutes=2)),
            history_revision=11, status='observed', issues=[]).model_dump(mode='json')
        for stamp in ('2026-12-09T16:01:00Z', '2026-12-09T15:57:00Z', None):
            def build(key, update, *args, **kwargs):
                return update(prior)
            with patch.object(crypto, 'datetime', Clock), patch.object(crypto, 'refresh_history', return_value=(11, None, {})), \
                 patch.object(crypto, 'update_on_change', side_effect=build), \
                 patch.object(crypto, 'request', return_value=json.dumps({'price': 101, 'time': stamp}).encode()):
                result = crypto.refresh_asset('BTC-USD')
            self.assertEqual(result['status'], 'last_known')
            self.assertEqual(result['quote'], prior['quote'])
            self.assertTrue(result['issues'])

    def test_a_fresh_ticker_does_not_hide_a_failed_daily_refresh(self):
        prior = crypto.Observation(symbol='BTC-USD', generated_at=Clock.value,
            quote=None, history_revision=None, status='unavailable', issues=[]).model_dump(mode='json')
        with patch.object(crypto, 'datetime', Clock), patch.object(crypto, 'refresh_history', side_effect=ValueError('gap')), \
             patch.object(crypto, 'committed_resource', return_value=(10, None, {})), \
             patch.object(crypto, 'update_on_change', side_effect=lambda key, update, *a, **kw: update(prior)), \
             patch.object(crypto, 'request', return_value=b'{"price":"100","time":"2026-12-09T16:00:00Z"}'):
            result = crypto.refresh_asset('BTC-USD')
        self.assertEqual(result['status'], 'observed')
        self.assertEqual(result['history_revision'], 10)
        self.assertIn('日线核验失败', result['issues'][0])

    def test_board_reads_exact_history_pins_and_never_fetches_market_data(self):
        through = date(2026, 12, 8)
        series = crypto.DailySeries(symbol='BTC-USD', through=through, generated_at=Clock.value,
            closes=crypto.daily_closes(candles(), through)[0]).model_dump(mode='json')
        snapshot = crypto.Observation(symbol='BTC-USD', generated_at=Clock.value,
            quote=crypto.Quote(price=165, as_of=Clock.value - timedelta(minutes=20)),
            history_revision=11, status='observed', issues=[]).model_dump(mode='json')
        def read(key, model, revision=None):
            return (11, Clock.value, series) if model == crypto.DailySeries else (12, Clock.value, snapshot)
        with patch.object(crypto, 'datetime', Clock), patch.object(crypto, 'committed_resource', side_effect=read) as stored, \
             patch.object(crypto, 'request') as fetch:
            result = crypto.board()
        self.assertTrue(result['assets'][0]['stale'])
        self.assertAlmostEqual(result['assets'][0]['history']['return_63cd'], 100 * (164 / 101 - 1), places=3)
        self.assertEqual(stored.call_args_list[1].args[-1], 11)
        fetch.assert_not_called()

    def test_proxies_reuse_sector_contract_and_unknown_products_remain_unrated(self):
        targets = {**crypto.THEMES, 'SSO.US': '未核验产品'}
        evidence = {'source_session': '2026-12-08', 'prices': {k: {'close': 100} for k in targets}}
        cards = [{'id': k, 'grade': 3, 'reasons': ['环境分歧', '价格观察'], 'falsifier': '条件改变'} for k in targets]
        with patch.object(ratings, 'load_agent', return_value=SimpleNamespace(model='codex-current')), \
             patch.object(ratings, 'chat_json', return_value=('codex-current', json.dumps({'cards': cards}))):
            edition = ratings.infer(targets, evidence)
        self.assertEqual([(c['scope'], c['grade']) for c in edition['cards']], [('sector', 3), ('sector', 3), ('stock', None)])
        self.assertEqual(len(ratings.sector_targets()), 13)

    def test_frozen_batches_keep_crypto_evidence_only_with_the_relevant_proxy(self):
        targets = {**{f'S{i}.US': str(i) for i in range(5)}, **crypto.THEMES}
        evidence = {'prices': {k: {'close': 100} for k in targets}, 'crypto_market': {
            'basis': crypto.BASIS, 'assets': [{'symbol': k, **v} for k, v in crypto.ASSETS.items()]}}
        original = deepcopy(evidence)
        with patch.object(ratings, 'load_agent', return_value=SimpleNamespace(model='codex-current')), patch.object(ratings, 'chat_json') as ai:
            requests = ratings.infer(targets, evidence, export=True)
        self.assertNotIn('crypto_market', requests[0]['packet']['evidence'])
        self.assertEqual({row['proxy'] for row in requests[1]['packet']['evidence']['crypto_market']['assets']}, set(crypto.THEMES))
        self.assertIn('UTC 自然日', requests[1]['prompt'])
        self.assertEqual(evidence, original)
        ai.assert_not_called()

    def test_observation_endpoint_is_read_only(self):
        with patch.object(crypto, 'board', return_value={'assets': []}), patch.object(crypto, 'refresh_all') as refresh:
            client = TestClient(app)
            self.assertEqual(client.get('/v1/research/crypto').json(), {'assets': []})
            self.assertEqual(client.post('/v1/research/crypto').status_code, 405)
        refresh.assert_not_called()
