"""Historical/future clock fixtures are isolated; no production clocks or rows change."""
from collections import defaultdict
from datetime import date,datetime,timedelta,timezone
from math import sin
from unittest import TestCase
from unittest.mock import patch

from market_signal import equity_sessions as hours,minute_research as minute,ratings,research_validation as validation
from market_signal.context_provider import LongbridgeProvider,ProviderError
from market_signal.minute_models import MinuteBar,MinuteSeries
from market_signal.resource_store import ResourceUnavailable
from test_minute_research import event,window


def ny(text):return datetime.fromisoformat(text).replace(tzinfo=hours.NY)


def captures(when,count=151,symbols=('SPY.US','NVDA.US')):
    result={};start=when-90*hours.MINUTE
    for symbol in symbols:
        grouped=defaultdict(list)
        for i in range(count):
            stamp=(start+i*hours.MINUTE).astimezone(timezone.utc);phase=hours.session_at(stamp)
            if phase is None:continue
            grouped[stamp.astimezone(hours.NY).date()].append(MinuteBar(opened_at=stamp,session=phase,volume=100,
                close=(100+i*.01+sin(i)*.005) if symbol=='SPY.US' else (200+i*.03+sin(i)*.01)))
        for day,bars in grouped.items():
            result[symbol,day]=MinuteSeries(symbol=symbol,day=day,fetched_at=start+count*hours.MINUTE,
                source='ISOLATED FIXTURE',source_rows=len(bars),source_sha256='a'*64,bars=bars)
    return result


def reaction(when,**changes):
    return window(clock_at=when,aligned_at=when,start_at=when,end_at=when+60*hours.MINUTE,horizon_minutes=60,**changes)


class Clock(datetime):
    @classmethod
    def now(cls,tz=None):return ny('2026-12-08T01:00:00').astimezone(tz or timezone.utc)


class ExtendedHoursTests(TestCase):
    def test_launch_maintenance_weekends_holidays_and_half_days(self):
        cases=[('2026-12-06T20:59:00',None),('2026-12-06T21:00:00',(date(2026,12,7),'overnight')),
            ('2026-12-07T00:30:00',(date(2026,12,7),'overnight')),('2026-12-07T20:30:00',None),
            ('2026-12-07T21:00:00',(date(2026,12,8),'overnight')),('2026-12-11T21:00:00',None),
            ('2027-01-17T21:00:00',None),('2027-01-18T21:00:00',(date(2027,1,19),'overnight')),
            ('2026-12-24T13:30:00',(date(2026,12,24),'post')),('2026-12-24T17:00:00',None)]
        for stamp,expected in cases:
            with self.subTest(stamp=stamp):self.assertEqual(hours.session(ny(stamp)),expected)

    def test_historical_ats_boundary_and_regular_close_diagnostic_target_stay_explicit(self):
        self.assertEqual(hours.session_at(ny('2026-12-03T20:30:00')),'overnight')
        for stamp in ('2026-12-07T16:15:00','2027-03-15T16:15:00'):
            clock=ny(stamp)
            self.assertEqual(ratings.scheduled_slot(clock),'close')
            self.assertEqual(validation.latest_closed(clock),clock.date())
        self.assertEqual(hours.session_at(ny('2027-03-15T09:30:00').astimezone(timezone.utc)),'regular')

    def test_overnight_cross_midnight_uses_both_real_calendar_archives_and_one_trade_date(self):
        when=ny('2026-12-06T23:30:00');series=captures(when)
        result=minute.measure(reaction(when),series,when+timedelta(hours=2))
        self.assertEqual((result.status,result.trade_date,result.sessions),('observed',date(2026,12,7),['overnight']))
        self.assertEqual(result.calendar_dates,[date(2026,12,6),date(2026,12,7)])
        self.assertGreater(result.excess_pp,0)
        self.assertEqual(series['SPY.US',date(2026,12,6)].bars[-1].opened_at.astimezone(hours.NY).date(),date(2026,12,6))

    def test_missing_and_zero_trade_minute_across_midnight_are_not_filled(self):
        when=ny('2026-12-06T23:30:00');series=captures(when);day=date(2026,12,7)
        stock=series['NVDA.US',day]
        missing={**series,('NVDA.US',day):stock.model_copy(update={'bars':stock.bars[1:]})}
        self.assertEqual(minute.measure(reaction(when),missing,when+timedelta(hours=2)).reason,'missing_consecutive_minutes')
        stock.bars[0].volume=0
        self.assertEqual(minute.measure(reaction(when),series,when+timedelta(hours=2)).reason,'no_trades_in_window')

    def test_maintenance_and_unfinished_windows_do_not_become_observations(self):
        when=ny('2026-12-07T19:45:00')
        self.assertEqual(minute.measure(reaction(when),{},when+timedelta(hours=2)).reason,'crosses_session_break')
        when=ny('2026-12-06T23:30:00')
        self.assertEqual(minute.measure(reaction(when),captures(when),when+30*hours.MINUTE).status,'awaiting_outcome')

    def test_night_and_regular_groups_are_separate_and_civil_midnight_does_not_double_dates(self):
        rows=[];events=[]
        for i,(clock,phase) in enumerate([('2026-12-06T23:00:00','overnight'),('2026-12-07T00:30:00','overnight'),('2026-12-07T10:30:00','regular'),('2026-12-03T23:00:00','overnight')]):
            key=str(i)*64;events.append(event(key=key,category='macro'))
            rows.append(reaction(ny(clock),symbol='SPY.US',event_key=key,status='observed',sessions=[phase],
                trade_date=hours.trading_day(ny(clock)),absolute_pct=1,benchmark_pct=1,excess_pp=0))
        groups=minute.grouped_statistics(rows,events)
        night=next(row for row in groups if row.overnight_regime=='exchange_23h');regular=next(row for row in groups if row.sessions==['regular'])
        self.assertEqual(len(groups),3)
        self.assertEqual(next(row for row in groups if row.overnight_regime=='legacy_overnight').event_bundles,1)
        self.assertEqual((night.event_days,night.event_bundles,night.primary),(1,2,False));self.assertTrue(regular.primary)

    def test_overnight_controls_use_prior_trade_dates_and_matching_previous_evenings(self):
        when=ny('2026-12-20T23:30:00');current=captures(when);all_saved=dict(current);prior_days=[]
        for offset in range(-5,0):
            prior=ratings.calendar().session_offset(date(2026,12,21),offset).date();prior_days.append(prior)
            clock=datetime.combine(prior-timedelta(days=1),when.time(),hours.NY)
            for key,source in captures(clock).items():
                previous=all_saved.get(key)
                if previous:
                    bars=sorted([*previous.bars,*source.bars],key=lambda bar:bar.opened_at)
                    source=source.model_copy(update={'bars':bars,'source_rows':len(bars),
                        'fetched_at':max(previous.fetched_at,source.fetched_at)})
                all_saved[key]=source
        row=minute.measure(reaction(when),current,when+timedelta(hours=2));sample=event(key=row.event_key)
        with patch.dict(minute.PROTOCOL,{'control_lookback_sessions':5}):
            used=minute.add_controls([row],current,[sample],{sample.key:[]},when+timedelta(hours=2),lambda s,d:all_saved.get((s,d)))
        self.assertEqual(row.control_samples,5);self.assertEqual(row.control_dates,prior_days)
        self.assertIn(('SPY.US',date(2026,12,17)),used);self.assertIsNotNone(row.difference_from_controls_pp)

    def test_new_exchange_overnight_does_not_borrow_legacy_ats_controls(self):
        when=ny('2026-12-06T23:30:00');current=captures(when)
        row=minute.measure(reaction(when),current,when+timedelta(hours=2));sample=event(key=row.event_key)
        self.assertEqual(row.overnight_regime,'exchange_23h')
        with patch.dict(minute.PROTOCOL,{'control_lookback_sessions':5}),patch.object(minute,'saved_capture') as read:
            minute.add_controls([row],current,[sample],{sample.key:[]},when+timedelta(hours=2),read)
        read.assert_not_called()
        self.assertEqual((row.control_samples,row.control_exclusions['different_overnight_regime']),(0,5))
        self.assertIsNone(row.difference_from_controls_pp)

    def test_study_collects_sunday_night_and_both_sides_of_midnight_without_extra_jobs(self):
        when=ny('2026-12-06T23:30:00');data=captures(when,symbols=minute.MACRO_PROXIES);requested=[]
        sample=event(category='macro',subjects=['US_MARKET'],available_at=when,extracted_at=when)
        def load(provider,symbol,day):requested.append((symbol,day));return data[symbol,day]
        result=minute.study([sample],[],object(),as_of=when+timedelta(hours=2),load=load,saved=lambda *args:None)
        self.assertTrue(any(row.trade_date==date(2026,12,7) and row.status=='observed' for row in result.windows))
        self.assertIn(('SPY.US',date(2026,12,6)),requested);self.assertIn(('SPY.US',date(2026,12,7)),requested)
        self.assertEqual(len(requested),len(set(requested)));self.assertLessEqual(len(requested),minute.MAX_SERIES)

    def test_legacy_exact_revision_stays_readable_and_database_errors_do_not_fall_back(self):
        series=next(iter(captures(ny('2026-12-06T23:30:00')).values()))
        raw=series.model_copy(update={'schema_version':'minute-prices/1.1'}).model_dump(mode='json')
        with patch.object(minute,'committed_resource',side_effect=[LookupError(),(42,ny('2026-12-08T01:00:00'),raw)]) as read:
            result=minute.price_evidence(series.symbol,series.day,42)
        self.assertEqual(result.resource_revision,42);self.assertIn('v2:',result.series._resource_key);self.assertEqual(read.call_count,2)
        with patch.object(minute,'committed_resource',side_effect=ResourceUnavailable('database')) as read:
            with self.assertRaises(ResourceUnavailable):minute.price_evidence(series.symbol,series.day,42)
        self.assertEqual(read.call_count,1)


class MinutePaginationTests(TestCase):
    def setUp(self):
        self.provider=LongbridgeProvider();self.day=date(2026,12,7)
        start=datetime.combine(self.day,datetime.min.time(),hours.NY)
        self.rows=[{'timestamp':int((start+i*hours.MINUTE).timestamp()),'close':'100','volume':'100',
            'trade_session':{'regular':0,'pre':1,'post':2,'overnight':3}[hours.session_at(start+i*hours.MINUTE)]}
            for i in range(1440) if hours.session_at(start+i*hours.MINUTE)]
        self.rows.insert(0,{'timestamp':int((start-hours.MINUTE).timestamp()),'close':'100','volume':'100','trade_session':3})

    def gateway(self,method,params):
        self.assertEqual((method,params['path']),('api.post','/quote/history-candlesticks'))
        body=params['body'];self.assertEqual((body['period'],body['trade_session'],body['adjust_type']),(1,100,0))
        query=body['offset_request'];clock=datetime.strptime(query['date']+query['minute'],'%Y%m%d%H%M').replace(tzinfo=hours.NY)
        self.assertLessEqual(query['count'],1000)
        return {'symbol':'SPY.US','candlesticks':[row for row in self.rows if row['timestamp']<=clock.timestamp()][-query['count']:]}

    def test_full_23_hour_day_is_paginated_with_real_cursor_and_original_timestamps(self):
        with patch('market_signal.context_provider.datetime',Clock),patch.object(self.provider,'_quote_rpc',side_effect=self.gateway) as read:
            result=self.provider.minute_bars('SPY.US',self.day)
        self.assertEqual((len(result.bars),len(result.source_pages),read.call_count),(1380,2,2));self.assertFalse(result.pagination_limited)
        self.assertEqual(result.bars[0].opened_at,ny('2026-12-07T00:00:00'))
        self.assertEqual(result.bars[-1].opened_at,ny('2026-12-07T23:59:00'))
        self.assertFalse(any(bar.opened_at.astimezone(hours.NY).hour==20 for bar in result.bars))

    def test_ignored_cursor_wrong_identity_and_truncated_responses_fail_closed(self):
        for response in [{'symbol':'OTHER.US','candlesticks':[]},{'symbol':'SPY.US','candlesticks':[],'_truncated':True},
                         {'symbol':'SPY.US','candlesticks':self.rows[-1000:]}]:
            with self.subTest(response_keys=list(response)),patch('market_signal.context_provider.datetime',Clock),\
                 patch.object(self.provider,'_quote_rpc',return_value=response),self.assertRaises(ProviderError):
                self.provider.minute_bars('SPY.US',self.day)

    def test_pagination_budget_is_explicit_without_claiming_a_complete_day(self):
        def limited(method,params):
            response=self.gateway(method,params);response['candlesticks']=response['candlesticks'][-10:];return response
        with patch('market_signal.context_provider.datetime',Clock),patch.object(self.provider,'_quote_rpc',side_effect=limited) as read:
            result=self.provider.minute_bars('SPY.US',self.day)
        self.assertEqual((len(result.bars),read.call_count),(30,3));self.assertTrue(result.pagination_limited)
