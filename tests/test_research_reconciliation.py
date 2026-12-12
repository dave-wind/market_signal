from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from market_signal import company_review as industry, earnings_reconciliation as earnings
from market_signal import event_research, release_comparison as releases
from market_signal.forward_checks import RULES
from market_signal.event_models import FactVersion

AT = datetime(2026, 11, 10, 13, 30, tzinfo=timezone.utc)
CODE = '30771867'


def vintage(i, minutes, *, forecast=None, actual=None, source='calendar', unit='%', code=CODE, multiplier='1'):
    now = AT + timedelta(minutes=minutes)
    fields = dict(release_at=AT.isoformat(), period='2026-10', source_record_id='test-release',
                  source=source, forecast_value=forecast, actual_value=actual, unit=unit, multiplier=multiplier)
    fact = event_research.release_fact({'code':code, 'name':'Release'}, fields, now)
    return FactVersion(id=i, version=i, sha256='0'*64, first_seen_at=now, available_at=now, fact=fact)


class ReleaseComparisonTests(TestCase):
    def setUp(self):
        self.versions = {1:vintage(1, -90, forecast=2.9), 2:vintage(2, -30, forecast=3.2),
                         3:vintage(3, 1, forecast=3.2, actual=3.0)}
        self.case = dict(code=CODE, period='2026-10', release_at=AT.isoformat(), forecast=2.9, forecast_fact_id=1,
                         frozen_at=(AT-timedelta(minutes=60)).isoformat(), question=RULES[CODE][2],
                         outcome=dict(first_actual_fact_id=3, first_actual=3.0, pre_release_forecast=3.2, forecast_fact_id=2))

    def test_initial_and_latest_forecast_can_have_opposite_surprises(self):
        r = releases.compare(self.case, self.versions)
        self.assertEqual((r['frozen_difference'], r['last_difference'], r['verdict']), (.1,-.2,'支持'))
        self.assertEqual([r[k]['fact_id'] for k in ('frozen','last_forecast','actual')], [1,2,3])
        self.case['question'] = 'another question'
        self.assertEqual(releases.compare(self.case,self.versions)['verdict'], '证据不足')

    def test_incompatible_sources_units_or_late_vintage_never_score(self):
        for fields in ({'source':'other'}, {'unit':'points'}, {'multiplier':None}, {'code':'other'}):
            with self.subTest(fields=fields):
                r = releases.compare(self.case,{**self.versions,3:vintage(3,1,actual=3,**fields)})
                self.assertIsNone(r['frozen_difference'])
                self.assertIsNone(r['last_forecast'])
                self.assertEqual(r['verdict'],'证据不足')
        r = releases.compare(self.case,{**self.versions,1:vintage(1,-5,forecast=2.9),2:vintage(2,1,forecast=3.2)})
        self.assertIsNone(r['frozen'])
        self.assertIsNone(r['last_forecast'])
        self.assertEqual(r['actual']['value'],3)

    def test_future_release_and_flat_zero_forecast(self):
        pending = releases.compare({**self.case, 'outcome':None},self.versions)
        self.assertEqual(pending['frozen']['value'],2.9)
        self.assertIsNone(pending['actual'])
        self.case.update(forecast=0,outcome=dict(first_actual_fact_id=3,first_actual=0,forecast_fact_id=1,pre_release_forecast=0))
        values={1:vintage(1,-90,forecast=0),3:vintage(3,1,actual=0)}
        r=releases.compare(self.case,values)
        self.assertEqual((r['frozen_difference'],r['last_difference'],r['verdict']),(0,0,'证据不足'))

    def test_market_reaction_uses_exact_event_and_can_survive_rolling_reports(self):
        v={**self.versions,4:vintage(4,2,actual=3.1),5:vintage(5,2,actual=9,code='unrelated')}
        event=dict(key='package',category='macro',occurred_at=AT.isoformat(),fact_ids=[4,5],title='CPI bundle')
        window=dict(event_key='package',symbol='SPY.US',basis='reported_release',phase='after',historical_import=False,
                    clock_at=AT.isoformat(),clock_fact_ids=[4],horizon_minutes=15,status='observed',absolute_pct=-.3,
                    start_at=AT.isoformat(),end_at=(AT+timedelta(minutes=15)).isoformat(),confounded_by=['other'])
        actual=releases.compare(self.case,v)['actual']
        wrong=[{**window,'clock_fact_ids':[5]}, {**window,'basis':'local_availability'}, {**window,'historical_import':True}]
        r=releases.match_windows(actual,[event],wrong,v,12,None,{})
        self.assertFalse(r['windows'])
        self.assertIsNone(releases.match_windows(actual,[{**event,'fact_ids':[5]}],[window],v,12,None,{}))
        r=releases.match_windows(actual,[event],[window],v,12,None,{'other':'同时公布的另一事件'})
        self.assertEqual((r['series_count'],r['windows'][0]['return_pct'],r['windows'][0]['confounded_by']),
                         (2,-.3,['同时公布的另一事件']))
        self.assertEqual(releases.match_windows(actual,[],[],v,13,r,{}),r)
        missing={**window,'horizon_minutes':60,'status':'missing_data','reason':'missing_bars'}
        expanded=releases.match_windows(actual,[event],[{**missing,'horizon_minutes':15},missing],v,13,r,{})
        self.assertEqual([(w['minutes'],w['revision'],w['return_pct']) for w in expanded['windows']],[(15,13,None),(60,13,None)])

    def test_frozen_source_can_arrive_after_another_and_preserves_the_first_value(self):
        a=vintage(4,2,actual=3.2)
        other=vintage(5,1,actual=9,source='elsewhere')
        case={**self.case,'status':'已核对首次实际值','outcome':dict(first_actual=9,first_actual_fact_id=5)}
        v={**self.versions,4:a,5:other}
        group={a.fact.key:[a,v[3],v[2],v[1]]}
        r=releases.same_series(case,v,group,AT+timedelta(minutes=3))
        self.assertEqual((r['actual']['value'],r['frozen_difference'],r['last_difference']),(3,.1,-.2))
        pending=releases.same_series({**case,'outcome':None},v,{a.fact.key:[v[2],v[1]]},AT-timedelta(minutes=1))
        self.assertFalse(pending['forecast_final'])
        self.assertEqual(pending['last_forecast']['value'],3.2)

    def test_later_disagreement_suspends_the_verdict_and_preserves_original_facts(self):
        case={**self.case,'status':'已核对首次实际值'}
        audit=dict(code=CODE,release_at=case['release_at'],source_disagreement=True)
        versions=list(reversed(self.versions.values()))
        with patch.object(releases.event_store,'facts',return_value=versions), \
             patch.object(releases,'committed_resource',side_effect=releases.ResourceNotFound()):
            releases.reconcile([case],AT+timedelta(minutes=3),[audit])
            self.assertEqual(case['reconciliation']['verdict'],'证据不足')
            self.assertEqual(case['outcome']['first_actual_fact_id'],3)
            releases.reconcile([case],AT+timedelta(minutes=5),[{**audit,'source_disagreement':False}])
            self.assertEqual(case['reconciliation']['verdict'],'支持')


class IndustryReviewTests(TestCase):
    def test_diagnostic_fills_only_its_own_archive_and_retries_incomplete_prices(self):
        calendar=industry.ratings.calendar()
        days=list(calendar.sessions_in_range(calendar.session_offset(AT.date(),-63),AT.date()).date)
        provider=Mock()
        provider.daily_closes.return_value={d:10+i for i,d in enumerate(days)}
        def fetch(key,loader,model,ttl):
            self.assertTrue(key.startswith('industry-prices/'))
            return loader()
        with patch.object(industry,'read_resource',side_effect=fetch), \
             patch.object(industry,'committed_resource',side_effect=[industry.ResourceNotFound(),(14,None,{}),industry.ResourceNotFound()]):
            features,revision=industry.daily_features('NEW.US',days,provider)
            self.assertEqual((features['close'],revision),(73,14))
            del provider.daily_closes.return_value[days[20]]
            with self.assertRaises(ValueError):industry.daily_features('NEW.US',days,provider)

    def test_only_verified_equity_industries_receive_a_proxy(self):
        base=dict(kind='stock',industry='汽车制造商',business='Automotive manufacturer')
        self.assertEqual(industry.benchmark(base),'XLY.US')
        for change in ({'industry':'未归类'}, {'kind':'etf_unverified'}, {'kind':'leveraged_etf'}, {'business':None}):
            self.assertIsNone(industry.benchmark({**base,**change}))

    def test_relative_returns_are_same_horizon_spreads_with_local_missingness(self):
        values={'A':({'return_20d':3},7),'X':({'return_20d':1},8),'SPY.US':({'return_20d':-2},9)}
        row=industry.relative_returns('A','X',values)[1]
        self.assertEqual((row['stock_market'],row['stock_industry'],row['industry_market']),(5,2,3))
        self.assertEqual(industry.relative_returns('A',None,values)[1],
                         dict(sessions=20,stock_market=5,stock_industry=None,industry_market=None))
        self.assertIsNone(industry.relative_returns('A','X',values)[0]['stock_market'])

    def test_margin_uses_period_and_percentage_field(self):
        obs={'name':'支付价格','period':'2026-11','value':67}
        margin={'field':'GrossMgn','percent':True,'values':[{'period':'Q2 2026','value':'2'},
                {'period':'2026','value':'55'},{'period':'Q3 2026','value':'0'}]}
        book={'source_revision':17,'financial_report':{'list':{'IS':{'indicators':[{'accounts':[margin]}]}}}}
        channel=industry.cost_channel(book,{'revision':18,'factors':[dict(id='mf.input_prices',observations=[obs])]})
        self.assertEqual(channel['margins'],[{'period':'Q3 2026','value':0},{'period':'Q2 2026','value':2}])
        self.assertEqual(channel['surveys'],[obs])
        self.assertEqual((channel['financial_revision'],channel['macro_revision']),(17,18))


class EarningsReviewTests(TestCase):
    @staticmethod
    def raw(period='Q3 2027', flag=False):
        return dict(currency='USD',current_period='qf',list=[dict(period_text=period,details=[
            dict(key='eps',estimate='0',actual=9,is_released=flag),dict(key='revenue',estimate='80',is_released=flag)])])

    def test_reported_consensus_or_unknown_units_cannot_be_used_as_pre_release(self):
        self.assertEqual(earnings.periods(self.raw())['Q3 2027'],(False,dict(revenue=80,eps=0)))
        self.assertEqual(earnings.periods(self.raw(flag=True))['Q3 2027'],(True,dict(revenue=None,eps=None)))
        for update in ({'currency':'HKD'},{'current_period':'annual'}):
            with self.assertRaises(ValueError):earnings.periods({**self.raw(),**update})

    def test_issuer_table_fiscal_date_and_guidance_match_original_quarters(self):
        title,_=earnings.issuer_location('Q3 2027')
        parts=[title,'November 17, 2026','The third quarter ended October 25, 2026.',
               'NVIDIA’s outlook for the fourth quarter of fiscal 2027','Revenue is expected to be $130.0 billion, plus or minus 3%.',
               'CONDENSED CONSOLIDATED STATEMENTS OF INCOME','In millions, except per share data','Three Months Ended',
               'October 25, October 26,','2026 2025','Revenue $ 115,844 $ 57,006','Net income per share:',
               'Basic $ 2.71 $ 1.31','Diluted $ 2.70 $ 1.30','Weighted average shares','Diluted 24,186']
        raw=''.join('<p>'+p+'</p>' for p in parts).encode()
        now=datetime(2026,12,1,tzinfo=timezone.utc)
        r=earnings.parse_announcement('Q3 2027',raw,now)
        self.assertEqual((r['eps'],r['revenue'],r['guidance']['period'],r['guidance']['band_pct']),(2.7,115844000000,'Q4 2027',3))
        self.assertEqual(r['paragraphs'],{'eps':14,'revenue':11})
        for body in (raw.replace(b'Third Quarter Fiscal',b'Second Quarter Fiscal'),
                     raw.replace(b'October 25, October 26,',b'October 26, October 25,'),raw.replace(b'In millions',b'In thousands')):
            with self.assertRaises(ValueError):earnings.parse_announcement('Q3 2027',body,now)
        self.assertEqual(earnings.adjacent('Q4 2027',1),'Q1 2028')
        self.assertIn('Fourth-Quarter-and-Fiscal',earnings.issuer_location('Q4 2027')[1])

    def test_pre_release_receipts_reconcile_and_post_release_estimates_cannot_leak(self):
        released={'period':'Q3 2027','published_on':'2026-11-17','revenue':100,'eps':4}
        guidance={'period':'Q2 2027','published_on':'2026-08-26','revision':5,'url':'https://example.com',
                  'guidance':{'period':'Q3 2027','revenue':90,'band_pct':2,'paragraph':5}}
        saved={'symbol':earnings.ISSUER,'period':'Q3 2027','currency':'USD','revenue':95,'eps':3,'observed_at':'2026-11-16T20:00:00Z'}
        late=SimpleNamespace(first_seen_at=datetime(2026,11,17,14,tzinfo=timezone.utc),revision_id=3,
                             edition=SimpleNamespace(published_at=datetime(2026,11,16,14,tzinfo=timezone.utc),
                                 evidence={'earnings':{earnings.ISSUER:[dict(period='Q3 2027',currency='USD',
                                      estimate_eps_gaap=9,actual_eps_gaap=None)]}}))
        provider=Mock()
        provider.quarterly_consensus.return_value=self.raw(flag=True)
        now=datetime(2026,12,1,tzinfo=timezone.utc)
        def at(keys,model,cutoff):
            if keys[0].endswith('Q3 2027'):
                self.assertEqual(cutoff.astimezone(timezone.utc),datetime(2026,11,17,5,tzinfo=timezone.utc)-timedelta(microseconds=1))
                return {keys[0]:(4,cutoff,saved)}
            return {}
        with patch.object(earnings,'resources_at',side_effect=at),patch.object(earnings,'announcement',side_effect=[guidance,released]), \
             patch('market_signal.rating_review.frozen_ratings',return_value=[late]),patch.object(earnings,'update_on_change') as write:
            q=earnings.collect(provider,now)['quarters'][1]
        write.assert_not_called()
        self.assertEqual([q['metrics'][k]['difference'] for k in ('revenue','eps')],[5,1])
        self.assertIsNone(q['first_frozen_eps'])
        self.assertEqual(q['guidance_difference'],10)
        self.assertIsNone(earnings.quarter_review('Q3 2027',released,None,None,[])['metrics']['eps']['difference'])
