from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from market_signal import macro_factors as mf, model_experiments as experiments, ratings
from market_signal.event_models import Fact, FactVersion
from market_signal.event_store import digest

NOW = datetime(2026, 12, 4, 16, tzinfo=timezone.utc)
RELEASE = NOW-timedelta(hours=2)


def version(identity, actual=None, forecast=2.5, seen=None, code='30771867', revision=1, source='Longbridge finance-calendar'):
    seen = seen or NOW
    row = dict(code=code, name='核心CPI', period='2026-11-01', release_at=RELEASE.isoformat(),
        actual_value=actual, forecast_value=forecast, previous_value=2.5, unit='百分比', multiplier='1')
    fact = Fact(key=digest([source, code]), kind='release', subject=code, source=source, source_id=code,
        collected_at=seen, scheduled_at=RELEASE, published_at=RELEASE if actual is not None else None,
        time_precision='timestamp', data=row)
    return FactVersion(id=identity, version=revision, sha256=digest(row), first_seen_at=seen, available_at=fact.available_at, fact=fact)


def assessment():
    rows=[]
    for code, value, previous in [('30771928',54,53),('30771942',52,51),('30771968',56,55),('30771978',54,53),
            ('30771940',65,66),('30771981',60,61),('30771724',2.7,2.9),('30771867',2.6,2.7),('30771865',4.2,4.3)]:
        rows.append(dict(code=code, name=code, value=value, previous=previous, period='2026-11-01',
            release_at=RELEASE.isoformat(), change_from_prior_3_mean=-.2, stale=False))
    metrics=[dict(id='cross.'+symbol,symbol=symbol,name=symbol,change=change,change_unit=unit) for symbol,change,unit in [
        ('BD.US2Y',3,'bp'),('BD.US10Y',4,'bp'),('US..SPX',1,'%'),('US..VIX',-2,'点'),
        ('US.CLmain',2,'%'),('US.BZmain',1,'%')]]
    return {'indicators':rows, 'financial_conditions':{'status':'available','cutoff':RELEASE.isoformat(),'metrics':metrics},
        'policy_expectations': {'status':'available','meeting_date':'2026-12-09','fetched_at':NOW.isoformat(), 'source_revision':40,
            'outcomes':[{'target_range':'3.75-4.00%','probability_pct':50},{'target_range':'4.00-4.25%','probability_pct':50}]}}


def policy_history():
    return [(30, NOW-timedelta(hours=2), {'fetched_at':(NOW-timedelta(hours=2)).isoformat(), 'buckets':[
        {'meeting_date':'2026-12-09','target_range':'3.75-4.00%','probability':100}]})]


class MacroFactorTests(TestCase):
    def compile(self, data=None, versions=(), history=None, calendar=None, live=None):
        return mf.compile_factors(data or assessment(), versions, calendar or {}, history if history is not None else policy_history(), NOW, live)

    def test_surprise_requires_a_real_pre_release_local_forecast(self):
        before=version(1,seen=RELEASE-timedelta(minutes=5))
        actual=version(2,actual=2.7,forecast=3.1,seen=RELEASE+timedelta(seconds=5),revision=2)
        row=mf.release_audit([actual,before],NOW)[0]
        self.assertAlmostEqual(row['surprise'],.2)
        self.assertEqual(row['forecast_fact_id'],1)
        self.assertEqual(row['pre_release_forecast'],2.5)
        without=mf.release_audit([actual],NOW)[0]
        self.assertIsNone(without['surprise'])
        self.assertIsNone(without['pre_release_forecast'])

    def test_revision_is_separate_from_first_release_surprise(self):
        rows=[version(1,seen=RELEASE-timedelta(minutes=5)), version(2,actual=2.7,revision=2),version(3,actual=2.9,revision=3)]
        row=mf.release_audit(rows,NOW)[0]
        self.assertAlmostEqual(row['surprise'],.2)
        self.assertAlmostEqual(row['revision_delta'],.2)
        self.assertEqual(row['first_actual_fact_id'],2)

    def test_future_local_receipt_cannot_enter_replay(self):
        future=version(1,actual=999,seen=NOW+timedelta(seconds=1))
        self.assertEqual(mf.release_audit([future],NOW),[])

    def test_future_assessment_cannot_supply_past_factors(self):
        data=assessment();data['as_of']=(NOW+timedelta(seconds=1)).isoformat()
        board=self.compile(data)
        self.assertEqual(board.factors,[])
        self.assertIsNone(board.state_score)

    def test_cross_source_disagreement_is_flagged_without_splicing_forecasts(self):
        before=version(1,seen=RELEASE-timedelta(minutes=5),source='other')
        rows=[before,version(2,actual=2.8,source='other',revision=2),version(3,actual=2.9)]
        row=mf.release_audit(rows,NOW)[0]
        self.assertTrue(row['source_disagreement'])
        self.assertIsNone(row['surprise'])
        self.assertEqual(row['actual'],2.9)

    def test_month_aliases_do_not_duplicate_the_same_release_or_lose_saved_forecast(self):
        before=version(1,seen=RELEASE-timedelta(minutes=5))
        before.fact.data['period']='2026-11'
        actual=version(2,actual=2.8,revision=2);actual.fact.data['period']='2026-11'
        history=version(3,actual=2.8,source='history')
        audit=mf.release_audit([before,actual,history],NOW)
        self.assertEqual(len(audit),1)
        self.assertEqual(audit[0]['forecast_fact_id'],1)

    def test_job_losses_and_lower_unemployment_remain_a_conflict_in_one_labor_group(self):
        data=assessment()
        data['indicators'].append(dict(code='30771890',name='非农',value=-6,previous=165,unit='千人（已核）',
            period='2026-11-01',release_at=RELEASE.isoformat()))
        labor=next(f for f in self.compile(data).factors if f.id=='mf.labor')
        self.assertLess(labor.contribution,0)
        self.assertEqual(len(labor.source_ids),2)

    def test_identical_policy_values_with_new_fetch_clocks_reuse_state_signature(self):
        first=self.compile()
        data=assessment();data['policy_expectations']['fetched_at']=(NOW+timedelta(minutes=5)).isoformat()
        data['policy_expectations']['source_revision']=99
        second=mf.compile_factors(data,[],{},policy_history(),NOW+timedelta(minutes=5))
        self.assertEqual(first.input_signature,second.input_signature)
        data['policy_expectations']['outcomes'][0]['probability_pct']=25
        data['policy_expectations']['outcomes'][1]['probability_pct']=75
        changed=mf.compile_factors(data,[],{},policy_history(),NOW+timedelta(minutes=5))
        self.assertNotEqual(first.input_signature,changed.input_signature)

    def test_unknown_nonfarm_multiplier_cannot_be_assumed_thousands(self):
        data=assessment()
        data['indicators'].append(dict(code='30771890',value=-99999,previous=165,unit='Person',
            period='2026-11-01',release_at=RELEASE.isoformat()))
        self.assertEqual(self.compile(data).factors,self.compile().factors)

    def test_five_dimensions_retain_conflict_and_correlated_survey_groups(self):
        board=self.compile()
        self.assertEqual(len(board.dimensions),5)
        self.assertGreater(board.dimensions['growth']['score'],0)
        self.assertLess(board.dimensions['financial']['score'],0)
        self.assertGreater(board.dimensions['risk']['score'],0)
        self.assertLess(board.dimensions['policy']['score'],0)
        self.assertEqual(len([f for f in board.factors if f.id.startswith('mf.orders.')]),2)
        self.assertIsNone(board.probability_up)
        self.assertFalse(board.validated_predictive_edge)

    def test_missing_dimensions_are_not_zero_and_block_aggregate(self):
        board=self.compile({'indicators':assessment()['indicators']},history=[])
        self.assertIsNone(board.dimensions['policy']['score'])
        self.assertIsNone(board.state_score)
        self.assertIn('关键数据还不够',board.outlook)

    def test_adp_unverified_scale_is_not_a_factor(self):
        data=assessment()
        data['indicators'].append(dict(code='30771796',value=99999999,previous=1,period='2026-11-01',release_at=RELEASE.isoformat()))
        self.assertEqual(self.compile(data).factors,self.compile().factors)

    def test_falling_ism_prices_above_fifty_still_add_cost_pressure(self):
        factor=next(row for row in self.compile().factors if row.id=='mf.input_prices')
        self.assertLess(factor.contribution,0)
        self.assertIn('仍表示成本上涨',factor.detail)

    def test_policy_drift_uses_same_meeting_saved_distribution_not_guessed_current_range(self):
        board=self.compile()
        self.assertAlmostEqual(board.policy_repricing_bp,12.5)
        history=policy_history()
        history[0][2]['buckets'][0]['meeting_date']='2027-01-27'
        self.assertIsNone(self.compile(history=history).policy_repricing_bp)
        self.assertIsNone(self.compile(history=[]).dimensions['policy']['score'])

    def test_stale_policy_and_future_financial_closes_are_excluded(self):
        data=assessment()
        data['policy_expectations']['fetched_at']=(NOW-timedelta(minutes=16)).isoformat()
        data['financial_conditions']['cutoff']=(NOW+timedelta(seconds=1)).isoformat()
        board=self.compile(data)
        self.assertIsNone(board.dimensions['policy']['score'])
        self.assertIsNone(board.dimensions['financial']['score'])
        self.assertIsNone(board.dimensions['risk']['score'])

    def test_fresh_intraday_rates_replace_daily_group_without_mixing_term_clocks(self):
        live={'BD.US2Y':dict(change=20,change_unit='bp',updated_at=(NOW-timedelta(minutes=1)).isoformat(),trading_date='2026-12-04')}
        factor=next(row for row in self.compile(live=live).factors if row.id=='mf.rates')
        self.assertEqual(factor.value,-20)
        self.assertEqual(factor.source_ids,['live.BD.US2Y'])
        live['BD.US2Y']['updated_at']=(NOW-timedelta(minutes=6)).isoformat()
        fallback=next(row for row in self.compile(live=live).factors if row.id=='mf.rates')
        self.assertEqual(fallback.value,-3.5)

    def test_calendar_actual_overlays_slow_history_and_preserves_quality_refs(self):
        data=assessment()
        data['indicators']=[r for r in data['indicators'] if r['code']!='30771865']
        actual=version(9,actual=4.6,code='30771865')
        actual.fact.data['previous_value']=4.3
        factor=next(f for f in self.compile(data,versions=[actual]).factors if f.id=='mf.labor')
        self.assertLess(factor.contribution,0)
        self.assertEqual(factor.source_ids,['9'])

    def test_fomc_stages_do_not_become_verified_by_passing_a_clock(self):
        calendar={'days':[{'official_releases':[
            {'date':'2026-12-04','time_et':'10:00','phase':'statement','title':'声明','url':'https://www.federalreserve.gov/'},
            {'date':'2026-12-04','time_et':'10:30','phase':'press_conference','title':'记者会','url':'https://www.federalreserve.gov/'}]}]}
        board=self.compile(calendar=calendar)
        self.assertEqual([r['phase'] for r in board.upcoming],['statement','press_conference'])
        self.assertTrue(all(r['status']=='awaiting_verified_content' for r in board.upcoming))

    def test_trigger_does_not_backfill_on_startup_and_obeys_cooldown_and_daily_cap(self):
        saved={}; now=[NOW]; issued=[]
        def update(key,fn,model,ttl,reuse_if,**kwargs):
            saved[key]=fn(saved.get(key));return saved[key]
        board={'release_quality':[],'revision_id':20,'assessment_revision':19}
        with patch.object(mf,'update_on_change',side_effect=update),patch('market_signal.research_jobs.enqueue_macro',side_effect=lambda signature: issued.append(signature) or SimpleNamespace(id=str(len(issued)))):
            self.assertEqual(mf.trigger_review(board,now[0]),[])
            row=dict(code='30771867',period='2026-11',actual=3,unit='百分比',multiplier='1',fact_id=1,
                     available_at=(NOW+timedelta(seconds=1)).isoformat(),release_at=RELEASE.isoformat(),historical_import=False)
            board['release_quality']=[row]
            self.assertEqual(mf.trigger_review(board,NOW+timedelta(seconds=2)),['1'])
            row['fact_id']=2
            row['actual']=3.1
            self.assertEqual(mf.trigger_review(board,NOW+timedelta(minutes=30)),[])
            self.assertEqual(mf.trigger_review(board,NOW+timedelta(hours=1,seconds=3)),['2'])
            row['fact_id']=3
            row['actual']=3.2
            self.assertEqual(mf.trigger_review(board,NOW+timedelta(hours=3)),[])
            self.assertEqual(len(issued),2)

    def test_macro_ablation_retains_identical_raw_release_inputs_and_removes_news_in_both(self):
        source={'prices':{},'macro_factors':self.compile().model_dump(mode='json'),
            'news':{'A':['secret']},'structured_events':[{'category':'earnings','key':'secret'},{'category':'macro','key':'pce'}]}
        original=deepcopy(source)
        c=experiments.arm_evidence(source,'C','macro');d=experiments.arm_evidence(source,'D','macro')
        self.assertNotIn('macro_factors',c)
        self.assertIn('macro_factors',d)
        self.assertEqual({k:v for k,v in d.items() if k!='macro_factors'},c)
        self.assertNotIn('secret',str(c));self.assertNotIn('secret',str(d))
        self.assertEqual(source,original)

    def test_material_policy_changes_trigger_once_after_activation(self):
        saved={}
        def update(key,fn,*args,**kwargs):saved[key]=fn(saved.get(key));return saved[key]
        board={'release_quality':[],'policy_meeting':'2026-12-09','policy_repricing_bp':0,'input_signature':'before',
               'revision_id':20,'assessment_revision':19}
        with patch.object(mf,'update_on_change',side_effect=update),patch('market_signal.research_jobs.enqueue_macro',return_value=SimpleNamespace(id='policy-job')) as enqueue:
            self.assertEqual(mf.trigger_review(board,NOW),[])
            board.update(policy_repricing_bp=12.5,input_signature='after')
            self.assertEqual(mf.trigger_review(board,NOW+timedelta(seconds=1)),['policy-job'])
            self.assertEqual(mf.trigger_review(board,NOW+timedelta(hours=2)),[])
            self.assertEqual(enqueue.call_count,1)

    def test_read_only_factor_api_never_refreshes_or_enqueues(self):
        from fastapi.testclient import TestClient
        from market_signal.api import app
        with patch.object(mf,'latest',return_value=self.compile().model_dump(mode='json')),patch.object(mf,'refresh') as refresh,patch.object(mf,'trigger_review') as trigger:
            response=TestClient(app).get('/v1/research/macro-factors')
        self.assertEqual(response.status_code,200)
        refresh.assert_not_called();trigger.assert_not_called()

    def test_missing_factor_citation_is_repaired_before_archiving_any_batch(self):
        import json
        from market_signal.macro_commentary import Agent
        source=assessment();factors=self.compile().model_dump(mode='json')
        source.pop('policy_expectations')
        packet={'source_session':'2026-12-04','prices':{'SPY.US':{}},'structured_events':[],
                'macro_assessment':source,'macro_factors':factors}
        first={'cards':[dict(id='US_MARKET',grade=3,reasons=['宏观和金融条件分歧'],falsifier='新发布反转',
            macro_evidence_ids=['30771724','cross.BD.US2Y'])]}
        second=deepcopy(first);second['cards'][0]['macro_evidence_ids'].append('mf.rates')
        agent=Agent(model='test',base_url='https://api.deepseek.com',api_key='fixture')
        with patch.object(ratings,'chat_json',side_effect=[('test',json.dumps(first)),('test',json.dumps(second))]) as chat:
            result=ratings.infer({'US_MARKET':'市场'},packet,agent=agent)
        self.assertEqual(chat.call_count,2)
        self.assertIn('至少引用一个mf.',chat.call_args_list[1].args[1])
        self.assertIn('mf.rates',result['cards'][0]['macro_evidence_ids'])
        schema=ratings.batch_contract({'US_MARKET':'市场'},packet).model_json_schema()
        self.assertIn('contains',schema['$defs']['TargetVerdict']['properties']['macro_evidence_ids'])
