from datetime import date,datetime,timezone,timedelta
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import ValidationError
from market_signal import (research_v4 as v4,research_prices as rp,research_metrics as mm,
                           research_scores as scores,model_experiments as exp,ratings,price_quality as pq)
from market_signal.api import app
from market_signal.validation_models import Checkpoint

DAY=date(2026,12,11)
NOW=datetime(2026,12,11,22,tzinfo=timezone.utc)


def sample():
    cal=ratings.calendar()
    days=list(cal.sessions_in_range(cal.session_offset(DAY,-63),DAY).date)
    checks={}
    for name,g in [('SPY.US',.01),('KO.US',.025),('XLP.US',.035)]:
        p={d:(100+i*g,100+i*g) for i,d in enumerate(days)}
        checks[name]=pq.PriceCheck(pairs=p,missing=[],source_gaps=[],duplicates=0,rejected={},
            findings=[],blocked_days=[],blocked_edges=[],vintage='unchanged',changed_days=[])
    return pq.Board(through=DAY,generated_at=NOW,sessions=days,checks=checks,status='clean')


def point(symbol,rev=1,result=2.,direction=1):
    entry=ratings.calendar().next_session(DAY).date()
    return Checkpoint(source_revision=rev,source_sha256='f'*64,model_version=ratings.VERSION,
        symbol=symbol,scope='sector',grade=3+direction,published_at=NOW,available_at=NOW+timedelta(seconds=rev),
        entry_date=entry,due_date=ratings.calendar().session_offset(entry,20).date(),horizon=20,
        status='supported',prospective=True,result_pct=result,ai_direction=direction,price_baseline_direction=1,
        ai_correct=direction>0,baseline_correct=True,macro_conditions={})


class V4Tests(TestCase):
    def setUp(self):
        self.client=TestClient(app)

    def test_transmission_uses_original_fact_clock_and_units(self):
        event=dict(subjects=['KO.US'],title='已知事件',extracted_at=NOW.isoformat(),available_at=NOW.isoformat())
        evidence={'product_types':{'KO.US':'stock'},'price_quality_revision':12,'as_of':NOW.isoformat(),
                  'structured_events':[event,{**event,'available_at':(NOW+timedelta(minutes=1)).isoformat()}],
                  'earnings':{'KO.US':[dict(currency='USD',period='2026Q3',estimate_eps_gaap='2.03',
                                            prior_edition_estimate_eps_gaap='2.01')]}}
        with patch.object(ratings,'saved_rating',return_value=NS(revision_id=17,evidence=evidence,published_at=NOW,source_session=DAY)),\
             patch.object(v4,'checked_board',return_value=(12,sample())),patch.object(rp,'risk_at',return_value=None):
            packet=v4.prepare(dict(operation='transmission',source_revision=17,symbol='KO.US'))
            self.assertEqual(len(packet.facts['events']),1)
            self.assertEqual(packet.facts['earnings'][0]['estimate_delta'],.02)
            evidence['earnings']['KO.US'][0]['currency']=None
            other=v4.prepare(dict(operation='transmission',source_revision=17,symbol='KO.US'))
            self.assertIsNone(other.facts['earnings'][0]['estimate_delta'])
            self.assertNotEqual(packet.request_id,other.request_id)

    def test_three_replays_never_change_original_and_detect_bad_ledger(self):
        from market_signal import paper_comparison as replay,paper_ledger as ledger
        cal=ratings.calendar()
        first=date(2026,12,9)
        policy=ledger.Policy(activated_at='2026-12-08T15:00:00Z',sector_proxies=[])
        history=[]
        prev=None
        for i in range(23):
            day=cal.session_offset(first,i).date()
            old=cal.previous_session(day).date()
            now=cal.session_close(day).to_pydatetime()+timedelta(minutes=16)
            r=ledger.Receipt(session=old,received_at=now-timedelta(hours=3),cutoff_at=now-timedelta(minutes=31),
                ready_at=now-timedelta(hours=4),status='on_time',source_revision=15+i,source_sha256='f'*64,
                source_model='fixture',entry_close=day,due_close=cal.session_offset(day,20).date(),
                signal_ids=['x'],weights={'KO.US':.2},capital_usd=prev.nav_usd if prev else 100000,capital_revision=None)
            check=NS(pairs={old:(100,100),day:(100.1,100.1)},blocked_days=[],blocked_edges=[])
            audit=NS(through=day,generated_at=now,checks={'SPY.US':check,'KO.US':check})
            row=ledger.mark(policy,day,i or None,prev,55,r,66,audit,now)
            history.append((i+1,row,r,audit))
            prev=row
        expected=prev.model_dump()
        result=replay.compare(policy,history)
        self.assertEqual(result['skipped_rebalances'],22)
        self.assertEqual(result['ramp_days'],20)
        self.assertEqual(result['results']['band']['fills'],1)
        self.assertEqual(prev.model_dump(),expected)
        prev.nav_usd+=10
        with self.assertRaises(ValueError):replay.compare(policy,history)

    def test_extended_audit_cannot_run_before_daily_close(self):
        with self.assertRaises(ValueError):rp.collect_risk(None,DAY,NOW-timedelta(hours=1))

    def test_risk_refresh_preserves_legacy_revision_and_first_level_time(self):
        current=rp.RiskClose(session=DAY,collected_at=NOW,spx_change_pct=0,
                             vix_change_points=1,vix_close=16,risk_contribution=-.1667)
        previous=current.model_copy(update={'collected_at':NOW-timedelta(minutes=10)})
        legacy=previous.model_dump(mode='json',exclude={'vix_close'})
        later=current.model_copy(update={'collected_at':NOW+timedelta(hours=6)})
        with patch.object(rp,'update_on_change') as store, patch.object(rp,'FutuQuotes'), \
             patch.object(rp,'collect_risk',side_effect=[current,later]):
            rp.refresh_risk(DAY,NOW)
            refresh=store.call_args.args[1]
            first=refresh(legacy)
            self.assertEqual(first,current.model_dump(mode='json'))
            self.assertNotIn('vix_close',legacy)
            self.assertEqual(legacy['collected_at'],previous.model_dump(mode='json')['collected_at'])
            self.assertEqual(refresh(first),first)

    def test_pre_registration_does_not_emit_backdated_selections(self):
        with patch.object(scores,'registration',return_value=(1,NS(registered_at=NOW,sessions=120))),\
             patch('market_signal.research_runs.submit_question') as submit:
            scores.tick(NOW,DAY)
            submit.assert_not_called()

    def test_replay_parameter_and_openapi(self):
        path='/v1/research/rating-replays'
        for method in ('get','post'):
            params=app.openapi()['paths'][path][method]['parameters']
            self.assertEqual(next(p['schema']['enum'] for p in params if p['name']=='days'),[7,20])
            self.assertEqual(self.client.request(method,path+'?days=5').status_code,422)
        with patch('market_signal.rating_replay.saved',return_value=None):
            for n in (7,20):self.assertEqual(self.client.get(path+'?days='+str(n)).status_code,200)

    def test_ridge_feature_gate_always_has_matching_width(self):
        z={'macro_assessment':{'indicators':[]},'macro_factors':{'dimensions':{'risk':{'score':-.7}}}}
        self.assertEqual(len(exp.numeric_features(z,'KO.US',macro=False)),18)
        self.assertEqual(exp.numeric_features(z,'KO.US',macro=True)[13],-.7)
        self.assertEqual(len(exp.numeric_features({},'KO.US',macro=True)),28)
        with self.assertRaises(ValueError):exp.ridge_predict(exp.ridge_fit([([1],1,DAY)],1),[1,2])

    def test_script_no_model_execution_and_deterministic_packet(self):
        with patch.object(v4,'checked_board',return_value=(11,sample())),patch('market_signal.research_runs.chat_json') as remote:
            q=dict(operation='strength',symbol='KO.US')
            a=self.client.post('/v1/research/prepare',json=q).json()
            self.assertEqual(a,v4.prepare(q).model_dump(mode='json'))
            self.assertEqual(a['status'],'awaiting_model')
            self.assertIsNone(a['probability_up'])
            self.assertNotIn('judgment',a)
            self.assertLess(a['facts']['stock_minus_peer_pp'],0)
            self.assertGreater(a['facts']['stock_minus_spy_pp'],0)
            self.assertEqual(self.client.post('/v1/research/runs?expected_id='+'a'*64,json=q).status_code,409)
            self.assertEqual(self.client.post('/v1/research/prepare',json={**q,'symbol':'SOXL.US'}).status_code,422)
            remote.assert_not_called()

    def test_strict_arguments_and_cross_origin(self):
        q=dict(operation='price_check',symbol='KO.US')
        for extras in ({'horizon':19},{'through':'2026-12-12'},{'price_revision':5},{'rules':'bypass'}):
            self.assertEqual(self.client.post('/v1/research/prepare',json={**q,**extras}).status_code,422)
        self.assertEqual(self.client.post('/v1/research/runs',json=q,headers={'origin':'https://external.invalid'}).status_code,403)

    def test_missing_bar_blocks_both_price_legs(self):
        board=sample()
        del board.checks['KO.US'].pairs[board.sessions[-3]]
        with patch.object(v4,'checked_board',return_value=(22,board)):
            for op in ['price_check','strength']:
                packet=v4.prepare(dict(operation=op,symbol='KO.US'))
                self.assertEqual(packet.status,'blocked_data')
                self.assertNotIn('forward_pct',packet.facts)
                self.assertNotIn('stock_minus_peer_pp',packet.facts)
                with self.assertRaises(ValueError):v4.validate_answer(packet,{})

    def test_block_only_edges_inside_window(self):
        board=sample()
        days=board.sessions[-6:]
        board.checks['KO.US'].blocked_edges=[days[0]]
        self.assertFalse(mm.window_check(board,'KO.US',days))
        board.checks['KO.US'].blocked_edges.append(days[1])
        self.assertTrue(mm.window_check(board,'KO.US',days))

    def test_price_basis_and_grouped_risk(self):
        board=sample()
        dates=board.sessions[-2:]
        board.checks['KO.US'].pairs[dates[0]]=(200,100)
        facts,gaps=mm.price_audit(board,'KO.US',dates)
        self.assertTrue(facts['sign_changed'])
        self.assertFalse(gaps)
        weights={'KO.US':.2,'XLP.US':.2}
        risk,issues=mm.portfolio_risk(board,weights)
        self.assertFalse(issues)
        self.assertAlmostEqual(sum(risk['variance_contribution'].values()),1,places=5)
        groups=v4.group_contributions({'KO.US':'XLP.US'},weights,risk['variance_contribution'])
        self.assertAlmostEqual(groups['XLP.US']['weight'],.4)

    def test_stale_cross_channels_never_count_as_current(self):
        e={'macro_assessment':{'financial_conditions':{'session_date':'2026-12-10','status':'available'}},
           'macro_factors':{'factors':[{'id':'mf.risk'},{'id':'mf.labor'}],
              'release_quality':[{'code':'x','forecast_status':'not_captured_before_release','surprise':4}]}}
        row=v4.macro_context(e,DAY)
        self.assertFalse(row['same_day_confirmed'])
        self.assertEqual([f['id'] for f in row['channels']],['mf.labor'])
        self.assertFalse(row['surprises'])
        self.assertEqual(len(v4.macro_context(e,date(2026,12,10))['channels']),2)
        data=e['macro_factors']['release_quality']
        data.append(dict(code='30771890',unit='人',surprise=-96,forecast_status='captured_before_release'))
        self.assertFalse(v4.macro_context(e,DAY)['surprises'])
        data[-1]['multiplier']='1000'
        self.assertEqual(v4.macro_context(e,DAY)['surprises'][0]['multiplier'],'1000')

    def test_futu_session_and_date_guard(self):
        class Feed:
            def bars(self,symbol,*args):
                old,new=(7046.57,7066.17) if symbol=='US..SPX' else (26.23,23.25)
                return [dict(date=20261210,close=old),dict(date=20261211,close=new,last_close=old)]
        with self.assertRaises(ValueError):rp.collect_risk(Feed(),DAY,NOW-timedelta(hours=1))
        self.assertAlmostEqual(rp.collect_risk(Feed(),DAY,NOW).risk_contribution,.5894,places=4)
        self.assertEqual(rp.cadence(date(2026,12,11))[1],757)
        self.assertEqual(rp.cadence(date(2026,12,18))[1],253)

    def test_state_known_days_and_temporal_cutoff(self):
        cal=ratings.calendar()
        ds=list(cal.sessions_in_range('2023-01-03',DAY).date)
        prices=[100+i*.05+(i%7)*.2 for i in range(len(ds))]
        c=mm.state_control(prices)
        self.assertEqual(c['forecasts'],146)
        self.assertIn('known_15',c['brier'])
        v=mm.volatility_control(prices,ds)
        self.assertEqual(v['training_last_label'],'2025-12-31')
        self.assertTrue(v['annualized_volatility_pct']>0)
        prices[-1]*=.98
        self.assertEqual(mm.volatility_control(prices,ds)['training_last_label'],v['training_last_label'])

    def test_change_review_preserves_neutral_and_pending(self):
        self.assertEqual(mm.change(2,3,3)['change'],'to_neutral')
        self.assertIsNone(mm.change(2,3,3)['directional_hit_delta'])
        self.assertEqual(mm.change(4,2,None)['evaluation'],'pending')
        self.assertEqual(mm.change(4,2,3)['directional_hit_delta'],-1)

    def test_official_and_last_are_distinct(self):
        original,query=point('XLE.US'),point('XLE.US',2,direction=-1)
        actual=scores.cohorts(NS(paper_closes={DAY:1},checkpoints=[original,query]),ratings.VERSION)
        self.assertEqual(actual['official']['sources'],{'1':1})
        self.assertEqual(actual['latest']['sources'],{'2':1})
        self.assertEqual(actual['grade_changes'][0]['latest_grade'],2)

    def test_fixed_coverage_uses_original_sign_and_no_cherry_picking(self):
        r=mm.selection_scores({'a':-4,'b':3,'c':1},['c'],{'a':3,'b':1,'c':2})
        self.assertAlmostEqual(r['gain_pp'],5)
        self.assertIsNone(mm.selection_scores({'a':1,'b':3},['a'],{'a':2})['gain_pp'])
        with self.assertRaises(ValueError):mm.selection_scores({'a':1},['a','a'],{'a':3})

    def test_selection_contract_and_late_model(self):
        keys=list(v4.sectors())
        base=dict(interpretation='存在多个板块相对表现的分歧',alternative='也可能源于估值变化',falsifier='到期相对方向出现反转',
                  evidence_ids=['macro','sectors'])
        choices=[dict(symbol=k,keep=i<6,reason='依据行业相对表现',falsifier='相对强弱反转') for i,k in enumerate(keys)]
        packet=NS(question=NS(operation='sector_selection'),gaps=[],status='awaiting_model',through=DAY,model_version=v4.VERSION,
              revisions={'rating':1},facts={'sectors':{k:{'excess_20d_pp':i+1} for i,k in enumerate(keys)},
                     'keep':6,'macro':{},'source_available_at':NOW.isoformat()})
        answer=v4.validate_answer(packet,{**base,'choices':choices})
        choices[0]['keep']=False
        with self.assertRaises(ValueError):v4.validate_answer(packet,{**base,'choices':choices})
        with self.assertRaises(ValidationError):v4.validate_answer(packet,{**base,'choices':choices,'grade':4})
        plan=NS(registered_at=NOW-timedelta(days=1),sessions=120,model_version=v4.VERSION,rating_version=ratings.VERSION,
                keep=6,horizon=20,provider='codex',engine='codex-current',sectors=sorted(keys))
        report=NS(paper_closes={DAY:1},data_through=DAY,checkpoints=[point(k,result=i) for i,k in enumerate(keys)])
        record=NS(packet=packet,provider='codex',engine=plan.engine,completed_at=NOW,judgment=answer,model_version=v4.VERSION)
        self.assertEqual(scores.score_result(plan,record,NOW,report)['status'],'pending')
        report.data_through=report.checkpoints[0].due_date
        self.assertEqual(scores.score_result(plan,record,NOW,report)['status'],'observed')
        self.assertEqual(scores.score_result(plan,record,NOW+timedelta(days=4),report)['status'],'late')
