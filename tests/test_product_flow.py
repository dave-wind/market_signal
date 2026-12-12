from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from market_signal import manual_analysis as manual, model_experiments as experiments, ratings, research_jobs as jobs
from market_signal.api import app
from market_signal.experiment_scoring import isolated_pair, score_pair
from market_signal.resource_store import ResourceNotFound


class ProductFlowTests(TestCase):
    def test_compact_storage_and_old_api_round_trip_signed_packets(self):
        items=[]
        for symbol,local in [('AAPL.US',True),('KO.US',1),('NVDA.US',1.0)]:
            packet={'targets':{symbol:symbol},'evidence':{'factor':{'x':[1,None]},'typed':local,'prices':{symbol:2}}}
            prompt='frozen '+symbol
            key=sha256((prompt+json.dumps(packet,ensure_ascii=False,sort_keys=True)).encode()).hexdigest()
            items.append({'id':key,'prompt':prompt,'packet':packet})
        shared,parts=manual.pack_requests(items)
        self.assertEqual(shared,{'factor':{'x':[1,None]}})
        for stored in ({'requests':items,'evidence':{}},{'requests':parts,'shared_evidence':shared,'evidence':{}}):
            def fetch(key,*_):
                if 'dispatch:' in key:raise ResourceNotFound('fixture')
                return 1,None,deepcopy(stored)
            with patch.object(manual,'committed_resource',side_effect=fetch):
                full=manual.read('a'*32);compact=manual.read('a'*32,compact=True)
            self.assertEqual(json.dumps(full['requests'],sort_keys=True),json.dumps(items,sort_keys=True))
            self.assertNotIn('evidence',compact)
            for row in compact['requests']:
                packet={**row['packet'],'evidence':{**compact['shared_evidence'],**row['packet']['evidence']}}
                self.assertEqual(sha256((row['prompt']+json.dumps(packet,ensure_ascii=False,sort_keys=True)).encode()).hexdigest(),row['id'])

    def test_deferred_close_receipt_is_separate_from_read_and_original_expiry(self):
        key='a'*32; now=datetime.now(timezone.utc)
        job=SimpleNamespace(id=key,status='waiting_manual',slot='close',retry_of='b'*32,
            model_version=ratings.VERSION,request_day=now.astimezone(ratings.NY).date(),result_key=manual.READY+key,
            task=None,updated_at=now-timedelta(hours=2))
        packet={'expires_at':(now+timedelta(minutes=15)).isoformat(),'requests':[],'shared_evidence':{}}
        with patch.object(manual,'require_codex'),patch.object(jobs,'get_job',return_value=job),\
             patch.object(ratings,'scheduled_slot',return_value='close'),patch.object(jobs,'database'),\
             patch.object(manual,'read',side_effect=[ResourceNotFound('pending'),ResourceNotFound('pending'),packet]),\
             patch.object(manual,'prepare',return_value=(25,None,{})) as prepare,\
             patch.object(manual,'read_resource',return_value={'at':now.isoformat()}) as receipt:
            client=TestClient(app);url='/v1/research/manual-analysis/'+key
            self.assertEqual(client.get(url).json()['status'],'awaiting_claim')
            receipt.assert_not_called();prepare.assert_not_called()
            self.assertEqual(client.post(url+'/claim').json()['accepted_at'],now.isoformat())
            prepare.assert_called_once_with(job)
        with patch.object(manual,'require_codex'),patch.object(jobs,'get_job',return_value=job),\
             patch.object(ratings,'scheduled_slot',return_value=None),patch.object(manual,'prepare') as prepare:
            self.assertEqual(TestClient(app).post(url+'/claim').status_code,409)
            prepare.assert_not_called()

    def test_unclaimed_retry_survives_packet_ttl_only_in_current_official_window(self):
        key='f'*32;now=datetime.now(timezone.utc)
        job=SimpleNamespace(id=key,result_key=manual.READY+key,slot='close',request_day=now.astimezone(ratings.NY).date(),
            status='waiting_manual',task=None,model_version=ratings.VERSION,updated_at=now-timedelta(hours=1))
        with patch.object(manual,'read',side_effect=ResourceNotFound('pending')),patch.object(jobs,'database') as db,\
             patch('market_signal.analysis_control.settings',return_value=SimpleNamespace(mode='codex')),\
             patch.object(ratings,'scheduled_slot',return_value='close') as slot,patch.object(manual,'renew') as renew,\
             patch.object(manual,'dispatch',return_value={'detail':'queued','status':'queued'}) as send:
            manual.reconcile(job,now);send.assert_called_once_with(key);renew.assert_not_called()
            slot.return_value=None;manual.reconcile(job,now)
            sqls=[c.args[0] for c in db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value.execute.call_args_list]
            self.assertIn("status='failed'",sqls[-1]);renew.assert_called_once()

    def test_control_and_candidate_share_numeric_facts_without_display_controls(self):
        e={'financial_report':{'list':{'IS':{'indicators':[{'entry':{'icon':'url'},'accounts':[{'value':42,'unit':'USD'}]}]}}}}
        original={'fundamentals':{'KO.US':e},'macro_factors':{'factors':[],'release_quality':[{'fact_id':2}],'upcoming':[]}}
        saved=deepcopy(original)
        c,d=(experiments.arm_evidence(original,a,'macro',compact_company=True) for a in ('C','D'))
        self.assertEqual(original,saved);self.assertEqual(c['fundamentals'],d['fundamentals'])
        self.assertEqual(c['fundamentals']['KO.US']['financial_report']['list']['IS']['indicators'],[{'accounts':[{'value':42,'unit':'USD'}]}])
        self.assertNotIn('macro_factors',c);self.assertIn('macro_factors',d)
        self.assertEqual(c['macro_release_vintages'],d['macro_release_vintages'])

    def test_blind_pair_requires_independent_engine_receipts_and_exact_inputs(self):
        engine='pinned';now=datetime.now(timezone.utc);plan=SimpleNamespace(ai_model=engine,model_version='1',symbols=['KO.US'])
        def arm(label):
            return SimpleNamespace(arm=label,status='complete',edition=SimpleNamespace(model=engine,model_version='1',
                cards=[SimpleNamespace(id='KO.US')],published_at=now,
                evidence={'inference':{'packet_sha256':[label]}}),calls=[{'model':engine,'provider':'openai','thread_id':label,
                'turn_id':'turn'+label,'ephemeral':True,'input_sha256':label,'started_at':now.isoformat()}])
        c,d=arm('C'),arm('D');run=SimpleNamespace(arms=[c,d],generated_at=now,input=SimpleNamespace(cutoff=now-timedelta(seconds=1)))
        self.assertEqual(isolated_pair(run,plan),'verified')
        for field,value in [('thread_id','C'),('model','other'),('ephemeral',False),('input_sha256','other'),
                            ('started_at',(now-timedelta(days=1)).isoformat())]:
            with self.subTest(field=field),patch.dict(d.calls[0],{field:value}):
                self.assertEqual(isolated_pair(run,plan),'exploratory')
        d.status='failed';self.assertEqual(isolated_pair(run,plan),'incomplete')

    def test_matched_lifts_require_maturity_and_a_stable_positive_control(self):
        day=date(2026,12,8);s='KO.US'
        plan=SimpleNamespace(runner='codex-isolated',start=day,end=day,primary_horizon=20,minimum_dates=1,symbols=[s])
        def compare(a,c,d,through):
            return score_pair(plan,'D','C',{day:{'A':{s:a},'C':{s:c},'D':{s:d}}},through,
                lambda *_:1,lambda rows:[min(x for r in rows.values() for x in r),max(x for r in rows.values() for x in r)],False)['matched_momentum']
        end=date(2027,2,1)
        self.assertEqual(compare(2,4,4,end)['gain_multiple'],1)
        for row in [compare(3,4,4,end),compare(4,4,4,end),compare(2,3,4,end),compare(2,4,4,day)]:
            self.assertIsNone(row['gain_multiple'])
