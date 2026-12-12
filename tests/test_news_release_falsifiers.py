from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import TestCase

from market_signal import event_research as research, event_store as store, falsifiers, ratings
from market_signal.event_models import FactVersion
from market_signal.release_linkage import update_timing
from market_signal.validation_models import ClosingCapture


class ReleaseIdentityTests(TestCase):
    def test_policy_local_dates_collapse_without_splicing_pre_release_forecasts(self):
        at=datetime(2026,12,9,19,tzinfo=timezone.utc);code='30771885'
        def version(n,period,when,actual=None,forecast=None):
            fact=research.release_fact({'code':code,'name':'利率'},{'period':period,'source_record_id':period,
                'release_at':at.isoformat(),'source':'fixture','actual_value':actual,'forecast_value':forecast,
                'unit':'百分比','multiplier':'1'},when)
            return FactVersion(id=n,version=n,sha256='a'*64,first_seen_at=when,available_at=when,fact=fact)
        values=[version(1,'2026-12-09',at-timedelta(days=1),forecast=4),
                version(2,'2026-12-10',at+timedelta(minutes=25),actual=4.125)]
        audit=research.release_audit(values,at+timedelta(hours=1));self.assertEqual(len(audit),1)
        row=audit[0];self.assertEqual((row['fact_id'],row['meeting_date'],row['first_observed_fact_id']),(2,'2026-12-09',2))
        self.assertEqual({r['period'] for r in row['source_records']},{'2026-12-09','2026-12-10'})
        self.assertIsNone(row['pre_release_forecast'])
        legacy=store.digest([code,'2026-12-10',at.isoformat()])
        marks={legacy:research.release_fingerprint(row,legacy=True)}
        self.assertTrue(research.matches_release(marks,row))
        self.assertFalse(research.matches_release(marks,{**row,'actual':4.25}))
        self.assertEqual(research.release_fingerprint(row),research.release_fingerprint({**row,'unit':'Percent','multiplier':None,
                         'previous':None,'pre_release_forecast':None,'source_record_id':'other-source'}))
        self.assertNotEqual(research.release_identity(row),research.release_identity({**row,'period':'2026-12-07'}))
        self.assertNotEqual(research.release_identity(row),research.release_identity({**row,'release_at':(at+timedelta(minutes=30)).isoformat()}))
        update_timing(row,[],{})
        self.assertEqual(row['delays_seconds']['release_to_observation'],1500)
        self.assertIsNone(row['delays_seconds']['dispatch_to_claim'])


class FalsifierTests(TestCase):
    start=date(2026,12,10)
    issued=datetime(2026,12,10,17,tzinfo=timezone.utc)
    def parse(self,text,symbol='KO.US',name='可口可乐'):
        return falsifiers.compile_rule(SimpleNamespace(id=symbol,name=name,grade=3,falsifier=text))
    def capture(self,end):
        days=list(ratings.calendar().sessions_in_range(self.start,end).date)
        return ClosingCapture(fetched_at=datetime(2027,2,1,tzinfo=timezone.utc),start=self.start,end=end,
            closes={s:{d:100+i*k for i,d in enumerate(days)} for s,k in [('KO.US',-1),('SPY.US',1),('XLP.US',0)]})
    def test_all_benchmarks_need_complete_adjusted_windows(self):
        rule=self.parse('若未来5日可口可乐累计同时跑输SPY和XLP，降评。')
        end=date(2026,12,17);cap=self.capture(end);refs={'KO.US':21,'XLP.US':22,'SPY.US':23}
        def result(through):return falsifiers.evaluate(rule,self.issued,through,cap,refs,[],{})
        self.assertEqual(result(self.start)['status'],'waiting')
        self.assertEqual(result(end)['status'],'triggered')
        self.assertEqual(result(end)['returns'][1]['price_revisions'],{'KO.US':21,'XLP.US':22})
        cap.closes['XLP.US'][end]=90
        self.assertEqual(result(end)['status'],'not_triggered')
        cap.blocked_edges['SPY.US']=[end]
        self.assertEqual(result(end)['status'],'missing_data')
        self.assertIsNone(self.parse('若利率持续缓和且随后5日跑赢SPY，重评。'))
        self.assertIsNone(self.parse('若苹果随后5日跑赢SPY，重评。'))
    def test_yield_crossing_uses_local_availability_for_following_entry(self):
        rule=self.parse('若两年美债收益率重上4.84%且可口可乐随后5日跑输SPY，降评。')
        through=date(2026,12,18);cap=self.capture(through)
        obs={'session':self.start,'value':4.90,'previous':4.80,'revision':99,
             'available_at':datetime(2026,12,11,13,tzinfo=timezone.utc)}
        result=falsifiers.evaluate(rule,self.issued,through,cap,{'KO.US':1,'SPY.US':2},[],{'BD.US2Y':{self.start:obs}})
        self.assertEqual((result['entry'],result['due'],result['status']),(date(2026,12,11),through,'triggered'))
        self.assertEqual(result['gates'][0]['observation']['revision'],99)
    def test_next_release_uses_the_first_actual_and_frozen_forecast_only(self):
        rule=self.parse('若下次核心CPI超预期且随后5日跑赢SPY，上调。')
        through=date(2026,12,18)
        row={'code':'30771867','release_at':'2026-12-11T13:30:00Z','first_actual_seen_at':'2026-12-11T13:41:00Z',
             'unit':'百分比','multiplier':'1',
             'first_actual':2.9,'actual':3.3,'first_actual_fact_id':7,'forecast_fact_id':2,
             'pre_release_forecast':2.9,'forecast_status':'captured_before_release'}
        def run():return falsifiers.evaluate(rule,self.issued,through,self.capture(through),{},[row],{})
        self.assertEqual(run()['status'],'not_triggered')
        row['forecast_status']='not_captured_before_release'
        self.assertEqual(run()['status'],'missing_data')

    def test_monthly_actual_must_meet_the_original_strict_bound(self):
        rule=self.parse('若11月核心CPI同比低于2.9%，且小鹏随后5个交易日累计跑赢SPY，重评。','XPEV.US','小鹏汽车')
        gate=rule['gates'][0];cut=self.issued+timedelta(days=2)
        row={'code':'30771867','period':'2026-11','release_at':'2026-12-11T13:30:00Z',
             'first_actual_seen_at':'2026-12-11T13:58:00Z','first_actual_fact_id':5,'first_actual':2.9,'unit':'百分比','multiplier':'1'}
        self.assertEqual(falsifiers.release_gate(gate,self.issued,cut,[row])[0],'not_triggered')
        self.assertEqual(falsifiers.release_gate(gate,self.issued,cut,[{**row,'period':'2026-10'}])[0],'waiting')
        self.assertEqual(falsifiers.release_gate(gate,self.issued,cut,[{**row,'multiplier':'100'}])[0],'missing_data')

    def test_crypto_gate_uses_actual_spot_observations_and_etf_trading_sessions(self):
        text='若BTC收复UTC前收50438.99美元且IBIT随后5日跑赢SPY，重评。'
        c=SimpleNamespace(id='IBIT.US',name='比特币板块',grade=2,falsifier=text)
        self.assertIsNone(falsifiers.compile_rule(c,{}))
        rule=falsifiers.compile_rule(c,{'crypto_market':{'assets':[{'symbol':'BTC-USD','history':{'close':50438.99}}]}})
        t=self.issued; obs=[{'as_of':t+timedelta(minutes=m),'available_at':t+timedelta(minutes=m,seconds=2),
                             'value':v,'revision':i} for i,(m,v) in enumerate([(-2,49000),(3,50439)])]
        cap=self.capture(date(2026,12,17));cap.closes['IBIT.US']={d:300-price for d,price in cap.closes['KO.US'].items()}
        result=falsifiers.evaluate(rule,t,self.start,cap,{},[],{'BTC-USD':obs})
        self.assertEqual(result['status'],'waiting');self.assertEqual(result['due'],date(2026,12,17))
        self.assertEqual(result['gates'][0]['observation']['revision'],1)
    def test_joint_consecutive_window_uses_the_same_five_closes(self):
        rule=self.parse('若十年利率连续5日低于4.90%且KO同期跑输SPY，降评。')
        through=date(2026,12,17);cap=self.capture(through)
        obs={d:{'value':4.8,'revision':i} for i,d in enumerate(cap.closes['SPY.US'])}
        def evaluate():return falsifiers.evaluate(rule,self.issued,through,cap,{'KO.US':1,'SPY.US':2},[],{'BD.US10Y':obs})
        self.assertEqual(evaluate()['status'],'triggered')
        obs[through]['value']=4.9;self.assertEqual(evaluate()['status'],'waiting')

    def test_new_rules_need_an_actual_receipt_before_entry_and_used_observations(self):
        registered={'registered_at':self.issued+timedelta(seconds=15)}
        self.assertEqual(falsifiers.qualification(registered,self.issued),'prospective')
        self.assertEqual(falsifiers.qualification(registered,self.issued,[{'available_at':self.issued}]),'historical')
        self.assertEqual(falsifiers.qualification({'registered_at':self.issued+timedelta(days=1)},self.issued),'historical')
        self.assertEqual(falsifiers.qualification(None,self.issued),'historical')
