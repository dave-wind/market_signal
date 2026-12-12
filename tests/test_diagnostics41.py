"""Deterministic tests for the parallel 4.1 research diagnostics. No live providers."""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import ValidationError

from market_signal import (experiment_scoring, falsifiers, opportunities, ratings,
                           research_diagnostics as diag, research_metrics, research_v4,
                           risk_monitor as risk, verified_outcomes as verified)
from market_signal.api import app
from market_signal.validation_models import ClosingCapture

CAL = ratings.calendar()
DAY = date(2026,12,14)
AT = datetime(2026,12,12,4,37,tzinfo=timezone.utc)
ENTRY = CAL.next_session(DAY).date()
DUE = CAL.session_offset(ENTRY,20).date()
DAYS = list(CAL.sessions_in_range(ENTRY,DUE).date)


def sample():
    prices = {s:dict.fromkeys(DAYS,100.) for s in ('AAPL.US','SPY.US')}
    prices['AAPL.US'][DUE]=95.
    def check(series):
        return NS(blocked_days=[],rejected={},blocked_edges=[],source_gaps=[],findings=[],
                  pairs={d:(p,p) for d,p in series.items()})
    return prices,NS(sessions=DAYS,checks={s:check(series) for s,series in prices.items()})


class PriceTests(TestCase):
    def test_experiment_recheck_does_not_fall_back_past_quarantine(self):
        prices,board=sample()
        reader=NS(window=lambda symbol,start,stop:verified.measured(symbol,DAYS,prices,board))
        checked=lambda:experiment_scoring.outcome_reader(DUE, prices, verified=reader)('AAPL.US',ENTRY,DUE)
        self.assertEqual(checked(),-5)
        board.checks['SPY.US'].blocked_edges=[ENTRY]
        self.assertEqual(checked(),-5)
        board.checks['SPY.US'].blocked_edges=[DAYS[1]]
        self.assertIsNone(checked())
        self.assertEqual(experiment_scoring.outcome_reader(DUE,prices)('AAPL.US',ENTRY,DUE),-5)

    def test_missing_middle_and_bad_closes(self):
        prices,board=sample()
        def status():return verified.measured('AAPL.US',DAYS,prices,board)['status']
        prices['SPY.US'].pop(DAYS[5])
        self.assertEqual(status(),'missing_price')
        prices['SPY.US'][DAYS[5]]=101
        self.assertEqual(status(),'disputed_edge')
        board.checks['SPY.US'].blocked_days=[DAYS[5]]
        self.assertEqual(status(),'disputed_close')
        board.checks.pop('SPY.US')
        self.assertEqual(status(),'missing_quality')

    def test_not_due_never_reads_price_legs(self):
        p=verified.Prices(1,NS(data_through=ENTRY,price_quality_revision=None))
        with patch.object(p,'load',side_effect=AssertionError):
            self.assertEqual(p.window('AAPL.US',ENTRY,DUE)['status'],'pending')

    def test_adjustment_changing_only_scale_is_acceptable(self):
        prices,board=sample()
        prices['AAPL.US']={d:2*p for d,p in prices['AAPL.US'].items()}
        self.assertEqual(verified.measured('AAPL.US',DAYS,prices,board)['result_pct'],-5)

    def test_model_changed_to_neutral_and_reversal(self):
        self.assertEqual(diag.changes(2,3,2.5)['gain_pp'],2.5)
        self.assertEqual(diag.changes(2,3,-2)['gain_pp'],-2)
        self.assertEqual(diag.changes(4,2,-2)['gain_pp'],4)
        self.assertEqual(diag.changes(4,5,-2)['gain_pp'],0)
        self.assertIsNone(diag.changes(4,None,3)['gain_pp'])
        self.assertIsNone(diag.changes(4,2,None)['gain_pp'])
        rows=[dict(entry=i,change='to_neutral',gain_pp=v) for i,v in [(1,2),(1,4),(2,-1),(3,None)]]
        self.assertEqual(diag.pair_summary(rows)['gain_pp'],1)
        self.assertEqual(diag.pair_summary(rows)['missed'],1)


class FalsifierTests(TestCase):
    def setUp(self):
        self.card=NS(name='苹果',id='AAPL.US',grade=4,
                     falsifier='若苹果自参考收盘起5个交易日累计跑输SPY超过2个百分点，重评。')
        self.days=DAYS[:6]
        self.capture=ClosingCapture(start=ENTRY,end=self.days[-1],fetched_at=AT,
            closes={s:dict.fromkeys(self.days,100.) for s in ('AAPL.US','SPY.US')})

    def check(self,end_price):
        rule=falsifiers.compile_rule(self.card)
        self.capture.closes['AAPL.US'][self.days[-1]]=end_price
        return falsifiers.price_test(rule,self.days,self.capture,{'AAPL.US':1,'SPY.US':2})[0]

    def test_strict_negative_threshold_before_rounding(self):
        self.assertEqual(self.check(98.75),'not_triggered')
        self.assertEqual(self.check(98.01),'not_triggered')
        self.assertEqual(self.check(98),'not_triggered')
        self.assertEqual(self.check(97.99),'triggered')
        self.assertEqual(self.check(97.999999999),'triggered')
        self.capture.blocked_edges['SPY.US']=[self.days[2]]
        self.assertEqual(self.check(97.99),'missing_data')

    def test_positive_relative_threshold_and_rising_benchmark(self):
        self.card.falsifier='若苹果自参考收盘起5个交易日累计跑赢SPY超过2个百分点，向上重评。'
        self.capture.closes['SPY.US'][self.days[-1]]=103
        self.assertEqual(self.check(105),'not_triggered')
        self.assertEqual(self.check(105.01),'triggered')

    def test_no_guessing_units_subject_or_anchor(self):
        raw=self.card.falsifier
        for a,b in [('苹果','可乐'),('个百分点','%'),('5个交易日','一段时间'),('超过','不少于'),('参考收盘','盘中')]:
            self.card.falsifier=raw.replace(a,b)
            self.assertIsNone(falsifiers.compile_rule(self.card))

    def test_structured_constraints_and_frozen_refs(self):
        spec=falsifiers.explicit_condition(self.card).model_dump(mode='json')
        q=research_v4.ThesisReview(operation='thesis_review',symbol='AAPL.US',source_revision=5)
        packet=NS(question=q,facts=dict(original={},prices={},evidence={'fact1':{}}),
                  status='awaiting_model',gaps=[])
        answer=dict(interpretation='原方向需要进一步证据确认',alternative='也可能是行业共振',falsifier='失去相对优势后复核',
                    evidence_ids=['original','prices','evidence'],fact_ids=['fact1'],channel='cost',
                    already_reflected='行业已出现反应',condition=spec,qualitative_reason=None)
        self.assertEqual(research_v4.validate_answer(packet,answer).condition.threshold,'-2')
        for key,value in (('operator','gt'),('symbol','NVDA.US'),('unit','percent'),('threshold','NaN'),
                          ('threshold','1e2'),('benchmark','XLP.US'),('anchor','now'),('code','script')):
            with self.assertRaises(ValueError):
                research_v4.validate_answer(packet,{**answer,'condition':{**spec,key:value}})
        with self.assertRaises(ValueError):
            research_v4.validate_answer(packet,{**answer,'fact_ids':['imaginary']})
        with self.assertRaises(ValidationError):
            research_v4.validate_answer(packet,{**answer,'condition':None})
        result=research_v4.validate_answer(packet,{**answer,'condition':None,'qualitative_reason':'没有可复核的数值门槛'})
        self.assertIsNone(result.condition)


class CalendarTests(TestCase):
    plan=NS(registered_at=AT,sessions=120,horizon=20,keep=6,minimum_dates=60)

    def test_no_future_is_a_failure(self):
        board=opportunities.summarize(self.plan,AT,DAY-timedelta(days=3),{},{},{})
        days=board['opportunities']
        self.assertEqual(board['counts'],{'future':120})
        self.assertEqual(days[0]['due'],'2027-01-14')
        self.assertEqual(days[59]['due'],'2027-04-12')
        self.assertEqual(days[-1]['due'],'2027-07-08')
        self.assertEqual(board['deadline_dates'],0)
        self.assertIsNone(board['gain_pp'])

    def test_one_date_one_vote_and_missing_days_stay_visible(self):
        row=dict(day=str(DAY),source_revision=12,entry=str(ENTRY),due=str(DUE),overlap=5,
                 gain_pp=1.5,status='observed',created_at='2026-12-14T21:35:00Z',result_revision=1,job_id='a')
        d2=DAYS[1]
        board=opportunities.summarize(self.plan,CAL.session_close(DUE),DUE,
            {str(DAY):[row,{**row,'gain_pp':7.,'job_id':'b'}],
             str(ENTRY):[dict(source_revision=13,job_id='c',status='failed',created_at='t')]},
            {DAY:12,ENTRY:13,d2:14},{d2:dict(reasons=['无方向'])})
        self.assertEqual([r['status'] for r in board['opportunities'][:4]],['observed','failed','blocked_data','no_official'])
        self.assertEqual(board['dates'],1)
        self.assertEqual(board['due_dates'],1)
        self.assertEqual(board['gain_pp'],1.5)
        self.assertEqual(board['delivered_dates'],1)
        self.assertEqual(board['rows'][1]['status'],'duplicate')
        self.assertIsNone(board['rows'][1]['gain_pp'])

    def test_interval_eligibility(self):
        for n,state in [(59,'insufficient'),(60,'degenerate'),(61,'sensitivity_only'),(120,'sensitivity_only')]:
            result=opportunities.intervals({k:[k%9] for k in range(n)},60)
            self.assertEqual(result['60']['status'],state)
            self.assertEqual(result['60']['interval'] is None,n<=60)
            self.assertEqual(result['20']['interval'] is None,n<60)

    def test_decomposition(self):
        x=research_metrics.selection_scores({'a':-4,'b':3,'c':1},['c','b'],{'a':3,'b':1,'c':2})
        self.assertEqual(x['added'],['c'])
        self.assertEqual(x['dropped'],['a'])
        self.assertEqual(x['gain_pp'],x['added_pp']-x['dropped_pp'])

    def test_api_rejects_bad_pins(self):
        client=TestClient(app)
        for path in ('opportunities?registration_revision=0','diagnostics?revision=-1'):
            self.assertEqual(client.get('/v1/research/validation/'+path).status_code,422)

    def test_historical_reads_obey_report_clock(self):
        with patch.object(opportunities,'enrollment',return_value=None) as read:
            self.assertEqual(opportunities.monitor(NS(generated_at=AT),fixed=True)['status'],'unregistered')
            read.assert_called_once_with(None,AT)


class ClockTests(TestCase):
    def test_same_quarter_no_period_rollover_or_split(self):
        rows=[dict(period='Q3 2027',currency='USD',estimate_eps_gaap='4.2'),
              dict(period='Q1 2027',currency='USD',estimate_eps_gaap='2.45'),
              dict(period='Q4 2026',currency='USD',actual_eps_gaap='2.33')]
        selected=diag.candidate_quarter(rows)
        self.assertEqual(selected['period'],'Q1 2027')
        _,board=sample()
        check=board.checks['AAPL.US']
        past=[dict(selected,estimate_eps_gaap='2.25')]
        self.assertEqual(diag.eps_delta(selected,past,check,ENTRY,DUE),('0.20','compared'))
        self.assertEqual(diag.eps_delta(selected,[rows[0]],check,ENTRY,DUE),(None,'rollover'))
        self.assertEqual(diag.eps_delta(selected,[dict(selected,currency='HKD')],check,ENTRY,DUE),(None,'rollover'))
        check.findings=[NS(kind='split',day=DUE,result='confirmed')]
        self.assertEqual(diag.eps_delta(selected,past,check,ENTRY,DUE),(None,'uncertain_basis'))
        self.assertIsNone(diag.candidate_quarter(rows+rows))
        self.assertIsNone(diag.candidate_quarter([dict(period='unclear')]))

    def test_release_group_and_prior_clock(self):
        t=AT.isoformat()
        r=dict(release_at=t,forecast_seen_at=(AT-timedelta(hours=1)).isoformat(),pre_release_forecast=0,
               unit='%',multiplier='1',forecast_status='captured_before_release',surprise=1,
               first_actual_seen_at=(AT+timedelta(minutes=10)).isoformat(),first_actual=1,
               available_at=(AT+timedelta(minutes=25)).isoformat())
        out=diag.macro_clock([r,r,{**r,'forecast_seen_at':t},{**r,'source_disagreement':True},
                              {**r,'historical_import':True}],AT+timedelta(minutes=30))
        self.assertEqual((out['eligible_instants'],out['within_15m'],out['within_60m']),(1,0,2))
        self.assertEqual(diag.macro_clock([r],AT)['usable'],0)

    def test_risk_eligibility_and_no_historical_fill(self):
        with patch.object(risk,'read_resource',side_effect=AssertionError):
            self.assertIsNone(risk.tick(DAY,AT))
            self.assertIsNone(risk.tick(DAY,CAL.session_close(DAY)))
        prior=[(i,None,NS(model_pct=i,baseline_pct=2*i)) for i in range(1,61)]
        self.assertEqual(risk.thresholds(prior[:-1]),{'model_pct':None,'baseline_pct':None,'vix_close':None})
        self.assertEqual(risk.thresholds(prior),{'model_pct':48,'baseline_pct':96,'vix_close':None})

    def test_first_crossing_and_loss_denominators(self):
        prices=dict.fromkeys(DAYS,100.)
        prices[DAYS[4]]=95
        prices[DAYS[9]]=89
        result=risk.outcome(DAYS,prices)
        self.assertEqual(result['drawdown_pct'],11)
        self.assertEqual(result['first']['crossing'],str(DAYS[4]))
        x=dict(day=str(DAY),status='observed',model_pct=12,model_pct_alert=True,realized_pct=15,first=result['first'])
        rows=[x,{**x,'day':str(ENTRY),'realized_pct':11,'model_pct_alert':False},dict(status='pending')]
        s=risk.summary(rows,'model_pct')
        self.assertEqual((s['mae'],s['shortfall'],s['first_crossing_dates'],s['missed_crossing_dates']),(2,1.5,1,0))
        self.assertEqual(s['crossings'][0]['lead_sessions'],5)

    def test_inconsistent_intraday_times_do_not_pair(self):
        e=dict(prices={'XLE.US':dict(excess_20d_pp=4.918)},current_session={
            'XLE.US':dict(session='regular',as_of=AT.isoformat(),change_pct=-4.491),
            'SPY.US':dict(session='regular',as_of=AT.isoformat(),change_pct=.6013)})
        book=NS(evidence=e,published_at=AT,source_session=DAY)
        self.assertEqual(research_v4.price_context(book,'XLE.US')['intraday_relative_pp'],-5.0923)
        e['current_session']['SPY.US']['as_of']=(AT+timedelta(minutes=1)).isoformat()
        self.assertIsNone(research_v4.price_context(book,'XLE.US')['intraday_relative_pp'])

    def test_episodes_require_recovery_and_ignore_unavailable_vix(self):
        prices=[100.,95.,94.,92.,100.,94.]
        path={(DAYS[i],DAYS[i+1]):prices[i+1]/prices[i] for i in range(len(prices)-1)}
        row=dict(entry=str(ENTRY),due=str(DUE),day=str(DAY),status='observed',
                 model_pct_alert=True,baseline_pct_alert=False,vix_close_alert=None)
        events=risk.episodes(path,[row])
        self.assertEqual([e['crossing'] for e in events],[str(DAYS[1]),str(DAYS[5])])
        self.assertEqual(events[0]['model_pct']['lead_sessions'],2)
        self.assertEqual(events[0]['baseline_pct']['status'],'missed')
        self.assertEqual(events[0]['vix_close']['status'],'unavailable')

    def test_risk_stores_only_eligible_current_receipts(self):
        received=CAL.session_close(DAY).to_pydatetime()+timedelta(minutes=30)
        facts=dict(volatility_model=dict(version='volatility-ridge/1.0',training_last_label='2025-12-31',
                     training_dates=605,annualized_volatility_pct=23,status='research_only'),
                   realized_annual_vol_pct={'20':25})
        packet=NS(through=DAY,gaps=[],revisions={'price':1,'history':2},facts=facts)
        with patch.object(risk,'read_resource',side_effect=lambda key,fn,*a,**kw:fn()), \
             patch.object(research_v4,'prepare',return_value=packet), \
             patch.object(risk,'history',return_value=[]), \
             patch('market_signal.research_prices.risk_at',return_value=(100,{'vix_close':21.2})), \
             patch.object(risk,'datetime') as clock:
            clock.now.return_value=received
            f=risk.tick(DAY,received)
            self.assertEqual((f['entry'],f['due']),(str(ENTRY),str(DUE)))
            self.assertEqual((f['vix_revision'],f['vix_close']),(100,21.2))
            self.assertIsNone(f['thresholds']['model_pct'])
            packet.gaps=['missing']
            with self.assertRaises(risk.ResourceUnavailable):risk.tick(DAY,received)

    def test_new_vix_series_does_not_change_enrolled_evidence(self):
        from market_signal import research_prices as rp
        cutoff=CAL.session_close(DAY).to_pydatetime()+timedelta(minutes=22)
        row=rp.RiskClose(session=DAY,collected_at=cutoff,spx_change_pct=0,vix_change_points=1,
                         vix_close=16.,risk_contribution=-0.1)
        def read(*args):
            return {rp.RISK+str(DAY):(1,cutoff,row.model_dump(mode='json'))}
        with patch.object(rp,'resources_at',side_effect=read):
            self.assertNotIn('vix_close',rp.risk_at(DAY,cutoff)[1])
            self.assertEqual(rp.risk_at(DAY,cutoff,include_level=True)[1]['vix_close'],16.)
            self.assertIsNone(rp.risk_at(DAY,cutoff-timedelta(seconds=1)))
