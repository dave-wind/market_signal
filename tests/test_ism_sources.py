from datetime import datetime,timezone
from unittest import TestCase
from unittest.mock import MagicMock,patch

from market_signal import ism_sources as ism,macro_assessment as macro,policy_expectations as policy
from market_signal.futu_quotes import FutuQuotes,QuoteError
from market_signal.resource_store import ResourceUnavailable

NOW=datetime(2026,12,3,15,30,tzinfo=timezone.utc)


def event(indicator='105',value='55.8',timestamp=1796310000):
    return {'item_type':'ECONOMIC_DATA','country':'United States','title':'U.S. ISM Non-Manufacturing PMI',
        'detail_url':'https://news.futunn.com/new-calendar/detail?indicatorId='+indicator,
        'timestamp':timestamp,'actual':value,'consensus':'54.5','previous':'54.5','article_id':'fixture'}


def capture(items):
    return ism.CalendarCapture(fetched_at=NOW,items=items,pages=1,total=len(items),returned=len(items),complete=True)


class ISMSourceTests(TestCase):
    def test_futu_events_keep_one_metric_and_preserve_source_identity(self):
        raw=ism.event_rows(capture([event(),event()]),88)
        self.assertEqual(len(raw['30771978']),1)
        row=raw['30771978'][0]
        self.assertEqual(row['period'],'2026-11-01')
        self.assertEqual(row['source_revision'],88)
        self.assertIn('convention',row['period_basis'])
        spec={'code':'30771978','name':'ISM 服务业 PMI','axis':'growth','raw':{'data':raw['30771978']}}
        reading=macro.release_statistics(spec,NOW)
        self.assertEqual(reading.value,55.8)
        self.assertEqual(reading.source,ism.SOURCE)
        self.assertAlmostEqual(reading.surprise,1.3)

    def test_ism_conflicts_unknown_country_and_invalid_values_are_not_silently_used(self):
        with self.assertRaises(QuoteError):ism.event_rows(capture([event(),event(value='59.9')]),1)
        self.assertFalse(ism.event_rows(capture([{**event(),'country':'China'},event(value='999')]),1)['30771978'])

    def test_future_events_do_not_become_observed_facts(self):
        raw=ism.event_rows(capture([event()]),1)
        spec={'code':'30771978','name':'ISM 服务业 PMI','axis':'growth','raw':{'data':raw['30771978']}}
        self.assertIsNone(macro.release_statistics(spec,datetime(2026,12,3,14,tzinfo=timezone.utc)))
        self.assertEqual(macro.pending_release(spec,datetime(2026,12,3,14,tzinfo=timezone.utc)).status,'awaiting_release')

    def test_macro_fetch_stops_requesting_longbridge_ism_and_has_unique_ids(self):
        provider=MagicMock()
        provider.macro_history.return_value={'data':[]}
        specs=[{'code':code,'name':name,'axis':axis,'source':ism.SOURCE,'error':None,'raw':{'data':[]}}
               for code,name,axis in macro.INDICATORS if code in macro.ISM_CODES]
        with patch.object(macro,'context_provider',return_value=provider),patch('time.sleep'), \
                patch.object(macro,'read_resource',side_effect=lambda key,load,*a,**kw:load()), \
                patch.object(macro,'committed_resource',side_effect=ResourceUnavailable('not seeded')), \
                patch.object(ism,'series',return_value=specs),patch('market_signal.event_research.sync_releases'):
            result=macro.source_releases()
        requested={call.args[0] for call in provider.macro_history.call_args_list}
        self.assertFalse(requested & macro.ISM_CODES)
        self.assertEqual(len(requested),7)
        self.assertEqual(len({row['code'] for row in result.series}),15)

    def test_calendar_pagination_requires_completion_and_reports_actual_coverage(self):
        api=object.__new__(FutuQuotes)
        api._request=MagicMock(side_effect=[
            {'data':{'items':[event()]},'pagination':{'completed':False,'page_flag':'next','total':2}},
            {'data':{'items':[event('107','68.5')]},'pagination':{'completed':True,'page_flag':'','total':1}}])
        result=api.economic_calendar(NOW.date(),NOW.date())
        self.assertEqual((result['pages'],result['returned'],result['total']),(2,2,2))
        self.assertEqual(api._request.call_args.args[1]['page_flag'],'next')
        api._request.return_value={'data':{'items':[]},'pagination':{}}
        api._request.side_effect=None
        with self.assertRaises(QuoteError):api.economic_calendar(NOW.date(),NOW.date())


class PolicyExpectationsTests(TestCase):
    def test_structured_rate_distribution_uses_percent_not_stock_probability(self):
        captured=policy.Capture(fetched_at=NOW,buckets=[
            {'meeting_date':'2026-12-09','target_range':'4.00-4.25%','probability':93.5},
            {'meeting_date':'2026-12-09','target_range':'4.25-4.50%','probability':6.5}])
        result=policy.normalize(captured,123,NOW)
        self.assertEqual(result.outcomes[0].probability_pct,93.5)
        self.assertIsNone(result.source_as_of)
        self.assertEqual(str(result.meeting_date),'2026-12-09')
        self.assertNotIn('probability_up',type(result).model_fields)

    def test_incomplete_or_conflicting_distribution_is_not_renormalized(self):
        captured=policy.Capture(fetched_at=NOW,buckets=[
            {'meeting_date':'2026-12-09','target_range':'4.00-4.25%','probability':20}])
        with self.assertRaises(QuoteError):policy.normalize(captured,1,NOW)
        captured.buckets.append(policy.RateBucket(meeting_date='2026-12-09',target_range='4.00-4.25%',probability=100))
        with self.assertRaises(QuoteError):policy.normalize(captured,1,NOW)
