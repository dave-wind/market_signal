from datetime import date, datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import patch
from fastapi.testclient import TestClient
from market_signal.api import app

from market_signal import minute_research as minute, event_research
from market_signal.context_provider import LongbridgeProvider, ProviderError
from market_signal.event_models import Event, FactVersion
from market_signal.minute_models import MinuteBar, MinuteSeries, MinuteWindow


def stamp(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def fact_version():
    fact = event_research.article_fact({'id': '1', 'title': 'NVIDIA reports results',
        'published_at': '2026-11-25T13:30:17Z'}, 'NVDA.US', stamp('2026-11-25T14:00:17Z'))
    return FactVersion(id=1, version=1, sha256='a'*64, first_seen_at=fact.collected_at, available_at=fact.available_at, fact=fact)


def event(**overrides):
    raw = dict(key='b'*64, category='earnings', title='Company results', identity='Results', subjects=['NVDA.US'],
        fact_ids=[1], available_at='2026-11-25T14:00:17Z', extracted_at='2026-11-25T14:00:17Z',
        information='new_fact', horizon='short', coverage='title_only', falsifier='Issuer correction')
    return Event(**{**raw, **overrides})


def prices(symbol='SPY.US', start='2026-11-25T12:00:00Z', count=600):
    opened = stamp(start)
    bars = [MinuteBar(opened_at=opened+i*minute.MINUTE, close=100+i*.01 if symbol == 'SPY.US' else 200+i*.05,
                      session=minute.session_at(opened+i*minute.MINUTE), volume=100) for i in range(count)]
    return MinuteSeries(symbol=symbol, day=opened.astimezone(minute.NY).date(), fetched_at=opened+count*minute.MINUTE,
                        source_rows=count, source_sha256='c'*64, bars=bars)


def window(**overrides):
    raw = dict(event_key='a'*64, symbol='NVDA.US', basis='reported_release', clock_at='2026-11-25T13:30:00Z',
        clock_fact_ids=[1], clock_quality='source_reported', historical_import=True, aligned_at='2026-11-25T13:30:00Z',
        phase='after', horizon_minutes=15, start_at='2026-11-25T13:30:00Z', end_at='2026-11-25T13:45:00Z', status='missing_data')
    return MinuteWindow(**{**raw, **overrides})


class MinuteProviderTests(TestCase):
    def setUp(self):
        self.provider = LongbridgeProvider()
        self.row = dict(time='2026-11-25T13:29:00Z', close='100', session='Pre', volume='100')

    def read(self, rows):
        if isinstance(rows,list):rows=[{**row,'timestamp':row.get('time'),'trade_session':{'Intraday':0,'Pre':1,'Post':2,'Overnight':3}.get(row.get('session'))} for row in rows]
        with patch.object(self.provider, '_quote_rpc', side_effect=[{'symbol':'SPY.US','candlesticks':rows},{'symbol':'SPY.US','candlesticks':[]}]) as read:
            result = self.provider.minute_bars('SPY.US', date(2026, 11, 25))
            self.assertEqual(read.call_args.args[0],'api.post')
            self.assertEqual(read.call_args.args[1]['body']['trade_session'],100)
            self.assertEqual(read.call_args.args[1]['body']['adjust_type'],0)
            return result

    def test_preserves_real_date_session_hash_and_deduplicates_identical_bars(self):
        result = self.read([self.row, self.row])
        self.assertEqual(result.bars[0].opened_at, stamp(self.row['time']))
        self.assertEqual(result.bars[0].session, 'pre')
        self.assertEqual((result.source_rows, len(result.bars)), (2, 1))
        self.assertEqual(len(result.source_sha256), 64)

    def test_invalid_wrong_date_naive_unknown_session_conflicting_or_truncated_data_is_rejected(self):
        for rows in ([{**self.row, 'time': '2026-12-02T13:29:00Z'}],
                     [{**self.row, 'time': '2026-11-25T13:29:00'}],
                     [self.row, {**self.row, 'close': '101'}], {'_truncated': True},
                     [self.row, {'_truncated': True}]):
            with self.subTest(rows=rows), self.assertRaises(ProviderError):
                self.read(rows)

    def test_bad_prices_are_localized_and_zero_volume_is_preserved_without_becoming_a_valid_return(self):
        result = self.read([self.row, {**self.row, 'time': '2026-11-25T13:30:00Z', 'close': '0'},
                            {**self.row, 'time': '2026-11-25T13:31:00Z', 'volume': '0'}])
        self.assertEqual((result.invalid_bars, len(result.bars)), (1, 2))
        self.assertEqual(result.bars[-1].volume, 0)
        for rows in ([self.row, {**self.row, 'close': '0'}], [{**self.row, 'close': '0'}, self.row]):
            self.assertEqual(self.read(rows).bars, [])

    def test_unfinished_minute_is_not_saved_as_a_close(self):
        now = datetime.now(timezone.utc)
        opened = now.replace(second=0, microsecond=0)
        day = opened.astimezone(minute.NY).date()
        with patch.object(self.provider, '_quote_rpc', side_effect=[{'symbol':'SPY.US','candlesticks':[
                {**self.row,'timestamp':opened.isoformat(),'trade_session':1}]},{'symbol':'SPY.US','candlesticks':[]}]):
            result = self.provider.minute_bars('SPY.US', day)
        self.assertEqual(result.bars, [])
        self.assertEqual(result.unconfirmed_bars, 1)


class MinuteResearchTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.spy, cls.stock = prices(), prices('NVDA.US')
        cls.captures = {('SPY.US', cls.spy.day): cls.spy, ('NVDA.US', cls.stock.day): cls.stock}
        cls.as_of = stamp('2026-11-26T00:00:00Z')

    def test_bar_open_semantics_and_paired_returns(self):
        result = minute.measure(window(), self.captures, self.as_of)
        self.assertEqual(result.status, 'observed')
        self.assertEqual(result.sessions, ['pre'])
        # 13:30's baseline is the 13:29 bar close; 13:45 uses the 13:44 bar.
        expected = 100*((200+104*.05)/(200+89*.05)-1)
        self.assertAlmostEqual(result.absolute_pct, expected)
        self.assertAlmostEqual(result.excess_pp, result.absolute_pct-result.benchmark_pct)

    def test_missing_interior_minute_is_not_interpolated(self):
        stock = self.stock.model_copy(update={'bars': [b for b in self.stock.bars if b.opened_at != stamp('2026-11-25T13:36:00Z')]})
        result = minute.measure(window(), {**self.captures, ('NVDA.US', stock.day): stock}, self.as_of)
        self.assertEqual((result.status, result.reason), ('missing_data', 'missing_consecutive_minutes'))
        self.assertIsNone(result.absolute_pct)

    def test_future_unfinished_outcome_and_unavailable_days_remain_local_gaps(self):
        waiting = minute.measure(window(), self.captures, stamp('2026-11-25T13:44:59Z'))
        self.assertEqual(waiting.status, 'awaiting_outcome')
        missing = minute.measure(window(), {}, self.as_of)
        self.assertEqual(missing.reason, 'price_day_unavailable')

    def test_session_mismatch_cross_date_and_closed_day_are_explicit(self):
        wrong = self.stock.model_copy(update={'bars': [b.model_copy(update={'session': 'regular'}) for b in self.stock.bars]})
        self.assertEqual(minute.measure(window(), {**self.captures, ('NVDA.US', wrong.day): wrong}, self.as_of).reason,
                         'inconsistent_trade_session')
        midnight = window(aligned_at='2026-11-25T05:30:00Z', start_at='2026-11-25T04:30:00Z',
                          end_at='2026-11-25T05:30:00Z', phase='before', horizon_minutes=60)
        self.assertEqual(minute.measure(midnight, {}, self.as_of).reason, 'price_day_unavailable')
        closed = window(aligned_at='2026-11-26T13:30:00Z', start_at='2026-11-26T13:30:00Z', end_at='2026-11-26T13:45:00Z')
        self.assertEqual(minute.measure(closed, {}, stamp('2026-11-27T00:00:00Z')).reason, 'market_closed')

    def test_calendar_handles_dst_and_half_day(self):
        self.assertEqual(minute.session_at(stamp('2026-07-01T13:30:00Z')), 'regular')
        self.assertEqual(minute.session_at(stamp('2026-11-25T14:29:00Z')), 'pre')
        self.assertEqual(minute.session_at(stamp('2026-11-27T17:59:00Z')), 'regular')
        self.assertEqual(minute.session_at(stamp('2026-11-27T18:00:00Z')), 'post')

    def test_source_floor_local_ceiling_and_unknown_source_time(self):
        original = fact_version()
        clocks = minute.event_clocks(event(), {1: original})
        self.assertEqual([c.basis for c in clocks], ['source_publication', 'local_availability'])
        self.assertEqual(minute.aligned_clock(clocks[0]), stamp('2026-11-25T13:30:00Z'))
        self.assertEqual(minute.aligned_clock(clocks[1]), stamp('2026-11-25T14:01:00Z'))
        original.fact.time_precision = 'day'
        self.assertEqual([c.basis for c in minute.event_clocks(event(), {1: original})], ['local_availability'])

    def test_updated_and_corrected_article_is_not_backdated_to_original_publication(self):
        original = fact_version()
        original.fact.updated_at = stamp('2026-11-25T14:00:00Z')
        self.assertEqual(len(minute.event_clocks(event(), {1: original})), 1)
        original.fact.updated_at = None
        self.assertEqual(len(minute.event_clocks(event(information='correction'), {1: original})), 1)

    def test_study_reuses_one_symbol_day_and_records_confounds_without_ai(self):
        calls = []
        def load(provider, symbol, day):
            calls.append((symbol, day))
            if (symbol, day) not in self.captures:
                raise ProviderError('no_fixture')
            return self.captures[(symbol, day)]
        other = event(key='d'*64)
        result = minute.study([event(), other], [fact_version()], None, as_of=self.as_of, load=load, saved=lambda *_: None)
        self.assertEqual(len(calls), 5)
        self.assertEqual(result.quality['observed_windows'], 32)
        self.assertTrue(all(r.confounded_by for r in result.windows if r.symbol == 'NVDA.US' and r.basis == 'source_publication' and r.phase == 'after'))
        self.assertTrue(all(not r.confounded_by for r in result.windows if r.basis == 'source_publication' and r.phase == 'before'))
        self.assertEqual(len(result.coverage), 2)

    def test_budgets_superseded_and_future_event_exclusions(self):
        events = [event(key=f'{i:064x}') for i in range(16)]
        events += [event(key='e'*64, superseded_fact_ids=[1]), event(key='f'*64, extracted_at='2027-01-01T00:00:00Z')]
        calls = []
        def unavailable(provider, symbol, day):
            calls.append((symbol, day))
            raise ProviderError('unavailable')
        with patch.object(minute, 'MAX_SERIES', 1):
            result = minute.study(events, [fact_version()], None, as_of=self.as_of, load=unavailable, saved=lambda *_: None)
        self.assertEqual((len(calls), len(result.selected_event_keys), result.omitted_events), (1, 12, 4))
        self.assertTrue(result.gaps)
        self.assertEqual(result.quality['observed_windows'], 0)

    def test_partial_live_capture_refetches_after_day_closes_then_freezes(self):
        raw = self.spy.model_dump(mode='json')
        raw['fetched_at'] = '2026-11-25T15:00:00Z'
        def check(key, update, model, ttl, reusable, **kwargs):
            self.assertFalse(reusable(raw))
            final = {**raw, 'fetched_at': '2026-11-26T05:01:00Z'}
            self.assertTrue(reusable(final))
            self.assertFalse(reusable({**final, 'bars': []}))
            return self.spy.model_dump(mode='json')
        with patch.object(minute, 'update_on_change', side_effect=check), patch.object(minute, 'saved_capture', return_value=self.spy):
            self.assertEqual(minute.capture(None, 'SPY.US', self.spy.day).symbol, 'SPY.US')

    def test_controls_match_prior_same_clock_and_never_use_event_day_or_future_outcomes(self):
        row = minute.measure(window(), self.captures, self.as_of)
        saved = {}
        for offset in range(-8, 0):
            day = minute.calendar().session_offset(self.spy.day, offset).date()
            for symbol in ('SPY.US', 'NVDA.US'):
                saved[(symbol, day)] = prices(symbol, start=f'{day}T12:00:00Z')
        original = event(key=row.event_key, occurred_at='2026-11-25T13:30:00Z')
        clocks = {original.key: minute.event_clocks(original, {1: fact_version()})}
        used = minute.add_controls([row], self.captures, [original], clocks, self.as_of, lambda symbol, day: saved.get((symbol, day)))
        self.assertEqual(row.control_samples, 8)
        self.assertIsNotNone(row.difference_from_controls_pp)
        self.assertEqual(len(used), 16)
        self.assertTrue(all(day < self.spy.day for day in row.control_dates))
        self.assertEqual(row.control_exclusions['no_saved_prices'], 12)

    def test_controls_exclude_known_releases_and_do_not_condition_on_before_window_outcomes(self):
        after = minute.measure(window(), self.captures, self.as_of)
        before = window(phase='before', start_at='2026-11-25T13:15:00Z', end_at='2026-11-25T13:30:00Z')
        prior = date(2026, 11, 24)
        known = event(key='d'*64, category='macro', occurred_at='2026-11-24T13:30:00Z')
        target = event(key=after.event_key)
        used = minute.add_controls([after, before], self.captures, [known, target],
            {known.key: [minute.Clock('reported_release', stamp('2026-11-24T13:30:00Z'), (), True)], target.key: []},
            self.as_of, lambda symbol, day: prices(symbol, start=f'{day}T12:00:00Z') if day == prior else None)
        self.assertEqual(used, {})
        self.assertEqual(after.control_exclusions['known_event'], 1)
        self.assertEqual(before.control_samples, 0)

    def test_local_control_covariates_stop_before_actual_seconds_not_after_rounded_anchor(self):
        changed = self.spy.model_copy(deep=True)
        when = stamp('2026-11-25T13:30:17Z')
        original = minute.pre_features(changed, when)
        next(b for b in changed.bars if b.opened_at == stamp('2026-11-25T13:30:00Z')).close = 10000
        self.assertEqual(original, minute.pre_features(changed, when))

    def test_grouping_uses_days_instead_of_overlapping_windows_and_excludes_confounds(self):
        a, b, c = event(key='a'*64), event(), event(key='c'*64)
        rows = [window(event_key=a.key, status='observed', absolute_pct=2, benchmark_pct=1, excess_pp=1),
                window(event_key=b.key, status='observed', absolute_pct=4, benchmark_pct=1, excess_pp=3),
                window(event_key=c.key, status='observed', absolute_pct=50, benchmark_pct=1, excess_pp=49, confounded_by=[a.key])]
        group = minute.grouped_statistics(rows, [a, b, c])[0]
        self.assertEqual((group.event_days, group.event_bundles, group.excluded_confounded_windows), (1, 2, 1))
        self.assertEqual(group.mean_return_pct, 2)
        self.assertIsNone(group.descriptive_ci95)
        self.assertIsNone(minute.interval([1.]*19, 'tiny'))
        self.assertEqual(minute.interval([1.]*20, 'constant'), [1, 1])

    def test_price_endpoint_pins_committed_revision_without_fetching_market_data(self):
        raw = self.spy.model_dump(mode='json')
        with (patch.object(minute, 'committed_resource', return_value=(42, self.as_of, raw)) as committed,
              patch.object(LongbridgeProvider, 'minute_bars', side_effect=AssertionError('GET must not fetch'))):
            response = TestClient(app).get('/v1/research/minute-prices?symbol=US.SPY&day=2026-11-25&revision=42')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['resource_revision'], 42)
        self.assertEqual(response.json()['series']['source_sha256'], self.spy.source_sha256)
        self.assertEqual(committed.call_args.args, ('minute-prices:v3:SPY.US:2026-11-25', MinuteSeries, 42))

    def test_price_identity_mismatch_is_rejected(self):
        with patch.object(minute, 'committed_resource', return_value=(42, self.as_of, self.spy.model_dump(mode='json'))):
            self.assertIsNone(minute.saved_capture('NVDA.US', self.spy.day))

    def test_zero_volume_minute_never_creates_an_observed_reaction_or_pre_feature(self):
        stock = self.stock.model_copy(deep=True)
        next(b for b in stock.bars if b.opened_at == stamp('2026-11-25T13:36:00Z')).volume = 0
        self.assertEqual(minute.measure(window(), {**self.captures, ('NVDA.US', stock.day): stock}, self.as_of).reason, 'no_trades_in_window')
        spy = self.spy.model_copy(deep=True)
        next(b for b in spy.bars if b.opened_at == stamp('2026-11-25T13:20:00Z')).volume = 0
        self.assertIsNone(minute.pre_features(spy, stamp('2026-11-25T13:30:00Z')))

    def test_cross_asset_macro_response_is_absolute_and_company_response_is_relative(self):
        row = window(status='observed', absolute_pct=3, benchmark_pct=1, excess_pp=2)
        self.assertEqual(minute.response_value(row, 'macro'), 3)
        self.assertEqual(minute.response_value(row, 'earnings'), 2)
        group = minute.grouped_statistics([row], [event(key=row.event_key, category='macro')])[0]
        self.assertEqual((group.mean_return_pct, group.return_basis), (3, 'absolute'))
